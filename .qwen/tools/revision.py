"""Transactional, bounded revision of one selected story while slots remain open."""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from pathlib import Path

import copywrite
import edition
import lineup_recovery
import publish
import source_archive


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _paths(root: Path, stamp: str, sid: str) -> tuple[Path, Path, Path, Path]:
    edition.issue_date(stamp)
    if not isinstance(sid, str) or not edition.ID.fullmatch(sid):
        raise ValueError("稿件 ID 无效")
    folder = root / "schedule" / stamp / "revision"
    return (edition._evidence_path(root, stamp), lineup_recovery._draft_path(root, stamp, sid),
            folder / "transaction.json", folder / f"{sid}.attempts.json")


def _json_write(path: Path, obj: dict) -> None:
    publish._atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"修订记录格式无效：{path.name}")
    return value


def _recover_locked(root: Path, stamp: str) -> dict:
    journal = root / "schedule" / stamp / "revision" / "transaction.json"
    if not journal.exists():
        return {"ok": True, "recovered": False}
    txn = _read_json(journal)
    if txn.get("date") != stamp or not isinstance(txn.get("id"), str):
        raise ValueError("修订事务记录无效，保留原文件供核对")
    evidence, draft, _, ledger = _paths(root, stamp, txn["id"])
    old_evidence = base64.b64decode(txn["old_evidence"], validate=True)
    old_draft = base64.b64decode(txn["old_draft"], validate=True)
    current_evidence = evidence.read_bytes()
    current_draft = draft.read_bytes()
    allowed_evidence = {_hash(old_evidence), txn["new_evidence_sha256"]}
    allowed_draft = {_hash(old_draft), txn["new_draft_sha256"]}
    if _hash(current_evidence) not in allowed_evidence or _hash(current_draft) not in allowed_draft:
        raise ValueError("修订中断后证据或稿件另有变化，保留事务记录并请核对")
    committed = (_hash(current_evidence) == txn["new_evidence_sha256"]
                 and _hash(current_draft) == txn["new_draft_sha256"])
    if committed:
        log = _read_json(ledger)
        entry = log.setdefault("requests", {}).setdefault(txn["request"], {})
        entry.update(status="committed", new_digest=txn["new_digest"], draft_sha256=txn["new_draft_sha256"])
        _json_write(ledger, log)
    else:
        publish._atomic_write(draft, old_draft)
        publish._atomic_write(evidence, old_evidence)
    journal.unlink()
    return {"ok": True, "recovered": True, "id": txn["id"], "committed": committed}


def recover(root: Path, stamp: str) -> dict:
    """Complete or roll back an interrupted transaction before normal issue work."""
    root = Path(root).resolve()
    with copywrite._copy_lock(root, stamp) as acquired:
        if not acquired:
            return copywrite._copy_busy(stamp)
        with edition.assignment_lock(root, stamp):
            return _recover_locked(root, stamp)


def _check_fact_changes(old: dict, new: dict, old_report: dict, new_report: dict) -> None:
    """Preserve unrelated facts; replace or remove only reported unsupported facts."""
    old_facts, new_facts = old["facts"], new["facts"]
    old_sources = {item["id"]: item["url"] for item in old["sources"]}
    new_sources = {item["id"]: item["url"] for item in new["sources"]}
    old_rows = {row["number"]: row for row in old_report["facts"]}
    new_rows = {row["number"]: row for row in new_report["facts"]}
    old_view = {item["_original_index"]: item for item in copywrite._reportable_evidence(old)[0]["facts"]}
    new_view = {item["_original_index"]: item for item in copywrite._reportable_evidence(new)[0]["facts"]}
    def reported_refs(number, view, rows, sources):
        fact, row = view.get(number), rows.get(number)
        if not fact or not row:
            return {}
        refs, reported = fact["refs"], row.get("sources") or []
        if len(refs) != len(reported):
            raise ValueError(f"事实 {number} 的引用报告与可报道视图不一致")
        result = {}
        for ref, report_ref in zip(refs, reported):
            key = (sources[ref["source"]], ref["locator"], ref["excerpt"])
            if report_ref.get("url") != key[0] or (key in result and result[key] != report_ref.get("status")):
                raise ValueError(f"事实 {number} 的引用报告无法对应原件")
            result[key] = report_ref.get("status")
        return result
    remaining = list(enumerate(new_facts, 1))
    preserved = 0
    for number, fact in enumerate(old_facts, 1):
        match = next(((index, item) for index, item in remaining if item["text"] == fact["text"]), None)
        if number not in old_rows:
            if not copywrite._internal_evidence_type(str(fact.get("text") or "")):
                raise ValueError(f"原事实 {number} 缺少来源报告")
            if match is not None:
                remaining.remove(match)
            continue
        flagged = old_rows[number]["status"] in {"missing", "needs_review"}
        if match is None:
            if not flagged:
                raise ValueError(f"原事实 {number} 未被来源报告退回，不得删除或改写")
            continue
        index, updated = match
        remaining.remove(match)
        preserved += 1
        if index not in new_rows:
            raise ValueError(f"原事实 {number} 的修订缺少来源报告")
        before = set(reported_refs(number, old_view, old_rows, old_sources))
        after_report = reported_refs(index, new_view, new_rows, new_sources)
        after = set(after_report)
        if not after:
            raise ValueError(f"原事实 {number} 没有可报道引用，须补证")
        if not before <= after:
            if not flagged:
                raise ValueError(f"原事实 {number} 未被来源报告退回，不得删除原引用")
            if new_rows[index]["status"] != "ready":
                raise ValueError(f"原事实 {number} 的替代引用须匹配已归档原件")
        for key, status in after_report.items():
            if key not in before and status != "available":
                raise ValueError(f"原事实 {number} 的新增引用须匹配已归档原件")
    if preserved < min(2, len(old_rows)):
        raise ValueError("修订须保留足够的原事实，不得借原 ID 换题")
    for index, _ in remaining:
        refs = reported_refs(index, new_view, new_rows, new_sources)
        if not refs or any(status != "available" for status in refs.values()):
            raise ValueError(f"新增事实 {index} 的引用须匹配已归档原件")


def revise(root: Path, stamp: str, sid: str, expected_digest: str, story: dict, *,
           min_chars: int = 0, max_chars: int = 2800) -> dict:
    """Revise one selected story, generating the draft internally and committing together.

    The expected digest is edition.story_digest of the current selected record.
    A repeated identical request is capped at two writer rounds.  No new review,
    layout or publication approval is produced.
    """
    root = Path(root).resolve()
    evidence_path, draft_path, journal, ledger_path = _paths(root, stamp, sid)
    if (not isinstance(story, dict) or not isinstance(expected_digest, str)
            or type(min_chars) is not int or type(max_chars) is not int
            or not 0 <= min_chars <= max_chars <= 2800 or max_chars < 1):
        raise ValueError("须提供完整证据、原摘要及有效的 0–2800 字数范围")
    end = edition.issue_date(stamp)
    if edition._check_story(story, end - timedelta(days=7), end) != sid:
        raise ValueError("修订 ID 与现有稿件不一致")
    request = edition.story_digest({"expected_digest": expected_digest, "story": story,
                                    "min_chars": min_chars, "max_chars": max_chars})
    with copywrite._copy_lock(root, stamp) as acquired:
        if not acquired:
            return copywrite._copy_busy(stamp)
        with edition.assignment_lock(root, stamp):
            _recover_locked(root, stamp)
            document = edition._read_evidence_document(root, stamp)
            state = edition._recovery_state(document)
            stories = edition._validate_evidence(stamp, document, allow_open=bool(state["open_slots"]))
            old = stories.get(sid)
            if old is None:
                raise ValueError("稿件不在当前入选阵容")
            log = _read_json(ledger_path)
            entry = log.setdefault("requests", {}).get(request, {})
            if (entry.get("status") == "committed" and edition.story_digest(old) == entry.get("new_digest")
                    and draft_path.is_file() and _hash(draft_path.read_bytes()) == entry.get("draft_sha256")):
                return {"ok": True, "id": sid, "unchanged": True, "digest": entry["new_digest"],
                        "layout_stale": True}
            if edition.story_digest(old) != expected_digest:
                raise ValueError("当前证据摘要已变化，请重新读取后提交")
            if any(story.get(key) != old.get(key) for key in ("id", "line", "kind", "title", "event_date")):
                raise ValueError("修订必须保持原 ID、采访线、体裁、选题标题与事件日期；换题请使用新 ID")
            original_report = source_archive.evidence_report(root, stamp, document=document)
            old_row = next(item for item in original_report["stories"] if item["id"] == sid)
            if not state["open_slots"]:
                import page_work
                quality_report = copywrite.edition_quality_readonly(root, stamp, stories)
                packed = {"quality": quality_report, "items": copywrite._packed_items(root, stamp, stories)}
                pagination = page_work.plan(root, stamp, packed, stories=stories) if quality_report.get("ok") else {"ok": False}
                if quality_report.get("ok") and pagination.get("ok") and old_row["status"] not in {"missing", "needs_review"}:
                    raise ValueError("当前无开放版位、正文分版缺口或该稿待核来源，请走正常编辑流程")
            revised_document = {**document, "stories": [story if row["id"] == sid else row for row in document["stories"]]}
            revised_report = source_archive.evidence_report(root, stamp, document=revised_document)
            new_row = next(item for item in revised_report["stories"] if item["id"] == sid)
            _check_fact_changes(old, story, old_row, new_row)
            prior_records = {item["id"]: {"story": item} for item in document["stories"] if item["id"] != sid}
            prior_records.update(state["withdrawn"])
            prior_records.update(state["declined_reserves"])
            prior_records.update(state["reserves"])
            for other_id, record in prior_records.items():
                candidate = {"withdrawn": {other_id: record}}
                if (lineup_recovery.duplicates_withdrawn(story, candidate)
                        and not lineup_recovery.duplicates_withdrawn(old, candidate)):
                    raise ValueError(f"修订与已选、备选或已撤退稿 {other_id} 新增重复，请核对选题")
            if not draft_path.is_file():
                raise ValueError("当前稿件不存在，不能进行保留原稿的修订")
            old_draft = draft_path.read_bytes()
            old_quality = lineup_recovery._draft_check(old, old_draft.decode("utf-8-sig"))
            old_evidence = evidence_path.read_bytes()
            attempts = entry.get("attempts", 0)
            if type(attempts) is not int or attempts < 0:
                raise ValueError("修订次数记录无效")
            if attempts >= 2:
                return {"ok": False, "id": sid, "code": "revision_exhausted", "attempts": attempts,
                        "error": "同一证据与篇幅条件已用尽两轮修订，请补充证据或换题"}
            log["requests"][request] = {"attempts": attempts + 1, "status": "in_flight"}
            _json_write(ledger_path, log)
            allow_short = story["kind"] == "分析" and any(
                slot.get("requires_heavy") and slot.get("kind") in {"普通", "深挖"}
                and not slot.get("headline") for slot in state["open_slots"])
        target = min(max_chars, max(min_chars, copywrite._target(story)))
        _, prior_body = copywrite.parse_front(old_draft.decode("utf-8-sig"))
        prior_body = copywrite.clean_copy_body(prior_body)
        result = copywrite._draft_story(root, story, chars=target, minimum_chars=min_chars,
                                        recovery=True, allow_short_analysis=allow_short,
                                        maximum_chars=max_chars, prior_body=prior_body)
        if not result.get("ok"):
            return {"ok": False, "id": sid, "code": result.get("code") or "revision_failed",
                    "error": result.get("error") or "写稿失败", "attempts": attempts + 1}
        draft_text = result.get("draft")
        quality = lineup_recovery._draft_check(story, draft_text)
        if story["kind"] == "分析" and quality["body_chars"] < 350:
            return {"ok": False, "id": sid, "code": "revision_length", "error": "常规分析正文不足 350 字", "attempts": attempts + 1}
        if old["kind"] in {"分析", "深挖"} and old_quality["han"] >= 2500 and quality["han"] < 2500:
            return {"ok": False, "id": sid, "code": "revision_heavy", "error": "原重稿须保留至少 2500 个汉字", "attempts": attempts + 1}
        if not min_chars <= quality["body_chars"] <= max_chars:
            return {"ok": False, "id": sid, "code": "revision_length",
                    "error": f"修订正文 {quality['body_chars']} 字，不在 {min_chars}–{max_chars} 字范围内",
                    "attempts": attempts + 1}
        new_draft = (b"\xef\xbb\xbf" if old_draft.startswith(b"\xef\xbb\xbf") else b"") + draft_text.lstrip("\ufeff").encode("utf-8")
        with edition.assignment_lock(root, stamp):
            if (evidence_path.read_bytes() != old_evidence or not draft_path.is_file()
                    or draft_path.read_bytes() != old_draft):
                return {"ok": False, "id": sid, "code": "obsolete", "error": "写稿期间阵容或原稿已变化，请重新核对"}
            current = edition._read_evidence_document(root, stamp)
            current["stories"] = [story if row["id"] == sid else row for row in current["stories"]]
            edition._validate_evidence(stamp, current, allow_open=bool(edition._recovery_state(current)["open_slots"]))
            new_evidence = (b"\xef\xbb\xbf" if old_evidence.startswith(b"\xef\xbb\xbf") else b"") + (json.dumps(current, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            txn = {"date": stamp, "id": sid, "request": request, "new_digest": edition.story_digest(story),
                   "old_evidence": base64.b64encode(old_evidence).decode("ascii"),
                   "old_draft": base64.b64encode(old_draft).decode("ascii"),
                   "new_evidence_sha256": _hash(new_evidence), "new_draft_sha256": _hash(new_draft)}
            _json_write(journal, txn)
            try:
                publish._atomic_write(draft_path, new_draft)
                publish._atomic_write(evidence_path, new_evidence)
                _recover_locked(root, stamp)
            except BaseException:
                _recover_locked(root, stamp)
                raise
        return {"ok": True, "id": sid, "digest": edition.story_digest(story),
                "body_chars": quality["body_chars"], "layout_stale": True,
                "action": "重新预算、分版并重新核稿、核图和终审。"}
