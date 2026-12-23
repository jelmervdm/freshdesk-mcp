import logging
import os
from typing import Annotated, Any, Optional

from pydantic import Field
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations

from freshdesk_mcp import resources, prompts
from freshdesk_mcp.router import get_router
from freshdesk_mcp.tools import (
    tickets,
    contacts,
    agents,
    companies,
    time_entries,
    solutions,
    raw_api,
)

logger = logging.getLogger(__name__)

# httpx/httpcore log every request URL at INFO. Those URLs include signed
# attachment links and inline-image tokens, so keep them out of stderr.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

mcp = MCPServer("freshdesk")

# Register all domain-specific modules, resources, and prompts
tickets.register(mcp)
contacts.register(mcp)
agents.register(mcp)
companies.register(mcp)
time_entries.register(mcp)
solutions.register(mcp)
raw_api.register(mcp)
resources.register(mcp)
prompts.register(mcp)


# ---------------------------------------------------------------------------
# Tool Routing
# ---------------------------------------------------------------------------

_ALWAYS_VISIBLE = {"route_tools", "call_routed_tool"}
_active_tools: dict[str, Any] = {}
_router_indexed = False


def _is_routed_mode() -> bool:
    return os.environ.get("TOOL_ROUTING", "").lower() in ("1", "true", "yes")


def _all_tools() -> list[Any]:
    """Return every registered tool (bypasses filtering)."""
    tm = mcp._tool_manager  # type: ignore[attr-defined]
    return list(tm._tools.values())  # type: ignore[attr-defined]


def _ensure_router_indexed() -> None:
    """Lazily initialise the router and build the embedding index."""
    global _router_indexed
    if _router_indexed:
        return

    router = get_router()
    if router is None:
        return

    all_tools = _all_tools()
    tool_pairs = [(t.name, (t.description or t.name)[:200]) for t in all_tools]
    router.index(tool_pairs)
    _router_indexed = True


def _filtered_list_tools() -> list[Any]:
    """Return only the base tools (static)."""
    tm = mcp._tool_manager  # type: ignore[attr-defined]
    return [t for t in tm._tools.values() if t.name in _ALWAYS_VISIBLE]  # type: ignore[attr-defined]


def _tool_summary(tool: Any) -> str:
    """Compact one-line summary: name(params) — description."""
    params = tool.parameters or {}
    props = params.get("properties", {})
    required = set(params.get("required", []))
    parts = []
    for pname, pinfo in props.items():
        if pname == "ctx":
            continue
        typ = pinfo.get("type", "any")
        suffix = "" if pname in required else "?"
        parts.append(f"{pname}: {typ}{suffix}")
    sig = ", ".join(parts)
    desc = (tool.description or "").split("\n")[0][:120]
    return f"{tool.name}({sig}) — {desc}"


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def route_tools(
    query: Annotated[
        str,
        Field(description="Natural-language description of what you want to do (e.g. 'list all tickets')."),
    ],
) -> str:
    """Find tools relevant to your task. Call this FIRST, then use call_routed_tool to invoke them.

    Returns a list of matching tool names with their parameters. Pass the
    exact tool name and a JSON arguments object to call_routed_tool.

    Args:
        query: Natural-language description of what you want to do (e.g. "list all tickets").
    """
    global _active_tools

    if not _is_routed_mode():
        return "Tool routing is not enabled. All tools are already visible."

    try:
        _ensure_router_indexed()
    except ImportError as e:
        logger.error("Failed to initialize tool router: %s", e)
        return (
            f"Error: {e}\n\n"
            "To enable tool routing, you must install the server with the 'router' optional dependencies.\n"
            "If you are configuring this server in Claude Desktop, use one of the following commands:\n\n"
            "1. Via uvx directly:\n"
            '   uvx --from "freshdesk-mcp-server[router] @ git+https://github.com/jelmervdm/freshdesk-mcp.git" freshdesk-mcp-server\n\n'
            "2. Via uv run in a local repository clone:\n"
            "   uv run --extra router freshdesk-mcp-server"
        )

    router = get_router()
    if router is None:
        return "Router failed to initialise."

    results = router.search(query)

    # Build name → tool mapping for the activated set
    tm = mcp._tool_manager  # type: ignore[attr-defined]
    _active_tools = {
        name: tm._tools[name]  # type: ignore[attr-defined]
        for name in results
        if name in tm._tools  # type: ignore[attr-defined]
    }

    logger.info("route_tools(%r) → %d tools activated", query, len(_active_tools))

    lines = [
        f"Found {len(_active_tools)} tools. Use call_routed_tool(name, arguments) to invoke one:\n"
    ]
    for tool in _active_tools.values():
        lines.append(f"  {_tool_summary(tool)}")
    return "\n".join(lines)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))
async def call_routed_tool(
    name: Annotated[str, Field(description="Exact tool name returned by route_tools (e.g. 'list_tickets').")],
    arguments: Annotated[
        str, Field(description="JSON object string of arguments (e.g. '{\"page\": 1}').")
    ] = "{}",
    ctx: Optional[Context] = None,
) -> str:
    """Invoke a tool returned by route_tools.

    Args:
        name: Exact tool name from route_tools output (e.g. "list_tickets").
        arguments: JSON object of arguments (e.g. '{"page": 1}').
    """
    import json as _json

    if not _is_routed_mode():
        return "Tool routing is not enabled."

    if name in _ALWAYS_VISIBLE:
        return f"Cannot call '{name}' through this tool. Call it directly."

    tm = mcp._tool_manager  # type: ignore[attr-defined]
    if name not in tm._tools:
        return f"Tool '{name}' is not registered. Call route_tools first to find available tools."

    try:
        parsed = _json.loads(arguments) if arguments and arguments != "{}" else {}
    except _json.JSONDecodeError as e:
        return f"Invalid JSON arguments: {e}"

    result = await mcp.call_tool(name, parsed, context=ctx)
    if hasattr(result, "content"):
        texts = [c.text for c in result.content if hasattr(c, "text")]
        if texts:
            return "\n".join(texts)

    return str(result)


def _install_routing_hooks() -> None:
    """Patch MCPServer's tool manager so only the base tools are listed."""
    if not _is_routed_mode():
        logger.info("Tool routing disabled — all %d tools visible", len(mcp._tool_manager._tools))  # type: ignore[attr-defined]
        return

    logger.info("Tool routing enabled — only base tools visible")
    tm = mcp._tool_manager  # type: ignore[attr-defined]
    tm.list_tools = _filtered_list_tools  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the MCP server (stdio transport)."""
    logging.basicConfig(level=logging.INFO)
    _install_routing_hooks()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
