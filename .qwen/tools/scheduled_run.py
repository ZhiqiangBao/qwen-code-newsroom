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
REQUIRED_TOOLS = {"plan", "writer_status", "select", "copy_lineup", "pack", "put", "compose", "prepare", "review", "review_inputs"}
TRANSIENT_TYPE = {"NetworkError", "APIConnectionError", "APIConnectionTimeoutError", "ServiceUnavailableError", "RateLimitError"}
TRANSIENT_CODES = {"ETIMEDOUT", "ECONNRESET", "EAI_AGAIN", "ENETUNREACH", "UND_ERR_CONNECT_TIMEOUT", "UND_ERR_SOCKET", "EPIPE"}


class FailedRun(Exception):
    def __init__(self, message: str, *, retryable: bool = False, process_exit: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.process_exit = process_exit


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


def _editor_events(pipe, log_path: Path, disconnected: threading.Event) -> None:
    with log_path.open("ab") as log:
        try:
            _read_editor_events(pipe, log, disconnected)
        finally:
            pipe.close()


def _read_editor_events(pipe, log, disconnected: threading.Event) -> None:
    # Tool results can contain entire screenshots. Keep diagnostics without a
    # second copy of those images, article text, or source documents on disk.
    limit = 65536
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


def command(argv: list[str], journal: Journal, name: str, timeout: float,
            progress: Callable[[], None] | None = None, *, editor_stream: bool = False,
            completed: Callable[[], bool] | None = None, completion_grace: float = 5) -> tuple[int, Path, Path]:
    stdout = journal.path / f"{name}.stdout.log"
    stderr = journal.path / f"{name}.stderr.log"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        child = subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE if editor_stream else out, stderr=err,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        reader = None
        disconnected = threading.Event()
        if editor_stream:
            reader = threading.Thread(target=_editor_events, args=(child.stdout, stdout, disconnected), daemon=True)
            reader.start()
        completed_early = False

        def stop_child() -> None:
            if child.poll() is None:
                subprocess.run(["taskkill.exe", "/PID", str(child.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=15,
                               creationflags=subprocess.CREATE_NO_WINDOW)
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)

        try:
            deadline = time.monotonic() + timeout
            next_progress = time.monotonic() + 60
            completion_at = None
            while True:
                if disconnected.is_set():
                    raise FailedRun("Qwen 采编会话内的 desk 未连接，重建本期编辑台连接", retryable=True)
                remaining = max(0, deadline - time.monotonic())
                try:
                    interval = 2 if editor_stream or completed else 60
                    child.wait(timeout=min(interval, remaining) if progress or editor_stream or completed else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
                    if completed:
                        if completed():
                            if completion_at is None:
                                completion_at = time.monotonic()
                            if time.monotonic() - completion_at >= completion_grace:
                                stop_child()
                                completed_early = True
                                break
                        else:
                            completion_at = None
                    if progress and time.monotonic() >= next_progress:
                        progress()
                        next_progress = time.monotonic() + 60
        except BaseException:
            stop_child()
            raise
        finally:
            if reader:
                # A grandchild may inherit stdout after the immediate child exits.
                # Never wait indefinitely for that unrelated handle to close.
                reader.join(timeout=5)
                if reader.is_alive():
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


def mcp_check(journal: Journal, attempt: int) -> None:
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
    missing = REQUIRED_TOOLS - (names & set(desk["includeTools"]))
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


def preflight(args, journal: Journal, attempt: int, *, needs_writer: bool = True) -> None:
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
    mcp_check(journal, attempt)
    if not needs_writer:
        return
    # The Python server may pass its handshake while the actual CLI still
    # reports this project's server as pending approval.
    listing = subprocess.run([args.node, args.qwen_cli, "mcp", "list"], cwd=ROOT, capture_output=True,
                             timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
                             env={**os.environ, "NO_COLOR": "1"})
    plain = re.sub(r"\x1b\[[0-9;]*m", "", listing.stdout.decode("utf-8", errors="replace"))
    if listing.returncode or not re.search(r"(?m)^[^:\r\n]{0,8}\bdesk:[^\r\n]* - Connected\s*$", plain):
        raise FailedRun("Qwen 尚未连接此项目的 desk；部署时核对服务配置和项目专属授权")
    journal.record("mcp", qwen_desk="connected")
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


def finish_saved_layout(journal: Journal, stamp: str, attempt: int, deadline: float) -> str:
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
        if code or result.get("ok") is not True:
            problems = [result.get("error"), *result.get("errors", []), *result.get("issue", {}).get("errors", [])]
            details = [str(problem) for problem in problems if problem]
            if not details:
                return f"{stage} 未返回有效结果，回查该环节最近一次输出"
            shown = "；".join(details[:12])[:1800]
            return f"{stage} 有 {len(details)} 项未通过：{shown}。回查该环节最近一次完整输出。"
    return ""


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


def editorial_inputs(stamp: str) -> dict[str, str]:
    """Snapshot usable intermediate inputs, excluding generated proofs and caches."""
    desk = ROOT / "desk"
    paths = [desk / "证据" / f"{stamp}.json", desk / "版式" / f"{stamp}.json",
             desk / "版式" / f"{stamp}.css"]
    paths.extend(desk / "版面" / stamp / (name + ".json") for name in ("核稿", "核图", "终审"))
    for folder, pattern in ((desk / "稿件" / stamp, "*.md"),
                            (desk / "素材" / stamp, "**/*.md"),
                            (ROOT / "img" / stamp, "**/*")):
        paths.extend(folder.glob(pattern))
    return {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths if path.is_file()}


def candidate_check(journal: Journal, stamp: str, attempt: int, deadline: float) -> tuple[dict, str, str]:
    """Use the first failing production check to route the next editorial turn."""
    result = publish.final_status(ROOT, stamp)
    if result.get("ok"):
        return result, "delivery", ""
    if not (ROOT / "desk" / "证据" / f"{stamp}.json").is_file():
        return {}, "select", "从本期已归档资料选题、核实原件，保存入选证据表。"
    import copywrite
    try:
        packed = copywrite.pack(ROOT, stamp)
    except (OSError, ValueError) as exc:
        return {}, "select", f"本期证据或稿件无法读取：{exc}。核对已存原件并修正对应记录后复验。"
    recovery = lineup_recovery.status(ROOT, stamp)
    if recovery["open_slots"]:
        recovery = lineup_recovery.reconcile(ROOT, stamp)
        if recovery["open_slots"]:
            plan = page_work.save(ROOT, stamp, packed, recovery)
            return {}, "reserve", json.dumps({"版位": recovery["open_slots"], "全刊现缺字数": plan["issue_shortfall"],
                                             "各空位建议约稿字数": plan["suggested_target_chars"],
                                             "约稿角色与采访线": plan["budget_advice"]["slots"],
                                             "逐版待办": plan["budget_advice"]["actions"],
                                             "可预排稿": plan["path"]}, ensure_ascii=False)
        packed = copywrite.pack(ROOT, stamp)
    quality = packed.get("quality", {})
    if quality.get("ok") is not True:
        summary = {key: quality.get(key) for key in ("errors", "pending_ids", "action")}
        return {}, "copy", "按 pack 的缺口仅处理对应稿件，补证或换题后复验。\n" + json.dumps(summary, ensure_ascii=False)
    pagination = page_work.plan(ROOT, stamp, packed)
    if not pagination["ok"]:
        return {}, "rebudget", "\n".join(pagination["actions"])
    if not (ROOT / "desk" / "版式" / f"{stamp}.json").is_file():
        return {}, "makeup", "pack.pagination.pages 给出按实际稿量验算的各版组合；编排工位安排合格配图，提交 pages 与 figures 后复验。"
    try:
        edition.require_current_layout(ROOT, stamp)
    except ValueError as exc:
        return {}, "makeup", str(exc)
    try:
        context = publish.receipt_context(ROOT, stamp)
    except (OSError, ValueError, TypeError, KeyError):
        blocker = finish_saved_layout(journal, stamp, attempt, deadline)
        if blocker:
            return {}, "review", blocker
        result = publish.final_status(ROOT, stamp)
        if result.get("ok"):
            return result, "delivery", ""
        context = publish.receipt_context(ROOT, stamp)
    fingerprint, stories, _, figures = context
    folder = ROOT / "desk" / "版面" / stamp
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


def advance_copy(journal: Journal, stamp: str, attempt: int, turn: int, deadline: float) -> tuple[dict, str, str]:
    """Drain the writer's persisted one-story queue before asking for editorial decisions."""
    step = 0
    handoff = ROOT / "schedule" / stamp / "写稿返工.json"
    while deadline - time.monotonic() >= 70:
        step += 1
        journal.record("copy", copy_step=step)
        _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "copy", "--date", stamp, "--materials"],
                            journal, f"copy-{attempt}-{turn}-{step}", deadline - time.monotonic(),
                            progress=lambda: record_desk_progress(journal, stamp))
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


def work_other_desks(stamp: str, deadline: float, stop: threading.Event):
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
                break
            preview = page_work.save(ROOT, stamp, copywrite.pack(ROOT, stamp), state)
            step += 1
            journal.record("other_desks", page_work=preview["path"], copy_step=step)
            reserve_id = next((row["id"] for row in state["reserve_details"]
                               if row.get("needs_copy_for") and row["id"] not in offered), None)
            if reserve_id:
                _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "copy",
                                     "--date", stamp, "--reserve-id", reserve_id], journal,
                                    f"reserve-{step}", min(900, deadline - time.monotonic()))
                result = last_record(out)
                if result.get("code") == "copy_in_progress":
                    stop.wait(5)
                else:
                    offered.add(reserve_id)
                    if result.get("ok") is not True:
                        failed_reserves.append(reserve_id)
                continue
            _, out, _ = command([sys.executable, "-B", ".qwen/tools/desk.py", "copy", "--materials", "--date", stamp],
                                journal, f"copy-{step}", min(900, deadline - time.monotonic()))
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


def verify_saved_sources(stamp: str):
    journal = Journal(stamp, "source_check")
    deadline = time.monotonic() + 180
    offset = 0
    try:
        for batch in range(1, 26):
            journal.record("sources", batch=batch)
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


def candidate(args, journal: Journal, stamp: str, attempt: int, deadline: float) -> dict:
    result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
    if result.get("ok"):
        return {"outcome": "reused", "fingerprint": result["fingerprint"], "index": result["index"]}
    # A writer outage has a separate recovery path. It cannot invalidate
    # selection, image work or a review of drafts already on disk.
    preflight(args, journal, attempt, needs_writer=False)
    if attempt == 1 and (ROOT / "desk" / "证据" / f"{stamp}.json").is_file():
        threading.Thread(target=verify_saved_sources, args=(stamp,)).start()
    if stage == "copy":
        result, stage, reason = advance_copy(journal, stamp, attempt, 0, deadline)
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
    turn = 0
    while deadline - time.monotonic() >= 70:
        turn += 1
        inputs = tuple(sorted(editorial_inputs(stamp).items()))
        state = (stage, reason, inputs)
        prior = attempts_by_state.get(state, 0)
        if prior >= 2:
            raise FailedRun(f"{stage} 两条处理路径均未解决同一问题：{reason}")
        alternate = prior == 1
        attempts_by_state[state] = prior + 1
        action = ("上一次同一问题未取得进展，改用处理策略中的替代路径。换已核来源、图片或同线选题；"
                  "若是回执退回，由相应独立工位打开原件或指定校样，补实证后复核。" if alternate else "")
        prompt = (f"刊头日期：{stamp}\n当前环节：{stage}\n本轮待办：{reason}\n{action}\n"
                  f"接续当前刊期已落盘成果。{brief}")
        if stage == "reserve":
            prompt = (f"你是《星期时报》{stamp} 的备稿编辑。正式撤稿已经生效，当前待补版位：{reason}。"
                      "先看 pack.page_work.budget_advice 的当前版位、采访线与缺口，再查本期各线 feed。"
                      "从 feed 返回的备选线索和已存原件起步；待归线或缺日期的材料先查原件。"
                      "有多个独立空位时可把不同线的材料并行交取材工位。每核实一个选题就提交，随后再接下一项。"
                      "优先用已核且成稿的同刊备选；同线缺稿时从其他适合的采访线查可承担该职能的题。"
                      "用 mcp__desk__feed(date=刊期,url=原件链接)打开并留存原件，核实窗口、出处、定位及摘录。"
                      "调用 mcp__desk__select(date,evidence)，evidence 是 {operation:'reserve',story:完整单篇证据} 的 JSON；"
                      "重稿证据充足时规划 target_chars 为 2500–2800；如需成稿，正式写稿服务接手，可用 "
                      "{operation:'write_reserve',id:已登记编号} 接续。有既存合格成稿时可附 draft。"
                      "接替一席就重新查询空位；所有空位关闭后移交排版。已退选题不得换标题或日期再投。重复选题立即换一条有独立原件的新闻。"
                      f"{action}")
        if turn == 1 and previous_action:
            prompt += f"\n上次未完成的原因：{previous_action}"
        if stage == "rebudget":
            prompt += ("\n由自动约稿编辑接手。用 pack.pagination.actions 找到缺口最小的同线组合。"
                       "有新事实则更新对应证据与篇幅，使用 copy_lineup 对该篇返工；证据不足则用本期其他已核备稿调整阵容。"
                       "保留其他已成稿、快讯与独版重稿。再次 pack 得到 pagination.ok 后把 pages 移交排版工位。")
        remaining = int(deadline - time.monotonic())
        budget = max(45, min(45 * 60, remaining - 20))
        journal.record("candidate" if turn == 1 else "candidate_feedback", feedback_turn=turn,
                       work_stage=stage, editorial_blocker=reason, alternate_route=alternate)
        record_desk_progress(journal, stamp)
        # Use the tested visual model in the coordinator and its independent
        # stations so child requests inherit a supported output-token limit.
        stop = threading.Event()
        partner = None
        if stage == "reserve":
            partner = threading.Thread(target=work_other_desks, args=(stamp, deadline, stop), daemon=True)
            partner.start()

        def reserve_done() -> bool:
            try:
                state = lineup_recovery.status(ROOT, stamp)
                return state.get("ok") is True and not state.get("open_slots")
            except (OSError, ValueError, KeyError, TypeError):
                return False

        try:
            code, out, err = command([args.node, args.qwen_cli, "--model", "qwen3.8-flash",
                                      "-p", prompt, "--approval-mode", "auto-edit",
                                      "--max-wall-time", f"{budget}s", "--max-tool-calls", "400", "--output-format", "stream-json"],
                                     journal, f"qwen-{attempt}-{turn}", min(budget, max(1, deadline - time.monotonic())),
                                     progress=lambda: record_desk_progress(journal, stamp), editor_stream=True,
                                     completed=reserve_done if stage == "reserve" else None)
        except subprocess.TimeoutExpired as exc:
            raise FailedRun("采编阶段超过运行时限，保存进度后重试", retryable=True) from exc
        finally:
            stop.set()
            if partner:
                # A draft already being written keeps its exclusive lock and
                # may finish; the coordinator can inspect the current issue.
                partner.join(timeout=5)
        record_desk_progress(journal, stamp)
        journal.record("candidate_review", process_exit=code, feedback_turn=turn)
        reserve_completed = stage == "reserve" and reserve_done()
        result, stage, reason = candidate_check(journal, stamp, attempt, deadline)
        if stage == "copy":
            result, stage, reason = advance_copy(journal, stamp, attempt, turn, deadline)
        if result.get("ok"):
            return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
        if not reserve_completed and transient_qwen_exit(out, err):
            raise FailedRun(f"采编服务暂不可用，已保存 {stage} 待办：{reason}", retryable=True, process_exit=code)
        if alternate and state == (stage, reason, tuple(sorted(editorial_inputs(stamp).items()))):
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


def run_one(args, stamp: str, mode: str, seconds: int) -> dict:
    journal = Journal(stamp, mode)
    try:
        with (nullcontext() if mode == "check" else edition_lock(stamp)):
            try:
                if mode != "check":
                    reconcile_interrupted(journal, stamp)
                    journal.record("startup", lock_acquired=True)
                journal.record("startup", attempt=1, process_exit=None)
                deadline = time.monotonic() + seconds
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
                else:
                    try:
                        outcome = candidate(args, journal, stamp, 1, deadline)
                    except FailedRun as exc:
                        if not exc.retryable or time.monotonic() + 70 >= deadline:
                            raise
                        journal.record("retry_wait", previous_error=str(exc), retry_delay_seconds=10)
                        time.sleep(10)
                        outcome = candidate(args, journal, stamp, 2, deadline)
                    fingerprint = outcome["fingerprint"]
                    for attempt in (1, 2):
                        journal.record("delivery", delivery_attempt=attempt)
                        try:
                            outcome = delivery.deliver(ROOT, stamp, fingerprint)
                            if outcome.get("outcome") != "delivered":
                                raise FailedRun("交付未完成")
                            break
                        except (OSError, ValueError, FailedRun) as exc:
                            if attempt == 2 or time.monotonic() + 190 >= deadline:
                                raise
                            journal.record("retry_wait", previous_error=str(exc), retry_delay_seconds=10)
                            time.sleep(10)
                pending_path(stamp, mode).unlink(missing_ok=True)
                journal.record("complete", "succeeded", exit_code=0, **outcome)
            except Exception as exc:
                reason = "子进程超过运行时限" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                if mode == "check":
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
        journal.record(journal.data["stage"], "failed" if mode == "check" else "deferred",
                       exit_code=1 if mode == "check" else 0, error=str(exc), resume="按原周期恢复")
    print(json.dumps({**journal.data, "log": str(journal.path)}, ensure_ascii=True))
    return journal.data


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
    parser.add_argument("--mode", choices=("collect", "candidate", "check"), default="candidate")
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
    # the second. Each has a separate deadline and edition lock.
    deadline = time.monotonic() + 4 * 60 * 60
    old = old_candidates(stamp)[:1]
    current = run_one(args, stamp, "candidate", (110 if old else 235) * 60)
    older = run_one(args, old[0], "candidate", 110 * 60) if old else None
    if current.get("status") == "deferred" and (not older or older.get("status") != "succeeded"):
        deliver_last_reviewed(stamp, deadline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
