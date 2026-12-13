"""Compare typesetting choices on a rendered proof; only apply pages selected by the editor."""
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import edition
import prelayout_measure
import publish


def signature(root: Path, stamp: str):
    files = [root / f"{stamp}.html", root / "desk" / "版式" / f"{stamp}.json",
             root / "desk" / "版式" / f"{stamp}.fit.css", root / "desk" / "版式" / f"{stamp}.css",
             *sorted((root / "css").glob("*.css")), *sorted((root / "desk" / "稿件" / stamp).glob("*.md")),
             *sorted((root / "img" / stamp).glob("*"))]
    version = Path(__file__).with_name("prelayout_measure.py").read_bytes()
    return edition.story_digest({"typesetter": hashlib.sha256(version).hexdigest(),
                                 "inputs": {str(f.relative_to(root)): hashlib.sha256(f.read_bytes()).hexdigest()
                                            for f in files if f.is_file()}})


def describe(css):
    def value(key):
        values = re.findall(r"(?:\{|;)" + key + r":([^;}]+)", css)
        return values[-1] if values else ""
    return {"字号": value("font-size"), "行高": value("line-height"), "字距": value("letter-spacing"),
            "栏距": value("column-gap") or "原样", "题区": "跨栏" if "article-heading{column-span" in css else
            "紧凑" if "article-heading .hed" in css else "原样",
            "通栏图宽": next(iter(re.findall(r"wide\{column-span:all;width:(\d+%)", css)), "")}


def run(root, stamp, request):
    import desk
    root = root.resolve()
    edition.issue_date(stamp)
    html = root / f"{stamp}.html"
    if request["operation"] == "trial_layout":
        import copywrite
        edition.require_current_layout(root, stamp)
        cached = root / "schedule" / stamp / "type-trial.json"
        if not cached.exists() or json.loads(cached.read_text("utf-8")).get("key") != signature(root, stamp):
            built = copywrite.compose(root, stamp)
            if not built.get("ok"):
                return built
    if not html.is_file():
        return {"ok": False, "error": "先 compose 取得当前版样"}
    target = root / "desk" / "版式" / f"{stamp}.fit.css"
    folder = root / "schedule" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    output = folder / "type-trial.json"
    approved = folder / "selected-types.json"
    key = signature(root, stamp)
    trial = json.loads(output.read_text("utf-8")) if output.exists() else {}
    if request["operation"] == "trial_layout":
        if trial.get("key") != key:
            result = prelayout_measure.measure(html, fit=True)
            if not result["ok"]:
                return result
            pages, css = {}, {}
            for item in result["pages"]:
                pid, rules = item["id"], item["fit_css"]
                pages[pid] = {"原高": item["before_fit_px"], "试排高度": item["natural_height_px"]}
                if rules and not item["paper_errors"]:
                    pages[pid].update(describe(rules))
                    css[pid] = rules
                else:
                    pages[pid]["说明"] = item["paper_errors"] or "保留"
            if signature(root, stamp) != key:
                raise ValueError("试排期间文件有变化")
            trial = {"key": key, "pages": pages, "css": css}
            publish._atomic_write(output, json.dumps(trial, ensure_ascii=False).encode())
        return {"ok": True, "trial": trial["pages"], "available": list(trial["css"]),
                "action": "主编选择采用的版号，select 请求 operation=apply_layout，pages 为所选版号数组。"}
    ids = request.get("pages")
    if not isinstance(ids, list) or not ids or trial.get("key") != key or any(
            not isinstance(pid, str) or pid not in trial["css"] for pid in ids):
        return {"ok": False, "error": "只可采用本轮 trial_layout 列出的可选版号。版样变化时请先重新试排。"}
    with edition.assignment_lock(root, stamp):
        if signature(root, stamp) != key:
            raise ValueError("当前版样已变动")
        selected = json.loads(approved.read_text("utf-8")) if approved.exists() else {}
        previous = target.read_bytes() if target.exists() else b""
        if hashlib.sha256(previous).hexdigest() != selected.get("sha"):
            # A manual correction is part of the next trial's input, never overwrite it.
            selected = {"base": previous.decode("utf-8"), "css": {}}
        chosen = dict(selected.get("css", {}))
        for pid in ids:
            # Match the cascade in the browser trial, including the previous heading treatment.
            chosen[pid] = chosen.get(pid, "") + trial["css"][pid]
        base = selected.get("base", "")
        content = (base + "@media (min-width:761px){\n" + "\n".join(chosen.values()) + "\n}\n").encode()
        publish._atomic_write(target, content)
        publish._atomic_write(approved, json.dumps({"base": base, "css": chosen, "sha": hashlib.sha256(content).hexdigest()}).encode())
    result = desk.cmd_compose(SimpleNamespace(root=root, date=stamp))
    return {"ok": result["ok"], "applied": ids, "error": result.get("error"),
            "feedback": result.get("page_feedback", []), "html": result.get("html"),
            "heights": {pg["id"]: pg["natural_height_px"] for pg in result.get("prelayout", {}).get("pages", [])}}
