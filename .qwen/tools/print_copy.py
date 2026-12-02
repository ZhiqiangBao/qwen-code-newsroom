"""Immutable, preflight-bound printing data for one newspaper story."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path

import catalog
import copywrite
import edition


class PrintCopyError(ValueError):
    pass


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _path(root: Path, stamp: str, sid: str) -> Path:
    edition.issue_date(stamp)
    if not isinstance(sid, str) or not edition.ID.fullmatch(sid):
        raise PrintCopyError('稿件 ID 无效')
    folder = (root / 'desk' / '稿件' / stamp / '.print').resolve()
    if not folder.is_relative_to(root):
        raise PrintCopyError('结构化稿目录超出项目')
    return folder / (sid + '.json')


def _clean(text: str, field: str) -> tuple[str, list]:
    result, edits = catalog.edit_reader_text(text)
    remaining = catalog.reader_copy_artifacts(result)
    if remaining:
        raise PrintCopyError(f'{field} 含不能确定性处理的内部标签或语法，请自动核稿工位核对')
    return result, edits


def _build(root: Path, stamp: str, sid: str, story: dict) -> dict:
    import copy_review
    target = _path(root, stamp, sid)
    if not isinstance(story, dict) or story.get('id') != sid:
        raise PrintCopyError('稿件证据不匹配')
    draft_path = (root / 'desk' / '稿件' / stamp / (sid + '.md')).resolve()
    if not draft_path.is_relative_to(root) or not draft_path.is_file():
        raise PrintCopyError('当前已落盘稿件不存在')
    raw = draft_path.read_bytes()
    meta, body = copywrite.parse_front(raw.decode('utf-8-sig'))
    digest = edition.story_digest(story)
    if (meta.get('id') != sid or meta.get('kind') != story.get('kind')
            or meta.get('line') != story.get('line') or meta.get('evidence_digest') != digest):
        raise PrintCopyError('稿件与当前证据、栏目或体裁不一致')
    body, body_edits = _clean(body, '正文')
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n', body) if part.strip()]
    if not paragraphs:
        raise PrintCopyError('净正文为空')
    fields = {key: _clean(str(meta.get(key) or ''), key)[0] for key in ('kicker', 'hed', 'deck', 'by')}
    if not fields['hed'].strip():
        raise PrintCopyError('净标题为空')
    entry = {'path': draft_path.relative_to(root).as_posix()}
    current = copy_review._detail(root, stamp, sid, {sid: story}, {sid: entry})
    if current.get('status') != 'ready':
        raise PrintCopyError('缺少当前稿件与证据版本的真实通过预审；请自动核稿工位核对')
    receipt_path = copy_review._record_path(root, stamp, sid)
    receipt_bytes = receipt_path.read_bytes()
    record = json.loads(receipt_bytes.decode('utf-8-sig'))
    try:
        copy_review.validate(record, stamp, current, allow_legacy_anchor=True)
    except ValueError as exc:
        raise PrintCopyError(f'逐稿预审无效：{exc}') from exc
    clean_text = '\n\n'.join(paragraphs)
    metrics = {'body_chars': catalog.count_chars(clean_text), 'paragraph_count': len(paragraphs)}
    result = {'version': 1, 'date': stamp, 'id': sid, 'draft_sha256': current['draft_sha256'],
              'evidence_digest': digest, 'receipt_sha256': hashlib.sha256(receipt_bytes).hexdigest(),
              'meta': {'id': sid, 'kind': story['kind'], 'line': story['line'], **fields, **metrics},
              'paragraphs': paragraphs, 'sources': story['sources'],
              'copy_edits': [{'line': edit['line'], 'code': edit['code']} for edit in body_edits]}
    if 'table' in story:
        result['table'] = story['table']
    result['fingerprint'] = _digest(result)
    return result


def _atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.print-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _atomic_create(path: Path, content: bytes) -> None:
    """Publish a missing package without replacing a concurrent writer's file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.print-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        try:
            # Windows rename is atomic and refuses an existing destination;
            # hard links are used on POSIX for the same no-replace guarantee.
            if os.name == 'nt':
                os.rename(name, path)
            else:
                os.link(name, path)
        except FileExistsError:
            pass
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _intact(package) -> bool:
    if not isinstance(package, dict):
        return False
    core = dict(package)
    fingerprint = core.pop('fingerprint', None)
    return isinstance(fingerprint, str) and _digest(core) == fingerprint


_METRIC_FIELDS = frozenset({'body_chars', 'paragraph_count'})


def _legacy_package(current: dict) -> dict:
    """Derive the exact pre-metrics V1 package; no other difference is accepted."""
    old = {**current, 'meta': {key: value for key, value in current['meta'].items() if key not in _METRIC_FIELDS}}
    old.pop('fingerprint', None)
    old['fingerprint'] = _digest(old)
    return old


def _upgrade_legacy(root: Path, stamp: str, sid: str, story: dict, path: Path, current: dict) -> dict:
    # Serialize with editorial changes and repeat both input and old-file checks.
    with edition.assignment_lock(root, stamp):
        updated = _build(root, stamp, sid, story)
        if updated != current:
            raise PrintCopyError('升级期间稿件或预审已变化，请重试')
        try:
            found = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            raise PrintCopyError('结构化稿无法读取，拒绝升级') from exc
        if found == current:
            return found  # A concurrent upgrade already completed.
        if not _intact(found) or found != _legacy_package(current):
            raise PrintCopyError('结构化稿与当前稿件、预审或证据不一致，禁止排版')
        _atomic(path, _canonical(current) + b'\n')
        return current


def write(root, stamp: str, sid: str, story: dict) -> dict:
    """Create or refresh one package after its current review has passed."""
    root = Path(root).resolve()
    path = _path(root, stamp, sid)
    package = _build(root, stamp, sid, story)
    content = (_canonical(package) + b'\n')
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            raise PrintCopyError('结构化稿无法读取，拒绝覆盖') from exc
        if not _intact(existing) or not isinstance(existing.get('meta'), dict):
            raise PrintCopyError('结构化稿校验失败，拒绝覆盖')
        if existing.get('version') == 1 and not _METRIC_FIELDS.issubset(existing.get('meta', {})):
            if existing == _legacy_package(package):
                return {**_upgrade_legacy(root, stamp, sid, story, path, package),
                        'figures': [], 'figure_fingerprint': _digest([])}
            raise PrintCopyError('旧结构化稿不匹配当前稿件或预审，拒绝覆盖')
        bindings = ('draft_sha256', 'evidence_digest', 'receipt_sha256')
        if all(existing.get(key) == package[key] for key in bindings) and existing != package:
            raise PrintCopyError('结构化稿被修改，拒绝覆盖')
    if not path.is_file() or path.read_bytes() != content:
        # Check inputs again before the atomic replacement; stale packages are
        # independently rejected on every read even if a writer races us.
        if _build(root, stamp, sid, story) != package:
            raise PrintCopyError('打包期间稿件或预审已变化，请重试')
        _atomic(path, content)
    return {**package, 'figures': [], 'figure_fingerprint': _digest([])}


def _figures(root: Path, sid: str, figures: list | None) -> list:
    from PIL import Image, ImageOps
    import issue_quality
    if figures is None:
        return []
    if not isinstance(figures, list):
        raise PrintCopyError('图位须为数组')
    result, used = [], set()
    for figure in figures:
        if not isinstance(figure, dict):
            raise PrintCopyError('图位格式无效')
        fig = dict(figure)
        fid = str(fig.get('id') or '')
        if not edition.ID.fullmatch(fid) or fid in used or (fig.get('article') or fig.get('article_id')) != sid:
            raise PrintCopyError('图位 ID 无效、重复或未绑定本稿')
        used.add(fid)
        if fig.get('class', 'wrap') not in {'wrap', 'poster', 'wide'}:
            raise PrintCopyError(f'图位 {fid} 类型无效')
        src = str(fig.get('src') or '').strip().replace('\\', '/')
        path = (root / src).resolve()
        img_root = (root / 'img').resolve()
        if not src or not img_root.is_relative_to(root) or not path.is_relative_to(img_root) or not path.is_file():
            raise PrintCopyError(f'图位 {fid} 的本地图片不存在或路径无效')
        data = path.read_bytes()
        try:
            with Image.open(io.BytesIO(data)) as original:
                if getattr(original, 'n_frames', 1) != 1:
                    raise ValueError('动态图不可用')
                original.load()
                image = ImageOps.exif_transpose(original).convert('RGBA')
                width, height = image.size
                bg = Image.new('RGBA', image.size, '#f4f1ea')
                issue_quality.check_image_content(Image.alpha_composite(bg, image).convert('RGB'), fid)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise PrintCopyError(f'图位 {fid} 图片无法使用：{exc}') from exc
        for key, actual in (('width_px', width), ('height_px', height)):
            if key in fig and (type(fig[key]) is not int or fig[key] != actual):
                raise PrintCopyError(f'图位 {fid} 的声明尺寸与图片不一致')
        for key in ('cap', 'alt'):
            fig[key] = _clean(str(fig.get(key) or ''), f'图位 {fid} {key}')[0]
            if not fig[key].strip():
                raise PrintCopyError(f'图位 {fid} 缺少图注或替代文字')
        fig.update(src=src, width_px=width, height_px=height, sha256=hashlib.sha256(data).hexdigest(),
                   review_status='待核图')
        result.append(fig)
    return result


def read(root, stamp: str, sid: str, story: dict, figures: list | None = None) -> dict:
    """Validate one printing package; migrate a missing, already reviewed draft."""
    root = Path(root).resolve()
    path = _path(root, stamp, sid)
    current = _build(root, stamp, sid, story)
    if not path.exists():
        _atomic_create(path, _canonical(current) + b'\n')
    try:
        package = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise PrintCopyError('结构化稿无法读取，请核对文件') from exc
    if package != current:
        if _intact(package) and package == _legacy_package(current):
            package = _upgrade_legacy(root, stamp, sid, story, path, current)
        else:
            raise PrintCopyError('结构化稿与当前稿件、预审或证据不一致，禁止排版')
    bound = _figures(root, sid, figures)
    return {**package, 'figures': bound, 'figure_fingerprint': _digest(bound)}
