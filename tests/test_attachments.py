from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from mcp.server.mcpserver import Image

from freshdesk_mcp.server import mcp

RealAsyncClient = httpx.AsyncClient

get_ticket_attachment = mcp._tool_manager._tools["get_ticket_attachment"].fn

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

TICKET = {
    "id": 45498,
    "attachments": [
        {
            "id": 1,
            "name": "screenshot.png",
            "content_type": "image/png",
            "size": len(PNG_BYTES),
            "attachment_url": "https://s3.example.com/screenshot.png?sig=abc",
        },
        {
            "id": 3,
            "name": "huge.png",
            "content_type": "image/png",
            "size": 6 * 1024 * 1024,
            "attachment_url": "https://s3.example.com/huge.png?sig=abc",
        },
        {
            "id": 5,
            "name": "diagram.svg",
            "content_type": "image/svg+xml",
            "size": 100,
            "attachment_url": "https://s3.example.com/diagram.svg?sig=abc",
        },
        {
            "id": 6,
            "name": "expired.png",
            "content_type": "image/png",
            "size": 100,
            "attachment_url": (
                "https://s3.amazonaws.com/cdn.freshdesk.com/data/expired.png"
                "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIAEXAMPLE"
                "&X-Amz-Expires=300&X-Amz-Signature=deadbeef"
            ),
        },
        {
            "id": 4,
            "name": "archive.zip",
            "content_type": "application/zip",
            "size": 100,
            "attachment_url": "https://s3.example.com/archive.zip?sig=abc",
        },
    ],
}

CONVERSATIONS = [
    {
        "id": 900,
        "attachments": [
            {
                "id": 2,
                "name": "logs.txt",
                "content_type": "text/plain; charset=utf-8",
                "size": 11,
                "attachment_url": "https://s3.example.com/logs.txt?sig=abc",
            }
        ],
    }
]


def _json_response(payload):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = payload
    return resp


@pytest.fixture
def freshdesk_api(mock_httpx_client):
    """Mock the Freshdesk ticket and conversations endpoints."""

    async def fake_get(path, **kwargs):
        if path == "/tickets/45498":
            return _json_response(TICKET)
        if path == "/tickets/45498/conversations":
            return _json_response(CONVERSATIONS)
        raise AssertionError(f"Unexpected Freshdesk call: {path}")

    mock_httpx_client.get.side_effect = fake_get
    return mock_httpx_client


@pytest.fixture
def s3_download():
    """Mock the plain httpx.AsyncClient used to download from the signed URL."""
    downloads = {
        "https://s3.example.com/screenshot.png?sig=abc": PNG_BYTES,
        "https://s3.example.com/logs.txt?sig=abc": b"hello world",
    }
    dl_client = AsyncMock()

    async def fake_download(url):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = downloads[url]
        resp.encoding = "utf-8"
        resp.raise_for_status = MagicMock()
        return resp

    dl_client.get.side_effect = fake_download
    ctor = MagicMock()
    ctor.return_value.__aenter__.return_value = dl_client
    with patch("freshdesk_mcp.tools.tickets.httpx.AsyncClient", ctor):
        yield ctor, dl_client


async def test_image_attachment_returns_image(freshdesk_api, s3_download):
    ctor, dl_client = s3_download
    result = await get_ticket_attachment(45498, 1)

    assert isinstance(result, Image)
    assert result.data == PNG_BYTES
    assert result.to_image_content().mime_type == "image/png"
    # Signed URL: downloaded without Freshdesk auth.
    assert "auth" not in ctor.call_args.kwargs
    dl_client.get.assert_called_once_with("https://s3.example.com/screenshot.png?sig=abc")


async def test_text_attachment_from_conversation_returns_text(freshdesk_api, s3_download):
    result = await get_ticket_attachment(45498, 2)
    assert result == "hello world"


async def test_unknown_attachment_raises(freshdesk_api, s3_download):
    with pytest.raises(ValueError, match="Attachment 999 not found"):
        await get_ticket_attachment(45498, 999)


async def test_oversized_attachment_refused(freshdesk_api, s3_download):
    _, dl_client = s3_download
    result = await get_ticket_attachment(45498, 3)
    assert isinstance(result, str)
    assert "over the 5 MB limit" in result
    dl_client.get.assert_not_called()


async def test_unsupported_type_not_downloaded(freshdesk_api, s3_download):
    _, dl_client = s3_download
    result = await get_ticket_attachment(45498, 4)
    assert "not viewable" in result
    dl_client.get.assert_not_called()


async def test_download_403_does_not_leak_signed_url(freshdesk_api):
    """A failed signed download reports status + name only, never the URL."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")

    def factory(*args, **kwargs):
        return RealAsyncClient(*args, transport=httpx.MockTransport(handler), **kwargs)

    with patch("freshdesk_mcp.tools.tickets.httpx.AsyncClient", side_effect=factory):
        result = await get_ticket_attachment(45498, 6)

    assert len(requests) == 1 and "X-Amz-Signature" in str(requests[0].url)
    assert result == "Attachment 'expired.png': download failed with HTTP 403."
    assert "X-Amz" not in result
    # Case-sensitive: "HTTP 403" is the status; "http" would be a URL scheme.
    assert "http" not in result
    assert "://" not in result


async def test_svg_not_viewable(freshdesk_api, s3_download):
    _, dl_client = s3_download
    result = await get_ticket_attachment(45498, 5)
    assert isinstance(result, str)
    assert "not viewable" in result
    dl_client.get.assert_not_called()


async def test_attachment_on_second_conversation_page(mock_httpx_client, s3_download):
    """Conversations are paged at 100; an attachment on page 2 must be found."""
    page1 = [{"id": 1000 + i, "attachments": []} for i in range(100)]
    page2 = CONVERSATIONS
    conversation_pages = []

    async def fake_get(path, params=None, **kwargs):
        if path == "/tickets/45498":
            return _json_response({"id": 45498, "attachments": []})
        if path == "/tickets/45498/conversations":
            conversation_pages.append(params)
            return _json_response(page1 if params["page"] == 1 else page2)
        raise AssertionError(f"Unexpected Freshdesk call: {path}")

    mock_httpx_client.get.side_effect = fake_get

    result = await get_ticket_attachment(45498, 2)
    assert result == "hello world"
    assert conversation_pages == [
        {"page": 1, "per_page": 100},
        {"page": 2, "per_page": 100},
    ]
