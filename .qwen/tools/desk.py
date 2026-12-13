"""星期时报脚本入口。经 MCP 服务器 desk 调用；不要用 shell 跑本目录。"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import catalog  # noqa: E402
import edition  # noqa: E402
from utf8io import dump  # noqa: E402

ROOT = catalog.ROOT


def _cfg(root: Path) -> dict:
    return catalog.load(root)


def _stamp(raw: str | None) -> str:
    return edition.issue_date(raw or date.today().isoformat()).isoformat()


def _dest(root: Path, stamp: str) -> Path:
    path = root / "desk" / "素材" / stamp
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def cmd_hot(args) -> dict:
    root = Path(args.root)
    stamp = _stamp(args.date)
    cfg = _cfg(root)
    start, end = catalog.window(stamp)
    dest = _dest(root, stamp)
    if date.today().isoformat() >= end:
        rows, _, _ = catalog.collect_sources(cfg, dest / ".source-cache", start, end,
                                             lines=(), prefer_cache=True, historical=True)
        if not rows:
            try:
                clue = json.loads((dest / "线索.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                clue = {}
            rows = [{**row, "line": line, "role": "clue"} for line in catalog.LINES
                    for row in _hot_for_line(dest, clue, line, start, end)]
        return {"ok": bool(rows), "cmd": "hot", "date": stamp, "n": len(rows),
                "by_line": {line: [row for row in rows if row.get("line") == line] for line in catalog.LINES},
                "error": None if rows else "no in-window historical snapshot"}
    rows = catalog.collect_hot(cfg)
    by_line = {k: [] for k in catalog.LINES}
    for it in rows:
        line = it.get("line")
        if line in by_line:
            by_line[line].append(it)
    out = {
        "ok": True,
        "cmd": "hot",
        "date": stamp,
        "n": len(rows),
        "headline_pool": catalog.headline_pool(rows),
        "by_line": {k: v[:20] for k, v in by_line.items()},
        "counts": {k: len(v) for k, v in by_line.items()},
    }
    dest = _dest(root, stamp)
    _write(dest / "榜单.json", out)
    return out


def _urls_from_clue(clue: dict, line: str) -> list[dict]:
    keys = ("title", "url", "date", "source", "labs")
    out = []
    for it in clue.get("fetch_urls") or []:
        if it.get("line") != line:
            continue
        row = {k: it.get(k) for k in keys}
        row["labs"] = row.get("labs") or []
        out.append(row)
        if len(out) >= 12:
            break
    return out


def _hot_slice(items: list | None, line: str, limit: int = 12) -> list[dict]:
    names = {"微博热搜", "百度热搜", "百度财经", "百度电影", "百度电视剧"}
    out = []
    for it in items or []:
        if it.get("line") and it.get("line") != line:
            continue
        title = (it.get("title") or "").strip()
        if not title:
            continue
        src = it.get("source") or ""
        if it.get("role") != "clue" and src not in names:
            continue
        out.append(
            {"title": title, "source": src, "rank": it.get("rank"), "heat": it.get("heat")}
        )
        if len(out) >= limit:
            break
    return out


def _hot_for_line(dest: Path, clue: dict, line: str, start: str, end: str) -> list[dict]:
    board_path = dest / "榜单.json"
    if board_path.is_file():
        try:
            board = json.loads(board_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            board = {}
        observed = board.get("observed_date") or date.fromtimestamp(board_path.stat().st_mtime).isoformat()
        if not start <= observed < end:
            board = {}
        by = (board.get("by_line") or {}).get(line) if isinstance(board, dict) else None
        hot = _hot_slice(by, line)
        if hot:
            return hot
    clue_path = dest / "线索.json"
    if not clue_path.is_file() or not start <= date.fromtimestamp(clue_path.stat().st_mtime).isoformat() < end:
        return []
    by = (clue.get("by_line") or {}).get(line) if isinstance(clue, dict) else None
    return _hot_slice(by, line)


def _legacy_feeds(dest: Path, start: str, end: str) -> dict:
    try:
        data = json.loads((dest / "线索.json").read_text(encoding="utf-8"))
        feeds = data.get("feeds") or {}
        return {line: [row for row in feeds.get(line, []) if isinstance(row, dict)
                       and row.get("date") and catalog.in_window(row["date"], start, end)]
                for line in catalog.LINES}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _read_archive(dest: Path, stamp: str) -> list:
    path = dest / "资料.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("date") != stamp or not isinstance(data.get("materials"), list):
            raise ValueError("invalid archive structure or date")
        if any(not isinstance(row, dict) for row in data["materials"]):
            raise ValueError("invalid archive item")
        return data["materials"]
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f"资料归档无法读取，已保留原文件 {path}: {exc}") from exc


def _reserve_leads(root: Path, stamp: str, line: str, archive: list, clue: dict) -> list:
    """Surface only saved, unoccupied source leads; every item still needs verification."""
    import source_archive
    try:
        document = edition._read_evidence_document(root, stamp)
        state = edition._recovery_state(document)
    except ValueError:
        return []
    if not state["open_slots"]:
        return []
    occupied = list(document.get("stories", []))
    for key in ("reserves", "withdrawn", "declined_reserves"):
        occupied.extend(record.get("story", {}) for record in state.get(key, {}).values() if isinstance(record, dict))
    used_urls = {catalog.canonical_url(source.get("url") or "") for story in occupied
                 if isinstance(story, dict) for source in story.get("sources", []) if isinstance(source, dict)}
    used_titles = {catalog.normalized_title(str(story.get("title") or ""))
                   for story in occupied if isinstance(story, dict) and story.get("title")}
    start, end = catalog.window(stamp)
    candidates = []
    for row in archive:
        if not isinstance(row, dict):
            continue
        snapshot = row.get("snapshot") if isinstance(row.get("snapshot"), dict) else {}
        candidates.append((row, source_archive._valid_snapshot(root, row), snapshot))
    for key in ("feeds", "by_line"):
        groups = clue.get(key) or {}
        if isinstance(groups, dict):
            for group, rows in groups.items():
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if isinstance(row, dict):
                        candidates.append(({**row, "line": row.get("line") or group}, False, {}))
    for row in clue.get("fetch_urls") or []:
        if isinstance(row, dict):
            candidates.append((row, False, {}))
    found = {}
    for row, original, snapshot in candidates:
        url = row.get("url") or ""
        key = catalog.canonical_url(url)
        aliases = {key, catalog.canonical_url(snapshot.get("original_url") or ""),
                   catalog.canonical_url(snapshot.get("final_url") or "")}
        title = str(row.get("title") or "")
        title_key = catalog.normalized_title(title)
        row_line = row.get("line") or ""
        if not key or aliases & used_urls or (title_key and title_key in used_titles) or row_line not in ("", line):
            continue
        published = str(row.get("published_date") or row.get("date") or "")
        try:
            day = date.fromisoformat(published[:10]).isoformat() if published else ""
        except ValueError:
            day = ""
        if day and not start <= day < end:
            continue
        entry = {"title": title, "url": url, "source": row.get("source") or "", "line": row_line,
                 "line_status": "已归线" if row_line else "未归线",
                 "published_date": day, "date_status": "窗口内" if day else "缺日期",
                 "original_available": original, "type": "留存原件" if original else "待核实线索",
                 "note": "须核实事件、日期、采访线及证据；线索和热榜不等于已核事实。"}
        if original:
            entry["snapshot"] = snapshot
            entry["excerpt"] = str(row.get("excerpt") or "")[:600]
        score = (not original, not bool(row_line), not bool(day))
        if key not in found or score < found[key][0]:
            found[key] = (score, entry)
    ordered = [entry for _, entry in sorted(found.values(), key=lambda pair: pair[0])]
    originals = [entry for entry in ordered if entry["original_available"]]
    clues = [entry for entry in ordered if not entry["original_available"]]
    selected = originals[:6] + clues[:6]
    selected += (originals[6:] if len(clues) < 6 else clues[6:])[:12 - len(selected)]
    return selected


def cmd_feed(args) -> dict:
    """Expose only daily-collected originals; do not refetch at selection time."""
    import source_archive
    root = Path(args.root)
    stamp = _stamp(args.date)
    line = args.line
    if line not in catalog.LINES:
        return {"ok": False, "error": f"unknown line {line}"}
    dest = _dest(root, stamp)
    start, end = catalog.window(stamp)
    archived = []
    for row in _read_archive(dest, stamp):
        if (row.get("line") != line or not row.get("url")
                or not catalog.in_window(str(row.get("published_date") or ""), start, end)):
            continue
        try:
            if source_archive._valid_snapshot(root, row):
                archived.append(row)
        except (OSError, ValueError):
            continue
    materials = [{**{key: row.get(key) for key in ("title", "source", "url", "published_date", "fetched_date", "excerpt_origin")},
                  "excerpt": str(row.get("excerpt") or "")[:600], "snapshot": row.get("snapshot"),
                  "materials_path": f"desk/素材/{stamp}/资料.json"} for row in archived]
    out = {"ok": bool(materials), "cmd": "feed", "via": "daily_originals", "date": stamp, "line": line,
           "window": {"start": start, "end": end, "end_exclusive": True},
           "n": len(materials), "materials_total": len(materials), "originals_total": len(materials),
           "materials_path": f"desk/素材/{stamp}/资料.json" if (dest / "资料.json").is_file() else None,
           "materials": materials, "fetch_urls": [], "hot": [], "hot_n": 0, "clues": [], "sources": [],
           "labs": {}, "labs_missing": [],
           "reserve_candidates": _reserve_leads(root, stamp, line, archived, {}),
           "catalog": f"desk/素材/{stamp}/目录-{line}.json"}
    _write(dest / f"目录-{line}.json", {**out, "items": materials})
    return out


def cmd_quotes(args, refresh: bool = False) -> dict:
    root = Path(args.root)
    stamp = _stamp(args.date)
    cfg = _cfg(root)
    dest = _dest(root, stamp)
    # A legacy snapshot without date metadata is usable only if its file timestamp
    # proves it was collected inside the issue window.
    start, end = catalog.window(stamp)
    saved = {}
    for path in (dest / "行情.json", dest / "线索.json"):
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            candidate = obj.get("quotes") if path.name == "线索.json" else obj
            observed = candidate.get("observed_date") or date.fromtimestamp(path.stat().st_mtime).isoformat()
            if start <= observed < end and candidate.get("rows"):
                saved = candidate
                break
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    if saved and not refresh:
        data = {**saved, "snapshot": "cached"}
    elif date.today().isoformat() >= end:
        data = {"ok": False, "rows": [], "error": "no in-window historical snapshot"}
    elif date.today().isoformat() < start:
        data = {"ok": False, "rows": [], "error": "outside issue window"}
    else:
        data = catalog.quotes(cfg, saved.get("by_source") or {})
        data["observed_date"] = date.today().isoformat()
        _write(dest / "行情.json", data)
    data["cmd"] = "quotes"
    data["date"] = stamp
    dest = _dest(root, stamp)
    lines = [f"# 行情 · {stamp}", ""]
    if data.get("ok"):
        for row in data["rows"]:
            via = row.get("via") or ""
            tag = f" · {via}" if via else ""
            if (data.get(via) or {}).get("reused"):
                tag += " · 沿用本期先前获取"
            lines.append(
                f"- {row['name']} {row['code']} 收 {row['price']} 涨跌 {row['change']}（{row['pct']}%）{tag}"
            )
        lines.append("")
        for src in data.get("sources") or [data.get("source")]:
            if src:
                lines.append(f"出处：{src}")
    else:
        lines.append("未获取")
    (dest / "行情.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return data


def cmd_plan(args) -> dict:
    root = Path(args.root)
    stamp = _stamp(args.date)
    cfg = _cfg(root)
    start, end = catalog.window(stamp)
    dest = _dest(root, stamp)
    hot_rows, feeds, statuses = catalog.collect_sources(cfg, dest / ".source-cache", start, end,
                                                         prefer_cache=True, historical=date.today().isoformat() >= end)
    legacy_hot_observed = None
    if not hot_rows:
        for snapshot in (dest / "榜单.json", dest / "线索.json"):
            try:
                obj = json.loads(snapshot.read_text(encoding="utf-8"))
                observed = obj.get("observed_date") or date.fromtimestamp(snapshot.stat().st_mtime).isoformat()
                if start <= observed < end:
                    legacy_hot_observed = observed
                    break
            except (OSError, ValueError, AttributeError):
                pass
        try:
            old_clue = json.loads((dest / "线索.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old_clue = {}
        for line in catalog.LINES:
            hot_rows.extend({**row, "line": line, "role": "clue"}
                            for row in _hot_for_line(dest, old_clue, line, start, end))
        if hot_rows:
            statuses.append({"id": "legacy:hot", "status": "cached", "n": len(hot_rows)})
    legacy = _legacy_feeds(dest, start, end)
    for line in catalog.LINES:
        if not feeds[line] and legacy.get(line):
            feeds[line] = legacy[line]
            statuses.append({"id": "legacy:clue", "line": line, "status": "cached", "n": len(feeds[line])})
    by_line = {k: [] for k in catalog.LINES}
    for it in hot_rows:
        line = it.get("line")
        if line in by_line:
            by_line[line].append(it)
    feed_rows: list[dict] = []
    for line in catalog.LINES:
        items = feeds[line]
        feed_rows += items
        for it in items:
            if it.get("line") == line:
                by_line[line].append(it)
        by_line[line] = catalog.dedupe(by_line[line])
    quotes = cmd_quotes(args)
    archive = _read_archive(dest, stamp)
    material_counts = {line: sum(1 for row in archive if row.get("line") == line and row.get("url") and row.get("excerpt"))
                       for line in catalog.LINES}
    labs = catalog.lab_status(hot_rows + feed_rows, cfg, start, end)
    out = {
        "ok": any(material_counts.values()) or any(x["status"] in {"ok", "cached", "degraded"} for x in statuses) or bool(quotes.get("ok")),
        "cmd": "plan",
        "date": stamp,
        "window": {"start": start, "end": end, "end_exclusive": True},
        "sources": statuses,
        "headline_pool": catalog.headline_pool(hot_rows),
        "by_line": {k: v[:20] for k, v in by_line.items()},
        "feeds": feeds,
        "labs": labs,
        "fetch_urls": catalog.fetch_urls(by_line),
        "quotes": quotes,
        "hot_n": len(hot_rows),
        "feed_n": len(feed_rows),
    }
    dest = _dest(root, stamp)
    _write(dest / "线索.json", out)
    hot_by = {k: [] for k in catalog.LINES}
    for it in hot_rows:
        if it.get("line") in hot_by:
            hot_by[it["line"]].append(it)
    _write(
        dest / "榜单.json",
        {
            "ok": True,
            "date": stamp,
            "observed_date": legacy_hot_observed,
            "n": len(hot_rows),
            "headline_pool": out["headline_pool"],
            "by_line": {k: v[:20] for k, v in hot_by.items()},
            "counts": {k: len(v) for k, v in hot_by.items()},
        },
    )
    fetch_n = {}
    for line in catalog.LINES:
        fetch_n[line] = sum(1 for u in out["fetch_urls"] if u.get("line") == line)
    hit = (labs.get("hit") or {})
    return {
        "ok": out["ok"],
        "cmd": "plan",
        "date": stamp,
        "window": out["window"],
        "hot_n": out["hot_n"],
        "feed_n": out["feed_n"],
        "sources": statuses,
        "quotes_status": {name: quotes.get(name) for name in ("tencent", "baidu")},
        "quotes_n": len(quotes.get("rows") or []),
        "labs_missing": labs.get("missing") or [],
        "labs_hit_n": {k: len(v) for k, v in hit.items()},
        "fetch_n": fetch_n,
        "headline_pool": [
            {"title": it.get("title"), "line": it.get("line"), "rank": it.get("rank")}
            for it in (out.get("headline_pool") or [])[:12]
        ],
        "materials_path": f"desk/素材/{stamp}/资料.json" if (dest / "资料.json").is_file() else None,
        "materials_counts": material_counts,
        "clue": f"desk/素材/{stamp}/线索.json",
    }


def cmd_collect(args) -> dict:
    import source_archive

    root = Path(args.root)
    stamp = _stamp(args.date)
    start, end = catalog.window(stamp)
    dest = _dest(root, stamp)
    prior = _read_archive(dest, stamp)
    prior_urls = {catalog.canonical_url(row.get("url") or "") for row in prior}
    _, feeds, statuses = catalog.collect_sources(_cfg(root), dest / ".source-cache",
                                                 start, end, include_hot=True,
                                                 historical=date.today().isoformat() >= end)
    captures, problems = [], []
    available_before = source_archive.available_originals(root, stamp)
    def retain(line, row, url, raw, ctype, final_url):
        try:
            captured = source_archive.save_response(root, stamp, url, raw, ctype, final_url,
                line=line, title=row.get("title") or "", published_date=row.get("date") or "",
                source=row.get("source") or "")
            captures.append(captured)
            return captured
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
    def failed(url, reason):
        problems.append({"url": url, "error": reason})
    materials = catalog.collect_materials(feeds, prior, date.today().isoformat(),
                                          allow_fetch=date.today().isoformat() < end, on_page=retain,
                                          snapshot_valid=lambda row: source_archive._valid_snapshot(root, row),
                                          on_failure=failed)
    materials = source_archive.merge(root, stamp, materials)
    quotes = cmd_quotes(args, refresh=True)
    return {"materials_path": f"desk/素材/{stamp}/资料.json", "materials_total": len(materials),
            "materials_added": sum(1 for row in materials if catalog.canonical_url(row.get("url") or "") not in prior_urls),
            "originals_saved": sum(1 for row in captures if not row.get("cached")),
            "originals_reused": sum(1 for key in prior_urls if key in available_before),
            "original_errors": problems[:20],
            "ok": any(feeds.values()) or any(item["status"] in {"ok", "cached", "degraded"} for item in statuses),
            "date": stamp, "counts": {line: len(rows) for line, rows in feeds.items()}, "sources": statuses,
            "quotes_status": {name: quotes.get(name) for name in ("tencent", "baidu")}}


def cmd_source(args) -> dict:
    import source_archive

    root = Path(args.root).resolve()
    stamp = _stamp(args.date)
    if getattr(args, "selected", False):
        from concurrent.futures import ThreadPoolExecutor
        stories = edition.load_evidence(root, stamp)
        requested = {}
        for story in stories.values():
            for source in story["sources"]:
                key = catalog.canonical_url(source["url"])
                if key and key not in requested:
                    requested[key] = {"url": source["url"], "line": story["line"],
                                      "title": source.get("name") or story.get("title") or "",
                                      "published_date": source.get("published_at") or "",
                                      "source": source.get("origin") or ""}
        archived = source_archive.read(root, stamp)["materials"]
        valid = {catalog.canonical_url(row.get("url") or "") for row in archived
                 if source_archive._valid_snapshot(root, row)}
        missing = [row for key, row in requested.items() if key not in valid]
        offset = getattr(args, "offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("offset 须为非负整数")
        batch = missing[offset:offset + 8]
        def one(row):
            try:
                return source_archive.capture(root, stamp, row["url"], line=row["line"],
                                              title=row["title"], published_date=row["published_date"],
                                              source=row["source"])
            except (OSError, ValueError) as exc:
                return {"ok": False, "url": row["url"], "error": str(exc)}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(one, batch))
        successful = [r for r in results if r.get("ok")]
        errors = [{"url": r.get("url"), "error": r.get("error")} for r in results if not r.get("ok")]
        remaining = len(missing) - len(successful)
        # Offset refers to the original missing list; successful captures disappear on
        # the next call, so advance only past this batch's failures.
        next_offset = offset + len(errors) if offset + len(batch) < len(missing) else None
        return {"ok": True, "cmd": "source", "date": stamp, "selected": True,
                "total": len(requested), "reused": len(valid & requested.keys()),
                "attempted": len(batch), "saved": len(successful), "remaining": remaining,
                "complete": remaining == 0, "failures": errors, "next_offset": next_offset,
                "captured": [{"url": r.get("url"), "snapshot": r.get("snapshot")} for r in successful]}
    result = source_archive.capture(root, stamp, args.url, line=getattr(args, "line", "") or "",
                                    title=getattr(args, "title", "") or "",
                                    published_date=getattr(args, "published_date", "") or "")
    result["cmd"] = "source"
    result["date"] = stamp
    if result.get("ok"):
        result["body"] = (root / result["snapshot"]["body_path"]).read_text(encoding="utf-8")
    return result


def cmd_source_status(args) -> dict:
    import source_archive
    report = source_archive.evidence_report(Path(args.root), _stamp(args.date))
    sid = getattr(args, "id", "")
    if sid:
        row = next((row for row in report["stories"] if row["id"] == sid), None)
        if row is None:
            raise ValueError("该 ID 不在本期选稿中")
        return {"ok": True, "date": report["date"], "complete": report["complete"], "story": row}
    brief = []
    for row in report["stories"]:
        by_status = {}
        for fact in row["facts"]:
            by_status.setdefault(fact["status"], []).append(fact["number"])
        brief.append({"id": row["id"], "evidence_digest": row["evidence_digest"], "status": row["status"],
                      "fact_numbers": by_status})
    return {**report, "stories": brief, "next": "按 ID 查询原件链接、哈希和对应事实，再处理该稿。"}


def cmd_check(args) -> dict:
    cfg = _cfg(Path(args.root))
    rows = catalog.check_feeds(cfg)
    return {"ok": True, "cmd": "check", "n": len(rows), "feeds": rows}


def cmd_probe(args) -> dict:
    cfg = _cfg(Path(args.root))
    rows = catalog.probe(args.url, cfg)
    return {"ok": True, "cmd": "probe", "url": args.url, "tries": rows}


def cmd_serve(args) -> dict:
    import llama

    if args.probe:
        import api

        return api.status()
    return llama.serve()


def cmd_api(args) -> dict:
    import api

    return api.status()


def cmd_ingest(args) -> dict:
    stamp = _stamp(args.date)
    line = (args.line or "").strip()
    kind = (args.kind or "").strip()
    title = (args.title or "").strip()
    body = (args.body or "").strip()
    body_file = (getattr(args, "body_file", None) or "").strip()
    if body_file:
        body = Path(body_file).read_text(encoding="utf-8").strip()
    if line not in catalog.LINES_ALL:
        return {"ok": False, "error": f"线名必须是 {'／'.join(catalog.LINES_ALL)}"}
    if kind not in {"深挖", "普通", "快讯", "补"}:
        return {"ok": False, "error": "kind 必须是 深挖／普通／快讯／补"}
    if not title or not body:
        return {"ok": False, "error": "need title,body"}
    url = (args.url or "").strip() or "未获取"
    day = (args.day or "").strip() or stamp
    note = (args.note or "").strip() or title
    pic = (args.pic or "").strip() or "无"
    folder = Path(args.root) / "desk" / "素材" / stamp / line
    stem = catalog.next_stem(folder, kind)
    path = folder / f"{stem}.md"
    if kind == "快讯":
        block = (
            f"## 快讯 · {title}\n"
            f"出处：{url}\n"
            f"日期：{day}\n"
            f"短讯：\n{body.strip()}\n"
        )
        if path.is_file():
            prev = path.read_text(encoding="utf-8").rstrip() + "\n\n"
        else:
            prev = f"# {line} · 快讯 · {stamp}\n\n"
        path.write_text(prev + block, encoding="utf-8")
        file_kind = "快讯"
    else:
        file_kind = "普通" if kind == "补" else kind
        text = (
            f"# {title}\n"
            f"线：{line}\n"
            f"性质：{file_kind}\n"
            f"出处：{url}\n"
            f"日期：{day}\n"
            f"要点：{note}\n"
            f"图片线索：{pic}\n"
            f"素材整理：\n{body.strip()}\n"
        )
        path.write_text(text, encoding="utf-8")
    rel = str(path.relative_to(Path(args.root))).replace("\\", "/")
    sid = f"{line}-{stem}"
    n_flash = catalog.flash_n(path.read_text(encoding="utf-8")) if file_kind == "快讯" else 0
    out = {
        "ok": True,
        "cmd": "ingest",
        "date": stamp,
        "line": line,
        "kind": file_kind,
        "id": sid,
        "path": rel,
        "source": rel,
        "title": title[:40],
    }
    if file_kind == "快讯":
        out["n_flash"] = n_flash
    if url != "未获取":
        import source_archive
        try:
            captured = source_archive.capture(Path(args.root), stamp, url, line=line, title=title, published_date=day)
            out["source_capture"] = {key: captured.get(key) for key in ("ok", "cached", "url", "snapshot", "error") if key in captured}
        except (OSError, ValueError) as exc:
            out["source_capture"] = {"ok": False, "error": str(exc)}
    return out


def _load_body(args) -> str:
    body = (getattr(args, "body", None) or "").strip()
    body_file = (getattr(args, "body_file", None) or "").strip()
    if body_file:
        body = Path(body_file).read_text(encoding="utf-8").strip()
    return body


def _page_ids(page: dict) -> list[str]:
    return [sid for sid in [page.get("lead"), *page.get("articles", []), *page.get("shorts", [])] if sid]


def _preflight_queue(root: Path, stamp: str) -> dict:
    """Expose outstanding independent checks without holding up other work."""
    import copy_review
    try:
        rows = copy_review.inputs(root, stamp, include_originals=False)["drafts"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "unknown", "action": f"预审清单读取失败，请用 review_inputs(group='drafts') 复查：{exc}"}
    review, returned, missing = [], [], []
    for sid, row in rows.items():
        if row["status"] == "ready":
            continue
        if not row.get("draft_sha256"):
            missing.append(sid)
        elif row.get("review_status") in {"硬伤", "待核"}:
            returned.append(sid)
        else:
            review.append(sid)
    queue = {"status": "pending" if review or returned or missing else "ready",
             "review_ids": review, "returned_ids": returned, "missing_ids": missing,
             "headline_edit": "仅改见报标题用稿件 hed，选题 title 不随之改动。无需重算 evidence_digest，改稿只核改动及关联内容。"}
    if review or returned:
        queue["action"] = ("将 review_ids 和 returned_ids 合并交 select 的 proofread 操作。一次传 ids 数组，"
                           "核稿人据原件直接改错签收，无需另开会话。全部通过后 compose。")
    return queue


def _save_layout(root: Path, stamp: str, raw: str) -> dict:
    import copywrite
    import publish

    edition.require_closed(root, stamp)
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) - {"pages", "figures", "title_suffix"}:
        raise ValueError("版式只接收 pages、figures 与 title_suffix")
    pages = data.get("pages")
    figures = data.get("figures", [])
    if not isinstance(pages, list) or not pages or not isinstance(figures, list):
        raise ValueError("版式须包含 pages 数组及可选的 figures 数组")
    stories = edition.load_evidence(root, stamp)
    digest = edition.story_digest(stories)
    packed = copywrite.pack(root, stamp)
    quality = packed["quality"]
    if not quality["ok"]:
        return {"ok": False, "error": "正文预审未通过，请按稿件 ID 返工后再分版", "quality": quality}
    drafts = {item["id"]: item for item in packed["items"]}

    page_ids = set()
    placements = {}
    for page in pages:
        if not isinstance(page, dict):
            raise ValueError("每版须为对象")
        pid = page.get("id")
        if not isinstance(pid, str) or not re.fullmatch(r"[a-f][1-9][0-9]*", pid) or pid in page_ids:
            raise ValueError("版号无效或重复")
        page_ids.add(pid)
        if not isinstance(page.get("label"), str) or not page["label"].strip():
            raise ValueError(f"{pid} 缺少版名")
        if page.get("flow", "n2") not in {"n1", "n2", "n3"}:
            raise ValueError(f"{pid} 栏数只支持 n1、n2、n3")
        page.setdefault("flow", "n2")
        if page.get("spacing", "normal") not in {"normal", "compact"}:
            raise ValueError(f"{pid} 的 spacing 只接受 normal 和 compact")
        for key in ("articles", "shorts"):
            ids = page.setdefault(key, [])
            if not isinstance(ids, list) or any(not isinstance(sid, str) for sid in ids):
                raise ValueError(f"{pid} 的 {key} 须为稿件 ID 数组")
        if not isinstance(page.get("lead", ""), str) or not _page_ids(page):
            raise ValueError(f"{pid} 缺少有效稿件")
        for sid in _page_ids(page):
            if sid not in stories or sid not in drafts or sid in placements:
                raise ValueError(f"稿件未选、待写或重复上版：{sid}")
            placements[sid] = pid
        for sid in page["shorts"]:
            if stories[sid]["kind"] != "快讯":
                raise ValueError(f"快讯位只收快讯：{sid}")

    if pages[0].get("id") != "a1" or not pages[0].get("lead"):
        raise ValueError("首版须为 A1 并指定头条")
    edition.check_headline(stories[pages[0]["lead"]])
    if placements.keys() != stories.keys():
        missing = "、".join(stories.keys() - placements.keys())
        raise ValueError(f"入选稿件缺少版位：{missing}")

    figure_ids = set()
    for fig in figures:
        if not isinstance(fig, dict) or not isinstance(fig.get("id"), str) or not edition.ID.fullmatch(fig["id"]):
            raise ValueError("图位缺少有效 ID")
        sid = fig.get("article")
        if not isinstance(sid, str) or sid not in placements or fig["id"] in figure_ids:
            raise ValueError(f"图位未绑定入选稿件或 ID 重复：{fig['id']}")
        figure_ids.add(fig["id"])
        if fig.get("class", "wrap") not in {"wrap", "poster", "wide"}:
            raise ValueError(f"未知图位样式：{fig['id']}")
        fig["page"] = placements[sid]

    data["slots"] = [{"id": sid, "line": item["line"], "kind": item["kind"], "source": item["source"],
                      "chars": item["chars"], "copy_chars": item["chars"], "title": item["hed"]}
                     for sid, item in drafts.items()]
    path = root / "desk" / "版式" / f"{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with edition.assignment_lock(root, stamp):
        edition.require_closed(root, stamp)
        if edition.issue_digest(root, stamp) != digest:
            raise ValueError("排版期间在选稿已变化，按新的 pack 重排")
        data["assignment_digest"] = digest
        publish._atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    (path.parent / f"{stamp}.预排.json").unlink(missing_ok=True)
    return {"ok": True, "path": path.relative_to(root).as_posix(), "n_pages": len(pages),
            "n_slots": len(placements), "ids": list(placements), "preflight": _preflight_queue(root, stamp)}


def _record_review_feedback(root: Path, stamp: str, kind: str, error: str) -> None:
    """Keep the station's rejection available when the next editor session resumes."""
    import publish
    manifest = root / "desk" / "版面" / stamp / "候选" / "manifest.json"
    if manifest.is_file():
        try:
            fingerprint = json.loads(manifest.read_text(encoding="utf-8"))["fingerprint"]
        except (OSError, ValueError, TypeError, KeyError):
            return
        target = root / "schedule" / stamp / f"{kind}-feedback.json"
        publish._atomic_write(target, json.dumps({"fingerprint": fingerprint, "error": error},
                                                 ensure_ascii=False).encode("utf-8"))


def cmd_put(args) -> dict:
    stamp = _stamp(args.date)
    kind = (args.kind or "").strip()
    raw = _load_body(args)
    root = Path(args.root)
    if not raw:
        return {"ok": False, "error": "need body"}
    if kind == "版式":
        return _save_layout(root, stamp, raw)
    if kind == "稿件预审":
        import copy_review
        return copy_review.save(root, stamp, json.loads(raw))
    if kind == "核稿":
        request = json.loads(raw)
        if isinstance(request, dict) and request.get("operation") == "project_preflight":
            import copy_review
            return copy_review.project(root, stamp)
    if kind == "终审":
        import publish
        try:
            record = json.loads(raw)
            fingerprint = publish.validate_automatic_final(root, stamp, record)
            dest = root / "desk" / "版面" / stamp / "终审.json"
            publish._atomic_write(dest, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            (root / "schedule" / stamp / f"{kind}-feedback.json").unlink(missing_ok=True)
            return {"ok": True, "cmd": "put", "kind": kind, "path": dest.relative_to(root).as_posix(),
                    "fingerprint": fingerprint}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            _record_review_feedback(root, stamp, kind, str(exc))
            return {"ok": False, "error": str(exc)}
    if kind in {"核稿", "核图"}:
        import publish

        try:
            record = json.loads(raw)
            fingerprint, stories, _, figures = publish.receipt_context(root, stamp)
            publish.validate_receipt(record, stamp, fingerprint, kind, stories if kind == "核稿" else figures, root=root)
            dest = root / "desk" / "版面" / stamp / f"{kind}.json"
            publish._atomic_write(dest, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            (root / "schedule" / stamp / f"{kind}-feedback.json").unlink(missing_ok=True)
            return {"ok": True, "cmd": "put", "kind": kind, "path": dest.relative_to(root).as_posix(),
                    "fingerprint": fingerprint, "n": len(record["items"])}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            _record_review_feedback(root, stamp, kind, str(exc))
            return {"ok": False, "error": str(exc)}
    if kind == "校对":
        dest = root / "desk" / "校对" / f"{stamp}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        text = raw if raw.lstrip().startswith("#") else f"# 校对 {stamp}\n\n{raw}"
        dest.write_text(text.rstrip() + "\n", encoding="utf-8")
        n = sum(1 for ln in text.splitlines() if ln.strip().startswith("- ["))
        rel = str(dest.relative_to(root)).replace("\\", "/")
        return {"ok": True, "cmd": "put", "kind": "校对", "path": rel, "n": n}
    if kind == "版面":
        dest = root / "desk" / "版面" / stamp / "report.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        text = raw if raw.lstrip().startswith("#") else f"# 版面 {stamp}\n\n{raw}"
        dest.write_text(text.rstrip() + "\n", encoding="utf-8")
        rel = str(dest.relative_to(root)).replace("\\", "/")
        return {"ok": True, "cmd": "put", "kind": "版面", "path": rel}
    return {"ok": False, "error": "kind 必须是 版式／校对／版面／稿件预审／核稿／核图／终审"}


def cmd_copy(args) -> dict:
    import copywrite
    import lineup_recovery

    root, stamp = Path(args.root), _stamp(args.date)
    if getattr(args, "reserve_id", None):
        return _write_reserve(root, stamp, args.reserve_id)
    if args.lineup or getattr(args, "materials", False):
        result = copywrite.copy_materials(root, stamp,
            ids=getattr(args, "ids", "") or "",
            force=bool(getattr(args, "force", False)),
        )
        changes = [lineup_recovery.withdraw(root, stamp, row["id"], row["reason"])
                   for row in result.get("replacement_requests", [])]
        result["recovery"] = lineup_recovery.status(root, stamp)
        if result["recovery"].get("open_slots"):
            result["recovery"] = lineup_recovery.reconcile(root, stamp)
        if changes:
            result["substitutions"] = changes
        lineup_changed = bool(changes or result["recovery"].get("changed"))
        if lineup_changed:
            packed = copywrite.pack(root, stamp)
            result["quality"] = packed["quality"]
            result["plan"] = copywrite._plan_quality(edition.load_evidence(root, stamp))
            result["ok"] = result["quality"]["ok"] and not result["recovery"].get("open_slots")
            copywrite.resume_lineup(root, stamp, result, packed)
        elif (result.get("quality") and not result.get("code") and not getattr(args, "force", False)
              and (result.get("continue") or not result.get("failures"))):
            # Scope the writer to one ID, but always choose the next ID from the full issue.
            copywrite.resume_lineup(root, stamp, result, {"quality": result["quality"]})
        if result["recovery"].get("open_slots"):
            result["ok"] = False
        if result.get("continue") and result.get("items") and not result.get("failures"):
            # The entire per-story report is available through pack; don't resend every
            # missing story's diagnostics after each successful call.
            ids = {row.get("id") for row in result["items"]}
            quality = result["quality"]
            quality["items"] = [row for row in quality["items"] if row["id"] in ids]
            quality["actions"] = [row for row in quality.get("actions", []) if row["id"] in ids]
            quality["errors"] = [e for e in quality["errors"] if not e.endswith("：缺少有效成稿")]
            quality["scope"] = "本次稿件和全刊汇总，逐篇详情见 pack"
            result["plan"].pop("items", None)
            result["plan"].pop("actions", None)
        if result.get("items"):
            result["preflight"] = _preflight_queue(root, stamp)
        return result
    missing = [n for n in ("id", "title", "line", "source") if not getattr(args, n, None)]
    if missing:
        return {"ok": False, "error": "需要 --lineup／--materials 或 " + ",".join("--" + n for n in missing)}
    result = copywrite.write_copy(
        Path(args.root),
        _stamp(args.date),
        args.id,
        args.title,
        args.line,
        args.kind,
        args.source,
        args.chars,
    )
    if result.get("code") == "replace_story":
        result["substitutions"] = [lineup_recovery.withdraw(root, stamp, args.id, result["error"])]
        result["recovery"] = lineup_recovery.status(root, stamp)
    return result


def cmd_fit_layout(args) -> dict:
    import copywrite
    import page_work

    root, stamp = Path(args.root), _stamp(args.date)
    edition.require_closed(root, stamp)
    stories = edition.load_evidence(root, stamp)
    drafts = copywrite._packed_items(root, stamp, stories)
    packed = {"items": drafts, "quality": copywrite._edition_quality(root, stories, drafts)}
    plan = page_work.plan(root, stamp, packed, stories=stories)
    if plan.get("ok"):
        return {"ok": True, "code": "already_fit", "pages": len(plan["pages"])}
    changes = (plan.get("revision_plan") or {}).get("revisions") or []
    if not changes:
        return {"ok": False, "code": "no_projection", "action": plan["actions"]}
    return {"ok": True, "code": "planned", "revisions": changes,
            "action": "仅供主编判断缺口。先调版、删冗余或配短讯，已采用稿不退写手。"}


def _pack_summary(result: dict) -> dict:
    """Keep the complete catalog on disk and put the next decision first in model context."""
    quality = result["quality"]
    plan = result.get("pagination", {})
    summary = {key: result[key] for key in ("ok", "date", "n", "path", "preflight", "pagination") if key in result}
    summary["quality"] = {key: value for key, value in quality.items() if key not in ("items", "actions")}
    summary["quality"]["items"] = [row for row in quality["items"] if not row.get("ok")]
    failed = {row["id"] for row in summary["quality"]["items"]}
    summary["quality"]["actions"] = [row for row in quality.get("actions", []) if row["id"] in failed]
    changes = plan.get("revision_plan", {}).get("revisions", [])
    if changes and quality.get("volume_only"):
        summary["quality"].update(pending_ids=[], action="单稿均已成稿，见 pagination.revision_plan。不要重写其他稿。")
        summary["action"] = "主编查看分版缺口，一次调配同版短讯、资料栏或备稿。已采用稿不退写手。"
    else:
        for key in ("action", "continue", "next", "pending_ids", "ready_ids", "deferred_ids"):
            if key in result:
                summary[key] = result[key]
    summary["items"] = [{k: item[k] for k in ("id", "line", "kind", "hed", "chars") if k in item}
                        for item in result["items"]]
    summary["recovery"] = result["recovery"]
    if "page_work" in result:
        work = result["page_work"]
        summary["page_work"] = ({k: work[k] for k in ("path", "issue_shortfall") if k in work}
                                if changes else work)
    summary["total_chars"] = quality["body_chars"]
    return summary


def cmd_pack(args) -> dict:
    import copywrite
    import lineup_recovery
    import page_work

    root, stamp = Path(args.root), _stamp(args.date)
    result = copywrite.pack(root, stamp)
    result["preflight"] = _preflight_queue(root, stamp)
    result["recovery"] = lineup_recovery.status(root, stamp)
    if not result["quality"]["ok"] or result["recovery"].get("open_slots"):
        copywrite.resume_lineup(root, stamp, result, result)
    if result["quality"]["ok"] or (result["quality"].get("volume_only") and not result["recovery"].get("open_slots")):
        result["pagination"] = page_work.plan(root, stamp, result)
    if result["recovery"].get("open_slots") or not result.get("pagination", {}).get("ok"):
        result["page_work"] = page_work.save(root, stamp, result, result["recovery"])
    return _pack_summary(result)


def cmd_compose(args) -> dict:
    import copywrite
    import prelayout_measure

    root, stamp = Path(args.root), _stamp(args.date)
    edition.require_current_layout(root, stamp)
    result = copywrite.compose(root, stamp)
    if not result.get("ok"):
        result["preflight"] = _preflight_queue(root, stamp)
        return result
    prelayout = prelayout_measure.measure(root / result["html"])
    result["prelayout"] = prelayout
    if not prelayout.get("ok"):
        result.update(ok=False, error="初排量尺未完成：" + str(prelayout.get("error") or "图片未加载"))
        return result
    feedback = [{"id": page["id"], "errors": page["paper_errors"],
                 "natural_height_px": page["natural_height_px"], "remaining_lines": page["remaining_lines"],
                 "figures": page["figures"]} for page in prelayout["pages"] if page["paper_errors"]]
    if feedback:
        result.update(ok=False, error="请主编用 select 传 {operation:'trial_layout'} 一次查看逐版实测可行参数，"
                      "选择要采用的版号后用 select 传 {operation:'apply_layout',pages:['a1',...]} 落所选版式并复排。"
                      "无需改稿、查源码或重写整份版式。详见 rules/visual.md 开头。",
                      errors=[f"{page['id']}: {error}" for page in feedback for error in page["errors"]],
                      page_feedback=feedback)
    return result


def cmd_select(args) -> dict:
    import lineup_recovery
    root, stamp = Path(args.root), _stamp(args.date)
    raw = _load_body(args)
    request = json.loads(raw)
    if isinstance(request, dict) and request.get("operation") in {"trial_layout", "apply_layout"}:
        import type_trials
        return type_trials.run(root, stamp, request)
    if isinstance(request, dict) and request.get("operation") == "check_print":
        import desk_checks
        return desk_checks.check_print(root, stamp)
    if isinstance(request, dict) and request.get("operation") == "proofread":
        import desk_checks
        return desk_checks.proofread(root, stamp, request)
    if isinstance(request, dict) and request.get("operation") == "fit_layout":
        return cmd_fit_layout(args)
    if isinstance(request, dict) and request.get("operation") == "revise_story":
        import revision
        sid = request.get("id")
        scope = request.get("paragraphs")
        note = request.get("note")
        reason = request.get("reason")
        if (reason not in ("质量", "方向", "材料", "篇幅") or not isinstance(note, str) or not note.strip()
                or not request.get("draft_sha256") or (scope is None) != (request.get("whole") is True)):
            raise ValueError("初审退单须有原稿摘要、原则性原因、具体意见，指定 paragraphs 段号或整篇不合格时明确 whole=true")
        story = request.get("story")
        if story is None:
            story = edition.load_evidence(root, stamp).get(sid)
        return revision.revise(root, stamp, sid, request.get("evidence_digest"), story,
                               min_chars=request.get("min_chars", 0), max_chars=request.get("max_chars", 2800),
                               paragraphs=scope, note=reason + "：" + note, draft_sha256=request["draft_sha256"])
    if isinstance(request, dict) and request.get("operation") == "withdraw":
        import hashlib
        sid, digest = request.get("id"), request.get("evidence_digest")
        cause, reason = request.get("cause"), request.get("reason")
        alternatives = request.get("alternatives_checked")
        if cause == "copy_preflight":
            import revision
            receipt_sha256 = request.get("receipt_sha256")
            if (not isinstance(sid, str) or not edition.ID.fullmatch(sid)
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or not isinstance(receipt_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", receipt_sha256)):
                raise ValueError("逐稿撤换须提供当前稿号、证据摘要与第二轮预审摘要")
            proof = revision.preflight_return(root, stamp, sid, digest)
            if not proof or not proof.get("replace") or proof.get("receipt_sha256") != receipt_sha256:
                raise ValueError("须有原稿退单、已提交修回稿及当前独立预审确认的事实硬伤")
            def check_preflight(document, story):
                current = revision.preflight_return(root, stamp, sid, digest)
                if not current or current != proof or not current.get("replace"):
                    raise ValueError("退修链或第二轮预审已变化，请重新核对")
            provenance = {"cause": "copy_preflight", "evidence_digest": digest,
                          "request": proof["request"], "draft_sha256": proof["draft_sha256"],
                          "receipt_sha256": proof["receipt_sha256"],
                          "first_preflight": proof["first_preflight"], "second_preflight": proof["second_preflight"]}
            reason = "修回稿经独立复审仍有事实硬伤：" + proof["second_preflight"]["basis"].strip()
            return lineup_recovery.withdraw(root, stamp, sid, reason, expected_digest=digest,
                                            precondition=check_preflight, provenance=provenance)
        if (not isinstance(sid, str) or not edition.ID.fullmatch(sid)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or cause not in {"missing_source", "copy_review"}
                or not isinstance(reason, str) or len(reason.strip()) < 12
                or not isinstance(alternatives, str) or len(alternatives.strip()) < 12):
            raise ValueError("撤稿须提供当前 ID、证据摘要、原因及已尝试的原件或替代核实过程")
        def check(document, story):
            # The current source report or signed rejection is sufficient for
            # withdrawal. A failed writer call is never a prerequisite.
            if cause == "missing_source":
                import source_archive
                report = source_archive.evidence_report(root, stamp, document=document)
                row = next((item for item in report["stories"] if item["id"] == sid), None)
                if not report["complete"] or not row or row["status"] != "missing":
                    raise ValueError("尚未确认本稿存在不可核事实；先完成取材并核实原件或替代来源")
            else:
                import publish
                fingerprint, expected, _, _ = publish.receipt_context(root, stamp)
                if request.get("fingerprint") != fingerprint:
                    raise ValueError("核稿退回不属于当前候选指纹")
                receipt_path = root / "desk" / "版面" / stamp / "核稿.json"
                data = receipt_path.read_bytes()
                if request.get("receipt_sha256") != hashlib.sha256(data).hexdigest():
                    raise ValueError("核稿回执已改变或回执摘要不符")
                receipt = json.loads(data.decode("utf-8-sig"))
                publish.validate_receipt(receipt, stamp, fingerprint, "核稿", expected, root=root)
                item = receipt.get("items", {}).get(sid, {})
                if item.get("status") not in {"硬伤", "待核"}:
                    raise ValueError("当前核稿回执没有该稿的硬伤或待核退回")
                if receipt_path.read_bytes() != data:
                    raise ValueError("核稿回执在处理期间发生变化")
        provenance = {"cause": cause, "evidence_digest": digest, "alternatives_checked": alternatives.strip()}
        if cause == "copy_review":
            provenance.update(fingerprint=request.get("fingerprint"), receipt_sha256=request.get("receipt_sha256"))
        return lineup_recovery.withdraw(root, stamp, sid, reason.strip(), expected_digest=digest,
                                        precondition=check, provenance=provenance)
    if isinstance(request, dict) and request.get("operation") == "reserve":
        state = lineup_recovery.reserve(root, stamp, request.get("story"), request.get("draft"))
        sid = request["story"]["id"]
        if not any(row["id"] == sid and row.get("needs_copy_for") for row in state["reserve_details"]):
            return state
    elif isinstance(request, dict) and request.get("operation") == "write_reserve":
        sid = request.get("id")
    elif isinstance(request, dict) and request.get("operation") == "status":
        return lineup_recovery.status(root, stamp)
    else:
        return edition.save_evidence(root, stamp, raw)
    return _write_reserve(root, stamp, sid)


def _write_reserve(root, stamp, sid) -> dict:
    import copywrite
    import lineup_recovery

    for _ in range(2):
        written = copywrite.write_reserve_copy(root, stamp, sid)
        if written.get("ok") and "draft" in written:
            placed = lineup_recovery.reserve(root, stamp, written["story"], written["draft"])
            if placed.get("replacement_id") == sid:
                (root / "desk" / "稿件" / stamp / ".copy-failures" / f"{sid}.return.json").unlink(missing_ok=True)
            return placed
        if written.get("code") or copywrite._service_failure(written):
            break
    if written.get("code") == "replace_story":
        lineup_recovery.decline_exhausted(root, stamp, sid)
    result = {**written, "recovery": lineup_recovery.status(root, stamp)}
    if written.get("code") == "replace_story":
        copywrite.resume_lineup(root, stamp, result, copywrite.pack(root, stamp))
    return result


def cmd_prepare(args) -> dict:
    import publish as site

    return site.prepare(Path(args.root), _stamp(args.date))


def cmd_review_inputs(args) -> dict:
    import publish
    stamp = _stamp(args.date)
    group = args.group
    if group == "drafts":
        import copy_review
        return copy_review.inputs(Path(args.root), stamp, args.id or "")
    context = publish.receipt_details(Path(args.root), stamp)
    objects = context[group]
    if args.id:
        if args.id not in objects:
            raise ValueError(f"当前候选缺少 {group} 对象 {args.id}")
        objects = {args.id: objects[args.id]}
    return {"ok": True, "fingerprint": context["fingerprint"], "layout": f"desk/版面/{stamp}/layout.json",
            "candidate": f"desk/版面/{stamp}/候选/index.html", group: objects}


def cmd_review(args) -> dict:
    import issue_quality
    import publish
    import review as layout_review

    stamp = _stamp(args.date)
    root = Path(args.root)
    out = root / "desk" / "版面" / stamp
    candidate = out / "候选"
    manifest = candidate / "manifest.json"
    fingerprint = json.loads(manifest.read_text(encoding="utf-8"))["fingerprint"]
    index = candidate / "index.html"
    quality = issue_quality.check_issue(index.read_text(encoding="utf-8"), edition.load_evidence(root, stamp))
    # The same static failures already block the whole issue. Render proofs
    # after correction; a targeted page preview is still available for repair.
    if not args.pages and not quality["ok"]:
        result = {"ok": False, "errors": [], "measure": []}
    else:
        result = layout_review.run(index, out, pages=args.pages or "")
    result["issue"] = quality
    result["ok"] = result.get("ok") is True and quality["ok"]
    result["fingerprint"] = fingerprint
    if not args.pages:
        current = json.loads(manifest.read_text(encoding="utf-8"))["fingerprint"]
        if current != fingerprint:
            return {"ok": False, "error": "量尺时候选已变化，请打开最新候选页"}
        _write(out / "layout.json", {"fingerprint": fingerprint, "result": result})
        if result["ok"]:
            result["receipt_details"] = publish.receipt_details(root, stamp)
    return result


def cmd_publish(args) -> dict:
    import publish as site

    return site.run(Path(args.root), _stamp(args.date), approval=args.approve, final_review=args.final_review)


def _guess_line(path: Path, stem: str, header: str = "") -> str:
    if header in catalog.LINES_ALL:
        return header
    if path.parent.name in catalog.LINES_ALL:
        return path.parent.name
    for ln in sorted(catalog.LINES_ALL, key=len, reverse=True):
        if stem == ln or stem.startswith(ln + "-") or stem.startswith(ln + "·"):
            return ln
    return header if header in catalog.LINES_ALL else ""


def _material_label(path: Path) -> dict:
    name = path.name
    stem = path.stem
    kind = "事件"
    title = stem
    line = ""
    pic = ""
    if path.suffix.lower() == ".json" or name.startswith("目录-") or name in {"线索.json", "榜单.json"}:
        return {"kind": "目录", "title": stem, "line": "", "pic": ""}
    if name == "行情.md":
        return {"kind": "数据", "title": "行情", "line": "数据", "pic": ""}
    if catalog.STEM_RE.match(stem):
        if stem == "快讯":
            kind = "快讯"
        elif stem.startswith("深挖"):
            kind = "深挖"
        elif stem.startswith("补"):
            kind = "普通"
        else:
            kind = "普通"
    elif "-补" in stem:
        kind = "普通"
    try:
        head = path.read_text(encoding="utf-8")[:800]
    except OSError:
        head = ""
    header_line = ""
    for raw in head.splitlines():
        s = raw.strip()
        if s.startswith("# "):
            title = s[2:].strip()[:40]
            break
    for raw in head.splitlines():
        s = raw.strip()
        if s.startswith("性质："):
            kind = s.split("：", 1)[-1].strip() or kind
        elif s.startswith("线："):
            header_line = s.split("：", 1)[-1].strip()
        elif s.startswith("图片线索："):
            pic = s.split("：", 1)[-1].strip()
            if pic in {"无", "没有", "-"}:
                pic = ""
    line = _guess_line(path, stem, header_line)
    return {"kind": kind, "title": title, "line": line, "pic": pic[:120]}


def cmd_materials(args) -> dict:
    stamp = _stamp(args.date)
    root = Path(args.root)
    folder = root / "desk" / "素材" / stamp
    files = []
    skip = {"线索.json", "榜单.json", "资料.json", "行情.json"}
    if folder.is_dir():
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            if ".source-cache" in path.relative_to(folder).parts:
                continue
            if path.suffix.lower() not in {".md", ".json"}:
                continue
            if path.name in skip or path.name.startswith("目录-"):
                continue
            rel = str(path.relative_to(root)).replace("\\", "/")
            lab = _material_label(path)
            raw = ""
            try:
                raw = path.read_text(encoding="utf-8") if path.suffix.lower() == ".md" else ""
            except OSError:
                raw = ""
            chars = catalog.count_chars(raw) if raw else 0
            n_flash = catalog.flash_n(raw) if (lab.get("kind") == "快讯" or path.stem == "快讯") else 0
            pic = lab.get("pic") or ""
            files.append(
                {
                    "path": rel,
                    "name": path.name,
                    "id": f"{lab.get('line')}-{path.stem}" if lab.get("line") else path.stem,
                    "kind": lab.get("kind") or "",
                    "line": lab.get("line") or "",
                    "title": lab.get("title") or "",
                    "chars": chars,
                    "suggest": catalog.suggest_chars(lab.get("kind") or "普通", n_flash),
                    "n_flash": n_flash,
                    "pic": pic if pic and pic not in {"无", "没有", "-"} else "",
                }
            )
    return {"ok": True, "cmd": "materials", "date": stamp, "n": len(files), "files": files}


def cmd_images(args) -> dict:
    stamp = _stamp(args.date)
    root = Path(args.root)
    folder = root / "img" / stamp
    files = []
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if not path.is_file():
                continue
            rel = str(path.relative_to(root)).replace("\\", "/")
            files.append({"path": rel, "name": path.name, "kb": path.stat().st_size // 1024})
    return {"ok": True, "cmd": "images", "date": stamp, "n": len(files), "files": files,
            "import": "已核实使用条件的官方图片可用 place(date, src=公开 HTTPS 图片直链, name=文件名) 原样取回，保留来源页供核图。"}


def _place_public_image(root: Path, stamp: str, url: str, name: str) -> dict:
    """Only accept static, decodable images from bounded, public HTTPS responses."""
    import hashlib
    import io
    import os
    from PIL import Image
    import net

    code, raw, mime = net.get_public(url, timeout=8, https_only=True, max_bytes=12 * 1024 * 1024)
    if code != 200 or not mime.lower().startswith("image/"):
        return {"ok": False, "error": "公开直链未返回图片，请核实直链或更换图源", "status": code}
    try:
        with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as image:
            width, height = image.size
            if width * height > 32_000_000 or getattr(image, "n_frames", 1) != 1:
                raise ValueError("图片尺寸过大或不是静态图")
            image.load()
            suffix = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[image.format]
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("图片数据不能安全解码") from exc
    digest = hashlib.sha256(raw).hexdigest()
    stem = Path(name).stem if name else digest[:20]
    if not re.fullmatch(r"[\w-]{1,90}", stem) or getattr(os.path, "isreserved", lambda _: False)(stem + suffix):
        raise ValueError("请使用简短的图号作为文件名")
    folder = root / "img" / stamp
    dest = folder / (stem + suffix)
    if not dest.resolve().is_relative_to(root.resolve() / "img" / stamp) or dest.is_symlink():
        raise ValueError("图位路径超出工作目录")
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with dest.open("xb") as output:
            output.write(raw)
    except FileExistsError:
        if dest.read_bytes() != raw:
            raise ValueError("已有同名不同图，请另取图号")
    return {"ok": True, "cmd": "place", "date": stamp, "path": dest.relative_to(root).as_posix(),
            "width": width, "height": height, "sha256": digest, "kb": len(raw) // 1024,
            "source": net.last_request().get("final_url", url), "review": "待核来源、许可及实际见报效果"}


def cmd_place(args) -> dict:
    stamp = _stamp(args.date)
    root = Path(args.root)
    if args.src.lower().startswith("https://"):
        return _place_public_image(root, stamp, args.src, args.name)
    src = Path(args.src)
    name = (args.name or src.name).replace("\\", "/").split("/")[-1]
    if not src.is_file():
        return {"ok": False, "error": "src missing", "src": str(src)}
    dest_dir = root / "img" / stamp
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / name
    shutil.copyfile(src, dest)
    rel = str(dest.relative_to(root)).replace("\\", "/")
    return {"ok": True, "cmd": "place", "date": stamp, "path": rel, "kb": dest.stat().st_size // 1024}


def cmd_figure(args) -> dict:
    stamp = _stamp(args.date)
    root = Path(args.root)
    fid = (args.id or "").strip()
    src = str(args.src or "").replace("\\", "/").strip()
    if not fid or not src:
        return {"ok": False, "error": "need id,src"}
    path = root / "desk" / "版式" / f"{stamp}.json"
    if not path.is_file():
        return {"ok": False, "error": "没有版式 json", "path": f"desk/版式/{stamp}.json"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"ok": False, "error": "版式不是 JSON"}
    hit = None
    for fig in data.get("figures") or []:
        if str(fig.get("id") or "") == fid:
            fig["src"] = src
            hit = fig
            break
    if hit is None:
        return {"ok": False, "error": f"没有 figure id {fid}"}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    rel = str(path.relative_to(root)).replace("\\", "/")
    return {"ok": True, "cmd": "figure", "path": rel, "id": fid, "src": src}


def _chars(text: str) -> int:
    return catalog.count_chars(text)


def _md_chars(path: Path) -> int:
    try:
        return _chars(path.read_text(encoding="utf-8"))
    except OSError:
        return 0


def _rel(root: Path, path: Path) -> str:
    return str(path.relative_to(root)).replace("\\", "/")


def _empty_floor(kind: str, line: str = "") -> int:
    if line == "数据" or kind == "数据":
        return 20
    return {"深挖": 120, "普通": 60, "快讯": 30, "补": 60, "稿件": 80, "校对": 10, "版面": 10}.get(kind, 40)


def _landed_one(root: Path, rel: str) -> dict:
    rel = str(rel or "").replace("\\", "/").strip()
    path = root / rel
    if not path.is_file():
        return {"ok": False, "path": rel, "missing": True, "chars": 0, "kb": 0}
    kb = path.stat().st_size // 1024
    suf = path.suffix.lower()
    if suf in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        empty = path.stat().st_size < 100
        return {"ok": not empty, "path": rel, "chars": 0, "kb": kb, "empty": empty}
    if suf == ".json":
        raw = path.read_text(encoding="utf-8")
        try:
            json.loads(raw)
            valid = True
        except json.JSONDecodeError:
            valid = False
        chars = _chars(raw)
        empty = (not raw.strip()) or not valid
        return {"ok": not empty, "path": rel, "chars": chars, "kb": kb, "empty": empty, "json": valid}
    chars = _md_chars(path)
    empty = chars < 20
    return {"ok": not empty, "path": rel, "chars": chars, "kb": kb, "empty": empty}


def _landed_clue(root: Path, stamp: str) -> dict:
    dest = root / "desk" / "素材" / stamp
    items = []
    missing = []
    empty = []
    for name, keys in (
        ("线索.json", ("fetch_urls", "by_line")),
        ("榜单.json", ("n", "by_line")),
        ("行情.md", ()),
    ):
        path = dest / name
        rel = f"desk/素材/{stamp}/{name}"
        if not path.is_file():
            missing.append(rel)
            continue
        if name.endswith(".json"):
            try:
                raw = path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, json.JSONDecodeError):
                empty.append({"path": rel, "chars": 0})
                continue
            n = 0
            if "fetch_urls" in keys:
                n = len(data.get("fetch_urls") or [])
            elif "n" in data:
                n = int(data.get("n") or 0)
            chars = _chars(raw)
            row = {"path": rel, "chars": chars, "n": n}
            items.append(row)
            if chars < 20 or (name == "线索.json" and n == 0):
                empty.append(row)
        else:
            chars = _md_chars(path)
            row = {"path": rel, "chars": chars}
            items.append(row)
            if chars < _empty_floor("数据"):
                empty.append(row)
    return {
        "ok": not missing and not empty,
        "kind": "线索",
        "n": len(items),
        "total_chars": sum(it.get("chars") or 0 for it in items),
        "items": items,
        "missing": missing,
        "empty": empty,
    }


def _landed_materials(root: Path, stamp: str, line: str = "") -> dict:
    mats = cmd_materials(argparse.Namespace(root=str(root), date=stamp, cmd="materials"))
    files = []
    empty = []
    by_line = {k: {"n": 0, "chars": 0} for k in catalog.LINES_ALL}
    for it in mats.get("files") or []:
        if line and it.get("line") != line:
            continue
        path = root / it["path"]
        kind = it.get("kind") or ""
        ln = it.get("line") or ""
        chars = _md_chars(path) if path.is_file() else 0
        sid = f"{ln}-{path.stem}" if ln and path.suffix.lower() == ".md" else path.stem
        row = {
            "path": it["path"],
            "id": sid,
            "line": ln,
            "kind": kind,
            "title": it.get("title") or "",
            "chars": chars,
        }
        files.append(row)
        if ln in by_line:
            by_line[ln]["n"] += 1
            by_line[ln]["chars"] += chars
        floor = _empty_floor(kind, ln)
        if not path.is_file() or chars < floor:
            empty.append(row)
    if line:
        by_line = {line: by_line.get(line) or {"n": 0, "chars": 0}}
        missing_lines = [line] if by_line[line]["n"] == 0 else []
    else:
        missing_lines = [k for k in catalog.LINES_ALL if by_line[k]["n"] == 0]
    return {
        "ok": not empty and not missing_lines,
        "kind": "素材",
        "n": len(files),
        "total_chars": sum(it["chars"] for it in files),
        "by_line": by_line,
        "missing_lines": missing_lines,
        "empty": empty,
        "items": files,
    }


def _load_lineup(root: Path, stamp: str) -> tuple[dict | None, str]:
    path = root / "desk" / "版式" / f"{stamp}.json"
    rel = f"desk/版式/{stamp}.json"
    if not path.is_file():
        alt = root / "desk" / "版式" / f"{stamp}.md"
        if alt.is_file():
            return None, f"desk/版式/{stamp}.md（需要 json）"
        return None, rel
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None, rel
    if not isinstance(data, dict):
        return None, rel
    return data, rel


def _landed_layout(root: Path, stamp: str) -> dict:
    data, rel = _load_lineup(root, stamp)
    missing = []
    empty = []
    if data is None:
        return {
            "ok": False,
            "kind": "版式",
            "path": rel,
            "n_pages": 0,
            "n_slots": 0,
            "ids": [],
            "missing": [rel],
            "empty": [],
            "source_missing": [],
        }
    slots = data.get("slots") or []
    pages = data.get("pages") or []
    ids = [str(s.get("id") or "") for s in slots]
    source_missing = []
    if not slots or not pages:
        missing.append(rel)
    return {
        "ok": not missing and not empty and not source_missing,
        "kind": "版式",
        "path": rel,
        "chars": _chars(json.dumps(data, ensure_ascii=False)),
        "n_pages": len(pages),
        "n_slots": len(slots),
        "ids": ids,
        "shorts": {p.get("id"): list(p.get("shorts") or []) for p in pages},
        "missing": missing,
        "empty": empty,
        "source_missing": source_missing,
    }


def _landed_copy(root: Path, stamp: str) -> dict:
    folder = root / "desk" / "稿件" / stamp
    items = []
    empty = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.md")):
            chars = _md_chars(path)
            rel = _rel(root, path)
            row = {"path": rel, "id": path.stem, "chars": chars}
            items.append(row)
            if chars < _empty_floor("稿件"):
                empty.append(row)
    data, _ = _load_lineup(root, stamp)
    slot_ids = [str(s.get("id") or "") for s in (data.get("slots") or [])] if data else []
    have = {it["id"] for it in items}
    missing = [sid for sid in slot_ids if sid and sid not in have]
    return {
        "ok": not empty and not missing and (bool(items) if not slot_ids else True),
        "kind": "稿件",
        "n": len(items),
        "total_chars": sum(it["chars"] for it in items),
        "ids": [it["id"] for it in items],
        "missing": missing,
        "empty": empty,
        "items": items,
    }


def _landed_proof(root: Path, stamp: str) -> dict:
    path = root / "desk" / "校对" / f"{stamp}.md"
    rel = f"desk/校对/{stamp}.md"
    if not path.is_file():
        return {
            "ok": False,
            "kind": "校对",
            "path": rel,
            "chars": 0,
            "n": 0,
            "tags": [],
            "missing": [rel],
            "empty": [],
        }
    text = path.read_text(encoding="utf-8")
    chars = _chars(text)
    tags = []
    for ln in text.splitlines():
        m = re.match(r"-\s*\[([^\]]+)\]", ln.strip())
        if m:
            tags.append(m.group(1))
    empty = [{"path": rel, "chars": chars}] if chars < _empty_floor("校对") else []
    return {
        "ok": not empty,
        "kind": "校对",
        "path": rel,
        "chars": chars,
        "n": len(tags),
        "tags": tags,
        "missing": [],
        "empty": empty,
    }


def _landed_pages(root: Path, stamp: str) -> dict:
    folder = root / "desk" / "版面" / stamp
    report = folder / "report.md"
    rel = f"desk/版面/{stamp}/report.md"
    missing = []
    empty = []
    chars = 0
    if not report.is_file():
        missing.append(rel)
    else:
        chars = _md_chars(report)
        if chars < _empty_floor("版面"):
            empty.append({"path": rel, "chars": chars})
    pngs = []
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.suffix.lower() != ".png":
                continue
            kb = path.stat().st_size // 1024
            row = {"path": _rel(root, path), "kb": kb}
            pngs.append(row)
            if path.stat().st_size < 100:
                empty.append(row)
    return {
        "ok": not missing and not empty,
        "kind": "版面",
        "path": rel,
        "chars": chars,
        "n_png": len(pngs),
        "pngs": pngs,
        "missing": missing,
        "empty": empty,
    }


def _landed_images(root: Path, stamp: str) -> dict:
    folder = root / "img" / stamp
    items = []
    empty = []
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if not path.is_file():
                continue
            kb = path.stat().st_size // 1024
            row = {"path": _rel(root, path), "kb": kb}
            items.append(row)
            if path.stat().st_size < 100:
                empty.append(row)
    return {
        "ok": not empty,
        "kind": "图",
        "n": len(items),
        "items": items,
        "empty": empty,
        "missing": [],
    }


def cmd_landed(args) -> dict:
    stamp = _stamp(args.date)
    root = Path(args.root)
    kind = (getattr(args, "kind", None) or "全部").strip() or "全部"
    line = (getattr(args, "line", None) or "").strip()
    path = (getattr(args, "path", None) or "").strip()
    if path:
        one = _landed_one(root, path)
        one["cmd"] = "landed"
        one["date"] = stamp
        return one
    runners = {
        "线索": lambda: _landed_clue(root, stamp),
        "素材": lambda: _landed_materials(root, stamp, line),
        "版式": lambda: _landed_layout(root, stamp),
        "稿件": lambda: _landed_copy(root, stamp),
        "校对": lambda: _landed_proof(root, stamp),
        "版面": lambda: _landed_pages(root, stamp),
        "图": lambda: _landed_images(root, stamp),
    }
    if kind != "全部" and kind not in runners:
        return {"ok": False, "error": "kind 必须是 线索／素材／版式／稿件／校对／版面／图／全部"}
    if kind != "全部":
        out = runners[kind]()
        out["cmd"] = "landed"
        out["date"] = stamp
        return out
    parts = {name: fn() for name, fn in runners.items()}
    return {
        "ok": all(p.get("ok") for p in parts.values()),
        "cmd": "landed",
        "date": stamp,
        "kind": "全部",
        **parts,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="星期时报取材")
    p.add_argument("--root", default=str(ROOT))
    sub = p.add_subparsers(dest="cmd", required=True)

    hot = sub.add_parser("hot", help="微博／百度／IT之家／豆瓣／B站")
    hot.add_argument("--date", default=None)
    hot.set_defaults(func=cmd_hot)

    feed = sub.add_parser("feed", help="一条线的 RSS／JSON，过滤取材窗口")
    feed.add_argument("--line", required=True)
    feed.add_argument("--date", default=None)
    feed.set_defaults(func=cmd_feed)

    quotes = sub.add_parser("quotes", help="腾讯行情")
    quotes.add_argument("--date", default=None)
    quotes.set_defaults(func=cmd_quotes)

    plan = sub.add_parser("plan", help="一期开工：热榜+四线目录+大厂命中+行情")
    plan.add_argument("--date", default=None)
    plan.set_defaults(func=cmd_plan)

    collect = sub.add_parser("collect", help="为下一期增量积累固定来源线索")
    collect.add_argument("--date", required=True)
    collect.set_defaults(func=cmd_collect)

    chk = sub.add_parser("check", help="ping feeds.json 里的源，死路跳过")
    chk.set_defaults(func=cmd_check)

    probe = sub.add_parser("probe", help="对域名试 /rss /feed 等路径")
    probe.add_argument("--url", required=True)
    probe.set_defaults(func=cmd_probe)

    srv = sub.add_parser("serve", help="启动第一写稿源 llama.cpp；端口被占自动换")
    srv.add_argument("--probe", action="store_true", help="探 /v1 端点，不拉模型")
    srv.set_defaults(func=cmd_serve)

    ap = sub.add_parser("api", help="探写稿 /v1 端点（llama.cpp 优先，再备用），不拉模型")
    ap.set_defaults(func=cmd_api)

    copy = sub.add_parser("copy", help="写一篇或 --lineup 填槽；stdout 无正文")
    copy.add_argument("--date", default=None)
    copy.add_argument("--lineup", action="store_true")
    copy.add_argument("--materials", action="store_true", help="按入选证据写稿，再生成稿件目录")
    copy.add_argument("--reserve-id", help="由写稿服务完成已登记备选，合格后按当前版位接替")
    copy.add_argument("--id", default=None)
    copy.add_argument("--title", default=None)
    copy.add_argument("--line", default=None)
    copy.add_argument("--kind", default="普通")
    copy.add_argument("--source", default=None, help="相对仓库根的素材路径")
    copy.add_argument("--chars", type=int, default=None)
    copy.add_argument("--ids", default="", help="只重写这些槽 id，逗号分隔")
    copy.add_argument("--force", action="store_true", help="仅用于未采用的单稿，已采用稿件由编辑处理")
    copy.set_defaults(func=cmd_copy)

    ing = sub.add_parser("ingest", help="取材落盘：自动编号 深挖-01／普通-01／快讯／补-1")
    ing.add_argument("--date", default=None)
    ing.add_argument("--line", required=True)
    ing.add_argument("--kind", required=True, help="深挖|普通|快讯|补")
    ing.add_argument("--title", required=True)
    ing.add_argument("--body", default="")
    ing.add_argument("--body-file", default="", dest="body_file")
    ing.add_argument("--url", default="")
    ing.add_argument("--day", default="")
    ing.add_argument("--note", default="")
    ing.add_argument("--pic", default="")
    ing.set_defaults(func=cmd_ingest)

    putp = sub.add_parser("put", help="落盘版式 json／校对 md／版面 report.md")
    putp.add_argument("--date", default=None)
    putp.add_argument("--kind", required=True, help="版式|校对|版面")
    putp.add_argument("--body", default="")
    putp.add_argument("--body-file", default="", dest="body_file")
    putp.set_defaults(func=cmd_put)

    pack = sub.add_parser("pack", help="扫 desk/稿件/<日期>/ 写出目录.json")
    pack.add_argument("--date", default=None)
    pack.set_defaults(func=cmd_pack)

    fit = sub.add_parser("fit-layout", help="只报告分版缺口与建议，不调用写手")
    fit.add_argument("--date", required=True)
    fit.add_argument("--inspect", action="store_true", help="仅查看本次修订的篇幅、稿号和证据摘要")
    fit.set_defaults(func=cmd_fit_layout)

    comp = sub.add_parser("compose", help="按版式 json 拼 HTML；无 pages 则失败")
    comp.add_argument("--date", default=None)
    comp.set_defaults(func=cmd_compose)

    select = sub.add_parser("select", help="核对并保存本期入选稿件的证据表")
    select.add_argument("--date", required=True)
    select.add_argument("--body-file", required=True)
    select.set_defaults(func=cmd_select)

    prepare = sub.add_parser("prepare", help="生成可审阅的发布候选页")
    prepare.add_argument("--date", required=True)
    prepare.set_defaults(func=cmd_prepare)

    rev = sub.add_parser("review", help="候选页按版导出 PNG 并量尺")
    rev.add_argument("--date", default=None)
    rev.add_argument("--pages", default="")
    rev.set_defaults(func=cmd_review)

    refs = sub.add_parser("review-inputs", help="读取已过整期量尺的核验对象，无须重复出图")
    refs.add_argument("--date", required=True)
    refs.add_argument("--group", required=True, choices=("stories", "figures", "pages", "drafts"))
    refs.add_argument("--id", default="")
    refs.set_defaults(func=cmd_review_inputs)

    source = sub.add_parser("source", help="打开来源并保存可核验原件")
    source.add_argument("--date", required=True)
    source_target = source.add_mutually_exclusive_group(required=True)
    source_target.add_argument("--url")
    source_target.add_argument("--selected", action="store_true")
    source.add_argument("--offset", type=int, default=0, help="入选来源缺失原件清单的起始偏移")
    source.add_argument("--line", default="")
    source.add_argument("--title", default="")
    source.add_argument("--published-date", default="")
    source.set_defaults(func=cmd_source)

    source_status = sub.add_parser("source-status", help="只读核对当前入选事实的原件覆盖及来源检查状态")
    source_status.add_argument("--date", required=True)
    source_status.add_argument("--id", default="", help="读取一篇选稿的逐事实来源与核实状态")
    source_status.set_defaults(func=cmd_source_status)

    mats = sub.add_parser("materials", help="列出素材路径，不含正文")
    mats.add_argument("--date", default=None)
    mats.set_defaults(func=cmd_materials)

    pub = sub.add_parser("publish", help="核对候选指纹后更新 docs/")
    pub.add_argument("--date", required=True)
    pub.add_argument("--approve", required=True)
    pub.add_argument("--final-review", type=Path, help="同一候选的主编终审记录 JSON")
    pub.set_defaults(func=cmd_publish)

    imgs = sub.add_parser("images", help="列出 img/<日期>/ 文件名，不含像素")
    imgs.add_argument("--date", default=None)
    imgs.set_defaults(func=cmd_images)

    plc = sub.add_parser("place", help="把一张图拷进 img/<日期>/")
    plc.add_argument("--date", default=None)
    plc.add_argument("--src", required=True)
    plc.add_argument("--name", default="")
    plc.set_defaults(func=cmd_place)

    fig = sub.add_parser("figure", help="把 img 路径写入版式 figures[].src，不改正文")
    fig.add_argument("--date", default=None)
    fig.add_argument("--id", required=True)
    fig.add_argument("--src", required=True)
    fig.set_defaults(func=cmd_figure)

    land = sub.add_parser("landed", help="主编核验落盘：空文件／缺文件／字数，无正文")
    land.add_argument("--date", default=None)
    land.add_argument("--kind", default="全部", help="线索|素材|版式|稿件|校对|版面|图|全部")
    land.add_argument("--line", default="", help="仅素材：数据|人工智能|科技|娱乐|动漫")
    land.add_argument("--path", default="", help="只核这一条相对路径")
    land.set_defaults(func=cmd_landed)

    args = p.parse_args()
    try:
        recovered = None
        if args.cmd in {"copy", "select", "pack", "put", "compose", "prepare", "review", "review-inputs",
                        "publish", "source", "source-status", "feed", "fit-layout"}:
            root, stamp = Path(args.root), _stamp(args.date)
            if (root / "schedule" / stamp / "revision" / "transaction.json").is_file():
                import revision
                recovered = revision.recover(root, stamp)
        out = recovered if recovered and not recovered.get("ok") else args.func(args)
    except (OSError, ValueError) as exc:
        out = {"ok": False, "error": str(exc)}
    if args.cmd in {"pack", "feed", "review-inputs", "source-status", "compose", "review", "put", "select"}:
        out = {"project_root": Path(args.root).resolve().as_posix(), **out}
        if args.cmd == "review" and not out.get("ok") and (Path(args.root) / f"{_stamp(args.date)}.html").is_file():
            out = {"layout_tools": "主编调版可用 select 的 {operation:'trial_layout'} 一次实测全刊题区、压行、字距、行距及图宽方案；主编自选版号后 select {operation:'apply_layout',pages:[...]} 只应用选中版并复验。优先解决版面问题，勿因纸高退稿。详见 rules/visual.md 开头。", **out}
    dump(out)
    if not out.get("ok", False):
        sys.exit(1)


if __name__ == "__main__":
    main()
