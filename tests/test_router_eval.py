"""Offline semantic router Recall@K evaluation for freshdesk-mcp."""

import os

import pytest

from freshdesk_mcp.server import mcp

GOLDEN_QUERIES = [
    ("list open high priority support tickets", "list_tickets"),
    ("get full details and conversation thread of a ticket", "get_ticket"),
    ("download and view a screenshot image attached to a ticket", "get_ticket_attachment"),
    ("view inline screenshots pasted into a ticket body", "get_ticket_inline_images"),
    ("create a new customer support ticket", "create_ticket"),
    ("send a public reply to the customer on a ticket", "add_reply"),
    ("add an internal private note for agents on a ticket", "add_private_note"),
    ("search customer contacts by email address", "search_contacts"),
    ("list customer company accounts", "list_companies"),
    ("log time spent working on a ticket", "create_time_entry"),
    ("search knowledge base solution articles", "search_solution_articles"),
    ("list support agents", "list_agents"),
]

TOP_K = 5
MIN_RECALL = 0.90


@pytest.mark.asyncio
async def test_router_recall_at_k():
    """Verify semantic tool routing surfaces expected tools within top-K results."""
    pytest.importorskip("fastembed")
    from freshdesk_mcp.router import ToolRouter

    try:
        router = ToolRouter()
    except Exception as exc:
        if os.environ.get("CI") or os.environ.get("REQUIRE_ROUTER_EVAL"):
            raise
        pytest.skip(f"FastEmbed model unavailable offline: {exc}")

    tools = await mcp.list_tools()
    router.index([(t.name, (t.description or t.name)[:200]) for t in tools])

    hits = 0
    misses = []
    for query, expected in GOLDEN_QUERIES:
        results = router.search(query, top_k=TOP_K)
        if expected in results:
            hits += 1
        else:
            misses.append((query, expected, results))

    recall = hits / len(GOLDEN_QUERIES)
    assert recall >= MIN_RECALL, (
        f"Router Recall@{TOP_K} = {recall:.0%} ({hits}/{len(GOLDEN_QUERIES)}) "
        f"< {MIN_RECALL:.0%}; misses: {misses}"
    )
