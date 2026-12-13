"""Prepare and release an immutable, evidence-bound edition package."""
from __future__ import annotations

import hashlib
import base64
import io
import json
import os
import posixpath
import re
import shutil
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

import edition
import issue_quality
import review

TAG = re.compile(r'<(?:link|img|source)\b[^>]*>', re.I)
ATTR = re.compile(r'''\b(href|src|srcset)\s*=\s*(["'])(.*?)\2''', re.I | re.S)
CSS_URL = re.compile(r'''url\(\s*(["']?)(.*?)\1\s*\)''', re.I)
CSS_IMPORT = re.compile(r'''(@import\s+)(["'])(.*?)\2''', re.I)


def _day(stamp: str) -> str:
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', stamp or ''):
        raise ValueError('date must be YYYY-MM-DD')
    if date.fromisoformat(stamp).isoformat() != stamp:
        raise ValueError('invalid date')
    return stamp


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _external(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme and parts.scheme.lower() not in {'http', 'https', 'data'}:
        raise ValueError(f'unsupported resource URL scheme: {url}')
    return bool(parts.scheme or parts.netloc or url.startswith('#'))


def _resolve(root: Path, base: Path, url: str) -> Path:
    parts = urlsplit(url)
    if not parts.path or parts.query or parts.fragment or '\\' in parts.path:
        raise ValueError(f'unsupported local resource URL: {url}')
    path = unquote(parts.path)
    if path.startswith('/') or '\\' in path or '\x00' in path:
        raise ValueError(f'unsafe resource URL: {url}')
    target = (base / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise ValueError(f'missing or unsafe local resource: {url}')
    return target


def _package(root: Path, stamp: str, html: str) -> tuple[str, dict[str, bytes]]:
    files: dict[str, bytes] = {}
    visiting: set[Path] = set()
    cache: dict[Path, str] = {}

    def resource(path: Path) -> str:
        if path in cache:
            return cache[path]
        if path in visiting:
            raise ValueError(f'cyclic CSS import: {path.name}')
        visiting.add(path)
        data = path.read_bytes()
        if path.suffix.lower() == '.css':
            css = data.decode('utf-8')
            # Assets are siblings by hash, so the relative path is stable before hashing CSS.
            def css_url(match):
                url = match.group(2).strip()
                if _external(url) or url.startswith('data:'):
                    return match.group(0)
                target = resource(_resolve(root, path.parent, url))
                return f'url("../{posixpath.relpath(target, f"assets/{stamp}")}")'
            def css_import(match):
                url = match.group(3).strip()
                if _external(url):
                    return match.group(0)
                target = resource(_resolve(root, path.parent, url))
                return f'{match.group(1)}"../{posixpath.relpath(target, f"assets/{stamp}")}"'
            css = CSS_URL.sub(css_url, css)
            css = CSS_IMPORT.sub(css_import, css)
            data = css.encode('utf-8')
        # Use a safe fixed basename: original names need not become URL syntax.
        suffix = path.suffix.lower()
        if not re.fullmatch(r'\.[a-z0-9]{1,8}', suffix):
            raise ValueError(f'unsupported resource type: {path.name}')
        dest = f'assets/{stamp}/{_hash(data)}/asset{suffix}'
        files[dest] = data
        cache[path] = dest
        visiting.remove(path)
        return dest

    if re.search(r'<(?:script|iframe|object|embed|video|audio)\b|\bstyle\s*=|<style\b|<base\b', html, re.I):
        raise ValueError('inline or active resources are not supported in edition packages')

    def tag(match):
        raw = match.group(0)
        is_link = bool(re.match(r'<link\b', raw, re.I))
        if re.search(r'\b(?:src|srcset|href)\s*=\s*[^\s"\']', raw, re.I):
            raise ValueError('resource attributes must use quotes')
        def attribute(a):
            key, quote, url = a.group(1), a.group(2), a.group(3).strip()
            if key.lower() == 'srcset':
                raise ValueError('srcset is not supported in edition packages')
            if not url:
                raise ValueError('empty resource URL')
            if _external(url) or url.startswith('data:'):
                if not is_link and not url.startswith('data:'):
                    raise ValueError(f'remote image is not packaged: {url}')
                return a.group(0)
            dest = resource(_resolve(root, root, url))
            return f'{key}={quote}{dest}{quote}'
        return ATTR.sub(attribute, raw)
    return TAG.sub(tag, html), files


def _image_bytes(src: str, files: dict[str, bytes]) -> bytes:
    if src.startswith('data:'):
        try:
            header, payload = src.split(',', 1)
            if not header.lower().startswith('data:image/') or not header.lower().endswith(';base64'):
                raise ValueError('图片 data URL 须为 base64 图片')
            return base64.b64decode(payload, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError('图片 data URL 无效') from exc
    if src not in files:
        raise ValueError(f'图片未包含在候选包：{src}')
    return files[src]


def _check_images(quality: dict, files: dict[str, bytes], root: Path | None = None, stamp: str = "") -> None:
    # Compare decoded pixels, not filenames, encoded bytes, or editorial IDs.
    from PIL import Image, ImageChops, ImageOps, ImageStat
    if root is not None:
        root = Path(root).resolve()
        lineup = json.loads((root / 'desk' / '版式' / f'{stamp}.json').read_text(encoding='utf-8-sig'))
        issue_quality.check_figure_bindings(quality, lineup,
            lambda src: _image_bytes(src, files),
            lambda src: _resolve(root, root, src).read_bytes())
    previous = []
    for page in quality['pages']:
        for fig in page['figures']:
            if len(fig['images']) != 1:
                continue
            fid = fig['id']
            data = _image_bytes(fig['images'][0]['src'], files)
            try:
                with Image.open(io.BytesIO(data)) as original:
                    if getattr(original, 'n_frames', 1) != 1:
                        raise ValueError('动态图片无法固定成报图像，请提供静态图片')
                    original.load()
                    rgba = ImageOps.exif_transpose(original).convert('RGBA')
                    background = Image.new('RGBA', rgba.size, review.PAPER)
                    image = Image.alpha_composite(background, rgba).convert('RGB')
                    issue_quality.check_image_content(image, fid)
                    aspect = image.width / image.height
                    image = image.resize((64, 64), Image.Resampling.LANCZOS)
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise ValueError(f'图位 {fid} 图片无法解码：{exc}') from exc
            for old_id, old_aspect, old_image in previous:
                if abs(aspect - old_aspect) <= max(aspect, old_aspect) * .01:
                    mean = sum(ImageStat.Stat(ImageChops.difference(image, old_image)).mean) / 3
                    if mean < 2:
                        raise ValueError(f'图位 {old_id} 与 {fid} 使用同一图像内容，请更换其中一张')
            previous.append((fid, aspect, image))


def _fingerprint(stamp: str, evidence: str, files: dict[str, bytes]) -> str:
    obj = {'date': stamp, 'evidence': evidence,
           'files': {name: _hash(data) for name, data in sorted(files.items())}}
    return _hash(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8'))


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.publish-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _editor_files(root: Path, stamp: str, *, selected_only: bool = False) -> list[Path]:
    layout = root / 'desk' / '版式'
    drafts = root / 'desk' / '稿件' / stamp
    if selected_only:
        files = [drafts / (sid + '.md') for sid in sorted(edition.load_evidence(root, stamp))]
    else:
        files = sorted(drafts.rglob('*.md'))
    fit = layout / f'{stamp}.fit.css'
    return [layout / f'{stamp}.json', layout / f'{stamp}.css', *([fit] if fit.is_file() else []), *files]


def _editor_hashes(root: Path, paths: list[Path]) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _hash(p.read_bytes()) for p in paths if p.is_file()}


def prepare(root: Path, stamp: str) -> dict:
    root = Path(root).resolve()
    try:
        stamp = _day(stamp)
        edition.require_current_layout(root, stamp)
        source = root / f'{stamp}.html'
        html = source.read_text(encoding='utf-8')
        evidence = edition.issue_digest(root, stamp)
        edition.check_document(root, stamp, html)
        html, assets = _package(root, stamp, html)
        edition.check_document(root, stamp, html)
        files = {'index.html': html.encode('utf-8'), **assets}
        quality = issue_quality.check_issue(html, edition.load_evidence(root, stamp))
        if quality['copy_artifacts']:
            return {'ok': False, 'cmd': 'prepare', 'date': stamp, 'code': 'copy_artifacts',
                    'error': '候选含未清除的稿件标签或格式标记',
                    'copy_artifacts': quality['copy_artifacts']}
        _check_images(quality, files, root, stamp)
        fingerprint = _fingerprint(stamp, evidence, files)
        base = root / 'desk' / '版面' / stamp
        base.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix='.candidate-', dir=base))
        target = base / '候选'
        backup = base / '.candidate-previous'
        try:
            for name, data in files.items():
                dest = stage / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            manifest = {'date': stamp, 'evidence': evidence, 'fingerprint': fingerprint,
                        'editor_scope': 'selected',
                        'editor_inputs': _editor_hashes(root, _editor_files(root, stamp, selected_only=True)),
                        'files': {name: _hash(data) for name, data in sorted(files.items())}}
            (stage / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
            if backup.exists():
                raise ValueError(f'previous candidate backup requires attention: {backup}')
            if target.exists():
                os.replace(target, backup)
            try:
                os.replace(stage, target)
            except Exception:
                if backup.exists():
                    os.replace(backup, target)
                raise
            if backup.exists():
                shutil.rmtree(backup)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        return {'ok': True, 'cmd': 'prepare', 'date': stamp, 'fingerprint': fingerprint,
                'index': str((target / 'index.html').relative_to(root)).replace('\\', '/'),
                'checks': {'document': True, 'evidence': True, 'resources': len(assets)}}
    except (OSError, ValueError, UnicodeError) as exc:
        return {'ok': False, 'cmd': 'prepare', 'date': stamp, 'error': str(exc)}


def _require_layout(folder: Path, fingerprint: str, page_ids: list[str], *, legacy: bool = False) -> None:
    from review import QUALITY_VERSION

    receipt = json.loads((folder / 'layout.json').read_text(encoding='utf-8'))
    if not isinstance(receipt, dict) or receipt.get('fingerprint') != fingerprint:
        raise ValueError('量尺回执缺失或属于另一份候选')
    result = receipt.get('result')
    if (not isinstance(result, dict) or result.get('ok') is not True
        or result.get('errors') or result.get('warnings')):
        raise ValueError('整期版面量尺未通过')
    if not legacy and result.get('quality_version') != QUALITY_VERSION:
        raise ValueError('量尺回执版本过旧，请重新进行全刊 review')
    scale = result.get('scale')
    measures = result.get('measure')
    if (type(scale) is not int or scale < 1 or result.get('page_width_px') != review.PAGE_W
        or not isinstance(measures, list) or len(measures) != len(page_ids)):
        raise ValueError('量尺回执缺少完整版面或纸宽无效')
    for i, (pid, measure) in enumerate(zip(page_ids, measures, strict=True), 1):
        name = f'{i:02d}_{pid.upper()}.png'
        if not isinstance(measure, dict) or measure.get('id') != pid or measure.get('page') != name:
            raise ValueError(f'{pid.upper()} 的量尺回执与校样顺序不符')
        size = measure.get('px')
        if not isinstance(size, list) or len(size) != 2 or any(type(n) is not int or n <= 0 for n in size):
            raise ValueError(f'{pid.upper()} 的量尺尺寸无效')
        if legacy:
            failure = review.dimension_error(*size, scale)
            if failure:
                raise ValueError(f'{pid.upper()} {failure}')
        else:
            import math
            import prelayout_measure
            if (result.get('paper_height_px') != prelayout_measure.PAPER_HEIGHT
                    or size != [review.PAGE_W * scale, prelayout_measure.PAPER_HEIGHT * scale]):
                raise ValueError(f'{pid.upper()} 校样纸张须为 912×1440px')
            for field in ('natural_height_px', 'last_content_bottom_px'):
                value = measure.get(field)
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError(f'{pid.upper()} 缺少有效自然高度或内容末端量尺')
            if type(measure.get('artificial_height')) is not bool:
                raise ValueError(f'{pid.upper()} 缺少自然排版撑高检查')
            errors = prelayout_measure.paper_errors(measure)
            if errors:
                raise ValueError(f'{pid.upper()} ' + '；'.join(errors))
        data = (folder / name).read_bytes()
        if _hash(data) != measure.get('sha256'):
            raise ValueError(f'{pid.upper()} 校样图片与量尺回执不一致')
        from io import BytesIO
        from PIL import Image
        with Image.open(BytesIO(data)) as image:
            if image.size != tuple(size):
                raise ValueError(f'{pid.upper()} 校样图片实际尺寸与量尺回执不一致')


def _require_final_review(path: Path | None, fingerprint: str, page_ids: list[str], figure_ids: set[str]) -> None:
    if path is None:
        raise ValueError('缺少主编终审记录，请提供 --final-review')
    record = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(record, dict) or record.get('fingerprint') != fingerprint:
        raise ValueError('主编终审记录与当前候选指纹不一致')
    _validate_final_record(record, fingerprint, page_ids, figure_ids)


def _validate_final_record(record: dict, fingerprint: str, page_ids: list[str], figure_ids: set[str]) -> None:
    if not isinstance(record, dict) or record.get('fingerprint') != fingerprint:
        raise ValueError('终审记录与当前候选指纹不一致')
    reviewer = record.get('reviewer')
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError('主编终审记录缺少验收人')
    editorial = record.get('editorial')
    if not isinstance(editorial, dict) or any(editorial.get(key) is not True
            for key in ('facts', 'prose', 'image_rights')):
        raise ValueError('主编尚未确认事实、文体或图源')
    images = record.get('images')
    if not isinstance(images, dict) or images.keys() != figure_ids:
        raise ValueError('须提交实际见报配图逐张验收结果')
    for fid, image in images.items():
        if (not isinstance(image, dict) or not isinstance(image.get('reviewer'), str)
            or not image['reviewer'].strip()
            or any(image.get(key) is not True for key in ('provenance', 'matches_article', 'print'))):
            raise ValueError(f'配图 {fid} 的来源、稿件对应或成报效果未通过')
    desktop = record.get('desktop')
    if not isinstance(desktop, dict) or desktop.keys() != set(page_ids):
        raise ValueError('主编须逐版填写桌面校样结果')
    for pid in page_ids:
        checked = desktop[pid]
        if not isinstance(checked, dict) or any(checked.get(key) is not True
                for key in ('reading_order', 'captions', 'no_clipping')):
            raise ValueError(f'{pid.upper()} 的阅读顺序、图注或裁切核对未通过')
        gap, width = checked.get('column_bottom_gap_px'), checked.get('column_width_px')
        if (type(gap) not in {int, float} or type(width) not in {int, float}
            or not 0 < width < review.PAGE_W or not 0 <= gap <= width):
            raise ValueError(f'{pid.upper()} 的栏末行高差应在一栏宽以内')


def _reviewed_candidate(root: Path, stamp: str, *, check_inputs: bool = False, legacy: bool = False) -> tuple[str, dict[str, bytes], list[str], set[str]]:
    edition.require_current_layout(root, stamp)
    folder = root / 'desk' / '版面' / stamp / '候选'
    if not folder.resolve().is_relative_to(root):
        raise ValueError('candidate directory escapes project root')
    manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or manifest.get('date') != stamp or not isinstance(manifest.get('files'), dict):
        raise ValueError('candidate manifest date or files invalid')
    evidence = edition.issue_digest(root, stamp)
    if evidence != manifest.get('evidence'):
        raise ValueError('evidence changed; prepare and review a new candidate')
    files = {}
    for name, digest in manifest['files'].items():
        path = (folder / name).resolve()
        if not path.is_relative_to(folder.resolve()) or not path.is_file():
            raise ValueError(f'missing or unsafe candidate file: {name}')
        data = path.read_bytes()
        if _hash(data) != digest:
            raise ValueError(f'candidate file changed: {name}')
        files[name] = data
    if 'index.html' not in files or any(name != 'index.html' and not name.startswith(f'assets/{stamp}/') for name in files):
        raise ValueError('candidate package contains invalid paths')
    fingerprint = _fingerprint(stamp, evidence, files)
    if fingerprint != manifest.get('fingerprint'):
        raise ValueError('candidate fingerprint does not match manifest')
    if check_inputs:
        paths = _editor_files(root, stamp, selected_only=manifest.get('editor_scope') == 'selected')
        if 'editor_inputs' in manifest:
            if manifest['editor_inputs'] != _editor_hashes(root, paths):
                raise ValueError('稿件或版式已修改，需要重新拼版')
        else:
            # Older candidates have no input hashes. Their proof time is the last known review.
            reviewed_at = (folder.parent / 'layout.json').stat().st_mtime_ns
            if any(p.is_file() and p.stat().st_mtime_ns > reviewed_at for p in paths):
                raise ValueError('校样之后有编辑改动，需要重新拼版')
        html, assets = _package(root, stamp, (root / f'{stamp}.html').read_text(encoding='utf-8'))
        if {'index.html': html.encode('utf-8'), **assets} != files:
            raise ValueError('成报、图片或样式已修改，需要重新打包校样')
    document = files['index.html'].decode('utf-8')
    edition.check_document(root, stamp, document)
    quality = issue_quality.check_issue(document, edition.load_evidence(root, stamp), legacy=legacy)
    if not quality['ok']:
        raise ValueError('成报硬指标未通过：' + '；'.join(quality['errors']))
    if not legacy:
        _check_images(quality, files, root, stamp)
    pages = [page['id'] for page in quality['pages']]
    figures = {figure['id'].strip() for page in quality['pages'] for figure in page['figures']}
    _require_layout(folder.parent, fingerprint, pages, legacy=legacy)
    return fingerprint, files, pages, figures


def receipt_context(root: Path, stamp: str) -> tuple[str, set[str], list[str], set[str]]:
    """Bind work-station receipts to the checked candidate and its actual IDs."""
    root = Path(root).resolve()
    stamp = _day(stamp)
    fingerprint, files, pages, figures = _reviewed_candidate(root, stamp, check_inputs=True)
    quality = issue_quality.check_issue(files['index.html'].decode('utf-8'), edition.load_evidence(root, stamp))
    stories = {story['id'].strip() for page in quality['pages'] for story in page['stories']}
    return fingerprint, stories, pages, figures


def receipt_details(root: Path, stamp: str) -> dict:
    """Describe the exact objects the work stations must inspect and sign."""
    root = Path(root).resolve()
    stamp = _day(stamp)
    fingerprint, files, _, _ = _reviewed_candidate(root, stamp, check_inputs=True)
    evidence = edition.load_evidence(root, stamp)
    quality = issue_quality.check_issue(files['index.html'].decode('utf-8'), evidence)
    stories, figures, pages = {}, {}, {}
    layout = json.loads((root / 'desk' / '版面' / stamp / 'layout.json').read_text(encoding='utf-8'))['result']
    measures = {item['id']: item for item in layout['measure']}
    for page in quality['pages']:
        pid = page['id']
        anchors = [story.get('anchor', '') for story in page['stories'] if len(story.get('anchor', '')) >= 6]
        if not anchors:
            raise ValueError(f'{pid} 缺少可核对的正文片段')
        measure = measures[pid]
        pages[pid] = {'anchors': anchors, 'proof': (Path('desk') / '版面' / stamp / measure['page']).as_posix(),
                      'proof_sha256': measure['sha256'], 'columns': measure.get('columns', [])}
        for story in page['stories']:
            sid = story['id']
            path = root / 'desk' / '稿件' / stamp / (sid + '.md')
            if not path.resolve().is_relative_to(root) or not path.is_file() or not path.read_text(encoding='utf-8-sig').strip():
                raise ValueError(f'稿件 {sid} 尚未落盘；请写入 desk/稿件/{stamp}/{sid}.md 并重新拼版')
            import copywrite
            meta, body = copywrite.parse_front(path.read_text(encoding='utf-8-sig'))
            import catalog
            reader_body, _ = catalog.edit_reader_text(body)
            if (meta.get('id') != sid or meta.get('evidence_digest') != edition.story_digest(evidence[sid])
                or _hash(re.sub(r'\s+', '', reader_body).encode('utf-8')) != story['body_sha256']):
                raise ValueError(f'稿件 {sid} 与当前证据或成报正文不一致，请重新拼版并 review')
            refs = [{'url': next(src['url'] for src in evidence[sid]['sources'] if src['id'] == ref['source']),
                     'locator': ref['locator']} for fact in evidence[sid]['facts'] for ref in fact['refs']]
            stories[sid] = {'page': pid, 'anchor': story['anchor'], 'draft': path.relative_to(root).as_posix(),
                            'draft_sha256': _hash(path.read_bytes()), 'sources': refs}
        for fig in page['figures']:
            image = fig['images'][0]
            figures[fig['id'].strip()] = {'page': pid, 'story_id': fig['story_id'], 'kind': fig['kind'],
                'image_src': image['src'], 'image_sha256': _hash(_image_bytes(image['src'], files)),
                'source_url': fig['source'], 'origin': fig['origin'],
                'caption_anchor': re.sub(r'\s+', ' ', fig['caption']).strip()[:12]}
            if len(figures[fig['id'].strip()]['caption_anchor']) < 6:
                raise ValueError(f"图位 {fig['id']} 的图注过短，请补充可核对的内容")
    return {'date': stamp, 'fingerprint': fingerprint, 'pages': pages, 'stories': stories, 'figures': figures}


def _detail(value: object, label: str) -> str:
    if not isinstance(value, str) or len(value.strip()) < 12:
        raise ValueError(f'{label}须至少 12 字，写明具体检查对象和观察结果')
    value = value.strip()
    if re.search(r'占位|待填|待核|无法核|不清楚', value, re.I):
        raise ValueError(f'{label}含待核或否定内容，不能标为通过')
    return value


def _https(value: object) -> bool:
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == 'https' and bool(url.hostname and url.path.strip('/')) and not url.username
    except ValueError:
        return False


def _distinct(texts: list[tuple[str, str]], identifiers: set[str], label: str) -> None:
    seen = {}
    for key, value in texts:
        normalized = value.casefold()
        for ident in sorted(identifiers, key=len, reverse=True):
            normalized = re.sub(re.escape(ident.casefold()), '', normalized)
        normalized = re.sub(r'[\W_]+', '', normalized)
        if len(normalized) < 8:
            raise ValueError(f'{label} {key} 缺少除对象片段外的具体检查结果')
        if normalized in seen:
            raise ValueError(f'{label} {seen[normalized]} 与 {key} 使用相同套话，请填写各自检查结果')
        seen[normalized] = key


def validate_receipt(record: object, stamp: str, fingerprint: str, kind: str, expected: set[str],
                     *, root: Path, require_pass: bool = False) -> None:
    if not isinstance(record, dict) or record.get('date') != stamp:
        raise ValueError(f'{kind}回执日期不符')
    if record.get('fingerprint') != fingerprint:
        raise ValueError(f'{kind}回执指纹与当前候选不符')
    items = record.get('items')
    if not isinstance(items, dict):
        raise ValueError(f'{kind}回执缺少逐项结果')
    missing, extra = expected - items.keys(), items.keys() - expected
    if missing or extra:
        raise ValueError(f'{kind}回执 ID 不符：缺少 {sorted(missing)}；多出 {sorted(extra)}')
    context = receipt_details(root, stamp)
    if context['fingerprint'] != fingerprint:
        raise ValueError('候选已改变，请重新检查')
    details = context['stories' if kind == '核稿' else 'figures']
    signed_anchors = {}
    if kind == '核稿':
        projected = any(isinstance(item, dict) and 'preflight_evidence_digest' in item for item in items.values())
        if projected:
            # The client marker is only a discriminator, never evidence.  Read
            # the signed local preflight and recheck the current article itself.
            import copy_review
            signed_anchors = copy_review.verify_projection(root, stamp, context, items)
        else:
            # Historical, non-projected receipts retain their existing checks.
            import source_archive
            coverage = source_archive.evidence_report(root, stamp)
            unresolved = []
            for row in coverage["stories"]:
                vote = items.get(row["id"])
                if row["status"] == "missing" and isinstance(vote, dict) and vote.get("status") == "通过":
                    numbers = [str(fact["number"]) for fact in row["facts"] if fact["status"] == "missing"]
                    unresolved.append(f"{row['id']}（事实 {', '.join(numbers)}）")
            if unresolved:
                raise ValueError("核稿与已核实的原件缺口冲突：" + "、".join(unresolved)
                                 + "。取材工位按 source_status(date,id) 定向重取原件、补证或换题，再复验。")
    observations = []
    for item_id, item in items.items():
        if not isinstance(item, dict) or item.get('status') not in {'通过', '硬伤', '待核'}:
            raise ValueError(f'{kind} {item_id} 状态无效')
        if item['status'] != '通过':
            if not isinstance(item.get('basis'), str) or not item['basis'].strip():
                raise ValueError(f'{kind} {item_id} 请说明待核事项及下一步')
            if require_pass:
                raise ValueError(f"{kind} {item_id} {item['status']}：{item['basis']}")
            continue
        observation = _detail(item.get('basis'), f'{kind} {item_id} 依据')
        observations.append((item_id, observation))
        actual = details[item_id]
        anchor = actual['anchor' if kind == '核稿' else 'caption_anchor']
        if anchor not in observation and not (item_id in signed_anchors and signed_anchors[item_id] in observation):
            raise ValueError(f'{kind} {item_id} 依据须引用实际正文或图注片段并说明检查结果')
        fields = ('page', 'draft_sha256') if kind == '核稿' else ('page', 'story_id', 'image_sha256')
        for key in fields:
            if item.get(key) != actual[key]:
                raise ValueError(f'{kind} {item_id} 的 {key} 与当前候选不符；查看当前对象后重填')
        if kind == '核稿':
            if {'url': item.get('source_url'), 'locator': item.get('source_locator')} not in actual['sources']:
                raise ValueError(f'核稿 {item_id} 的原件和定位不在该稿证据表；打开原件并填写对应位置')
        elif actual['kind'].startswith('official-'):
            if item.get('source_url') != actual['source_url'] or not _https(item.get('rights_url')):
                raise ValueError(f'核图 {item_id} 须填写实际来源及可定位的 HTTPS 使用条件链接')
            rights = _detail(item.get('rights_basis'), f'核图 {item_id} 使用依据')
            if (issue_quality.DENIED_RIGHTS.search(rights) or issue_quality.DENIED_RIGHTS.search(actual['origin'])
                or not re.search(r'允许|授权|许可|可使用|可转载|可复制|获准|公有领域|public domain|creative commons|\bcc[ -]by\b', rights, re.I)):
                raise ValueError(f'核图 {item_id} 须写明允许本刊使用的具体条款；无法确认则标待核')
    anchors = {item['anchor' if kind == '核稿' else 'caption_anchor'] for item in details.values()}
    _distinct(observations, expected | anchors | set(signed_anchors.values()), kind)


def _require_station_receipts(root: Path, stamp: str, fingerprint: str, stories: set[str],
                              pages: list[str], figures: set[str]) -> None:
    folder = root / 'desk' / '版面' / stamp
    for kind, expected in (('核稿', stories), ('核图', figures)):
        path = folder / f'{kind}.json'
        if not path.is_file():
            raise ValueError(f'缺少{kind}回执：{path.relative_to(root).as_posix()}')
        record = json.loads(path.read_text(encoding='utf-8-sig'))
        validate_receipt(record, stamp, fingerprint, kind, expected, root=root, require_pass=True)


def validate_automatic_final(root: Path, stamp: str, record: object) -> str:
    fingerprint, stories, pages, figures = receipt_context(root, stamp)
    folder = root / 'desk' / '版面' / stamp
    for kind, expected in (('核稿', stories), ('核图', figures)):
        receipt = json.loads((folder / f'{kind}.json').read_text(encoding='utf-8-sig'))
        validate_receipt(receipt, stamp, fingerprint, kind, expected, root=root, require_pass=True)
    _validate_final_record(record, fingerprint, pages, figures)
    measures = json.loads((folder / 'layout.json').read_text(encoding='utf-8'))['result']['measure']
    _detail(record.get('basis'), '终审依据')
    desktop = [(pid, _detail(record['desktop'][pid].get('basis'), f'{pid.upper()} 桌面依据')) for pid in pages]
    image_notes = [(fid, _detail(record['images'][fid].get('basis'), f'配图 {fid} 依据')) for fid in figures]
    # A generic sentence repeated with only an ID changed is not an observation.
    details = receipt_details(root, stamp)
    ids = set(pages) | figures | {a for page in details['pages'].values() for a in page['anchors']} | {fig['caption_anchor'] for fig in details['figures'].values()}
    for pid, note in desktop:
        if not any(anchor in note for anchor in details['pages'][pid]['anchors']):
            raise ValueError(f'{pid.upper()} 终审依据须引用本版正文片段，再说明检查结果')
    for fid, note in image_notes:
        if details['figures'][fid]['caption_anchor'] not in note:
            raise ValueError(f'配图 {fid} 终审依据须引用实际图注片段，再说明图文和校样检查结果')
    for measure in measures:
        columns = measure.get('columns')
        if not isinstance(columns, list):
            raise ValueError(f"{measure['id']}: 缺少栏末量尺结果，请重新 review")
        if columns:
            try:
                worst = max(columns, key=lambda row: row['column_bottom_gap_px'])
                checked = record['desktop'][measure['id']]
                if (abs(checked['column_bottom_gap_px'] - worst['column_bottom_gap_px']) > .1
                    or abs(checked['column_width_px'] - worst['column_width_px']) > .1):
                    raise ValueError(f"{measure['id']}: 栏末高差或栏宽与量尺不符")
            except (KeyError, TypeError) as exc:
                raise ValueError(f"{measure['id']}: 栏末量尺无效，请重新 review") from exc
    _distinct(desktop, ids, '桌面终审')
    _distinct(image_notes, ids, '配图终审')
    return fingerprint


def _confirm_published(stamp: str, files: dict[str, bytes]) -> None:
    # Only the actual public archive and every asset can establish prior publication.
    from delivery import SITE
    from urllib.request import Request, urlopen
    for name, data in files.items():
        published = stamp + '.html' if name == 'index.html' else name
        request = Request(SITE + published, headers={'Cache-Control': 'no-cache', 'User-Agent': 'MondayTimes-Review'})
        with urlopen(request, timeout=10) as response:
            if response.read(len(data) + 1) != data:
                raise ValueError(f'线上归档或资源不同：{published}')


def final_status(root: Path, stamp: str) -> dict:
    root = Path(root).resolve()
    try:
        stamp = _day(stamp)
        final_path = root / 'desk' / '版面' / stamp / '终审.json'
        record = json.loads(final_path.read_text(encoding='utf-8-sig'))
        legacy_published = False
        try:
            fingerprint = validate_automatic_final(root, stamp, record)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as auto_error:
            try:
                fingerprint, files, pages, figures = _reviewed_candidate(root, stamp, check_inputs=True, legacy=True)
                _validate_final_record(record, fingerprint, pages, figures)
                _confirm_published(stamp, files)
                legacy_published = True
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ValueError(f'自动终审未通过：{auto_error}；无法确认线上已发布字节：{exc}') from exc
        return {'ok': True, 'date': stamp, 'fingerprint': fingerprint, 'legacy_published': legacy_published,
                'index': f'desk/版面/{stamp}/候选/index.html'}
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError, TypeError, KeyError) as exc:
        return {'ok': False, 'date': stamp, 'error': str(exc)}


def reviewed_status(root: Path, stamp: str) -> dict:
    """Inspect the current reviewed candidate without modifying the project."""
    root = Path(root).resolve()
    try:
        stamp = _day(stamp)
        fingerprint, stories, pages, figures = receipt_context(root, stamp)
        _require_station_receipts(root, stamp, fingerprint, stories, pages, figures)
        return {'ok': True, 'date': stamp, 'fingerprint': fingerprint,
                'index': f'desk/版面/{stamp}/候选/index.html'}
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
        return {'ok': False, 'date': stamp, 'error': str(exc)}


def run(root: Path, stamp: str, approval: str = '', final_review: Path | None = None) -> dict:
    root = Path(root).resolve()
    try:
        stamp = _day(stamp)
        fingerprint, files, pages, figures = _reviewed_candidate(root, stamp, check_inputs=True)
        if approval != fingerprint:
            raise ValueError('approval does not match current candidate fingerprint')
        if final_review is None:
            raise ValueError('缺少同一候选的终审记录，请提供 --final-review')
        record = json.loads(final_review.read_text(encoding='utf-8-sig'))
        validate_automatic_final(root, stamp, record)
        site = (root / 'docs').resolve()
        if not site.is_relative_to(root):
            raise ValueError('docs directory escapes project root')
        for name in files:
            if not (site / name).resolve().is_relative_to(site):
                raise ValueError(f'unsafe release path: {name}')
        if not (site / f'{stamp}.html').resolve().is_relative_to(site):
            raise ValueError('unsafe archive path')
        for name, data in files.items():
            if name != 'index.html':
                _atomic_write(site / name, data)
        _atomic_write(site / f'{stamp}.html', files['index.html'])
        _atomic_write(site / 'index.html', files['index.html'])
        return {'ok': True, 'cmd': 'publish', 'date': stamp, 'fingerprint': fingerprint,
                'index': 'docs/index.html', 'archive': f'docs/{stamp}.html', 'resources': len(files) - 1}
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
        return {'ok': False, 'cmd': 'publish', 'date': stamp, 'error': str(exc)}
