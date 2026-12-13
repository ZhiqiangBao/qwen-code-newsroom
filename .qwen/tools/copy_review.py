"""Per-story copy review, reusable only for unchanged evidence and draft."""
from __future__ import annotations
import hashlib
import json
import re
from pathlib import Path

import copywrite
import edition
import catalog


def _record_path(root: Path, stamp: str, sid: str) -> Path:
    if not isinstance(sid, str) or not edition.ID.fullmatch(sid):
        raise ValueError('稿件 ID 无效')
    folder = (root / 'desk' / '校对' / stamp / '稿件预审').resolve()
    if not folder.is_relative_to(root.resolve()):
        raise ValueError('预审目录超出项目')
    return folder / (sid + '.json')


def _accepted_path(root, stamp, sid):
    return _record_path(root, stamp, sid).parent.parent / "已采用" / (sid + ".json")


def adopted(root, stamp, sid):
    """Acceptance ends author returns. It never certifies subsequent edits for print."""
    for path in (_accepted_path(root, stamp, sid), _record_path(root, stamp, sid)):
        if not path.is_file():
            continue
        record = json.loads(path.read_text("utf-8-sig"))
        if (record.get("id") == sid and record.get("date") == stamp
                and record.get("status") == "通过"):
            return record
    return None


def _resolved_production_only(record: dict, edits: list[dict]) -> bool:
    """Recognize a narrowly described *remaining* production-only defect."""
    if record.get('reader_sha256') or record.get('status') not in {'硬伤', '待核'}:
        return False
    basis = record.get('basis')
    if not isinstance(basis, str):
        return False
    match = re.search(r'(?:剩余硬伤|剩余问题|剩余缺陷)\s*[:：](.*?)(?=下一步\s*[:：])', basis, re.S)
    if not match:
        return False
    remaining = match.group(1)
    removed = [str(edit.get('before') or '') for edit in edits]
    for quote in re.findall(r'『([^』]*)』', remaining):
        reference = quote.strip()
        if (reference not in removed and not any(reference and reference in item for item in removed)
                and not (reference.startswith('正文 ') and 'anchor' in remaining.lower())):
            return False
    plain = re.sub(r'『[^』]*』|《[^》]*》', '', remaining)
    if re.search(r'事实|数字|数据|日期|时间|引语|人物|错|不符|不实|不准确|缺少|缺失|无依据|未经证实|捏造|矛盾|误导|侵权|出处不明|推断|失真|夸大|虚假|证据|争议|归因', plain):
        return False
    kinds = {edit.get('code') for edit in edits}
    needs_label = '标签' in remaining
    needs_attribution = '重复' in remaining
    needs_markup = bool(re.search(r'(?i)markdown|粗体|反引号', remaining))
    label = 'body_label' in kinds and '正文' in remaining and needs_label
    attribution = ('repeated_attribution' in kinds and needs_attribution
                   and any(word in remaining for word in ('署名', '归属', '来源', '（据')))
    markup = 'raw_markdown' in kinds and needs_markup
    if (needs_label and not label) or (needs_attribution and not attribution) or (needs_markup and not markup):
        return False
    return bool(label or attribution or markup) and all(code in {'body_label', 'raw_markdown', 'repeated_attribution'} for code in kinds)


def _detail(root: Path, stamp: str, sid: str, stories: dict, packed: dict) -> dict:
    if sid not in stories:
        raise ValueError('该稿不在当前入选阵容')
    story = stories[sid]
    entry = packed.get(sid)
    if not entry:
        return {'id': sid, 'status': 'pending', 'reason': '缺少与当前证据匹配的成稿'}
    path = root / entry['path']
    data = path.read_bytes()
    meta, body = copywrite.parse_front(data.decode('utf-8-sig'))
    legacy_anchor = re.sub(r'\s+', ' ', body).strip()[:12]
    clean_body, body_edits = catalog.edit_reader_text(body)
    anchor = re.sub(r'\s+', ' ', clean_body).strip()[:12]
    if len(anchor) < 6:
        return {'id': sid, 'status': 'pending', 'reason': '正文缺少可核对的片段'}
    sources = {source['id']: source for source in story['sources']}
    refs = [{'url': sources[ref['source']]['url'], 'locator': ref['locator']}
            for fact in story['facts'] for ref in fact['refs']]
    reader_meta = {field: catalog.edit_reader_text(str(meta.get(field) or ''))[0]
                   for field in ('kicker', 'hed', 'deck', 'by')}
    reader_payload = json.dumps({'text': clean_body.strip(), 'meta': reader_meta}, ensure_ascii=False,
                                sort_keys=True, separators=(',', ':')).encode('utf-8')
    current = {'id': sid, 'draft': entry['path'], 'draft_sha256': hashlib.sha256(data).hexdigest(),
               'reader_sha256': hashlib.sha256(reader_payload).hexdigest(),
               'evidence_digest': edition.story_digest(story), 'anchor': anchor, 'sources': refs}
    if body_edits and legacy_anchor != anchor:
        # The old anchor is reusable only if it contains a meaningful part of
        # the same cleaned text, not merely a removed workflow label.
        fragment = re.sub(r'^(?:\*\*|__)?\s*(?:正文开始|正文结束|正文|全文)\s*(?:\*\*|__)?\s*[:：]?\s*', '', legacy_anchor)
        fragment, _ = catalog.edit_reader_text(fragment)
        fragment = re.sub(r'\s+', ' ', fragment).strip()
        if len(fragment) >= 6 and anchor.startswith(fragment):
            current['legacy_anchor'] = legacy_anchor
    artifacts = catalog.reader_copy_artifacts(clean_body)
    for field in ('kicker', 'hed', 'deck', 'by'):
        clean_field, _ = catalog.edit_reader_text(str(meta.get(field) or ''))
        artifacts.extend({**item, 'field': field} for item in catalog.reader_copy_artifacts(clean_field))
    if artifacts:
        current.update(status='pending', reason='稿件含需判断的制作字段，请交编辑核对', reader_artifacts=artifacts)
        return current
    path = _record_path(root, stamp, sid)
    try:
        record = json.loads(path.read_text(encoding='utf-8-sig'))
        validate(record, stamp, current, allow_legacy_anchor=True)
        current['status'] = 'ready' if record['status'] == '通过' else 'pending'
        current['review_status'] = record['status']
        current['receipt'] = path.relative_to(root).as_posix()
        if _resolved_production_only(record, body_edits):
            current.update(status='pending', review_status='待复核', previous_review_status=record['status'],
                           reader_recheck_required=True,
                           reason='制作残留已作确定性编辑，须独立核稿工位复核净文；原硬伤记录保留')
        elif record['status'] != '通过':
            current['reason'] = record['basis']
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        current.update(status='pending', reason='缺少当前稿件与证据版本的有效预审回执')
    return current


def inputs(root: Path, stamp: str, sid: str = '', *, include_originals: bool = True) -> dict:
    root = Path(root).resolve()
    stories = edition.load_evidence(root, stamp)
    items = {item['id']: item for item in copywrite._packed_items(root, stamp, stories)}
    if sid and sid not in stories:
        raise ValueError('该稿不在当前入选阵容')
    ids = [sid] if sid else list(stories)
    rows = {key: _detail(root, stamp, key, stories, items) for key in ids}
    if sid and include_originals and rows[sid].get('draft_sha256'):
        data = (root / rows[sid]['draft']).read_bytes()
        if hashlib.sha256(data).hexdigest() != rows[sid]['draft_sha256']:
            raise ValueError('读取净文期间原稿已变化，请重新获取该稿')
        meta, body = copywrite.parse_front(data.decode('utf-8-sig'))
        rows[sid]['reader_text'] = catalog.edit_reader_text(body)[0].strip()
        rows[sid]['reader_meta'] = {field: catalog.edit_reader_text(str(meta.get(field) or ''))[0]
                                    for field in ('kicker', 'hed', 'deck', 'by')}
    eligible = [key for key in ids if sid or rows[key]['status'] != 'ready'] if include_originals else []
    if eligible:
        import source_archive
        keys = {catalog.canonical_url(src["url"]) for key in eligible for src in stories[key]["sources"]}
        originals = source_archive.available_originals(root, stamp, keys=keys)
        for key in eligible:
            story = stories[key]
            sources = {source['id']: source for source in story['sources']}
            references = []
            for number, fact in enumerate(story['facts'], 1):
                for ref in fact['refs']:
                    url = sources[ref['source']]['url']
                    original = originals.get(catalog.canonical_url(url))
                    references.append({'fact_number': number, 'fact': fact['text'], 'url': url,
                                       'locator': ref['locator'], 'excerpt': ref['excerpt'],
                                       'body_path': original['body_path'] if original else None,
                                       'raw_path': original['raw_path'] if original else None,
                                       'availability': '可打开' if original else '原件未留存或校验失败'})
            rows[key]['evidence_refs'] = references
    return {'ok': True, 'date': stamp, 'drafts': rows,
            'pending_ids': [key for key, row in rows.items() if row['status'] != 'ready']}


def validate(record: dict, stamp: str, current: dict, *, allow_legacy_anchor: bool = False) -> None:
    import publish
    if not isinstance(record, dict) or record.get('date') != stamp or record.get('id') != current['id']:
        raise ValueError('预审稿号或日期不符')
    if any(record.get(k) != current.get(k) for k in ('draft_sha256', 'evidence_digest')):
        raise ValueError('稿件或证据已变化，请重新核稿')
    if ((record.get('reader_sha256') is not None or current.get('reader_recheck_required'))
            and record.get('reader_sha256') != current.get('reader_sha256')):
        raise ValueError('净文已变化或缺少净文哈希，请重新核稿')
    if not str(record.get('reviewer') or '').strip():
        raise ValueError('预审缺少实际核稿工位')
    if record.get('status') not in {'通过', '待核', '硬伤'}:
        raise ValueError('预审状态无效')
    if record['status'] == '通过' and current.get('reader_artifacts'):
        raise ValueError('稿件含需判断的制作字段，不能预审通过')
    if record['status'] != '通过':
        if not isinstance(record.get('basis'), str) or len(record['basis'].strip()) < 12:
            raise ValueError('待核或硬伤须说明具体问题和下一步')
        return
    basis = publish._detail(record.get('basis'), '预审依据')
    anchors = [current['anchor']]
    if allow_legacy_anchor and current.get('legacy_anchor'):
        anchors.append(current['legacy_anchor'])
    if not any(anchor in basis for anchor in anchors):
        raise ValueError('预审依据须引用该稿正文锚点')
    publish._distinct([(current['id'], basis)], {current['id'], *anchors}, '稿件预审')
    if {'url': record.get('source_url'), 'locator': record.get('source_locator')} not in current['sources']:
        raise ValueError('预审来源和定位不属于该稿证据')


def save(root: Path, stamp: str, record: dict) -> dict:
    import publish
    root = Path(root).resolve()
    sid = record.get('id') if isinstance(record, dict) else ''
    _record_path(root, stamp, sid)
    with edition.assignment_lock(root, stamp):
        current = inputs(root, stamp, sid, include_originals=False)['drafts'][sid]
        if 'draft_sha256' not in current:
            raise ValueError(current.get('reason') or '稿件不可预审')
        if record.get('reader_sha256') is not None and record.get('reader_sha256') != current.get('reader_sha256'):
            raise ValueError('净文已变化，请重新核稿')
        record = {**record, 'reader_sha256': current['reader_sha256']}
        validate(record, stamp, current)
        target = _record_path(root, stamp, sid)
        accepted = adopted(root, stamp, sid)
        if record["status"] == "通过":
            meta, body = copywrite.parse_front((root / current["draft"]).read_text("utf-8-sig"))
            accepted = {**record, "text": catalog.edit_reader_text(body)[0].strip(),
                        "meta": {k: catalog.edit_reader_text(str(meta.get(k) or ""))[0]
                                 for k in ("kicker", "hed", "deck", "by")}}
        if accepted:
            publish._atomic_write(_accepted_path(root, stamp, sid), json.dumps(accepted, ensure_ascii=False).encode())
        publish._atomic_write(target, (json.dumps(record, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    if record['status'] == '通过':
        import print_copy
        print_copy.write(root, stamp, sid, edition.load_evidence(root, stamp)[sid])
    return {'ok': True, 'date': stamp, 'id': sid, 'status': record['status'], 'path': target.relative_to(root).as_posix()}


class _ArticleProjection(__import__('html.parser', fromlist=['HTMLParser']).HTMLParser):
    """Capture visible article content and links, excluding separately reviewed figures."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.articles = {}
        self.sid = None
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'article':
            self.sid = attrs.get('data-story-id')
            if not self.sid or self.sid in self.articles:
                raise ValueError('成报稿件 ID 缺失或重复')
            self.articles[self.sid] = {'text': [], 'links': []}
        if self.sid and tag == 'figure':
            self.hidden += 1
        if self.sid and not self.hidden and tag == 'a':
            self.articles[self.sid]['links'].append(attrs.get('href') or '')

    def handle_endtag(self, tag):
        if tag == 'figure' and self.hidden:
            self.hidden -= 1
        if tag == 'article':
            self.sid = None

    def handle_data(self, data):
        if self.sid and not self.hidden:
            self.articles[self.sid]['text'].append(data)

    def result(self):
        return {sid: {'text': re.sub(r'\s+', ' ', ''.join(row['text'])).strip(), 'links': row['links']}
                for sid, row in self.articles.items()}


def _article_projection(document: str) -> dict:
    parser = _ArticleProjection()
    parser.feed(document)
    parser.close()
    return parser.result()


def _expected_print_text(root: Path, stamp: str, sid: str, story: dict) -> dict:
    import print_copy
    package = print_copy.read(root, stamp, sid, story)
    return _article_projection(copywrite.render_article(package['meta'], package['paragraphs'], package))[sid]


def verify_projection(root: Path, stamp: str, context: dict, items: dict) -> dict:
    """Recheck every projected vote against the local, current signed preflight."""
    root = Path(root).resolve()
    source = inputs(root, stamp, include_originals=False)
    if source['pending_ids'] or set(source['drafts']) != set(context['stories']) or set(items) != set(source['drafts']):
        raise ValueError('逐稿预审缺失、过期或与成报稿件不一致')
    document = (root / 'desk' / '版面' / stamp / '候选' / 'index.html').read_text(encoding='utf-8')
    projections = _article_projection(document)
    stories = edition.load_evidence(root, stamp)
    signed_anchors = {}
    for sid, current in source['drafts'].items():
        actual = context['stories'][sid]
        local = json.loads(_record_path(root, stamp, sid).read_text(encoding='utf-8-sig'))
        validate(local, stamp, current, allow_legacy_anchor=True)
        if local['status'] != '通过':
            raise ValueError(f'稿件 {sid} 的预审未通过')
        item = items[sid]
        required = {'status': '通过', 'page': actual['page'], 'draft_sha256': current['draft_sha256'],
                    'source_url': local['source_url'], 'source_locator': local['source_locator'],
                    'basis': local['basis'], 'reviewer': local['reviewer'],
                    'preflight_evidence_digest': current['evidence_digest']}
        if not isinstance(item, dict) or any(item.get(key) != value for key, value in required.items()):
            raise ValueError(f'稿件 {sid} 的投影回执与实际预审不一致')
        expected = _expected_print_text(root, stamp, sid, stories[sid])
        if (expected is None or projections.get(sid) != expected or
                actual['draft_sha256'] != current['draft_sha256'] or actual['anchor'] != current['anchor']):
            raise ValueError(f'成报稿件 {sid} 的标题、正文、表格或出处与预审稿不一致')
        signed_anchors[sid] = current.get('legacy_anchor') or current['anchor']
    return signed_anchors


def project(root: Path, stamp: str) -> dict:
    import publish
    root = Path(root).resolve()
    source = inputs(root, stamp, include_originals=False)
    if source['pending_ids']:
        return {'ok': False, 'code': 'copy_preflight_pending', 'pending_ids': source['pending_ids'],
                'drafts': source['drafts'], 'action': '只核对待处理稿件；正文与证据未变的预审可继续复用。'}
    context = publish.receipt_details(root, stamp)
    if set(source['drafts']) != set(context['stories']):
        raise ValueError('成报与当前预审稿件不一致')
    items = {}
    candidate = (root / 'desk' / '版面' / stamp / '候选' / 'index.html').read_text(encoding='utf-8')
    projections = _article_projection(candidate)
    stories = edition.load_evidence(root, stamp)
    for sid, current in source['drafts'].items():
        actual = context['stories'][sid]
        expected = _expected_print_text(root, stamp, sid, stories[sid])
        if expected is None or projections.get(sid) != expected:
            raise ValueError(f'成报稿件 {sid} 的标题、正文、表格或出处与预审稿不一致')
        if actual['draft_sha256'] != current['draft_sha256'] or actual['anchor'] != current['anchor']:
            raise ValueError(f'成报稿件 {sid} 与预审正文不一致')
        record = json.loads(_record_path(root, stamp, sid).read_text(encoding='utf-8-sig'))
        validate(record, stamp, current, allow_legacy_anchor=True)
        items[sid] = {'status': '通过', 'page': actual['page'], 'draft_sha256': current['draft_sha256'],
                      'source_url': record['source_url'], 'source_locator': record['source_locator'],
                      'basis': record['basis'], 'reviewer': record['reviewer'],
                      'preflight_evidence_digest': record['evidence_digest']}
    projected = {'date': stamp, 'fingerprint': context['fingerprint'], 'items': items}
    publish.validate_receipt(projected, stamp, context['fingerprint'], '核稿', set(items), root=root)
    # A fresh context check closes the window before writing; later final checks
    # independently verify the fingerprint and source files again.
    if publish.receipt_details(root, stamp)['fingerprint'] != context['fingerprint']:
        raise ValueError('候选已变化，请重新核对')
    target = root / 'desk' / '版面' / stamp / '核稿.json'
    if target.is_file():
        previous = json.loads(target.read_text(encoding='utf-8-sig'))
        if previous.get('fingerprint') == context['fingerprint'] and any(row.get('status') != '通过' for row in (previous.get('items') or {}).values()):
            raise ValueError('现有核稿回执含待核或硬伤，须处理后由工位重验，不能被预审覆盖')
    publish._atomic_write(target, (json.dumps(projected, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return {'ok': True, 'date': stamp, 'fingerprint': context['fingerprint'], 'n': len(items),
            'path': target.relative_to(root).as_posix()}
