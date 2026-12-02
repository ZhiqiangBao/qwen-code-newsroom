#!/usr/bin/env python3
"""Split newspaper HTML by page and screenshot each section with Edge. No VL."""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

QUALITY_VERSION = 4
PAGE_W = 912
WINDOW_H = 3600
SCALE = 2
PAPER = "#f4f1ea"
MIN_RATIO = 1.35
MAX_RATIO = 1.75
PAGE_CSS = re.compile(r"\.page\s*\{[^}]*?width:\s*min\(\s*(\d+)px", re.S)
PAPER_CSS = re.compile(r"--paper\s*:\s*(#[0-9a-fA-F]{3,8})")


def detect_page(html: str, fallback_w: int, fallback_paper: str) -> tuple[int, str]:
    m = PAGE_CSS.search(html)
    width = int(m.group(1)) if m else fallback_w
    p = PAPER_CSS.search(html)
    return width, (p.group(1) if p else fallback_paper)


def find_edge() -> Path:
    env = os.environ
    candidates = [
        Path(env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(env.get("ProgramFiles", r"C:\Program Files"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(env.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError("msedge.exe not found")


def latest_html(root: Path) -> Path:
    files = sorted(root.glob("20[0-9][0-9]-[0-9][0-9]-[0-9][0-9].html"))
    if not files:
        raise FileNotFoundError("no YYYY-MM-DD.html in project root")
    return files[-1]


def split_pages(html: str, html_path: Path, page_w: int, paper: str) -> list[tuple[str, str]]:
    marker = '<section class="page"'
    idxs: list[int] = []
    pos = 0
    while True:
        found = html.find(marker, pos)
        if found < 0:
            break
        idxs.append(found)
        pos = found + 1
    head_end = html.find("<body>")
    if head_end < 0:
        raise ValueError("HTML missing <body>")
    head = re.sub(r'(?s)<nav class="nav">.*?</nav>', "", html[:head_end])
    src_uri = html_path.parent.resolve().as_uri()
    if not src_uri.endswith("/"):
        src_uri += "/"
    head = head.replace("<head>", f'<head><base href="{src_uri}">', 1)
    extra = ("<style>body{background:#00ff00 !important;margin:0 !important}"
             f".page{{width:{page_w}px !important;margin:0 !important;box-shadow:none !important;"
             f"background:{paper} !important}}</style>")
    head = head.replace("</head>", extra + "</head>")
    pages: list[tuple[str, str]] = []
    for i, start in enumerate(idxs):
        end = idxs[i + 1] if i + 1 < len(idxs) else html.find("</html>")
        sec = html[start:end]
        close = sec.find("</section>")
        if close < 0:
            continue
        sec = sec[: close + len("</section>")]
        m = re.search(r'id="([a-zA-Z0-9_-]+)"', sec)
        sid = m.group(1) if m else f"p{i + 1}"
        pages.append((sid, head + "<body>" + sec + "</body></html>"))
    return pages


def run_edge(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Retry a timed-out browser once with a fresh profile; keep all checks unchanged."""
    try:
        return subprocess.run(args, **kwargs)
    except subprocess.TimeoutExpired:
        profile = next((arg for arg in args if arg.startswith('--user-data-dir=')), None)
        if not profile:
            raise
        parent = Path(profile.split('=', 1)[1]).parent
        with tempfile.TemporaryDirectory(prefix='edge-retry-', dir=parent) as retry:
            retry_args = [f'--user-data-dir={retry}' if arg == profile else arg for arg in args]
            return subprocess.run(retry_args, **kwargs)


def screenshot(edge: Path, src_html: Path, out_png: Path, page_w: int, scale: int) -> None:
    uri = src_html.resolve().as_uri()
    result = run_edge(
        [
            str(edge),
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-first-run",
            "--disable-extensions",
            "--allow-file-access-from-files",
            f"--user-data-dir={src_html.parent / 'edge-profile'}",
            f"--force-device-scale-factor={scale}",
            "--virtual-time-budget=20000",
            f"--window-size={page_w},{WINDOW_H}",
            f"--screenshot={out_png}",
            uri,
        ],
        check=False,
        capture_output=True,
        timeout=50,
    )
    if result.returncode != 0:
        raise RuntimeError(f"screenshot failed: {result.stderr.decode(errors='replace')[-500:]}")


# Shared by the desktop page and the real 320 CSS-pixel issue viewport.
TEXT_CHECK = r"""
function checkFigures(page, errors, view) {
  const w = page.ownerDocument.defaultView;
  for (const img of page.querySelectorAll('img')) {
    if (!img.complete || !img.naturalWidth || !img.naturalHeight) continue;
    const s = w.getComputedStyle(img), r = img.getBoundingClientRect();
    const width = img.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight);
    const height = img.clientHeight - parseFloat(s.paddingTop) - parseFloat(s.paddingBottom);
    const label = img.getAttribute('alt') || img.getAttribute('src') || '图片';
    if (width > 0 && height > 0 && s.objectFit === 'fill' &&
        Math.abs((width / height) / (img.naturalWidth / img.naturalHeight) - 1) > 0.15)
      errors.push('[' + view + '图片拉伸] ' + label);
    const figure = img.closest('figure');
    const caption = figure && figure.querySelector('figcaption');
    if (!caption) continue;
    const c = caption.getBoundingClientRect(), cs = w.getComputedStyle(caption);
    if (cs.display === 'none' || cs.visibility !== 'visible' || !c.width || !c.height ||
        c.top < r.bottom - 1 || c.top - r.bottom > Math.max(24, r.height * 0.15) ||
        c.right <= r.left || c.left >= r.right)
      errors.push('[' + view + '图注错位] ' + label);
  }
}

function checkText(page, errors, view) {
  const doc = page.ownerDocument, w = doc.defaultView, entries = [], reported = new Set();
  const label = e => {
    const article = e.closest('article');
    const owner = article || e.closest('[id]') || e;
    const id = owner.id ? '#' + owner.id : '';
    const title = article && article.querySelector('h1,h2,h3,h4');
    const path = []; let node = e;
    while (node && node !== owner && path.length < 4) {
      let name = node.tagName.toLowerCase();
      if (node.id) { path.unshift(name + '#' + node.id); break; }
      const peers = node.parentElement ? Array.from(node.parentElement.children).filter(x => x.tagName === node.tagName) : [];
      if (peers.length > 1) name += ':nth-of-type(' + (peers.indexOf(node) + 1) + ')';
      path.unshift(name); node = node.parentElement;
    }
    return (owner.tagName.toLowerCase() + id + (title ? '「' + title.textContent.trim().slice(0, 35) + '」' : '') + (path.length ? ' ' + path.join(' > ') : ''));
  };
  const report = (kind, e, detail) => {
    const value = '[' + view + kind + '] ' + label(e) + (detail ? ' ' + detail : '');
    if (!reported.has(value)) { reported.add(value); errors.push(value); }
  };
  const walker = doc.createTreeWalker(page, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const n = walker.currentNode, e = n.parentElement;
    if (!e || !n.textContent.trim() || e.closest('script,style,noscript,template')) continue;
    let hidden = '', clip = [];
    const textStyle = w.getComputedStyle(e);
    const ink = textStyle.webkitTextFillColor || textStyle.color;
    if (/^rgba\([^)]*,\s*0(?:\.0+)?\s*\)$/.test(ink) || parseFloat(textStyle.fontSize) === 0)
      hidden = '文字颜色或字号不可见';
    for (let a = e; a; a = a.parentElement) {
      const s = w.getComputedStyle(a);
      if (s.display === 'none' || s.visibility !== 'visible' || Number(s.opacity) <= 0) hidden = '祖先或自身不可见';
      if (['hidden','clip','scroll','auto'].includes(s.overflowX) || ['hidden','clip','scroll','auto'].includes(s.overflowY))
        clip.push([a.getBoundingClientRect(), s.overflowX, s.overflowY, a]);
      if (a === page) break;
    }
    const range = doc.createRange(); range.selectNodeContents(n);
    const rects = Array.from(range.getClientRects()).filter(r => r.width > 0.5 && r.height > 0.5);
    if (hidden || !rects.length) {
      if (e.closest('article')) report('文字不可见', e, hidden || '无文字布局');
      continue;
    }
    let sampledNode = false;
    for (const r of rects) {
      const sx=w.scrollX, sy=w.scrollY;
      let left=r.left+sx, right=r.right+sx, top=r.top+sy, bottom=r.bottom+sy;
      for (const [c, x, y, a] of clip) {
        // A deliberately horizontally scrolling table is checked in its initial visible region.
        if (['hidden','clip','scroll','auto'].includes(x)) { left=Math.max(left,c.left+sx); right=Math.min(right,c.right+sx); }
        if (['hidden','clip','scroll','auto'].includes(y)) { top=Math.max(top,c.top+sy); bottom=Math.min(bottom,c.bottom+sy); }
      }
      if (!e.closest('.table-scroll') && (left > r.left+sx+1 || right < r.right+sx-1 ||
          top > r.top+sy+1 || bottom < r.bottom+sy-1))
        report('文字裁切', e, '文字部分超出裁切容器');
      if (right-left < 1 || bottom-top < 1) {
        if (!e.closest('.table-scroll')) report('文字不可见', e, '被容器裁切');
        continue;
      }
      entries.push({e, n, r, left, right, top, bottom});
      // Sample the first visible line of each text node; avoid repeated scrolling within the viewport.
      if (sampledNode) continue;
      sampledNode = true;
      if (top < w.scrollY || bottom > w.scrollY + w.innerHeight)
        w.scrollTo(0, Math.max(0, top - w.innerHeight / 2));
      const y=(top+bottom)/2-w.scrollY;
      let covered=0, sampled=0;
      for (const fraction of [0.2, 0.5, 0.8]) {
        const x=left+(right-left)*fraction-w.scrollX;
        if (x < 0 || x >= w.innerWidth || y < 0 || y >= w.innerHeight) continue;
        sampled++;
        const stack=doc.elementsFromPoint(x,y); let blocked=false;
        for (const el of stack) {
          if (el === e || el.contains(e) || e.contains(el)) break;
          const st=w.getComputedStyle(el), bg=st.backgroundColor;
          const alpha=bg.match(/rgba\([^,]+,[^,]+,[^,]+,\s*([\d.]+)\)/);
          if (Number(st.opacity)>0 && st.visibility==='visible' && (el.tagName==='IMG' || el.tagName==='VIDEO' || (bg !== 'transparent' && (!alpha || Number(alpha[1]) >= 0.95)))) { blocked=true; break; }
        }
        if (blocked) covered++;
      }
      if (sampled && covered === sampled) report('文字被遮挡', e, '文字行采样点均被覆盖');
    }
  }
  // Compare line fragments, not container boxes: columns and normal inline spans remain independent.
  entries.sort((a,b) => a.top-b.top);
  for (let i=0; i<entries.length; i++) for (let j=i+1; j<entries.length && entries[j].top < entries[i].bottom; j++) {
    const a=entries[i], b=entries[j];
    if (a.n === b.n || a.e === b.e || a.e.contains(b.e) || b.e.contains(a.e)) continue;
    const iw=Math.min(a.right,b.right)-Math.max(a.left,b.left), ih=Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top);
    if (iw > 4 && ih > 2 && iw >= 0.75*Math.min(a.right-a.left,b.right-b.left) && ih >= 0.75*Math.min(a.bottom-a.top,b.bottom-b.top))
      report('文字重叠', a.e, '与 ' + label(b.e) + ' 重叠');
  }
}
"""


def inspect_page(edge: Path, src_html: Path, page_w: int, scale: int, inner: bool) -> tuple[list[str], list[dict]]:
    # 与截图使用相同视口和浏览器配置；单独渲染的动态内容仍需人工核对。
    script = r"""<script>
addEventListener('load', () => {
  const errors = [];
  const page = document.querySelector('.page');
  if (!page) errors.push('未找到版面');
  else {
    if (INNER) {
      const folio = page.querySelector('.folio');
      const first = Array.from(page.children).find(e => {
        const r = e.getBoundingClientRect();
        return r.width && r.height && getComputedStyle(e).visibility !== 'hidden';
      });
      if (!folio || !first || (first !== folio && !first.contains(folio)))
        errors.push('[版头] 内页正文前缺少版头');
      else {
        const f = folio.getBoundingClientRect();
        for (const e of page.children) {
          if (e === first) continue;
          const r = e.getBoundingClientRect();
          if (r.width && r.height && r.top < f.bottom - 1) {
            errors.push('[版头] 内容出现在版头之前或与版头重叠'); break;
          }
        }
      }
    }
    for (const img of page.querySelectorAll('img')) {
      const r = img.getBoundingClientRect();
      const label = img.getAttribute('alt') || img.getAttribute('src') || '图片';
      if (!img.complete || !img.naturalWidth || !img.naturalHeight) {
        errors.push('[断图] ' + label); continue;
      }
      const style = getComputedStyle(img);
      if (!r.width || !r.height || style.visibility !== 'visible') {
        errors.push('[图片不可见] ' + label); continue;
      }
      const cw = img.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      const ch = img.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
      const imageRatio = img.naturalWidth / img.naturalHeight;
      if (cw > 0 && ch > 0 && style.objectFit === 'cover' &&
          Math.abs(cw / ch / imageRatio - 1) > 0.02)
        errors.push('[裁图] ' + label);
      for (let parent = img.parentElement; parent && parent !== page; parent = parent.parentElement) {
        const ps = getComputedStyle(parent), pr = parent.getBoundingClientRect();
        const clipX = ['hidden','clip','scroll','auto'].includes(ps.overflowX);
        const clipY = ['hidden','clip','scroll','auto'].includes(ps.overflowY);
        if ((clipX && (r.left < pr.left - 1 || r.right > pr.right + 1)) ||
            (clipY && (r.top < pr.top - 1 || r.bottom > pr.bottom + 1))) {
          errors.push('[裁图] ' + label); break;
        }
      }
    }
  }
  // Measure the last rendered text line in each visual column of each flow.
  const columns = [];
  if (page) for (const flow of page.querySelectorAll('.flow')) {
    const fs = getComputedStyle(flow), count = parseInt(fs.columnCount) || 1;
    if (count < 2 || fs.display === 'grid') continue;
    const fr = flow.getBoundingClientRect(), gap = parseFloat(fs.columnGap) || 0;
    const width = (fr.width - gap * (count - 1)) / count;
    const bottoms = Array(count).fill(null);
    const walker = document.createTreeWalker(flow, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (!node.textContent.trim()) continue;
      const range = document.createRange(); range.selectNodeContents(node);
      for (const rect of range.getClientRects()) {
        if (!rect.width || !rect.height) continue;
        const col = Math.floor((rect.left - fr.left + 1) / (width + gap));
        if (col >= 0 && col < count) bottoms[col] = Math.max(bottoms[col] ?? -Infinity, rect.bottom);
      }
    }
    const used = bottoms.filter(v => v !== null);
    if (used.length > 1) {
      const delta = Math.max(...used) - Math.min(...used);
      columns.push({column_width_px: width, column_bottom_gap_px: delta, bottoms_px: bottoms});
      if (delta > width + 0.01) errors.push('[栏尾] 末行高差 ' + delta.toFixed(1) + 'px 超过栏宽 ' + width.toFixed(1) + 'px');
    }
  }
  document.body.setAttribute('data-review-columns', JSON.stringify(columns));
  document.body.setAttribute('data-review-errors', JSON.stringify(errors));
});
</script>""".replace('INNER', 'true' if inner else 'false')
    import layout_gaps
    script = script.replace("  document.body.setAttribute('data-review-columns'", "  checkText(page, errors, '桌面');\n  checkFigures(page, errors, '桌面');\n  checkPageGaps(page, errors);\n  document.body.setAttribute('data-review-columns'")
    script = script.replace('<script>', '<script>' + TEXT_CHECK + layout_gaps.GAP_CHECK, 1)
    source = src_html.read_text(encoding="utf-8").replace('</body>', script + '</body>')
    src_html.write_text(source, encoding="utf-8")
    result = run_edge(
        [str(edge), '--headless=new', '--disable-gpu', '--hide-scrollbars',
         '--no-first-run', '--disable-extensions', '--allow-file-access-from-files',
         f'--user-data-dir={src_html.parent / "edge-profile"}',
         f'--force-device-scale-factor={scale}', '--virtual-time-budget=20000',
         f'--window-size={page_w},{WINDOW_H}', '--dump-dom', src_html.resolve().as_uri()],
        check=False, capture_output=True, timeout=50,
    )
    if result.returncode:
        raise RuntimeError('版面检查失败：' + result.stderr.decode(errors='replace')[-500:])
    dom = result.stdout.decode('utf-8', errors='replace')
    match = re.search(r'data-review-errors="([^"]*)"', dom)
    if not match:
        raise RuntimeError('版面检查未完成')
    columns = re.search(r'data-review-columns="([^"]*)"', dom)
    if not columns:
        raise RuntimeError('栏尾检查未完成')
    return json.loads(html_lib.unescape(match.group(1))), json.loads(html_lib.unescape(columns.group(1)))


def crop_sentinel(png_path: Path) -> str | None:
    from PIL import Image

    with Image.open(png_path) as src:
        im = src.convert("RGB")
    w, h = im.size
    px = im.load()
    bg = px[w // 2, h - 2]
    if bg[1] < 200 or bg[0] > 80 or bg[2] > 80:
        return f"{png_path.name} 底部不是哨兵绿，版面可能高于窗口"
    warn = None

    def row_ink(y: int) -> bool:
        for x in range(0, w, 16):
            r, g, b = px[x, y]
            if abs(r - bg[0]) > 12 or abs(g - bg[1]) > 12 or abs(b - bg[2]) > 12:
                return True
        return False

    hit = -1
    for y in range(h - 1, -1, -4):
        if row_ink(y):
            hit = y
            break
    if hit < 0:
        im.close()
        return f"{png_path.name} 未检测到版面"
    bottom = hit
    for y in range(min(h - 1, hit + 4), hit, -1):
        if row_ink(y):
            bottom = y
            break
    cut = min(h, max(200, bottom + 1))
    cropped = im.crop((0, 0, w, cut))
    im.close()
    cropped.save(png_path)
    cropped.close()
    return warn


def dimension_error(width: int, height: int, scale: int) -> str:
    if abs(width - PAGE_W * scale) > 10 or height <= 0:
        return f"[纸宽] 导出 {width}×{height} 像素，期望纸宽 {PAGE_W * scale}"
    ratio = height / width
    if ratio < MIN_RATIO:
        return f"[版面过短] 高宽比 {ratio:.4f} 低于 {MIN_RATIO}"
    if ratio > MAX_RATIO:
        return f"[长卷] 高宽比 {ratio:.4f} 超过 {MAX_RATIO}"
    return ""


def run(html: str | Path, output: str | Path, pages: str = "", width: int = 0, scale: int = 0) -> dict:
    try:
        from PIL import Image
    except ImportError:
        return {"ok": False, "error": "需要 pillow"}
    html_path = Path(html).resolve()
    if not html_path.is_file():
        return {"ok": False, "error": f"missing html: {html_path}"}
    if not output:
        return {"ok": False, "error": "必须给 output；见 rules/disk.md「版面」行"}
    out_dir = Path(output).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_html = html_path.read_text(encoding="utf-8")
    probe = raw_html + "".join(
        (html_path.parent / m).resolve().read_text(encoding="utf-8")
        for m in re.findall(r'<link[^>]+rel="stylesheet"[^>]+href="([^"]+)"', raw_html)
        if not m.startswith(("http", "//")) and (html_path.parent / m).is_file()
    )
    page_w, paper = detect_page(probe, PAGE_W, PAPER)
    if width:
        page_w = width
    scale = scale or SCALE
    if page_w != PAGE_W:
        return {"ok": False, "errors": [f"[纸宽] 版式使用 {page_w}px，要求 {PAGE_W}px"]}
    want = {p.strip().lower() for p in (pages or "").split(",") if p.strip()}
    try:
        page_docs = split_pages(raw_html, html_path, page_w, paper)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    first_sid = page_docs[0][0] if page_docs else ""
    if want:
        found = {sid.lower() for sid, _ in page_docs}
        missing = sorted(want - found)
        if missing:
            return {"ok": False, "error": "missing pages: " + ", ".join(missing)}
        page_docs = [(sid, doc) for sid, doc in page_docs if sid.lower() in want]
    if not page_docs:
        return {"ok": False, "error": "no matching pages"}
    import issue_quality
    artifacts = issue_quality.read_issue(raw_html).copy_artifacts
    if want:
        artifacts = [item for item in artifacts if item["page"] in want]
    try:
        edge = find_edge()
    except FileNotFoundError as e:
        return {"ok": False, "error": str(e)}
    import prelayout_measure
    preliminary = prelayout_measure.measure(html_path)
    if not preliminary.get("ok"):
        return {"ok": False, "error": preliminary.get("error") or "初排图片或版面测量未完成",
                "prelayout": preliminary}
    pre_pages = {item["id"].lower(): item for item in preliminary["pages"]}
    if any(sid.lower() not in pre_pages for sid, _ in page_docs):
        return {"ok": False, "error": "初排未覆盖全部待量尺版面", "prelayout": preliminary}

    def inspect_one(job):
        i, (sid, doc) = job
        pre = pre_pages[sid.lower()]
        errors = [f"{sid}: {issue}" for issue in pre["paper_errors"]]
        errors.extend(issue_quality.copy_artifact_error(item) for item in artifacts if item["page"] == sid.lower())
        columns = []
        exported = None
        measure = None
        with tempfile.TemporaryDirectory(prefix="layout-page-") as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / f"{sid}.html"
            raw = tmp_path / f"{sid}.raw.png"
            src.write_text(doc, encoding="utf-8")
            try:
                screenshot(edge, src, raw, page_w, scale)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                errors.append(f"{sid}: 截图失败：{exc}")
            try:
                page_errors, columns = inspect_page(edge, src, page_w, scale, sid != first_sid)
                errors.extend(f"{sid}: {error}" for error in page_errors)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                errors.append(f"{sid}: 桌面检查失败：{exc}")
            try:
                if not raw.is_file():
                    raise RuntimeError("截图文件缺失")
                note = crop_sentinel(raw)
                if note:
                    raise RuntimeError(note)
                # Never trim a page when screenshot and initial render disagree.
                with Image.open(raw) as png:
                    actual_height = png.height / scale
                geometry_changed = abs(actual_height - pre["natural_height_px"]) > 2
                if geometry_changed:
                    errors.append(f"{sid}: [排版变化] 初排 {pre['natural_height_px']:.2f}px，校样 {actual_height:.2f}px；请重新初排")
                if not pre["paper_errors"] and not geometry_changed:
                    with Image.open(raw) as png:
                        page_image = png.convert("RGB")
                    canvas = Image.new("RGB", (page_w * scale, prelayout_measure.PAPER_HEIGHT * scale), paper)
                    canvas.paste(page_image, (0, 0))
                    canvas.save(raw)
                proof = raw.read_bytes()
                dest = out_dir / f"{i:02d}_{sid.upper()}.png"
                dest.write_bytes(proof)
                exported = dest.name
                with Image.open(dest) as png:
                    w_px, h_px = png.size
                measure = {"id": sid.lower(), "page": dest.name, "px": [w_px, h_px],
                           "ratio": round(h_px / w_px, 2) if w_px else None,
                           "sha256": hashlib.sha256(proof).hexdigest(), "columns": columns,
                           "natural_height_px": pre["natural_height_px"],
                           "last_content_bottom_px": pre["last_content_bottom_px"],
                           "artificial_height": pre["artificial_height"]}
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"{sid}: 校样处理失败：{exc}")
        return errors, exported, measure

    # Each worker owns its temporary directory and Edge profile. map preserves
    # the original page order even when later pages complete first.
    with ThreadPoolExecutor(max_workers=min(2, len(page_docs))) as pool:
        results = list(pool.map(inspect_one, enumerate(page_docs, 1)))
    errors = [error for row in results for error in row[0]]
    exported = [row[1] for row in results if row[1] is not None]
    measure = [row[2] for row in results if row[2] is not None]
    payload = {
        "ok": not errors,
        "errors": errors,
        "copy_artifacts": artifacts,
        "dir": str(out_dir).replace("\\", "/"),
        "n": len(exported),
        "pages": exported,
        "page_width_px": page_w,
        "scale": scale,
        "expect_png_width_px": PAGE_W * scale,
        "window_h_px": WINDOW_H,
        "measure": measure,
        "prelayout": preliminary,
        "paper_height_px": prelayout_measure.PAPER_HEIGHT,
        "page_feedback": [{"id": sid.lower(), "errors": row[0],
                           "ratio": row[2]["ratio"] if row[2] else None}
                          for (_, (sid, _)), row in zip(enumerate(page_docs, 1), results)],
    }
    if not want:
        payload["quality_version"] = QUALITY_VERSION
    return payload


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    parser = argparse.ArgumentParser()
    parser.add_argument("--html", default="")
    parser.add_argument("--pages", default="")
    parser.add_argument("--output", default="")
    parser.add_argument("--width", type=int, default=0)
    parser.add_argument("--scale", type=int, default=0)
    parser.add_argument("--root", default="")
    args = parser.parse_args()
    root = Path(args.root).resolve() if args.root else Path.cwd()
    html_path = Path(args.html).resolve() if args.html else latest_html(root)
    payload = run(html_path, args.output, pages=args.pages, width=args.width, scale=args.scale)
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
