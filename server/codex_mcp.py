#!/usr/bin/env python3
"""Minimal zero-dependency stdio MCP server wrapping the local OpenAI Codex CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "codex-bridge", "version": "1.0.0"}


def _resolve_codex_bin() -> str:
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("codex")
    if found:
        return found
    for candidate in ("/Users/lin/.local/bin/codex", os.path.expanduser("~/.local/bin/codex"), "/usr/local/bin/codex", "/opt/homebrew/bin/codex"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "codex"


CODEX_BIN = _resolve_codex_bin()

TOOLS = [
    {
        "name": "codex_run",
        "description": (
            "Run a task or question with local OpenAI Codex CLI and return the final "
            "response plus a session_id for follow-up via codex_resume."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Instruction or question for Codex.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory for Codex. Defaults to current process cwd.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "description": "Sandbox policy. Defaults to read-only.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override (passed via -c model=...).",
                },
                "skip_git_repo_check": {
                    "type": "boolean",
                    "description": "Allow running outside a Git repository. Defaults to true.",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "codex_resume",
        "description": "Continue an existing Codex session using its session_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "The session_id (thread_id) returned by codex_run.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Follow-up instruction or question.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory.",
                },
            },
            "required": ["session_id", "prompt"],
        },
    },
    {
        "name": "codex_review",
        "description": "Run non-interactive Codex code review on a repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Repository directory to review.",
                },
                "base": {
                    "type": "string",
                    "description": "Optional base branch/commit to diff against.",
                },
                "uncommitted": {
                    "type": "boolean",
                    "description": "Review uncommitted working tree changes.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Optional extra review focus.",
                },
            },
        },
    },
]


def _run_codex_jsonl(cmd: list[str], cwd: str | None) -> tuple[int, str | None, str, str]:
    """Execute a codex exec command with --json and extract session_id and final message."""
    proc = subprocess.run(
        cmd,
        cwd=cwd or None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=600,
    )
    session_id: str | None = None
    messages: list[str] = []

    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if event.get("type") == "thread.started" and event.get("thread_id"):
            session_id = event["thread_id"]
        elif event.get("type") == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                messages.append(item["text"])

    final_text = "\n\n".join(messages).strip()
    if not final_text:
        final_text = proc.stdout.strip() or proc.stderr.strip()
    return proc.returncode, session_id, final_text, proc.stderr.strip()


def _format_tool_result(
    returncode: int, session_id: str | None, text: str, stderr: str
) -> dict[str, Any]:
    parts: list[str] = []
    if session_id:
        parts.append(f"[session_id: {session_id}]")
    if text:
        parts.append(text)
    if returncode != 0 and stderr:
        parts.append(f"[stderr]\n{stderr[-1500:]}")
    return {
        "content": [{"type": "text", "text": "\n\n".join(parts) or "(no output)"}],
        "isError": returncode != 0,
    }


def handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    cwd = args.get("cwd") or None

    if name == "codex_run":
        cmd = [CODEX_BIN, "exec", "--json"]
        sandbox = args.get("sandbox") or "read-only"
        cmd.extend(["-s", sandbox])
        if args.get("skip_git_repo_check", True):
            cmd.append("--skip-git-repo-check")
        if args.get("model"):
            cmd.extend(["-c", f'model="{args["model"]}"'])
        if cwd:
            cmd.extend(["-C", cwd])
        cmd.append(args["prompt"])
        rc, sid, text, err = _run_codex_jsonl(cmd, cwd)
        return _format_tool_result(rc, sid, text, err)

    if name == "codex_resume":
        cmd = [CODEX_BIN, "exec", "resume", "--json"]
        if args.get("skip_git_repo_check", True):
            cmd.append("--skip-git-repo-check")
        cmd.extend([args["session_id"], args["prompt"]])
        rc, sid, text, err = _run_codex_jsonl(cmd, cwd)
        return _format_tool_result(rc, sid or args["session_id"], text, err)

    if name == "codex_review":
        cmd = [CODEX_BIN, "exec", "review", "--json"]
        if args.get("uncommitted"):
            cmd.append("--uncommitted")
        if args.get("base"):
            cmd.extend(["--base", args["base"]])
        if args.get("prompt"):
            cmd.append(args["prompt"])
        rc, sid, text, err = _run_codex_jsonl(cmd, cwd)
        return _format_tool_result(rc, sid, text, err)

    raise ValueError(f"Unknown tool: {name}")


def send_response(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"Invalid JSON input: {exc}\n")
            continue

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if req_id is None:
            continue

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = handle_tool_call(
                    params.get("name", ""), params.get("arguments") or {}
                )
            else:
                send_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
                continue

            send_response({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            send_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )


if __name__ == "__main__":
    main()
