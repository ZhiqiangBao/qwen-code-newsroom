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
from pathlib import Path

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
    script = script.replace("  document.body.setAttribute('data-review-columns'", "  checkText(page, errors, '桌面');\n  document.body.setAttribute('data-review-columns'")
    script = script.replace('<script>', '<script>' + TEXT_CHECK, 1)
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


def inspect_mobile(edge: Path, html_path: Path, tmp_path: Path) -> dict:
    # An iframe supplies an exact 320 CSS-pixel viewport, including media queries.
    wrapper = tmp_path / 'mobile.html'
    uri = html_lib.escape(html_path.resolve().as_uri(), quote=True)
    wrapper.write_text(r'''<!doctype html><iframe id="issue" width="320" height="800" src="URI"></iframe>
<script>
TEXT_CHECK_PLACEHOLDER
const frame = document.getElementById('issue');
frame.onload = () => {
  const d = frame.contentDocument, w = frame.contentWindow, result = {};
  const pages = Array.from(d.querySelectorAll('.page'));
  const visible = e => { const r=e.getBoundingClientRect(), s=w.getComputedStyle(e); return r.width>0 && r.height>0 && s.display!=='none' && s.visibility==='visible'; };
  for (const page of pages) {
    const errors = [], id = page.id;
    const nav = Array.from(d.querySelectorAll('nav a')).filter(a => a.hash === '#' + id);
    if (!nav.length || !nav.some(visible)) errors.push('[手机导航] 缺少可见的本版链接');
    for (const flow of page.querySelectorAll('.flow')) {
      const s = w.getComputedStyle(flow);
      if ((parseInt(s.columnCount) || 1) > 1 || (s.display === 'grid' && s.gridTemplateColumns.split(' ').length > 1))
        errors.push('[手机排版] 未重排为单栏');
    }
    for (const article of page.querySelectorAll('article')) {
      const links = article.querySelectorAll('.article-sources a');
      if (!links.length) errors.push('[手机来源] 文章缺少来源链接');
      for (const a of links) {
        if (!visible(a) || !/^https?:$/.test(a.protocol)) errors.push('[手机来源] 链接不可见或地址无效');
      }
    }
    for (const e of page.querySelectorAll('*')) {
      const r=e.getBoundingClientRect(), s=w.getComputedStyle(e);
      if (!visible(e) || e.closest('.table-scroll')) continue;
      if (r.left < -1 || r.right > 321 || (e.scrollWidth > e.clientWidth + 1 && !['auto','scroll'].includes(s.overflowX))) {
        errors.push('[手机溢出] ' + e.tagName.toLowerCase() + (e.className && typeof e.className === 'string' ? '.' + e.className.trim().replace(/\s+/g,'.') : ''));
        break;
      }
    }
    checkText(page, errors, '手机');
    result[id] = errors;
  }
  if (w.innerWidth !== 320 || !pages.length) result._error = '320px 手机检查未完成';
  document.body.setAttribute('data-mobile-review', JSON.stringify(result));
};
</script>'''.replace('URI', uri).replace('TEXT_CHECK_PLACEHOLDER', TEXT_CHECK), encoding='utf-8')
    result = run_edge(
        [str(edge), '--headless=new', '--disable-gpu', '--no-first-run', '--disable-extensions',
         '--allow-file-access-from-files', f'--user-data-dir={tmp_path / "edge-profile"}',
         '--virtual-time-budget=20000', '--dump-dom', wrapper.resolve().as_uri()],
        check=False, capture_output=True, timeout=50)
    if result.returncode:
        raise RuntimeError('手机检查失败：' + result.stderr.decode(errors='replace')[-500:])
    match = re.search(r'data-mobile-review="([^"]*)"', result.stdout.decode('utf-8', errors='replace'))
    if not match:
        raise RuntimeError('手机检查未完成')
    data = json.loads(html_lib.unescape(match.group(1)))
    if data.get('_error'):
        raise RuntimeError(data['_error'])
    return data



def mobile_proofs(edge: Path, html_path: Path, tmp_path: Path, out_dir: Path, sid: str, number: int) -> tuple[int, list[dict]]:
    """Capture the actual issue in a 320 CSS-pixel iframe, in readable segments."""
    from PIL import Image
    wrapper = tmp_path / 'mobile-proof.html'
    uri = html_lib.escape(html_path.resolve().as_uri(), quote=True)
    # Retain the real page, navigation and CSS; hide other editions only to bound capture.
    template = """<!doctype html><style>html,body{margin:0;padding:0}iframe{border:0;display:block}</style>
<iframe id="issue" width="320" height="1000" src="URI"></iframe><script>
const f=document.getElementById('issue'); f.onload=()=>{
 const d=f.contentDocument, w=f.contentWindow, target=d.getElementById(PAGE);
 if(!target){document.body.dataset.error='missing page';return;}
 for(const p of d.querySelectorAll('.page')) if(p!==target) p.style.display='none';
 document.body.dataset.height=Math.ceil(Math.max(d.documentElement.scrollHeight,d.body.scrollHeight));
 w.scrollTo(0, OFFSET);
};</script>"""
    def write(offset: int) -> None:
        wrapper.write_text(template.replace('URI', uri).replace('PAGE', json.dumps(sid)).replace('OFFSET', str(offset)), encoding='utf-8')
    base = [str(edge), '--headless=new', '--disable-gpu', '--hide-scrollbars', '--no-first-run',
            '--disable-extensions', '--allow-file-access-from-files',
            f'--user-data-dir={tmp_path / "edge-profile"}', '--force-device-scale-factor=1',
            '--virtual-time-budget=20000', '--window-size=500,1100']
    write(0)
    result = run_edge(base + ['--dump-dom', wrapper.resolve().as_uri()], capture_output=True, timeout=50)
    match = re.search(r'data-height="(\d+)"', result.stdout.decode('utf-8', errors='replace'))
    if result.returncode or not match:
        raise RuntimeError(f'{sid}: 手机校样高度检查失败')
    height = int(match.group(1))
    proofs = []
    for part, offset in enumerate(range(0, height, 1000), 1):
        scroll_to = min(offset, max(0, height - 1000))
        write(scroll_to)
        raw = tmp_path / 'mobile-raw.png'
        result = run_edge(base + [f'--screenshot={raw}', wrapper.resolve().as_uri()], capture_output=True, timeout=50)
        if result.returncode or not raw.is_file():
            raise RuntimeError(f'{sid}: 手机校样导出失败')
        dest = out_dir / f'{number:02d}_{sid.upper()}_mobile_{part:03d}.png'
        with Image.open(raw) as image:
            if image.width < 320 or image.height < 1000:
                raise RuntimeError(f'{sid}: 手机校样尺寸不足')
            top = offset - scroll_to
            image.crop((0, top, 320, top + min(1000, height - offset))).save(dest, optimize=True)
        proofs.append({'path': dest.name, 'sha256': hashlib.sha256(dest.read_bytes()).hexdigest(),
                       'offset_px': offset, 'width_px': 320})
    return height, proofs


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
    try:
        edge = find_edge()
    except FileNotFoundError as e:
        return {"ok": False, "error": str(e)}
    exported: list[str] = []
    measure: list[dict] = []
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="layout-export-") as tmp:
        tmp_path = Path(tmp)
        try:
            mobile = inspect_mobile(edge, html_path, tmp_path)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "error": str(e)}
        mobile_errors = [f"{sid}: {error}" for sid, _ in page_docs
                         for error in mobile.get(sid, [])]
        missing_mobile = [sid for sid, _ in page_docs if sid not in mobile]
        if missing_mobile:
            return {"ok": False, "error": "手机检查未找到版面: " + ", ".join(missing_mobile)}
        if mobile_errors:
            result = {"ok": False, "errors": mobile_errors, "dir": str(out_dir).replace("\\", "/"),
                      "n": 0, "pages": [], "measure": [], "mobile_width_px": 320}
            if not want:
                result["quality_version"] = 2
            return result
        for i, (sid, doc) in enumerate(page_docs, 1):
            src = tmp_path / f"{sid}.html"
            raw = tmp_path / f"{sid}.raw.png"
            src.write_text(doc, encoding="utf-8")
            try:
                screenshot(edge, src, raw, page_w, scale)
                page_errors, columns = inspect_page(edge, src, page_w, scale, sid != first_sid)
                if sid not in mobile:
                    raise RuntimeError(f"{sid}: 手机检查未找到版面")
                errors.extend(f"{sid}: {error}" for error in page_errors + mobile[sid])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
                return {"ok": False, "error": str(e)}
            dest = out_dir / f"{i:02d}_{sid.upper()}.png"
            if not raw.is_file():
                return {"ok": False, "error": f"screenshot failed: {sid}"}
            note = crop_sentinel(raw)
            if note:
                return {"ok": False, "error": f"{sid}: {note}"}
            proof = raw.read_bytes()
            dest.write_bytes(proof)
            exported.append(dest.name)
            with Image.open(dest) as png:
                w_px, h_px = png.size
            try:
                mobile_height, mobile_images = mobile_proofs(edge, html_path, tmp_path, out_dir, sid, i) if not want else (0, [])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
                return {"ok": False, "error": str(e)}
            measure.append(
                {
                    "id": sid.lower(),
                    "page": dest.name,
                    "px": [w_px, h_px],
                    "ratio": round(h_px / w_px, 2) if w_px else None,
                    "sha256": hashlib.sha256(proof).hexdigest(),
                    "columns": columns,
                    "mobile_width_px": 320,
                    "mobile_errors": mobile[sid],
                    "mobile_proofs": mobile_images,
                    "mobile_height_px": mobile_height,
                }
            )
    for m in measure:
        failure = dimension_error(*m["px"], scale)
        if failure:
            errors.append(f"{m['page']} {failure}")
    payload = {
        "ok": not errors,
        "errors": errors,
        "dir": str(out_dir).replace("\\", "/"),
        "n": len(exported),
        "pages": exported,
        "page_width_px": page_w,
        "scale": scale,
        "expect_png_width_px": PAGE_W * scale,
        "window_h_px": WINDOW_H,
        "measure": measure,
    }
    if not want:
        payload["quality_version"] = 2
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
