"""Estimate all composed pages in one browser render; this is not final review."""
from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import review

PAPER_HEIGHT = 1440
MIN_NATURAL_HEIGHT = 1368
PAPER_TOLERANCE = 1
TARGET_RATIO = PAPER_HEIGHT / review.PAGE_W


def paper_errors(page: dict) -> list[str]:
    """Check unpadded content against the 912 × 1440 paper."""
    height = float(page["natural_height_px"])
    bottom = float(page["last_content_bottom_px"])
    issues = []
    if page.get("artificial_height"):
        issues.append("[人为撑高] 固定或最小高度改变自然排版")
    if height > PAPER_HEIGHT + PAPER_TOLERANCE or bottom > PAPER_HEIGHT + PAPER_TOLERANCE:
        issues.append(f"[长卷] 自然高度 {height:.2f}px，内容末端 {bottom:.2f}px，超过纸高 {PAPER_HEIGHT}px")
    if height < MIN_NATURAL_HEIGHT - PAPER_TOLERANCE:
        issues.append(f"[版面过短] 自然高度 {height:.2f}px，低于 {MIN_NATURAL_HEIGHT}px")
    return issues


def measure(path: str | Path, target_ratio: float = TARGET_RATIO, *, fit=False) -> dict:
    source = Path(path).resolve()
    if not source.is_file():
        return {"ok": False, "error": f"missing html: {source}"}
    if abs(target_ratio - TARGET_RATIO) > 1e-9:
        return {"ok": False, "error": "本刊统一纸张为 912×1440px，不支持其他目标纸型"}
    raw = source.read_text(encoding="utf-8-sig")
    if "<head>" not in raw or "</head>" not in raw or "</body>" not in raw:
        return {"ok": False, "error": "HTML 缺少 head 或 body"}
    base = source.parent.as_uri().rstrip('/') + '/'
    raw = raw.replace('<head>', '<head><base href="' + html.escape(base, quote=True) + '">', 1)
    raw = raw.replace('</head>', '<style>.page{width:912px!important;margin:0!important;box-shadow:none!important}</style></head>', 1)
    script = r'''<script>
window.addEventListener('load', async () => {
  await document.fonts.ready;
  const target = TARGET, pages = [];
  const rect = e => e.getBoundingClientRect();
  for (const page of document.querySelectorAll('.page')) {

    const beforeFit = rect(page).height;
    let fitCSS = '';
    if (FIT_ENABLED && /^[a-f]\d+$/.test(page.id)) {
      const style = document.createElement('style');
      document.head.append(style);
      const id = '#' + page.id, base = id + ' .flow';
      const first = rect(page).height;
      const wide = page.querySelector('.article-figure.wide');
      const ideal = 1405;
      let score = Math.abs(first - ideal);
      if (first < 1368 || first > 1440) {
        const sizes = [13.5,14,13.25,13,12.75,12.5,14.5,15,15.5,16];
        const headings = wide ? [100,94,88,82,76] : ['normal', 'compact', 'spread', 'series', 'news'];
        for (const heading of headings) {
          for (const size of sizes) {
            if (size>14 && first>1440 || score<3) continue;
            let rules = wide ? base+' figure.article-figure.wide{column-span:all;width:'+heading+'%;margin:0 auto 12px}'+
                base+' figure.article-figure.wide img{max-height:none;height:auto;width:100%;object-fit:contain}' : '';
            if (heading==='compact') rules += base+' .article-heading .hed{font-size:18px;line-height:1.13;margin-bottom:4px}'+base+' .deck{font-size:12.5px;line-height:1.4;margin-bottom:4px}'+base+' .article-heading .by{margin-bottom:5px}';
            if (heading==='spread') rules += base+' article:first-child>.article-heading{column-span:all;margin-bottom:10px}'+base+' article:first-child .hed{font-size:25px;line-height:1.18}';
            if (heading==='series') rules += base+' .article-heading{column-span:all;margin:0 0 6px}'+base+' .article-heading .hed{font-size:19px;line-height:1.15;margin-bottom:4px}'+base+' .deck{font-size:13px;line-height:1.4;margin-bottom:4px}';
            if (heading==='news') rules += base+'{column-gap:12px}'+base+' .article-heading .hed{font-size:17px;line-height:1.15;margin-bottom:3px}'+base+' .deck{font-size:12.5px;line-height:1.35;margin-bottom:3px}'+base+' .by{margin-bottom:4px}'+base+' .article-sources{margin-top:4px;padding-top:3px}'+base+' article{margin-bottom:5px}'+base+' .kicker{margin-bottom:2px}';
            const measure = (line) => {
              const css = rules+base+' article>p:not(.article-sources){font-size:'+size+'px;line-height:'+line+';letter-spacing:'+(heading==='news'?'-0.015em':'normal')+'}';
              style.textContent = css;
              const h = rect(page).height;
              const cost = Math.abs(h - ideal) + 10*Math.abs(size-13.5) + 30*Math.abs(line-1.5) + (heading==='normal'?0:7);
              if (h>=1370 && h<=1437 && cost < score) {score=cost;fitCSS=css;}
              return h;
            };
            let lo=1.45, hi=1.79;
            const low=measure(lo), high=measure(hi);
            if (low>1437 || high<1370) continue;
            for(let i=0;i<6;i++){
              const mid=Number(((lo+hi)/2).toFixed(3));
              if(measure(mid)<ideal)lo=mid;else hi=mid;
            }
          }
        }
        style.textContent = fitCSS;
      }
    }
    const flows = [...page.querySelectorAll('.flow')];
    const containers = [page, ...flows];
    const before = containers.map(e => rect(e).height);
    const styles = containers.map(e => getComputedStyle(e));
    const forcedMinHeight = styles.some(s => parseFloat(s.minHeight) > 0);
    for (const e of containers) {
      e.style.setProperty('height', 'auto', 'important');
      e.style.setProperty('min-height', '0', 'important');
      e.style.setProperty('max-height', 'none', 'important');
    }
    const box = rect(page);
    const forcedHeight = forcedMinHeight || containers.some((e, i) => Math.abs(before[i] - rect(e).height) > 1);
    let lastContent = 0;
    const walker = document.createTreeWalker(page, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const n = walker.currentNode, e = n.parentElement;
      if (!e || !n.textContent.trim() || e.closest('script,style,noscript,template')) continue;
      const st = getComputedStyle(e);
      if (st.display === 'none' || st.visibility !== 'visible') continue;
      const r = document.createRange(); r.selectNodeContents(n);
      for (const piece of r.getClientRects()) lastContent = Math.max(lastContent, piece.bottom - box.top);
    }
    for (const e of page.querySelectorAll('img,svg,canvas,video,table,figcaption'))
      lastContent = Math.max(lastContent, rect(e).bottom - box.top);
    const p = page.querySelector('.flow article > p:not(.article-sources)') || page.querySelector('article p') || page;
    const ps = getComputedStyle(p);
    let line = parseFloat(ps.lineHeight);
    if (!Number.isFinite(line)) line = parseFloat(ps.fontSize) * 1.2;
    const images = [...page.querySelectorAll('figure')].map(f => {
      const image = f.querySelector('img'), r = rect(f);
      return {id: f.dataset.figureId || '', height_px: Math.round(r.height * 100) / 100,
              width_px: Math.round(r.width * 100) / 100,
              image_loaded: !!(image && image.complete && image.naturalWidth && image.naturalHeight)};
    });
    const flowHeight = flows.reduce((total, f) => total + rect(f).height, 0);
    const fixed = Math.max(0, box.height - flowHeight);
    const delta = target - box.height;
    pages.push({id: page.id, fit_css:fitCSS, before_fit_px:beforeFit, paper_width_px: box.width, natural_height_px: Math.round(box.height * 100) / 100,
      target_height_px: target, fixed_height_px: Math.round(fixed * 100) / 100,
      available_flow_height_px: Math.round(Math.max(0, target - fixed) * 100) / 100,
      remaining_px: Math.round(delta * 100) / 100, line_height_px: Math.round(line * 100) / 100,
      remaining_lines: Math.round(delta / line * 10) / 10, figures: images,
      last_content_bottom_px: Math.round(lastContent * 100) / 100,
      bottom_blank_px: Math.round((target - lastContent) * 100) / 100,
      artificial_height: forcedHeight,
      note: '行数为单栏竖向高度折算；正数有余量，负数超出。图文占位可能跨栏，须再做整期 review。'});
  }
  document.body.setAttribute('data-prelayout', JSON.stringify({pages}));
});
</script>'''.replace('TARGET', str(round(review.PAGE_W * target_ratio, 2)))
    script = script.replace("FIT_ENABLED", "true" if fit else "false")
    raw = raw.replace('</body>', script + '</body>', 1)
    try:
        edge = review.find_edge()
        with tempfile.TemporaryDirectory(prefix='prelayout-') as tmp:
            folder = Path(tmp)
            input_path = folder / 'issue.html'
            input_path.write_text(raw, encoding='utf-8')
            result = review.run_edge([str(edge), '--headless=new', '--disable-gpu', '--no-first-run',
                '--disable-extensions', '--hide-scrollbars', '--allow-file-access-from-files', f'--user-data-dir={folder / "profile"}',
                '--virtual-time-budget=20000', '--window-size=912,3600', '--dump-dom', input_path.as_uri()],
                check=False, capture_output=True, timeout=50)
        if result.returncode:
            return {"ok": False, "error": "浏览器初排失败：" + result.stderr.decode(errors='replace')[-500:]}
        match = re.search(r'data-prelayout="([^"]*)"', result.stdout.decode('utf-8', errors='replace'))
        if not match:
            return {"ok": False, "error": "浏览器未完成初排测量"}
        pages = json.loads(html.unescape(match.group(1)))['pages']
        if not pages or any(not page['id'] or abs(page['paper_width_px'] - review.PAGE_W) > 1 for page in pages):
            return {"ok": False, "error": "初排缺少版号或纸宽不是 912px"}
        incomplete = [page['id'] for page in pages if any(not f['image_loaded'] for f in page['figures'])]
        for page in pages:
            page["paper_errors"] = paper_errors(page)
        return {"ok": not incomplete, "kind": "初排估算", "target_ratio": target_ratio,
                "paper_width_px": review.PAGE_W, "paper_height_px": PAPER_HEIGHT,
                "minimum_natural_height_px": MIN_NATURAL_HEIGHT,
                "notice": "仅供排版工位预算，不代替整期 review 或图片核验。",
                "pages": pages, "missing_images": incomplete}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"初排测量失败：{exc}"}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description='整期浏览器初排测高，不代替正式量尺')
    parser.add_argument('--html', required=True)
    parser.add_argument('--target-ratio', type=float, default=TARGET_RATIO)
    args = parser.parse_args()
    result = measure(args.html, args.target_ratio)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
