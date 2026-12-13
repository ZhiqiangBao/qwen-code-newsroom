"""Evidence and reader-facing checks shared by writing, composition and release."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit


KINDS = {"普通", "快讯", "深挖", "分析", "评论"}
LINES = {"人工智能", "科技", "娱乐", "动漫", "数据", "评论"}
ID = re.compile(r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff_-]{0,79}\Z")
INTERNAL = re.compile(
    r"(?:desk|rules)[/\\]|mcp__desk__|写稿\s*llama\.cpp|拼版\s*主编|"
    r"(?:本|该)(?:取材|写稿|编辑)?工位|子代理|未获取清单|未获取|"
    r"正文(?:未|没有)抓取|本次抓取|抓取失败|素材未提供|原文未抓取|"
    r"本期无法提供|取材(?:说明|过程)|待补(?:素材|清单)|"
    r"记者未直接打开|待进一步人工确认|尚待核实原始声明",
    re.IGNORECASE,
)


def issue_date(stamp: str) -> date:
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
        raise ValueError("刊头日期须为 YYYY-MM-DD")
    return date.fromisoformat(stamp)


def _required(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少 {key}")
    return value.strip()


def _records(record: dict, key: str) -> list[dict]:
    value = record.get(key)
    if not isinstance(value, list) or not value or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"{key} 须为非空记录数组")
    return value


def _check_sources(story: dict, end: date) -> dict[str, dict]:
    sources = {}
    urls = set()
    for source in _records(story, "sources"):
        sid = _required(source, "id")
        url = _required(source, "url")
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or any(ch.isspace() for ch in url) or not parsed.path.strip("/")):
            raise ValueError(f"{sid} 须指向可定位的外部原件或文章")
        canonical = (parsed.hostname.lower().removeprefix("www."), parsed.path.rstrip("/"), parsed.query)
        if not ID.fullmatch(sid) or sid in sources or canonical in urls:
            raise ValueError(f"来源 ID 或链接重复或无效：{sid}")
        _required(source, "name")
        _required(source, "origin")
        if source.get("kind") not in {"primary", "independent", "secondary"}:
            raise ValueError(f"{sid} 缺少有效的来源类型")
        if issue_date(_required(source, "published_at")) >= end:
            raise ValueError(f"{sid} 发布于刊头日期之后或当天")
        sources[sid] = source
        urls.add(canonical)
    return sources


def _check_story(story: dict, start: date, end: date) -> str:
    sid = _required(story, "id")
    if not ID.fullmatch(sid) or story.get("kind") not in KINDS or story.get("line") not in LINES:
        raise ValueError(f"稿件 ID、采访线或体裁无效：{sid}")
    _required(story, "title")
    if "target_chars" in story and (type(story["target_chars"]) is not int or not 1 <= story["target_chars"] <= 2800):
        raise ValueError(f"稿件目标字数须为 1–2800 的整数：{sid}")
    event = issue_date(_required(story, "event_date"))
    if not start <= event < end:
        raise ValueError(f"事件日期不在本期取材窗口：{sid}")
    if story.get("risk") not in {"normal", "high"}:
        raise ValueError(f"须标注稿件风险：{sid}")
    sources = _check_sources(story, end)
    facts = _records(story, "facts")
    used = set()
    for fact in facts:
        _required(fact, "text")
        for ref in _records(fact, "refs"):
            source_id = _required(ref, "source")
            if source_id not in sources:
                raise ValueError(f"事实引用了未知来源：{source_id}")
            _required(ref, "locator")
            _required(ref, "excerpt")
            used.add(source_id)
    if used != sources.keys():
        raise ValueError(f"存在未用于核对事实的来源：{sid}")
    if "table" in story:
        table = story["table"]
        if not isinstance(table, dict):
            raise ValueError(f"{sid} 的数据表须为对象")
        _required(table, "caption")
        columns = table.get("columns")
        if not isinstance(columns, list) or not 2 <= len(columns) <= 6 or any(
                not isinstance(value, str) or not value.strip() for value in columns):
            raise ValueError(f"{sid} 的数据表须有 2 至 6 列列名")
        for row in _records(table, "rows"):
            cells = row.get("cells")
            fact_index = row.get("fact")
            if (type(fact_index) is not int or not 1 <= fact_index <= len(facts)
                    or not isinstance(cells, list) or len(cells) != len(columns)
                    or any(not isinstance(value, str) or not value.strip() for value in cells)):
                raise ValueError(f"{sid} 的数据行须对应经核对的事实与完整列")
    if story["kind"] == "分析":
        for key in ("question", "baseline", "limit"):
            _required(story, key)
        if len(facts) < 2 or len(sources) < 2:
            raise ValueError(f"分析稿 {sid} 须至少有 2 个不同原文链接和 2 条有引用的事实，实际 {len(sources)} 个链接、{len(facts)} 条事实。请核实比较双方各自的原件。")
    if story["risk"] == "high":
        _required(story, "response")
        independent = {source["origin"].strip().casefold() for source in sources.values()
                       if source["kind"] in {"primary", "independent"}}
        if len(independent) < 2:
            raise ValueError(f"高风险稿缺少独立核实：{sid}")
    return sid


def _evidence_path(root: Path, stamp: str) -> Path:
    return root / "desk" / "证据" / f"{stamp}.json"


def _validate_evidence(stamp: str, document: dict, *, allow_open: bool = False) -> dict[str, dict]:
    end = issue_date(stamp)
    if not isinstance(document, dict) or document.get("date") != stamp:
        raise ValueError("证据表日期与刊头不符")
    stories = {}
    start = end - timedelta(days=7)
    rows = document.get("stories")
    if not isinstance(rows, list) or (not rows and not allow_open) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("stories 须为非空记录数组")
    for story in rows:
        sid = _check_story(story, start, end)
        if sid in stories:
            raise ValueError(f"稿件 ID 重复：{sid}")
        stories[sid] = story
    analysis_count = sum(story["kind"] == "分析" for story in stories.values())
    open_analysis = allow_open and any(isinstance(slot, dict) and slot.get("kind") == "分析"
                                       for slot in _recovery_state(document)["open_slots"])
    if analysis_count != 1 and not (analysis_count == 0 and open_analysis):
        raise ValueError("本期须选定一篇分析稿")
    return stories


@contextmanager
def assignment_lock(root: Path, stamp: str):
    """Serialize the short evidence/draft commit, never a writer or network call."""
    issue_date(stamp)
    root = Path(root).resolve()
    folder = root / "desk" / "证据"
    folder.mkdir(parents=True, exist_ok=True)
    if not folder.resolve().is_relative_to(root):
        raise ValueError("证据目录超出项目范围")
    path = folder / f".{stamp}.assignment.lock"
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


def _read_evidence_document(root: Path, stamp: str) -> dict:
    issue_date(stamp)
    path = _evidence_path(root, stamp)
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取本期证据表：{path.name}") from exc
    if not isinstance(document, dict) or document.get("date") != stamp:
        raise ValueError("证据表日期与刊头不符")
    return document


def _write_evidence_document(root: Path, stamp: str, document: dict) -> None:
    path = _evidence_path(root, stamp)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(document, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _recovery_state(document: dict) -> dict:
    state = document.get("recovery", {})
    if not isinstance(state, dict):
        raise ValueError("撤稿及备选状态无效，请核对证据表")
    withdrawn = state.get("withdrawn", {})
    reserves = state.get("reserves", {})
    slots = state.get("open_slots", [])
    declined = state.get("declined_reserves", {})
    if not isinstance(withdrawn, dict) or not isinstance(reserves, dict) or not isinstance(slots, list) or not isinstance(declined, dict):
        raise ValueError("撤稿及备选状态无效，请核对证据表")
    return {"withdrawn": withdrawn, "reserves": reserves, "open_slots": slots, "declined_reserves": declined}


def require_closed(root: Path, stamp: str) -> None:
    document = _read_evidence_document(root, stamp)
    slots = _recovery_state(document)["open_slots"]
    if slots:
        names = "、".join(str(slot.get("withdrawn_id", "未知")) for slot in slots if isinstance(slot, dict))
        raise ValueError(f"本期有待接替版位：{names}；提交本期合规备选 reserve（优先同线同体裁，可跨线重排）后再拼版")
    _validate_evidence(stamp, document)


def require_current_layout(root: Path, stamp: str) -> None:
    """A changed lineup requires an explicitly saved layout for this exact evidence."""
    root = Path(root).resolve()
    require_closed(root, stamp)
    state = _recovery_state(_read_evidence_document(root, stamp))
    if not state["withdrawn"]:
        return
    path = root / "desk" / "版式" / f"{stamp}.json"
    try:
        layout = json.loads(path.read_text(encoding="utf-8-sig"))
        digest = layout.get("assignment_digest") if isinstance(layout, dict) else None
    except (OSError, ValueError):
        digest = None
    if digest != issue_digest(root, stamp):
        raise ValueError("阵容已撤换，请重新 put 版式并按当前证据重排")


def load_evidence(root: Path, stamp: str) -> dict[str, dict]:
    document = _read_evidence_document(root, stamp)
    state = _recovery_state(document)
    stories = _validate_evidence(stamp, document, allow_open=bool(state["open_slots"]))
    if stories.keys() & state["withdrawn"].keys():
        raise ValueError("证据表含已撤稿件，禁止重新上版")
    return stories


def save_evidence(root: Path, stamp: str, raw: str) -> dict:
    root = Path(root).resolve()
    document = json.loads(raw)
    stories = _validate_evidence(stamp, document)
    from lineup_recovery import duplicates_withdrawn, parse_reserves
    incoming = parse_reserves(root, stamp, document.pop("reserves", []), set(stories))
    with assignment_lock(root, stamp):
        path = _evidence_path(root, stamp)
        previous = _read_evidence_document(root, stamp) if path.is_file() else {}
        state = _recovery_state(previous)
        prior_stories = {s["id"]: s for s in previous.get("stories", [])}
        import source_archive
        new_assignments = [s for sid, s in stories.items() if prior_stories.get(sid) != s]
        new_assignments.extend(r["story"] for sid, r in incoming.items()
                               if state["reserves"].get(sid, {}).get("story") != r["story"])
        source_archive.require_collected_sources(root, stamp, new_assignments)
        if state["open_slots"]:
            raise ValueError("本期仍有待接替版位；请提交 reserve 备选，不得通过 select 恢复撤稿")
        blocked = (stories.keys() | incoming.keys()) & (state["withdrawn"].keys() | state["declined_reserves"].keys())
        if blocked:
            raise ValueError("已撤稿件不能重新入选：" + "、".join(sorted(blocked)))
        for sid, story in stories.items():
            retired = duplicates_withdrawn(story, state)
            if retired:
                raise ValueError(f"入选稿 {sid} 与已撤稿 {retired} 为同一事件及证据，不得换 ID 重新入选")
        for sid, reserve in incoming.items():
            retired = duplicates_withdrawn(reserve["story"], state)
            if retired:
                raise ValueError(f"备选 {sid} 与已撤稿 {retired} 为同一事件及证据，不得换 ID 重新入选")
            if sid in state["reserves"] and state["reserves"][sid] != reserve:
                raise ValueError(f"备选 {sid} 已存在不同记录，请保留原件并使用新的 ID")
            state["reserves"][sid] = reserve
        if stories.keys() & state["reserves"].keys():
            raise ValueError("已选稿件不能同时作为备选，请使用 reserve 接替")
        # Check the combined submission and retained pool under the assignment
        # lock. Repeated submission of the same reserve ID remains idempotent.
        seen = {}
        labels = {}
        candidates = [(sid, story, "入选稿") for sid, story in stories.items()]
        candidates += [(sid, record["story"], "备选") for sid, record in state["reserves"].items()]
        for sid, story, label in candidates:
            duplicate = duplicates_withdrawn(story, {"withdrawn": seen})
            if duplicate:
                raise ValueError(f"{label} {sid} 与{labels[duplicate]} {duplicate} 为同一事件及证据，请换题")
            seen[sid] = {"story": story}
            labels[sid] = label
        document.pop("recovery", None)
        if state["withdrawn"] or state["reserves"] or state["declined_reserves"]:
            document["recovery"] = state
        _write_evidence_document(root, stamp, document)
    return {"ok": True, "path": path.relative_to(root).as_posix(), "ids": list(stories),
            "reserves": list(state["reserves"]),
            "analysis": next(sid for sid, story in stories.items() if story["kind"] == "分析")}


def check_headline(story: dict) -> None:
    sources = story["sources"]
    origins = {source["origin"].strip().casefold() for source in sources
               if source["kind"] == "independent"}
    if not any(source["kind"] == "primary" for source in sources) and len(origins) < 2:
        raise ValueError("头条缺少一手证据或两条独立证据链")


def story_digest(story: dict) -> str:
    serialized = json.dumps(story, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def issue_digest(root: Path, stamp: str) -> str:
    return story_digest(load_evidence(root, stamp))


class ReaderPage(HTMLParser):
    """Read document text and source links scoped to each public story."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    SKIP = {"script", "style", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str | None, bool]] = []
        self.links: dict[str, set[str]] = {}
        self.text: list[str] = []
        self.errors: list[str] = []
        self.ids: set[str] = set()
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        props = dict(attrs)
        sid = props.get("data-story-id")
        inherited = self.stack[-1] if self.stack else ("", None, False)
        hidden = inherited[2] or tag in self.SKIP
        if sid:
            if sid in self.links or inherited[1]:
                self.errors.append(f"重复或嵌套的稿件：{sid}")
            self.links.setdefault(sid, set())
        story = sid or inherited[1]
        target = props.get("href")
        if tag == "a" and target:
            if target.startswith("#") and len(target) > 1:
                self.anchors.add(target[1:])
            if story:
                self.links[story].add(target)
        el_id = props.get("id")
        if el_id:
            if el_id in self.ids:
                self.errors.append(f"重复的锚点：{el_id}")
            self.ids.add(el_id)
        if tag == "img" and not (props.get("alt") or "").strip():
            self.errors.append("上版图片缺少替代文字")
        if not hidden:
            self.text.extend(props.get(name) or "" for name in ("alt", "aria-label", "title"))
        if tag not in self.VOID:
            self.stack.append((tag, story, hidden))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if not self.stack or not self.stack[-1][2]:
            self.text.append(data)


def check_document(root: Path, stamp: str, document: str) -> None:
    stories = load_evidence(root, stamp)
    page = ReaderPage()
    page.feed(document)
    page.close()
    if page.errors:
        raise ValueError("；".join(page.errors))
    if page.anchors - page.ids:
        raise ValueError("导航指向不存在的版面或稿件")
    if page.links.keys() != stories.keys():
        raise ValueError("成报稿件与证据表的入选稿件不一致")
    for sid, story in stories.items():
        required_urls = {source["url"] for source in story["sources"]}
        if not required_urls <= page.links[sid]:
            raise ValueError(f"稿件缺少可点击出处：{sid}")
    internal = INTERNAL.search(" ".join(page.text))
    if internal:
        raise ValueError(f"成报包含内部编辑文字：{internal.group(0)}")
