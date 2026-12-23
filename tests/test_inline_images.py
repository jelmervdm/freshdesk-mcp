from unittest.mock import MagicMock, patch

import httpx
import pytest
from mcp.server.mcpserver import Image

from freshdesk_mcp.server import mcp
from freshdesk_mcp.tools import tickets

get_ticket_inline_images = mcp._tool_manager._tools["get_ticket_inline_images"].fn

RealAsyncClient = httpx.AsyncClient
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
OWN = "https://testcompany.freshdesk.com"  # conftest sets FRESHDESK_DOMAIN=testcompany
INLINE = "https://attachment.freshdesk.com/inline/attachment"


def _json_response(payload):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = payload
    return resp


@pytest.fixture
def freshdesk(mock_httpx_client):
    """Return a setter for the ticket description and conversation bodies."""

    def setup(description="", bodies=()):
        convos = [{"id": 500 + i, "body": b} for i, b in enumerate(bodies)]

        async def fake_get(path, params=None, **kwargs):
            if path == "/tickets/1":
                return _json_response({"id": 1, "description": description})
            if path == "/tickets/1/conversations":
                return _json_response(convos)
            raise AssertionError(f"Unexpected Freshdesk call: {path}")

        mock_httpx_client.get.side_effect = fake_get

    return setup


@pytest.fixture
def web():
    """Route downloads through httpx.MockTransport; record every request."""
    routes: dict = {}
    log: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        url = str(request.url).split("?")[0]
        return routes[url](request)

    def factory(*args, **kwargs):
        return RealAsyncClient(*args, transport=httpx.MockTransport(handler), **kwargs)

    with patch("freshdesk_mcp.tools.tickets.httpx.AsyncClient", side_effect=factory):
        yield routes, log


def png(request):
    return httpx.Response(200, headers={"content-type": "image/png"}, content=PNG_BYTES)


async def test_lists_two_images_in_one_body(freshdesk):
    freshdesk(
        description=(
            f'<p>Look:</p><img src="{INLINE}?token=a" alt="first.png" data-id="11">'
            f'<br><img src="{INLINE}?token=b" alt="second.png" data-id="12"/>'
        )
    )
    out = await get_ticket_inline_images(1)
    assert "Found 2 inline image(s)" in out
    assert "[0] alt='first.png' in description, data-id 11" in out
    assert "[1] alt='second.png' in description, data-id 12" in out
    assert "token=" not in out  # token URLs are never shown


async def test_duplicate_quote_listed_once(freshdesk):
    original = f'<img src="{INLINE}?token=one" alt="error.png" data-id="77">'
    quoted = f'<blockquote><img src="{INLINE}?token=two" alt="error.png" data-id="77"></blockquote>'
    freshdesk(bodies=[original, "Any update?" + quoted])
    out = await get_ticket_inline_images(1)
    assert "Found 1 inline image(s)" in out
    assert "in conversation 500, data-id 77 (+1 quoted duplicate hidden)" in out
    assert "1 quoted duplicate hidden." in out


async def test_quoted_copies_with_different_data_ids_merge(freshdesk):
    """A real filename identifies the image even when each quote gets a new data-id."""
    freshdesk(
        bodies=[
            f'<img src="{INLINE}?token=1" alt="Error_Dialog.png" data-id="1">',
            f'<blockquote><img src="{INLINE}?token=2" alt="error_dialog.png" data-id="2">'
            "</blockquote>",
            f'<blockquote><img src="{INLINE}?token=3" alt="Error_Dialog.png" data-id="3">'
            "</blockquote>",
        ]
    )
    out = await get_ticket_inline_images(1)
    assert "Found 1 inline image(s)" in out
    assert "[0] alt='Error_Dialog.png' in conversation 500, data-id 1" in out
    assert "(+2 quoted duplicates hidden)" in out
    assert "2 quoted duplicates hidden." in out


async def test_generic_image_png_names_stay_separate(freshdesk):
    """Different pastes all called image.png are distinct images."""
    freshdesk(
        description=(
            f'<img src="{INLINE}?token=a" alt="image.png" data-id="10">'
            f'<img src="{INLINE}?token=b" alt="image.png" data-id="11">'
        ),
        bodies=[f'<img src="{INLINE}?token=c" alt="image.png">'],
    )
    out = await get_ticket_inline_images(1)
    assert "Found 3 inline image(s)" in out
    assert "duplicate" not in out


@pytest.mark.parametrize(
    "alt, expected",
    [
        ("error_log.png", "error_log.png"),
        ("Screenshot 2026-12-01 at 10.00.JPG", "screenshot 2026-12-01 at 10.00.jpg"),
        ("image.png", None),
        ("Image (2).PNG", None),
        ("screenshot.jpg", None),
        ("Screenshot", None),
        ("", None),
        (".png", None),
        ("report.pdf", None),
    ],
)
def test_distinctive_filename(alt, expected):
    assert tickets._distinctive_filename(alt) == expected


async def test_data_and_cid_uris_skipped(freshdesk):
    freshdesk(
        description=(
            '<img src="data:image/png;base64,iVBORw0KGgo=" alt="embedded">'
            '<img src="cid:image001.png@01DA" alt="outlook">'
            f'<img src="{INLINE}?token=c" alt="real.png">'
        )
    )
    out = await get_ticket_inline_images(1)
    assert "Found 1 inline image(s)" in out
    assert "alt='real.png'" in out
    assert "Skipped 1 data: URI(s), 1 cid: reference(s), 0 other non-http(s) src." in out


async def test_out_of_range_index(freshdesk, web):
    freshdesk(description=f'<img src="{INLINE}?token=a" alt="only.png">')
    with pytest.raises(ValueError, match=r"image_index 3 is out of range.*1 inline image\(s\)"):
        await get_ticket_inline_images(1, image_index=3)
    assert web[1] == []  # nothing downloaded


async def test_download_without_auth(freshdesk, web):
    routes, log = web
    routes[INLINE] = png
    freshdesk(description=f'<img src="{INLINE}?token=a" alt="shot.png">')
    result = await get_ticket_inline_images(1, image_index=0)
    assert isinstance(result[0], Image) and result[0].data == PNG_BYTES
    assert "downloaded without auth" in result[1]
    assert "authorization" not in log[0].headers


async def test_403_then_retry_with_auth_on_own_domain(freshdesk, web):
    routes, log = web
    url = f"{OWN}/helpdesk/attachments/55"
    routes[url] = lambda r: png(r) if "authorization" in r.headers else httpx.Response(403)
    freshdesk(description='<img src="/helpdesk/attachments/55" alt="relative.png">')
    result = await get_ticket_inline_images(1, image_index=0)
    assert isinstance(result[0], Image)
    assert "with Freshdesk auth (HTTP 403 without auth first)" in result[1]
    assert len(log) == 2
    assert "authorization" not in log[0].headers
    assert log[1].headers["authorization"].startswith("Basic ")
    assert log[1].url.host == "testcompany.freshdesk.com"


async def test_403_on_other_host_never_sends_key(freshdesk, web):
    routes, log = web
    routes[INLINE] = lambda r: httpx.Response(403)
    freshdesk(description=f'<img src="{INLINE}?token=a" alt="shot.png">')
    result = await get_ticket_inline_images(1, image_index=0)
    assert isinstance(result, str)
    assert "Not retrying with credentials" in result
    assert "token=" not in result
    assert len(log) == 1 and "authorization" not in log[0].headers


async def test_auth_retry_redirect_followed_without_auth(freshdesk, web):
    routes, log = web
    own_url = f"{OWN}/helpdesk/attachments/56"
    routes[own_url] = lambda r: (
        httpx.Response(302, headers={"location": f"{INLINE}?token=s3"})
        if "authorization" in r.headers
        else httpx.Response(401)
    )
    routes[INLINE] = png
    freshdesk(description=f'<img src="{own_url}" alt="moved.png">')
    result = await get_ticket_inline_images(1, image_index=0)
    assert isinstance(result[0], Image)
    assert "redirect followed without auth" in result[1]
    assert [str(r.url.host) for r in log] == [
        "testcompany.freshdesk.com",
        "testcompany.freshdesk.com",
        "attachment.freshdesk.com",
    ]
    assert "authorization" not in log[2].headers


async def test_svg_not_viewable(freshdesk, web):
    routes, _ = web
    routes[INLINE] = lambda r: httpx.Response(
        200, headers={"content-type": "image/svg+xml"}, content=b"<svg/>"
    )
    freshdesk(description=f'<img src="{INLINE}?token=a" alt="logo.svg">')
    result = await get_ticket_inline_images(1, image_index=0)
    assert isinstance(result, str) and "not viewable" in result
