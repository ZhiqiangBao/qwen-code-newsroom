"""Windows task entry point for precollection and candidate generation."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import edition
import publish
import delivery


ROOT = Path(__file__).resolve().parents[2]
CHINA_TIME = timezone(timedelta(hours=8))
RETRY_DELAY = 600
REQUIRED_TOOLS = {"plan", "writer_status", "select", "copy_lineup", "compose", "prepare", "review"}
TRANSIENT_TYPE = {"NetworkError", "APIConnectionError", "APIConnectionTimeoutError", "ServiceUnavailableError", "RateLimitError"}
TRANSIENT_CODES = {"ETIMEDOUT", "ECONNRESET", "EAI_AGAIN", "ENETUNREACH", "UND_ERR_CONNECT_TIMEOUT"}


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


class Journal:
    def __init__(self, stamp: str, mode: str):
        started = now()
        folder = ROOT / "schedule" / stamp
        folder.mkdir(parents=True, exist_ok=True)
        self.path = Path(tempfile.mkdtemp(prefix=f"{started:%Y%m%d-%H%M%S}-{mode}-", dir=folder))
        self.began = time.monotonic()
        self.data = {"edition": stamp, "mode": mode, "started_at": started.isoformat(), "attempt": 0}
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


def command(argv: list[str], journal: Journal, name: str, timeout: float,
            progress: Callable[[], None] | None = None) -> tuple[int, Path, Path]:
    stdout = journal.path / f"{name}.stdout.log"
    stderr = journal.path / f"{name}.stderr.log"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        child = subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=err, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = time.monotonic() + timeout
            while True:
                remaining = max(0, deadline - time.monotonic())
                try:
                    child.wait(timeout=min(60, remaining) if progress else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
                    progress()
        except BaseException:
            if child.poll() is None:
                subprocess.run(["taskkill.exe", "/PID", str(child.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=15,
                               creationflags=subprocess.CREATE_NO_WINDOW)
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)
            raise
    return child.returncode, stdout, stderr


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


def preflight(args, journal: Journal, attempt: int) -> None:
    journal.record("runtime", attempt=attempt)
    for path in (args.node, args.qwen_cli, args.writer_config):
        if not path or not Path(path).is_file():
            raise FailedRun("缺少 Node、Qwen CLI 或写稿配置文件")
    code, _, _ = command([args.node, args.qwen_cli, "--version"], journal, f"qwen-version-{attempt}", 25)
    if code:
        raise FailedRun("Qwen CLI 启动失败", process_exit=code)
    journal.record("mcp")
    mcp_check(journal, attempt)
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
            return "、".join(str(problem) for problem in problems if problem) or f"{stage} 未完成，见 {out.name}"
    return ""


def record_desk_progress(journal: Journal, stamp: str) -> None:
    desk = ROOT / "desk"
    proof = desk / "版面" / stamp
    saved = {
        "materials": sum(1 for p in (desk / "素材" / stamp).glob("*/*.md") if p.is_file()),
        "evidence": (desk / "证据" / f"{stamp}.json").is_file(),
        "drafts": sum(1 for p in (desk / "稿件" / stamp).glob("*.md") if p.is_file()),
        "layout": (desk / "版式" / f"{stamp}.json").is_file(),
        "images": sum(1 for p in (ROOT / "img" / stamp).glob("*") if p.is_file()),
        "proofs": sum(1 for p in proof.glob("*.png") if p.is_file()),
    }
    if saved != journal.data.get("saved"):
        journal.record("candidate", saved=saved)


def editorial_inputs(stamp: str) -> dict[str, str]:
    """Snapshot usable intermediate inputs, excluding generated proofs and caches."""
    desk = ROOT / "desk"
    paths = [desk / "证据" / f"{stamp}.json", desk / "版式" / f"{stamp}.json",
             desk / "版式" / f"{stamp}.css"]
    for folder, pattern in ((desk / "稿件" / stamp, "**/*"),
                            (desk / "素材" / stamp, "**/*.md"),
                            (ROOT / "img" / stamp, "**/*")):
        paths.extend(folder.glob(pattern))
    return {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths if path.is_file()}


def candidate(args, journal: Journal, stamp: str, attempt: int, deadline: float) -> dict:
    existing = publish.final_status(ROOT, stamp)
    if existing.get("ok"):
        return {"outcome": "reused", "fingerprint": existing["fingerprint"], "index": existing["index"]}
    blocker = ""
    layout = ROOT / "desk" / "版式" / f"{stamp}.json"
    if layout.is_file():
        blocker = finish_saved_layout(journal, stamp, attempt, deadline)
        if not blocker:
            result = publish.final_status(ROOT, stamp)
            if result.get("ok"):
                return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
            blocker = result["error"]
        journal.record("editor_needed", editorial_blocker=blocker)
    preflight(args, journal, attempt)
    brief = (ROOT / "weekly_prompt.txt").read_text(encoding="utf-8")
    prompt = f"刊头日期：{stamp}\n\n{brief}\n\n必须交给独立 layout-check 工位逐版检查实际桌面和手机候选，核对核稿、核图及量尺回执后通过 put(kind=终审) 保存当前指纹的终审记录；无法核实时记录具体阻碍及替代动作，不得代填通过。"
    pending = pending_path(stamp, "candidate")
    try:
        previous = json.loads(pending.read_text(encoding="utf-8"))
        prompt += (f"\n上次在 {previous.get('stage', '未知环节')} 遇阻：{str(previous.get('reason', ''))[:500]}。"
                   f"恢复动作：{previous.get('resume_action', '核验已保存成果后继续')}。请处理原因并验证，不要原样重复失败操作。")
    except (OSError, ValueError, TypeError):
        pass
    if blocker:
        prompt += f"\n本期已有版式。编辑台发现以下待修项，请从对应稿件或版位继续：{blocker}"
    before = editorial_inputs(stamp)
    for turn in (1, 2):
        remaining = int(deadline - time.monotonic())
        if remaining < 60:
            raise FailedRun("本次运行时间已用尽")
        # Leave time for one feedback turn and machine verification under the same deadline.
        budget = max(60, remaining * 3 // 4) if turn == 1 and remaining >= 120 else remaining
        journal.record("candidate" if turn == 1 else "candidate_feedback", feedback_turn=turn)
        record_desk_progress(journal, stamp)
        name = f"qwen-{attempt}" + ("-feedback" if turn == 2 else "")
        code, out, err = command([args.node, args.qwen_cli, "-p", prompt, "--approval-mode", "auto-edit",
                                  "--max-wall-time", f"{budget}s", "--max-tool-calls", "400", "--output-format", "json"],
                                 journal, name, remaining,
                                 progress=lambda: record_desk_progress(journal, stamp))
        record_desk_progress(journal, stamp)
        journal.record("candidate_review", process_exit=code, feedback_turn=turn)
        result = publish.final_status(ROOT, stamp)
        if not result.get("ok") and layout.is_file():
            blocker = finish_saved_layout(journal, stamp, attempt, deadline)
            result = {"error": blocker} if blocker else publish.final_status(ROOT, stamp)
        if result.get("ok"):
            return {"outcome": "candidate_ready", "fingerprint": result["fingerprint"], "index": result["index"]}
        reason = result.get("error") or "未生成可核验的候选"
        # A CLI-reported error is not an editorial request, even if its process exited zero.
        cli_error = last_record(out).get("error") or last_record(err).get("error")
        after = editorial_inputs(stamp)
        if (turn == 1 and not journal.data.get("feedback_used") and not code and not cli_error
                and any(not name.startswith("img/") for name in after) and after != before
                and deadline - time.monotonic() >= 60):
            missing = []
            if not (ROOT / "desk" / "证据" / f"{stamp}.json").is_file():
                missing.append("证据")
            if not any((ROOT / "desk" / "稿件" / stamp).glob("*.md")):
                missing.append("稿件")
            if not layout.is_file():
                missing.append("版式")
            details = f"机器验收未通过：{reason}"
            if missing:
                details += "；缺少输入：" + "、".join(missing)
            journal.record("editor_needed", editorial_blocker=details, feedback_turn=2, feedback_used=True)
            prompt = (f"刊头日期：{stamp}\n\n{brief}\n\n已有中间成果，请继续完成本期。"
                      f"{details}。请针对这些问题补齐或修正，然后重新准备和检查候选，并交独立 layout-check 工位检查及保存当前指纹终审。")
            continue
        failure = f"候选校验未通过：{reason}" if not code else f"Qwen 退出且无可用候选：{reason}"
        raise FailedRun(failure, retryable=bool(code and transient_qwen_exit(out, err)), process_exit=code)
    raise FailedRun("候选校验未通过")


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
        with edition_lock(stamp):
            try:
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
    """Try at most one latest prior finished issue, without presenting it as this issue."""
    if time.monotonic() + 180 >= deadline:
        return
    proofs = [p for p in (ROOT / 'desk' / '版面').glob('*/终审.json') if p.parent.name < stamp]
    if not proofs:
        return
    proof = max(proofs, key=lambda p: p.parent.name)
    previous = proof.parent.name
    journal = Journal(previous, 'delivery_fallback')
    try:
        with edition_lock(previous):
            result = publish.final_status(ROOT, previous)
            if not result.get('ok'):
                raise FailedRun('最近终审已失效：' + result.get('error', '无法核验'))
            journal.record('delivery')
            result = delivery.deliver(ROOT, previous, result['fingerprint'])
            if result.get('outcome') != 'delivered':
                raise FailedRun('历史成品补投未完成')
            pending_path(previous, 'candidate').unlink(missing_ok=True)
            journal.record('complete', 'succeeded', exit_code=0, **result)
    except Exception as exc:
        journal.record('delivery', 'deferred', exit_code=0, error=str(exc), resume='按原周期恢复')
    print(json.dumps({**journal.data, 'log': str(journal.path)}, ensure_ascii=True))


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
