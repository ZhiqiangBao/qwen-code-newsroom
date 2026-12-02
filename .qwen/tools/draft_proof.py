"""Save the compositor's output as an offline unsigned reading proof."""
from __future__ import annotations

import base64
import html
import mimetypes
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import delivery
import publish


def _data(root: Path, base: Path, url: str) -> str:
    parts = urlsplit(html.unescape(url))
    if parts.scheme == 'data':
        return url
    if parts.scheme or parts.netloc or not parts.path or parts.query or parts.fragment:
        raise ValueError(f'清样资源不是本地文件: {url}')
    path = (base / unquote(parts.path)).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f'清样资源不存在或超出项目: {url}')
    mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    return f'data:{mime};base64,' + base64.b64encode(path.read_bytes()).decode('ascii')


def _css(root: Path, path: Path, seen: set[Path] | None = None) -> str:
    seen = set() if seen is None else seen
    path = path.resolve()
    if path in seen or not path.is_relative_to(root):
        raise ValueError('样式引用循环或超出项目')
    seen.add(path)
    text = path.read_text(encoding='utf-8-sig')
    def imp(m):
        url = m.group(1) or m.group(2)
        if urlsplit(url).scheme or url.startswith('//'):
            return ''  # Use installed font fallbacks in the offline proof.
        target = (path.parent / unquote(url)).resolve()
        return _css(root, target, seen)
    text = re.sub(r'@import\s+(?:url\(\s*["\']?([^"\')]+)["\']?\s*\)|["\']([^"\']+)["\'])\s*;', imp, text, flags=re.I)
    def resource(m):
        url = m.group(2).strip()
        return 'url("' + _data(root, path.parent, url) + '")'
    text = re.sub(r'url\(\s*(["\']?)(.*?)\1\s*\)', resource, text, flags=re.I)
    seen.remove(path)
    return text.replace('</style', '<\\/style')


def _portable(root: Path, source: str) -> str:
    def link(m):
        tag = m.group(0)
        href = re.search(r'\bhref\s*=\s*(["\'])(.*?)\1', tag, re.I)
        if not href:
            return tag
        url = html.unescape(href.group(2))
        if re.search(r'\brel\s*=\s*["\']stylesheet["\']', tag, re.I):
            path = (root / unquote(url)).resolve()
            return '<style>' + _css(root, path) + '</style>'
        return ''  # preconnects are unnecessary offline
    source = re.sub(r'<link\b[^>]*>', link, source, flags=re.I)
    def image(m):
        try:
            data = _data(root, root, m.group(3))
        except (OSError, ValueError):
            data = 'data:image/svg+xml;base64,' + base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"/>').decode('ascii')
        return m.group(1) + m.group(2) + data + m.group(2)
    source = re.sub(r'(<img\b[^>]*?\bsrc\s*=\s*)(["\'])(.*?)\2', image, source, flags=re.I | re.S)
    banner = ('<aside style="position:relative;z-index:100;background:#a51d1d;color:white;'
              'padding:14px;text-align:center;font:bold 18px sans-serif">待审样报 · 供核阅</aside>')
    return re.sub(r'(<body\b[^>]*>)', lambda m: m.group(1) + banner, source, count=1, flags=re.I)


def save(root: Path, stamp: str) -> dict:
    root = root.resolve()
    composed = (root / f'{stamp}.html').read_text(encoding='utf-8')
    output = _portable(root, composed).encode('utf-8')
    name = f'待审样报-{stamp}.html'

    def put(folder):
        dest = folder / name
        if not dest.is_file() or dest.read_bytes() != output:
            publish._atomic_write(dest, output)
        return str(dest)

    locations = {'runtime': put(root)}
    try:
        locations['desktop'] = put(delivery._desktop_dir())
    except (OSError, ValueError) as exc:
        locations['desktop_error'] = str(exc)
    return locations
