from __future__ import annotations

from html.parser import HTMLParser
import hashlib
import re
from urllib.parse import urlsplit

import catalog

DENIED_RIGHTS = re.compile(
    r"未经|未获|无授权|无许可|无使用权|不允许|禁止|不能使用|不可使用|缺少授权|未授权|待授权|未取得|"
    r"(?:没有|缺乏|缺少|尚无|尚未|不具备|未明确|未获得).{0,8}(?:授权|许可|允许|使用权)|"
    r"(?:not|no|without)\s+(?:authorized|authorised|permission|license|licence)", re.I)

PAGE_LINES = {"b": "人工智能", "c": "科技", "d": "娱乐", "e": "评论", "f": "动漫"}


class _IssueReader(HTMLParser):
    """Read the article text and figures actually present in the composed pages."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    EXCLUDED = {"header", "footer", "nav", "figure", "figcaption", "table", "script", "style", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.pages = []
        self.navigation = []
        self.errors = []
        self.page = None
        self.story = None
        self.figure = None
        self.paragraph = None
        self.caption = None
        self.copy_text = None
        self.copy_artifacts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        parent_hidden = self.stack[-1][2] if self.stack else False
        style = re.sub(r"\s+", "", (attrs.get("style") or "").lower())
        hidden = parent_hidden or "hidden" in attrs or attrs.get("aria-hidden") == "true" or "display:none" in style or "visibility:hidden" in style or tag in {"script", "style", "template"}
        if tag == "a" and not hidden and any(t == "nav" and "nav" in c for t, c, _ in self.stack):
            self.navigation.append(attrs.get("href") or "")
        if tag == "section" and "page" in classes and not hidden:
            if self.page is not None:
                self.errors.append("版面嵌套")
            self.page = {"id": (attrs.get("id") or "").lower(), "stories": [], "figures": [], "flows": [], "header_before_body": False, "body_started": False}
            self.pages.append(self.page)
        if self.page is not None and not hidden:
            if tag == "header" and self.story is None and classes & {"mast", "folio"} and not self.page["body_started"]:
                self.page["header_before_body"] = True
            if "flow" in classes:
                self.page["flows"].append(sorted(classes))
            sid = attrs.get("data-story-id")
            if sid:
                if self.story is not None:
                    self.errors.append(f"稿件嵌套：{sid}")
                self.story = {"id": sid, "paragraphs": [], "kicker": "", "started": False, "flow": next((entry[1] for entry in reversed(self.stack) if "flow" in entry[1]), set())}
                self.page["stories"].append(self.story)
                self.copy_text = []
            if self.copy_text is not None and tag in {"p", "br", "h1", "h2", "h3", "h4", "h5", "h6"}:
                self.copy_text.append("\n")
            if tag == "figure" and self.story is None:
                self.errors.append("图片不在稿件内，无法确定归属")
            if self.story is not None:
                if tag == "figure":
                    if self.figure is not None:
                        self.errors.append("图位嵌套，图片与图注归属不明")
                    self.figure = {"images": [], "caption": "", "wide": "wide" in classes,
                                   "id": attrs.get("data-figure-id") or "", "kind": attrs.get("data-image-kind") or "",
                                   "origin": attrs.get("data-image-origin") or "", "source": attrs.get("data-image-source") or "", "story_id": self.story["id"], "links": []}
                    self.page["figures"].append(self.figure)
                if tag == "img":
                    if self.figure is None:
                        self.errors.append(f"稿件 {self.story['id']} 的图片缺少图注容器")
                        self.page["figures"].append({"images": [{"alt": attrs.get("alt") or "", "src": attrs.get("src") or ""}], "caption": "", "wide": "wide" in classes, "id": "", "kind": "", "origin": "", "source": "", "links": []})
                    else:
                        self.figure["images"].append({"alt": attrs.get("alt") or "", "src": attrs.get("src") or ""})
                if tag == "figcaption" and self.figure is None:
                    self.errors.append("图注不在图位内，图片与图注归属不明")
                if tag == "figcaption" and self.figure is not None:
                    if self.figure.get("caption_seen"):
                        self.errors.append("同一图位含多个图注")
                    self.figure["caption_seen"] = True
                    self.caption = []
                if tag == "a" and self.caption is not None and self.figure is not None:
                    self.figure["links"].append(attrs.get("href") or "")
                excluded = any(entry[0] in self.EXCLUDED for entry in self.stack) or tag in self.EXCLUDED
                if tag == "p" and not excluded and "article-sources" not in classes:
                    if "lede" in classes:
                        self.story["started"] = True
                        self.page["body_started"] = True
                    if self.story["started"]:
                        self.paragraph = []
        if tag not in self.VOID:
            self.stack.append((tag, classes, hidden))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.stack and self.stack[-1][2]:
            return
        if self.copy_text is not None and not any(
                tag in {"figure", "table", "pre", "code", "script", "style", "template"} or "article-sources" in classes
                for tag, classes, _ in self.stack):
            self.copy_text.append(data)
        if self.story is not None and any("kicker" in classes for _, classes, _ in self.stack):
            self.story["kicker"] += data
        if self.paragraph is not None:
            self.paragraph.append(data)
        if self.caption is not None:
            self.caption.append(data)

    def handle_endtag(self, tag):
        if tag == "p" and self.paragraph is not None and self.story is not None:
            self.story["paragraphs"].append("".join(self.paragraph))
            self.paragraph = None
        if tag == "figcaption" and self.caption is not None and self.figure is not None:
            self.figure["caption"] = "".join(self.caption).strip()
            self.caption = None
        if tag == "figure":
            self.figure = None
        if tag == "article":
            if self.copy_text is not None and self.story is not None and self.page is not None:
                self.copy_artifacts.extend({**item, "page": self.page["id"], "id": self.story["id"]}
                                           for item in catalog.reader_copy_artifacts("".join(self.copy_text)))
            self.copy_text = None
            self.story = None
        if tag == "section" and self.page is not None:
            self.page = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def read_issue(document: str) -> _IssueReader:
    reader = _IssueReader()
    reader.feed(document)
    reader.close()
    return reader


def copy_artifact_error(item: dict) -> str:
    return f"{item['page'].upper()} 稿件 {item['id']} 含见报文字残留「{item['text']}」"


def check_issue(document: str, stories: dict, *, legacy: bool = False) -> dict:
    reader = read_issue(document)
    errors = reader.errors
    if not legacy:
        errors.extend(copy_artifact_error(item) for item in reader.copy_artifacts)
    pages = reader.pages
    if not 8 <= len(pages) <= 10:
        errors.append(f"全刊须为 8–10 版，实际 {len(pages)} 版")
    ids = [page["id"].lower() for page in pages]
    if reader.navigation != [f"#{pid}" for pid in ids]:
        errors.append("导航须按实际印版顺序逐版链接")
    letters = []
    expected = {}
    for pid in ids:
        match = re.fullmatch(r"([a-f])([1-9][0-9]*)", pid)
        if not match:
            errors.append(f"版号无效：{pid or '空'}")
            continue
        letter, num = match.group(1), int(match.group(2))
        expected[letter] = expected.get(letter, 0) + 1
        if num != expected[letter]:
            errors.append(f"版号不连续：{pid}")
        if not letters or letters[-1] != letter:
            letters.append(letter)
    if not letters or letters not in (["a", "b", "c", "d", "f"], ["a", "b", "c", "d", "e", "f"]) or ids.count("a1") != 1 or any(pid.startswith("a") and pid != "a1" for pid in ids):
        errors.append("版序须为 A1、B、C、D、可选 E、F")
    seen = set()
    total = 0
    figures = 0
    figure_ids = set()
    units = 0
    heavy = []
    last_page_by_line = {}
    for index, page in enumerate(pages):
        for item in page["stories"]:
            meta = stories.get(item["id"], {})
            if meta.get("line"):
                last_page_by_line[meta["line"]] = index
    for index, page in enumerate(pages):
        pid = page["id"]
        if not page["header_before_body"]:
            errors.append(f"{pid} 缺少正文之前的版头")
        page_chars = 0
        briefs = set()
        for item in page["stories"]:
            sid = item["id"]
            if sid in seen:
                errors.append(f"稿件重复上版：{sid}")
            seen.add(sid)
            meta = stories.get(sid)
            if not isinstance(meta, dict):
                errors.append(f"稿件缺少出稿证据：{sid}")
                meta = {}
            kind, line = meta.get("kind"), meta.get("line")
            kicker = item.pop("kicker").strip()
            if not legacy and line and any(part.strip() in {line, line + "版"} for part in re.split(r"[·｜|]", kicker)):
                errors.append(f"{pid} 稿件 {sid} 的眉题重复印出栏目名「{line}」，版名只在版头标示")
            if not kind or not line:
                errors.append(f"稿件缺少类型或采访线：{sid}")
            if pid[:1] in PAGE_LINES and line != PAGE_LINES[pid[0]]:
                errors.append(f"{pid} 的稿件 {sid} 与栏目不符")
            body = "\n".join(item["paragraphs"])
            chars = catalog.count_chars(body)
            han = len(re.findall(r"[\u4e00-\u9fff]", body))
            item.update(kind=kind, line=line, body_chars=chars, han=han, body_sha256=hashlib.sha256(re.sub(r"\s+", "", body).encode("utf-8")).hexdigest(), anchor=re.sub(r"\s+", " ", body).strip()[:12])
            del item["paragraphs"], item["started"]
            item["flow"] = sorted(item["flow"])
            page_chars += chars
            if kind == "快讯":
                briefs.add(line or sid)
                if line and last_page_by_line.get(line) != index:
                    errors.append(f"{pid} 快讯 {sid} 不在线末页")
            else:
                units += 1
            if kind == "普通" and chars < 350:
                errors.append(f"{pid} 普通稿 {sid} 正文不足 350 字：{chars}")
            if (kind in {"深挖", "分析"} and index > 0 and catalog.fits_inner_page(chars) and len(page["stories"]) == 1
                and "n2" in item["flow"] and not any(fig["wide"] for fig in page["figures"])):
                heavy.append({"page": pid, "id": sid, "han": han, "body_chars": chars})
        units += len(briefs)
        page["body_chars"] = page_chars
        total += page_chars
        wide = sum(fig["wide"] for fig in page["figures"])
        if index == 0:
            items = page["stories"]
            maximum = 1600 if wide else 2000
            if page_chars > maximum:
                errors.append(f"A1 正文上限为 {maximum} 字，实际 {page_chars}")
            if not items or items[0]["kind"] not in {"普通", "深挖"} or not 800 <= items[0]["body_chars"] <= 1200:
                errors.append("A1 主稿须为 800–1200 字的普通稿或短深挖")
            if len(items) > 2 or any(item["kind"] != "普通" or item["body_chars"] > 500 for item in items[1:]) or any(item["kind"] == "快讯" for item in items):
                errors.append("A1 最多另加一篇不超过 500 字的普通稿，不得有快讯")
            if not items or "n2" not in items[0]["flow"]:
                errors.append("A1 须使用 n2 版式")
        else:
            maximum = 2400 if wide else catalog.INNER_MAX
            if not catalog.INNER_MIN <= page_chars <= maximum:
                errors.append(f"{pid} 正文须为 2200–{maximum} 字，实际 {page_chars}")
        if wide > 1 or (wide and len(page["stories"]) != 1):
            errors.append(f"{pid} 仅独占版位的主稿可配一张通栏图")
        for fig in page["figures"]:
            fid, kind, source = fig["id"].strip(), fig["kind"], fig["source"].strip()
            valid = True
            if not fid or fid in figure_ids:
                errors.append(f"{pid} 图片 ID 缺失或重复：{fid}")
                valid = False
            figure_ids.add(fid)
            if len(fig["images"]) != 1 or any(not img["alt"].strip() or not img["src"].strip() for img in fig["images"]) or not fig["caption"]:
                errors.append(f"{pid} 配图须有一张非空图片、alt 和图注")
                valid = False
            if kind in {"official-photo", "official-art"}:
                try:
                    url = urlsplit(source)
                    https_source = url.scheme == "https" and bool(url.hostname and url.path.strip("/")) and not url.username
                except ValueError:
                    https_source = False
                if not legacy and DENIED_RIGHTS.search(fig["origin"]):
                    errors.append(f"{pid} 官方配图 {fid} 的使用依据含未授权或禁止使用；补充适用授权或更换图片")
                    valid = False
                if not https_source or source not in fig["links"] or not fig["origin"].strip() or "公开资料" not in fig["caption"]:
                    errors.append(f"{pid} 官方配图须注明发布方及使用依据、提供 HTTPS 原件链接与公开资料标识")
                    valid = False
            elif kind in {"generated-illustration", "generated-portrait"}:
                if not fig["origin"].strip() or "人工智能生成／本报制图" not in fig["caption"]:
                    errors.append(f"{pid} 生成配图须记录替代原因并标明人工智能生成／本报制图")
                    valid = False
            else:
                errors.append(f"{pid} 图片类型无效或为不计配图的图表：{kind}")
                valid = False
            if valid:
                figures += 1
        del page["body_started"]
    if units > 20:
        errors.append(f"全刊稿件超过 20 份：{units}")
    if total < 18000:
        errors.append(f"全刊正文不足 18000 字：{total}")
    if not heavy:
        errors.append("缺少正文 2200–2800 字、独占 n2 且无 wide 图的长稿")
    if not 2 <= figures <= 5:
        errors.append(f"全刊须有 2–5 张文章配图，实际 {figures} 张")
    return {"ok": not errors, "errors": errors, "pages": pages, "figures": figures, "body_chars": total,
            "heavy": heavy, "copy_artifacts": reader.copy_artifacts}


def check_figure_bindings(quality: dict, lineup: dict, asset_bytes, layout_bytes) -> None:
    """Compare the composed figures to the editor's declared placements and assets.

    This detects structural mismatches; the relationship between image and text
    still requires an independent visual review.
    """
    expected = {}
    for fig in lineup.get("figures") or []:
        fid = str(fig.get("id") or "").strip()
        if not fid or fid in expected:
            raise ValueError("版式图片 ID 缺失或重复")
        expected[fid] = fig
    actual = {}
    for page in quality["pages"]:
        for fig in page["figures"]:
            fid = fig["id"].strip()
            if not fid or fid in actual:
                raise ValueError(f"成报图片 ID 缺失或重复：{fid}")
            actual[fid] = (page["id"], fig)
    if actual.keys() != expected.keys():
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        raise ValueError(f"版式图位与成报不一致；缺失：{missing}；多出：{extra}")
    normalize = lambda value: re.sub(r"\s+", " ", str(value or "")).strip()
    for fid, plan in expected.items():
        page, fig = actual[fid]
        if fig.get("story_id") != (plan.get("article") or plan.get("article_id")) or (plan.get("page") and page != plan["page"]):
            raise ValueError(f"图位 {fid} 的稿件或版面与版式绑定不一致")
        if len(fig["images"]) != 1:
            raise ValueError(f"图位 {fid} 缺少唯一图片")
        img = fig["images"][0]
        caption = normalize(catalog.edit_reader_text(str(plan.get("cap") or ""))[0])
        if plan.get("source_url"):
            caption = normalize(caption + " 图片来源")
        alt = normalize(catalog.edit_reader_text(str(plan.get("alt") or ""))[0])
        if normalize(fig.get("caption")) != caption or normalize(img.get("alt")) != alt:
            raise ValueError(f"图位 {fid} 的图注或替代文字与版式不一致")
        if fig.get("kind") != (plan.get("kind") or "") or fig.get("origin") != (plan.get("origin") or "") or fig.get("source") != (plan.get("source_url") or ""):
            raise ValueError(f"图位 {fid} 的来源或类型与版式不一致")
        src = str(plan.get("src") or "").strip().replace("\\", "/")
        if not src or asset_bytes(img["src"]) != layout_bytes(src):
            raise ValueError(f"图位 {fid} 的图片内容与版式绑定不一致")


def check_image_content(image, fid: str) -> None:
    """Reject unmistakable technical placeholders, leaving semantics to reviewers."""
    from PIL import ImageStat
    if image.width < 64 or image.height < 64:
        raise ValueError(f"图位 {fid} 图片尺寸过小（{image.width}×{image.height}）")
    sample = image.convert("RGB").resize((64, 64))
    if max(ImageStat.Stat(sample).stddev) < 1:
        raise ValueError(f"图位 {fid} 是单色或近单色占位图")
