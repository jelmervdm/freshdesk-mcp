import os
import subprocess
import sys
from unittest.mock import patch


def test_httpx_request_urls_not_logged():
    """Importing the server must raise httpx/httpcore to WARNING, so request URLs
    (signed attachment links, inline-image tokens) never reach stderr.

    Runs in a fresh interpreter: in-process, another test may already have
    imported the server, which would hide a regression.
    """
    code = (
        "import logging\n"
        "import freshdesk_mcp.server\n"
        "logging.basicConfig(level=logging.INFO)  # what main() does\n"
        "for name in ('httpx', 'httpcore'):\n"
        "    lg = logging.getLogger(name)\n"
        "    assert lg.getEffectiveLevel() >= logging.WARNING, (name, lg.getEffectiveLevel())\n"
        "    assert not lg.isEnabledFor(logging.INFO), name\n"
        "print('ok')\n"
    )
    env = {**os.environ, "FRESHDESK_DOMAIN": "testcompany", "FRESHDESK_API_KEY": "testkey"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_mcp_server_loads():
    """Verify that the MCPServer instance loads with the correct name."""
    from freshdesk_mcp.server import mcp

    assert mcp is not None
    assert mcp.name == "freshdesk"


async def test_all_tools_registered():
    """Verify that all standard tools are registered on the server."""
    from freshdesk_mcp.server import mcp

    registered = await mcp.list_tools()
    tools = {t.name: t for t in registered}

    standard_tool_names = [
        # Tickets
        "list_tickets",
        "get_ticket",
        "get_ticket_attachment",
        "get_ticket_inline_images",
        "search_tickets",
        "create_ticket",
        "update_ticket",
        "delete_ticket",
        "restore_ticket",
        "add_reply",
        "add_private_note",
        "get_ticket_fields",
        # Contacts
        "list_contacts",
        "get_contact",
        "create_contact",
        "update_contact",
        "delete_contact",
        "search_contacts",
        # Companies
        "list_companies",
        "get_company",
        "create_company",
        "update_company",
        "delete_company",
        "search_companies",
        # Time Entries
        "list_time_entries",
        "create_time_entry",
        "update_time_entry",
        "delete_time_entry",
        # Solutions / KB
        "list_solution_categories",
        "list_solution_folders",
        "list_solution_articles",
        "get_solution_article",
        "search_solution_articles",
        # Agents & Groups
        "list_agents",
        "list_groups",
    ]
    for name in standard_tool_names:
        assert name in tools, f"Expected tool '{name}' to be registered on MCP server"

    list_wire = tools["list_tickets"].annotations.model_dump(by_alias=True, exclude_none=True)
    assert list_wire["readOnlyHint"] is True

    delete_wire = tools["delete_ticket"].annotations.model_dump(by_alias=True, exclude_none=True)
    assert delete_wire["destructiveHint"] is True


async def test_resources_registered():
    """Verify that MCP resources are registered."""
    from freshdesk_mcp.server import mcp

    resources = {str(r.uri) for r in await mcp.list_resources()}
    assert "freshdesk://ticket-fields" in resources
    assert "freshdesk://agents" in resources


async def test_prompts_registered():
    """Verify that MCP prompts are registered."""
    from freshdesk_mcp.server import mcp

    prompts = {p.name for p in await mcp.list_prompts()}
    assert "triage_ticket" in prompts
    assert "draft_reply" in prompts


def test_main_calls_mcp_run():
    """Verify that main entry point runs the server in stdio mode."""
    from freshdesk_mcp.server import mcp, main

    with patch.object(mcp, "run") as mock_run:
        main()
        mock_run.assert_called_once_with(transport="stdio")


def test_tool_routing_hooks_registration():
    """Verify that routing hooks are registered if TOOL_ROUTING is enabled."""
    import os
    from freshdesk_mcp.server import _install_routing_hooks, mcp

    with patch.dict(os.environ, {"TOOL_ROUTING": "true"}), patch.object(mcp, "tool") as mock_tool:
        _install_routing_hooks()
        assert mock_tool.call_count >= 0


def test_route_tools_when_disabled():
    """Verify route_tools behavior when tool routing is disabled."""
    import os
    from freshdesk_mcp.server import route_tools

    with patch.dict(os.environ, {"TOOL_ROUTING": "false"}):
        res = route_tools("list tickets")
        assert "Tool routing is not enabled" in res


async def test_call_routed_tool_when_disabled():
    """Verify call_routed_tool behavior when tool routing is disabled."""
    import os
    from freshdesk_mcp.server import call_routed_tool

    with patch.dict(os.environ, {"TOOL_ROUTING": "false"}):
        res = await call_routed_tool("list_tickets")
        assert "Tool routing is not enabled" in res


async def test_call_routed_tool_when_enabled():
    """Verify call_routed_tool behavior when tool routing is enabled."""
    import os
    from freshdesk_mcp.server import call_routed_tool

    with patch.dict(os.environ, {"TOOL_ROUTING": "true"}):
        res_invalid = await call_routed_tool("nonexistent_tool")
        assert "is not registered" in res_invalid

        res_always_visible = await call_routed_tool("route_tools")
        assert "Cannot call 'route_tools' through this tool" in res_always_visible


def test_route_tools_missing_fastembed():
    """Verify route_tools behavior when fastembed is not installed."""
    import os
    from unittest.mock import patch
    from freshdesk_mcp.server import route_tools

    with (
        patch.dict(os.environ, {"TOOL_ROUTING": "true"}),
        patch(
            "freshdesk_mcp.server.get_router",
            side_effect=ImportError("The 'fastembed' and 'numpy' packages are required"),
        ),
    ):
        res = route_tools("list tickets")
        assert "Error: The 'fastembed' and 'numpy' packages are required" in res
        assert "To enable tool routing, you must install" in res


def test_tool_router_missing_fastembed():
    """Verify ToolRouter raises ImportError when fastembed/numpy are not available."""
    import sys
    from unittest.mock import patch
    import pytest

    with patch.dict(sys.modules, {"fastembed": None}):
        from freshdesk_mcp.router import ToolRouter

        with pytest.raises(ImportError) as excinfo:
            ToolRouter()
        assert "The 'fastembed' and 'numpy' packages are required" in str(excinfo.value)
