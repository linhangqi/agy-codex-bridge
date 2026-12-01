# Codex Bridge Routing Rules

When delegating work to OpenAI Codex (via the `codex-bridge` plugin):

- **Quick / lightweight tasks** (asking Codex for a second opinion, quick code review via `codex_review`, small targeted check, or multi-turn Q&A where short answers are expected): call the `codex-bridge` MCP tools (`codex_run`, `codex_resume`, `codex_review`) directly. If a tool returns `[status: running]` with a `job_id`, call `codex_wait(job_id=...)` to finish waiting without hitting MCP timeouts.
- **Medium / heavy / high-control tasks** (multi-file coding projects, refactoring, debugging with large logs, parallel tasks, high-control image-generation scripts/pipelines, or anything that would bloat the main conversation context): invoke the `codex-worker` subagent via `invoke_subagent` so intermediate output stays isolated and only a concise summary returns.
