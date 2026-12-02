"""Windows task entry point for precollection and candidate generation."""
from __future__ import annotations

import argparse
import ctypes
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path

import edition
import publish
import delivery
import lineup_recovery
import page_work


ROOT = Path(__file__).resolve().parents[2]
CHINA_TIME = timezone(timedelta(hours=8))
REQUIRED_TOOLS = {"plan", "writer_status", "select", "copy_lineup", "pack", "put", "compose", "prepare", "review", "review_inputs", "source_status"}
TRANSIENT_TYPE = {"NetworkError", "APIConnectionError", "APIConnectionTimeoutError", "ServiceUnavailableError", "RateLimitError"}
TRANSIENT_CODES = {"ETIMEDOUT", "ECONNRESET", "EAI_AGAIN", "ENETUNREACH", "UND_ERR_CONNECT_TIMEOUT", "UND_ERR_SOCKET", "EPIPE"}
_SOURCE_THREADS: dict[tuple[str, str], threading.Thread] = {}
_SOURCE_THREADS_LOCK = threading.Lock()
_SOURCE_CHECKS_STARTED: set[tuple[str, str]] = set()


class FailedRun(Exception):
    def __init__(self, message: str, *, retryable: bool = False, process_exit: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.process_exit = process_exit


class ActiveToolDeferred(FailedRun):
    """The coordinator ended, but an already-dispatched MCP operation remains alive."""


def now() -> datetime:
    return datetime.now(CHINA_TIME)


def resolve_edition(value: str | None, collect: bool) -> str:
    if value is not None:
        return edition.issue_date(value).isoformat()
    today = now().date()
    monday = today - timedelta(days=today.weekday())
    return (monday + timedelta(days=7) if collect else monday).isoformat()


def process_identity(pid: int) -> str | None:
    """Return the Windows process creation time; None means it cannot be verified."""
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                       ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
                                       ctypes.POINTER(wintypes.FILETIME)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(kernel_time), ctypes.byref(user_time)):
            return None
        return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def reconcile_interrupted(journal: "Journal", stamp: str) -> None:
    # Reconcile only proven prior lock owners. Legacy candidates qualify when
    # their recorded stage could only be reached while holding this lock.
    folder = ROOT / "schedule" / stamp
    resumed = []
    for path in folder.glob("*/run.json"):
        if path.parent == journal.path:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid, identity = data.get("owner_pid"), data.get("owner_identity")
            if data.get("status") != "running":
                continue
            # Old candidate journals only entered these stages after acquiring
            # the same edition lock; failed contenders remained at startup.
            legacy_stages = {"runtime", "mcp", "writer", "copy", "candidate",
                             "candidate_feedback", "candidate_review", "delivery", "retry_wait"}
            legacy = ("owner_pid" not in data and data.get("mode") == "candidate"
                      and data.get("stage") in legacy_stages
                      and datetime.fromisoformat(data["started_at"]) < datetime.fromisoformat(journal.data["started_at"]))
            if legacy:
                current = None
            elif data.get("lock_acquired") is not True or not isinstance(pid, int) or not identity:
                continue
            else:
                current = process_identity(pid)
            # OpenProcess failure is ambiguous (dead or inaccessible); require
            # the lock and a creation time for a reused PID to establish death.
            if not legacy and current is None:
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                handle = kernel.OpenProcess(0x1000, False, pid)
                error = ctypes.get_last_error()
                if handle:
                    kernel.CloseHandle(handle)
                    continue
                if error != 87:  # ERROR_INVALID_PARAMETER: PID no longer exists
                    continue
            elif not legacy and current == identity:
                continue
            data.update(status="interrupted", interrupted_at=now().isoformat(),
                        resume_run=journal.path.name, resume="下次运行接续既有成果")
            tmp = path.with_name("run.json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            resumed.append(path.parent.name)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    if resumed:
        journal.record("startup", resumed_runs=resumed)


class Journal:
    def __init__(self, stamp: str, mode: str):
        started = now()
        folder = ROOT / "schedule" / stamp
        folder.mkdir(parents=True, exist_ok=True)
        self.path = Path(tempfile.mkdtemp(prefix=f"{started:%Y%m%d-%H%M%S}-{mode}-", dir=folder))
        self.began = time.monotonic()
        self.data = {"edition": stamp, "mode": mode, "started_at": started.isoformat(), "attempt": 0,
                     "owner_pid": os.getpid(), "owner_identity": process_identity(os.getpid()), "lock_acquired": False}
        self.record("startup")

    def record(self, stage: str, status: str = "running", **fields) -> None:
        self.data.update(stage=stage, status=status, updated_at=now().isoformat(),
                         elapsed_seconds=round(time.monotonic() - self.began), **fields)
        tmp = self.path / "run.json.tmp"
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path / "run.json")


@contextmanager
def edition_lock(stamp: str):
    import msvcrt

    path = ROOT / "schedule" / stamp / "edition.lock"
    # Keep the file name stable. Windows releases the byte-range lock when the process exits.
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise FailedRun("本刊期另有任务正在运行") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _editor_events(pipe, log_path: Path, disconnected: threading.Event,
                   activity: EditorActivity | None = None) -> None:
    with log_path.open("ab") as log:
        try:
            _read_editor_events(pipe, log, disconnected, activity)
        finally:
            pipe.close()


class EditorActivity:
    """Track Qwen tool calls so scheduler handoff waits for a completed turn."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._uncertain = False
        self._turn_complete = False
        self._version = 0

    def observe(self, event: dict) -> None:
        message = event.get("message")
        event_type = event.get("type")
        if not isinstance(message, dict) or event_type not in {"assistant", "user"}:
            if event_type == "result":
                with self._lock:
                    self._version += 1
                    self._turn_complete = not self._active and not self._uncertain
            return
        content = message.get("content")
        if not isinstance(content, list):
            return
        with self._lock:
            self._version += 1
            if event_type == "assistant":
                saw_tool = False
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    call_id = block.get("id")
                    if not isinstance(call_id, str) or not call_id:
                        self._uncertain = True
                        continue
                    self._active.add(call_id)
                    saw_tool = True
                reason = message.get("stop_reason") or event.get("stop_reason")
                self._turn_complete = (not saw_tool and not self._active and not self._uncertain
                                       and reason in {"end_turn", "stop_sequence"})
            else:
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    call_id = block.get("tool_use_id")
                    if not isinstance(call_id, str) or call_id not in self._active:
                        self._uncertain = True
                        continue
                    self._active.remove(call_id)
                self._turn_complete = False

    def snapshot(self) -> tuple[bool, int]:
        with self._lock:
            return (not self._active and not self._uncertain and self._turn_complete, self._version)

    def no_active_calls(self) -> bool:
        with self._lock:
            return not self._active and not self._uncertain


def _read_editor_events(pipe, log, disconnected: threading.Event, activity: EditorActivity | None = None) -> None:
    # Tool results can contain entire screenshots. Keep diagnostics without a
    # second copy of those images, article text, or source documents on disk.
    limit = 65536
    tool_calls: dict[str, str] = {}
    while line := pipe.readline(limit):
        if not line.endswith(b"\n") and len(line) == limit:
            while line and not line.endswith(b"\n"):
                line = pipe.readline(limit)
            continue
        try:
            event = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        if activity:
            activity.observe(event)
        message = event.get("message") or {}
        blocks = message.get("content") if isinstance(message, dict) else None
        if isinstance(blocks, list) and event.get("type") == "assistant":
            for block in blocks:
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and isinstance(block.get("id"), str) and isinstance(block.get("name"), str)):
                    tool_calls[block["id"]] = block["name"]
        failures = _desk_tool_unavailable(event, tool_calls)
        for failure in failures:
            log.write(json.dumps({"type": "desk_failure", **failure}, ensure_ascii=True).encode("ascii") + b"\n")
            log.flush()
            disconnected.set()
        if isinstance(blocks, list) and event.get("type") == "user":
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    name = tool_calls.pop(block.get("tool_use_id"), "")
                    if re.fullmatch(r"[A-Za-z0-9_]{1,120}", name):
                        log.write(json.dumps({"type": "tool_result", "tool": name,
                                              "is_error": block.get("is_error") is True}).encode("ascii") + b"\n")
                        log.flush()
        if event.get("type") == "system" and event.get("subtype") == "init":
            servers = event.get("mcp_servers", [])
            desk = next((s for s in servers if isinstance(s, dict) and s.get("name") == "desk"), {})
            status = desk.get("status", "missing")
            log.write(json.dumps({"type": "init", "desk": status}).encode("ascii") + b"\n")
            log.flush()
            if status != "connected":
                disconnected.set()
        if event.get("type") == "result" or isinstance(event.get("error"), dict):
            summary = {key: event[key] for key in ("type", "subtype", "is_error", "num_turns") if key in event}
            error = event.get("error")
            if isinstance(error, dict):
                summary["error"] = {key: error[key] for key in ("type", "code", "status") if key in error}
            log.write(json.dumps(summary).encode("ascii") + b"\n")
            log.flush()


def _desk_tool_unavailable(event: dict, tool_calls: dict[str, str] | None = None) -> list[dict]:
    """Classify only failed results correlated to an actual desk tool call."""
    if event.get("type") != "user":
        return []
    message = event.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    if not isinstance(blocks, list):
        return []
    failures = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("is_error") is not True:
            continue
        name = (tool_calls or {}).get(block.get("tool_use_id"), "")
        if not name.startswith("mcp__desk__"):
            continue
        chunks: list[str] = []
        def collect(value, depth=0):
            if depth > 5 or len(chunks) >= 32:
                return
            if isinstance(value, str):
                chunks.append(value[:4096])
            elif isinstance(value, list):
                for child in value:
                    collect(child, depth + 1)
            elif isinstance(value, dict):
                for key in ("text", "content", "message", "error", "details", "code"):
                    if key in value:
                        collect(value[key], depth + 1)
        for key in ("content", "message", "error"):
            collect(block.get(key))
        text = " ".join(chunks).casefold()
        if "awaiting approval" in text or ("approval" in text and "not loaded" in text):
            reason = "approval_pending"
        elif any(marker in text for marker in ("tools are not loaded", "tools not loaded", "tools have not been loaded")):
            reason = "tools_unloaded"
        elif any(marker in text for marker in ("connection closed", "connection is closed", "server connection closed")):
            reason = "connection_closed"
        else:
            continue
        failures.append({"tool": name, "reason": reason})
    return failures


def command(argv: list[str], journal: Journal, name: str, timeout: float,
            progress: Callable[[], None] | None = None, *, editor_stream: bool = False,
            completed: Callable[[], bool] | None = None, completion_grace: float = 5,
            handoff: Callable[[], bool] | None = None, handoff_after: float | None = None,
            handoff_drain: float = 0, handoff_deadline: float | None = None,
            handoff_state: dict | None = None,
            preserve_on_timeout: Callable[[], bool] | None = None) -> tuple[int, Path, Path]:
    stdout = journal.path / f"{name}.stdout.log"
    stderr = journal.path / f"{name}.stderr.log"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        child = subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE if editor_stream else out, stderr=err,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        reader = None
        disconnected = threading.Event()
        activity = EditorActivity() if editor_stream and handoff else None
        if editor_stream:
            reader = threading.Thread(target=_editor_events, args=(child.stdout, stdout, disconnected, activity), daemon=True)
            reader.start()
        completed_early = False
        preserve_active_tool = False
        preserve_writer_process = False

        def stop_child() -> None:
            if child.poll() is None:
                subprocess.run(["taskkill.exe", "/PID", str(child.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=15,
                               creationflags=subprocess.CREATE_NO_WINDOW)
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)

        try:
            started = time.monotonic()
            deadline = started + timeout
            drain_deadline = deadline + max(0, handoff_drain if editor_stream and handoff else 0)
            if handoff_deadline is not None:
                drain_deadline = min(drain_deadline, handoff_deadline)
            next_progress = time.monotonic() + 60
            completion_at = None
            completion_version = None
            handoff_requested = False

            def request_handoff(reason: str) -> None:
                nonlocal handoff_requested
                if not handoff_requested:
                    handoff_requested = True
                    if handoff_state is not None:
                        handoff_state.update(requested=True, reason=reason)

            while True:
                if disconnected.is_set():
                    safe_to_reconnect = not activity or activity.no_active_calls()
                    if safe_to_reconnect:
                        raise FailedRun("Qwen 当前项目 desk 工具不可用或连接已关闭；结束本轮并重新核对 desk 状态", retryable=True)
                current_time = time.monotonic()
                if handoff_after is not None and current_time - started >= handoff_after:
                    request_handoff("session_budget")
                if handoff and handoff():
                    request_handoff((handoff_state or {}).get("reason") or "state_changed")
                if current_time >= deadline:
                    request_handoff("wake_budget")
                if handoff_requested and activity:
                    safe, version = activity.snapshot()
                    if safe:
                        if completion_at is None or completion_version != version:
                            completion_at = current_time
                            completion_version = version
                        elif current_time - completion_at >= completion_grace:
                            stop_child()
                            completed_early = True
                            if handoff_state is not None:
                                handoff_state["completed"] = True
                            break
                    else:
                        completion_at = None
                        completion_version = None
                elif completed and completed():
                    if completion_at is None:
                        completion_at = current_time
                    if current_time - completion_at >= completion_grace:
                        stop_child()
                        completed_early = True
                        break
                if current_time >= drain_deadline:
                    if activity and not activity.no_active_calls():
                        preserve_active_tool = True
                        raise ActiveToolDeferred("编辑时段已结束；在途 desk 操作仍在运行，已保留服务进程与锁，待其完成后再接续")
                    if preserve_on_timeout and preserve_on_timeout():
                        preserve_writer_process = True
                        raise ActiveToolDeferred("写稿/修订进程仍持有锁；保留原进程及事务，待其完成后再接续")
                    raise subprocess.TimeoutExpired(argv, timeout)
                remaining = max(0, drain_deadline - current_time)
                try:
                    interval = 2 if editor_stream or completed else 60
                    child.wait(timeout=min(interval, remaining) if progress or editor_stream or completed else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if progress and time.monotonic() >= next_progress:
                        progress()
                        next_progress = time.monotonic() + 60
        except BaseException:
            if preserve_active_tool:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
            elif preserve_writer_process:
                pass
            else:
                stop_child()
            raise
        finally:
            if reader:
                # A grandchild may inherit stdout after the immediate child exits.
                # Never wait indefinitely for that unrelated handle to close.
                reader.join(timeout=5)
                if reader.is_alive() and not preserve_active_tool:
                    raise FailedRun("采编输出管道未关闭，已保留诊断并中断本轮", retryable=True)
        if disconnected.is_set():
            raise FailedRun("Qwen 采编会话内的 desk 未连接，重建本期编辑台连接", retryable=True)
    return (0 if completed_early else child.returncode), stdout, stderr


def last_record(path: Path) -> dict:
    with path.open("rb") as stream:
        offset = max(0, path.stat().st_size - 131_072)
        stream.seek(offset)
        tail = stream.read().decode("utf-8", errors="replace")
        if not offset:
            try:
                value = json.loads(tail)
            except ValueError:
                pass
            else:
                return value if isinstance(value, dict) else {}
        for line in reversed(tail.splitlines()):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
        # A full desk review can be a single line larger than the diagnostic tail.
        if offset and path.stat().st_size <= 8 * 1024 * 1024:
            stream.seek(0)
            try:
                value = json.load(stream)
                if isinstance(value, dict):
                    return value
            except (ValueError, UnicodeError):
                pass
    return {}


def mcp_check(journal: Journal, attempt: int, required_tools: set[str] | None = None) -> None:
    try:
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
    except ImportError as exc:
        raise FailedRun("计划任务指定的 Python 缺少 MCP 客户端") from exc

    config = json.loads((ROOT / ".qwen" / "settings.json").read_text(encoding="utf-8"))
    desk = config["mcpServers"]["desk"]
    server = StdioServerParameters(command=sys.executable, args=["-B", *desk["args"]],
                                   cwd=ROOT, env=desk.get("env", {}))
    log = journal.path / f"mcp-{attempt}.stderr.log"

    async def discover() -> set[str]:
        with log.open("w", encoding="utf-8") as err:
            async with stdio_client(server, errlog=err) as streams, ClientSession(*streams) as session:
                await session.initialize()
                reply = await session.list_tools()
                return {tool.name for tool in reply.tools}

    try:
        names = asyncio.run(asyncio.wait_for(discover(), timeout=20))
    except Exception as exc:
        raise FailedRun(f"编辑台 MCP 握手或列举工具失败（{type(exc).__name__}），详见 {log.name}") from exc
    missing = (REQUIRED_TOOLS if required_tools is None else required_tools) - (names & set(desk["includeTools"]))
    if missing:
        raise FailedRun("编辑台缺少候选编审工具：" + "、".join(sorted(missing)))


def collect(journal: Journal, stamp: str, attempt: int, deadline: float) -> dict:
    journal.record("collect", attempt=attempt)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FailedRun("本次运行时间已用尽")
    code, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "collect", "--date", stamp],
                           journal, f"collect-{attempt}", remaining)
    result = last_record(out)
    path = result.get("materials_path")
    total, added = result.get("materials_total"), result.get("materials_added")
    valid_archive = (path == f"desk/素材/{stamp}/资料.json" and type(total) is int and type(added) is int
                     and 0 <= added <= total)
    if valid_archive:
        journal.record("collect", materials_path=path, materials_total=total, materials_added=added)
    if result.get("date") != stamp or result.get("ok") is not True or code:
        temporary = any(source.get("status") == "network_error" or source.get("http") in {408, 429, 500, 502, 503, 504}
                        for source in result.get("sources", []))
        raise FailedRun("固定来源采集未返回可用结果", retryable=temporary, process_exit=code)
    statuses: dict[str, int] = {}
    for source in result.get("sources", []):
        state = source["status"]
        statuses[state] = statuses.get(state, 0) + 1
    counts = result.get("counts", {})
    if not valid_archive:
        raise FailedRun("资料归档汇总缺失或无效，不能确认采集结果")
    summary = {"materials_path": path, "materials_total": total, "materials_added": added,
               "counts": counts, "counts_scope": "current_edition_clues_not_new", "source_statuses": statuses}
    journal.record("collect", **summary)
    if added:
        return {"outcome": "sources_available", **summary}
    if not total and any(counts.values()):
        return {"outcome": "degraded", "message": "有文章线索但没有采到可用资料正文", **summary}
    return {"outcome": "no_items", "message": "本次没有新增资料", **summary}


def _project_desk_approval_config() -> bytes:
    """Only approve this project's explicitly allowlisted local desk server."""
    path = ROOT / ".qwen" / "settings.json"
    raw = path.read_bytes()
    config = json.loads(raw.decode("utf-8-sig"))
    servers = config.get("mcpServers") or {}
    desk = servers.get("desk") or {}
    mcp = config.get("mcp") or {}
    env = desk.get("env") or {}
    if (set(servers) != {"desk"} or mcp.get("allowed") != ["desk"]
            or desk.get("command") != "python" or desk.get("args") != ["-u", ".qwen/mcp/server.py"]
            or desk.get("trust") is not True
            or env != {"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            or not (ROOT / ".qwen" / "mcp" / "server.py").is_file()):
        raise FailedRun("项目 desk 配置不符合白名单，未自动授权；请核对项目设置")
    return raw


def _qwen_desk_ready(args, journal: Journal) -> None:
    """Approve only a pending, pinned desk config, then verify connection."""
    config = _project_desk_approval_config()
    env = {**os.environ, "NO_COLOR": "1"}
    def listing():
        result = subprocess.run([args.node, args.qwen_cli, "mcp", "list"], cwd=ROOT, capture_output=True,
                                timeout=60, creationflags=subprocess.CREATE_NO_WINDOW, env=env)
        output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout.decode("utf-8", errors="replace"))
        match = re.search(r"(?m)^[^:\r\n]{0,8}\bdesk:[^\r\n]* - ([^\r\n]+)\s*$", output)
        return result.returncode, match.group(1).strip() if match else "missing"
    code, status = listing()
    if not code and status.casefold() == "pending approval":
        if _project_desk_approval_config() != config:
            raise FailedRun("项目 desk 配置在授权前变化，未自动授权")
        approval = subprocess.run([args.node, args.qwen_cli, "mcp", "approve", "desk"], cwd=ROOT,
                                  capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW, env=env)
        if approval.returncode:
            raise FailedRun("项目 desk 自动授权未完成，请核对 Qwen 状态")
        if _project_desk_approval_config() != config:
            raise FailedRun("项目 desk 配置在授权期间变化，请核对后重新运行")
        journal.record("mcp", qwen_desk_approval="approved_project_desk")
        code, status = listing()
    if code or status.casefold() != "connected":
        raise FailedRun(f"Qwen 项目 desk 未连接（{status}）；未更改其他服务权限")
    journal.record("mcp", qwen_desk="connected")


def preflight(args, journal: Journal, attempt: int, *, needs_writer: bool = True,
              required_tools: set[str] | None = None) -> None:
    journal.record("runtime", attempt=attempt)
    paths = [args.node, args.qwen_cli]
    if needs_writer:
        paths.append(args.writer_config)
    for path in paths:
        if not path or not Path(path).is_file():
            raise FailedRun("缺少 Node、Qwen CLI 或写稿配置文件")
    code, _, _ = command([args.node, args.qwen_cli, "--version"], journal, f"qwen-version-{attempt}", 25)
    if code:
        raise FailedRun("Qwen CLI 启动失败", process_exit=code)
    journal.record("mcp")
    _project_desk_approval_config()
    mcp_check(journal, attempt, required_tools)
    _qwen_desk_ready(args, journal)
    if not needs_writer:
        return
    journal.record("writer")
    probe = "import api,json; print(json.dumps(api.preflight(), ensure_ascii=False))"
    code, out, _ = command([sys.executable, "-B", "-c", "import sys; sys.path.insert(0,'.qwen/tools'); " + probe],
                           journal, f"writer-{attempt}", 45)
    result = last_record(out)
    if code or result.get("ok") is not True:
        raise FailedRun("写稿端点预检失败", retryable=result.get("kind") == "transient", process_exit=code)


def transient_qwen_exit(out: Path, err: Path) -> bool:
    for path in (out, err):
        record = last_record(path)
        error = record.get("error")
        if isinstance(error, dict) and (error.get("type") in TRANSIENT_TYPE or error.get("code") in TRANSIENT_CODES):
            return True
        if isinstance(error, dict) and error.get("status") in {408, 429, 500, 502, 503, 504}:
            return True
    # Qwen also emits transport failures as plain stderr, not JSON. Read only
    # a bounded tail; do not persist prompts or source material in diagnostics.
    for path in (out, err):
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, stream.tell() - 131072))
                tail = stream.read().decode("utf-8", errors="replace")
            if re.search(r"\b(?:UND_ERR_SOCKET|EPIPE|ECONNRESET|ETIMEDOUT|UND_ERR_CONNECT_TIMEOUT)\b", tail):
                return True
        except OSError:
            pass
    return False


def finish_saved_layout(journal: Journal, stamp: str, attempt: int, deadline: float) -> tuple[str, str]:
    """Finish already edited pages through the same checks as the interactive desk."""
    for stage in ("compose", "prepare", "review"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FailedRun("本次运行时间已用尽")
        journal.record(stage)
        name = f"{stage}-{attempt}"
        suffix = 1
        while (journal.path / f"{name}.stdout.log").exists():
            name = f"{stage}-{attempt}-after-edit-{suffix}"
            suffix += 1
        code, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", stage, "--date", stamp],
                               journal, name, remaining)
        result = last_record(out)
        if stage == "compose" and result.get("html"):
            import draft_proof
            try:
                journal.record("compose", reading_proof=draft_proof.save(ROOT, stamp))
            except (OSError, ValueError) as exc:
                journal.record("compose", reading_proof_error=str(exc))
        if code or result.get("ok") is not True:
            artifacts = result.get("copy_artifacts") or result.get("issue", {}).get("copy_artifacts")
            if artifacts:
                return "makeup", "按已审结构化净稿重新组版，复核这些见报段落：" + json.dumps(artifacts, ensure_ascii=False)
            problems = [result.get("error"), *result.get("errors", []), *result.get("issue", {}).get("errors", [])]
            details = [str(problem) for problem in problems if problem]
            if not details:
                return "review", f"{stage} 未返回有效结果，回查该环节最近一次输出"
            shown = "；".join(details)
            feedback = result.get("page_feedback") or result.get("measure") or []
            if feedback:
                shown += "；逐版量尺：" + json.dumps(feedback, ensure_ascii=False)
            image_only = all(re.search(r"图片|配图|图像|图位|image|figure", detail, re.I) for detail in details)
            return ("image_repair" if image_only else "makeup"), f"{stage} 有 {len(details)} 项未通过：{shown}。修正相应版式或图位后重新验收。"
    return "", ""


def restore_pending_layout(journal: Journal, stamp: str, attempt: int, deadline: float) -> str:
    """Submit a saved complete pages/figures package through the real put gate."""
    candidates = [ROOT / ".qwen" / "tmp" / f"pending-layout-{stamp}.json",
                  ROOT / "desk" / "版式" / f"{stamp}.预排.json"]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError, UnicodeError):
            continue
        if (not isinstance(data, dict) or data.get("date", stamp) != stamp
                or not isinstance(data.get("pages"), list) or not data["pages"]
                or not isinstance(data.get("figures"), list)):
            continue
        payload = {key: data[key] for key in ("pages", "figures", "title_suffix") if key in data}
        try:
            current_ids = set(edition.load_evidence(ROOT, stamp))
            def placed(pages):
                return [sid for page in pages for sid in
                        [page.get("lead"), *(page.get("articles") or []), *(page.get("shorts") or [])] if sid]
            old_ids = placed(payload["pages"])
            if set(old_ids) != current_ids or len(old_ids) != len(current_ids):
                import copywrite
                packed = copywrite.pack(ROOT, stamp)
                plan = page_work.plan(ROOT, stamp, packed)
                pages = plan.get("pages") or []
                new_ids = placed(pages)
                if not plan.get("ok") or set(new_ids) != current_ids or len(new_ids) != len(current_ids):
                    return "当前稿件无法形成完整有效的预排版式，请调整版面。"
                page_by_id = {sid: page["id"] for page in pages for sid in placed([page])}
                # Existing pictures keep their article; only their page follows it.
                figures = [{**fig, "page": page_by_id[fig["article"]]}
                           for fig in payload["figures"]
                           if isinstance(fig, dict) and fig.get("article") in page_by_id]
                payload = {**payload, "pages": pages, "figures": figures}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return "当前阵容或预排版式无法核对：" + str(exc)
        signature = hashlib.sha256(raw + edition.issue_digest(ROOT, stamp).encode("utf-8")).hexdigest()
        if signature in journal.data.get("pending_layout_failures", []):
            return "预排图文包此前未通过正式 put；请按反馈修正后重试。"
        journal.record("put", pending_layout=path.relative_to(ROOT).as_posix())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FailedRun("本次运行时间已用尽")
        fd, temp_name = tempfile.mkstemp(prefix=".pending-layout-", suffix=".json", dir=journal.path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
            code, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "put", "--date", stamp,
                                    "--kind", "版式", "--body-file", temp_name], journal,
                                   f"pending-put-{attempt}", remaining)
            result = last_record(out)
        finally:
            Path(temp_name).unlink(missing_ok=True)
        if not code and result.get("ok") is True:
            return ""
        failures = list(journal.data.get("pending_layout_failures", []))
        failures.append(signature)
        journal.record("put", pending_layout_failures=failures,
                       pending_layout_error=str(result.get("error") or "正式 put 未通过")[:1000])
        return "预排图文包未通过正式 put：" + str(result.get("error") or "请核对版式与配图")
    return "没有可直接提交的完整预排图文包，请安排版式与配图。"


@contextmanager
def layout_lock(stamp: str):
    """Serialize both entry points while a candidate is composed or reviewed."""
    import msvcrt
    folder = ROOT / "schedule" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "layout.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ActiveToolDeferred("本刊版面正在生成或视觉复核，请等待该次完成") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _failed_layout_result(stamp: str) -> str:
    """Reuse only a failed review for the unchanged complete candidate and inputs."""
    folder = ROOT / "desk" / "版面" / stamp
    candidate = folder / "候选"
    receipt_path = folder / "layout.json"
    try:
        checked_at = receipt_path.stat().st_mtime_ns
        if any(checked_at < (ROOT / ".qwen" / "tools" / name).stat().st_mtime_ns
               for name in ("review.py", "issue_quality.py", "publish.py")):
            return ""
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        manifest = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"))
        result = receipt.get("result") or {}
        if (result.get("ok") is not False or not isinstance(result.get("errors"), list)
                or not result["errors"] or receipt.get("fingerprint") != manifest.get("fingerprint")
                or manifest.get("date") != stamp or manifest.get("evidence") != edition.issue_digest(ROOT, stamp)
                or manifest.get("editor_inputs") != publish._editor_hashes(
                    ROOT, publish._editor_files(ROOT, stamp, selected_only=manifest.get("editor_scope") == "selected"))):
            return ""
        files = {}
        for name, digest in manifest["files"].items():
            path = (candidate / name).resolve()
            if not path.is_relative_to(candidate.resolve()) or not path.is_file():
                return ""
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                return ""
            files[name] = data
        html, assets = publish._package(ROOT, stamp, (ROOT / f"{stamp}.html").read_text(encoding="utf-8"))
        if {"index.html": html.encode("utf-8"), **assets} != files:
            return ""
        return ("；".join(str(error) for error in result["errors"])
                + ("；逐版量尺：" + json.dumps(result.get("page_feedback") or result.get("measure"), ensure_ascii=False)
                   if result.get("page_feedback") or result.get("measure") else ""))
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        return ""


def prepare_layout(journal: Journal, stamp: str, attempt: int, deadline: float) -> tuple[object, str, str]:
    with layout_lock(stamp):
        try:
            edition.require_current_layout(ROOT, stamp)
        except (OSError, ValueError):
            reason = restore_pending_layout(journal, stamp, attempt, deadline)
            if reason:
                return None, "makeup", reason
            try:
                edition.require_current_layout(ROOT, stamp)
            except (OSError, ValueError) as exc:
                return None, "makeup", str(exc)
        try:
            return publish.receipt_context(ROOT, stamp), "", ""
        except (OSError, ValueError, TypeError, KeyError):
            previous = _failed_layout_result(stamp)
            if previous:
                return None, "makeup", "同一候选的视觉复核已失败：" + previous + "。修正对应版面后再复核。"
            stage, reason = finish_saved_layout(journal, stamp, attempt, deadline)
            if reason:
                return None, stage, reason
            try:
                return publish.receipt_context(ROOT, stamp), "", ""
            except (OSError, ValueError, TypeError, KeyError) as exc:
                return None, "review", f"视觉复核后无法确认候选：{exc}"


def record_desk_progress(journal: Journal, stamp: str) -> None:
    desk = ROOT / "desk"
    proof = desk / "版面" / stamp
    saved = {
        "materials": sum(1 for p in (desk / "素材" / stamp).glob("*/*.md") if p.is_file()),
        "originals": sum(1 for p in (desk / "素材" / stamp / "原件").glob("*.source")),
        "evidence": (desk / "证据" / f"{stamp}.json").is_file(),
        "drafts": sum(1 for p in (desk / "稿件" / stamp).glob("*.md") if p.is_file()),
        "layout": (desk / "版式" / f"{stamp}.json").is_file(),
        "images": sum(1 for p in (ROOT / "img" / stamp).glob("*") if p.is_file()),
        "proofs": sum(1 for p in proof.glob("*.png") if p.is_file()),
        "receipts": [name for name in ("核稿", "核图", "终审") if (proof / (name + ".json")).is_file()],
    }
    try:
        import copywrite
        document = edition._read_evidence_document(ROOT, stamp)
        stories = edition._validate_evidence(stamp, document, allow_open=True)
        drafts = copywrite._packed_items(ROOT, stamp, stories)
        quality = copywrite._edition_quality(ROOT, stories, drafts)
        saved["evidence_matched_drafts"] = len(drafts)
        saved["body_chars"] = quality["body_chars"]
        saved["open_slots"] = [slot["withdrawn_id"] for slot in edition._recovery_state(document)["open_slots"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if saved != journal.data.get("saved"):
        journal.record(journal.data["stage"], saved=saved)


def _stable_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def selected_evidence_signature(stamp: str, root: Path = ROOT) -> str:
    path = root / "desk" / "证据" / f"{stamp}.json"
    if not path.is_file():
        return ""
    document = edition._read_evidence_document(root, stamp)
    stories = edition._validate_evidence(stamp, document, allow_open=True)
    rows = [(sid, edition.story_digest(story)) for sid, story in sorted(stories.items())]
    return hashlib.sha256(_stable_json(rows).encode("utf-8")).hexdigest()


def _latest_source_run(stamp: str, root: Path = ROOT) -> tuple[Path, dict]:
    paths = [item for item in (root / "schedule" / stamp).glob("*source_check*/run.json") if item.is_file()]
    if not paths:
        return Path(), {}
    path = Path()
    try:
        path = max(paths, key=lambda item: item.stat().st_mtime_ns)
        row = json.loads(path.read_text(encoding="utf-8-sig"))
        return path, row if isinstance(row, dict) else {}
    except (OSError, ValueError, TypeError):
        return path, {}


def _source_report_current(stamp: str, root: Path = ROOT) -> dict | None:
    signature = selected_evidence_signature(stamp, root)
    if not signature:
        return None
    path, run = _latest_source_run(stamp, root)
    if (not path.is_file() or run.get("selected_signature") != signature
            or run.get("selected_signature_after", signature) != signature
            or run.get("stage") != "complete" or run.get("status") not in {"succeeded", "deferred"}):
        return None
    try:
        import source_archive
        return source_archive.evidence_report(root, stamp)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _actionable_source_rows(report: dict | None) -> list[dict]:
    if not report or report.get("complete") is not True:
        return []
    result = []
    for story in report.get("stories", []):
        facts = [fact for fact in story.get("facts", []) if fact.get("status") == "missing"]
        if not facts:
            continue
        result.append({"id": story.get("id"), "evidence_digest": story.get("evidence_digest"),
                       "facts": [fact.get("number") for fact in facts]})
    return result


def editorial_progress(stamp: str, root: Path = ROOT) -> str:
    """Hash only persisted, checkable editorial progress; ignore transient logs and cache churn."""
    progress: dict = {"selected": [], "lineup": {}, "originals": [], "drafts": [], "artifacts": []}
    evidence_path = root / "desk" / "证据" / f"{stamp}.json"
    if evidence_path.is_file():
        try:
            document = edition._read_evidence_document(root, stamp)
            stories = edition._validate_evidence(stamp, document, allow_open=True)
            state = edition._recovery_state(document)
            progress["selected"] = [(sid, edition.story_digest(story)) for sid, story in sorted(stories.items())]
            progress["lineup"] = {
                "open_slots": sorted(state["open_slots"], key=lambda row: _stable_json(row)),
                "withdrawn": sorted((sid, row.get("replacement_id", ""), row.get("reason", ""))
                                     for sid, row in state["withdrawn"].items()),
                "reserves": sorted((sid, edition.story_digest(row.get("story", {})), bool(row.get("draft")))
                                   for sid, row in state["reserves"].items()),
                "declined": sorted((sid, edition.story_digest(row.get("story", {})), row.get("reason", ""))
                                    for sid, row in state["declined_reserves"].items()),
            }
            import copywrite
            drafts = copywrite._packed_items(root, stamp, stories)
            draft_rows = []
            for row in drafts:
                path = root / row["path"]
                try:
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    digest = ""
                draft_rows.append((row.get("id"), digest, row.get("chars")))
            progress["drafts"] = sorted(draft_rows)
        except (OSError, ValueError, KeyError, TypeError):
            try:
                progress["selected_file_sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            except OSError:
                pass
    try:
        import source_archive
        materials = source_archive.read(root, stamp).get("materials", [])
        progress["originals"] = sorted((row.get("url"), row.get("snapshot", {}).get("sha256"),
                                         row.get("snapshot", {}).get("body_sha256"))
                                        for row in materials if source_archive._valid_snapshot(root, row))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    report = _source_report_current(stamp, root)
    if report:
        progress["source_report"] = [(story.get("id"), story.get("status"),
                                      [(fact.get("number"), fact.get("status")) for fact in story.get("facts", [])])
                                     for story in report.get("stories", [])]
    for folder in (root / "desk" / "版式", root / "desk" / "版面" / stamp,
                   root / "desk" / "校对" / stamp / "稿件预审"):
        if folder.is_dir():
            for path in folder.glob("*.json"):
                if path.is_file() and not path.name.endswith(".预排.json"):
                    try:
                        progress["artifacts"].append((path.relative_to(root).as_posix(),
                                                      hashlib.sha256(path.read_bytes()).hexdigest()))
                    except OSError:
                        continue
    progress["artifacts"].sort()
    return hashlib.sha256(_stable_json(progress).encode("utf-8")).hexdigest()


def start_saved_source_check(stamp: str) -> None:
    try:
        signature = selected_evidence_signature(stamp)
        if not signature:
            return
        _, run = _latest_source_run(stamp)
        if run.get("selected_signature") == signature:
            if run.get("stage") == "complete":
                if _source_report_current(stamp):
                    return
            else:
                try:
                    updated = datetime.fromisoformat(run.get("updated_at", ""))
                    if (now() - updated).total_seconds() < 240:
                        return
                except (TypeError, ValueError):
                    return
        key = (stamp, signature)
        with _SOURCE_THREADS_LOCK:
            if key in _SOURCE_CHECKS_STARTED:
                return
            thread = _SOURCE_THREADS.get(key)
            if thread and thread.is_alive():
                return
            _SOURCE_CHECKS_STARTED.add(key)
            thread = threading.Thread(target=verify_saved_sources, args=(stamp, signature), daemon=True)
            _SOURCE_THREADS[key] = thread
            thread.start()
    except (OSError, ValueError, KeyError, TypeError):
        return


def editorial_inputs(stamp: str) -> dict[str, str]:
    """Snapshot usable intermediate inputs, excluding generated proofs and caches."""
    desk = ROOT / "desk"
    paths = [desk / "证据" / f"{stamp}.json", desk / "素材" / stamp / "资料.json", desk / "版式" / f"{stamp}.json",
             desk / "版式" / f"{stamp}.css"]
    paths.extend(desk / "版面" / stamp / (name + ".json") for name in ("核稿", "核图", "终审"))
    for folder, pattern in ((desk / "稿件" / stamp, "*.md"),
                            (desk / "素材" / stamp, "**/*.md"),
                            (desk / "素材" / stamp / "原件", "**/*"),
                            (ROOT / "img" / stamp, "**/*")):
        paths.extend(folder.glob(pattern))
    return {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths if path.is_file()}


def _ready_copy_review(stamp: str) -> tuple[str, str] | None:
    """Return review work for written drafts only; never send originals in prompts."""
    import copy_review
    report = copy_review.inputs(ROOT, stamp, include_originals=False)
    rows = report.get("drafts") or {}
    pending = [sid for sid in (report.get("pending_ids") or [])
               if isinstance(rows.get(sid), dict) and rows[sid].get("draft_sha256")]
    unchecked = [sid for sid in pending if rows[sid].get("review_status") not in {"待核", "硬伤"}]
    if unchecked:
        return "copy_preflight", json.dumps({"pending_ids": unchecked[:6]}, ensure_ascii=False)
    if pending:
        import revision
        for sid in pending:
            row = rows[sid]
            if row.get("review_status") != "硬伤" or not row.get("evidence_digest"):
                continue
            proof = revision.preflight_return(ROOT, stamp, sid, row["evidence_digest"])
            if not proof:
                continue
            if proof.get("classification_needed"):
                return "copy_classify", json.dumps({"id": sid}, ensure_ascii=False)
            if proof.get("replace"):
                return "copy_withdraw", json.dumps({"id": sid, "evidence_digest": row["evidence_digest"],
                                                    "receipt_sha256": proof["receipt_sha256"]}, ensure_ascii=False)
            if proof['second_preflight'].get('issue_type') == '可编辑问题':
                return "copy_edit_review", json.dumps({"id": sid}, ensure_ascii=False)
        batch = pending[:6]
        return "copy_revision", json.dumps({"pending_ids": batch,
            "feedback": {sid: str(rows[sid].get("reason") or "")[:500] for sid in batch}}, ensure_ascii=False)
    return None


def _unreviewed_copy_versions(stamp: str) -> set[tuple[str, str]]:
    import copy_review
    report = copy_review.inputs(ROOT, stamp, include_originals=False)
    rows = report.get("drafts") or {}
    return {(sid, rows[sid]["draft_sha256"]) for sid in report.get("pending_ids") or []
            if isinstance(rows.get(sid), dict) and rows[sid].get("draft_sha256")
            and rows[sid].get("review_status") not in {"待核", "硬伤"}}


def candidate_check(journal: Journal, stamp: str, attempt: int, deadline: float) -> tuple[dict, str, str]:
    """Use the first failing production check to route the next editorial turn."""
    transaction = ROOT / "schedule" / stamp / "revision" / "transaction.json"
    if transaction.is_file():
        import revision
        recovered = revision.recover(ROOT, stamp)
        if recovered.get("code") == "copy_in_progress":
            return {}, "copy_busy", "修订或写稿仍在进行，保留其事务并等待完成后重查。"
        if recovered.get("ok") is not True:
            raise FailedRun("修订事务恢复未完成，保留现有记录后再检查")
        journal.record("candidate_recovery", revision_recovery=recovered)
    import copywrite
    with copywrite._copy_lock(ROOT, stamp) as acquired:
        if not acquired:
            # Existing atomic drafts can be reviewed while a different story is writing.
            # Revisions still wait for the writer lock; the review itself revalidates hashes.
            try:
                work = _ready_copy_review(stamp)
                if work and work[0] == "copy_preflight":
                    return {}, *work
            except (OSError, ValueError, TypeError, KeyError):
                pass
            return {}, "copy_busy", "当前写稿工位仍持有锁；保留已落盘状态，等待原工位结束后重查。"
    result = publish.final_status(ROOT, stamp)
    if result.get("ok"):
        return result, "delivery", ""
    if not (ROOT / "desk" / "证据" / f"{stamp}.json").is_file():
        return {}, "select", "从本期已归档资料选题、核实原件，保存入选证据表。"
    review_error = ""
    try:
        work = _ready_copy_review(stamp)
        if work:
            return {}, *work
    except (OSError, ValueError, TypeError, KeyError) as exc:
        # No review is dispatched without an identifiable, already-written draft.
        review_error = str(exc)
        journal.record("copy_preflight", copy_preflight_error=review_error)
    try:
        packed = copywrite.pack(ROOT, stamp)
    except (OSError, ValueError) as exc:
        return {}, "select", f"本期证据或稿件无法读取：{exc}。核对已存原件并修正对应记录后复验。"
    recovery = lineup_recovery.status(ROOT, stamp)
    plan = None
    if recovery["open_slots"]:
        recovery = lineup_recovery.reconcile(ROOT, stamp)
        if recovery["open_slots"]:
            plan = page_work.save(ROOT, stamp, packed, recovery)
        packed = copywrite.pack(ROOT, stamp)
    if recovery["open_slots"]:
        return {}, "reserve", json.dumps({"版位": recovery["open_slots"], "全刊现缺字数": plan["issue_shortfall"],
                                         "各空位建议约稿字数": plan["suggested_target_chars"],
                                         "约稿角色与采访线": plan["budget_advice"]["slots"],
                                         "原线版位阻碍": plan["budget_advice"].get("original_line_blockers", []),
                                         "逐版待办": plan["budget_advice"]["actions"],
                                         "可预排稿": plan["path"]}, ensure_ascii=False)
    quality = packed.get("quality", {})
    if quality.get("ok") is not True:
        summary = {key: quality.get(key) for key in ("errors", "pending_ids", "action")}
        return {}, "copy", "按 pack 的缺口仅处理对应稿件，补证或换题后复验。\n" + json.dumps(summary, ensure_ascii=False)
    if review_error:
        return {}, "copy_repair", "逐稿预审状态无法读取，请先核查：" + review_error
    pagination = page_work.plan(ROOT, stamp, packed)
    if not pagination["ok"]:
        return {}, "rebudget", json.dumps({"actions": pagination["actions"],
                                            "revision_plan": pagination.get("revision_plan")}, ensure_ascii=False)
    try:
        context, blocked_stage, blocker = prepare_layout(journal, stamp, attempt, deadline)
    except ActiveToolDeferred as exc:
        return {}, "copy_busy", str(exc)
    if blocker:
        return {}, blocked_stage, blocker
    # A saved layout or the just-completed review may have made an already
    # signed candidate deliverable; recheck rather than opening a new session.
    result = publish.final_status(ROOT, stamp)
    if result.get("ok"):
        return result, "delivery", ""
    fingerprint, stories, _, figures = context
    folder = ROOT / "desk" / "版面" / stamp
    receipt_path = folder / "核稿.json"
    try:
        prior_receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
        publish.validate_receipt(prior_receipt, stamp, fingerprint, "核稿", stories, require_pass=True, root=ROOT)
        copy_receipt_ready = True
    except (OSError, ValueError, TypeError, KeyError):
        copy_receipt_ready = False
    if not copy_receipt_ready:
        try:
            publish.validate_receipt(prior_receipt, stamp, fingerprint, "核稿", stories, root=ROOT)
            rejected = {sid: item.get("basis", "") for sid, item in prior_receipt["items"].items()
                        if item.get("status") in {"硬伤", "待核"}}
            if rejected:
                return {}, "copy_revision", json.dumps({"pending_ids": list(rejected)[:6],
                           "feedback": {sid: str(rejected[sid])[:500] for sid in list(rejected)[:6]}}, ensure_ascii=False)
        except (UnboundLocalError, OSError, ValueError, TypeError, KeyError):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FailedRun("本次运行时间已用尽")
        _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "put", "--date", stamp,
                             "--kind", "核稿", "--body", '{"operation":"project_preflight"}'],
                            journal, f"project-copy-{attempt}", remaining)
        projected = last_record(out)
        if projected.get("code") == "copy_preflight_pending":
            return {}, "copy_preflight", json.dumps({"pending_ids": (projected.get("pending_ids") or [])[:6]}, ensure_ascii=False)
        if projected.get("ok") is True:
            result = publish.final_status(ROOT, stamp)
            if result.get("ok"):
                return result, "delivery", ""
    image_receipt = folder / "核图.json"
    try:
        image_record = json.loads(image_receipt.read_text(encoding="utf-8-sig"))
        publish.validate_receipt(image_record, stamp, fingerprint, "核图", figures, root=ROOT)
        rejected_images = {fid: item.get("basis", "") for fid, item in image_record["items"].items()
                           if item.get("status") in {"硬伤", "待核"}}
        if rejected_images:
            return {}, "image_repair", json.dumps({"待修图位": rejected_images, "指纹": fingerprint}, ensure_ascii=False)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    repairs = {}
    for kind, ids in (("核稿", stories), ("核图", figures)):
        try:
            record = json.loads((folder / (kind + ".json")).read_text(encoding="utf-8-sig"))
            publish.validate_receipt(record, stamp, fingerprint, kind, ids, require_pass=True, root=ROOT)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            repairs[kind] = str(exc)
    if not repairs:
        repairs["终审"] = str(result.get("error") or "逐版核对后签发")
    for kind in repairs:
        path = ROOT / "schedule" / stamp / f"{kind}-feedback.json"
        try:
            rejected = json.loads(path.read_text(encoding="utf-8"))
            if rejected.get("fingerprint") == fingerprint and rejected.get("error"):
                repairs[kind] = str(rejected["error"])
        except (OSError, ValueError, TypeError):
            pass
    return {}, "signoff", "由相应独立工位打开本版原件或校样并逐项复验：" + json.dumps(repairs, ensure_ascii=False)


def advance_copy(journal: Journal, stamp: str, attempt: int, turn: int, deadline: float,
                 hard_deadline: float | None = None) -> tuple[dict, str, str]:
    """Drain the writer's persisted one-story queue before asking for editorial decisions."""
    step = 0
    handoff = ROOT / "schedule" / stamp / "写稿返工.json"
    while deadline - time.monotonic() >= 70:
        step += 1
        journal.record("copy", copy_step=step)
        _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "copy", "--date", stamp, "--materials"],
                            journal, f"copy-{attempt}-{turn}-{step}",
                            min(3600, max(1, (hard_deadline or deadline) - time.monotonic())),
                            progress=lambda: record_desk_progress(journal, stamp),
                            preserve_on_timeout=lambda: _copy_lock_busy(stamp))
        result = last_record(out)
        quality = result.get("quality", {})
        journal.record("copy", body_chars=quality.get("body_chars"), pending_ids=result.get("pending_ids", []))
        if result.get("code") == "copy_in_progress":
            # The other desk may already be producing a useful draft. Keep its
            # lock owner alive and recheck the saved issue before trying again.
            import copywrite
            if copywrite.pack(ROOT, stamp).get("quality", {}).get("ok"):
                return candidate_check(journal, stamp, attempt, deadline)
            threading.Event().wait(min(5, max(0, deadline - time.monotonic() - 70)))
            continue
        if any(item.get("ok") is True for item in result.get("items", []) if isinstance(item, dict)):
            checked = candidate_check(journal, stamp, attempt, deadline)
            if checked[1] in {"copy_preflight", "copy_revision"} or checked[0].get("ok"):
                return checked
        if result.get("recovery", {}).get("open_slots"):
            return candidate_check(journal, stamp, attempt, deadline)
        if result.get("continue") is True:
            continue
        if quality.get("ok"):
            handoff.unlink(missing_ok=True)
            return candidate_check(journal, stamp, attempt, deadline)
        summary = {key: result[key] for key in ("error", "action", "pending_ids") if key in result}
        summary["failures"] = [{"id": row.get("id"), "error": str(row.get("error", ""))[:160]}
                               for row in result.get("failures", [])]
        feedback = {key: result.get(key) for key in ("error", "quality", "plan", "failures", "action", "pending_ids")}
        feedback["log"] = out.relative_to(ROOT).as_posix()
        publish._atomic_write(handoff, json.dumps(feedback, ensure_ascii=False).encode("utf-8"))
        summary["report"] = handoff.relative_to(ROOT).as_posix()
        return {}, "copy_repair", ("查本期 pack 与最近的 copy 回执，按 ID 补证、换题或修复写稿服务；"
                                   "完成输入修正后继续普通写稿批次。" + json.dumps(summary, ensure_ascii=False))
    raise FailedRun("本轮写稿时间已用尽，下次从已保存的稿件和证据继续")


def work_other_desks(stamp: str, deadline: float, stop: threading.Event,
                     hard_deadline: float | None = None, continue_copy: bool = False):
    """Proceed with unaffected assignments while the editor fills an open slot."""
    import api
    import copywrite
    journal = Journal(stamp, "other_desks")
    step = 0
    offered = set()
    failed_reserves = []
    service_retries = 0
    try:
        while not stop.is_set() and deadline - time.monotonic() >= 70:
            state = lineup_recovery.status(ROOT, stamp)
            if not state["open_slots"]:
                if not continue_copy or copywrite.pack(ROOT, stamp).get("quality", {}).get("ok"):
                    break
                step += 1
                journal.record("other_desks", copy_step=step)
            else:
                preview = page_work.save(ROOT, stamp, copywrite.pack(ROOT, stamp), state)
                step += 1
                journal.record("other_desks", page_work=preview["path"], copy_step=step)
            reserve_id = next((row["id"] for row in state["reserve_details"]
                               if row.get("needs_copy_for") and row["id"] not in offered), None)
            if reserve_id:
                _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "copy",
                                     "--date", stamp, "--reserve-id", reserve_id], journal,
                                    f"reserve-{step}", min(3600, max(1, (hard_deadline or deadline) - time.monotonic())),
                                    preserve_on_timeout=lambda: _copy_lock_busy(stamp))
                result = last_record(out)
                if result.get("code") == "copy_in_progress":
                    stop.wait(5)
                else:
                    offered.add(reserve_id)
                    if result.get("ok") is not True:
                        failed_reserves.append(reserve_id)
                continue
            _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "copy", "--materials", "--date", stamp],
                                journal, f"copy-{step}", min(3600, max(1, (hard_deadline or deadline) - time.monotonic())),
                                preserve_on_timeout=lambda: _copy_lock_busy(stamp))
            result = last_record(out)
            if result.get("code") == "copy_in_progress":
                stop.wait(5)
                continue
            if result.get("continue") is True:
                service_retries = 0
                continue
            if result.get("ok") is not True:
                failure = str(result.get("error") or "")
                if failure == "没有可用写稿 API" and service_retries < 1:
                    service_retries += 1
                    probe = api.preflight()
                    journal.record("other_desks", "running", writer_probe=probe.get("kind") or
                                   ("reachable" if probe.get("ok") else "unavailable"))
                    if not stop.wait(min(15, max(0, deadline - time.monotonic() - 70))):
                        continue
                outcome = ("writer_unavailable" if failure == "没有可用写稿 API" or
                           result.get("code") in {"writer_service_failure", "completion_truncated"}
                           else "awaiting_verified_reserves" if result.get("recovery", {}).get("open_slots")
                           else "copy_needs_revision")
                journal.record("other_desks", "deferred", outcome=outcome, error=failure,
                               failed_reserves=failed_reserves)
                return
            break
        if failed_reserves:
            journal.record("other_desks", "deferred", outcome="reserve_copy_failed",
                           failed_reserves=failed_reserves)
        else:
            journal.record("complete", "succeeded", outcome="ready_work_saved")
    except (OSError, ValueError, KeyError, FailedRun, subprocess.TimeoutExpired) as exc:
        journal.record("other_desks", "deferred", error=str(exc))


def verify_saved_sources(stamp: str, selected_signature: str | None = None):
    journal = Journal(stamp, "source_check")
    deadline = time.monotonic() + 180
    offset = 0
    result = {}
    try:
        for batch in range(1, 26):
            journal.record("sources", batch=batch, selected_signature=selected_signature or
                           selected_evidence_signature(stamp))
            _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "source",
                                 "--date", stamp, "--selected", "--offset", str(offset)],
                                journal, f"selected-{batch}", max(1, deadline - time.monotonic()))
            result = last_record(out)
            offset = result.get("next_offset")
            journal.record("sources", remaining=result.get("remaining"),
                           source_report=out.relative_to(ROOT).as_posix())
            if not result.get("ok") or offset is None or time.monotonic() >= deadline:
                break
        journal.record("complete", "succeeded" if result.get("complete") else "deferred")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        journal.record("sources", "deferred", error=str(exc))
    finally:
        try:
            journal.record(journal.data.get("stage", "sources"), journal.data.get("status", "running"),
                           selected_signature=selected_signature or journal.data.get("selected_signature"),
                           selected_signature_after=selected_evidence_signature(stamp))
        except (OSError, ValueError, KeyError, TypeError):
            pass


def _open_slot_signature(stamp: str) -> str:
    state = lineup_recovery.status(ROOT, stamp)
    slots = sorted(state.get("open_slots", []), key=lambda row: _stable_json(row))
    return _stable_json(slots)


def _completed_source_identity(stamp: str) -> tuple[str, str] | None:
    signature = selected_evidence_signature(stamp)
    path, run = _latest_source_run(stamp)
    if (not signature or not path.is_file() or run.get("stage") != "complete"
            or run.get("status") not in {"succeeded", "deferred"}
            or run.get("selected_signature") != signature
            or run.get("selected_signature_after", signature) != signature):
        return None
    return path.name, signature


def _copy_lock_busy(stamp: str) -> bool:
    import copywrite
    with copywrite._copy_lock(ROOT, stamp) as acquired:
        return not acquired


def _wait_for_copy_idle(journal: Journal, stamp: str, attempt: int, deadline: float,
                        hard_deadline: float,
                        result: dict, stage: str, reason: str) -> tuple[dict, str, str]:
    while stage == "copy_busy" and hard_deadline - time.monotonic() >= 70:
        threading.Event().wait(min(5, max(0, hard_deadline - time.monotonic() - 70)))
        result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
    if stage == "copy_busy":
        raise ActiveToolDeferred("后台修订或写稿仍持有锁；已保留事务和成稿，待下次安全接续")
    return result, stage, reason


def _pure_shortening_plan(reason: str) -> tuple[dict, str] | None:
    try:
        detail = json.loads(reason)
        plan = detail.get("revision_plan") if isinstance(detail, dict) else None
        revisions = plan.get("revisions") if isinstance(plan, dict) else None
        if (not isinstance(revisions, list) or not revisions
                or plan.get("revision_count") != len(revisions)):
            return None
        conditions = []
        for row in revisions:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not isinstance(row.get("evidence_digest"), str)
                    or type(row.get("current_chars")) is not int
                    or type(row.get("projected_chars")) is not int
                    or type(row.get("min_chars")) is not int
                    or type(row.get("max_chars")) is not int
                    or row["projected_chars"] >= row["current_chars"]
                    or row["max_chars"] >= row["current_chars"]
                    or not 0 <= row["min_chars"] <= row["max_chars"] <= 2800):
                return None
            conditions.append({key: row[key] for key in
                               ("id", "evidence_digest", "min_chars", "max_chars", "projected_chars")})
        condition = hashlib.sha256(_stable_json(conditions).encode("utf-8")).hexdigest()
        return plan, condition
    except (TypeError, ValueError, KeyError):
        return None


def _fit_layout_stalls(stamp: str) -> set[str]:
    stalled = set()
    for path in (ROOT / "schedule" / stamp).glob("*/run.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if record.get("mode") == "candidate":
                rows = record.get("fit_layout_stalled_conditions", [])
                if isinstance(rows, list):
                    stalled.update(row for row in rows if isinstance(row, str))
        except (OSError, ValueError, TypeError):
            continue
    return stalled


def _claim_editorial_state(attempts: dict, stage: str, reason: str, progress: str) -> bool | None:
    """Allow at most two requests for an unchanged blocker; None means stop."""
    key = (stage, reason, progress)
    prior = attempts.get(key, 0)
    if prior >= 2:
        return None
    attempts[key] = prior + 1
    return prior == 1


def candidate(args, journal: Journal, stamp: str, attempt: int, deadline: float,
              hard_deadline: float | None = None) -> dict:
    hard_deadline = hard_deadline or deadline
    result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
    if result.get("ok"):
        return {"outcome": "reused", "fingerprint": result["fingerprint"], "index": result["index"]}
    result, stage, reason = _wait_for_copy_idle(journal, stamp, attempt, deadline, hard_deadline,
                                                 result, stage, reason)
    if result.get("ok"):
        return {"outcome": "reused", "fingerprint": result["fingerprint"], "index": result["index"]}
    # A writer outage has a separate recovery path. It cannot invalidate
    # selection, image work or a review of drafts already on disk.
    preflight(args, journal, attempt, needs_writer=False)
    if stage == "copy":
        result, stage, reason = advance_copy(journal, stamp, attempt, 0, deadline, hard_deadline)
        if result.get("ok"):
            return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
    result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
    result, stage, reason = _wait_for_copy_idle(journal, stamp, attempt, deadline, hard_deadline,
                                                 result, stage, reason)
    if result.get("ok"):
        return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
    brief = (ROOT / "weekly_prompt.txt").read_text(encoding="utf-8")
    pending = pending_path(stamp, "candidate")
    previous_action = ""
    if pending.is_file():
        try:
            previous = json.loads(pending.read_text(encoding="utf-8"))
            previous_action = str(previous.get("reason", ""))[:700]
        except (OSError, ValueError, TypeError):
            pass
    # A changed draft, image or receipt can open another specific repair in the
    # same wake. An unchanged blocker gets one alternate route, then a checkpoint.
    attempts_by_state = {}
    fit_layout_attempts: dict[str, int] = {}
    fit_layout_stalled = _fit_layout_stalls(stamp)
    turn = 0
    withdraw_step = 0
    while deadline - time.monotonic() >= 210:
        progress_before = editorial_progress(stamp)
        if stage == "copy_withdraw":
            withdraw_step += 1
            try:
                detail = json.loads(reason)
                request = {"operation": "withdraw", "cause": "copy_preflight", **detail}
                _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "select", "--date", stamp,
                                     "--body", json.dumps(request, ensure_ascii=False)], journal,
                                    f"preflight-withdraw-{attempt}-{withdraw_step}", max(1, deadline - time.monotonic()))
                withdrawn = last_record(out)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise FailedRun("逐稿撤换请求无法核验：" + str(exc)) from exc
            journal.record("copy_withdraw", copy_withdraw_id=detail.get("id"),
                           copy_withdraw_ok=withdrawn.get("ok"), copy_withdraw_error=withdrawn.get("error", ""))
            if withdrawn.get("ok") is not True:
                raise FailedRun("逐稿撤换前置条件未通过：" + str(withdrawn.get("error") or "请核查当前回执"))
            result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
            if result.get("ok"):
                return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
            continue
        shrink_plan = _pure_shortening_plan(reason) if stage == "rebudget" else None
        if shrink_plan:
            fit_plan, projection_key = shrink_plan
            fit_condition = hashlib.sha256(_stable_json((projection_key, progress_before)).encode("utf-8")).hexdigest()
            used = fit_layout_attempts.get(fit_condition, 0)
            if fit_condition not in fit_layout_stalled and used < 2:
                remaining = int(deadline - time.monotonic())
                journal.record("fit_layout", fit_layout_condition=fit_condition,
                               fit_layout_story_ids=[row["id"] for row in fit_plan["revisions"]],
                               fit_layout_attempt=used + 1)
                fit_error = None
                try:
                    _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "fit-layout",
                                         "--date", stamp], journal,
                                        f"fit-layout-{attempt}-{used + 1}",
                                        min(3600, max(1, hard_deadline - time.monotonic())),
                                        progress=lambda: record_desk_progress(journal, stamp),
                                        preserve_on_timeout=lambda: _copy_lock_busy(stamp))
                    fit_result = last_record(out)
                except subprocess.TimeoutExpired as exc:
                    fit_error = str(exc)
                    fit_result = {"ok": False, "code": "fit_layout_timeout", "error": fit_error}
                if fit_result.get("code") in {"copy_in_progress", "copy_busy"}:
                    journal.record("fit_layout", fit_layout_busy=True,
                                   fit_layout_condition=fit_condition)
                    threading.Event().wait(min(30, max(0, deadline - time.monotonic() - 70)))
                    result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
                    result, stage, reason = _wait_for_copy_idle(journal, stamp, attempt, deadline,
                                                                 hard_deadline, result, stage, reason)
                    if result.get("ok"):
                        return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"],
                                "index": result["index"]}
                    continue
                fit_layout_attempts[fit_condition] = used + 1
                expected = fit_plan["revisions"][0]
                matches = (fit_result.get("id") == expected["id"]
                           and fit_result.get("evidence_digest") == expected["evidence_digest"]
                           and fit_result.get("min_chars") == expected["min_chars"]
                           and fit_result.get("max_chars") == expected["max_chars"])
                journal.record("fit_layout", fit_layout_code=fit_result.get("code"),
                               fit_layout_ok=fit_result.get("ok"), fit_layout_id=fit_result.get("id"),
                               fit_layout_matches_plan=matches, fit_layout_error=str(fit_result.get("error", ""))[:300])
                result, checked_stage, checked_reason = candidate_check(journal, stamp, attempt, deadline)
                result, checked_stage, checked_reason = _wait_for_copy_idle(journal, stamp, attempt, deadline,
                                                                             hard_deadline, result, checked_stage,
                                                                             checked_reason)
                if result.get("ok"):
                    return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"],
                            "index": result["index"]}
                if fit_result.get("code") == "revised" and fit_result.get("ok") is True:
                    stage, reason = checked_stage, checked_reason
                    if not matches:
                        fit_layout_stalled.add(fit_condition)
                        journal.record("fit_layout", fit_layout_stalled_conditions=sorted(fit_layout_stalled))
                        reason = json.dumps({"revised_story": fit_result, "revision_plan": fit_plan,
                                             "error": "正式修订结果与本次数值计划不一致，已重验本期；交编辑核对后再处理。"},
                                            ensure_ascii=False)
                    continue
                fit_layout_stalled.add(fit_condition)
                journal.record("fit_layout", fit_layout_stalled_conditions=sorted(fit_layout_stalled))
                if fit_result.get("code") == "source_needed":
                    stage = "source_repair"
                else:
                    stage = checked_stage if checked_stage not in {"rebudget", "source_repair"} else "rebudget"
                reason = json.dumps({"revision_plan": fit_plan, "fit_layout_result": fit_result,
                                     "after_check": checked_reason,
                                     "same_condition_attempts": fit_layout_attempts[fit_condition],
                                     "instructions": "自动定向修订未能完成；由采访或版面编辑核对证据或重新预算，不能重复执行同条件修订。"},
                                    ensure_ascii=False)
                continue
            if used >= 2:
                fit_layout_stalled.add(fit_condition)
                journal.record("fit_layout", fit_layout_stalled_conditions=sorted(fit_layout_stalled))
                reason = json.dumps({"revision_plan": fit_plan,
                                     "same_condition_attempts": used,
                                     "instructions": "该数值条件已达正式修订上限，交版面编辑重新核验或调整方案；不要重复自动修订。"},
                                    ensure_ascii=False)
            elif fit_condition in fit_layout_stalled:
                reason = json.dumps({"revision_plan": fit_plan,
                                     "instructions": "该数值条件此前已因待补证、无可行投影或写手故障停止自动修订；由采访或版面编辑处理，不重复调用。"},
                                    ensure_ascii=False)
        turn += 1
        state = (stage, reason, progress_before)
        alternate = _claim_editorial_state(attempts_by_state, stage, reason, progress_before)
        if alternate is None:
            raise FailedRun(f"{stage} 两条处理路径均未解决同一问题：{reason}")
        action = ("上一次同一问题未取得进展，改用处理策略中的替代路径。换已核来源、图片或同线选题；"
                  "若是回执退回，由相应独立工位打开原件或指定校样，补实证后复核。" if alternate else "")
        prompt = (f"刊头日期：{stamp}\n当前环节：{stage}\n本轮待办：{reason}\n{action}\n"
                  f"接续当前刊期已落盘成果。{brief}")
        if stage == "copy_preflight":
            prompt = (f"你是《星期时报》{stamp} 的独立逐稿核稿协调员。仅处理下列未通过预审的稿件：{reason}。"
                      "对不同 ID 可并行交独立核稿工位；逐稿调用 review_inputs(group='drafts',id=稿号)，"
                      "读取 rules/prose.md，通读编辑净稿，检查重复、歧义、套话及事实，打开该稿已存来源。"
                      "可确定的格式残留由文字编辑工具清理。用 put(kind='稿件预审') 保存真实回执，"
                      "写明实际正文锚点、来源定位和具体依据；有问题如实标待核或硬伤，不得编造通过。"
                      "保留其他稿件的有效回执。完成后交调度器决定下一步。")
        elif stage == "copy_classify":
            prompt = (f"你是《星期时报》{stamp} 的独立核稿工位。此稿在有记录的退修后再次被标硬伤：{reason}。"
                      "只核对该稿当前预审回执、修回正文及对应已存原件，区分无据或错误事实与可编辑格式、表述问题。"
                      "若确认该硬伤确为事实错误或证据不支持，在原回执中增加 issue_type='事实硬伤'；"
                      "若仅为格式、标签或可编辑文体问题，增加 issue_type='可编辑问题'。"
                      "保留原有 ID、正文哈希、证据摘要、status、依据和核稿人，使用 put(kind='稿件预审') 保存；"
                      "证据不够时保留待核，不得猜测或把格式问题标为事实硬伤。不要修改其他稿件或回执。")
        elif stage == "copy_edit_review":
            prompt = (f"你是《星期时报》{stamp} 的独立净文核稿工位。只处理该稿的可编辑问题：{reason}。"
                      "调用 review_inputs(group='drafts',id=稿号) 阅读实际净文、原稿和已存来源；"
                      "核对确定性净文是否消除制作残留且没有掩盖事实问题，不调用写手、不改动事实。"
                      "基于当前正文、净文及证据哈希，用 put(kind='稿件预审') 保存真实复核结果；"
                      "若仍有无据事实须标硬伤并说明，尚不能判断须标待核，不能为清除退单而虚报通过。")
        elif stage == "copy_revision":
            prompt = (f"你是《星期时报》{stamp} 的退修协调员。只处理这些逐稿预审退回：{reason}。"
                      "先读取对应 ID 的 review_inputs(group='drafts')，保留原稿哈希和具体退回依据，"
                      "对每稿调用 select 的 revise_story，传该稿当前 evidence_digest 和完整当前 story；"
                      "正式修订服务负责把原文与意见交回原写手。只修退回稿，不修改其他稿或制造事实。"
                      "修回后交独立核稿重新检查该稿；写手服务不可用或截断不是稿件不合格。"
                      "若返回 copy_in_progress，说明另一稿正在写作，保留退修并在原工位结束后重试；"
                      "不得把占锁视为退修失败或启动并发写稿。")
        elif stage == "reserve":
            prompt = (f"你是《星期时报》{stamp} 的备稿编辑。正式撤稿已经生效，当前待补版位：{reason}。"
                      "先看 pack.page_work.budget_advice 的当前版位、采访线与缺口，再查本期各线 feed。"
                      "从 feed 返回的备选线索和已存原件起步；待归线或缺日期的材料先查原件。"
                      "有多个独立空位时可把不同线的材料并行交取材工位。每核实一个选题就提交，随后再接下一项。"
                      "优先用已核且成稿的同刊备选；同线缺稿时从其他适合的采访线查可承担该职能的题。"
                      "用 mcp__desk__feed(date=刊期,url=原件链接)打开并留存原件，核实窗口、出处、定位及摘录。"
                      "调用 mcp__desk__select(date,evidence)，evidence 是 {operation:'reserve',story:完整单篇证据} 的 JSON；"
                      "重稿证据充足时规划 target_chars 为 2500–2800；如需成稿，正式写稿服务接手，可用 "
                      "{operation:'write_reserve',id:已登记编号} 接续。有既存合格成稿时可附 draft。"
                      "若 budget_advice.original_line_blockers 非空，按其采访线、稿件 ID 和实际缺口评估现有证据；"
                      "证据充分且可补足时，对该 ID 调用 select 的 revise_story，传当前 evidence_digest 和保持原 ID/标题/日期/采访线的完整 story，"
                      "min_chars、max_chars 均在 0–2800 内。修订成功后必须重新 pack、分版和全部独立审核；unchanged 不算进展。"
                      "接替一席就重新查询空位；所有空位关闭后移交排版。已退选题不得换标题或日期再投。重复选题立即换一条有独立原件的新闻。"
                      f"{action}")
        elif stage == "source_repair":
            prompt = (f"你是《星期时报》{stamp} 的来源与返修编辑。以下是当前刊期已核查的具体缺口：{reason}。"
                      "先按 ID 调用 mcp__desk__source_status(date,id) 读取逐事实原件状态；missing 先尝试打开已登记链接或已留存替代原件，"
                      "needs_review 必须打开对应留存原件核对定位和摘录，不可直接撤稿。补证后优先调用 select 的 revise_story，"
                      "传当前 evidence_digest 和保留原 ID、标题、日期、采访线的完整 story；修订不得删改未被来源报告标记的问题事实。"
                      "只有当前报告 complete 且稿件仍为 missing、尝试替代来源仍无支持时，才可提交 select withdraw："
                      "{operation:'withdraw',id,evidence_digest,cause:'missing_source',reason,alternatives_checked}，后两项各至少 12 字。"
                      "如有‘核稿具体退回’，以给出的当前候选指纹、回执 SHA-256 和证据摘要定位稿件；先按依据核对和修订，"
                      "仍不能支持才可用 cause:'copy_review' 并附 fingerprint、receipt_sha256，说明替代核实过程。"
                      "有开放版位时，其他工位正在并行约稿；不要重复启动同一备稿请求。修订、撤稿或补证后回到 pack、分版和独立核稿。")
        if turn == 1 and previous_action:
            prompt += f"\n上次未完成的原因：{previous_action}"
        if stage == "rebudget":
            prompt += ("\n由自动约稿编辑接手。用 pack.pagination.actions 找到缺口最小的同线组合。"
                       "有新事实则更新对应证据与篇幅，使用 copy_lineup 对该篇返工；证据不足则用本期其他已核备稿调整阵容。"
                       "若待办注明 fit-layout 数值条件已失败、待补证或达到两轮上限，不要重放同条件；先处理新证据或重新核验整刊分版。"
                       "保留其他已成稿、快讯与独版重稿。再次 pack 得到 pagination.ok 后把 pages 移交排版工位。")
        if stage == "image_repair":
            prompt += ("\n由配图工位只处理上述退回的图位；核对图片文件、来源和与原稿的对应，"
                       "保留其他合格配图及版式。使用正式 put 提交修正，不得编造图源或改稿；"
                       "调度器会重跑受影响候选的正式检查。")
        if stage == "makeup":
            prompt += ("\n本轮只处理版式和图片：重新 pack，核对各版稿号及图位，使用正式 put 提交完整 pages 和 figures；"
                       "修正缺图、图片无法访问或图文搭配不合格的问题，不要改稿或发布。"
                       "先读 rules/visual.md 的排版手册，按逐版实测对照其中的症状表及 rules/处理策略.md；轻微超限可先试 pages[].spacing=compact 并复验，"
                       "严重超限或大图失衡须移稿、调图或拆版，不用压缩掩盖问题；"
                       "必要缩编交正式修订工位，短版只补已审短讯或合规相关配图。只动受影响版，"
                       "保留稿件全文及可读字号；没有正式稿件时不得声称修好。"
                       "不要自行启动 compose、prepare 或 review；调度器会串行执行并反馈视觉结果。")
            pending_layout = ROOT / ".qwen" / "tmp" / f"pending-layout-{stamp}.json"
            if pending_layout.is_file():
                prompt += (f"\n发现本刊待恢复版式记录 {pending_layout.relative_to(ROOT).as_posix()}。先重新 pack 并核对其中稿号与当前入选阵容、"
                           "实际篇幅/版数、每版正文和全部图片的来源及使用依据；全部匹配才按记录调用正式 put 提交 pages 与 figures。"
                           "不匹配时只修受影响的稿件或图位，不另起整刊；随后必须重新 compose、prepare、review 和全部独立签样。")
        remaining = int(deadline - time.monotonic())
        command_budget = min(45 * 60, max(1, remaining - 120))
        handoff_drain = min(3600, max(0, hard_deadline - time.monotonic() - command_budget))
        budget = max(45, int(command_budget + handoff_drain))
        journal.record("candidate" if turn == 1 else "candidate_feedback", feedback_turn=turn,
                       work_stage=stage, editorial_blocker=reason, alternate_route=alternate)
        record_desk_progress(journal, stamp)
        # Use the tested visual model in the coordinator and its independent
        # stations so child requests inherit a supported output-token limit.
        stop = threading.Event()
        partner = None
        try:
            has_open_slots = bool(lineup_recovery.status(ROOT, stamp).get("open_slots"))
        except (OSError, ValueError, KeyError, TypeError):
            has_open_slots = False
        if has_open_slots or stage in {"copy_preflight", "copy_revision", "copy_classify", "copy_edit_review"}:
            partner = threading.Thread(target=work_other_desks,
                                       args=(stamp, deadline, stop, hard_deadline,
                                             stage in {"copy_preflight", "copy_revision", "copy_classify", "copy_edit_review"}), daemon=True)
            partner.start()

        starting_slots = _open_slot_signature(stamp)
        starting_source = _completed_source_identity(stamp)
        try:
            starting_drafts = _unreviewed_copy_versions(stamp) if stage == "copy_preflight" else set()
        except (OSError, ValueError, KeyError, TypeError):
            starting_drafts = set()
        handoff_signal = {}

        def safe_handoff() -> bool:
            try:
                if _open_slot_signature(stamp) != starting_slots:
                    handoff_signal["reason"] = "open_slots_changed"
                    return True
                source_identity = _completed_source_identity(stamp)
                if source_identity and source_identity != starting_source:
                    handoff_signal["reason"] = "source_check_completed"
                    return True
                if stage == "copy_preflight" and _unreviewed_copy_versions(stamp) - starting_drafts:
                    handoff_signal["reason"] = "new_draft_ready"
                    return True
            except (OSError, ValueError, KeyError, TypeError):
                return False
            return False

        handoff_after = 12 * 60 if stage in {"reserve", "source_repair"} else None
        timeout_error = None
        try:
            code, out, err = command([args.node, args.qwen_cli, "--model", "qwen3.8-flash",
                                      "-p", prompt, "--approval-mode", "auto-edit", "--allowed-mcp-server-names", "desk",
                                      "--max-wall-time", f"{budget}s", "--max-tool-calls", "400", "--output-format", "stream-json"],
                                     journal, f"qwen-{attempt}-{turn}", command_budget,
                                     progress=lambda: record_desk_progress(journal, stamp), editor_stream=True,
                                     handoff=safe_handoff,
                                     handoff_after=handoff_after, handoff_drain=handoff_drain,
                                     handoff_deadline=hard_deadline,
                                     handoff_state=handoff_signal)
        except subprocess.TimeoutExpired as exc:
            timeout_error = exc
        finally:
            stop.set()
            if partner:
                partner.join(timeout=max(0, hard_deadline - time.monotonic()))
                if partner.is_alive():
                    raise ActiveToolDeferred("后台写稿仍在提交；保留原写手和锁，待其完成后再接续")
        record_desk_progress(journal, stamp)
        if timeout_error:
            if editorial_progress(stamp) == progress_before:
                raise FailedRun("采编阶段到达本轮时限且没有可核验落盘进展；同一请求不自动重放") from timeout_error
            result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
            result, stage, reason = _wait_for_copy_idle(journal, stamp, attempt, deadline, hard_deadline,
                                                         result, stage, reason)
            if result.get("ok"):
                return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
            continue
        journal.record("candidate_review", process_exit=code, feedback_turn=turn)
        early_handoff = handoff_signal.get("completed") is True
        handoff_reason = handoff_signal.get("reason", "")
        result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
        result, stage, reason = _wait_for_copy_idle(journal, stamp, attempt, deadline, hard_deadline,
                                                     result, stage, reason)
        if stage == "copy":
            result, stage, reason = advance_copy(journal, stamp, attempt, turn, deadline, hard_deadline)
        if result.get("ok"):
            return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
        if not (handoff_reason == "open_slots_changed" and not lineup_recovery.status(ROOT, stamp).get("open_slots")) and transient_qwen_exit(out, err):
            raise FailedRun(f"采编服务暂不可用，已保存 {stage} 待办：{reason}", retryable=True, process_exit=code)
        progress_after = editorial_progress(stamp)
        if early_handoff and handoff_reason == "session_budget" and progress_after == progress_before:
            raise FailedRun(f"{stage} 本轮协作时段已用尽且没有可核验进展：{reason}")
        if alternate and state == (stage, reason, progress_after):
            raise FailedRun(f"{stage} 替代路径仍受阻：{reason}", process_exit=code)
    raise FailedRun(f"本轮时间已用尽，从 {stage} 继续：{reason}")


def pending_path(stamp: str, mode: str) -> Path:
    return ROOT / "schedule" / stamp / (mode + "-pending.json")


def set_pending(stamp: str, mode: str, reason: str, stage: str = "startup") -> None:
    path = pending_path(stamp, mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"edition": stamp, "mode": mode, "reason": reason,
                               "stage": stage, "resume_action": "从失败环节继续，核验既有成果；更换可用来源或处理服务后重试",
                               "updated_at": now().isoformat()}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def old_candidates(stamp: str) -> list[str]:
    folder = ROOT / "schedule"
    if not folder.is_dir():
        return []
    candidates = []
    for issue in folder.iterdir():
        if not issue.is_dir() or issue.name >= stamp:
            continue
        pending = issue / "candidate-pending.json"
        history = []
        for path in issue.glob('*/run.json'):
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
                if record.get('mode') in {'candidate', 'delivery_fallback'}:
                    history.append((path.stat().st_mtime_ns, record))
            except (OSError, ValueError, TypeError):
                continue
        last_time, last = max(history, key=lambda item: item[0]) if history else (0, {})
        delivered = (last.get('status') == 'succeeded' and last.get('outcome') == 'delivered'
                     and bool(last.get('github')) and bool(last.get('desktop')))
        if pending.is_file():
            pending_time = pending.stat().st_mtime_ns
            if not delivered or pending_time > last_time:
                candidates.append((pending_time, issue.name))
        elif history and not delivered:
            candidates.append((last_time, issue.name))
    return [name for _, name in sorted(candidates)]


def review_reading_proof(journal: Journal, stamp: str, current: dict) -> dict | None:
    """Measure the saved reading proof separately; it never creates a receipt."""
    import review
    source = ROOT / f"待审样报-{stamp}.html"
    if not source.is_file():
        return None
    folder = ROOT / "desk" / "版面" / stamp / "待审量尺"
    record_path = folder / "待审量尺.json"
    with layout_lock(stamp):
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        import catalog
        import issue_quality
        import layout_gaps
        import prelayout_measure
        version = hashlib.sha256(b"".join(Path(module.__file__).read_bytes()
                                          for module in (review, issue_quality, catalog, layout_gaps, prelayout_measure))).hexdigest()
        text = raw.decode("utf-8-sig")
        # Only reuse a self-contained proof; mutable linked assets require re-rendering.
        images = re.findall(r"<img\b[^>]*\bsrc=[\"']([^\"']+)", text, re.I)
        linked_css = re.search(r"<link\b[^>]*\brel=[\"']stylesheet[\"']", text, re.I)
        css_urls = re.findall(r"url\(\s*[\"']?([^)'\"]+)", text, re.I)
        external_script = re.search(r"<script\b[^>]*\bsrc=", text, re.I)
        reusable = (not linked_css and not external_script and not re.search(r"@import\b", text, re.I)
                    and all(url.startswith("data:") for url in images + css_urls))
        try:
            saved = json.loads(record_path.read_text(encoding="utf-8"))
            matches = (reusable and saved.get("input_sha256") == digest and saved.get("review_code_sha256") == version
                       and saved.get("publishable") is False and isinstance(saved.get("result"), dict)
                       and saved["result"].get("n", 0) > 0
                       and len(saved["result"].get("measure", [])) == saved["result"]["n"])
            for item in saved.get("result", {}).get("measure", []):
                files = [{"path": item.get("page"), "sha256": item.get("sha256")}, *item.get("mobile_proofs", [])]
                for entry in files:
                    name, expected = entry.get("path"), entry.get("sha256")
                    path = (folder / str(name)).resolve()
                    if (not isinstance(name, str) or not path.is_relative_to(folder.resolve()) or not path.is_file()
                            or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
                        matches = False
            if matches:
                return {"outcome": "reading_proof_reviewed", "publishable": False, "cached": True,
                        "index": source.relative_to(ROOT).as_posix(), "input_sha256": digest,
                        "layout": record_path.relative_to(ROOT).as_posix(), "visual_ok": saved["result"].get("ok") is True,
                        "visual_errors": saved["result"].get("errors") or ([saved["result"]["error"]] if saved["result"].get("error") else []),
                        "current_quality": current}
        except (OSError, ValueError, TypeError, KeyError):
            pass
        journal.record("reading_proof_review", input_sha256=digest)
        result = review.run(source, folder)
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise FailedRun("待审样报在量尺期间变化；请重新检查")
        record = {"date": stamp, "kind": "待审阅读样报量尺", "publishable": False,
                  "input_sha256": digest, "review_code_sha256": version,
                  "checked_at": now().isoformat(), "result": result}
        publish._atomic_write(record_path, json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"))
        return {"outcome": "reading_proof_reviewed", "publishable": False, "cached": False,
                "index": source.relative_to(ROOT).as_posix(), "input_sha256": digest,
                "layout": record_path.relative_to(ROOT).as_posix(), "visual_ok": result.get("ok") is True,
                "visual_errors": result.get("errors") or ([result["error"]] if result.get("error") else []),
                "current_quality": current}


def layout_only(args, journal: Journal, stamp: str, deadline: float) -> dict:
    """Prepare and measure this edition without selecting, writing or delivering."""
    import copywrite
    # A valid reviewed formal candidate always takes precedence over a reading proof.
    with layout_lock(stamp):
        try:
            context = publish.receipt_context(ROOT, stamp)
        except (OSError, ValueError, TypeError, KeyError):
            context = None
    if context:
        fingerprint, _, pages, _ = context
        return {"outcome": "layout_reviewed", "fingerprint": fingerprint, "pages": pages,
                "index": f"desk/版面/{stamp}/候选/index.html",
                "layout": f"desk/版面/{stamp}/layout.json"}
    try:
        packed = copywrite.pack(ROOT, stamp)
        quality = packed.get("quality", {})
        slots = lineup_recovery.status(ROOT, stamp).get("open_slots", [])
        current = {"ok": quality.get("ok") is True, "body_chars": quality.get("body_chars"),
                   "pending_ids": quality.get("pending_ids", []), "errors": quality.get("errors", []),
                   "open_slots": slots}
        plan = page_work.plan(ROOT, stamp, packed) if current["ok"] and not slots else {"ok": False}
        if not current["ok"] or slots or not plan.get("ok"):
            current["pagination_errors"] = plan.get("actions", [])
            result = review_reading_proof(journal, stamp, current)
            if result:
                return result
            raise FailedRun("当前阵容未满足正式排版要求，且没有同刊待审样报可检查")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        current = {"ok": False, "error": str(exc)}
        result = review_reading_proof(journal, stamp, current)
        if result:
            return result
        raise FailedRun("当前稿件无法核对，且没有同刊待审样报可检查：" + str(exc)) from exc
    context, stage, reason = prepare_layout(journal, stamp, 1, deadline)
    if not context:
        current["formal_layout_blocker"] = reason
    if not context and stage in {"makeup", "image_repair"}:
        import shutil
        args.node = args.node or shutil.which("node")
        if not args.qwen_cli:
            shim = shutil.which("qwen")
            if shim:
                candidate = (Path(shim).parent / ".." / "@qwen-code" / "qwen-code" / "cli-entry.js").resolve()
                if candidate.is_file():
                    args.qwen_cli = str(candidate)
        try:
            preflight(args, journal, 1, needs_writer=False, required_tools={"pack", "put", "compose", "prepare", "review", "images", "figure"})
        except (FailedRun, OSError, subprocess.TimeoutExpired) as exc:
            current["formal_layout_blocker"] = f"{reason}；排版工位不可用：{exc}"
            fallback = review_reading_proof(journal, stamp, current)
            if fallback:
                return fallback
            raise
        remaining = int(deadline - time.monotonic())
        if remaining < 60:
            raise FailedRun("时间不足以安全启动版面工位：" + reason)
        prompt = (f"你是《星期时报》{stamp} 排版与图片编辑。正式校验反馈：{reason}。"
                  "先读 rules/visual.md 的排版手册，再用 pack 取现有稿件、已有预排 pages 和合格配图；只修正受影响的版式或图位，"
                  "以正式 put 提交 pages 和 figures。不得选择、编写、修改稿件或发布。"
                  "随后由调度器执行 compose、prepare 和 review。")
        with layout_lock(stamp):
            code, out, _ = command([args.node, args.qwen_cli, "--model", "qwen3.8-flash", "-p", prompt,
                                    "--approval-mode", "auto-edit", "--allowed-mcp-server-names", "desk", "--max-wall-time", f"{remaining}s",
                                    "--max-tool-calls", "150", "--output-format", "stream-json"],
                                   journal, "layout-editor", remaining, editor_stream=True)
        context, stage, reason = prepare_layout(journal, stamp, 2, deadline)
    if not context:
        current["formal_layout_blocker"] = reason
        fallback = review_reading_proof(journal, stamp, current)
        if fallback:
            return fallback
        raise FailedRun(f"{stage or 'review'}：{reason}")
    fingerprint, _, pages, _ = context
    return {"outcome": "layout_reviewed", "fingerprint": fingerprint, "pages": pages,
            "index": f"desk/版面/{stamp}/候选/index.html",
            "layout": f"desk/版面/{stamp}/layout.json"}


def run_one(args, stamp: str, mode: str, seconds: int, hard_deadline: float | None = None) -> dict:
    journal = Journal(stamp, mode)
    try:
        with (nullcontext() if mode in {"check", "layout"} else edition_lock(stamp)):
            try:
                if mode not in {"check", "layout"}:
                    reconcile_interrupted(journal, stamp)
                    journal.record("startup", lock_acquired=True)
                journal.record("startup", attempt=1, process_exit=None)
                started = time.monotonic()
                if mode == "candidate":
                    deadline, hard_deadline = _candidate_deadlines(started, seconds, hard_deadline)
                else:
                    deadline, hard_deadline = started + seconds, started + seconds + 3600 - 60
                if mode == "collect":
                    # Historical editions must never acquire today's live sources.
                    if edition.issue_date(stamp) <= now().date():
                        raise FailedRun("刊期已到，不能用事后实时来源补采；保留既有资料")
                    try:
                        outcome = collect(journal, stamp, 1, deadline)
                    except FailedRun as exc:
                        if not exc.retryable or time.monotonic() + 70 >= deadline:
                            raise
                        journal.record("retry_wait", previous_error=str(exc), retry_delay_seconds=10)
                        time.sleep(10)
                        outcome = collect(journal, stamp, 2, deadline)
                    if outcome["outcome"] == "degraded" or (outcome["outcome"] == "no_items" and not outcome.get("materials_total")):
                        raise FailedRun(outcome.get("message", "采集暂无可用资料"))
                elif mode == "check":
                    preflight(args, journal, 1)
                    outcome = {"outcome": "dependencies_ready"}
                elif mode == "layout":
                    outcome = layout_only(args, journal, stamp, deadline)
                else:
                    try:
                        outcome = candidate(args, journal, stamp, 1, deadline, hard_deadline)
                    except FailedRun as exc:
                        if not exc.retryable or time.monotonic() + 70 >= deadline:
                            raise
                        journal.record("retry_wait", previous_error=str(exc), retry_delay_seconds=10)
                        time.sleep(10)
                        outcome = candidate(args, journal, stamp, 2, deadline, hard_deadline)
                    fingerprint = outcome["fingerprint"]
                    if time.monotonic() + 190 >= hard_deadline:
                        raise FailedRun("候选已保存但剩余运行窗口不足以安全投递；保留成品，下次仅接续交付")
                    for attempt in (1, 2):
                        journal.record("delivery", delivery_attempt=attempt)
                        try:
                            outcome = delivery.deliver(ROOT, stamp, fingerprint)
                            if outcome.get("outcome") != "delivered":
                                raise FailedRun("交付未完成")
                            break
                        except (OSError, ValueError, FailedRun) as exc:
                            if attempt == 2 or time.monotonic() + 190 >= hard_deadline:
                                raise
                            journal.record("retry_wait", previous_error=str(exc), retry_delay_seconds=10)
                            time.sleep(10)
                pending_path(stamp, mode).unlink(missing_ok=True)
                journal.record("complete", "succeeded", exit_code=0, **outcome)
            except Exception as exc:
                reason = "子进程超过运行时限" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                if mode in {"check", "layout"}:
                    journal.record(journal.data["stage"], "failed", exit_code=1, error=reason)
                else:
                    failed_stage = journal.data["stage"]
                    if mode == "candidate":
                        record_desk_progress(journal, stamp)
                    set_pending(stamp, mode, reason, failed_stage)
                    journal.record(failed_stage, "deferred", exit_code=0, error=reason,
                                   resume="按原周期恢复", process_exit=getattr(exc, "process_exit", None))
    except Exception as exc:
        # Lock contention leaves the owner's pending state untouched.
        journal.record(journal.data["stage"], "failed" if mode in {"check", "layout"} else "deferred",
                       exit_code=1 if mode in {"check", "layout"} else 0, error=str(exc), resume="按原周期恢复")
    print(json.dumps({**journal.data, "log": str(journal.path)}, ensure_ascii=True))
    return journal.data


def _candidate_deadlines(started: float, seconds: int, shared_hard_deadline: float | None = None) -> tuple[float, float]:
    issue_deadline = started + seconds
    run_hard_deadline = issue_deadline + 3600 - 60
    if shared_hard_deadline is not None:
        issue_deadline = min(issue_deadline, shared_hard_deadline)
        run_hard_deadline = min(run_hard_deadline, shared_hard_deadline)
    return issue_deadline, run_hard_deadline


def deliver_last_reviewed(stamp: str, deadline: float) -> None:
    """Walk back to the newest verifiable issue. Never label it as this edition."""
    proofs = sorted((ROOT / "desk" / "版面").glob("*/终审.json"),
                    key=lambda path: path.parent.name, reverse=True)
    for proof in proofs:
        previous = proof.parent.name
        if previous >= stamp:
            continue
        if time.monotonic() + 180 >= deadline:
            return
        journal = Journal(previous, "delivery_fallback")
        try:
            with edition_lock(previous):
                result = publish.final_status(ROOT, previous)
                if not result.get("ok"):
                    raise FailedRun(result.get("error") or "终审已失效")
                journal.record("delivery")
                result = delivery.deliver(ROOT, previous, result["fingerprint"])
                if result.get("outcome") != "delivered":
                    raise OSError("历史成品补投未完成")
                pending_path(previous, "candidate").unlink(missing_ok=True)
                journal.record("complete", "succeeded", exit_code=0, **result)
        except FailedRun as exc:
            journal.record("review", "deferred", exit_code=0, error=str(exc), resume="继续回查较早的有效成品")
        except (OSError, ValueError) as exc:
            journal.record("delivery", "deferred", exit_code=0, error=str(exc), resume="下次从该成品补投")
        print(json.dumps({**journal.data, "log": str(journal.path)}, ensure_ascii=True))
        if journal.data["stage"] != "review":
            return


def main() -> int:
    parser = argparse.ArgumentParser(description="星期时报定时任务")
    parser.add_argument("--date")
    parser.add_argument("--mode", choices=("collect", "candidate", "check", "layout"), default="candidate")
    parser.add_argument("--node")
    parser.add_argument("--qwen-cli")
    parser.add_argument("--writer-config")
    args = parser.parse_args()
    stamp = resolve_edition(args.date, args.mode == "collect")
    if args.writer_config:
        os.environ["MONDAY_TIMES_WRITER_CONFIG"] = str(Path(args.writer_config).resolve())
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    if args.mode != "candidate":
        result = run_one(args, stamp, args.mode, 25 * 60)
        return result["exit_code"]
    # Give the current issue the first opportunity and one oldest pending issue
    # the second. Their issue windows are separate, but they share this hard deadline.
    hard_deadline = time.monotonic() + 5 * 60 * 60 - 120
    old = old_candidates(stamp)[:1]
    current = run_one(args, stamp, "candidate", (110 if old else 235) * 60, hard_deadline)
    older = (run_one(args, old[0], "candidate", 110 * 60, hard_deadline)
             if old and time.monotonic() + 210 < hard_deadline else None)
    if current.get("status") == "deferred" and (not older or older.get("status") != "succeeded"):
        deliver_last_reviewed(stamp, hard_deadline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
