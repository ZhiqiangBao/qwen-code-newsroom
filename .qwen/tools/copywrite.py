"""Newspaper copy via OpenAI-compatible /v1. Editor only packs by title/chars."""
from __future__ import annotations

import html
import hashlib
import difflib
import json
import os
import tempfile
import re
from datetime import date
from contextlib import contextmanager
from pathlib import Path

import api
import catalog
import edition

KIND_HED = {"快讯": "s", "普通": "l", "深挖": "xl", "分析": "xl", "评论": "l"}
MAX_SLOTS = 20
WRITER_REVISION = 2


def count_chars(text: str) -> int:
    return catalog.count_chars(text)


def _target(story: dict) -> int:
    nominal = {"快讯": 140, "普通": 550, "深挖": 1400, "分析": 2600, "评论": 900}[story["kind"]]
    view, _ = _reportable_evidence(story)
    return story.get("target_chars") or min(nominal, max(120, 120 * len(view["facts"])))


def _body_quality(story: dict, body: str, target: int | None = None) -> dict:
    """Match issue_quality's body count and its separate heavy-story Han count."""
    body = clean_copy_body(body)
    chars = count_chars(body)
    han = len(re.findall(r"[\u4e00-\u9fff]", body))
    goal = target if target is not None else _target(story)
    minimum = 350 if story["kind"] == "普通" else 1
    errors = []
    if chars < minimum:
        errors.append(f"正文 {chars} 字，不足 {minimum} 字")
    if story["kind"] in {"分析", "深挖"} and goal >= catalog.INNER_MIN and not catalog.fits_inner_page(chars):
        errors.append(f"重稿正文 {chars} 字，独版须为 {catalog.INNER_MIN}–{catalog.INNER_MAX} 字")
    artifacts = catalog.reader_copy_artifacts(body)
    errors.extend(f"第 {item['line']} 行含{'正文标签' if item['code'] == 'body_label' else '未渲染标记'}：{item['text']}" for item in artifacts)
    return {"ok": not errors, "body_chars": chars, "han": han, "target": goal, "errors": errors,
            "reader_artifacts": artifacts}


def _evidence_status(story: dict) -> dict:
    view, _ = _reportable_evidence(story)
    facts = view["facts"]
    refs = [ref for fact in facts for ref in fact.get("refs") or []]
    return {"facts": len(facts), "sources": len({ref.get("source") for ref in refs if ref.get("source")}), "refs": len(refs),
            "located_refs": sum(bool(str(ref.get("locator") or "").strip()) for ref in refs),
            "excerpt_refs": sum(bool(str(ref.get("excerpt") or "").strip()) for ref in refs)}


def _advice(story: dict) -> str:
    status = _evidence_status(story)
    return (f"{story['id']}（{story['title']}，{story['line']}线）：已登记 {status['facts']} 条事实、"
            f"{status['sources']} 个来源、{status['refs']} 条引用，其中 {status['located_refs']} 条有定位、"
            f"{status['excerpt_refs']} 条有摘录；数量不等于证据充分。定向打开原件，核实时间线、"
            "多方表态和可比数字，将新增事实及对应定位、摘录写入证据表。若材料不足，"
            "从该线 feed 的窗口内候选中选择有原文且可核实的其他选题，核对后替换并重新预算。"
            "不要补造事实或重复填充。")


def _plan_quality(stories: dict) -> dict:
    rows = [{"id": st["id"], "target": _target(st), "kind": st["kind"]} for st in stories.values()]
    total = sum(row["target"] for row in rows)
    missing = [row["id"] for row in rows if row["kind"] == "普通" and row["target"] < 350]
    heavy = [row["id"] for row in rows if row["kind"] in {"分析", "深挖"} and row["target"] >= catalog.INNER_MIN]
    errors = []
    if total < 18000:
        errors.append(f"约稿合计 {total} 字，不足 18000 字，缺口 {18000 - total} 字")
    if missing:
        errors.append("普通稿约稿不足 350 字：" + "、".join(missing))
    if not heavy:
        errors.append("未安排符合内页篇幅的分析或深挖重稿")
    return {"ok": not errors, "target_total": total, "heavy_ids": heavy, "errors": errors,
            "items": rows, "actions": [{"id": sid, "action": _advice(stories[sid])}
                                       for sid in missing + ([] if heavy else [row["id"] for row in rows if row["kind"] in {"分析", "深挖"}])],
            "action": "按版位重新预算并更新 target_chars；只给证据充分的稿件增加篇幅，先补证或替换选题。" if errors else ""}


FRONT_LEAK = re.compile(r"^(kicker|hed|deck|by)\s*:", re.I)


def clean_copy_body(body: str) -> str:
    """Return a reader-safe view while retaining the source file unchanged."""
    return catalog.edit_reader_text(body or "")[0].strip()


def _normalize_model_text(text: str) -> str:
    text = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    fenced = re.fullmatch(r"```(?:markdown|md)?[ \t]*\n([\s\S]*?)\n```[ \t]*", text, re.I)
    return fenced.group(1).strip() if fenced else text


def _writer_text(text: str) -> str:
    """Repair only an unambiguous, blank-delimited model header before validation."""
    text = _normalize_model_text(text)
    if text.startswith("---\n") and "\n---\n" not in text:
        head, gap, body = text[4:].partition("\n\n")
        rows = head.splitlines()
        if (gap and body.strip() and any(row.startswith("hed:") for row in rows)
                and all(re.fullmatch(r"(?:kicker|hed|deck|by):[ \t]*.*", row) for row in rows)
                and len({row.split(":", 1)[0] for row in rows}) == len(rows)):
            return "---\n" + head + "\n---\n\n" + body.lstrip()
    return text


def parse_front(text: str) -> tuple[dict, str]:
    text = _normalize_model_text(text)
    m = re.match(r"^---\n([\s\S]*?)\n---\n([\s\S]*)$", text)
    if not m:
        return {}, text.strip()
    meta = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip().strip('"')
    return meta, m.group(2).strip()


STYLE_RE = re.compile(
    r"(?:^|[。！？\n：:])\s*[“‘「『\"]?\s*(值得注意的是|综上所述|不难看出|需要指出的是)[，,：:]"
)
COT_RE = re.compile(
    r"(?i)\b(wait|source analysis|word count|constraint check|drafting|"
    r"reporter for|let's look|looking at the prompt)\b"
)


def _output_markers(text: str) -> list[dict]:
    """Keep only matched diagnostic markers, never surrounding article text."""
    markers = []
    for category, pattern in (("internal", edition.INTERNAL), ("writing_process", COT_RE), ("filler", STYLE_RE)):
        for match in pattern.finditer(text):
            marker = {"type": category, "marker": match.group(1) if category == "filler" else match.group(0)}
            if marker not in markers:
                markers.append(marker)
    return markers


def _edit_fact_transitions(body: str, story: dict) -> tuple[str, list[dict]]:
    """Remove only an unquoted transition before an exact sourced fact sentence."""
    edits = []
    replacements = []
    for match in STYLE_RE.finditer(body):
        before = body[:match.start(1)]
        if any(before.count(a) != before.count(b) for a, b in (("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"))) or before.count('"') % 2:
            continue
        following = re.match(r"([^。！？\n]+)(?:[。！？]|$)", body[match.end():])
        if not following:
            continue
        sentence = following.group(1).strip()
        if re.search(r"[“”‘’「」『』\"']", sentence):
            continue
        compact = re.sub(r"\s+", "", sentence)
        if len(re.findall(r"[\u4e00-\u9fff0-9]", compact)) < 16:
            continue
        anchor = next((fact for fact in story.get("facts") or []
                       if fact.get("refs") and compact in re.sub(r"\s+", "", str(fact.get("text") or ""))), None)
        if not anchor:
            continue
        replacements.append((match.start(1), match.end()))
        edits.append({"marker": match.group(1), "fact": anchor.get("_original_index"),
                      "reason": "引号外后续完整事实句与已核事实原文一致"})
    for start, end in reversed(replacements):
        body = body[:start] + body[end:]
    return body, edits


def _writer_brief(root: Path) -> str:
    path = root / "rules" / "prose.md"
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8")
    m = re.search(r"## 写稿口令\n([\s\S]*?)(?:\n## |\Z)", text)
    if m:
        return m.group(1).strip()
    lines = [ln for ln in text.splitlines() if not ln.startswith("**读的人**")]
    return "\n".join(lines).strip()


@contextmanager
def _copy_lock(root: Path, stamp: str):
    """Serialize single and batch writes for the same edition across processes."""
    if os.name == "nt":
        import msvcrt
    else:
        import fcntl

    edition.issue_date(stamp)
    path = root / "schedule" / stamp / "copy.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _copy_busy(stamp: str) -> dict:
    return {"ok": False, "date": stamp, "error": "本刊期写稿正在进行，请等待结束后再重试；超时不代表后台已停止。",
            "code": "copy_in_progress"}


def _save_writer_receipt(root: Path, stamp: str, slug: str, result: dict) -> None:
    receipt = result.get("writer_receipt")
    if not isinstance(receipt, dict):
        return
    path = root / "desk" / "稿件" / stamp / ".copy-failures" / f"{slug}.writer-receipts.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rows = []
    if not isinstance(rows, list):
        rows = []
    rows.append({"method": receipt.get("method"), "route_key": receipt.get("route_key"),
                 "fallback_cause": receipt.get("fallback_cause"), "fact_groups": receipt.get("fact_groups"),
                 "excluded_evidence": receipt.get("excluded_evidence"),
                 "output_issues": receipt.get("output_issues"),
                 "local_edits": receipt.get("local_edits"),
                 "segments": receipt.get("segments"), "failure": receipt.get("failure"),
                 "outcome": "success" if result.get("ok") else result.get("code") or "content_failed"})
    _atomic_text(path, json.dumps(rows, ensure_ascii=False, indent=2))


def _migrate_denied_assignment(failure_dir: Path, slug: str, state: dict) -> dict:
    """Restore the round that an old permission denial never actually used."""
    marker = failure_dir / f"{slug}.permission-migration.json"
    receipt = failure_dir / f"{slug}.writer-receipts.json"
    if (state.get("attempts") != 2 or state.get("last_code") != "reassignment_denied"
            or not state.get("route_key") or state.get("status") == "in_flight"
            or state.get("permission_denial_migrated") or state.get("fallback_receipt")
            or marker.exists() or receipt.exists()):
        return state
    migrated = {**state, "attempts": 1, "permission_denial_migrated": True}
    # Write the state first: if interrupted, its migration flag makes repeating
    # the operation unnecessary; the marker prevents later resets.
    _atomic_text(failure_dir / f"{slug}.assignment.json", json.dumps(migrated, ensure_ascii=False))
    _atomic_text(marker, json.dumps({"reason": "reassignment_denied", "restored_round": 1}, ensure_ascii=False))
    return migrated


def _service_story(root: Path, stamp: str, sid: str) -> dict | None:
    try:
        document = edition._read_evidence_document(root, stamp)
        for story in document.get("stories", []):
            if story.get("id") == sid:
                return story
        record = edition._recovery_state(document)["reserves"].get(sid) or {}
        story = record.get("story") if isinstance(record, dict) else None
        return story if isinstance(story, dict) else None
    except (ValueError, OSError):
        return None


def write_copy(root: Path, stamp: str, slug: str, title: str, line: str, kind: str,
               source_path: str, chars: int | None = None) -> dict:
    with _copy_lock(root, stamp) as acquired:
        if not acquired:
            return _copy_busy(stamp)
        if not isinstance(slug, str) or not edition.ID.fullmatch(slug):
            return {"ok": False, "error": "稿件 ID 无效"}
        try:
            stories = edition.load_evidence(root, stamp)
            story = stories.get(slug)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        if not story:
            return {"ok": False, "id": slug, "code": "obsolete", "error": "稿件不在已选证据中"}
        quality = edition_quality_readonly(root, stamp, stories)
        row = next((item for item in quality["items"] if item["id"] == slug), {})
        if row.get("heavy_reassigned"):
            return {"ok": True, "id": slug, "skipped": True, "quality": row,
                    "path": f"desk/稿件/{stamp}/{slug}.md",
                    "action": "重稿职责已交其他合格成稿，本分析保留为常规稿。"}
        existing_path = root / "desk" / "稿件" / stamp / f"{slug}.md"
        if row.get("ok") and existing_path.is_file():
            existing_meta, existing_body = parse_front(existing_path.read_text(encoding="utf-8-sig"))
            _, body_edits = catalog.edit_reader_text(existing_body)
            field_edits = [edit for field in ("kicker", "hed", "deck", "by")
                           for edit in catalog.edit_reader_text(str(existing_meta.get(field) or ""))[1]]
            if body_edits or field_edits:
                return {"ok": True, "id": slug, "path": existing_path.relative_to(root).as_posix(),
                        "unchanged": True, "edited_view": True}
        failure_dir = root / "desk" / "稿件" / stamp / ".copy-failures"
        state_path = failure_dir / f"{slug}.assignment.json"
        service_path = failure_dir / "service.json"
        def read(path):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return value if isinstance(value, dict) else {}
        state = read(state_path)
        state = _migrate_denied_assignment(failure_dir, slug, state)
        legacy = read(failure_dir / f"{slug}.json") if not state else {}
        if not state and not legacy.get("error"):
            prior_volume = read(failure_dir / f"{slug}.volume.json")
            if prior_volume.get("result") == "needs_evidence":
                legacy = {**prior_volume, "error": "先前扩稿未达到约稿"}
        return_path = failure_dir / f"{slug}.return.json"
        if row.get("reader_artifacts") and not state.get("revision_failed") and not return_path.exists():
            # A newly detected defect on an extant draft needs an actual return,
            # not the ambiguous state of a prior unrelated attempt.
            state, legacy = {}, {}
        if state.get("status") == "in_flight" and return_path.is_file():
            state = {}
        elif state.get("status") == "in_flight":
            return {"ok": False, "id": slug, "code": "assignment_unverified", "error": "上一写稿进程中断，请核查稿件和写手状态"}
        if legacy.get("error") and legacy.get("code") != "completion_truncated":
            return {"ok": False, "id": slug, "code": "assignment_unverified", "error": "旧稿退修记录不完整，请先核查"}
        attempts = state.get("attempts", 0)
        if attempts:
            code = "replace_story" if state.get("revision_failed") else "assignment_unverified"
            return {"ok": False, "id": slug, "code": code, "cause": state.get("last_code") or "",
                    "error": "修回稿仍未达标，请换稿" if code == "replace_story" else "旧稿退修记录不完整，请先核查"}
        service = read(service_path)
        if service.get("code") == "completion_truncated":
            original = _service_story(root, stamp, service.get("id"))
            if original and service.get("writer_signature") == _writer_signature(original):
                return {"ok": False, "id": slug, "code": "completion_truncated", "error": "共因输出截断，先调整写稿配置"}
            service_path.unlink(missing_ok=True)
        previous_route = state.get("route_key") or ""
        role = "analysis" if story["kind"] == "分析" else "ordinary"
        try:
            alternatives = [route for route in api.eligible_routes(role) if route != previous_route]
        except (OSError, ValueError, TypeError):
            alternatives = []
        exclude = {previous_route} if attempts and previous_route and alternatives else set()
        signature = _writer_signature(story)
        _atomic_text(state_path, json.dumps({"attempts": attempts + 1, "route_key": previous_route,
                     "status": "in_flight"}, ensure_ascii=False))
        result = _write_copy(root, stamp, slug, title, line, kind, source_path, chars,
                             recovery=bool(attempts), exclude_routes=exclude)
        if result.get("ok") or result.get("code") in {"completion_truncated", "obsolete"} or _service_failure(result):
            if state:
                _atomic_text(state_path, json.dumps(state, ensure_ascii=False))
            else:
                state_path.unlink(missing_ok=True)
        if not result.get("ok"):
            if result.get("code") == "completion_truncated":
                _atomic_text(service_path, json.dumps({"code": "completion_truncated", "id": slug,
                             "writer_signature": signature}, ensure_ascii=False))
            elif result.get("code") != "obsolete" and not _service_failure(result):
                _atomic_text(state_path, json.dumps({"attempts": 2 if result.get("revision_failed") else 1,
                             "revision_failed": bool(result.get("revision_failed")),
                             "route_key": result.get("route_key") or previous_route,
                             "last_error": result.get("error") or "copy failed", "last_code": result.get("code") or ""}, ensure_ascii=False))
                if result.get("revision_failed"):
                    return_path.unlink(missing_ok=True)
                    result.update(cause=result.get("code") or "", code="replace_story", action="修回稿仍未达标，请撤稿或换题。")
        return result

def _internal_evidence_type(text: str) -> str:
    if re.search(r"本报.{0,20}(?:未能|无法|未曾|未获取|没有)(?:从|直接|查|获取|找到|打开|核实|取得)", text):
        return "本报取材缺项"
    if re.search(r"未获取|未取得原文|未找到原文|无法打开原文", text):
        return "未取得材料"
    if edition.INTERNAL.search(text):
        return "编辑过程标记"
    return ""


def _reportable_evidence(story: dict) -> tuple[dict, list[dict]]:
    """Build a non-mutating view; never send internal notes as facts or excerpts."""
    facts, excluded = [], []
    for position, fact in enumerate(story.get("facts") or [], 1):
        number = fact.get("_original_index", position)
        reason = _internal_evidence_type(str(fact.get("text") or ""))
        if reason:
            excluded.append({"fact": number, "type": reason})
            continue
        refs = []
        for ref in fact.get("refs") or []:
            reason = _internal_evidence_type(" ".join(str(ref.get(k) or "") for k in ("locator", "excerpt")))
            if reason:
                excluded.append({"fact": number, "type": reason, "part": "reference"})
            else:
                refs.append(ref)
        if refs:
            facts.append({**fact, "refs": refs, "_original_index": number})
        else:
            excluded.append({"fact": number, "type": "无可报道引用"})
    return {**story, "facts": facts}, excluded


def _independent_fact_groups(story: dict) -> list[list[int]]:
    """Partition distinct facts without placing the same evidence in two groups."""
    story, _ = _reportable_evidence(story)
    unique = []
    seen = []
    for index, fact in enumerate(story.get("facts") or []):
        text = re.sub(r"\s+", "", str(fact.get("text") or "")).casefold()
        if not text or any(text == prior or (min(len(text), len(prior)) >= 30 and
                           difflib.SequenceMatcher(None, text, prior, autojunk=False).ratio() >= .9)
                           for prior in seen):
            continue
        seen.append(text)
        unique.append(index)
    facts = story.get("facts") or []
    if (len(unique) < 12 or sum(count_chars(facts[i]["text"]) for i in unique) < 900
            or len({ref.get("source") for i in unique for ref in facts[i].get("refs") or []}) < 2):
        return []
    parent = {index: index for index in unique}
    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index
    refs = {}
    for index in unique:
        for ref in facts[index].get("refs") or []:
            key = (ref.get("source"), ref.get("locator"), ref.get("excerpt"))
            if key in refs:
                parent[find(index)] = find(refs[key])
            else:
                refs[key] = index
    components = {}
    for index in unique:
        components.setdefault(find(index), []).append(index)
    choices = (4, 3) if len(unique) >= 24 and len(components) >= 4 else (3,)
    for count in choices:
        groups = [[] for _ in range(count)]
        # Keep the editor's evidence order, grouping linked quotations together.
        blocks = sorted(components.values(), key=min)
        for i, block in enumerate(blocks):
            groups[i * count // len(blocks)].extend(block)
        if any(len(group) < 3 for group in groups):
            groups = [[] for _ in range(count)]
            for component in sorted(blocks, key=len, reverse=True):
                min(groups, key=len).extend(component)
        if all(len(group) >= 3 for group in groups):
            return [sorted(group) for group in groups]
    return []


def _segmented_revision(story: dict, system: str, role: str, primary: str, routes: set[str], target: int,
                        *, allow_short_analysis: bool = False) -> tuple[dict, dict]:
    """One bounded independent-fact rewrite; never reuse a paragraph to fill space."""
    groups = _independent_fact_groups(story)
    receipt = {"method": "segmented_evidence_revision", "route_key": primary,
               "fallback_cause": "short_inner_page", "fact_groups": [[story["facts"][i].get("_original_index", i + 1) for i in group] for group in groups]}
    if not groups:
        return {"ok": False, "id": story["id"], "code": "insufficient_evidence",
                "error": "互异事实或独立证据不足以支撑有界分段重稿",
                "action": _advice(story)}, receipt
    sources = {source["id"]: source for source in story["sources"]}
    sections = []
    receipt["segments"] = []
    weights = [sum(count_chars(story["facts"][i]["text"]) for i in group) for group in groups]
    for number, group in enumerate(groups, 1):
        # The fourth group is reserved as a bounded continuation only when
        # the first three do not yet meet the inner-page minimum.
        if number == 4 and sum(count_chars(section) for section in sections) >= catalog.INNER_MIN:
            break
        facts = []
        for index in group:
            fact = story["facts"][index]
            refs = []
            for ref in fact["refs"]:
                source = sources[ref["source"]]
                refs.append(f"来源：{source['name']}；原文：{source.get('url') or ''}；定位：{ref['locator']}；摘录：{ref['excerpt']}")
            facts.append(f"事实 {fact.get('_original_index', index + 1)}：{fact['text']}\n" + "\n".join(refs))
        written = sum(count_chars(section) for section in sections)
        remaining_target = max(0, min(max(target, 2500), 2800) - written)
        remaining_min = max(0, catalog.INNER_MIN - written)
        weight_left = sum(weights[number - 1:])
        budget = round(remaining_target * weights[number - 1] / weight_left) if weight_left else 0
        prompt = (f"同一报道第 {number}/{len(groups)} 部分，选题：{story['title']}。本组篇幅参考约 {budget} 字；"
                  f"全篇尚需至少 {remaining_min} 字，剩余总篇幅上限 {max(0, 2800 - written)} 字，"
                  "请为后续事实组保留必要空间。仅围绕本组事实，逐项归属来源，"
                  "解释只使用本组可核事实，不写总起或结语，不猜测其他组内容。"
                  "不要标题、代码围栏或 YAML；资料不足时停写，不要重复或编造，不得从材料缺口推断事实。\n" + "\n".join(facts))
        if sections:
            prompt += "\n仅供衔接的前文结尾（不可重述或当作本组证据）：\n" + sections[-1][-220:]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        record = {"group": number, "budget": budget, "attempts": []}
        receipt["segments"].append(record)
        for attempt in range(2):
            response = api.complete(messages, role=role, exclude_routes=routes - {primary})
            if not response.get("ok"):
                record["attempts"].append({"chars": 0, "han": 0, "reasons": ["写稿服务失败"]})
                receipt["failure"] = {"group": number, "reason": "写稿服务失败"}
                if response.get("code") == "reassignment_denied":
                    response = {**response, "code": "writer_service_failure"}
                return response, receipt
            if response.get("route_key") != primary:
                record["attempts"].append({"chars": 0, "han": 0, "reasons": ["无法确认分段写手线路"]})
                receipt["failure"] = {"group": number, "reason": "无法确认分段写手线路"}
                return {"ok": False, "code": "writer_service_failure", "error": "无法确认分段写手线路"}, receipt
            if response.get("finish_reason") == "length":
                partial = response.get("text") or ""
                record["attempts"].append({"chars": count_chars(partial),
                                           "han": len(re.findall(r"[\u4e00-\u9fff]", partial)),
                                           "reasons": ["输出截断"]})
                receipt["failure"] = {"group": number, "reason": "输出截断"}
                return {"ok": False, "code": "completion_truncated", "error": f"第 {number} 组输出达到长度上限",
                        "usage": response.get("usage") or {}}, receipt
            raw = _normalize_model_text(response.get("text") or "")
            meta, body = parse_front(raw)
            body = clean_copy_body(body)
            before_markers = _output_markers(body)
            body, local_edits = _edit_fact_transitions(body, story)
            reasons = []
            if (raw.startswith("---") and not meta) or raw.startswith("```"):
                reasons.append("格式不完整")
            if not body:
                reasons.append("正文为空")
            if edition.INTERNAL.search(body) or COT_RE.search(body):
                reasons.append("含内部文字或写作过程")
            if STYLE_RE.search(body):
                reasons.append("含套话")
            record["attempts"].append({"chars": count_chars(body),
                                       "han": len(re.findall(r"[\u4e00-\u9fff]", body)),
                                       "reasons": reasons, "markers": _output_markers(body),
                                       "local_edits": {"before": before_markers, "after": _output_markers(body), "edits": local_edits}})
            if not reasons:
                break
            if attempt:
                receipt["failure"] = {"group": number, "reason": "；".join(reasons)}
                return {"ok": False, "id": story["id"], "code": "segmented_invalid",
                        "error": f"第 {number} 组：" + "；".join(reasons), "action": _advice(story)}, receipt
            messages += [{"role": "user", "content": "请根据原始事实重新写本组，避免以下问题：" + "；".join(reasons)
                          + "。保留已核事实和来源，不增补、重复或凑字；只输出正文。"}]
        sections.append(body)
    paragraphs = [(number, re.sub(r"[^\w\u4e00-\u9fff]", "", paragraph).casefold())
                  for number, section in enumerate(sections, 1)
                  for paragraph in re.split(r"\n\s*\n", section) if paragraph.strip()]
    for i, (left_group, left) in enumerate(paragraphs):
        for right_group, right in paragraphs[i + 1:]:
            if left == right or (min(len(left), len(right)) >= 40 and difflib.SequenceMatcher(None, left, right, autojunk=False).ratio() >= .9):
                receipt["failure"] = {"groups": [left_group, right_group], "reason": "存在重复或高度相似段落"}
                return {"ok": False, "id": story["id"], "code": "segmented_duplicate",
                        "error": "分段存在重复或高度相似段落", "action": _advice(story)}, receipt
    body = "\n\n".join(sections)
    quality = _body_quality(story, body, target)
    short_ok = (allow_short_analysis and story["kind"] == "分析" and 350 <= quality["body_chars"] <= 2800
                and quality["body_chars"] < catalog.INNER_MIN and len(paragraphs) >= 3
                and _body_quality(story, body, 350)["ok"])
    if not quality["ok"] and not short_ok:
        receipt["failure"] = {"reason": quality["errors"], "chars": quality["body_chars"], "han": quality["han"]}
    # Return the complete response to the same revision validator as a one-shot rewrite.
    # It archives rejected text and applies all presentation and size checks.
    return {"ok": True, "text": body, "route_key": primary, "via": response.get("via", ""),
            "finish_reason": "stop"}, receipt


def _draft_story(root: Path, story: dict, chars: int | None = None, minimum_chars: int = 0,
                 recovery: bool = False, exclude_routes: set[str] | None = None,
                 *, allow_short_analysis: bool = False, maximum_chars: int | None = None,
                 prior_body: str | None = None, return_path: Path | None = None,
                 prior_facts: set[str] | None = None,
                 editorial_feedback: str = "", preferred_route: str = "") -> dict:
    """Generate from a validated single evidence record without writing a file."""
    slug = story["id"]
    kind = story["kind"]
    line = story["line"]
    title = story["title"]
    source_path = story.get("source") or ""
    target = chars or _target(story)
    original_story = story
    story, excluded = _reportable_evidence(story)
    if not story["facts"]:
        return {"ok": False, "id": slug, "code": "insufficient_evidence", "error": "没有可报道且有引用的事实",
                "writer_receipt": {"method": "evidence_view", "excluded_evidence": excluded}}
    source_records = {source["id"]: source for source in story["sources"]}
    facts = []
    for index, fact in enumerate(story["facts"], 1):
        references = []
        for ref in fact["refs"]:
            source = source_records[ref["source"]]
            references.append(f"  来源：{source['name']}；原文：{source.get('url') or ''}；"
                              f"定位：{ref['locator']}；摘录：{ref['excerpt']}")
        facts.append(f"事实 {fact['_original_index']}：{fact['text']}\n" + "\n".join(references))
    sources = "\n".join("- " + source["name"] for source in story["sources"])
    analysis = ""
    if kind == "分析":
        analysis = ("\n分析问题：" + (str(story.get("question") or "") if not _internal_evidence_type(str(story.get("question") or "")) else "")
                    + "\n对照基线：" + (str(story.get("baseline") or "") if not _internal_evidence_type(str(story.get("baseline") or "")) else "")
                    + "\n证据局限：" + (str(story.get("limit") or "") if not _internal_evidence_type(str(story.get("limit") or "")) else "")
                    + "\n区分事实、推断和证据边界；明确对照与不确定性，不能补造事实。")
    if kind in {"分析", "深挖"} and target >= catalog.INNER_MIN:
        analysis += "\n按重稿撰写。以 2500 个汉字为写作目标，按内页正文 2200–2800 字验收，英文单词与数字也计入篇幅。围绕时间线、多方具名材料和可比数字展开。材料不足时停在已有事实。"
    sys = ("你是《星期时报》记者，只依据给定事实和来源写可供读者阅读的中文报道。"
           "不得捏造数字、引语、背景或出处，不要写工作流、提示词或思考过程。\n" + _writer_brief(root))
    user = (f"栏目：{line}\n体裁：{kind}\n标题：{title}\n篇幅参考 {target} 字。"
            "写完证据就收笔。禁止以『分析人士』『市场关注』添加证据未载明的说法。"
            "逐条事实按其下方对应来源、定位和摘录核对与归属；摘录用于核实对应事实，不得将摘录中的其他内容当作已核事实。"
            "来源不支持或篇幅所需事实不足时停写并交编辑补证，不能猜测或凑字数；不得从材料缺口推断事实。"
            "每段注明具体出处，避免路标套话，保留原有引语的准确含义。快讯只写一条消息。\n已核事实：\n" + "\n".join(facts)
            + "\n来源：\n" + sources + analysis
            + "\n按格式输出：\n---\nkicker: 栏目\nhed: 标题\ndeck: 导语\nby: 本报综合\n---\n\n正文")
    if recovery or minimum_chars:
        user += ("\n本次是定向返工：先按已核事实的时间顺序和各方材料重构，再用具名来源解释比较与证据边界。"
                 "不要重复事实、编造或用空泛背景凑篇幅；不足以支撑时停止。")
    if minimum_chars and maximum_chars is None:
        user += (f"\n此前正文为 {minimum_chars - 1} 字。目标约 {target} 字，正文须至少 {minimum_chars} 字。"
                 "数字和英文单词各计一字，标点、标题与导语不计。优先补充证据中尚未写清的关键细节。")
    if prior_body is not None or maximum_chars is not None:
        if prior_body is not None and (edition.INTERNAL.search(prior_body) or COT_RE.search(prior_body)):
            return {"ok": False, "id": slug, "error": "旧正文含内部文字，不可作为修订上下文"}
        if maximum_chars is not None:
            user += (f"\n硬性版面范围：正文 {minimum_chars}–{maximum_chars} 字（不含标题、图注及出处）。"
                     "每个数字或英文单词计一字，标点不计。请按上述范围组织段落，核对全文后输出。")
        if prior_body is not None:
            user += (f"\n原正文 {count_chars(prior_body)} 字。以下旧正文仅作结构与篇幅参照，"
                     "只能保留现有证据表中可核的事实；证据不支持的内容删除，不把旧稿当新增来源。"
                     "按实际范围缩写或扩写，不重复、不编造、不凑字。\n旧正文：\n" + prior_body)
            deficit = minimum_chars - count_chars(prior_body)
            if deficit > 0 and maximum_chars is not None:
                added = [str(f["_original_index"]) for f in story["facts"]
                         if prior_facts is not None and f["text"] not in prior_facts]
                if added:
                    user += "\n本轮证据表新增事实编号 " + "、".join(added) + "，请优先核对有无尚未报道的细节。"
                user += (f"\n在保留可核内容的基础上，需净增 {deficit}–{maximum_chars - count_chars(prior_body)} 字。"
                         "结合本轮证据逐段补充确有信息增量的细节，避免照抄原稿或重复同一事实。材料不足时如实退回。输出完整修订稿。")
    if editorial_feedback:
        user += "\n编辑退修意见（逐项处理，保留有证据支持的原稿内容）：\n" + editorial_feedback
    messages = [{"role": "system", "content": sys}, {"role": "user", "content": user}]
    role = "analysis" if kind == "分析" else "ordinary"
    def complete(msgs):
        return (api.complete(msgs, role=role, exclude_routes=exclude_routes) if exclude_routes
                else api.complete(msgs, role=role))
    receipt = {"method": "evidence_view", "excluded_evidence": excluded} if excluded else None
    def return_to_writer(text, issues, primary):
        nonlocal receipt
        try:
            routes = set(api.eligible_routes(role))
        except (OSError, ValueError, TypeError):
            routes = set()
        if not primary or primary not in routes:
            return {"ok": False, "id": slug, "code": "writer_service_failure", "error": "无法确认原写手线路，退修暂停"}
        if (kind in {"分析", "深挖"} and target >= catalog.INNER_MIN
                and not editorial_feedback and prior_body is None and maximum_chars is None
                and any(issue.startswith("重稿正文 ") for issue in issues)
                and count_chars(parse_front(_writer_text(text))[1]) < catalog.INNER_MIN
                and _independent_fact_groups(story)):
            response, trace = _segmented_revision(story, sys, role, primary, routes, target,
                                                  allow_short_analysis=allow_short_analysis)
            receipt = {**(receipt or {}), **trace, "excluded_evidence": excluded}
            if response.get("code") in {"segmented_duplicate", "segmented_invalid"}:
                response["revision_failed"] = True
            return response
        returned = messages + [{"role": "assistant", "content": text},
                    {"role": "user", "content": "请按以下具体意见修订上面的原稿：" + "；".join(issues)
                     + "。保留原稿中有上列证据支持的内容，删除无证据内容；不得编造或凑字。"}]
        response = api.complete(returned, role=role, exclude_routes=routes - {primary})
        if response.get("ok") and response.get("route_key") != primary:
            return {"ok": False, "id": slug, "code": "writer_service_failure", "error": "无法确认修回稿来自原写手"}
        return response

    pending = {}
    if return_path and return_path.is_file():
        try:
            pending = json.loads(return_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = {}
        if (not isinstance(pending, dict) or pending.get("evidence_digest") != edition.story_digest(original_story)
                or not isinstance(pending.get("text"), str) or not isinstance(pending.get("issues"), list)
                or not pending.get("route_key")):
            return {"ok": False, "id": slug, "code": "writer_service_failure", "error": "退修记录不完整或证据已变化，请先核查"}
    # Editors may change only the requested range after seeing a usable revision.
    # Revalidate the writer's actual response instead of gambling on another rewrite.
    reuse_key = ""
    retained = None
    if (return_path and prior_body is not None and preferred_route and not editorial_feedback
            and maximum_chars is not None):
        reuse_key = edition.story_digest({"story": original_story, "prior": prior_body, "route": preferred_route})
        if not pending:
            try:
                cached = json.loads((return_path.parent / f"{slug}.rejected.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cached = None
            if isinstance(cached, dict) and cached.get("range_key") == reuse_key:
                saved_text = cached.get("writer_text")
                if isinstance(saved_text, str):
                    saved_chars = count_chars(clean_copy_body(parse_front(saved_text)[1]))
                    if minimum_chars <= saved_chars <= maximum_chars:
                        retained = {"ok": True, "text": saved_text, "via": cached.get("via", ""),
                                    "route_key": preferred_route}
                        receipt = {**(receipt or {}), "method": "rechecked_revision_range",
                                   "route_key": preferred_route}
    result = (return_to_writer(pending["text"], pending["issues"], pending["route_key"])
              if pending else retained or complete(messages))
    if result.get("code") == "reassignment_denied":
        result = {**result, "code": "writer_service_failure", "error": "原写手线路不可用，退修暂停"}
    if preferred_route and result.get("ok") and result.get("route_key") != preferred_route:
        result = {"ok": False, "code": "writer_service_failure", "error": "无法确认修稿来自原写手"}
    def finish(value):
        return {**value, "writer_receipt": receipt} if receipt else value
    for attempt in range(1 if pending else 0, 2):
        if not result.get("ok"):
            if result.get("code") == "reassignment_denied":
                return finish({**result, "id": slug, "error": "改派端点无权访问，其他写稿线路仍可使用",
                               "action": "该稿改派不可用，请撤稿或换题；继续处理其他稿件。"})
            return finish(result)
        if result.get("finish_reason") == "length":
            return finish({"ok": False, "id": slug, "code": "completion_truncated",
                    "error": "写稿接口明确报告输出达到长度上限，成稿不完整",
                    "finish_reason": "length", "usage": result.get("usage") or {}, "route_key": result.get("route_key") or "",
                    "evidence": _evidence_status(story),
                    "action": "核查模型允许的输出与上下文上限，调整写稿预算后再试；" + _advice(story)})
        original_output = result.get("text") or ""
        text = _writer_text(original_output)
        meta, body = parse_front(text)
        original_body = body
        title_edits = []
        # Remove only the heading that duplicates the already assigned title.
        if not meta.get("hed"):
            heading = re.match(r"^#{1,2}\s+([^\n]+)\n+", body)
            if heading and heading.group(1).strip() == title.strip():
                title_edits.append({"line": 1, "code": "duplicate_title", "before": heading.group(0).strip(), "after": ""})
                body = body[heading.end():].strip()
        body, reader_edits = catalog.edit_reader_text(body)
        reader_edits = title_edits + reader_edits
        body = body.strip()
        field_edits = [{**item, "field": key} for key in ("kicker", "hed", "deck", "by")
                       for item in catalog.edit_reader_text(str(meta.get(key) or ""))[1]]
        before_markers = _output_markers(body)
        body, local_edits = _edit_fact_transitions(body, story)
        if local_edits:
            if receipt is None:
                receipt = {"method": "evidence_view", "excluded_evidence": excluded}
            receipt.setdefault("local_edits", []).append({"attempt": attempt + 1, "before": before_markers,
                                                        "after": _output_markers(body), "edits": local_edits})
        issues = []
        malformed = (text.startswith("---") and not meta) or text.startswith("```")
        if not body:
            return finish({"ok": False, "id": slug, "code": "writer_service_failure", "error": "写手未返回正文"})
        if malformed:
            issues.append("格式不完整")
        public = " ".join([body, *(meta.get(key, "") for key in ("kicker", "hed", "deck", "by")),
                           title if not meta.get("hed") else ""])
        if edition.INTERNAL.search(public) or COT_RE.search(public):
            issues.append("混入内部文字或写作过程")
        for field in ("kicker", "hed", "deck", "by"):
            for item in catalog.reader_copy_artifacts(catalog.edit_reader_text(str(meta.get(field) or ""))[0]):
                issues.append(f"{field} 含未渲染标记：{item['text']}")
        if kind in {"分析", "深挖"} and len(re.split(r"\n\s*\n", body.strip())) < 3:
            issues.append("请用不同段落交代变化、证据与尚不能确认的部分")
        quality = _body_quality(story, body, target)
        short_ok = (allow_short_analysis and kind == "分析" and not issues
                    and 350 <= quality["body_chars"] <= 2800 and quality["body_chars"] < catalog.INNER_MIN
                    and _body_quality(story, body, 350)["ok"])
        if short_ok:
            quality = {**_body_quality(story, body, 350), "short_analysis": True, "requested_target": target}
        else:
            issues.extend(quality["errors"])
        if minimum_chars and quality["body_chars"] < minimum_chars:
            actual = quality["body_chars"]
            issues.append(f"正文至少 {minimum_chars} 字，实际 {actual} 字，差 {minimum_chars - actual} 字。"
                          "请核对未充分交代的具名事实、数字口径和事件经过，证据不足时说明缺口，不得凑字")
        if maximum_chars is not None and quality["body_chars"] > maximum_chars:
            issues.append(f"正文不得超过 {maximum_chars} 字，实际 {quality['body_chars']} 字")
        filler = STYLE_RE.search(public)
        if filler:
            issues.append(f"删去『{filler.group(1)}』，以事实或具名解释替代")
        if kind == "快讯" and re.search(r"(?m)^##\s+", body):
            issues.append("快讯应为一条完整消息，不要列表")
        markers = _output_markers(public)
        if markers:
            if receipt is None:
                receipt = {"method": "evidence_view", "excluded_evidence": excluded}
            receipt.setdefault("output_issues", []).append({"attempt": attempt + 1, "markers": markers})
        if not issues and not meta.get("hed"):
            if not title.strip():
                issues.append("缺少已核标题")
            else:
                meta["hed"] = title
        if not issues:
            break
        if attempt:
            # Preserve rejected copy outside the publication queue when its ticket closes.
            if return_path and body and not COT_RE.search(body) and not edition.INTERNAL.search(body):
                archive = return_path.parent / f"{slug}.rejected.json"
                rejected = {"id": slug, "evidence_digest": edition.story_digest(original_story),
                            "body": body, "quality": quality, "issues": issues}
                if (reuse_key and quality["ok"] and len(issues) == 1
                        and issues[0].startswith(("正文至少 ", "正文不得超过 "))
                        and not COT_RE.search(text) and not edition.INTERNAL.search(text)):
                    rejected.update(range_key=reuse_key, writer_text=text, via=result.get("via", ""))
                _atomic_text(archive, json.dumps(rejected, ensure_ascii=False))
            return finish({"ok": False, "id": slug, "error": "；".join(issues), "revision_failed": True,
                    "quality": quality, "route_key": result.get("route_key") or "", "evidence": _evidence_status(story), "action": _advice(story)})
        # Persist one return package before contacting the writer, so an interrupted
        # request can be resumed without generating another first draft.
        primary = result.get("route_key") or ""
        if return_path:
            _atomic_text(return_path, json.dumps({"evidence_digest": edition.story_digest(original_story),
                         "text": text, "issues": issues, "route_key": primary}, ensure_ascii=False))
        result = return_to_writer(text, issues, primary)
    def field(value: str) -> str:
        cleaned, _ = catalog.edit_reader_text(str(value or ""))
        return re.sub(r"[\r\n]+", " ", cleaned).strip()
    hed = field(meta.get("hed") or title)
    kicker = field(meta.get("kicker") or "")
    deck = field(meta.get("deck") or "")
    by = field(meta.get("by") or "本报综合")
    via = field(result.get("via") or "")
    n = count_chars(body)
    md = (f"---\nid: {field(slug)}\nline: {field(line)}\nkind: {field(kind)}\n"
          f"kicker: {kicker}\nhed: {hed}\ndeck: {deck}\nby: {by}\n"
          f"via: {via}\nsource: {field(source_path)}\nevidence_digest: {edition.story_digest(original_story)}\n"
          f"chars: {n}\n---\n\n{body.strip()}\n")
    if return_path and (reader_edits or field_edits):
        # Keep one bounded copy of the pre-edit body, never prompts or model reasoning.
        original_hash = hashlib.sha256(original_body.encode("utf-8")).hexdigest()
        archive = return_path.parent / f"{slug}.reader-original.json"
        _atomic_text(archive, json.dumps({"id": slug, "original_sha256": original_hash,
                     "original_body": original_body, "edits": reader_edits + field_edits}, ensure_ascii=False))
    return finish({"ok": True, "id": slug, "draft": md, "hed": hed, "line": line,
            "kind": kind, "chars": n, "target": target, "via": via, "quality": quality,
            "route_key": result.get("route_key") or ""})


def _reserve_snapshot(root: Path, stamp: str, slug: str) -> tuple[dict, dict, list]:
    """Validate a registered reserve against the current, locked assignment."""
    import lineup_recovery
    document = edition._read_evidence_document(root, stamp)
    state = edition._recovery_state(document)
    record = state["reserves"].get(slug)
    if (not isinstance(record, dict) or not isinstance(record.get("story"), dict)
            or slug in state["withdrawn"] or any(st.get("id") == slug for st in document.get("stories", []))):
        raise ValueError("备选已撤回、晋用或不存在")
    story = record["story"]
    end = edition.issue_date(stamp)
    from datetime import timedelta
    if edition._check_story(story, end - timedelta(days=7), end) != slug:
        raise ValueError("备选 ID 不一致")
    if lineup_recovery.duplicates_withdrawn(story, state):
        raise ValueError("备选与已撤稿重复")
    if (root / "desk" / "稿件" / stamp / f"{slug}.md").exists():
        raise ValueError("备选 ID 的公开稿路径已被占用")
    return story, record, state["open_slots"]


def write_reserve_copy(root: Path, stamp: str, slug: str) -> dict:
    """Generate one registered reserve for the caller to pass to reserve().

    The returned story and draft are internal handoff data; no public draft is
    materialized here. reserve() revalidates them while committing promotion.
    """
    import lineup_recovery
    if not isinstance(slug, str) or not edition.ID.fullmatch(slug):
        return {"ok": False, "error": "备选 ID 无效"}
    with _copy_lock(root, stamp) as acquired:
        if not acquired:
            return _copy_busy(stamp)
        with edition.assignment_lock(root, stamp):
            try:
                lineup_recovery.reopen_length_reserve(root, stamp, slug)
                story, record, slots = _reserve_snapshot(root, stamp, slug)
            except (ValueError, OSError) as exc:
                return {"ok": False, "id": slug, "code": "obsolete", "error": str(exc)}
            if not slots:
                return {"ok": False, "id": slug, "code": "no_open_slot", "error": "当前没有待补版位"}
            existing = record.get("draft")
            if existing is not None:
                try:
                    quality = lineup_recovery._draft_check(story, existing)
                except ValueError as exc:
                    return {"ok": False, "id": slug, "error": str(exc)}
                candidate = {"story": story, "draft": existing, "draft_quality": quality}
                suitable = [slot for slot in slots if lineup_recovery._eligible(slot, candidate)
                            or lineup_recovery._heavy_handoff(slot, candidate, slots) is not None]
                if not suitable:
                    return {"ok": False, "id": slug, "code": "no_compatible_slot", "error": "现有备稿不适合待补版位"}
                return {"ok": True, "id": slug, "story": story, "draft": existing,
                        "evidence_digest": edition.story_digest(story), "skipped": True}
            # This checks eligibility from the evidence and target only; actual
            # body counts must pass _eligible again after generation.
            prospective = {"story": story, "draft": "待生成合格稿", "draft_quality": {"han": 0}}
            suitable = [slot for slot in slots if lineup_recovery._eligible(
                {**slot, "requires_draft": False}, {"story": story})
                or lineup_recovery._heavy_handoff(slot, prospective, slots) is not None]
            if not suitable:
                return {"ok": False, "id": slug, "code": "no_compatible_slot", "error": "备选体裁或证据不适合待补版位"}
            slot = suitable[0]
            target = 2600 if slot.get("requires_heavy") else (1000 if slot.get("headline") else _target(story))
            prospective = {"story": story, "draft": "待生成合格稿", "draft_quality": {"han": 0}}
            allow_short_analysis = any(lineup_recovery._heavy_handoff(candidate, prospective, slots) is not None
                                       for candidate in suitable)
            digest = edition.story_digest(story)
        failure_dir = root / "desk" / "稿件" / stamp / ".copy-failures"
        state_path = failure_dir / f"{slug}.assignment.json"
        service_path = failure_dir / "service.json"
        def read(path):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return value if isinstance(value, dict) else {}
        state = read(state_path)
        if (record.get("previous_length_rejection") and state.get("revision_failed")
                and state.get("last_error") == record["previous_length_rejection"]
                and state.get("status") != "in_flight"):
            state = {}
        state = _migrate_denied_assignment(failure_dir, slug, state)
        attempts = state.get("attempts", 0)
        if not isinstance(attempts, int) or attempts < 0:
            attempts = 0
        return_path = failure_dir / f"{slug}.return.json"
        if state.get("status") == "in_flight" and return_path.is_file():
            state, attempts = {}, 0
        if attempts or state.get("status") == "in_flight":
            code = "replace_story" if state.get("revision_failed") and state.get("status") != "in_flight" else "assignment_unverified"
            return {"ok": False, "id": slug, "code": code, "cause": state.get("last_code") or "",
                    "error": "修回备稿仍未达标，请换其他备选" if code == "replace_story" else "备稿退修记录不完整，请先核查"}
        service = read(service_path)
        if service.get("code") == "completion_truncated":
            try:
                document = edition._read_evidence_document(root, stamp)
                known = {st["id"]: st for st in document.get("stories", [])}
                known.update({sid: item.get("story") for sid, item in edition._recovery_state(document)["reserves"].items()})
                prior = known.get(service.get("id"))
            except (ValueError, OSError):
                prior = None
            if prior and service.get("writer_signature") == _writer_signature(prior):
                return {"ok": False, "id": slug, "code": "completion_truncated", "error": "共因输出截断，先调整写稿配置"}
            service_path.unlink(missing_ok=True)
        previous_route = state.get("route_key") or ""
        role = "analysis" if story["kind"] == "分析" else "ordinary"
        try:
            alternatives = [route for route in api.eligible_routes(role) if route != previous_route]
        except (OSError, ValueError, TypeError):
            alternatives = []
        exclude = {previous_route} if attempts and previous_route and alternatives else set()
        signature = _writer_signature(story)
        _atomic_text(state_path, json.dumps({"attempts": attempts + 1, "route_key": previous_route,
                     "status": "in_flight"}, ensure_ascii=False))
        result = _draft_story(root, story, chars=target, recovery=bool(attempts), exclude_routes=exclude,
                              allow_short_analysis=allow_short_analysis, return_path=return_path)
        receipt = result.get("writer_receipt")
        if result.get("ok"):
            try:
                quality = lineup_recovery._draft_check(story, result["draft"])
            except ValueError as exc:
                result = {"ok": False, "id": slug, "error": str(exc)}
            else:
                with edition.assignment_lock(root, stamp):
                    try:
                        current, current_record, current_slots = _reserve_snapshot(root, stamp, slug)
                    except (ValueError, OSError):
                        current, current_record, current_slots = None, {}, []
                    if not current or edition.story_digest(current) != digest or current_record.get("draft") is not None:
                        result = {"ok": False, "id": slug, "code": "obsolete", "error": "备选在写稿期间发生变化，已丢弃成稿"}
                    elif not any(lineup_recovery._eligible(slot, {"story": current, "draft": result["draft"],
                                                                  "draft_quality": quality})
                                 or lineup_recovery._heavy_handoff(slot, {"story": current, "draft": result["draft"],
                                                                         "draft_quality": quality}, current_slots) is not None
                                 for slot in current_slots):
                        result = {"ok": False, "id": slug, "code": "obsolete", "error": "待补版位在写稿期间已变化，备稿不再适用"}
                    else:
                        result.update(story=current, evidence_digest=digest, draft_quality=quality)
        if receipt:
            result["writer_receipt"] = receipt
        if result.get("ok") or result.get("code") in {"completion_truncated", "obsolete"} or _service_failure(result):
            if state:
                _atomic_text(state_path, json.dumps(state, ensure_ascii=False))
            else:
                state_path.unlink(missing_ok=True)
        if not result.get("ok"):
            if result.get("code") == "completion_truncated":
                _atomic_text(service_path, json.dumps({"code": "completion_truncated", "id": slug,
                             "writer_signature": signature}, ensure_ascii=False))
            elif result.get("code") != "obsolete" and not _service_failure(result):
                _atomic_text(state_path, json.dumps({"attempts": 2 if result.get("revision_failed") else 1,
                             "revision_failed": bool(result.get("revision_failed")),
                             "route_key": result.get("route_key") or previous_route,
                             "last_error": result.get("error") or "copy failed", "last_code": result.get("code") or ""}, ensure_ascii=False))
                if result.get("revision_failed"):
                    return_path.unlink(missing_ok=True)
                    result.update(cause=result.get("code") or "", code="replace_story", action="修回备稿仍未达标，请换其他备选。")
        _save_writer_receipt(root, stamp, slug, result)
        return result


def _write_copy(
    root: Path, stamp: str, slug: str, title: str, line: str, kind: str,
    source_path: str, chars: int | None = None, minimum_chars: int = 0, recovery: bool = False,
    exclude_routes: set[str] | None = None,
) -> dict:
    """Write only a selected, validated evidence record; never read raw materials."""
    try:
        story = edition.load_evidence(root, stamp).get(slug)
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    if not story:
        return {"ok": False, "error": "稿件不在已选证据中", "id": slug}
    path = root / "desk" / "稿件" / stamp / f"{slug}.md"
    return_path = root / "desk" / "稿件" / stamp / ".copy-failures" / f"{slug}.return.json"
    prior_bytes = path.read_bytes() if path.is_file() else None
    if prior_bytes is not None:
        prior_meta, prior_body = parse_front(prior_bytes.decode("utf-8-sig"))
        if (prior_meta.get("id") == slug and prior_meta.get("kind") == story["kind"]
                and prior_meta.get("evidence_digest") == edition.story_digest(story)):
            cleaned_body, body_edits = catalog.edit_reader_text(prior_body)
            artifacts = catalog.reader_copy_artifacts(cleaned_body)
            metadata_edits = []
            for field in ("kicker", "hed", "deck", "by"):
                cleaned, changes = catalog.edit_reader_text(str(prior_meta.get(field) or ""))
                metadata_edits.extend(changes)
                artifacts.extend({**item, "field": field} for item in catalog.reader_copy_artifacts(cleaned))
            if (body_edits or metadata_edits) and not artifacts and _body_quality(story, cleaned_body)["ok"]:
                return {"ok": True, "id": slug, "path": str(path.relative_to(root)).replace("\\", "/"),
                        "unchanged": True, "edited_view": True}

            if artifacts:
                prior_hash = hashlib.sha256(prior_bytes).hexdigest()
                if return_path.is_file():
                    try:
                        existing = json.loads(return_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        existing = {}
                    if existing.get("original_draft_sha256") != prior_hash:
                        return {"ok": False, "id": slug, "code": "obsolete", "error": "退修记录与当前原稿不一致，请先核对"}
                else:
                    role = "analysis" if story["kind"] == "分析" else "ordinary"
                    try:
                        route = api.route_for_tag(role, prior_meta.get("via") or "")
                        if route not in api.eligible_routes(role):
                            route = ""
                    except (OSError, ValueError, TypeError):
                        route = ""
                    if not route:
                        return {"ok": False, "id": slug, "code": "writer_service_failure", "error": "旧稿有可见标记，无法确认原写手，保留原稿待核"}
                    issues = [f"{item.get('field') or '正文'}第 {item['line']} 行：{item['text']}" for item in artifacts]
                    _atomic_text(return_path, json.dumps({"evidence_digest": edition.story_digest(story),
                                 "text": prior_bytes.decode("utf-8-sig"), "issues": issues, "route_key": route,
                                 "original_draft_sha256": prior_hash}, ensure_ascii=False))
    result = _draft_story(root, story, chars=chars, minimum_chars=minimum_chars,
                          recovery=recovery, exclude_routes=exclude_routes, return_path=return_path)
    if not result.get("ok"):
        _save_writer_receipt(root, stamp, slug, result)
        return result
    with edition.assignment_lock(root, stamp):
        if prior_bytes is not None and (not path.is_file() or path.read_bytes() != prior_bytes):
            return {"ok": False, "id": slug, "code": "obsolete", "error": "退修期间原稿已变化，保留现有稿件"}
        if prior_bytes is None and path.exists():
            return {"ok": False, "id": slug, "code": "obsolete", "error": "写稿期间已有稿件落盘，保留现有稿件"}
        try:
            latest = edition.load_evidence(root, stamp).get(slug)
        except (ValueError, OSError):
            latest = None
        if not latest or edition.story_digest(latest) != edition.story_digest(story):
            failed = {"ok": False, "id": slug, "code": "obsolete", "writer_receipt": result.get("writer_receipt"),
                      "error": "入选稿件或证据在写稿期间发生变化，已拒绝保存；请读取最新选稿"}
            _save_writer_receipt(root, stamp, slug, failed)
            return failed
        _atomic_text(path, result.pop("draft"))
        (root / "desk" / "稿件" / stamp / ".copy-failures" / f"{slug}.return.json").unlink(missing_ok=True)
    _save_writer_receipt(root, stamp, slug, result)
    result["path"] = str(path.relative_to(root)).replace("\\", "/")
    return result


def _kind_from_stem(stem: str) -> str:
    if stem == "快讯":
        return "快讯"
    if stem.startswith("深挖"):
        return "深挖"
    if stem.startswith("评论"):
        return "评论"
    return "普通"


def _packed_items(root: Path, stamp: str, stories: dict) -> list:
    folder = root / "desk" / "稿件" / stamp
    items = []
    if folder.is_dir():
        for path in sorted(folder.rglob("*.md")):
            meta, body = parse_front(path.read_text(encoding="utf-8"))
            body = clean_copy_body(body)
            story = stories.get(path.stem)
            if (not story or not body or meta.get("id") != path.stem or meta.get("kind") != story["kind"]
                    or meta.get("evidence_digest") != edition.story_digest(story)):
                continue
            kind = meta.get("kind") or _kind_from_stem(path.stem)
            items.append({
                "id": meta.get("id") or path.stem,
                "path": str(path.relative_to(root)).replace("\\", "/"),
                "source": (meta.get("source") or "").replace("\\", "/").strip(),
                "line": meta.get("line") or "", "kind": kind, "role": kind,
                "hed": catalog.edit_reader_text(meta.get("hed") or path.stem)[0],
                "kicker": catalog.edit_reader_text(meta.get("kicker") or "")[0],
                "deck": catalog.edit_reader_text(meta.get("deck") or "")[0],
                "by": catalog.edit_reader_text(meta.get("by") or "")[0],
                "chars": count_chars(body),
                "n_para": len([p for p in re.split(r"\n\s*\n", body) if p.strip()]),
                "n_flash": catalog.flash_n(body) if kind == "快讯" else 0, "pic": "",
            })
    return items


def edition_quality_readonly(root: Path, stamp: str, stories: dict) -> dict:
    """Same issue-level preflight as pack, without creating or updating files."""
    return _edition_quality(root, stories, _packed_items(root, stamp, stories))


def pack(root: Path, stamp: str) -> dict:
    """Turn copy MD into 目录.json labels for makeup. Never includes bodies."""
    folder = root / "desk" / "稿件" / stamp
    stories = edition.load_evidence(root, stamp)
    items = _packed_items(root, stamp, stories)
    quality = _edition_quality(root, stories, items)
    blocked = {row["id"] for row in quality["items"] if row.get("reader_artifacts")}
    eligible = [item for item in items if item["id"] not in blocked]
    out = {"ok": True, "date": stamp, "n": len(eligible), "items": eligible,
           "total_chars": sum(i["chars"] for i in eligible), "path": f"desk/稿件/{stamp}/目录.json"}
    out["quality"] = quality
    folder.mkdir(parents=True, exist_ok=True)
    _atomic_text(folder / "目录.json", json.dumps(out, ensure_ascii=False, indent=2))
    return out


def _editorial_checks(meta: dict, body: str) -> dict:
    body = clean_copy_body(body)
    paragraphs = len([p for p in re.split(r"\n\s*\n", body) if p.strip()])
    public = " ".join([body, *(meta.get(key, "") for key in ("kicker", "hed", "deck", "by"))])
    issues = []
    artifacts = catalog.reader_copy_artifacts(body)
    for key in ("kicker", "hed", "deck", "by"):
        artifacts.extend({**item, "field": key} for item in catalog.reader_copy_artifacts(catalog.edit_reader_text(str(meta.get(key) or ""))[0]))
    if artifacts:
        issues.append("含正文标签或未渲染标记")
    if not meta.get("hed") or not body:
        issues.append("缺少标题或正文")
    if edition.INTERNAL.search(public) or COT_RE.search(public):
        issues.append("混入内部文字或写作过程")
    if paragraphs < 3:
        issues.append("正文少于三段")
    filler = STYLE_RE.search(public)
    if filler:
        issues.append(f"含禁用套话：{filler.group(1)}")
    return {"ok": not issues, "paragraphs": paragraphs, "errors": issues}


def _edition_quality(root: Path, stories: dict, items: list) -> dict:
    by_id = {item["id"]: item for item in items}
    rows = []
    for sid, story in stories.items():
        item = by_id.get(sid)
        if item:
            try:
                meta, body = parse_front((root / item["path"]).read_text(encoding="utf-8"))
            except OSError:
                meta, body = {}, ""
            if (not body.strip() or meta.get("id") != sid or meta.get("kind") != story["kind"]
                    or meta.get("evidence_digest") != edition.story_digest(story)):
                item = None
        if item:
            row = {"id": sid, **_body_quality(story, body), "editorial_checks": _editorial_checks(meta, body)}
            for key in ("kicker", "hed", "deck", "by"):
                for item in catalog.reader_copy_artifacts(catalog.edit_reader_text(str(meta.get(key) or ""))[0]):
                    row["reader_artifacts"].append({**item, "field": key})
                    row["errors"].append(f"{key} 含未渲染标记：{item['text']}")
            row["ok"] = not row["errors"]
        else:
            row = {"id": sid, "ok": False, "body_chars": 0, "han": 0,
                   "target": _target(story), "errors": ["缺少有效成稿"]}
        rows.append(row)
    total = sum(row["body_chars"] for row in rows)
    heavy = [row["id"] for row in rows if row["ok"] and catalog.fits_inner_page(row["body_chars"])
             and row.get("editorial_checks", {}).get("ok")
             and stories[row["id"]]["kind"] in {"分析", "深挖"}]
    # A formally admitted short replacement may hand the heavy obligation to
    # another open slot. Keep its already checked draft out of writer queues;
    # this prospective obligation never counts as a completed heavy story.
    handoff_ids, pending_heavy = set(), ""
    try:
        stamps = {Path(item["path"]).parent.name for item in items if item.get("path")}
        stamp = next(iter(stamps)) if len(stamps) == 1 else ""
        document = edition._read_evidence_document(root, stamp)
        state = edition._recovery_state(document)
        handoff_ids = {record.get("replacement_id") for record in state["withdrawn"].values()
                       if isinstance(record, dict) and isinstance(record.get("story"), dict)
                       and record["story"].get("kind") == "分析"}
        slot = next((slot for slot in state["open_slots"] if slot.get("requires_heavy")
                     and not slot.get("headline") and slot.get("kind") in {"普通", "深挖"}), None)
        if slot:
            pending_heavy = "slot:" + str(slot["withdrawn_id"])
        else:
            pending_heavy = next((sid for sid, story in stories.items() if sid not in handoff_ids
                                  and story.get("kind") == "深挖" and _target(story) >= catalog.INNER_MIN), "")
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        pass
    reassignments = []
    for row in rows:
        sid = row["id"]
        story = stories[sid]
        candidates = [candidate for candidate in heavy if candidate != sid]
        if (candidates and story["kind"] == "分析" and row["target"] >= catalog.INNER_MIN
                and 350 <= row["body_chars"] < catalog.INNER_MIN
                and row.get("editorial_checks", {}).get("ok")):
            row["ok"] = True
            row["errors"] = []
            row["heavy_reassigned"] = True
            reassignments.append({"from_id": sid, "to_id": candidates[0],
                                  "reason": "另有正文预审合格成稿可独版，原分析保留为常规稿",
                                  "body_chars": row["body_chars"], "han": row["han"],
                                  "checks": row["editorial_checks"]})
        elif (pending_heavy and sid in handoff_ids and story["kind"] == "分析" and row["target"] >= catalog.INNER_MIN
              and 350 <= row["body_chars"] < catalog.INNER_MIN
              and row.get("editorial_checks", {}).get("ok")):
            row.update(ok=True, errors=[], heavy_reassigned=True, heavy_handoff_pending=True)
            reassignments.append({"from_id": sid, "to_id": pending_heavy, "pending": True,
                                  "reason": "已正式转交重稿职责；等待另一稿实收合格重稿",
                                  "body_chars": row["body_chars"], "han": row["han"],
                                  "checks": row["editorial_checks"]})
    errors = []
    if total < 18000:
        errors.append(f"全刊正文 {total} 字，不足 18000 字，缺口 {18000 - total} 字")
    if not heavy:
        errors.append("缺少正文 2200–2800 字的分析或深挖重稿")
    for row in rows:
        errors.extend(f"{row['id']}：{error}" for error in row["errors"])
    pending = [row["id"] for row in rows if not row["ok"]]
    if total < 18000:
        candidates = sorted((row for row in rows if row["ok"] and row["id"] not in heavy and not row.get("heavy_reassigned")
                             and row["target"] > row["body_chars"]),
                            key=lambda row: row["target"] - row["body_chars"], reverse=True)
        pending.extend(row["id"] for row in candidates)
    return {"ok": not errors, "errors": errors, "body_chars": total, "heavy_ids": heavy,
            "volume_only": total < 18000 and len(errors) == 1,
            "heavy_reassignments": reassignments, "items": rows, "pending_ids": pending,
            "actions": [{"id": sid, "action": _advice(stories[sid])} for sid in pending],
            "action": ("按 pending_ids 先补抓原件并更新证据表，再定向返工；若材料不足，"
                       "从对应采访线 feed 的窗口内候选核实新选题并替换，重新预算。不可凑字或编造。" if errors else "")}


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
            name = out.name
            out.write(text)
        os.replace(name, path)
    finally:
        if name:
            Path(name).unlink(missing_ok=True)


def _writer_signature(story: dict) -> str:
    """Identify output budget and eligible models without storing credentials or URLs."""
    try:
        cfg = api.load()
        endpoints = [ep for ep in cfg.get("endpoints") or [] if isinstance(ep, dict)]
        if story["kind"] == "分析":
            preferred = [ep for ep in endpoints if "analysis" in (ep.get("roles") or [])]
            endpoints = preferred + [ep for ep in endpoints if ep not in preferred
                                     and (not ep.get("roles") or "ordinary" in ep["roles"])]
        else:
            endpoints = [ep for ep in endpoints if not ep.get("roles") or "ordinary" in ep["roles"]]
        data = {"max_tokens": cfg.get("max_tokens") or 3500,
                "models": [{"id": ep.get("id") or "", "model": ep.get("model") or "local",
                            "roles": ep.get("roles") or [], "thinking": bool(ep.get("thinking"))}
                           for ep in endpoints]}
    except (OSError, ValueError, TypeError):
        data = {"unavailable": True}
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _service_failure(result: dict) -> bool:
    if result.get("code") == "reassignment_denied":
        return True
    if result.get("code") in {"writer_service_failure", "source_needed"}:
        return True
    # An endpoint that produced an empty or malformed completion is a per-story
    # failure; connection, authentication, HTTP and configuration failures stop
    # this invocation so we do not repeat the same outage for every story.
    tried = result.get("tried")
    if not isinstance(tried, list) or not tried:
        return result.get("error") == "没有可用写稿 API"
    content_errors = {"只有思考链、没有正文", "bad completion"}
    return not all(row.get("stage") == "chat" and row.get("error") in content_errors for row in tried)


def copy_materials(root: Path, stamp: str, ids: str = "", force: bool = False) -> dict:
    with _copy_lock(root, stamp) as acquired:
        if not acquired:
            return _copy_busy(stamp)
        return _copy_materials(root, stamp, ids, force)


def _copy_materials(root: Path, stamp: str, ids: str = "", force: bool = False,
                    *, preview: dict | None = None) -> dict:
    """Write at most one draft per call; resume using evidence-scoped state."""
    try:
        stories = edition.load_evidence(root, stamp)
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    want = {x.strip() for x in (ids or "").replace("，", ",").split(",") if x.strip()}
    if want - stories.keys():
        return {"ok": False, "error": "指定稿件不在已选证据中", "ids": sorted(want - stories.keys())}
    selected = [st for sid, st in stories.items() if not want or sid in want]
    if not selected:
        return {"ok": False, "error": "没有已选稿件"}
    if force and len(selected) != 1:
        return {"ok": False, "error": "force 重写须明确指定单个稿件 ID", "continue": False}
    if len(stories) > MAX_SLOTS:
        return {"ok": False, "error": f"选稿超过 {MAX_SLOTS} 篇"}
    plan = _plan_quality(stories)
    folder = root / "desk" / "稿件" / stamp
    failure_dir = folder / ".copy-failures"

    def read_record(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def record(path: Path, digest: str) -> dict:
        data = read_record(path)
        return data if data.get("evidence_digest") == digest else {}

    def assignment(sid: str) -> dict:
        try:
            value = json.loads((failure_dir / f"{sid}.assignment.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(value, dict):
            return {}
        return value if preview is not None else _migrate_denied_assignment(failure_dir, sid, value)

    def jobs(packed: dict) -> tuple[list, list]:
        quality = packed["quality"]
        rows = {row["id"]: row for row in quality["items"]}
        initial, deferred, expansion = [], [], []
        for st in selected:
            sid = st["id"]
            row = rows.get(sid)
            if row is None or row.get("heavy_reassigned"):
                continue
            digest = edition.story_digest(st)
            failed = record(failure_dir / f"{sid}.json", digest)
            if (failed and (failed.get("writer_revision") != WRITER_REVISION
                    or (failed.get("code") == "completion_truncated"
                        and failed.get("writer_signature") != _writer_signature(st)))):
                failed = {}
            attempts = failed.get("attempts", 1) if failed.get("error") else 0
            if not isinstance(attempts, int) or attempts < 0:
                attempts = 1
            if force or not row["ok"]:
                assigned = assignment(sid)
                newly_detected = bool(row.get("reader_artifacts") and not assigned.get("revision_failed")
                                      and not (failure_dir / f"{sid}.return.json").exists())
                if newly_detected:
                    assigned = {}
                if assigned.get("status") == "in_flight" and (failure_dir / f"{sid}.return.json").is_file():
                    assigned = {}
                rounds = assigned.get("attempts", 0)
                if not isinstance(rounds, int) or rounds < 0:
                    rounds = 0
                legacy = read_record(failure_dir / f"{sid}.json") if not assigned and not newly_detected else {}
                if not assigned and not legacy.get("error") and not newly_detected:
                    prior_volume = read_record(failure_dir / f"{sid}.volume.json")
                    if prior_volume.get("result") == "needs_evidence":
                        legacy = {**prior_volume, "error": "先前扩稿未达到约稿"}
                unverified = (assigned.get("status") == "in_flight" or
                              (bool(rounds) and not assigned.get("revision_failed")) or
                              (legacy.get("error") and legacy.get("code") != "completion_truncated"))
                if assigned.get("revision_failed") and assigned.get("status") != "in_flight":
                    deferred.append({"ok": False, "id": sid, "error": "修回稿仍未满足约稿，须撤稿或换题",
                                     "code": "replace_story", "cause": assigned.get("last_code") or "", "evidence": _evidence_status(st),
                                     "attempts": rounds, "deferred": True, "action": "换稿并重新预算。"})
                elif unverified:
                    deferred.append({"ok": False, "id": sid, "error": "旧稿或中断的退修记录不完整，请先核查",
                                     "code": "assignment_unverified", "evidence": _evidence_status(st),
                                     "attempts": rounds, "deferred": True, "action": "核查原稿、写手和退修状态。"})
                else:
                    initial.append((st, "draft", row, rounds))
                continue
            volume = record(failure_dir / f"{sid}.volume.json", digest)
            if (volume.get("result") == "needs_evidence"
                    and (volume.get("writer_revision") != WRITER_REVISION
                         or (volume.get("code") == "completion_truncated"
                             and volume.get("writer_signature") != _writer_signature(st)))):
                volume = {}
            if (quality["body_chars"] < 18000 and sid not in quality["heavy_ids"] and not row.get("heavy_reassigned")
                    and row["target"] > row["body_chars"]):
                if not volume:
                    expansion.append((st, "volume", row, 0))
                else:
                    truncated = volume.get("code") == "completion_truncated"
                    deferred.append({"ok": False, "id": sid,
                                     "error": "扩稿接口报告输出截断" if truncated else "本证据下扩稿已尝试，仍需补料或换题",
                                     "code": volume.get("code") or "", "evidence": _evidence_status(st),
                                     "deferred": True, "action": (("核查模型允许的输出与上下文上限，调整写稿预算后再试；"
                                                                   if truncated else "") + _advice(st))})
        # Give independent untouched stories a turn before retrying one failed story.
        initial.sort(key=lambda job: job[3])
        expansion.sort(key=lambda job: job[2]["target"] - job[2]["body_chars"], reverse=True)
        return initial + expansion, deferred

    def replacements(deferred: list, quality: dict) -> list:
        candidates = [sid for sid in quality["heavy_ids"] if assignment(sid).get("attempts", 0) < 2]
        return [{"id": row["id"], "reason": row["error"],
                 "preferred_candidates": [sid for sid in candidates if sid != row["id"]],
                 "action": row["action"], "cause": row.get("cause") or ""}
                for row in deferred if row.get("code") == "replace_story"]

    if preview is not None:
        service = read_record(failure_dir / "service.json")
        if service.get("code") == "completion_truncated":
            original = stories.get(service.get("id")) or _service_story(root, stamp, service.get("id"))
            if original and service.get("writer_signature") == _writer_signature(original):
                return {"error": "写稿端点已报告输出截断，请核查输出预算。"}
        # Re-evaluate the whole issue after a targeted job. No further writer call here.
        available, deferred = jobs(preview)
        ready = [job[0]["id"] for job in available]
        return {"ready_ids": ready, "deferred_ids": [row["id"] for row in deferred]}
    packed = pack(root, stamp)
    available, deferred = jobs(packed)
    urgent = replacements(deferred, packed["quality"])
    if urgent:
        pending = list(dict.fromkeys([job[0]["id"] for job in available] + [row["id"] for row in deferred]))
        result = {"ok": False, "date": stamp, "n": 0, "items": [], "plan": plan,
                  "quality": packed["quality"], "pack": packed.get("path"),
                  "total_chars": packed["quality"]["body_chars"], "pending_ids": pending,
                  "continue": bool(available), "replacement_requests": urgent,
                  "error": "存在永久失败稿，先处理撤稿或换题", "action": urgent[0]["action"]}
        if available:
            result["next"] = (f'copy_lineup(date="{stamp}", from_materials=true' +
                              (f', ids="{ids}"' if want else '') + ')')
        return result
    service_path = failure_dir / "service.json"
    try:
        service = json.loads(service_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        service = {}
    if isinstance(service, dict) and service.get("code") == "completion_truncated":
        original = stories.get(service.get("id")) or _service_story(root, stamp, service.get("id"))
        if original and service.get("writer_signature") == _writer_signature(original):
            return {"ok": False, "date": stamp, "code": "completion_truncated", "continue": False,
                    "error": "写稿端点输出达到长度上限，暂停该共因故障下的逐稿重试",
                    "quality": packed["quality"], "pending_ids": packed["quality"]["pending_ids"],
                    "replacement_requests": replacements(deferred, packed["quality"]),
                    "action": "核查并调整写稿模型或输出预算后重试。"}
        service_path.unlink(missing_ok=True)
    done = []
    failure = None
    service_failed = False
    if available:
        st, mode, row, attempts = available[0]
        sid = st["id"]
        digest = edition.story_digest(st)
        writer_signature = _writer_signature(st)
        prior_assignment = assignment(sid)
        if prior_assignment.get("status") == "in_flight" and (failure_dir / f"{sid}.return.json").is_file():
            prior_assignment = {}
        previous_route = prior_assignment.get("route_key") or ""
        role = "analysis" if st["kind"] == "分析" else "ordinary"
        try:
            alternatives = [key for key in api.eligible_routes(role) if key != previous_route]
        except (OSError, ValueError, TypeError):
            alternatives = []
        exclude = {previous_route} if mode == "draft" and attempts and previous_route and alternatives else set()
        assignment_path = failure_dir / f"{sid}.assignment.json"
        if mode == "draft":
            _atomic_text(assignment_path, json.dumps({"attempts": attempts + 1, "route_key": previous_route,
                         "status": "in_flight"}, ensure_ascii=False))
        one = _write_copy(root, stamp, sid, st["title"], st["line"], st["kind"], st.get("source") or "",
                          minimum_chars=row["body_chars"] + 1 if mode == "volume" else 0,
                          recovery=bool(attempts) or mode == "volume", exclude_routes=exclude)
        done.append({**one, "volume_rework": mode == "volume"})
        if one.get("code") == "obsolete":
            if mode == "draft":
                if prior_assignment:
                    _atomic_text(assignment_path, json.dumps(prior_assignment, ensure_ascii=False))
                else:
                    assignment_path.unlink(missing_ok=True)
            return {"ok": False, "date": stamp, "id": sid, "code": "obsolete", "continue": False,
                    "error": one.get("error"), "failures": [one], "items": done,
                    "pending_ids": [], "replacement_requests": [],
                    "action": "重新读取当前选稿，再按最新证据继续。"}
        if not one.get("ok"):
            one.setdefault("id", sid)
            one.setdefault("action", _advice(st))
            one.setdefault("evidence", _evidence_status(st))
            service_failed = _service_failure(one) or one.get("code") in {"obsolete", "completion_truncated"}
            if one.get("code") == "completion_truncated":
                _atomic_text(service_path, json.dumps({"code": "completion_truncated", "id": sid,
                             "writer_signature": writer_signature}, ensure_ascii=False))
            if service_failed and mode == "draft":
                if prior_assignment:
                    _atomic_text(assignment_path, json.dumps(prior_assignment, ensure_ascii=False))
                else:
                    assignment_path.unlink(missing_ok=True)
            if not service_failed and mode == "draft":
                _atomic_text(failure_dir / f"{sid}.assignment.json", json.dumps({
                    "attempts": 2 if one.get("revision_failed") else 1,
                    "revision_failed": bool(one.get("revision_failed")), "route_key": one.get("route_key") or previous_route,
                    "last_error": one.get("error") or "copy failed", "last_code": one.get("code") or ""}, ensure_ascii=False))
                if one.get("revision_failed"):
                    (failure_dir / f"{sid}.return.json").unlink(missing_ok=True)
            if not service_failed:
                if mode == "volume":
                    _atomic_text(failure_dir / f"{sid}.volume.json", json.dumps({"evidence_digest": digest,
                                 "result": "needs_evidence", "code": one.get("code") or "",
                                 "writer_revision": WRITER_REVISION, "writer_signature": writer_signature}, ensure_ascii=False))
                    if one.get("revision_failed"):
                        (failure_dir / f"{sid}.return.json").unlink(missing_ok=True)
                else:
                    _atomic_text(failure_dir / f"{sid}.json", json.dumps({"evidence_digest": digest,
                                 "attempts": 2 if one.get("code") == "completion_truncated" else attempts + 1,
                                 "error": one.get("error") or "copy failed", "code": one.get("code") or "",
                                 "writer_revision": WRITER_REVISION, "writer_signature": writer_signature}, ensure_ascii=False))
            failure = one
        elif mode == "volume":
            _atomic_text(failure_dir / f"{sid}.volume.json", json.dumps({"evidence_digest": digest,
                         "result": "improved", "writer_revision": WRITER_REVISION}, ensure_ascii=False))
        else:
            if prior_assignment:
                _atomic_text(assignment_path, json.dumps(prior_assignment, ensure_ascii=False))
            else:
                assignment_path.unlink(missing_ok=True)
            (failure_dir / f"{sid}.json").unlink(missing_ok=True)
        packed = pack(root, stamp)
    quality = packed["quality"]
    # Do not automatically repeat force: it deliberately disregards prior work.
    remaining, deferred = jobs(packed)
    if force:
        remaining = []
    can_continue = bool(remaining) and not service_failed
    pending = list(dict.fromkeys([job[0]["id"] for job in remaining] + [row["id"] for row in deferred]))
    failures = ([failure] if failure else []) + [row for row in deferred if not failure or row["id"] != failure.get("id")]
    ok = not failures and not remaining and (bool(want) or quality["ok"])
    replacement_requests = replacements(deferred, quality)
    result = {"ok": ok, "date": stamp, "n": len(done), "items": done,
              "total_chars": quality["body_chars"], "pack": packed.get("path"), "plan": plan,
              "quality": quality, "pending_ids": pending, "continue": can_continue,
              "replacement_requests": replacement_requests}
    if can_continue:
        result["next"] = (f'copy_lineup(date="{stamp}", from_materials=true' +
                          (f', ids="{ids}"' if want else '') + ')')
    if failures:
        result.update(id=failures[0]["id"], error=failures[0].get("error") or "copy failed", failures=failures)
    elif not ok:
        result["error"] = "稿件待续写" if can_continue else "；".join(quality["errors"])
    if not ok:
        result["action"] = ("按 next 续写，每次最多生成一篇；不得并发调用。" if can_continue
                            else ((failure or {}).get("action") or (deferred[0].get("action") if deferred else "")
                                  or quality["action"] or "检查服务状态后再试。"))
    return result


def resume_lineup(root: Path, stamp: str, result: dict, packed: dict) -> None:
    """Report actionable issue work independently of a failed or withdrawn single assignment."""
    quality = packed["quality"]
    result.update(pending_ids=quality["pending_ids"], total_chars=quality["body_chars"])
    result.pop("next", None)
    result["continue"] = False
    queue = _copy_materials(root, stamp, preview=packed)
    if "ready_ids" not in queue:
        result["action"] = queue.get("error", "请核对选稿")
        return
    result.update(queue)
    if queue["ready_ids"]:
        sid = queue["ready_ids"][0]
        result.update({"continue": True, "next": f'copy_lineup(date="{stamp}", from_materials=true, ids="{sid}")',
                       "action": "按 next 串行处理下一篇。空缺版位另行补选，已撤稿件不再重试。"})
    elif result.get("recovery", {}).get("open_slots"):
        result["action"] = "可独立写作的稿件已处理，按空缺版位补选或重排。"
    elif quality["ok"]:
        result["action"] = "核对版位并继续排版。"
    else:
        result["action"] = quality.get("action") or "请核对待补材料和剩余篇幅。"


def copy_lineup(root: Path, stamp: str, ids: str = "", force: bool = False) -> dict:
    # A layout never grants authority to write an unselected story.
    return copy_materials(root, stamp, ids=ids, force=force)


def _paras(body: str | list[str]) -> str:
    paragraphs = body if isinstance(body, list) else re.split(r"\n\s*\n", body)
    chunks = [html.escape(p.strip()) for p in paragraphs if p.strip()]
    if not chunks:
        return ""
    first, rest = chunks[0], chunks[1:]
    bits = [f'<p class="lede">{first}</p>']
    bits.extend(f"<p>{p}</p>" for p in rest)
    return "\n".join(bits)


def render_table(table: dict) -> str:
    title = html.escape(table["caption"])
    headings = "".join(f'<th scope="col">{html.escape(name)}</th>' for name in table["columns"])
    rows = []
    for row in table["rows"]:
        label, *values = row["cells"]
        cells = "".join(f"<td>{html.escape(value)}</td>" for value in values)
        rows.append(f'<tr><th scope="row">{html.escape(label)}</th>{cells}</tr>')
    return (f'<div class="table-scroll" role="region" aria-label="{html.escape(table["caption"], quote=True)}" tabindex="0">'
            f'<table class="stat"><caption>{title}</caption><thead><tr>{headings}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def render_article(meta: dict, body: str | list[str], story: dict, lead: bool = False, figures: list | None = None) -> str:
    kind = meta.get("kind") or "普通"
    sid = html.escape(meta.get("id") or "", quote=True)
    hed_class = "xxl" if lead else KIND_HED.get(kind, "l")
    tag = "h2" if lead else "h3"
    kicker = html.escape(catalog.article_kicker(meta.get("kicker") or "", story.get("line") or meta.get("line") or ""))
    if kind == "分析" and "分析" not in kicker:
        kicker = f"{kicker} · 分析" if kicker else "分析"
    hed = html.escape(meta.get("hed") or "")
    deck = html.escape(meta.get("deck") or "")
    by = html.escape(meta.get("by") or "")
    eyebrow = f'<p class="kicker">{kicker}</p>\n' if kicker else ""
    head = f'<header class="article-heading">{eyebrow}<{tag} class="hed {hed_class}">{hed}</{tag}>\n'
    if deck:
        head += f'<p class="deck">{deck}</p>\n'
    if by:
        head += f'<p class="by">{by}</p>\n'
    head += "</header>\n"
    links = []
    for src in story["sources"]:
        url = str(src.get("url") or "")
        if not re.match(r"^https?://", url, re.I):
            continue
        name = html.escape(str(src.get("name") or "来源"))
        links.append(f'<a href="{html.escape(url, quote=True)}" rel="noopener noreferrer">{name}</a>')
    citation = '<p class="article-sources">来源：' + ' · '.join(links) + '</p>' if links else ''
    figs = "\n".join(render_figure(fig) for fig in (figures or []))
    table = render_table(story["table"]) if story.get("table") else ""
    cls = ' class="ni"' if kind == "快讯" else ''
    return f'<article{cls} data-story-id="{sid}">\n{head}{figs}{_paras(body)}\n{table}{citation}\n</article>'


def _figure_src(fig: dict) -> str:
    return (fig.get("src") or "").strip().replace("\\", "/")


def _page_label(page: dict) -> str:
    lab = (page.get("label") or "").strip()
    if lab:
        return lab
    return str(page.get("id") or "").upper()


def render_folio(page: dict, dt: date, week: str) -> str:
    pid = str(page.get("id") or "").upper()
    label = re.sub(rf"^{re.escape(pid)}(?:\s+|[·｜|]\s*)", "", _page_label(page), count=1, flags=re.I)
    date_s = f"{dt.year} 年 {dt.month} 月 {dt.day} 日　星期{week}"
    return (
        f'<header class="folio">'
        f"<span>{html.escape(date_s)}</span>"
        f'<strong class="section-name">{html.escape(label)}</strong>'
        f"<span>{html.escape(pid)}</span>"
        f"</header>"
    )


def render_foot(page: dict, dt: date) -> str:
    pid = str(page.get("id") or "").upper()
    return (
        f'<footer class="foot">'
        f"<span>星期时报 · {dt.year} 年 {dt.month} 月 {dt.day} 日</span>"
        f"<span>{html.escape(pid)}</span>"
        f"</footer>"
    )


def render_mast(dt: date, week: str) -> str:
    return (
        '<header class="mast">\n'
        '<div class="pre"><span>All the News That’s Fit to Print</span><span>星期时报</span></div>\n'
        "<hr />\n<div class=\"en\">The Monday Times</div>\n<h1>星期时报</h1>\n"
        '<hr class="dbl" />\n'
        f'<div class="date"><span>{dt.year} 年 {dt.month} 月 {dt.day} 日　星期{week}</span></div>\n'
        "<hr />\n</header>"
    )


def render_figure(fig: dict) -> str:
    cls = fig.get("class") or "wrap"
    if cls not in {"wrap", "poster", "wide"}:
        cls = "wrap"
    src = html.escape(_figure_src(fig))
    cap = html.escape(fig.get("cap") or "")
    alt = html.escape(fig.get("alt") or "")
    fid = html.escape(str(fig.get("id") or ""), quote=True)
    kind = html.escape(str(fig.get("kind") or ""), quote=True)
    origin = html.escape(str(fig.get("origin") or ""), quote=True)
    source = html.escape(str(fig.get("source_url") or ""), quote=True)
    source_attr = f' data-image-source="{source}"' if source else ""
    source_link = f' <a href="{source}" rel="noopener noreferrer">图片来源</a>' if source else ""
    return (
        f'<figure class="article-figure {cls}" data-figure-id="{fid}" data-image-kind="{kind}" data-image-origin="{origin}"{source_attr}>\n'
        f'<img src="{src}" alt="{alt}" />\n'
        f"<figcaption>{cap}{source_link}</figcaption>\n"
        "</figure>"
    )


def compose(root: Path, stamp: str, lineup: dict | None = None) -> dict:
    import print_copy
    try:
        stories = edition.load_evidence(root, stamp)
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    packed = pack(root, stamp)
    by_id = {it["id"]: it for it in packed["items"]}
    blocked = [row for row in packed.get("quality", {}).get("items", []) if row.get("reader_artifacts")]
    if blocked:
        return {"ok": False, "error": "稿件含内部标签或未渲染标记，先退修再排版",
                "errors": [f"{row['id']}：" + "；".join(row["errors"]) for row in blocked],
                "ids": [row["id"] for row in blocked]}
    if not by_id:
        return {"ok": False, "error": "没有稿件，先 desk.py copy"}
    plan_path = root / "desk" / "版式" / f"{stamp}.json"
    if lineup is None:
        if not plan_path.is_file():
            return {
                "ok": False,
                "error": "没有版式 json，主编或 makeup 先定槽",
                "path": str(plan_path.relative_to(root)).replace("\\", "/"),
            }
        lineup = json.loads(plan_path.read_text(encoding="utf-8"))
    pages = (lineup or {}).get("pages") or []
    if not pages:
        return {"ok": False, "error": "版式缺少 pages，禁止机械排版"}
    try:
        lead_id = pages[0].get("lead") if pages and pages[0].get("id") == "a1" else ""
        if not lead_id or lead_id not in stories:
            return {"ok": False, "error": "头版缺少已选头条"}
        edition.check_headline(stories[lead_id])
        used = [aid for page in pages for aid in [page.get("lead"), *(page.get("articles") or []), *(page.get("shorts") or [])] if aid]
        if len(used) != len(set(used)):
            return {"ok": False, "error": "同一稿件不能重复上版"}
        records = {}
        placements = {aid: page["id"] for page in pages
                      for aid in (page.get("lead"), *page.get("articles", []), *page.get("shorts", [])) if aid}
        images = {aid: [] for aid in used}
        for fig in lineup.get("figures") or []:
            aid = fig.get("article") or fig.get("article_id")
            if aid not in images or (fig.get("page") and fig["page"] != placements[aid]):
                return {"ok": False, "error": "图位与当前排版稿归属不符", "figure_id": fig.get("id")}
            images[aid].append(fig)
        for aid in used:
            if aid not in stories or aid not in by_id:
                return {"ok": False, "error": f"稿件未选或不存在: {aid}"}
            records[aid] = print_copy.read(root, stamp, aid, stories[aid], figures=images[aid])
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    folder = root / "desk" / "稿件" / stamp
    dt = date.fromisoformat(stamp)
    week = "一二三四五六日"[dt.weekday()]
    suffix = lineup.get("title_suffix") or records[lead_id]["meta"]["hed"]
    issue_stylesheet = Path("desk", "版式", f"{stamp}.css")
    stylesheet = issue_stylesheet.as_posix() if (root / issue_stylesheet).is_file() else "css/site.css"
    nav = "".join(f'<a href="#{p["id"]}">{html.escape(_page_label(p))}</a>' for p in pages)
    chunks = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '<meta charset="UTF-8" />',
        '<meta name="viewport" content="width=device-width, initial-scale=1" />',
        f"<title>星期时报 · {dt.year} 年 {dt.month} 月 {dt.day} 日 · {html.escape(suffix)}</title>",
        '<link rel="preconnect" href="https://fonts.googleapis.com" />',
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />',
        f'<link rel="stylesheet" href="{stylesheet}" />',
        '<link rel="stylesheet" href="css/front-page.css" />',
        *(['<link rel="stylesheet" href="css/page-spacing.css" />']
          if any(p.get("spacing") == "compact" for p in pages) else []),
        '<link rel="stylesheet" href="css/paper-frame.css" />',
        "</head>",
        "<body>",
        f'<nav class="nav">\n{nav}\n</nav>',
    ]
    for i, page in enumerate(pages):
        flow = page.get("flow") or ""
        flow_cls = f' class="flow {flow}"'.replace("flow  ", "flow ") if flow else ' class="flow"'
        inner = []
        if str(page.get("id") or "") == "a1":
            inner.append(render_mast(dt, week))
        else:
            inner.append(render_folio(page, dt, week))
        lead_id = page.get("lead") or ""
        arts = list(page.get("articles") or [])
        shorts = list(page.get("shorts") or [])
        def render_record(aid):
            record = records[aid]
            return render_article(record["meta"], record["paragraphs"], record,
                                  lead=aid == lead_id, figures=record["figures"])
        html_arts = [render_record(aid)
                     for aid in [lead_id, *arts] if aid]
        inner.append(f"<div{flow_cls}>\n" + "\n\n".join(html_arts) + "\n</div>")
        if shorts:
            html_short = [render_record(aid) for aid in shorts]
            if html_short:
                band_n = min(3, len(html_short))
                inner.append(f'<div class="flow band n{band_n}">\n' + "\n\n".join(html_short) + "\n</div>")
        inner.append(render_foot(page, dt))
        spacing = ' data-spacing="compact"' if page.get("spacing") == "compact" else ""
        chunks.append('<div class="paper-frame">' + f'<section class="page" id="{page["id"]}"{spacing}>\n'
                      + "\n".join(inner) + "\n</section></div>")
    chunks.append("</body></html>")
    out_html = root / f"{stamp}.html"
    out_html.write_text("\n".join(chunks) + "\n", encoding="utf-8")
    (folder / "目录.json").write_text(json.dumps(packed, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "ok": True,
        "html": str(out_html.name),
        "pages": [
            {
                "id": p["id"],
                "n": len(([p.get("lead")] if p.get("lead") else []) + (p.get("articles") or [])),
                "n_shorts": len(p.get("shorts") or []),
            }
            for p in pages
        ],
        "n_copy": packed["n"],
        "total_chars": packed["total_chars"],
        "figures": [fig["id"] for record in records.values() for fig in record["figures"]],
        "figures_skip": [],
        "catalog": str((folder / "目录.json").relative_to(root)).replace("\\", "/"),
    }
