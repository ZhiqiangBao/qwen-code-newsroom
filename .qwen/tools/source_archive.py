"""Capture actual fetched article responses and retain verifiable provenance."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import catalog
import edition
import net

MAX_ORIGINAL_BYTES = net.PUBLIC_MAX_BYTES
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ARTICLES = 200
MAX_BODY_CHARS = 40_000


def _url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("来源须为不含账户信息的 HTTP(S) 文章链接")
        return catalog.canonical_url(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("来源须为不含账户信息的 HTTP(S) 文章链接") from exc


def _folder(root: Path, stamp: str) -> Path:
    edition.issue_date(stamp)
    path = Path(root).resolve() / "desk" / "素材" / stamp
    if not path.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError("素材目录超出项目范围")
    return path


def read(root: Path, stamp: str) -> dict:
    path = _folder(root, stamp) / "资料.json"
    if not path.is_file():
        return {"date": stamp, "materials": []}
    document = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(document, dict) or document.get("date") != stamp
            or not isinstance(document.get("materials"), list)
            or any(not isinstance(row, dict) for row in document["materials"])):
        raise ValueError(f"资料归档无法读取，已保留原文件 {path}")
    return document


@contextmanager
def _lock(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ".source-archive.lock"
    if not path.resolve().is_relative_to(folder.resolve()):
        raise ValueError("原件锁路径超出素材目录")
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".capture-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _body(raw: bytes, content_type: str) -> str:
    text = net.decode(raw, content_type)
    if not catalog._material_text(text):
        raise ValueError("来源未返回足够的文章正文，或返回验证/错误页面")
    body = catalog.article_body(text)
    if len(body) > MAX_BODY_CHARS:
        raise ValueError(f"正文超过 {MAX_BODY_CHARS} 字上限，未保存截断原件")
    return body


def _valid_snapshot(root: Path, row: dict) -> bool:
    snapshot = row.get("snapshot")
    if not isinstance(snapshot, dict):
        return False
    raw_path = snapshot.get("raw_path")
    body_path = snapshot.get("body_path")
    if not isinstance(raw_path, str) or not isinstance(body_path, str):
        return False
    root = Path(root).resolve()
    raw = (root / raw_path).resolve()
    body = (root / body_path).resolve()
    if not raw.is_relative_to(root) or not body.is_relative_to(root) or not raw.is_file() or not body.is_file():
        return False
    if raw.stat().st_size > MAX_ORIGINAL_BYTES or body.stat().st_size > MAX_BODY_CHARS * 4:
        return False
    return (hashlib.sha256(raw.read_bytes()).hexdigest() == snapshot.get("sha256")
            and hashlib.sha256(body.read_bytes()).hexdigest() == snapshot.get("body_sha256"))


def refresh_news_bodies(root: Path, stamp: str) -> int:
    """Re-index verified MAL snapshots without replacing original bytes or old text."""
    root = root.resolve()
    folder = _folder(root, stamp)
    with _lock(folder):
        document = read(root, stamp)
        changed = 0
        stored = _stored_bytes(folder)
        for row in document["materials"]:
            if not (row.get("url") or "").startswith("https://myanimelist.net/news/"):
                continue
            if not _valid_snapshot(root, row):
                continue
            snap = row["snapshot"]
            raw = (root / snap["raw_path"]).read_bytes()
            if b"news-container" not in raw:
                continue
            body = _body(raw, snap["content_type"])
            data = body.encode("utf-8")
            checksum = hashlib.sha256(data).hexdigest()
            if checksum == snap["body_sha256"]:
                continue
            path = folder / "原件" / f"{snap['sha256']}.{checksum[:12]}.txt"
            if not path.resolve().is_relative_to(folder.resolve()):
                raise ValueError("原件路径超出素材目录")
            if path.exists():
                if path.read_bytes() != data:
                    raise ValueError("提取正文路径冲突")
            else:
                stored += len(data)
                if stored > MAX_TOTAL_BYTES:
                    raise ValueError("本期存档超过总量限制")
                _atomic(path, data)
            snap.update(body_path=path.relative_to(root).as_posix(), body_sha256=checksum,
                        body_chars=len(body))
            row.update(excerpt=body[:4000], excerpt_origin="page")
            changed += 1
        if changed:
            _atomic(folder / "资料.json", (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return changed


def available_originals(root: Path, stamp: str, *, keys: set[str] | None = None) -> dict:
    """Return intact archived originals keyed by canonical URL, without network access."""
    result = {}
    for row in read(Path(root), stamp)["materials"]:
        try:
            key = catalog.canonical_url(row.get("url") or "")
            if key and (keys is None or key in keys) and _valid_snapshot(Path(root), row):
                result[key] = {"body_path": row["snapshot"]["body_path"],
                               "raw_path": row["snapshot"]["raw_path"], "row": row}
        except (OSError, ValueError, KeyError):
            continue
    return result


def require_collected_sources(root: Path, stamp: str, stories) -> None:
    """Commission new assignments only from material already available to the desk."""
    rows = list(stories)
    if not rows:
        return
    originals = available_originals(root, stamp)
    missing = {}
    for story in rows:
        used = {ref["source"] for fact in story["facts"] for ref in fact["refs"]}
        urls = [src["url"] for src in story["sources"] if src["id"] in used
                and catalog.canonical_url(src["url"]) not in originals]
        if urls:
            missing[story["id"]] = urls
    if missing:
        raise ValueError("本次约稿所用原文不在采集库，按稿号从 feed 的现有全文换题后提交：" +
                         json.dumps(missing, ensure_ascii=False))


def _publication_tag_matches(root: Path, snapshot: dict, ref: dict) -> bool:
    """Match an explicit article timestamp tag only in the verified HTML original."""
    from html.parser import HTMLParser
    if "article:published_time" not in ref.get("locator", ""):
        return False
    excerpt = ref.get("excerpt", "").strip()
    if not excerpt.lower().startswith("<meta "):
        return False

    class PublicationTime(HTMLParser):
        matched = False

        def handle_starttag(self, tag, attrs):
            if (tag == "meta" and dict(attrs).get("property") == "article:published_time"
                    and dict(attrs).get("content") and self.get_starttag_text() == excerpt):
                self.matched = True

    try:
        raw = (root / snapshot["raw_path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != snapshot["sha256"]:
            return False
        parser = PublicationTime()
        parser.feed(raw.decode("utf-8", errors="replace"))
        parser.close()
        return parser.matched
    except (OSError, KeyError, ValueError, AssertionError):
        return False


def evidence_report(root: Path, stamp: str, *, document: dict | None = None) -> dict:
    """Read-only source coverage; cache integrity is not editorial sign-off."""
    import re
    import copywrite
    root = Path(root).resolve()
    document = document if document is not None else edition._read_evidence_document(root, stamp)
    state = edition._recovery_state(document)
    stories = edition._validate_evidence(stamp, document, allow_open=bool(state["open_slots"]))
    cached = {}
    for row in read(root, stamp)["materials"]:
        if _valid_snapshot(root, row):
            cached[catalog.canonical_url(row.get("url") or "")] = row["snapshot"]
    runs = sorted((root / "schedule" / stamp).glob("*source_check*/run.json"), reverse=True)
    complete, failures = False, {}
    if runs:
        try:
            run = json.loads(runs[0].read_text(encoding="utf-8-sig"))
            complete = run.get("stage") == "complete" and run.get("status") in {"succeeded", "deferred"}
            if complete:
                files = sorted(runs[0].parent.glob("selected-*.stdout.log"),
                               key=lambda p: int(p.name.split("-")[1].split(".")[0]))
                last = None
                for path in files:
                    for line in path.read_text(encoding="utf-8-sig").splitlines():
                        try:
                            result = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(result, dict) or result.get("selected") is not True:
                            continue
                        last = result
                        for failure in result.get("failures") or []:
                            key = catalog.canonical_url(failure.get("url") or "")
                            if key:
                                failures[key] = True
                complete = bool(last and last.get("ok") is True and "next_offset" in last
                                and last["next_offset"] is None)
        except (OSError, ValueError, TypeError, IndexError):
            complete = False
    def normalized(text):
        return re.sub(r"\s+", "", text or "").casefold()
    bodies = {}
    output = []
    for sid, story in stories.items():
        if sid in state["withdrawn"]:
            continue
        sources = {s["id"]: s for s in story["sources"]}
        view, excluded = copywrite._reportable_evidence(story)
        facts = []
        for fact in view["facts"]:
            number = fact["_original_index"]
            refs = []
            for ref in fact["refs"]:
                url = sources[ref["source"]]["url"]
                key = catalog.canonical_url(url)
                snap = cached.get(key)
                if snap:
                    if key not in bodies:
                        try:
                            bodies[key] = normalized((root / snap["body_path"]).read_text(encoding="utf-8"))
                        except (OSError, UnicodeError):
                            bodies[key] = ""
                    excerpt = normalized(ref.get("excerpt"))
                    match = (_publication_tag_matches(root, snap, ref)
                             if "article:published_time" in ref.get("locator", "") and excerpt.startswith("<meta")
                             else bool(excerpt and excerpt in bodies[key]))
                    refs.append({"url": url, "sha256": snap["sha256"], "status": "available" if match else "needs_review"})
                else:
                    refs.append({"url": url, "sha256": None,
                                 "status": "failed" if complete and key in failures else "pending"})
            statuses = {ref["status"] for ref in refs}
            status = ("ready" if "available" in statuses else "needs_review" if "needs_review" in statuses else
                      "pending" if "pending" in statuses or not refs else "missing")
            action = {"ready": "逐项核对原件，独立核稿仍须签收。", "needs_review": "打开留存原件核对定位及摘录，必要时补证。",
                      "pending": "等待来源检查完成或定向打开原件。", "missing": "先重取或核实替代原件，补证后定向修订；仍无法支持时换题。"}[status]
            facts.append({"number": number, "status": status, "sources": refs, "action": action})
        for entry in excluded:
            number = entry["fact"]
            if entry["type"] != "无可报道引用" or copywrite._internal_evidence_type(str(story["facts"][number - 1].get("text") or "")):
                continue
            facts.append({"number": number, "status": "pending", "sources": [],
                          "action": "该事实没有可核引用，先补证并核对原件。"})
        facts.sort(key=lambda fact: fact["number"])
        statuses = {fact["status"] for fact in facts}
        status = ("pending" if not facts else "missing" if "missing" in statuses else "pending" if "pending" in statuses else
                  "needs_review" if "needs_review" in statuses else "ready")
        output.append({"id": sid, "evidence_digest": edition.story_digest(story), "status": status,
                       "facts": facts, "excluded_editorial": excluded, "action": {"ready": "交独立核稿，不能推定通过。",
                       "needs_review": "核对留存原件与事实；必要时补证。", "pending": "完成来源检查后再决定。",
                       "missing": "先补证或核实替代来源并定向修订；仍不足时正式撤稿并提交已核备选。"}[status]})
    return {"ok": True, "date": stamp, "complete": complete, "stories": output}


def _stored_bytes(folder: Path) -> int:
    """Count actual on-disk bytes once per stored original/body file, including orphans."""
    originals = folder / "原件"
    if not originals.exists():
        return 0
    if originals.is_symlink() or not originals.is_dir() or not originals.resolve().is_relative_to(folder.resolve()):
        raise ValueError("原件目录无效或超出素材目录")
    total = 0
    for path in originals.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError("原件目录存在非常规文件，请先核对")
        total += path.stat().st_size
    return total


def _enrich(row: dict, *, line: str = "", title: str = "", published_date: str = "", source: str = "") -> tuple[bool, dict]:
    if line and line not in catalog.LINES_ALL:
        raise ValueError(f"未知采访线：{line}")
    changed, conflicts = False, {}
    for key, value in (("line", line), ("title", title), ("published_date", published_date), ("source", source)):
        if not value:
            continue
        current = row.get(key) or ""
        if not current:
            row[key] = value
            changed = True
        elif current != value:
            conflicts[key] = {"existing": current, "requested": value}
    return changed, conflicts


def _cached(root: Path, stamp: str, requested: str, **metadata) -> dict | None:
    folder = _folder(root, stamp)
    with _lock(folder):
        doc = read(root, stamp)
        row = next((r for r in doc["materials"] if catalog.canonical_url(r.get("url") or "") == requested), None)
        if not row or not _valid_snapshot(root, row):
            return None
        changed, conflicts = _enrich(row, **metadata)
        if changed:
            _atomic(folder / "资料.json", (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return {"ok": True, "cached": True, **row, "metadata_conflicts": conflicts}


def save_response(root: Path, stamp: str, url: str, raw: bytes, content_type: str, final_url: str,
                  *, line: str = "", title: str = "", published_date: str = "", source: str = "") -> dict:
    """Persist only actual HTTP bytes and their parsed text, or leave the index intact."""
    root = Path(root).resolve()
    if line and line not in catalog.LINES_ALL:
        raise ValueError(f"未知采访线：{line}")
    original_url, final = _url(url), _url(final_url)
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_ORIGINAL_BYTES:
        raise ValueError(f"原件为空或超过 {MAX_ORIGINAL_BYTES} 字节，未保存")
    if not any(kind in (content_type or "").lower() for kind in ("html", "text", "xml")):
        raise ValueError("来源类型不是可读取的文本或 HTML，未保存")
    body = _body(raw, content_type)
    digest = hashlib.sha256(raw).hexdigest()
    body_bytes = body.encode("utf-8")
    folder = _folder(root, stamp)
    raw_path = folder / "原件" / f"{digest}.source"
    body_path = folder / "原件" / f"{digest}.txt"
    for path in (raw_path, body_path):
        if not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError("原件路径超出素材目录")
    with _lock(folder):
        doc = read(root, stamp)
        rows = doc["materials"]
        existing = next((row for row in rows if catalog.canonical_url(row.get("url") or "") == original_url), None)
        if existing and _valid_snapshot(root, existing):
            changed, conflicts = _enrich(existing, line=line, title=title, published_date=published_date, source=source)
            if changed:
                _atomic(folder / "资料.json", (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            return {"ok": True, "cached": True, **existing, "metadata_conflicts": conflicts}
        count = sum(1 for row in rows if isinstance(row.get("snapshot"), dict))
        if count >= MAX_ARTICLES:
            raise ValueError(f"本刊原件已达 {MAX_ARTICLES} 条上限")
        raw_exists, body_exists = raw_path.exists(), body_path.exists()
        if raw_exists and (raw_path.stat().st_size != len(raw) or hashlib.sha256(raw_path.read_bytes()).hexdigest() != digest):
            raise ValueError("原件哈希路径已被不同文件占用")
        if body_exists and (body_path.stat().st_size != len(body_bytes) or body_path.read_bytes() != body_bytes):
            raise ValueError("原件正文路径已被不同文件占用")
        stored = _stored_bytes(folder)
        additional = (0 if raw_exists else len(raw)) + (0 if body_exists else len(body_bytes))
        if additional and stored + additional > MAX_TOTAL_BYTES:
            raise ValueError(f"本刊原件及正文已用 {stored} 字节，新增 {additional} 字节超过 {MAX_TOTAL_BYTES} 字节总上限")
        if not raw_exists:
            _atomic(raw_path, raw)
        if not body_exists:
            _atomic(body_path, body_bytes)
        snapshot = {"original_url": url, "final_url": final_url, "content_type": content_type,
                    "fetched_at": datetime.now(timezone.utc).isoformat(), "sha256": digest,
                    "bytes": len(raw), "body_sha256": hashlib.sha256(body_bytes).hexdigest(),
                    "raw_path": raw_path.relative_to(root).as_posix(),
                    "body_path": body_path.relative_to(root).as_posix(), "body_chars": len(body)}
        row = {"line": line, "title": title, "source": source, "url": original_url,
               "published_date": published_date, "fetched_date": snapshot["fetched_at"][:10],
               "excerpt": body[:4000], "excerpt_origin": "page", "snapshot": snapshot}
        if existing is not None:
            for key in ("line", "title", "source", "published_date"):
                if existing.get(key):
                    row[key] = existing[key]
            rows[rows.index(existing)] = {**existing, **row}
        else:
            rows.append(row)
        _atomic(folder / "资料.json", (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return {"ok": True, "cached": False, **row}


def capture(root: Path, stamp: str, url: str, *, line: str = "", title: str = "", published_date: str = "", source: str = "") -> dict:
    root = Path(root).resolve()
    requested = _url(url)
    cached = _cached(root, stamp, requested, line=line, title=title, published_date=published_date, source=source)
    if cached:
        return cached
    status, raw, ctype = net.get_public(url, timeout=8)
    if status != 200:
        info = net.last_request()
        reason = (str(info.get("detail") or info.get("error") or "连接失败")[:160]
                  if status == 0 else f"HTTP {status}")
        return {"ok": False, "url": url, "error": f"来源抓取失败（{reason}）；请重新打开原件或更换来源"}
    final_url = net.last_request().get("final_url") or url
    try:
        return save_response(root, stamp, url, raw, ctype, final_url, line=line, title=title,
                             published_date=published_date, source=source)
    except ValueError as exc:
        return {"ok": False, "url": url, "error": str(exc)}


def merge(root: Path, stamp: str, incoming: list) -> list:
    """Merge collect results without losing captures committed concurrently."""
    root = Path(root).resolve()
    folder = _folder(root, stamp)
    with _lock(folder):
        doc = read(root, stamp)
        rows = doc["materials"]
        index = {catalog.canonical_url(row.get("url") or ""): i for i, row in enumerate(rows)}
        for row in incoming:
            key = catalog.canonical_url(row.get("url") or "")
            if not key:
                continue
            if key in index:
                i = index[key]
                # A captured source takes precedence over a legacy RSS/summary row.
                if not _valid_snapshot(root, rows[i]) and _valid_snapshot(root, row):
                    rows[i] = {**rows[i], **row}
            else:
                rows.append(row)
                index[key] = len(rows) - 1
        _atomic(folder / "资料.json", (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return rows
