"""Pre-plan ready desks while another assignment is being replaced."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache

import catalog
import edition
import json
import time
from pathlib import Path

from issue_quality import PAGE_LINES
from publish import _atomic_write


def _inner_page(stories: list[dict]) -> tuple[str, ...]:
    # One combination per reachable body count keeps the 2,800-word search bounded.
    totals = {0: ()}
    for story in stories:
        for used, ids in tuple(totals.items()):
            size = used + story["body_chars"]
            if size <= 2800:
                totals.setdefault(size, (*ids, story["id"]))
    fitting = [n for n in totals if n >= 2200]
    return totals[min(fitting, key=lambda n: (abs(n - 2500), -n))] if fitting else ()


def _line_partitionable(items: list[dict]) -> bool | None:
    """Exact line-only check; return unknown before an exponential search grows."""
    n = len(items)
    if not n:
        return False
    if n > 12:
        return None
    totals = [0] * (1 << n)
    briefs = sum(1 << i for i, item in enumerate(items) if item["kind"] == "快讯")
    groups = [[] for _ in items]
    for mask in range(1, 1 << n):
        bit = mask & -mask
        i = bit.bit_length() - 1
        totals[mask] = totals[mask ^ bit] + items[i]["body_chars"]
        if 2200 <= totals[mask] <= 2800 and (not mask & briefs or mask & briefs == briefs):
            groups[i].append(mask)
    @lru_cache(None)
    def visit(mask):
        if not mask:
            return True
        first = (mask & -mask).bit_length() - 1
        return any(group & mask == group and visit(mask ^ group) for group in groups[first])
    return visit((1 << n) - 1)


def _budget_advice(root: Path, stamp: str, packed: dict, slots: list[dict], desks: dict, recovery: dict) -> dict:
    """Bounded arithmetic on actual copy; suggestions are not a layout approval."""
    rows = packed["quality"]["items"]
    pending = [row["id"] for row in rows if not row.get("ok")]
    try:
        evidence = edition.load_evidence(root, stamp)
    except (ValueError, OSError):
        evidence = {}
    leads, adjustments = [], []
    for line_stories in desks.values():
        for item in line_stories:
            if item["kind"] not in {"普通", "深挖"} or item["id"] in packed["quality"].get("heavy_ids", []):
                continue
            try:
                edition.check_headline(evidence[item["id"]])
            except (ValueError, KeyError, TypeError):
                continue
            chars = item["body_chars"]
            if 800 <= chars <= 1200:
                leads.append(item["id"])
            else:
                delta = max(800, min(chars, 1200)) - chars
                adjustments.append({"id": item["id"], "body_chars": chars, "delta_to_front_range": delta})
    adjustments.sort(key=lambda item: abs(item["delta_to_front_range"]))
    heavy = set(packed["quality"].get("heavy_ids") or [])
    usable_heavy = [item["id"] for items in desks.values() for item in items
                    if item["id"] in heavy and item["body_chars"] <= 2800]
    line_info = {}
    for line in PAGE_LINES.values():
        items = desks.get(line, [])
        total = sum(item["body_chars"] for item in items)
        remaining = list(items)
        while group := _inner_page(remaining):
            remaining = [item for item in remaining if item["id"] not in group]
        remainder = sum(item["body_chars"] for item in remaining)
        line_info[line] = {"actual_chars": total, "unallocated_ids": [item["id"] for item in remaining],
                           "unallocated_chars": remainder,
                           "page_gap": max(0, 2200 - remainder) if remainder < 2200 else 0}
    assigned = []
    simulated = {line: dict(info) for line, info in line_info.items()}
    remaining_issue = max(0, 18000 - packed["quality"]["body_chars"])
    need_heavy = not usable_heavy
    need_headline = not leads
    explicit_heavy = any(slot.get("requires_heavy") for slot in slots)
    explicit_headline = any(slot.get("headline") for slot in slots)
    headline_candidate = next((slot["withdrawn_id"] for slot in slots
                               if slot.get("kind") in {"普通", "深挖"} and not slot.get("requires_heavy")), None)
    heavy_candidate = next((slot["withdrawn_id"] for slot in slots
                            if slot.get("kind") == "分析" and not slot.get("headline")), None)
    if heavy_candidate is None:
        heavy_candidate = next((slot["withdrawn_id"] for slot in slots
                                if slot.get("kind") in {"普通", "深挖"} and not slot.get("headline")), None)
    # Reserve records are already registered evidence; withdrawn and declined
    # records must never become candidate recommendations.
    from lineup_recovery import _eligible
    reserves = recovery.get("reserves") or {}
    if not isinstance(reserves, dict):
        reserves = {}
    for index, slot in enumerate(slots):
        if ((slot.get("headline") and (slot.get("kind") not in {"普通", "深挖"} or slot.get("requires_heavy")))
                or (slot.get("requires_heavy") and slot.get("kind") not in {"分析", "普通", "深挖"})):
            assigned.append({"slot": slot["withdrawn_id"], "original_line": slot.get("line"),
                             "priority_line": None, "role": "槽位条件冲突", "minimum": 0, "maximum": 0,
                             "suggested_chars": 0, "eligible_reserves": [],
                             "reason": "槽位体裁与头版或独版要求不兼容，须先调整空槽条件。"})
            continue
        # A required headline and a required independent heavy page need two
        # different stories. Explicit slot requirements take precedence.
        compatible_headline = slot.get("kind") in {"普通", "深挖"} and not slot.get("requires_heavy")
        headline = bool(slot.get("headline")) or (need_headline and not explicit_headline and compatible_headline
                   and slot["withdrawn_id"] == headline_candidate)
        heavy_slot = bool(slot.get("requires_heavy")) or (need_heavy and not explicit_heavy
                     and slot["withdrawn_id"] == heavy_candidate and not headline)
        effective_slot = {**slot, "headline": headline, "requires_heavy": heavy_slot}
        candidates = []
        for sid, record in reserves.items():
            try:
                story = record["story"]
                source_ids = {source.get("id") for source in story.get("sources") or []}
                has_evidence = any(ref.get("source") in source_ids and ref.get("locator") and ref.get("excerpt")
                                   for fact in story.get("facts") or [] for ref in fact.get("refs") or [])
                if story.get("line") in PAGE_LINES.values() and has_evidence and _eligible(effective_slot, record):
                    candidates.append({"id": sid, "line": story["line"], "kind": story["kind"]})
            except (KeyError, TypeError, ValueError):
                continue
        candidate_lines = {item["line"] for item in candidates}
        if heavy_slot and not pending:
            for candidate_line in tuple(candidate_lines):
                existing = desks.get(candidate_line, [])
                if not existing:
                    continue
                possible_front = [item["id"] for item in existing if item["id"] in leads or
                                  (item["kind"] == "普通" and item["body_chars"] <= 500)]
                checks = [_line_partitionable(existing)] + [
                    _line_partitionable([item for item in existing if item["id"] != sid]) for sid in possible_front]
                if all(check is False for check in checks):
                    candidate_lines.remove(candidate_line)
        ranked = sorted(candidate_lines, key=lambda line: (
            line == "评论" and not simulated[line]["actual_chars"],
            0 if not simulated[line]["actual_chars"] else 1,
            simulated[line]["page_gap"] or 2801,
            line != slot.get("line")))
        line = ranked[0] if ranked else None
        gap = simulated[line]["page_gap"] if line else 0
        if headline:
            kind, low, high, target = "普通或短深挖头版主稿", 800, 1200, 1000
            if line:
                need_headline = False
        elif heavy_slot:
            kind = "分析独版重稿" if slot.get("kind") == "分析" else "深挖独版重稿"
            low, high, target = catalog.INNER_MIN, catalog.INNER_MAX, 2500
            if line:
                need_heavy = False
        elif slot.get("kind") == "快讯":
            kind, low, high, target = "快讯", 100, 300, 140
        elif slot.get("kind") == "评论":
            kind, low, high, target = "评论", 350, 2800, 900
        elif slot.get("kind") == "分析":
            kind, low, high, target = "分析", 350, 2800, 900
        else:
            kind, low, high = "普通陪稿", 350, 2800
            target = max(low, min(high, max(gap, (remaining_issue + len(slots) - index - 1) // (len(slots) - index))))
        assigned.append({"slot": slot["withdrawn_id"], "original_line": slot.get("line"),
                         "priority_line": line, "role": kind, "minimum": low, "maximum": high,
                         "suggested_chars": target, "eligible_reserves": candidates,
                         "reason": ("头版主稿须经一手或两条独立来源核验；出头版后该线正文减少。" if headline else
                                    "重稿正文须为 2200–2800 字、独占内版；不得用不足的事实凑字。" if heavy_slot else
                                    f"该线当前未组合正文约 {simulated[line]['unallocated_chars']} 字，距 2200 字约 {gap} 字。" if line else
                                    "尚无符合该槽条件的已登记备选；先核实原件并登记，不能假定某条线已有材料。")})
        if not candidates:
            assigned[-1]["reason"] += " 尚无符合该槽条件的已登记备选，须先核实材料。"
        remaining_issue = max(0, remaining_issue - target)
        # A headline may leave this line entirely, and a heavy story is its own
        # page, so neither can safely fill the line's remaining gap.
        if line and not headline and not heavy_slot:
            simulated[line]["actual_chars"] += target
            simulated[line]["unallocated_chars"] += target
            simulated[line]["page_gap"] = max(0, 2200 - simulated[line]["unallocated_chars"])
    original_lines = {slot.get("line") for slot in slots}
    blockers = []
    if not pending:
        for line, info in line_info.items():
            if line == "评论" or line in original_lines:
                continue
            items = desks.get(line, [])
            # Consider all possible removals to the front, including a future
            # headline on another line. This is deliberately permissive: only
            # report impossibility if every such case fails.
            line_leads = [item["id"] for item in items if item["id"] in leads]
            companions = [item["id"] for item in items if item["kind"] == "普通" and item["body_chars"] <= 500]
            removals = [set()] + [{sid} for sid in line_leads + companions]
            removals += [{lead, companion} for lead in line_leads for companion in companions if lead != companion]
            results = [_line_partitionable([item for item in items if item["id"] not in removed]) for removed in removals]
            if results and all(result is False for result in results):
                detail = "、".join(f"{item['id']}（{item['body_chars']}字）" for item in items) or "无成稿"
                gap = max(0, 2200 - info["actual_chars"])
                adjustment = (f"至少补 {gap} 字" if gap else "调整这些稿件篇幅，使每组为 2200–2800 字")
                blockers.append({"line": line, "actual_chars": info["actual_chars"],
                                 "shortfall": gap, "ids": [item["id"] for item in items],
                                 "action": f"仅补原线无法形成{line}版（{detail}）；将一个空槽改约{line}线，或在证据充足时{adjustment}后重算。"})
    # Give the hard blocker priority over a merely greedy residual estimate.
    # An estimated companion is a candidate, not proof of a full partition.
    available = [item for item in assigned if item["role"] == "普通陪稿"]
    for blocker in blockers:
        proposal = next((item for item in available if any(candidate["line"] == blocker["line"]
                        for candidate in item["eligible_reserves"])), None)
        if not proposal:
            continue
        available.remove(proposal)
        info = line_info[blocker["line"]]
        proposal.update(priority_line=blocker["line"],
                        suggested_chars=max(350, min(2800, info["page_gap"] or 2200)),
                        reason=(f"该线现有稿件无法按版面门槛分组；先考虑约陪稿补足"
                                f"{ '、'.join(info['unallocated_ids']) or '该线' }的候选组合，"
                                "须按补稿后的实际正文重新全刊分版。"))
    remaining_issue = max(0, 18000 - packed["quality"]["body_chars"] -
                          sum(item["suggested_chars"] for item in assigned))
    actions = [blocker["action"] for blocker in blockers]
    actions.extend(f"{item['slot']}：{item['reason']}" for item in assigned if item["role"] == "槽位条件冲突")
    if need_headline:
        actions.append("仍缺合适的 800–1200 字头版主稿。headline_options 按篇幅差额排序，正值需补证扩稿，负值可缩稿，由主编选定。")
    elif len(leads) == 1 and remaining_issue:
        actions.append(f"{leads[0]} 是当前唯一符合头版主稿要求的成稿，扩稿时注意保留该版位或另选头条。")
    if need_heavy:
        actions.append("仍缺独版重稿；另留一个空槽约 2200–2800 字分析或深挖，须有足量已核材料。")
    if remaining_issue:
        actions.append(f"按建议约稿后全刊仍约缺 {remaining_issue} 字；核查可扩写稿件或调整约稿。")
    if pending:
        actions.append("仍有未通过预审的选稿，其最终字数未知；原线可行性暂不能确定。")
    return {"status": "预算推算，非签样", "lines": line_info, "ready_headline_ids": leads, "headline_options": adjustments,
            "ready_heavy_ids": usable_heavy, "pending_ids": pending, "slots": assigned,
            "original_line_blockers": blockers, "actions": actions,
            "note": "按现有通过预审的正文估算；须在补稿后重新运行完整分版、核图及终审。"}


def save(root: Path, stamp: str, packed: dict, recovery: dict) -> dict:
    rows = {row["id"]: row for row in packed["quality"]["items"] if row["ok"]}
    desks = defaultdict(list)
    heavy = set(packed["quality"]["heavy_ids"])
    for draft in packed["items"]:
        sid = draft["id"]
        if sid in rows:
            desks[draft["line"]].append({"id": sid, "kind": draft["kind"], "body_chars": rows[sid]["body_chars"]})
    sections = {}
    for line in PAGE_LINES.values():
        ready = desks[line]
        long_reads = [s for s in ready if s["id"] in heavy and s["body_chars"] <= 2800]
        pages = [[s["id"]] for s in long_reads]
        remaining = [s for s in ready if s not in long_reads and s["kind"] != "快讯"]
        while group := _inner_page(remaining):
            pages.append(list(group))
            remaining = [s for s in remaining if s["id"] not in group]
        sections[line] = {"ready": ready, "inner_page_options": pages}
    path = root / "desk" / "版式" / f"{stamp}.预排.json"
    missing = max(0, 18000 - packed["quality"]["body_chars"])
    slots = recovery["open_slots"]
    advice = _budget_advice(root, stamp, packed, slots, desks, recovery)
    budgets = {item["slot"]: item["suggested_chars"] for item in advice["slots"]}
    result = {"date": stamp, "sections": sections, "open_slots": slots,
              "issue_shortfall": missing, "suggested_target_chars": budgets,
              "budget_advice": advice,
              "path": path.relative_to(root).as_posix()}
    data = json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")
    if not path.is_file() or path.read_bytes() != data:
        _atomic_write(path, data)
    return result


def plan(root: Path, stamp: str, packed: dict, *, stories: dict | None = None,
         _projecting: bool = False) -> dict:
    """Find a complete legal partition of the approved copy, without writing a layout.

    Figures are deliberately left to the editor: the returned pages assume no wide
    figure, and do not assert that the independent figure requirement is met.
    """
    quality = packed["quality"]
    short = not quality.get("ok") and quality.get("volume_only") and not _projecting
    if not quality.get("ok") and not short:
        return {"ok": False, "pages": [], "actions": ["正文预审未通过，先处理质量报告中的待返工稿件。"]}
    evidence = edition.load_evidence(root, stamp) if stories is None else stories
    rows = {row["id"]: row for row in quality["items"]}
    items = packed["items"]
    if len(items) > 20 or len({s["id"] for s in items}) != len(items) or set(rows) != set(evidence) or {s["id"] for s in items} != set(evidence):
        return {"ok": False, "pages": [], "actions": ["成稿与选稿不一致或超过 20 篇，请核对选稿及正文预审。"]}
    stories = []
    for item in items:
        sid = item["id"]
        if not rows[sid].get("ok") or item["line"] not in PAGE_LINES.values():
            return {"ok": False, "pages": [], "actions": [f"{sid} 未通过预审或采访线无对应版面，请核对。"]}
        stories.append({"id": sid, "line": item["line"], "kind": item["kind"],
                        "chars": rows[sid]["body_chars"], "heavy": sid in quality["heavy_ids"]})
    if (not short and sum(s["chars"] for s in stories) < 18000) or not any(s["heavy"] for s in stories):
        return {"ok": False, "pages": [], "actions": ["全刊正文不足 18000 字或缺少合格重稿，请先按正文预审补足。"]}

    @lru_cache(None)
    def partitions(indices: tuple[int, ...]):
        # Each legal subset is enumerated once; bit masks preserve indivisible copy.
        n = len(indices)
        if not n:
            return ()
        sizes = [stories[i]["chars"] for i in indices]
        briefs = sum(1 << j for j, i in enumerate(indices) if stories[i]["kind"] == "快讯")
        heavy = sum(1 << j for j, i in enumerate(indices) if stories[i]["heavy"])
        totals = [0] * (1 << n)
        groups = [[] for _ in range(n)]
        for mask in range(1, 1 << n):
            bit = mask & -mask
            j = bit.bit_length() - 1
            totals[mask] = totals[mask ^ bit] + sizes[j]
            if 2200 <= totals[mask] <= 2800 and (not mask & briefs or mask & briefs == briefs):
                groups[j].append(mask)
        @lru_cache(None)
        def visit(mask):
            if not mask:
                return {(0, False): ()}
            if totals[mask] < 2200:
                return {}
            first = (mask & -mask).bit_length() - 1
            results = {}
            for group in groups[first]:
                if group & mask != group:
                    continue
                is_heavy = group.bit_count() == 1 and bool(group & heavy)
                for (count, has_heavy), rest in visit(mask ^ group).items():
                    if count < 9:
                        results.setdefault((count + 1, has_heavy or is_heavy), (group, *rest))
            return results
        result = []
        for (count, has_heavy), masks in visit((1 << n) - 1).items():
            masks = sorted(masks, key=lambda m: bool(m & briefs))
            result.append((count, has_heavy, tuple(tuple(indices[j] for j in range(n) if m & (1 << j)) for m in masks)))
        return tuple(result)

    leads = []
    for i, story in enumerate(stories):
        if story["kind"] not in {"普通", "深挖"} or not 800 <= story["chars"] <= 1200:
            continue
        try:
            edition.check_headline(evidence[story["id"]])
        except (ValueError, KeyError, TypeError):
            continue
        leads.append(i)
    if short:
        result = {"ok": False, "pages": [], "actions": list(quality["errors"])}
        proposal = _revision_projection(root, stamp, packed, evidence, stories, leads)
        if proposal:
            result["revision_plan"] = proposal
            result["actions"].insert(0, "优先补足缺字版面，可同时解决全刊缺口。逐篇核实修订后重新 pack。")
        return result
    # Preserve the existing A1 choice when it is still an eligible headline.
    # A previous layout may be stale as a whole; its lead is only a preference,
    # and the full partition below must still pass with the current lineup.
    preferences = []
    for path in (root / "desk" / "版式" / f"{stamp}.json",
                 root / ".qwen" / "tmp" / f"pending-layout-{stamp}.json"):
        try:
            saved = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(saved, dict) or saved.get("date", stamp) != stamp:
                continue
            pages = saved.get("pages") or []
            first = next((page for page in pages if isinstance(page, dict) and page.get("id") == "a1"), {})
            selected = first.get("lead")
            if isinstance(selected, str) and selected not in preferences:
                preferences.append(selected)
        except (OSError, ValueError, TypeError):
            continue
    leads.sort(key=lambda i: preferences.index(stories[i]["id"]) if stories[i]["id"] in preferences else len(preferences))
    for lead in leads:
        companions = [i for i, s in enumerate(stories) if i != lead and s["kind"] == "普通"
                      and 350 <= s["chars"] <= 500]
        # A1's 1,400–1,900 target is a preference, not a condition for publishing.
        companions.sort(key=lambda i: (not 1400 <= stories[lead]["chars"] + stories[i]["chars"] <= 1900,
                                       abs(stories[lead]["chars"] + stories[i]["chars"] - 1650)))
        for companion in [*companions, None]:
            front = {lead} | ({companion} if companion is not None else set())
            choices = [(0, False, ())]
            for letter, line in PAGE_LINES.items():
                indices = tuple(i for i, s in enumerate(stories) if i not in front and s["line"] == line)
                if not indices:
                    options = ((0, False, ()),) if letter == "e" else ()
                else:
                    options = partitions(indices)
                choices = [(n + k, h or hh, pages + ((letter, groups),))
                           for n, h, pages in choices for k, hh, groups in options if n + k <= 9]
                if not choices:
                    break
            for count, has_heavy, sections in choices:
                if not (7 <= count <= 9 and has_heavy):
                    continue
                pages = [{"id": "a1", "label": "A1 头版", "flow": "n2", "lead": stories[lead]["id"],
                          "articles": [stories[companion]["id"]] if companion is not None else [], "shorts": []}]
                for letter, groups in sections:
                    for number, group in enumerate(groups, 1):
                        normal = [stories[i]["id"] for i in group if stories[i]["kind"] != "快讯"]
                        shorts = [stories[i]["id"] for i in group if stories[i]["kind"] == "快讯"]
                        pid = f"{letter}{number}"
                        pages.append({"id": pid, "label": f"{pid.upper()} {PAGE_LINES[letter]}", "flow": "n2",
                                      "lead": normal[0] if normal else "", "articles": normal[1:], "shorts": shorts})
                return {"ok": True, "pages": pages, "actions": [],
                        "note": "版面按无通栏图计算；配图须另行核实，通栏图会降低正文上限。"}
    actions = []
    if not leads:
        actions.append("头版缺少有一手或两条独立证据、正文 800–1200 字的普通稿或深挖；请核实证据并调整具体稿件。")
    for line in PAGE_LINES.values():
        line_stories = [s for s in stories if s["line"] == line]
        if not line_stories:
            if line != "评论":
                actions.append(f"{line}线缺稿：至少需要 2200 字组成一版。")
            continue
        total = sum(s["chars"] for s in line_stories)
        detail = "、".join(f"{s['id']}（{s['chars']}字）" for s in line_stories)
        actions.append(f"{line}线现有 {total} 字：{detail}；结合头版抽稿重新调整这些稿件，使每版 2200–2800 字、快讯集中末版。")
        # Give an actionable local gap, not a claim that this alone fixes the issue.
        reachable = {0: ()}
        for story in line_stories:
            for size, ids in tuple(reachable.items()):
                new_size = size + story["chars"]
                if new_size < 2200:
                    reachable.setdefault(new_size, (*ids, story["id"]))
        brief_ids = {s["id"] for s in line_stories if s["kind"] == "快讯"}
        eligible = [size for size, ids in reachable.items()
                    if not (set(ids) & brief_ids) or brief_ids <= set(ids)]
        nearest = max(eligible, default=0)
        if nearest:
            ids = reachable[nearest]
            actions.append(f"{line}线候选组合 {'、'.join(ids)} 共 {nearest} 字，距一版下限差 {2200 - nearest} 字；可在有事实依据时补充该组合，或替换稿件后重新检查全刊。")
    actions.append("全部稿件须排入 8–10 版且至少一篇重稿独占内版；请按上述各线稿件调整后重新检查。")
    result = {"ok": False, "pages": [], "actions": actions}
    if not _projecting:
        proposal = _revision_projection(root, stamp, packed, evidence, stories, leads)
        if proposal:
            result["revision_plan"] = proposal
            result["actions"].insert(0, "revision_plan 供主编一次判断缺口，先编配已有稿、短讯和资料栏。已采用稿不退写手。")
    return result


def _revision_projection(root: Path, stamp: str, packed: dict, evidence: dict,
                         stories: list[dict], leads: list[int]) -> dict | None:
    """Bounded search: preserve heavy copy, change at most one story per page."""
    if not leads or len(stories) > 20:
        return None
    deadline = time.monotonic() + 1.5
    @lru_cache(None)
    def options(indices: tuple[int, ...]):
        n = len(indices)
        if not n or n > 12:
            return ()
        totals = [0] * (1 << n)
        briefs = sum(1 << j for j, i in enumerate(indices) if stories[i]["kind"] == "快讯")
        groups = [[] for _ in indices]
        for mask in range(1, 1 << n):
            if mask % 256 == 0 and time.monotonic() > deadline:
                raise TimeoutError
            bit = mask & -mask
            j = bit.bit_length() - 1
            totals[mask] = totals[mask ^ bit] + stories[indices[j]]["chars"]
            if mask & briefs and mask & briefs != briefs:
                continue
            group = tuple(indices[k] for k in range(n) if mask & (1 << k))
            if all(stories[i]["kind"] == "快讯" for i in group):
                continue
            size = totals[mask]
            is_heavy = len(group) == 1 and stories[group[0]]["heavy"]
            if 2200 <= size <= 2800:
                groups[j].append((mask, is_heavy, None, 0))
            else:
                delta = 2200 - size if size < 2200 else 2800 - size
                for i in group:
                    story = stories[i]
                    desired = story["chars"] + delta
                    if story["heavy"] or story["kind"] == "快讯" or not 350 <= desired <= 2800:
                        continue
                    groups[j].append((mask, False, (i, desired, min(2800, desired + max(0, 2800 - (size + delta)))), abs(delta)))
        @lru_cache(None)
        def visit(mask):
            if time.monotonic() > deadline:
                raise TimeoutError
            if not mask:
                return {(0, False): (0, 0, (), ())}
            first = (mask & -mask).bit_length() - 1
            best = {}
            for group, is_heavy, edit, distance in groups[first]:
                if group & mask != group:
                    continue
                for (count, heavy), (nedit, cost, changes, pages) in visit(mask ^ group).items():
                    key = (count + 1, heavy or is_heavy)
                    value = (nedit + bool(edit), cost + distance,
                             changes + ((edit,) if edit else ()), pages + (group,))
                    if key not in best or value[:2] < best[key][:2]:
                        best[key] = value
            return best
        return tuple((count, heavy, *value) for (count, heavy), value in visit((1 << n) - 1).items())

    best = None
    for lead in leads:
        if time.monotonic() > deadline:
            return None
        companions = [None] + [i for i, item in enumerate(stories) if i != lead and item["kind"] == "普通"
                               and not item["heavy"] and 350 <= item["chars"] <= 700]
        for companion in companions:
            front = {lead} | ({companion} if companion is not None else set())
            edit = ((companion, 500, 500),) if companion is not None and stories[companion]["chars"] > 500 else ()
            if stories[lead]["chars"] + (min(500, stories[companion]["chars"]) if companion is not None else 0) > 2000:
                continue
            choices = {(0, False): (len(edit), sum(abs(stories[i]["chars"] - value) for i, value, _ in edit), edit)}
            for letter, line in PAGE_LINES.items():
                indices = tuple(i for i, item in enumerate(stories) if i not in front and item["line"] == line)
                if not indices and letter == "e":
                    continue
                try:
                    line_options = options(indices)
                except TimeoutError:
                    return None
                updated = {}
                for (count, heavy), (edits, cost, changes) in choices.items():
                    for n, has_heavy, added, extra, new_changes, _ in line_options:
                        key = (count + n, heavy or has_heavy)
                        value = (edits + added, cost + extra, changes + new_changes)
                        if key[0] <= 9 and (key not in updated or value[:2] < updated[key][:2]):
                            updated[key] = value
                choices = updated
                if not choices:
                    break
            for (count, heavy), (nedit, cost, changes) in choices.items():
                if not 7 <= count <= 9 or not heavy or not changes:
                    continue
                projected_total = sum(item["chars"] for item in stories) + sum(value - stories[i]["chars"] for i, value, _ in changes)
                if projected_total < 18000:
                    continue
                candidate = (nedit, cost, changes)
                if best is None or candidate[:2] < best[:2]:
                    best = candidate
    if best is None:
        return None
    _, cost, changes = best
    sizes = {stories[i]["id"]: value for i, value, _ in changes}
    projected = {**packed, "quality": {**packed["quality"], "items": [
        {**row, "body_chars": sizes.get(row["id"], row["body_chars"])} for row in packed["quality"]["items"]]}}
    projected["quality"]["body_chars"] = sum(row["body_chars"] for row in projected["quality"]["items"])
    if projected["quality"].get("volume_only") and projected["quality"]["body_chars"] >= 18000:
        projected["quality"].update(ok=True, volume_only=False, errors=[])
    checked = plan(root, stamp, projected, stories=evidence, _projecting=True)
    if not checked["ok"] or any(not page.get("lead") for page in checked["pages"]):
        return None
    revisions = []
    remaining_slack = projected["quality"]["body_chars"] - 18000
    for i, value, upper in changes:
        original = stories[i]["chars"]
        sid = stories[i]["id"]
        page = next(page for page in checked["pages"] if sid in [page.get("lead"), *page.get("articles", []), *page.get("shorts", [])])
        if page["id"] == "a1":
            lower, ceiling = 350, 500
        else:
            ids = [page["lead"], *page.get("articles", []), *page.get("shorts", [])]
            page_other = sum(sizes.get(item["id"], item["chars"]) for item in stories if item["id"] in ids and item["id"] != sid)
            lower, ceiling = max(350, 2200 - page_other), min(2800, 2800 - page_other)
        if value > original:
            minimum, maximum = value, min(upper, ceiling)
        else:
            minimum, maximum = max(lower, value - remaining_slack), value
            remaining_slack -= value - minimum
        if sum(changed in [page.get("lead"), *page.get("articles", []), *page.get("shorts", [])]
               for changed in sizes) > 1:
            minimum = maximum = value
        change = {"id": sid, "current_chars": original, "projected_chars": value,
                  "min_chars": minimum, "max_chars": maximum,
                  "evidence_digest": edition.story_digest(evidence[sid])}
        if value > original and page["id"] != "a1" and not any(other in sizes for other in ids if other != sid):
            # One page deficit can be met by a different story or shared among several.
            # These are alternatives to the projection, never simultaneous minima.
            change["page"] = page["id"]
            change["page_extra_range"] = [minimum - original, ceiling - original]
            change["alternative_ids"] = [item["id"] for item in stories if item["id"] in ids
                                         and item["id"] != sid and item["kind"] != "快讯" and not item["heavy"]]
            change["brief_ids"] = list(page.get("shorts", []))
            change["advice"] = ("主编按证据选择在同版快讯合订追加短讯、给相关稿增加有出处的正文资料栏、"
                                "分摊增量或换稿。先看同版全部稿，不要求反复扩写指定稿。每次只复审变动稿，重新 pack。")
        revisions.append(change)
    return {"status": "数值投影，非成稿或签样", "revisions": revisions, "revision_count": len(revisions),
            "total_change_chars": cost, "projected_total_chars": projected["quality"]["body_chars"],
            "pages": checked["pages"], "note": "区间需以可核实证据支持；正式修订落稿后必须重新 pack、复排和终审。"}
