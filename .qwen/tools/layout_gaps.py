"""Browser-side measurement of large unoccupied areas in newspaper columns.

Injected into review.inspect_page alongside its other layout checks.  The
measurement uses DOM text-line rectangles and media boxes, not pixel colour:
white backgrounds within photographs or illustrations remain occupied.
"""

GAP_CHECK = r"""
function checkPageGaps(page, errors) {
  if (!page) return;
  const pageBox = page.getBoundingClientRect();
  const pageId = page.id || '?';
  const visible = e => {
    for (let p = e; p; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (s.display === 'none' || s.visibility !== 'visible' || Number(s.opacity) <= 0) return false;
      if (p === page) break;
    }
    return true;
  };
  const flows = [...page.querySelectorAll('.flow')].filter(visible);
  const footer = [...page.querySelectorAll('footer.foot')].find(visible);
  const footerTop = footer ? footer.getBoundingClientRect().top : null;
  const seen = new Set();
  function report(column, start, end, threshold) {
    const height = end - start;
    if (height < threshold - 0.01) return;
    const y1 = Math.round(start - pageBox.top), y2 = Math.round(end - pageBox.top);
    const key = `${column}:${y1}:${y2}`;
    if (seen.has(key)) return;
    seen.add(key);
    errors.push(`[天窗] ${pageId} 第${column}栏 y=${y1}–${y2}px，高 ${Math.round(height)}px`);
  }
  for (let flowIndex = 0; flowIndex < flows.length; flowIndex++) {
    const flow = flows[flowIndex], rect = flow.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    const style = getComputedStyle(flow);
    const leftPad = parseFloat(style.paddingLeft) || 0, rightPad = parseFloat(style.paddingRight) || 0;
    const innerLeft = rect.left + (parseFloat(style.borderLeftWidth) || 0) + leftPad;
    const innerWidth = flow.clientWidth - leftPad - rightPad;
    const gap = parseFloat(style.columnGap) || 0;
    let widths;
    if (style.display === 'grid' || style.display === 'inline-grid') {
      widths = style.gridTemplateColumns.split(/\s+/).map(parseFloat).filter(n => Number.isFinite(n) && n > 1);
      if (!widths.length) widths = [innerWidth];
    } else {
      const count = Math.max(1, parseInt(style.columnCount, 10) || 1);
      widths = Array(count).fill((innerWidth - gap * (count - 1)) / count);
    }
    if (widths.length > 8 || widths.some(w => w < 20)) continue;
    const columns = [];
    let x = innerLeft;
    for (const width of widths) {
      columns.push({left: x, right: x + width, occupied: []});
      x += width + gap;
    }
    function occupy(r) {
      if (!r || r.width < .5 || r.height < .5) return;
      for (const col of columns) {
        if (Math.min(r.right, col.right) - Math.max(r.left, col.left) > 1)
          col.occupied.push([Math.max(rect.top, r.top), Math.min(rect.bottom, r.bottom)]);
      }
    }
    const walker = document.createTreeWalker(flow, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode, parent = node.parentElement;
      if (!parent || !node.textContent.trim() || parent.closest('script,style,noscript,template') || !visible(parent)) continue;
      const range = document.createRange(); range.selectNodeContents(node);
      for (const r of range.getClientRects()) occupy(r);
    }
    for (const media of flow.querySelectorAll('img,svg,canvas,video,table')) {
      if (visible(media)) occupy(media.getBoundingClientRect());
    }
    const text = flow.querySelector('article p, article div, article');
    const ts = getComputedStyle(text || flow);
    let line = parseFloat(ts.lineHeight);
    if (!Number.isFinite(line)) line = (parseFloat(ts.fontSize) || 16) * 1.3;
    const threshold = Math.max(120, 6 * line);
    columns.forEach((col, index) => {
      const intervals = col.occupied.filter(p => p[1] > p[0]).sort((a,b) => a[0]-b[0]);
      if (!intervals.length) return;
      let bottom = intervals[0][1];
      for (let i = 1; i < intervals.length; i++) {
        const [top, end] = intervals[i];
        if (top > bottom) report(index + 1, bottom, top, threshold);
        bottom = Math.max(bottom, end);
      }
      // Only the final flow meets the page footer; earlier flows can be followed
      // by spanning headlines or bands that are not part of their columns.
      if (flowIndex === flows.length - 1 && footerTop !== null && footerTop >= bottom)
        report(index + 1, bottom, footerTop, threshold);
    });
  }
}
"""
