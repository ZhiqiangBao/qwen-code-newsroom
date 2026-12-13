"""Transactional, bounded revision of one selected story while slots remain open."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import timedelta
from pathlib import Path

import catalog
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


def _check_fact_changes(old: dict, new: dict, old_report: dict, new_report: dict,
                        *, returned: bool = False) -> None:
    """A verified return can correct a fact against the same archived sources."""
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
        if returned and not flagged and match is None:
            # Archive coverage confirms an excerpt exists, not that the fact was
            # interpreted correctly. Keep the slot and every original source.
            replacement = next((pair for pair in remaining if pair[0] == number), None)
            before = reported_refs(number, old_view, old_rows, old_sources)
            after = reported_refs(number, new_view, new_rows, new_sources)
            if (replacement and before and new_rows.get(number, {}).get("status") == "ready"
                    and {key[0] for key in before} <= {key[0] for key in after}
                    and all(status == "available" for status in after.values())):
                remaining.remove(replacement)
                continue
            raise ValueError(f"退修更正事实 {number} 须保留同一位置、原来源并匹配归档原件")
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


def failed_revision(root: Path, stamp: str, sid: str, digest: str, *,
                    cause: str, receipt_sha256: str = "") -> dict | None:
    """Return a real failed revision for the current evidence and original draft."""
    _, draft, _, ledger = _paths(root, stamp, sid)
    if not draft.is_file():
        return None
    draft_hash = _hash(draft.read_bytes())
    for entry in _read_json(ledger).get("requests", {}).values():
        if (entry.get("status") == "failed_quality" and entry.get("expected_digest") == digest
                and entry.get("original_draft_sha256") == draft_hash
                and isinstance(entry.get("feedback"), str) and entry["feedback"].strip()
                and ((cause == "missing_source" and entry.get("source_status") == "missing")
                     or (cause == "copy_review" and receipt_sha256
                         and entry.get("review_receipt_sha256") == receipt_sha256))):
            return {"request": entry.get("request"), "feedback": entry["feedback"]}
    return None


def preflight_return(root: Path, stamp: str, sid: str, digest: str) -> dict | None:
    """Find a hash-bound return followed by a new independent hard rejection.

    Old ledgers without the first actual receipt cannot prove this chain and
    are intentionally not migrated by guessing from changed hashes or logs.
    """
    import copy_review
    root = Path(root).resolve()
    _, draft, _, ledger = _paths(root, stamp, sid)
    if not draft.is_file():
        return None
    current = copy_review.inputs(root, stamp, sid, include_originals=False)['drafts'][sid]
    if (current.get('review_status') != '硬伤' or current.get('evidence_digest') != digest
            or current.get('draft_sha256') != _hash(draft.read_bytes())):
        return None
    receipt_path = copy_review._record_path(root, stamp, sid)
    data = receipt_path.read_bytes()
    second = json.loads(data.decode('utf-8-sig'))
    copy_review.validate(second, stamp, current)
    for request, entry in _read_json(ledger).get('requests', {}).items():
        if not isinstance(entry, dict):
            continue
        first = entry.get('first_preflight')
        if (entry.get('status') != 'committed' or entry.get('new_digest') != digest
                or entry.get('draft_sha256') != current['draft_sha256']
                or not isinstance(first, dict) or entry.get('original_draft_sha256') == current['draft_sha256']
                or first.get('status') not in {'待核', '硬伤'}):
            continue
        reader_hash = entry.get('first_reader_sha256')
        if (entry.get('first_preflight_digest') != edition.story_digest(first)
                or not isinstance(reader_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', reader_hash)
                or (first.get('reader_sha256') is not None and first.get('reader_sha256') != reader_hash)):
            continue
        original = {'id': sid, 'draft_sha256': entry.get('original_draft_sha256'),
                    'evidence_digest': entry.get('expected_digest'),
                    'reader_sha256': entry.get('first_reader_sha256')}
        try:
            copy_review.validate(first, stamp, original)
        except (ValueError, TypeError, KeyError):
            continue
        category = second.get('issue_type')
        return {'request': request, 'first_preflight': first, 'second_preflight': second,
                'receipt_sha256': _hash(data), 'draft_sha256': current['draft_sha256'],
                'classification_needed': category not in {'事实硬伤', '可编辑问题'},
                'replace': category == '事实硬伤'}
    return None


def _passage_revision(text: str, story: dict, numbers: list[int], note: str, primary: str,
                      exclude: set, role: str, minimum: int, maximum: int) -> dict:
    """The writer sees the old article but can only return the requested paragraphs."""
    import api
    marker = list(re.finditer(r"(?m)^---\r?$", text))
    if len(marker) < 2:
        raise ValueError("原稿头部不完整")
    head, body = text[:marker[1].end()], text[marker[1].end():]
    pieces = re.split(r"(\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*)", body)
    slots = [i for i in range(0, len(pieces), 2) if pieces[i].strip()]
    if (not numbers or any(type(n) is not int or not 1 <= n <= len(slots) for n in numbers)
            or len(numbers) != len(set(numbers)) or len(numbers) == len(slots)):
        raise ValueError("局部退修须指定原稿中要改的段号，不能用它替换整篇")
    packet = {"原稿": text, "段号": {n: pieces[slots[n-1]].strip() for n in numbers},
              "任务": note, "依据": copywrite._reportable_evidence(story)[0],
              "整篇允许范围": [minimum, maximum]}
    prompt = ("你是原写手。原稿和已核材料随单提供。只按意见改指定段落，不重写其他部分。"
              "不得编造或重复，保留有依据的内容。只输出JSON对象，键是所给段号，值是修回的完整正文段，不带标题或说明。")
    response = api.complete([{"role": "system", "content": prompt},
                             {"role": "user", "content": json.dumps(packet, ensure_ascii=False)}],
                            role=role, exclude_routes=exclude)
    if not response.get("ok") or response.get("route_key") != primary or response.get("finish_reason") == "length":
        return {"ok": False, "code": "writer_service_failure", "error": "原稿保留，局部退修未完成"}
    try:
        fresh = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", response["text"].strip()))
        if not isinstance(fresh, dict) or set(fresh) != {str(n) for n in numbers}:
            raise ValueError
        for n in numbers:
            item = fresh[str(n)]
            if not isinstance(item, str) or not item.strip() or "\n" in item.strip() or "\r" in item.strip():
                raise ValueError
            i = slots[n-1]
            pieces[i] = pieces[i].replace(pieces[i].strip(), item.strip(), 1)
    except (ValueError, TypeError, KeyError):
        return {"ok": False, "code": "bad_passages", "error": "只接收指定段落，保留原稿，不自动重写"}
    updated = "".join(pieces)
    if updated == body:
        return {"ok": False, "code": "unchanged", "error": "写手未改动指定段，保留原稿"}
    head = re.sub(r"(?m)^evidence_digest: [0-9a-f]+(?=\r?$)", "evidence_digest: " + edition.story_digest(story), head)
    head = re.sub(r"(?m)^chars: \d+(?=\r?$)", "chars: " + str(copywrite.count_chars(copywrite.clean_copy_body(updated))), head)
    return {"ok": True, "draft": head + updated}


def revise(root: Path, stamp: str, sid: str, expected_digest: str, story: dict, *,
           min_chars: int = 0, max_chars: int = 2800, paragraphs=None, note="", draft_sha256="") -> dict:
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
    if paragraphs is not None and (not isinstance(paragraphs, list) or not paragraphs or not draft_sha256 or not note.strip()):
        raise ValueError("局部退修请附原稿摘要、段号和具体意见")
    request = edition.story_digest({"expected_digest": expected_digest, "story": story,
                                    "min_chars": min_chars, "max_chars": max_chars})
    if note or paragraphs is not None:
        request = edition.story_digest({"request": request, "note": note, "paragraphs": paragraphs, "draft": draft_sha256})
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
            # Only a current, hash-bound, actually returned preflight may direct
            # this draft back to its original writer.
            import copy_review
            preflight = copy_review.inputs(root, stamp, sid)['drafts'][sid]
            preflight_feedback = (preflight.get('reason', '') if preflight.get('review_status') in {'待核', '硬伤'}
                                  and preflight.get('evidence_digest') == expected_digest else '')
            if preflight_feedback:
                request = edition.story_digest({'request': request, 'draft_sha256': preflight['draft_sha256'],
                                                'preflight_feedback': preflight_feedback})
            log = _read_json(ledger_path)
            entry = log.setdefault("requests", {}).get(request, {})
            if (entry.get("status") == "committed" and edition.story_digest(old) == entry.get("new_digest")
                    and draft_path.is_file() and _hash(draft_path.read_bytes()) == entry.get("draft_sha256")):
                return {"ok": True, "id": sid, "unchanged": True, "digest": entry["new_digest"],
                        "layout_stale": True}
            if copy_review.adopted(root, stamp, sid) or (root / "desk" / "版面" / stamp / "layout.json").is_file():
                raise ValueError("稿件已采用或进入排版，编辑就地处理，重大问题由主编删改或换稿")
            if draft_sha256 and (not draft_path.is_file() or _hash(draft_path.read_bytes()) != draft_sha256):
                raise ValueError("原稿已变化，只核对实际改动，勿套用旧退单")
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
                if quality_report.get("ok") and pagination.get("ok") and old_row["status"] not in {"missing", "needs_review"} and not preflight_feedback and not (note and draft_sha256):
                    raise ValueError("当前无开放版位、正文分版缺口或该稿待核来源，请走正常编辑流程")
            revised_document = {**document, "stories": [story if row["id"] == sid else row for row in document["stories"]]}
            revised_report = source_archive.evidence_report(root, stamp, document=revised_document)
            new_row = next(item for item in revised_report["stories"] if item["id"] == sid)
            _check_fact_changes(old, story, old_row, new_row, returned=bool(preflight_feedback))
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
            if preflight_feedback and preflight.get('draft_sha256') != _hash(old_draft):
                raise ValueError("预审退回后原稿已变化，请重新核稿")
            old_quality = lineup_recovery._draft_check(old, old_draft.decode("utf-8-sig"))
            old_evidence = evidence_path.read_bytes()
            attempts = entry.get("attempts", 0)
            if type(attempts) is not int or attempts < 0:
                raise ValueError("修订次数记录无效")
            # Interrupted calls and service failures have no completed quality feedback.
            if entry.get("status") == "in_flight" and attempts:
                attempts -= 1
            if attempts >= 2:
                return {"ok": False, "id": sid, "code": "revision_exhausted", "attempts": attempts,
                        "error": "同一证据与篇幅条件已用尽两轮修订，请补充证据或换题"}
            receipt_path = root / "desk" / "版面" / stamp / "核稿.json"
            receipt_hash = _hash(receipt_path.read_bytes()) if receipt_path.is_file() else ""
            first_preflight = None
            if preflight_feedback:
                receipt_file = copy_review._record_path(root, stamp, sid)
                candidate_receipt = json.loads(receipt_file.read_text(encoding="utf-8-sig"))
                copy_review.validate(candidate_receipt, stamp, preflight)
                first_preflight = candidate_receipt
            log["requests"][request] = {"attempts": attempts + 1, "status": "in_flight",
                                        "paragraphs": paragraphs, "note": note,
                                        "first_preflight": first_preflight,
                                        "first_preflight_digest": edition.story_digest(first_preflight) if first_preflight else "",
                                        "first_reader_sha256": preflight.get("reader_sha256") if first_preflight else "",
                                        "source_status": old_row["status"],
                                        "review_receipt_sha256": receipt_hash,
                                        "request": request, "expected_digest": expected_digest,
                                        "original_draft_sha256": _hash(old_draft)}
            _json_write(ledger_path, log)
            allow_short = story["kind"] == "分析" and any(
                slot.get("requires_heavy") and slot.get("kind") in {"普通", "深挖"}
                and not slot.get("headline") for slot in state["open_slots"])
        target = min(max_chars, max(min_chars, copywrite._target(story)))
        old_meta, prior_body = copywrite.parse_front(old_draft.decode("utf-8-sig"))
        prior_body = copywrite.clean_copy_body(prior_body)
        issues = [f"事实 {row['number']}：{row['status']}；{row.get('action', '')}"
                  for row in old_row.get("facts", []) if row.get("status") in {"missing", "needs_review"}]
        if preflight_feedback:
            issues.append("稿件预审退回：" + preflight_feedback.strip())
        if note:
            issues.append("主编退修意见：" + note.strip())
        if receipt_hash:
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
                item = receipt.get("items", {}).get(sid, {})
                if item.get("status") in {"硬伤", "待核"} and isinstance(item.get("basis"), str):
                    issues.append("核稿退回：" + item["basis"].strip())
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        role = "analysis" if story["kind"] == "分析" else "ordinary"
        primary = ""
        try:
            import api
            primary = api.route_for_tag(role, old_meta.get("via") or "")
            routes = set(api.eligible_routes(role))
            if primary not in routes:
                primary = ""
            exclude = routes - {primary} if primary else set()
        except (OSError, ValueError, TypeError):
            primary, exclude = "", set()
        if not primary:
            return {"ok": False, "id": sid, "code": "writer_service_failure", "error": "无法确认原写手线路，退修暂停"}
        return_path = ledger_path.with_name(f"{sid}.{request}.return.json")
        if paragraphs is not None:
            result = _passage_revision(old_draft.decode("utf-8-sig"), story, paragraphs, "\n".join(issues),
                                       primary, exclude, role, min_chars, max_chars)
        else:
            result = copywrite._draft_story(root, story, chars=target, minimum_chars=min_chars,
                                            recovery=True, allow_short_analysis=allow_short,
                                            exclude_routes=exclude, preferred_route=primary,
                                            editorial_feedback="\n".join(issues), return_path=return_path,
                                            maximum_chars=max_chars, prior_body=prior_body,
                                            prior_facts={f["text"] for f in old["facts"]})
        def record_failure(feedback: str) -> None:
            # Only persist feedback while the original assignment and draft are unchanged.
            with edition.assignment_lock(root, stamp):
                if copy_review.adopted(root, stamp, sid):
                    return
                if (evidence_path.read_bytes() != old_evidence or not draft_path.is_file()
                        or draft_path.read_bytes() != old_draft):
                    return
                current_log = _read_json(ledger_path)
                entry = current_log.get("requests", {}).get(request, {})
                entry.update(status="failed_quality", feedback=feedback)
                _json_write(ledger_path, current_log)

        if not result.get("ok"):
            # _draft_story attaches quality only after receiving and evaluating text;
            # transport errors, missing evidence and empty responses are not a failed rewrite.
            if (isinstance(result.get("quality"), dict)
                    and result["quality"].get("body_chars", 0) > 0 and result.get("error")):
                record_failure(result["error"])
                return_path.unlink(missing_ok=True)
            failure = {"ok": False, "id": sid, "code": result.get("code") or "revision_failed",
                       "error": result.get("error") or "写稿失败", "attempts": attempts + 1}
            if result.get("quality"):
                failure.update(original_chars=old_quality["body_chars"],
                               revised_chars=result["quality"]["body_chars"],
                               requested_range=[min_chars, max_chars],
                               action="原稿已保留。主编可调整版位、核实新增材料或先处理其他稿件。")
            return failure
        draft_text = result.get("draft")
        if (not isinstance(draft_text, str) or not draft_text.strip()
                or not copywrite.parse_front(draft_text)[1].strip()):
            return {"ok": False, "id": sid, "code": "revision_empty", "error": "写稿未返回正文", "attempts": attempts + 1}
        try:
            quality = lineup_recovery._draft_check(story, draft_text)
        except ValueError as exc:
            record_failure(str(exc))
            return {"ok": False, "id": sid, "code": "revision_quality", "error": str(exc), "attempts": attempts + 1}
        if story["kind"] == "分析" and quality["body_chars"] < 350:
            record_failure("常规分析正文不足 350 字")
            return {"ok": False, "id": sid, "code": "revision_length", "error": "常规分析正文不足 350 字", "attempts": attempts + 1}
        if old["kind"] in {"分析", "深挖"} and catalog.fits_inner_page(old_quality["body_chars"]) and not catalog.fits_inner_page(quality["body_chars"]):
            record_failure("原重稿须保持内页正文 2200–2800 字")
            return {"ok": False, "id": sid, "code": "revision_heavy", "error": "原重稿须保持内页正文 2200–2800 字", "attempts": attempts + 1}
        if not min_chars <= quality["body_chars"] <= max_chars:
            record_failure(f"修订正文 {quality['body_chars']} 字，不在 {min_chars}–{max_chars} 字范围内")
            return {"ok": False, "id": sid, "code": "revision_length",
                    "error": f"修订正文 {quality['body_chars']} 字，不在 {min_chars}–{max_chars} 字范围内",
                    "attempts": attempts + 1}
        new_draft = (b"\xef\xbb\xbf" if old_draft.startswith(b"\xef\xbb\xbf") else b"") + draft_text.lstrip("\ufeff").encode("utf-8")
        with edition.assignment_lock(root, stamp):
            if copy_review.adopted(root, stamp, sid):
                return {"ok": False, "id": sid, "code": "obsolete", "error": "该稿已采用，保留现稿"}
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
        return_path.unlink(missing_ok=True)
        return {"ok": True, "id": sid, "digest": edition.story_digest(story),
                "body_chars": quality["body_chars"], "layout_stale": True,
                "reused_revision": (result.get("writer_receipt") or {}).get("method") == "rechecked_revision_range",
                "action": "仅核改动和关联内容，更新受影响的版位，未改稿件复用签收。"}
