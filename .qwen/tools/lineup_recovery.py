"""Persist withdrawn stories and explicitly supplied reserves in the evidence file.

No network access, content fabrication, or review signatures are performed here.
The short assignment lock protects a single atomic change of the selected lineup.
"""
from __future__ import annotations

import copy
import difflib
import json
import os
import re
import unicodedata
from urllib.parse import urlsplit
from datetime import date, timedelta
from pathlib import Path

import catalog
import copywrite
import edition


def _normalized(value: object) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def _source_keys(story: dict) -> set[tuple[str, str, str]]:
    result = set()
    for source in story.get("sources", []):
        parts = urlsplit(source.get("url", ""))
        result.add(((parts.hostname or "").lower().removeprefix("www."), parts.path.rstrip("/"), parts.query))
    return result


def _reference_keys(story: dict) -> set[tuple[str, str, str]]:
    """Resolve references through source IDs so renamed IDs cannot hide a match."""
    sources = {source.get("id"): catalog.canonical_url(source.get("url") or "")
               for source in story.get("sources", []) if isinstance(source, dict)}
    keys = set()
    for fact in story.get("facts", []):
        if not isinstance(fact, dict):
            continue
        for ref in fact.get("refs", []):
            if not isinstance(ref, dict):
                continue
            url = sources.get(ref.get("source"), "")
            locator = _normalized(ref.get("locator"))
            excerpt = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(ref.get("excerpt") or "")).casefold()).strip()
            if url and locator and excerpt:
                keys.add((url, locator, excerpt))
    return keys


def _reference_matches(left: set, right: set) -> tuple[list, list]:
    """Match quotations only within the same original URL, once per citation."""
    candidates = []
    for url, locator, excerpt in left:
        for other_url, other_locator, other_excerpt in right:
            if url != other_url:
                continue
            shorter = min(len(excerpt), len(other_excerpt))
            ratio = difflib.SequenceMatcher(None, excerpt, other_excerpt, autojunk=False).ratio()
            numeric_a = set(re.findall(r"\d+(?:\.\d+)?", excerpt))
            numeric_b = set(re.findall(r"\d+(?:\.\d+)?", other_excerpt))
            numbers = {n for n in numeric_a & numeric_b if len(n.replace(".", "")) >= 2
                       and not (n.isdigit() and len(n) == 4 and 1900 <= int(n) <= 2100)}
            distinct_magnitude = any("." in n or (n.isdigit() and int(n) >= 100) for n in numbers)
            exact_or_overlap = shorter >= 16 and (excerpt in other_excerpt or other_excerpt in excerpt or ratio >= .8)
            numeric = len(numbers) >= 2 and distinct_magnitude
            if exact_or_overlap or numeric:
                candidates.append((exact_or_overlap, ratio, len(numbers),
                                   (url, locator, excerpt), (other_url, other_locator, other_excerpt), numbers))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    used_left, used_right, matched, numbered = set(), set(), [], []
    for overlap, _, _, a, b, numbers in candidates:
        if a in used_left or b in used_right:
            continue
        used_left.add(a); used_right.add(b)
        matched.append((a, b))
        if len(numbers) >= 2 and any("." in n or (n.isdigit() and int(n) >= 100) for n in numbers):
            numbered.append((a, b, numbers))
    return matched, numbered


def duplicates_withdrawn(story: dict, state: dict) -> str:
    """Identify near-date resubmissions using source URLs and cited evidence.

    Preserve the historical exact rule. For reworded citations require either
    three matches across two locations covering half of each story, or, for a
    short news item versus a longer analysis, two specific numeric comparisons
    from different originals covering half of the shorter item's citations.
    Common source domains, names and model titles alone never satisfy this rule.
    """
    title = _normalized(story.get("title"))
    sources = _source_keys(story)
    facts = {_normalized(fact.get("text")) for fact in story.get("facts", [])}
    references = _reference_keys(story)
    try:
        day = date.fromisoformat(story.get("event_date") or "")
    except (TypeError, ValueError):
        day = None
    for sid, saved in {**state.get("withdrawn", {}), **state.get("declined_reserves", {})}.items():
        old = saved.get("story", {})
        old_sources = _source_keys(old)
        old_facts = {_normalized(fact.get("text")) for fact in old.get("facts", [])}
        if old.get("event_date") == story.get("event_date"):
            if ((title == _normalized(old.get("title")) and (bool(sources & old_sources) or facts == old_facts))
                    or (sources == old_sources and facts == old_facts)):
                return sid
        try:
            old_day = date.fromisoformat(old.get("event_date") or "")
        except (TypeError, ValueError):
            continue
        if day is None or abs((day - old_day).days) > 2:
            continue
        old_references = _reference_keys(old)
        matched, numbered = _reference_matches(references, old_references)
        locations = {(a[0], a[1]) for a, _ in matched}
        if (len(matched) >= 3 and len(locations) >= 2 and len(matched) * 2 >= len(references)
                and len(matched) * 2 >= len(old_references)):
            return sid
        if (len(numbered) >= 2 and len({a[0] for a, _, _ in numbered}) >= 2
                and len(numbered) * 2 >= min(len(references), len(old_references))):
            return sid
    return ""


def _duplicates_active(story: dict, document: dict) -> str:
    selected = {row["id"]: {"story": row} for row in document.get("stories", [])
                if isinstance(row, dict) and row.get("id") != story.get("id")}
    return duplicates_withdrawn(story, {"withdrawn": selected})


def _draft_path(root: Path, stamp: str, sid: str) -> Path:
    path = root / "desk" / "稿件" / stamp / f"{sid}.md"
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"备稿路径超出项目：{sid}")
    return path


def _draft_check(story: dict, text: str) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{story['id']} 备稿为空")
    meta, body = copywrite.parse_front(text.lstrip("\ufeff"))
    if (meta.get("id") != story["id"] or meta.get("kind") != story["kind"]
            or meta.get("line") != story["line"]
            or meta.get("evidence_digest") != edition.story_digest(story)):
        raise ValueError(f"{story['id']} 备稿与稿件 ID、体裁、采访线或证据摘要不一致")
    public = " ".join([body, *(meta.get(key, "") for key in ("kicker", "hed", "deck", "by"))])
    if (not meta.get("hed") or not body.strip() or edition.INTERNAL.search(public)
            or copywrite.COT_RE.search(public) or copywrite.STYLE_RE.search(public)):
        raise ValueError(f"{story['id']} 备稿缺少标题或含内部文字、写作过程、套话")
    if story["kind"] in {"分析", "深挖"} and len([p for p in re.split(r"\n\s*\n", body) if p.strip()]) < 3:
        raise ValueError(f"{story['id']} 长稿须至少三段")
    quality = copywrite._body_quality(story, body)
    if quality["body_chars"] > 2800:
        raise ValueError(f"{story['id']} 备稿正文超过单版上限")
    if not quality["ok"] and story["kind"] == "分析":
        # A short analysis can retain its unchanged evidence/draft only if a
        # different actual long article fulfils the issue-wide heavy role.
        fallback = copywrite._body_quality(story, body, target=350)
        public = " ".join([body, *(meta.get(key, "") for key in ("kicker", "hed", "deck", "by"))])
        if (fallback["body_chars"] >= 350 and len([p for p in re.split(r"\n\s*\n", body) if p.strip()]) >= 3
                and meta.get("hed") and not edition.INTERNAL.search(public)
                and not copywrite.COT_RE.search(public) and not copywrite.STYLE_RE.search(public)):
            quality = {**fallback, "short_analysis": True}
    if not quality["ok"]:
        raise ValueError(f"{story['id']} 备稿正文未达标：" + "；".join(quality["errors"]))
    return quality


def _reserve_record(root: Path, stamp: str, story: object, draft: object = None) -> dict:
    if not isinstance(story, dict):
        raise ValueError("备选必须提供完整单篇证据记录")
    end = edition.issue_date(stamp)
    sid = edition._check_story(story, end - timedelta(days=7), end)
    if draft is None:
        path = _draft_path(root, stamp, sid)
        if path.is_file():
            # A colliding unrelated file must not be replaced or treated as a usable draft.
            candidate = path.read_text(encoding="utf-8-sig")
            try:
                _draft_check(story, candidate)
            except ValueError as exc:
                raise ValueError(f"备选 {sid} 的现有稿件不合格或与证据不符，请保留原稿并使用新 ID") from exc
            draft = candidate
    quality = _draft_check(story, draft) if draft is not None else None
    return {"story": copy.deepcopy(story), "draft": draft,
            "draft_quality": quality, "review_status": "待独立核稿"}


def parse_reserves(root: Path, stamp: str, rows: object, active: set[str]) -> dict:
    if not isinstance(rows, list):
        raise ValueError("reserves 须为备选数组")
    out = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"story", "draft"}:
            raise ValueError("每个备选只接受 story 和可选 draft")
        record = _reserve_record(root, stamp, row.get("story"), row.get("draft"))
        sid = record["story"]["id"]
        if sid in out or sid in active:
            raise ValueError(f"备选 ID 重复或已入选：{sid}")
        out[sid] = record
    return out


def _slot_advice(requires_draft: bool) -> str:
    return (("备选写成合格稿后接替，可用 write_reserve 交写稿工位处理。" if requires_draft else
             "优先已有成稿，也可提交有原件的备选另行约稿。") +
            "须有本期可定位原件和事实引用，可跨线重排。重稿按内页正文 2200–2800 字验收。"
            "接替后重排并重新核稿、核图和终审，不得重新使用已撤稿件。")


def _slot(root: Path, stamp: str, story: dict, reason: str, stories: dict, state: dict) -> dict:
    sid = story["id"]
    headline = False
    layout = root / "desk" / "版式" / f"{stamp}.json"
    if layout.is_file():
        try:
            pages = json.loads(layout.read_text(encoding="utf-8-sig")).get("pages", [])
            headline = bool(pages and pages[0].get("id") == "a1" and pages[0].get("lead") == sid)
        except (ValueError, TypeError, AttributeError):
            pass
    predecessor = next(((old_id, saved) for old_id, saved in state["withdrawn"].items()
                        if saved.get("replacement_id") == sid), None)
    origin = predecessor[1].get("slot_origin", predecessor[0]) if predecessor else sid
    requires_draft = predecessor is not None
    end = edition.issue_date(stamp)
    return {"withdrawn_id": sid, "slot_origin": origin, "line": story["line"], "kind": story["kind"],
            "window_start": (end - timedelta(days=7)).isoformat(), "window_end_exclusive": stamp,
            "requires_heavy": False, "requires_draft": requires_draft, "headline": headline, "reason": reason,
            "next": _slot_advice(requires_draft)}


def _balance_heavy(root: Path, stamp: str, document: dict, state: dict) -> bool:
    """Assign at most one issue-wide long-form obligation to open slots.

    A finished qualifying long article, or an active long-form assignment that
    targets a full inner page, already owns that obligation. Neither is
    a publication approval: normal quality/review still require a real draft.
    """
    slots = state["open_slots"]
    if not slots:
        return False
    covered = False
    for story in document.get("stories", []):
        if story.get("kind") not in {"分析", "深挖"}:
            continue
        path = _draft_path(root, stamp, story["id"])
        if path.is_file():
            try:
                quality = _draft_check(story, path.read_text(encoding="utf-8-sig"))
                if catalog.fits_inner_page(quality["body_chars"]):
                    covered = True
                    break
                # A completed short draft cannot satisfy a prospective target.
                continue
            except (OSError, UnicodeError, ValueError):
                pass
        if copywrite._target(story) >= catalog.INNER_MIN:
            covered = True
            break
    eligible = [slot for slot in slots if slot.get("kind") == "分析"
                or (slot.get("kind") in {"普通", "深挖"} and not slot.get("headline"))]
    chosen = None if covered or not eligible else min(
        enumerate(eligible), key=lambda pair: (pair[1].get("kind") != "分析", pair[0]))[1]
    changed = False
    for slot in slots:
        required = slot is chosen
        if slot.get("requires_heavy") is not required:
            slot["requires_heavy"] = required
            changed = True
    return changed


def _eligible(slot: dict, record: dict) -> bool:
    story = record["story"]
    if slot.get("requires_draft") and record.get("draft") is None:
        return False
    old_kind, kind = slot["kind"], story["kind"]
    if old_kind == "分析" and kind != "分析":
        return False
    if old_kind != "分析" and kind == "分析":
        return False
    if old_kind in {"快讯", "评论"} and kind != old_kind:
        return False
    if old_kind in {"普通", "深挖"} and kind not in {"普通", "深挖"}:
        return False
    if slot.get("requires_heavy"):
        if kind not in {"分析", "深挖"}:
            return False
        quality = record.get("draft_quality")
        if quality is not None and not catalog.fits_inner_page(quality.get("body_chars", 0)):
            return False
        if quality is None and copywrite._target(story) < catalog.INNER_MIN:
            return False
    if slot.get("headline"):
        if kind not in {"普通", "深挖"}:
            return False
        try:
            edition.check_headline(story)
        except ValueError:
            return False
        quality = record.get("draft_quality")
        if quality is not None and not 800 <= quality["body_chars"] <= 1200:
            return False
    return True


def _materialize_draft(root: Path, stamp: str, record: dict, created: list[tuple[Path, bytes]]) -> None:
    text = record.get("draft")
    if text is None:
        if _draft_path(root, stamp, record["story"]["id"]).exists():
            raise ValueError(f"备选 {record['story']['id']} 的稿件路径已被占用，请核对后重新提交")
        return
    story = record["story"]
    _draft_check(story, text)
    data = text.encode("utf-8")
    path = _draft_path(root, stamp, story["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        # Ignore a BOM only for the content comparison; never overwrite an existing file.
        if path.read_text(encoding="utf-8-sig") != text.lstrip("\ufeff"):
            raise ValueError(f"备稿 {story['id']} 与现有稿件冲突，请使用新 ID 或核对原稿")
        return
    try:
        with path.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        if path.is_file() and data.startswith(path.read_bytes()):
            path.unlink()
        raise
    created.append((path, data))


def _heavy_handoff(slot: dict, record: dict, slots: list[dict]) -> dict | None:
    """Allow a finished short analysis only if another inner slot can own the heavy."""
    quality = record.get("draft_quality") or {}
    if (slot.get("kind") != "分析" or not slot.get("requires_heavy")
            or record.get("story", {}).get("kind") != "分析" or record.get("draft") is None
            or quality.get("body_chars", 0) >= catalog.INNER_MIN or not _eligible({**slot, "requires_heavy": False}, record)):
        return None
    return next((other for other in slots if other is not slot and not other.get("headline")
                 and other.get("kind") in {"普通", "深挖"}), None)


def _fill(root: Path, stamp: str, document: dict, state: dict, created: list) -> list[dict]:
    replacements = []
    active = {story["id"] for story in document["stories"]}
    for slot in list(state["open_slots"]):
        choices = []
        for sid, record in state["reserves"].items():
            if (sid in active or sid in state["withdrawn"] or duplicates_withdrawn(record["story"], state)
                    or _duplicates_active(record["story"], document)):
                continue
            handoff = _heavy_handoff(slot, record, state["open_slots"])
            if not _eligible(slot, record) and handoff is None:
                continue
            story = record["story"]
            choices.append((record.get("draft") is None, story["line"] != slot["line"],
                            story["kind"] != slot["kind"], sid, record, handoff))
        for _, _, _, sid, record, handoff in sorted(choices, key=lambda row: row[:4]):
            try:
                _materialize_draft(root, stamp, record, created)
            except (OSError, ValueError):
                continue
            document["stories"].append(copy.deepcopy(record["story"]))
            active.add(sid)
            state["open_slots"].remove(slot)
            if handoff is not None:
                handoff["requires_heavy"] = True
            state["withdrawn"][slot["withdrawn_id"]]["replacement_id"] = sid
            if record.get("previous_length_rejection"):
                state["withdrawn"][slot["withdrawn_id"]]["previous_length_rejection"] = record["previous_length_rejection"]
            del state["reserves"][sid]
            replacements.append({"withdrawn_id": slot["withdrawn_id"], "replacement_id": sid,
                                 "line": record["story"]["line"], "kind": record["story"]["kind"],
                                 "draft_ready": record.get("draft") is not None})
            _balance_heavy(root, stamp, document, state)
            break
    return replacements


def _close_surplus(root: Path, stamp: str, document: dict, state: dict) -> list[str]:
    """Drop empty slots only when the remaining actual issue meets independent hard floors."""
    if not state["open_slots"]:
        return []
    try:
        stories = edition._validate_evidence(stamp, document)
    except ValueError:
        return []
    quality_report = copywrite.edition_quality_readonly(root, stamp, stories)
    if not quality_report.get("ok") or not quality_report.get("heavy_ids"):
        return []
    total, heavy, headline = 0, False, False
    for sid, story in stories.items():
        path = _draft_path(root, stamp, sid)
        if not path.is_file():
            return []
        try:
            quality = _draft_check(story, path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            return []
        total += quality["body_chars"]
        heavy = heavy or (story["kind"] in {"深挖", "分析"} and catalog.fits_inner_page(quality["body_chars"]))
        if story["kind"] in {"普通", "深挖"} and 800 <= quality["body_chars"] <= 1200:
            try:
                edition.check_headline(story)
                headline = True
            except ValueError:
                pass
    if total < 18000 or not heavy or not headline or len(stories) > 20:
        return []
    import page_work
    packed = {"quality": quality_report, "items": copywrite._packed_items(root, stamp, stories)}
    if not page_work.plan(root, stamp, packed, stories=stories)["ok"]:
        return []
    closed = [slot["withdrawn_id"] for slot in state["open_slots"]]
    for sid in closed:
        state["withdrawn"][sid]["resolution"] = "裁掉版位；待重新分版并复验整期"
    state["open_slots"].clear()
    return closed


def _commit(root: Path, stamp: str, document: dict, state: dict, created: list) -> None:
    document["recovery"] = state
    try:
        edition._validate_evidence(stamp, document, allow_open=bool(state["open_slots"]))
        edition._write_evidence_document(root, stamp, document)
    except BaseException:
        for path, data in reversed(created):
            if path.is_file() and path.read_bytes() == data:
                path.unlink()
        raise


def legacy_length_only(record: dict) -> bool:
    """Only the retired Han-count check qualifies for reassignment under new rules."""
    return (record.get("story", {}).get("kind") in {"分析", "深挖"}
            and bool(re.fullmatch(r"重稿正文 [0-9]+ 个汉字，不足 2500 个汉字", record.get("reason") or "")))


def reopen_length_reserve(root: Path, stamp: str, sid: str) -> None:
    """Called under both locks when the editor requests this specific reserve."""
    document = edition._read_evidence_document(root, stamp)
    state = edition._recovery_state(document)
    old = state["declined_reserves"].get(sid)
    if not old or not legacy_length_only(old) or not state["open_slots"]:
        return
    story = old["story"]
    if sid in state["withdrawn"] or sid in state["reserves"] or _draft_path(root, stamp, sid).exists():
        return
    if any(item["id"] == sid for item in document["stories"]) or _duplicates_active(story, document):
        return
    del state["declined_reserves"][sid]
    if duplicates_withdrawn(story, state) or not any(
            _eligible({**slot, "requires_draft": False}, {"story": story}) for slot in state["open_slots"]):
        return
    import source_archive
    source_archive.require_collected_sources(root, stamp, [story])
    record = _reserve_record(root, stamp, story)
    record["previous_length_rejection"] = old["reason"]
    state["reserves"][sid] = record
    _commit(root, stamp, document, state, [])


def _result(stamp: str, state: dict, replacements: list, *, changed: bool, withdrawn_id: str = "", closed: list | None = None,
            document: dict | None = None) -> dict:
    first = replacements[0] if replacements else {}
    duplicates = {sid: duplicates_withdrawn(item["story"], state) or _duplicates_active(item["story"], document or {})
                  for sid, item in state["reserves"].items()}
    return {"ok": True, "date": stamp, "changed": changed, "withdrawn_id": withdrawn_id or first.get("withdrawn_id", ""),
            "replacement_id": first.get("replacement_id", ""), "replacements": replacements,
            "closed_without_replacement": closed or [], "layout_stale": changed or bool(state["open_slots"]), "open_slots": [
                {**copy.deepcopy(slot), "next": _slot_advice(slot.get("requires_draft", False))}
                for slot in state["open_slots"]],
            "reserve_ids": sorted(state["reserves"]),
            "declined_reserves": {sid: {"id": sid, "title": record.get("story", {}).get("title", ""),
                                          "line": record.get("story", {}).get("line", ""),
                                          "kind": record.get("story", {}).get("kind", ""),
                                          "reason": record.get("reason", ""),
                                          "can_reassign_under_page_rule": legacy_length_only(record)}
                                  for sid, record in sorted(state.get("declined_reserves", {}).items())},
            "reserve_details": [{"id": sid, "title": item["story"]["title"],
                                 "line": item["story"]["line"], "kind": item["story"]["kind"],
                                 "draft_ready": item.get("draft") is not None,
                                 "duplicate_of": duplicates[sid],
                                 "compatible_slots": [slot["withdrawn_id"] for slot in state["open_slots"]
                                                      if not duplicates[sid] and _eligible(slot, item)],
                                 "needs_copy_for": [slot["withdrawn_id"] for slot in state["open_slots"]
                                                    if slot.get("requires_draft") and item.get("draft") is None
                                                    and not duplicates[sid]
                                                    and (_eligible(slot, {**item, "draft": "待生成合格稿"})
                                                         or _heavy_handoff(slot, {**item, "draft": "待生成合格稿",
                                                                                  "draft_quality": {"han": 0}}, state["open_slots"]) is not None)]}
                                for sid, item in sorted(state["reserves"].items())],
            "next": (("备选可交 write_reserve 成稿后接替，或待其余稿满足整期条件后裁位。"
                       if any(slot.get("requires_draft") for slot in state["open_slots"]) else
                       "提交有原件的备选 reserve；保留其他稿件继续写作。") if state["open_slots"] else
                     "重新预算、排版、生成候选并进行独立核稿、核图和终审。" if changed else "继续现有编辑流程。")}


def withdraw(root: Path, stamp: str, story_id: str, reason: str, *, expected_digest: str | None = None,
             precondition=None, provenance: dict | None = None) -> dict:
    root = Path(root).resolve()
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("撤稿须说明具体原因")
    with edition.assignment_lock(root, stamp):
        document = edition._read_evidence_document(root, stamp)
        state = edition._recovery_state(document)
        stories = edition._validate_evidence(stamp, document, allow_open=bool(state["open_slots"]))
        if expected_digest is not None:
            current = stories.get(story_id)
            if current is None or edition.story_digest(current) != expected_digest:
                raise ValueError("撤稿请求已过期：稿件不在当前阵容或证据摘要已改变")
            if precondition is not None:
                precondition(document, current)
        if story_id in state["withdrawn"]:
            if _balance_heavy(root, stamp, document, state):
                _commit(root, stamp, document, state, [])
            previous = state["withdrawn"][story_id].get("replacement_id", "")
            replacements = ([{"withdrawn_id": story_id, "replacement_id": previous}] if previous else [])
            result = _result(stamp, state, replacements, changed=False, withdrawn_id=story_id, document=document)
            result["layout_stale"] = status(root, stamp)["layout_stale"]
            return result
        story = stories.get(story_id)
        if story is None:
            raise ValueError(f"稿件 {story_id} 不在当前入选稿中")
        reason = reason.strip()
        slot = _slot(root, stamp, story, reason, stories, state)
        path = _draft_path(root, stamp, story_id)
        draft = path.read_text(encoding="utf-8-sig") if path.is_file() else None
        state["withdrawn"][story_id] = {"story": copy.deepcopy(story), "draft": draft, "reason": reason,
                                         "slot_origin": slot["slot_origin"]}
        if provenance is not None:
            state["withdrawn"][story_id]["withdrawal_evidence"] = copy.deepcopy(provenance)
        document["stories"] = [s for s in document["stories"] if s["id"] != story_id]
        state["open_slots"].append(slot)
        _balance_heavy(root, stamp, document, state)
        created = []
        try:
            replacements = _fill(root, stamp, document, state, created)
            closed = _close_surplus(root, stamp, document, state)
            _commit(root, stamp, document, state, created)
        except BaseException:
            for path, data in reversed(created):
                if path.is_file() and path.read_bytes() == data:
                    path.unlink()
            raise
        return _result(stamp, state, replacements, changed=True, withdrawn_id=story_id, closed=closed, document=document)


def reserve(root: Path, stamp: str, story: dict, draft: str | None = None) -> dict:
    root = Path(root).resolve()
    record = _reserve_record(root, stamp, story, draft)
    sid = record["story"]["id"]
    with edition.assignment_lock(root, stamp):
        document = edition._read_evidence_document(root, stamp)
        state = edition._recovery_state(document)
        rebalanced = _balance_heavy(root, stamp, document, state)
        active = {s["id"] for s in document.get("stories", [])}
        if sid in state["withdrawn"] or sid in state["declined_reserves"]:
            raise ValueError(f"备选 {sid} 已撤稿或退回，不得重新作为备选")
        if sid in active:
            previous = next((old for old, saved in state["withdrawn"].items()
                             if saved.get("replacement_id") == sid), "")
            existing = next(s for s in document["stories"] if s["id"] == sid)
            if previous and existing == record["story"]:
                if record.get("draft") is not None:
                    path = _draft_path(root, stamp, sid)
                    if not path.is_file() or path.read_text(encoding="utf-8-sig") != record["draft"].lstrip("\ufeff"):
                        raise ValueError(f"备选 {sid} 已接替但稿件不同，请按正常写稿流程处理")
                if rebalanced:
                    _commit(root, stamp, document, state, [])
                result = _result(stamp, state, [{"withdrawn_id": previous, "replacement_id": sid}], changed=False, document=document)
                result["layout_stale"] = status(root, stamp)["layout_stale"]
                return result
            raise ValueError(f"备选 {sid} 已入选，不得重复提交")
        duplicate_active = _duplicates_active(record["story"], document)
        if duplicate_active:
            raise ValueError(f"备选 {sid} 与已入选稿 {duplicate_active} 使用同一事件及证据，不得重复入选")
        retired = duplicates_withdrawn(record["story"], state)
        if retired:
            raise ValueError(f"备选 {sid} 与已撤稿 {retired} 为同一事件及证据，不得换 ID 重新入选")
        previous_record = state["reserves"].get(sid)
        if previous_record is None or previous_record["story"] != record["story"]:
            import source_archive
            source_archive.require_collected_sources(root, stamp, [record["story"]])
        if previous_record is not None and previous_record != record:
            previous = previous_record
            if previous.get("previous_length_rejection"):
                record["previous_length_rejection"] = previous["previous_length_rejection"]
            changed_fields = {k for k in previous["story"].keys() | record["story"].keys()
                              if previous["story"].get(k) != record["story"].get(k)}
            if previous.get("draft") is not None or changed_fields - {"target_chars"}:
                raise ValueError(f"备选 {sid} 已有不同记录，请保留原件并使用新的 ID")
        state["reserves"][sid] = record
        created = []
        try:
            replacements = _fill(root, stamp, document, state, created)
            closed = _close_surplus(root, stamp, document, state)
            if rebalanced or previous_record != record or replacements or closed:
                _commit(root, stamp, document, state, created)
        except BaseException:
            for path, data in reversed(created):
                if path.is_file() and path.read_bytes() == data:
                    path.unlink()
            raise
        return _result(stamp, state, replacements, changed=bool(replacements or closed), closed=closed, document=document)


def _exhausted(root: Path, stamp: str, sid: str) -> tuple[bool, str]:
    path = root / "desk" / "稿件" / stamp / ".copy-failures" / f"{sid}.assignment.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, ""
    if not isinstance(state, dict) or state.get("status") == "in_flight":
        return False, ""
    attempts = state.get("attempts")
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 2:
        return False, ""
    if state.get("last_code") == "reassignment_denied" and not state.get("fallback_receipt"):
        return False, ""
    return True, str(state.get("last_error") or "备选写手与改派均未达标")


def decline_exhausted(root: Path, stamp: str, sid: str | None = None) -> list[str]:
    """Retire only unpromoted exhausted reserves while both writer and lineup are locked."""
    root = Path(root).resolve()
    declined = []
    with copywrite._copy_lock(root, stamp) as acquired:
        if not acquired:
            return declined
        with edition.assignment_lock(root, stamp):
            document = edition._read_evidence_document(root, stamp)
            state = edition._recovery_state(document)
            active = {story["id"] for story in document.get("stories", [])}
            for candidate, record in list(state["reserves"].items()):
                if sid is not None and candidate != sid:
                    continue
                if candidate in active or record.get("draft") is not None:
                    continue
                exhausted, reason = _exhausted(root, stamp, candidate)
                if not exhausted:
                    continue
                state["declined_reserves"][candidate] = {"story": copy.deepcopy(record["story"]), "reason": reason}
                if record.get("previous_length_rejection"):
                    state["declined_reserves"][candidate]["previous_length_rejection"] = record["previous_length_rejection"]
                del state["reserves"][candidate]
                declined.append(candidate)
            if declined:
                _commit(root, stamp, document, state, [])
    return declined


def reconcile(root: Path, stamp: str) -> dict:
    """Retry saved reserves and retire unnecessary slots without regenerating content."""
    root = Path(root).resolve()
    decline_exhausted(root, stamp)
    with edition.assignment_lock(root, stamp):
        document = edition._read_evidence_document(root, stamp)
        state = edition._recovery_state(document)
        rebalanced = _balance_heavy(root, stamp, document, state)
        retired_duplicates = []
        for sid, record in list(state["reserves"].items()):
            duplicate = duplicates_withdrawn(record["story"], state) or _duplicates_active(record["story"], document)
            if duplicate:
                state["declined_reserves"][sid] = {"story": copy.deepcopy(record["story"]),
                                                    "reason": f"与已入选或已退稿 {duplicate} 为同一事件及证据"}
                del state["reserves"][sid]
                retired_duplicates.append(sid)
        created = []
        try:
            replacements = _fill(root, stamp, document, state, created)
            closed = _close_surplus(root, stamp, document, state)
            changed = bool(replacements or closed)
            if changed or rebalanced or retired_duplicates:
                _commit(root, stamp, document, state, created)
        except BaseException:
            for path, data in reversed(created):
                if path.is_file() and path.read_bytes() == data:
                    path.unlink()
            raise
        if not changed:
            return status(root, stamp)
        return _result(stamp, state, replacements, changed=True, closed=closed, document=document)


def status(root: Path, stamp: str) -> dict:
    root = Path(root).resolve()
    edition.issue_date(stamp)
    if not edition._evidence_path(root, stamp).is_file():
        return _result(stamp, {"withdrawn": {}, "reserves": {}, "open_slots": []}, [], changed=False)
    document = edition._read_evidence_document(root, stamp)
    state = edition._recovery_state(document)
    _balance_heavy(root, stamp, document, state)
    result = _result(stamp, state, [], changed=False, document=document)
    if state["withdrawn"]:
        try:
            edition.require_current_layout(root, stamp)
        except ValueError:
            result["layout_stale"] = True
            if not state["open_slots"]:
                result["next"] = "按当前阵容重新 put 版式，再生成候选并重新核稿、核图和终审。"
    return result
