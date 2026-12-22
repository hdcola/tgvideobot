from __future__ import annotations

import asyncio
import html as htmllib
import logging
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx

from ..models import ContentBlock, DownloadError, MediaItem, MediaResult, ProgressCallback

log = logging.getLogger(__name__)

_HOST = "mp.weixin.qq.com"
MAX_PHOTOS = 10
_RETRIES = 3
REFERER = "https://mp.weixin.qq.com/"
USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.49(0x18003131) NetType/WIFI Language/zh_CN"
)
VERIFY_MESSAGE = "微信公众号文章触发验证拦截，暂无法自动抓取"
_VERIFY_MARKERS = ("环境异常", "请完成安全验证", "完成验证", "secitptpage")

_VOID = {"img", "br", "meta", "link", "input", "hr", "area", "base", "col", "embed", "source", "wbr"}
_BLOCK = {
    "p", "div", "section", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol",
    "blockquote", "tr", "pre", "article", "header", "footer",
}
_SKIP = {"script", "style"}
_HEADINGS = {"h1", "h2", "h3", "h4"}
MAX_ARTICLE_TEXT_CHARS = 30000  # per-RichMessage budget (see bot.split_article_blocks)
MAX_ARTICLE_PARTS = 3
MAX_TOTAL_ARTICLE_CHARS = MAX_ARTICLE_TEXT_CHARS * MAX_ARTICLE_PARTS
TRUNCATION_NOTICE = "…（全文请点下方原帖查看）"
_CAPTURE_IDS = {"js_content", "activity-name", "js_name"}


class _Capture:
    def __init__(self) -> None:
        self.depth = 1
        self.parts: list[str] = []
        self.skip = 0


class _ArticleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.captures: dict[str, _Capture] = {}  # finished + active
        self.active: dict[str, _Capture] = {}
        self.images: list[str] = []
        self.raw: list[tuple[str, str]] = []  # ordered ("paragraph"|"heading"|"photo", value) in js_content
        self._buf: list[str] = []
        self._heading: Optional[str] = None

    def _flush(self) -> None:
        text = _normalize_text(" ".join("".join(self._buf).split("\n"))) if self._buf else ""
        self._buf = []
        if text:
            self.raw.append(("heading" if self._heading else "paragraph", text))

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta":
            key = a.get("property") or a.get("name")
            if key and key not in self.meta and a.get("content"):
                self.meta[key] = a["content"]
            return
        in_body = "js_content" in self.active
        if in_body and (tag in _BLOCK or tag in _HEADINGS):
            self._flush()
            if tag in _HEADINGS:
                self._heading = tag
        for cid, cap in self.active.items():
            if tag in _SKIP:
                cap.skip += 1
            if tag not in _VOID:
                cap.depth += 1
            if tag in _BLOCK:
                cap.parts.append("\n")
        if tag == "img" and "js_content" in self.active:
            src = self._pick_image(a)
            if src:
                self.images.append(src)
                self._flush()
                self.raw.append(("photo", src))
        cid = a.get("id")
        if cid in _CAPTURE_IDS and cid not in self.active and cid not in self.captures and tag not in _VOID:
            cap = _Capture()
            self.captures[cid] = cap
            self.active[cid] = cap
            if tag in _SKIP:
                cap.skip += 1

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag in _VOID:
            self.handle_starttag(tag, attrs)
        else:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID:
            return
        if "js_content" in self.active and (tag in _BLOCK or tag in _HEADINGS):
            self._flush()
            if tag == self._heading:
                self._heading = None
        for cid in list(self.active):
            cap = self.active[cid]
            if tag in _SKIP and cap.skip:
                cap.skip -= 1
            if tag in _BLOCK:
                cap.parts.append("\n")
            cap.depth -= 1
            if cap.depth <= 0:
                if cid == "js_content":
                    self._flush()
                del self.active[cid]

    def handle_data(self, data: str) -> None:
        if "js_content" in self.active and not self.captures["js_content"].skip:
            self._buf.append(data)
        for cap in self.active.values():
            if not cap.skip:
                cap.parts.append(data)

    @staticmethod
    def _pick_image(a: dict[str, str]) -> Optional[str]:
        for key in ("data-src", "src"):
            u = (a.get(key) or "").strip()
            if not u.lower().startswith(("http://", "https://")):
                continue
            path = urlparse(u).path.lower()
            if path.endswith(".svg") or "wx_fmt=svg" in u.lower():
                continue
            return htmllib.unescape(u)
        return None

    def text_of(self, cid: str) -> str:
        cap = self.captures.get(cid)
        return _normalize_text("".join(cap.parts)) if cap else ""


def _normalize_text(s: str) -> str:
    s = s.replace("\xa0", " ").replace("\u200b", "")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _clean(s: Optional[str]) -> str:
    return htmllib.unescape(s or "").strip()


_JS_ESC = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.))", re.S)
_JS_SIMPLE = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _js_unescape(v: str) -> str:
    """Decode JS string escapes: \\xHH, \\uHHHH, \\/, \\n, \\' etc."""

    def rep(m: re.Match) -> str:
        if m.group(1):
            return chr(int(m.group(1), 16))
        if m.group(2):
            return chr(int(m.group(2), 16))
        c = m.group(3)
        return _JS_SIMPLE.get(c, c)

    return _JS_ESC.sub(rep, v)


class _TagStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs) -> None:
        if tag in _SKIP:
            self.skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs) -> None:
        if tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag) -> None:
        if tag in _SKIP and self.skip:
            self.skip -= 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data) -> None:
        if not self.skip:
            self.parts.append(data)


def _html_to_text(s: str) -> str:
    """Decode JS escapes and entities (repeatedly, for double-escaped HTML), then strip all tags."""
    s = _js_unescape(s)
    for _ in range(3):
        u = htmllib.unescape(s)
        if u == s:
            break
        s = u
    if "<" in s:
        st = _TagStripper()
        try:
            st.feed(s)
            st.close()
            s = "".join(st.parts)
        except Exception as e:
            log.warning("wechat tag strip issue: %s", e)
            s = re.sub(r"<[^>]*>", "", s)
    return _normalize_text(s)


def _js_var(page: str, name: str) -> str:
    m = re.search(r"var\s+" + re.escape(name) + r"\s*=\s*(?:htmlDecode\()?(['\"])(.*?)(?<!\\)\1", page, re.S)
    if not m:
        return ""
    return _clean(_js_unescape(m.group(2)))


def _js_title_chain(page: str) -> str:
    m = re.search(r"msg_title\s*=\s*(?:window\.)?title\s*=\s*(['\"])((?:\\.|(?!\1).)*?)\1", page, re.S)
    return _clean(_js_unescape(m.group(2))) if m else ""


def _js_prop(page: str, name: str) -> str:
    """Value of a quoted JS object property like `nick_name: '...'` (non-empty first match)."""
    for m in re.finditer(r"(?<![\w$])['\"]?" + re.escape(name) + r"['\"]?\s*[:=]\s*(['\"])((?:\\.|(?!\1).)*?)\1", page, re.S):
        v = _clean(_js_unescape(m.group(2)))
        if v:
            return v
    return ""


def _js_prop_raw(page: str, name: str) -> str:
    for m in re.finditer(r"(?<![\w$])['\"]?" + re.escape(name) + r"['\"]?\s*[:=]\s*(['\"])((?:\\.|(?!\1).)*?)\1", page, re.S):
        if m.group(2).strip():
            return m.group(2)
    return ""


def _guess_ext(url: str, content_type: str = "") -> str:
    q = parse_qs(urlparse(url).query)
    fmt = (q.get("wx_fmt") or [""])[0].lower()
    if not fmt:
        m = re.search(r"/mmbiz_(\w+)/", url)
        fmt = m.group(1).lower() if m else ""
    if not fmt:
        fmt = Path(urlparse(url).path).suffix.lstrip(".").lower()
    if not fmt and content_type:
        fmt = content_type.split("/")[-1].split(";")[0].strip().lower()
    fmt = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp", "gif": "gif"}.get(fmt, "jpg")
    return "." + fmt


def is_wechat_url(url: str) -> bool:
    try:
        return (urlparse(url).hostname or "").lower().rstrip(".") == _HOST
    except ValueError:
        return False


def parse_article(page: str) -> dict:
    """Extract title / author / body text / image urls from the article HTML."""
    if any(mk in page for mk in _VERIFY_MARKERS) and "js_content" not in page:
        raise DownloadError(VERIFY_MESSAGE)
    p = _ArticleParser()
    try:
        p.feed(page)
        p.close()
    except Exception as e:  # malformed HTML must not crash the bot
        log.warning("wechat html parse issue: %s", e)
    title = _clean(p.meta.get("og:title")) or p.text_of("activity-name") or _js_var(page, "msg_title") or _js_title_chain(page)
    author = (
        p.text_of("js_name")
        or _clean(p.meta.get("author"))
        or _clean(p.meta.get("og:article:author"))
        or _js_var(page, "nickname")
        or _js_var(page, "nick_name")
        or _js_var(page, "brand_name")
        or _js_prop(page, "nick_name")
        or _js_prop(page, "nickname")
        or _js_prop(page, "brand_name")
        or _js_prop(page, "user_name")
    )
    body = (
        p.text_of("js_content")
        or _html_to_text(_js_prop_raw(page, "content_noencode"))
        or _html_to_text(p.meta.get("og:description") or "")
    )
    raw = p.raw
    if not raw:
        encoded = _js_prop_raw(page, "content_noencode")
        if encoded:
            html_body = _js_unescape(encoded)
            for _ in range(3):
                u = htmllib.unescape(html_body)
                if u == html_body:
                    break
                html_body = u
            bp = _ArticleParser()
            try:
                bp.feed('<div id="js_content">' + html_body + "</div>")
                bp.close()
            except Exception as e:
                log.warning("wechat content_noencode parse issue: %s", e)
            raw = bp.raw
    images: list[str] = []
    for u in p.images:
        if u not in images:
            images.append(u)
    if not images and p.meta.get("og:image"):
        u = _clean(p.meta["og:image"])
        if u.lower().startswith(("http://", "https://")):
            images.append(u)
    return {"title": title, "author": author, "text": body, "images": images, "raw": raw}


class WechatArticleDownloader:
    """WeChat Official Account article (mp.weixin.qq.com): text + photos, no video."""

    name = "wechat"

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client
        self._timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=30.0)

    def can_handle(self, url: str) -> bool:
        return is_wechat_url(url)

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            page = await self._fetch_page(client, url)
            info = parse_article(page)
            if not (info["text"] or info["images"] or info["title"]):
                raise DownloadError("未能从微信公众号文章中提取到内容")
            items: list[MediaItem] = []
            blocks: list[ContentBlock] = []
            has_photo = any(k == "photo" for k, _ in info["raw"])
            if info["raw"] and (has_photo or not info["images"]):
                blocks = await self._build_blocks(client, info["raw"], out_dir, items)
            else:
                for img_url in info["images"]:
                    if len(items) >= MAX_PHOTOS:
                        break
                    item = await self._fetch_image(client, img_url, out_dir, len(items) + 1)
                    if item:
                        items.append(item)
            text = info["text"]
            if blocks:
                text = "\n".join(b.text for b in blocks if b.text) or text
            return MediaResult(
                title=info["title"] or None,
                author=info["author"] or None,
                text=text or None,
                source_url=url,
                items=items,
                blocks=blocks,
                source=self.name,
            )
        finally:
            if own:
                await client.aclose()

    async def _build_blocks(self, client, raw, out_dir: Path, items: list[MediaItem]) -> list[ContentBlock]:
        """Ordered blocks; photos are downloaded lazily (cap MAX_PHOTOS), text is truncated on block boundaries."""
        blocks: list[ContentBlock] = []
        budget = MAX_TOTAL_ARTICLE_CHARS - len(TRUNCATION_NOTICE)
        used = 0
        seen: set[str] = set()
        truncated = False
        for kind, val in raw:
            if kind == "photo":
                if val in seen or len(items) >= MAX_PHOTOS:
                    continue
                seen.add(val)
                item = await self._fetch_image(client, val, out_dir, len(items) + 1)
                if item:
                    items.append(item)
                    blocks.append(ContentBlock(kind="photo", photo_index=len(items) - 1))
                continue
            cost = len(val) + 1
            if used + cost > budget:
                if used == 0:  # a single huge first paragraph: hard clip
                    blocks.append(ContentBlock(kind=kind, text=val[:budget].rstrip()))
                truncated = True
                break
            used += cost
            blocks.append(ContentBlock(kind=kind, text=val))
        if truncated:
            blocks.append(ContentBlock(kind="paragraph", text=TRUNCATION_NOTICE))
        return blocks

    async def _fetch_page(self, client: httpx.AsyncClient, url: str) -> str:
        headers = {"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"}
        last: Exception | None = None
        for attempt in range(_RETRIES):
            try:
                resp = await client.get(url, headers=headers, timeout=self._timeout, follow_redirects=True)
                break
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = e
                if attempt < _RETRIES - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        else:
            raise DownloadError(f"微信文章请求失败: {type(last).__name__}: {last}")
        if resp.status_code != 200:
            raise DownloadError(f"微信文章请求失败: HTTP {resp.status_code}")
        return resp.text

    async def _fetch_image(self, client, img_url: str, out_dir: Path, idx: int) -> Optional[MediaItem]:
        headers = {"User-Agent": USER_AGENT, "Referer": REFERER}
        for attempt in range(_RETRIES):
            try:
                resp = await client.get(img_url, headers=headers, timeout=self._timeout, follow_redirects=True)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                if attempt < _RETRIES - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                log.warning("wechat image failed %s: %s: %s", img_url, type(e).__name__, e)
                return None
            if resp.status_code != 200 or not resp.content:
                log.warning("wechat image HTTP %s: %s", resp.status_code, img_url)
                return None
            ext = _guess_ext(img_url, resp.headers.get("content-type", ""))
            dest = out_dir / f"wechat_{idx:02d}{ext}"
            dest.write_bytes(resp.content)
            return MediaItem(path=dest, kind="photo")
        return None
