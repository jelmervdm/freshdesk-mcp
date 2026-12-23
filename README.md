# Freshdesk MCP Server

[![Docker Image](https://img.shields.io/badge/docker-ghcr.io-blue.svg)](https://github.com/jelmervdm/freshdesk-mcp)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python Version](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue.svg)](pyproject.toml)
[![TDQS Score](https://img.shields.io/badge/TDQS-5.00%2F5.00%20(Tier%20A%2B)-success.svg)](https://github.com/glama-ai/tool-definition-quality-score)
[![TQI Score](https://img.shields.io/badge/TQI-86%2F100%20(Grade%20B)-yellowgreen.svg)](https://github.com/jelmervdm/freshdesk-mcp/actions/workflows/mcp-quality.yml)
[![MCP Quality & Conformance](https://github.com/jelmervdm/freshdesk-mcp/actions/workflows/mcp-quality.yml/badge.svg)](https://github.com/jelmervdm/freshdesk-mcp/actions/workflows/mcp-quality.yml)

An MCP (Model Context Protocol) server that exposes Freshdesk helpdesk operations as tools. This allows MCP-compatible AI assistants and clients (e.g. Claude Desktop, VS Code, Cursor) to list, search, create, and manage tickets, contacts, agents, and groups directly.

> [!NOTE]
> **Maintenance Status & Looking for Co-Maintainers:** I no longer have access to a Freshdesk instance, as this was something I used in my prior job. I'm happy to continue monitoring the repository, reviewing, and incorporating community pull requests — however, if you actively use Freshdesk and are interested in helping maintain or taking over this project, please open an issue and I'd be happy to add additional maintainers!

---

## 🏆 Quality, Conformance & Benchmarking

Every push and pull request runs automated MCP quality, schema, wire-protocol, and routing checks via [`.github/workflows/mcp-quality.yml`](.github/workflows/mcp-quality.yml):

| Check | Tool / Suite | Result / Gate |
| :--- | :--- | :--- |
| **TDQS Baseline** | [`scripts/check_tdqs.py`](scripts/check_tdqs.py) | `5.00 / 5.00` (**Tier A+**, 36/36 domain tools) |
| **Tool Quality Index (TQI)** | `mcp-benchmark` (CI gate `≥ 80`) | **`86 / 100` (Grade B)** · Strictness `81%` · Density `94%` · Efficiency `84%` · `8,233` tok (`215` avg/tool) |
| **Wire Conformance & Schema Hygiene** | [`tests/test_mcp_quality.py`](tests/test_mcp_quality.py) | Real `mcp` 2.x JSON-RPC `initialize` / `tools/list` / `resources/list` / `prompts/list` / `tools/call` round-trips, zero leaked internal params, 100% param descriptions, token budget ceiling |
| **Semantic Router Eval** | [`tests/test_router_eval.py`](tests/test_router_eval.py) | FastEmbed golden query suite (**Recall@5 ≥ 90%**) |

<details>
<summary>TDQS Baseline Scorecard (36 domain tools)</summary>

```text
---------------- SCORECARD METRICS ----------------
Tools Evaluated              : 36
Behavioral Annotations      : 36 / 36 (100.0%)
100% Parameter Descriptions : 36 / 36 (100.0%)
Usage Guidelines (Docstrings): 36 / 36 (100.0%)
Overall TDQS Score           : 5.00 / 5.00
TDQS Quality Tier            : Tier A+
========================================================
```

</details>

---

## Features

- **Ticket Management**: Create, list, search, view, update, delete, restore tickets, add replies, add private notes, view file attachments (`get_ticket_attachment`) and pasted inline images (`get_ticket_inline_images`), and inspect ticket fields metadata.
- **Company Management**: Create, list, search, view, update, and delete customer companies.
- **Contact Management**: Create, list, search, view, update, and delete customer contacts.
- **Time Tracking**: List, log, update, and delete billable/non-billable time entries on tickets.
- **Solutions Knowledge Base**: Browse categories, folders, articles, and search knowledge base solutions.
- **Support Staff (Agents & Groups)**: List agents and ticket assignment groups.
- **Raw API Access**: Execute arbitrary REST API v2 requests (`raw_api_request`) supporting GET, POST, PUT, DELETE, and PATCH methods with path normalization.
- **MCP Resources & Prompts**: Dynamic resources (`freshdesk://ticket-fields`, `freshdesk://agents`) and workflow prompt templates (`triage_ticket`, `draft_reply`).
- **Async HTTP Client**: Non-blocking `httpx.AsyncClient` context for fast, efficient API calls.
- **Tool Routing**: Enable semantic search routing (`TOOL_ROUTING=true`) to dramatically reduce LLM context usage.
- **ContextForge Gateway Support**: Integrated SSE gateway to expose standard MCP servers as SSE interfaces.

---

## Getting Started

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `FRESHDESK_DOMAIN` | The subdomain of your Freshdesk instance (e.g. `yourcompany` from `yourcompany.freshdesk.com`). | (Required) |
| `FRESHDESK_API_KEY` | Your Freshdesk API key (found under Profile Settings -> API Key). | (Required) |
| `TOOL_ROUTING` | Set to `true` to enable semantic tool routing (only registers 2 base tools). | `false` |
| `ENABLE_CONTEXTFORGE_GATEWAY` | Run the server through an SSE gateway instead of stdio. | `false` |
| `GATEWAY_PORT` | The port ContextForge Gateway binds to. | `8000` |

---

## Client Integration

### VS Code & Antigravity IDE MCP Configuration

Create a `.vscode/mcp.json` file in your workspace (or add to your IDE's MCP settings):

#### Option 1: Docker / Podman

Podman is fully supported on Fedora/RHEL and works as a rootless drop-in replacement for Docker:

```json
{
  "mcpServers": {
    "freshdesk": {
      "command": "podman",
      "args": [
        "run",
        "-i",
        "--rm",
        "--pull=newer",
        "-e", "FRESHDESK_DOMAIN",
        "-e", "FRESHDESK_API_KEY",
        "-e", "TOOL_ROUTING",
        "ghcr.io/jelmervdm/freshdesk-mcp:latest"
      ],
      "env": {
        "FRESHDESK_DOMAIN": "yourcompany",
        "FRESHDESK_API_KEY": "your_api_key_here",
        "TOOL_ROUTING": "false"
      }
    }
  }
}
```

> **Tip for Docker vs Podman**: Simply replace `"command": "podman"` with `"command": "docker"` if using standard Docker or the `podman-docker` alias. Always use `-i` (interactive stdin) and **never** `-t` (TTY), as TTY mode appends carriage returns (`\r\n`) that disrupt JSON-RPC communication over stdio.

#### Option 2: Python / `uv` execution

If you prefer to run directly from source or via `uv` without containers:

**Via `uvx` (from PyPI):**
```json
{
  "mcpServers": {
    "freshdesk": {
      "command": "uvx",
      "args": ["freshdesk-mcp-server"],
      "env": {
        "FRESHDESK_DOMAIN": "yourcompany",
        "FRESHDESK_API_KEY": "your_api_key_here",
        "TOOL_ROUTING": "false"
      }
    }
  }
}
```

> **Note on Tool Routing**: If enabling `"TOOL_ROUTING": "true"`, specify the `[router]` extra in `args`:
> `["--from", "freshdesk-mcp-server[router]", "freshdesk-mcp-server"]`

**Via `uvx` (directly from GitHub repository):**
```json
{
  "mcpServers": {
    "freshdesk": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/jelmervdm/freshdesk-mcp.git", "freshdesk-mcp-server"],
      "env": {
        "FRESHDESK_DOMAIN": "yourcompany",
        "FRESHDESK_API_KEY": "your_api_key_here",
        "TOOL_ROUTING": "false"
      }
    }
  }
}
```

> **Note on Tool Routing**: If enabling `"TOOL_ROUTING": "true"`, fetch the package with the `[router]` extra. Update the `args` array to:
> `["--from", "freshdesk-mcp-server[router] @ git+https://github.com/jelmervdm/freshdesk-mcp.git", "freshdesk-mcp-server"]`

**Via `uv` (local workspace directory):**
```json
{
  "mcpServers": {
    "freshdesk": {
      "command": "uv",
      "args": ["--directory", "/path/to/freshdesk-mcp", "run", "freshdesk-mcp-server"],
      "env": {
        "FRESHDESK_DOMAIN": "yourcompany",
        "FRESHDESK_API_KEY": "your_api_key_here",
        "TOOL_ROUTING": "false"
      }
    }
  }
}
```

> **Note on Tool Routing**: If enabling `"TOOL_ROUTING": "true"`, run with `--extra router`:
> `["--directory", "/path/to/freshdesk-mcp", "run", "--extra", "router", "freshdesk-mcp-server"]`

**Via `pip` / `uv tool` (editable or global install):**

Install locally:
```bash
# Standard installation
pip install -e .
# Or via uv tool:
uv tool install freshdesk-mcp-server

# With tool routing enabled (fastembed & numpy):
pip install -e ".[router]"
# Or via uv tool:
uv tool install "freshdesk-mcp-server[router]"
```

Then configure the server:
```json
{
  "mcpServers": {
    "freshdesk": {
      "command": "freshdesk-mcp-server",
      "env": {
        "FRESHDESK_DOMAIN": "yourcompany",
        "FRESHDESK_API_KEY": "your_api_key_here",
        "TOOL_ROUTING": "false"
      }
    }
  }
}
```

---

## Semantic Tool Routing

When your MCP server has many tools, it can consume a large amount of LLM context window. To solve this, you can enable `TOOL_ROUTING=true`.

When enabled, only 2 tools are exposed to the LLM:
1. `route_tools` - Search for relevant tools using a natural language query (e.g. *"find tools to reply to tickets"*).
2. `call_routed_tool` - Invoke one of the discovered/activated tools.

This uses a local CPU embedding model (`fastembed` with `BAAI/bge-small-en-v1.5`) to perform similarity search in 5-10ms.

### Router Dependencies & Environment Setup

Semantic tool routing requires optional dependencies (`fastembed` and `numpy`). Ensure your setup installs these dependencies:

| Environment | Command / Configuration |
|---|---|
| **Docker / Podman** | Pre-installed in the container image out of the box. |
| **`uvx` (PyPI)** | `"args": ["--from", "freshdesk-mcp-server[router]", "freshdesk-mcp-server"]` |
| **`uvx` (GitHub)** | `"args": ["--from", "freshdesk-mcp-server[router] @ git+https://github.com/jelmervdm/freshdesk-mcp.git", "freshdesk-mcp-server"]` |
| **`uv run` (Local Workspace)** | `uv run --extra router freshdesk-mcp-server` |
| **`uv tool install`** | `uv tool install "freshdesk-mcp-server[router]"` |
| **`pip`** | `pip install ".[router]"` or `pip install "freshdesk-mcp-server[router]"` |

If `TOOL_ROUTING=true` is set without the `[router]` extra installed, `route_tools` will safely return a descriptive error message guiding the user to reinstall with the `router` extra.

---

## Local Development

### Installation

Clone the repository and install it in editable mode with development and router dependencies:

```bash
pip install -e ".[dev,router]"
```

### Running Tests

Run the test suite using `pytest`:

```bash
pytest tests/ -v
```

### Linting and Typing

Run style and static analysis checks:

```bash
flake8 src/
mypy src/
```

### Containerization

Build the Docker image locally:

```bash
docker build -t freshdesk-mcp:latest .
```

Run via Docker Compose:

```bash
docker-compose up -d
```

---

## License

This project is licensed under the Apache License, Version 2.0. See the [LICENSE](LICENSE) file for details.
