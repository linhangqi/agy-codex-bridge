#!/usr/bin/env python3
"""Zero-dependency stdio MCP server wrapping local OpenAI Codex CLI with async job support.

Prevents client-side MCP tool timeouts (e.g. 180s hard limits) by running Codex in
background threads and capping each synchronous wait below the timeout threshold.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "codex-bridge", "version": "1.1.0"}
DEFAULT_WAIT_SECONDS = 120
MAX_WAIT_SECONDS = 140


def _resolve_codex_bin() -> str:
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("codex")
    if found:
        return found
    for candidate in (
        os.path.expanduser("~/.local/bin/codex"),
        "/usr/local/bin/codex",
        "/opt/homebrew/bin/codex",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "codex"


CODEX_BIN = _resolve_codex_bin()


@dataclass
class CodexJob:
    job_id: str
    cmd: list[str]
    cwd: str | None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: str = "running"  # running | completed | failed | cancelled
    returncode: int | None = None
    session_id: str | None = None
    messages: list[str] = field(default_factory=list)
    progress: list[str] = field(default_factory=list)
    raw_stdout: list[str] = field(default_factory=list)
    stderr_lines: list[str] = field(default_factory=list)
    proc: subprocess.Popen[str] | None = None
    done_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_progress(self, note: str) -> None:
        with self.lock:
            self.progress.append(note)
            if len(self.progress) > 20:
                self.progress = self.progress[-20:]

    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return round(end - self.started_at, 1)


JOBS: dict[str, CodexJob] = {}
JOBS_LOCK = threading.Lock()


def _clamp_wait(value: Any, default: int = DEFAULT_WAIT_SECONDS) -> int:
    if value is None:
        return default
    try:
        secs = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, min(secs, MAX_WAIT_SECONDS))


def _read_stderr(job: CodexJob, stream: Any) -> None:
    try:
        for line in stream:
            text = line.rstrip()
            if text:
                with job.lock:
                    job.stderr_lines.append(text)
                    if len(job.stderr_lines) > 100:
                        job.stderr_lines = job.stderr_lines[-100:]
    except Exception:
        pass


def _run_job_thread(job: CodexJob) -> None:
    try:
        proc = subprocess.Popen(
            job.cmd,
            cwd=job.cwd or None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        with job.lock:
            job.proc = proc

        stderr_thread = threading.Thread(
            target=_read_stderr, args=(job, proc.stderr), daemon=True
        )
        stderr_thread.start()

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            with job.lock:
                job.raw_stdout.append(line)
                if len(job.raw_stdout) > 200:
                    job.raw_stdout = job.raw_stdout[-200:]

            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type", "")
            if etype == "thread.started" and event.get("thread_id"):
                with job.lock:
                    job.session_id = event["thread_id"]
                job.add_progress(f"session started: {event['thread_id']}")
            elif etype == "item.started":
                item = event.get("item") or {}
                itype = item.get("type", "item")
                detail = item.get("command") or item.get("name") or itype
                job.add_progress(f"started: {str(detail)[:120]}")
            elif etype == "item.completed":
                item = event.get("item") or {}
                itype = item.get("type", "")
                if itype == "agent_message" and item.get("text"):
                    with job.lock:
                        job.messages.append(item["text"])
                    job.add_progress("agent_message received")
                elif itype:
                    job.add_progress(f"completed: {itype}")

        proc.wait()
        stderr_thread.join(timeout=2)

        with job.lock:
            job.returncode = proc.returncode
            job.finished_at = time.time()
            if job.status != "cancelled":
                job.status = "completed" if proc.returncode == 0 else "failed"
    except Exception as exc:
        with job.lock:
            job.stderr_lines.append(f"Runner exception: {exc}")
            job.returncode = -1
            job.finished_at = time.time()
            if job.status != "cancelled":
                job.status = "failed"
    finally:
        job.done_event.set()


def _start_job(
    cmd: list[str], cwd: str | None, initial_session_id: str | None = None
) -> CodexJob:
    job_id = uuid.uuid4().hex[:10]
    job = CodexJob(job_id=job_id, cmd=cmd, cwd=cwd, session_id=initial_session_id)
    with JOBS_LOCK:
        JOBS[job_id] = job
    thread = threading.Thread(target=_run_job_thread, args=(job,), daemon=True)
    thread.start()
    return job


def _format_job_snapshot(job: CodexJob) -> dict[str, Any]:
    with job.lock:
        status = job.status
        sid = job.session_id
        elapsed = job.elapsed()
        rc = job.returncode
        messages = list(job.messages)
        progress = list(job.progress[-8:])
        raw_tail = list(job.raw_stdout[-20:])
        stderr_tail = "\n".join(job.stderr_lines[-30:])

    header = [f"[job_id: {job.job_id}] [status: {status}] [elapsed: {elapsed}s]"]
    if sid:
        header.append(f"[session_id: {sid}]")
    parts = [" ".join(header)]

    if status == "running":
        if progress:
            parts.append("Recent progress:\n- " + "\n- ".join(progress))
        parts.append(
            f"Codex is still running. Call codex_wait(job_id=\"{job.job_id}\") to continue waiting without timing out."
        )
        return {
            "content": [{"type": "text", "text": "\n\n".join(parts)}],
            "isError": False,
        }

    final_text = "\n\n".join(messages).strip()
    if not final_text:
        final_text = "\n".join(raw_tail).strip() or stderr_tail.strip()
    if final_text:
        parts.append(final_text)
    if status == "failed" and stderr_tail:
        parts.append(f"[stderr]\n{stderr_tail[-1500:]}")

    return {
        "content": [{"type": "text", "text": "\n\n".join(parts) or "(no output)"}],
        "isError": status == "failed" and (rc or 1) != 0,
    }


TOOLS = [
    {
        "name": "codex_run",
        "description": (
            "Run a task with local OpenAI Codex CLI. Waits up to wait_seconds (default 120s, max 140s) "
            "and returns either the final result or a running job_id so long tasks never hit MCP timeouts. "
            "Use codex_wait(job_id) to keep waiting on running jobs."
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
                    "description": "Working directory for Codex.",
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
                "wait_seconds": {
                    "type": "integer",
                    "description": "Max seconds to wait before returning job_id (0-140, default 120). Pass 0 to start immediately in background.",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "codex_resume",
        "description": (
            "Continue an existing Codex session using its session_id. "
            "Caps synchronous wait at wait_seconds (default 120s, max 140s) and returns job_id if still running."
        ),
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
                "skip_git_repo_check": {
                    "type": "boolean",
                    "description": "Allow running outside a Git repository. Defaults to true.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "Max seconds to wait before returning job_id (0-140, default 120).",
                },
            },
            "required": ["session_id", "prompt"],
        },
    },
    {
        "name": "codex_review",
        "description": (
            "Run non-interactive Codex code review on a repository. "
            "Caps synchronous wait at wait_seconds (default 120s, max 140s) and returns job_id if still running."
        ),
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
                "wait_seconds": {
                    "type": "integer",
                    "description": "Max seconds to wait before returning job_id (0-140, default 120).",
                },
            },
        },
    },
    {
        "name": "codex_wait",
        "description": (
            "Wait for a running Codex job to finish (up to wait_seconds, default 120s, max 140s). "
            "Returns the final output when done, or current progress if still running."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The job_id returned by codex_run, codex_resume, or codex_review.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "Max seconds to wait in this call (0-140, default 120). Pass 0 to poll status immediately.",
                },
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "codex_cancel",
        "description": "Terminate a running Codex background job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The job_id to cancel.",
                },
            },
            "required": ["job_id"],
        },
    },
]


def handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    cwd = args.get("cwd") or None
    wait_seconds = _clamp_wait(args.get("wait_seconds"), DEFAULT_WAIT_SECONDS)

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
        job = _start_job(cmd, cwd)
        if wait_seconds > 0:
            job.done_event.wait(timeout=wait_seconds)
        return _format_job_snapshot(job)

    if name == "codex_resume":
        cmd = [CODEX_BIN, "exec", "resume", "--json"]
        if args.get("skip_git_repo_check", True):
            cmd.append("--skip-git-repo-check")
        cmd.extend([args["session_id"], args["prompt"]])
        job = _start_job(cmd, cwd, initial_session_id=args["session_id"])
        if wait_seconds > 0:
            job.done_event.wait(timeout=wait_seconds)
        return _format_job_snapshot(job)

    if name == "codex_review":
        cmd = [CODEX_BIN, "exec", "review", "--json"]
        if args.get("uncommitted"):
            cmd.append("--uncommitted")
        if args.get("base"):
            cmd.extend(["--base", args["base"]])
        if args.get("prompt"):
            cmd.append(args["prompt"])
        job = _start_job(cmd, cwd)
        if wait_seconds > 0:
            job.done_event.wait(timeout=wait_seconds)
        return _format_job_snapshot(job)

    if name == "codex_wait":
        job_id = args["job_id"]
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            return {
                "content": [{"type": "text", "text": f"Job not found: {job_id}"}],
                "isError": True,
            }
        if wait_seconds > 0 and not job.done_event.is_set():
            job.done_event.wait(timeout=wait_seconds)
        return _format_job_snapshot(job)

    if name == "codex_cancel":
        job_id = args["job_id"]
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            return {
                "content": [{"type": "text", "text": f"Job not found: {job_id}"}],
                "isError": True,
            }
        with job.lock:
            job.status = "cancelled"
            proc = job.proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        job.done_event.set()
        return _format_job_snapshot(job)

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
