# agy-codex-bridge

An **Antigravity** native plugin that turns your local **OpenAI Codex CLI** into both:
1. **Direct MCP Tools** (`codex_run`, `codex_resume`, `codex_review`, `codex_wait`, `codex_cancel`) for fast, low-overhead questions, reviews, and multi-turn follow-ups.
2. **An Isolated Subagent** (`codex-worker`) for heavy, long-running, or high-control coding projects and image-generation pipelines—keeping noisy logs out of the main conversation context.

## Features

- **Timeout-proof background execution**: Every Codex run executes in a background thread and caps each synchronous wait at 120s (max 140s), returning a `job_id` + live progress instead of hitting Antigravity's 3-minute MCP timeout. Call `codex_wait(job_id)` to keep waiting on arbitrarily long tasks.
- **Zero external dependencies**: Pure Python 3 standard-library stdio MCP server (`server/codex_mcp.py`).
- **Auto-routing rules**: Built-in `rules/AGENTS.md` guides Antigravity to choose MCP for quick tasks and `codex-worker` for heavy or high-control tasks.
- **Session continuity**: Automatically extracts Codex `thread_id` as `session_id` for seamless follow-up via `codex_resume`.

## Prerequisites

- [Antigravity](https://antigravity.google)
- Local `codex` CLI installed and authenticated (`codex login`)
- Python 3.9+

## Install

Clone directly into Antigravity's global plugins directory:

```bash
git clone https://github.com/linhangqi/agy-codex-bridge.git ~/.gemini/config/plugins/codex-bridge
```

Antigravity automatically discovers plugins in `~/.gemini/config/plugins/`. You can toggle **Codex Bridge** on or off anytime in **Customizations > Plugins**.

> Note: If `codex` is installed in a non-standard path, set `CODEX_BIN` in your environment or in `mcp_config.json`.

## License

MIT
