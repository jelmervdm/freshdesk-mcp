import re
from html.parser import HTMLParser
from typing import Annotated, Any, NamedTuple, Optional, cast
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import Field
from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations

from freshdesk_mcp import client

MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENT_TEXT_CHARS = 20000


async def _fetch_all_conversations(c: httpx.AsyncClient, ticket_id: int) -> list[dict]:
    """Fetch every conversation of a ticket, following pagination (100 per page)."""
    conversations: list[dict] = []
    page = 1
    while True:
        batch = cast(
            list,
            client._handle_response(
                await c.get(
                    f"/tickets/{ticket_id}/conversations",
                    params={"page": page, "per_page": 100},
                )
            ),
        )
        conversations.extend(batch)
        if len(batch) < 100:
            return conversations
        page += 1


class _ImgTagParser(HTMLParser):
    """Collect src, alt and data-id from every <img> tag in an HTML fragment."""

    def __init__(self) -> None:
        super().__init__()
        self.images: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag != "img":
            return
        a = dict(attrs)
        self.images.append(
            {
                "src": (a.get("src") or "").strip(),
                "alt": (a.get("alt") or "").strip(),
                "data_id": (a.get("data-id") or "").strip(),
            }
        )


_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
# Names clients give pasted images by default, optionally numbered ("image (2).png").
_GENERIC_IMAGE_STEM = re.compile(
    r"^(image|img|screenshot|screen shot|picture|photo|pasted image|untitled|unnamed|blob)"
    r"([\s_-]*\(?\d+\)?)?$"
)


def _distinctive_filename(alt: str) -> Optional[str]:
    """Return the lowercased alt if it looks like a real, specific image filename.

    Generic names (image.png, Screenshot, empty) return None: different images
    often share them, so they must not be merged by name.
    """
    name = alt.strip().lower()
    if not name.endswith(_IMAGE_EXTENSIONS):
        return None
    stem = name.rsplit(".", 1)[0].strip()
    if not stem or _GENERIC_IMAGE_STEM.match(stem):
        return None
    return name


def _collect_inline_images(
    ticket: dict, conversations: list[dict], base_url: str
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return de-duplicated http(s) inline images and counts of what was skipped."""
    sources = [("description", ticket.get("description") or "")]
    sources += [(f"conversation {cv.get('id')}", cv.get("body") or "") for cv in conversations]

    images: list[dict[str, Any]] = []
    skipped = {"data": 0, "cid": 0, "other": 0, "duplicate": 0}
    first_seen: dict[tuple[str, str], dict[str, Any]] = {}
    for where, html in sources:
        parser = _ImgTagParser()
        parser.feed(html)
        for img in parser.images:
            src = img["src"]
            scheme = src.split(":", 1)[0].lower() if ":" in src else ""
            if scheme == "data":
                skipped["data"] += 1
                continue
            if scheme == "cid":
                skipped["cid"] += 1
                continue
            # Relative or protocol-relative src resolves against the helpdesk URL.
            url = urljoin(base_url, src) if src else ""
            if urlparse(url).scheme not in ("http", "https"):
                skipped["other"] += 1
                continue
            # Quoted replies repeat an image with a new token (and sometimes a new
            # data-id). A specific filename identifies it; generic names fall back
            # to data-id, then URL, so different "image.png"s stay separate.
            name = _distinctive_filename(img["alt"])
            if name:
                key = ("name", name)
            elif img["data_id"]:
                key = ("data-id", img["data_id"])
            else:
                key = ("url", url)
            if key in first_seen:
                first_seen[key]["copies"] += 1
                skipped["duplicate"] += 1
                continue
            entry = {
                "url": url,
                "alt": img["alt"],
                "data_id": img["data_id"],
                "where": where,
                "copies": 0,
            }
            first_seen[key] = entry
            images.append(entry)
    return images, skipped


class _Download(NamedTuple):
    status: int
    content_type: str
    data: Optional[bytes]  # None when the body exceeded MAX_ATTACHMENT_BYTES
    location: Optional[str]


async def _download_capped(url: str, auth: Optional[tuple[str, str]] = None) -> _Download:
    """Stream a GET, stopping once the body passes MAX_ATTACHMENT_BYTES.

    With auth, redirects are NOT followed (the caller follows them without auth),
    so credentials are only ever sent to the exact URL given.
    """
    async with httpx.AsyncClient(timeout=30, follow_redirects=auth is None, auth=auth) as dl:
        async with dl.stream("GET", url) as resp:
            ctype = resp.headers.get("content-type", "")
            location = resp.headers.get("location")
            if resp.status_code >= 300:
                return _Download(resp.status_code, ctype, b"", location)
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    return _Download(resp.status_code, ctype, None, location)
                chunks.append(chunk)
            return _Download(resp.status_code, ctype, b"".join(chunks), location)


def register(mcp: MCPServer) -> None:
    """Register ticket management tools."""

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_tickets(
        page: Annotated[int, Field(description="Page number (1-indexed).")] = 1,
        per_page: Annotated[int, Field(description="Results per page (max 100).")] = 30,
        status: Annotated[
            Optional[str],
            Field(description="Filter by status: 'open', 'pending', 'resolved', or 'closed'."),
        ] = None,
        priority: Annotated[
            Optional[str],
            Field(description="Filter by priority: 'low', 'medium', 'high', or 'urgent'."),
        ] = None,
        order_by: Annotated[
            str,
            Field(description="Field to sort by (e.g. 'created_at', 'updated_at', 'priority')."),
        ] = "created_at",
        order_type: Annotated[str, Field(description="Sort order: 'asc' or 'desc'.")] = "desc",
    ) -> list[dict]:
        """List Freshdesk tickets sequentially with optional filters.

        Use when browsing or listing tickets. To search by specific criteria or keywords,
        use search_tickets instead. To inspect full details of a specific ticket, use get_ticket.

        Args:
            page: Page number (1-indexed).
            per_page: Results per page (max 100).
            status: Optional filter: one of "open", "pending", "resolved", "closed".
            priority: Optional filter: one of "low", "medium", "high", "urgent".
            order_by: Field to sort by (e.g. "created_at", "updated_at", "priority").
            order_type: "asc" or "desc".
        """
        params: dict[str, Any] = {
            "page": page,
            "per_page": min(per_page, 100),
            "order_by": order_by,
            "order_type": order_type,
        }
        if status:
            if status not in client.STATUS_MAP:
                raise ValueError(f"Invalid status '{status}'. Use one of {list(client.STATUS_MAP)}")
            params["status"] = client.STATUS_MAP[status]
        if priority:
            if priority not in client.PRIORITY_MAP:
                raise ValueError(
                    f"Invalid priority '{priority}'. Use one of {list(client.PRIORITY_MAP)}"
                )
            params["priority"] = client.PRIORITY_MAP[priority]

        async with client._client() as c:
            data = client._handle_response(await c.get("/tickets", params=params))
        return [client._simplify_ticket(t) for t in data]

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_ticket(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID.")],
        include_conversations: Annotated[
            bool, Field(description="If true, include ticket conversation thread.")
        ] = False,
    ) -> dict:
        """Get full details of a single ticket by ID.

        Use when inspecting a specific ticket by ID. To browse multiple tickets,
        use list_tickets or search_tickets instead. To view file attachments use
        get_ticket_attachment; for images pasted into message bodies use
        get_ticket_inline_images.

        Args:
            ticket_id: The Freshdesk ticket ID.
            include_conversations: If true, also fetch and include the ticket's
                conversation thread (replies and notes).
        """
        async with client._client() as c:
            ticket = cast(dict, client._handle_response(await c.get(f"/tickets/{ticket_id}")))
            if include_conversations:
                convos = cast(
                    list,
                    client._handle_response(await c.get(f"/tickets/{ticket_id}/conversations")),
                )
                ticket["conversations"] = convos
        return ticket

    # structured_output=False: Image can't be expressed as a JSON output schema.
    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=False)
    async def get_ticket_attachment(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID.")],
        attachment_id: Annotated[
            int,
            Field(description="Attachment ID, as listed in get_ticket's attachments."),
        ],
    ) -> Image | str:
        """Fetch the content of a ticket attachment so it can be viewed or read.

        Use when you need to see an image (e.g. a screenshot) or read a text/JSON
        file attached to a ticket or to one of its replies/notes. Call get_ticket
        first (with include_conversations=true) to find attachment IDs. Images are
        returned as viewable images; text files are returned as text (truncated to
        20000 characters). Files over 5 MB and other file types are not downloaded.

        Args:
            ticket_id: The Freshdesk ticket ID the attachment belongs to.
            attachment_id: The attachment's ID.
        """
        # Re-fetch so the signed attachment_url is fresh (they expire quickly).
        async with client._client() as c:
            ticket = cast(dict, client._handle_response(await c.get(f"/tickets/{ticket_id}")))
            convos = await _fetch_all_conversations(c, ticket_id)
        attachments: list[dict] = list(ticket.get("attachments") or [])
        for convo in convos:
            attachments.extend(convo.get("attachments") or [])

        att = next((a for a in attachments if a.get("id") == attachment_id), None)
        if att is None:
            raise ValueError(
                f"Attachment {attachment_id} not found on ticket {ticket_id} "
                "or its conversations. Use get_ticket to list attachment IDs."
            )

        name = att.get("name", str(attachment_id))
        size = att.get("size") or 0
        if size > MAX_ATTACHMENT_BYTES:
            return (
                f"Attachment '{name}' is {size / 1024 / 1024:.1f} MB, over the 5 MB "
                "limit; it was not downloaded."
            )

        content_type = (att.get("content_type") or "").split(";")[0].strip().lower()
        # SVG is markup, not a raster image models can view.
        is_image = content_type.startswith("image/") and content_type != "image/svg+xml"
        is_text = content_type.startswith("text/") or content_type == "application/json"
        if not (is_image or is_text):
            return (
                f"Attachment '{name}' has type '{content_type or 'unknown'}', "
                "which is not viewable (only images and text files are supported)."
            )

        # The URL is pre-signed, so use a plain client without Freshdesk auth.
        # Error messages never include the URL: it carries the S3 signature.
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as dl:
                resp = await dl.get(att["attachment_url"])
        except httpx.HTTPError as e:
            return f"Attachment '{name}': download failed ({type(e).__name__})."
        if resp.status_code >= 400:
            return f"Attachment '{name}': download failed with HTTP {resp.status_code}."
        data = resp.content
        if len(data) > MAX_ATTACHMENT_BYTES:
            return f"Attachment '{name}' is over the 5 MB limit; it was not returned."

        if is_image:
            return Image(data=data, format=content_type.split("/", 1)[1])
        text = data.decode(resp.encoding or "utf-8", errors="replace")
        if len(text) > MAX_ATTACHMENT_TEXT_CHARS:
            text = text[:MAX_ATTACHMENT_TEXT_CHARS] + "\n... [truncated]"
        return text

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True), structured_output=False)
    async def get_ticket_inline_images(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID.")],
        image_index: Annotated[
            Optional[int],
            Field(description="Index from the listing to view. Omit to list the images."),
        ] = None,
    ) -> Image | str | list[Image | str]:
        """List or view images pasted inline into a ticket's messages.

        Use when a customer pasted screenshots into the ticket description or a
        reply: those are <img> tags in the message HTML, not attachments, so
        get_ticket_attachment can't see them. Call first without image_index to get
        a numbered list (alt text and where each appears), then call again with
        image_index to view one. Repeated quotes of the same image are listed once.
        Images over 5 MB and SVGs are not returned.

        Args:
            ticket_id: The Freshdesk ticket ID.
            image_index: Optional 0-based index from the listing. Omit to list images.
        """
        domain_host = f"{client.FRESHDESK_DOMAIN}.freshdesk.com".lower()
        async with client._client() as c:
            ticket = cast(dict, client._handle_response(await c.get(f"/tickets/{ticket_id}")))
            convos = await _fetch_all_conversations(c, ticket_id)
        images, skipped = _collect_inline_images(ticket, convos, f"https://{domain_host}/")

        notes = []
        if skipped["data"] or skipped["cid"] or skipped["other"]:
            notes.append(
                f"Skipped {skipped['data']} data: URI(s), {skipped['cid']} cid: "
                f"reference(s), {skipped['other']} other non-http(s) src."
            )
        if skipped["duplicate"]:
            n = skipped["duplicate"]
            notes.append(f"{n} quoted duplicate{'s' if n != 1 else ''} hidden.")

        if image_index is None:
            if not images:
                return " ".join([f"No inline images found on ticket {ticket_id}."] + notes)
            lines = [f"Found {len(images)} inline image(s) on ticket {ticket_id}:"]
            for i, img in enumerate(images):
                extra = f", data-id {img['data_id']}" if img["data_id"] else ""
                if img["copies"]:
                    c = img["copies"]
                    extra += f" (+{c} quoted duplicate{'s' if c != 1 else ''} hidden)"
                lines.append(f"[{i}] alt={img['alt'] or '(none)'!r} in {img['where']}{extra}")
            lines += notes
            lines.append("Call again with image_index=N to view one.")
            return "\n".join(lines)

        if not 0 <= image_index < len(images):
            raise ValueError(
                f"image_index {image_index} is out of range: ticket {ticket_id} has "
                f"{len(images)} inline image(s)"
                + (f" (valid: 0-{len(images) - 1})." if images else ".")
            )
        img = images[image_index]
        url = img["url"]
        label = f"Image [{image_index}] alt={img['alt'] or '(none)'!r}"

        # Error messages never include the URL: it carries an access token.
        try:
            dl = await _download_capped(url)
            method = "without auth"
            if dl.status in (401, 403):
                parsed = urlparse(url)
                if parsed.scheme != "https" or (parsed.hostname or "").lower() != domain_host:
                    return (
                        f"{label}: download returned HTTP {dl.status} without auth. Not "
                        f"retrying with credentials: host '{parsed.hostname}' is not your "
                        "Freshdesk domain, and the API key is only sent there over https."
                    )
                first_status = dl.status
                api_key = cast(str, client.FRESHDESK_API_KEY)
                dl = await _download_capped(url, auth=(api_key, "X"))
                method = f"with Freshdesk auth (HTTP {first_status} without auth first)"
                if 300 <= dl.status < 400 and dl.location:
                    # Follow the redirect WITHOUT credentials.
                    dl = await _download_capped(urljoin(url, dl.location))
                    method += ", then redirect followed without auth"
        except httpx.HTTPError as e:
            return f"{label}: download failed ({type(e).__name__})."

        if dl.status >= 400:
            return f"{label}: download failed with HTTP {dl.status} ({method})."
        if dl.data is None:
            return f"{label} is over the 5 MB limit; it was not returned."
        ctype = dl.content_type.split(";")[0].strip().lower()
        if not ctype.startswith("image/") or ctype == "image/svg+xml":
            return f"{label} has type '{ctype or 'unknown'}', which is not viewable."
        return [
            Image(data=dl.data, format=ctype.split("/", 1)[1]),
            f"{label} from {img['where']}: {len(dl.data):,} bytes, downloaded {method}.",
        ]

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def search_tickets(
        query: Annotated[
            str,
            Field(description="Freshdesk search query string (e.g. 'priority:3 AND status:2')."),
        ],
    ) -> list[dict]:
        """Search tickets using Freshdesk's query syntax.

        Use when querying tickets by specific conditional rules (e.g. priority, status, type, tag).
        Note: Freshdesk search API ONLY supports filtering by specific fields: agent_id, group_id,
        priority, status, type, created_at, updated_at, due_by, company_id, and tag.
        Searching by 'subject', 'description', or free-text is NOT supported by Freshdesk's search API
        (use list_tickets to browse tickets and filter by subject client-side instead).

        Args:
            query: A Freshdesk search query, e.g.
                '"priority:3 AND status:2"' or '"type:\'Incident\' AND tag:\'billing\'"'.
                See https://developers.freshdesk.com/api/#filter_tickets for syntax.
                Do not include surrounding quotes beyond what the syntax needs;
                this tool will wrap the query for you.
        """
        async with client._client() as c:
            data = client._handle_response(
                await c.get("/search/tickets", params={"query": client._format_search_query(query)})
            )
        results = data.get("results", data) if isinstance(data, dict) else data
        return [client._simplify_ticket(t) for t in results]

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    async def create_ticket(
        subject: Annotated[str, Field(description="Ticket subject line.")],
        description: Annotated[
            str, Field(description="Ticket body/description (HTML or plain text).")
        ],
        email: Annotated[str, Field(description="Email address of the requester (customer).")],
        priority: Annotated[
            str, Field(description="Priority: 'low', 'medium', 'high', or 'urgent'.")
        ] = "medium",
        status: Annotated[
            str, Field(description="Status: 'open', 'pending', 'resolved', or 'closed'.")
        ] = "open",
        source: Annotated[
            str,
            Field(
                description="Source: 'email', 'portal', 'phone', 'chat', 'feedback_widget', or 'outbound_email'."
            ),
        ] = "portal",
        tags: Annotated[
            Optional[list[str]], Field(description="Optional list of tag strings.")
        ] = None,
        group_id: Annotated[
            Optional[int], Field(description="Optional group ID to assign the ticket to.")
        ] = None,
        responder_id: Annotated[
            Optional[int], Field(description="Optional agent ID to assign the ticket to.")
        ] = None,
    ) -> dict:
        """Create a new Freshdesk ticket.

        Use when creating new support tickets. To update an existing ticket, use update_ticket instead.

        Args:
            subject: Ticket subject line.
            description: Ticket body/description (HTML or plain text).
            email: Email address of the requester (customer).
            priority: One of "low", "medium", "high", "urgent".
            status: One of "open", "pending", "resolved", "closed".
            source: One of "email", "portal", "phone", "chat", "feedback_widget",
                "outbound_email".
            tags: Optional list of tag strings.
            group_id: Optional Freshdesk group ID to assign the ticket to.
            responder_id: Optional agent ID to assign the ticket to.
        """
        if priority not in client.PRIORITY_MAP:
            raise ValueError(
                f"Invalid priority '{priority}'. Use one of {list(client.PRIORITY_MAP)}"
            )
        if status not in client.STATUS_MAP:
            raise ValueError(f"Invalid status '{status}'. Use one of {list(client.STATUS_MAP)}")
        if source not in client.SOURCE_MAP:
            raise ValueError(f"Invalid source '{source}'. Use one of {list(client.SOURCE_MAP)}")

        payload: dict[str, Any] = {
            "subject": subject,
            "description": description,
            "email": email,
            "priority": client.PRIORITY_MAP[priority],
            "status": client.STATUS_MAP[status],
            "source": client.SOURCE_MAP[source],
        }
        if tags:
            payload["tags"] = tags
        if group_id is not None:
            payload["group_id"] = group_id
        if responder_id is not None:
            payload["responder_id"] = responder_id

        async with client._client() as c:
            return cast(dict, client._handle_response(await c.post("/tickets", json=payload)))

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True))
    async def update_ticket(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID to update.")],
        status: Annotated[
            Optional[str],
            Field(description="Optional new status: 'open', 'pending', 'resolved', 'closed'."),
        ] = None,
        priority: Annotated[
            Optional[str],
            Field(description="Optional new priority: 'low', 'medium', 'high', 'urgent'."),
        ] = None,
        subject: Annotated[Optional[str], Field(description="Optional new subject line.")] = None,
        tags: Annotated[
            Optional[list[str]], Field(description="Optional new list of tags (replaces existing).")
        ] = None,
        responder_id: Annotated[
            Optional[int], Field(description="Optional agent ID to (re)assign ticket to.")
        ] = None,
        group_id: Annotated[
            Optional[int], Field(description="Optional group ID to (re)assign ticket to.")
        ] = None,
    ) -> dict:
        """Update fields on an existing ticket. Only provided fields are changed.

        Use when updating fields of an existing ticket. To create a new ticket, use create_ticket.

        Args:
            ticket_id: The Freshdesk ticket ID to update.
            status: Optional new status: "open", "pending", "resolved", "closed".
            priority: Optional new priority: "low", "medium", "high", "urgent".
            subject: Optional new subject line.
            tags: Optional new list of tags (replaces existing tags).
            responder_id: Optional agent ID to (re)assign the ticket to.
            group_id: Optional group ID to (re)assign the ticket to.
        """
        payload: dict[str, Any] = {}
        if status is not None:
            if status not in client.STATUS_MAP:
                raise ValueError(f"Invalid status '{status}'. Use one of {list(client.STATUS_MAP)}")
            payload["status"] = client.STATUS_MAP[status]
        if priority is not None:
            if priority not in client.PRIORITY_MAP:
                raise ValueError(
                    f"Invalid priority '{priority}'. Use one of {list(client.PRIORITY_MAP)}"
                )
            payload["priority"] = client.PRIORITY_MAP[priority]
        if subject is not None:
            payload["subject"] = subject
        if tags is not None:
            payload["tags"] = tags
        if responder_id is not None:
            payload["responder_id"] = responder_id
        if group_id is not None:
            payload["group_id"] = group_id

        if not payload:
            raise ValueError("No fields provided to update.")

        async with client._client() as c:
            return cast(
                dict, client._handle_response(await c.put(f"/tickets/{ticket_id}", json=payload))
            )

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True))
    async def delete_ticket(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID to soft-delete.")],
    ) -> dict:
        """Delete (soft-delete) a ticket by ID. Freshdesk moves it to the trash.

        Operation is reversible via restore_ticket. To close a ticket without deleting, use update_ticket(status='closed').

        Args:
            ticket_id: The Freshdesk ticket ID to delete.
        """
        async with client._client() as c:
            return cast(dict, client._handle_response(await c.delete(f"/tickets/{ticket_id}")))

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True))
    async def restore_ticket(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID to restore.")],
    ) -> dict:
        """Restore a soft-deleted ticket from the trash.

        Use to recover soft-deleted tickets from trash. To browse active tickets, use list_tickets.

        Args:
            ticket_id: The Freshdesk ticket ID to restore.
        """
        async with client._client() as c:
            return cast(dict, client._handle_response(await c.put(f"/tickets/{ticket_id}/restore")))

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    async def add_reply(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID.")],
        body: Annotated[str, Field(description="Reply body content (HTML or plain text).")],
    ) -> dict:
        """Add a public reply to a ticket (visible to the customer).

        Use when communicating updates directly to the customer. For internal team notes, use add_private_note instead.

        Args:
            ticket_id: The Freshdesk ticket ID.
            body: The reply content (HTML or plain text).
        """
        async with client._client() as c:
            return cast(
                dict,
                client._handle_response(
                    await c.post(f"/tickets/{ticket_id}/reply", json={"body": body})
                ),
            )

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    async def add_private_note(
        ticket_id: Annotated[int, Field(description="The Freshdesk ticket ID.")],
        body: Annotated[str, Field(description="Note body content (HTML or plain text).")],
        notify_agent_ids: Annotated[
            Optional[list[int]], Field(description="Optional list of agent IDs to notify.")
        ] = None,
    ) -> dict:
        """Add a private/internal note to a ticket (not visible to the customer).

        Use for internal agent collaboration and internal documentation. For customer-visible replies, use add_reply.

        Args:
            ticket_id: The Freshdesk ticket ID.
            body: The note content (HTML or plain text).
            notify_agent_ids: Optional list of agent IDs to notify about the note.
        """
        payload: dict[str, Any] = {"body": body, "private": True}
        if notify_agent_ids:
            payload["notify_emails"] = notify_agent_ids
        async with client._client() as c:
            return cast(
                dict,
                client._handle_response(await c.post(f"/tickets/{ticket_id}/notes", json=payload)),
            )

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_ticket_fields() -> list[dict]:
        """Fetch ticket form fields metadata including custom fields and dropdown choices.

        Use to inspect field options and valid dropdown values before creating or updating tickets.
        """
        async with client._client() as c:
            return cast(list[dict], client._handle_response(await c.get("/ticket_fields")))
