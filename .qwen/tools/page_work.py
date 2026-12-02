"""Pre-plan ready desks while another assignment is being replaced."""
from __future__ import annotations

from collections import defaultdict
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
    result = {"date": stamp, "sections": sections, "open_slots": recovery["open_slots"],
              "path": path.relative_to(root).as_posix()}
    data = json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")
    if not path.is_file() or path.read_bytes() != data:
        _atomic_write(path, data)
    return result
