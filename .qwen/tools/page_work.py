"""Pre-plan ready desks while another assignment is being replaced."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache

import edition
import json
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
    budgets = {}
    flexible = []
    for slot in slots:
        if slot["requires_heavy"] or slot.get("headline"):
            budgets[slot["withdrawn_id"]] = 2600 if slot["requires_heavy"] else 1000
        else:
            flexible.append(slot)
    remaining = max(0, missing - sum(budgets.values()))
    for index, slot in enumerate(flexible):
        share = (remaining + len(flexible) - index - 1) // (len(flexible) - index)
        low, high = (100, 300) if slot["kind"] == "快讯" else (350, 2800)
        budgets[slot["withdrawn_id"]] = min(high, max(low, share))
        remaining = max(0, remaining - budgets[slot["withdrawn_id"]])
    result = {"date": stamp, "sections": sections, "open_slots": slots,
              "issue_shortfall": missing, "suggested_target_chars": budgets,
              "path": path.relative_to(root).as_posix()}
    data = json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")
    if not path.is_file() or path.read_bytes() != data:
        _atomic_write(path, data)
    return result


def plan(root: Path, stamp: str, packed: dict, *, stories: dict | None = None) -> dict:
    """Find a complete legal partition of the approved copy, without writing a layout.

    Figures are deliberately left to the editor: the returned pages assume no wide
    figure, and do not assert that the independent figure requirement is met.
    """
    quality = packed["quality"]
    if not quality.get("ok"):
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
    if sum(s["chars"] for s in stories) < 18000 or not any(s["heavy"] for s in stories):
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
    for lead in leads:
        companions = [None] + [i for i, s in enumerate(stories) if i != lead and s["kind"] == "普通" and s["chars"] <= 500]
        for companion in companions:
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
    return {"ok": False, "pages": [], "actions": actions}
