"""公开公告取证：深交所披露检索 → 原文下载 → 正文抽取 → 溯源信息落盘。

只用公开、免登录、免费的官方入口（实测可用）：

- 列表：POST https://www.szse.cn/api/disc/announcement/annList
  只有 `stock` 字段能真正按代码过滤（secCode/code 等实测无效）；
- 原文：https://disc.static.szse.cn/download + attachPath
  （直接拼 www.szse.cn 会 403）。

每次取证都保留：原始文件、原文 URL、披露日期、提取文本（带页码标记）、
内容哈希、页数、字符数与失败分类。原始披露与后续模型解释分开存放：
本模块只做"取回并如实记账"，抽取/核验在业务侧另行进行。

历史公告保留披露日期，不作为"实时发现"展示；下载失败、解析失败、
空文本（扫描件）与确实没有新公告分开记账。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
import tempfile
import time
import unicodedata
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import Any, Callable

LIST_URL = "https://www.szse.cn/api/disc/announcement/annList"
DOWNLOAD_BASE = "https://disc.static.szse.cn/download"
REFERER = "https://www.szse.cn/disclosure/listed/notice/index.html"
PAGE_MARK = "[[page {n}]]"
MIN_TEXT_CHARS = 50
TEXT_QUALITY_VERSION = 1
TEXT_QUALITY_MIN_COUNT = 8
TEXT_QUALITY_MIN_RATIO = 0.01
PDF_PARSE_VERSION = 1          # 改变页抽取语义时递增；质量语义由TEXT_QUALITY_VERSION标识。
MAX_PDF_BYTES = 64 * 1024 * 1024


@dataclass
class Announcement:
    """一条披露的溯源信息（不使用模型生成的内容）。"""

    ann_id: str
    code: str
    name: str
    title: str
    publish_time: str          # 披露日期（YYYY-MM-DD），历史公告保留历史日期
    attach_path: str
    pdf_url: str
    format: str = "pdf"
    size: int = 0
    source: str = "szse"
    referer: str = ""

    @property
    def url_key(self) -> str:
        return f"{self.code}|{self.publish_time}|{self.title}"


class AnnouncementPage(list[Announcement]):
    """可选分页元数据；旧列表调用者继续兼容。"""

    def __init__(self, items=(), *, total: int | None = None, has_more: bool | None = None):
        super().__init__(items)
        self.total = total
        self.has_more = has_more


@dataclass
class PageState:
    """单页读取结果：成功 / 空白 / 抽取失败分开记账。"""

    page: int
    status: str = "ok"        # ok | empty | failed | quality_failed
    chars: int = 0
    text: str = ""
    error: str = ""
    quality: dict[str, Any] = field(default_factory=dict)


class _PageParseCache:
    """最多4份/4MiB纯页JSON快照；不留PDF字节、来源或可变页对象。"""

    def __init__(self):
        self._entries: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._bytes = 0
        self._lock = Lock()

    def get(self, key: tuple[str, int, int]) -> list[PageState] | None:
        with self._lock:
            payload = self._entries.get(key)
            if payload is not None:
                self._entries.move_to_end(key)
        # 解码在锁外；每次命中都返回独立页与quality字典。
        return [PageState(**page) for page in json.loads(payload)] if payload is not None else None

    def remember(self, key: tuple[str, int, int], pages: list[PageState]) -> None:
        payload = json.dumps([asdict(page) for page in pages], ensure_ascii=False).encode("utf-8")
        if len(payload) > 4 * 1024 * 1024:
            return
        with self._lock:
            previous = self._entries.pop(key, None)
            self._bytes -= len(previous) if previous is not None else 0
            self._entries[key] = payload
            self._bytes += len(payload)
            while len(self._entries) > 4 or self._bytes > 4 * 1024 * 1024:
                _, evicted = self._entries.popitem(last=False)
                self._bytes -= len(evicted)


_PAGE_PARSE_CACHE = _PageParseCache()


@dataclass
class FetchResult:
    announcement: Announcement
    status: str = "pending"   # ok | partial | text_unusable | download_failed | parse_failed | empty_text | no_attachment
    error: str = ""
    pdf_path: str = ""
    text_path: str = ""
    sha256: str = ""
    downloaded_bytes: int = 0
    pages: int = 0
    # 正文字符数：只计真实抽取到的正文，不含页码标记与失败提示
    chars: int = 0
    fetched_at: str = ""
    attempts: int = 0
    page_states: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def record(self) -> dict[str, Any]:
        data = asdict(self)
        ann = data.pop("announcement")
        data.update({f"ann_{k}": v for k, v in ann.items()})
        data["source"] = self.announcement.source
        return data

    def extracted_text(self) -> str:
        """本次抽取快照，不重读可能被另一并发下载覆盖的正文文件。

        原件哈希进入内容指纹，抓取时间不进入；PDF修订能触发重抽，重复下载不抖动。
        """
        return f"# sha256={self.sha256}\n" + "\n".join(
            _render_page(PageState(**page)) for page in self.page_states)


def list_announcements(code: str, since: str, until: str, *,
                       limit: int = 10, timeout: float = 20.0, page_num: int = 1,
                       post: Callable[..., Any] | None = None) -> list[Announcement]:
    """按证券代码与日期区间取披露列表（真实接口，失败时抛错而不是返回空）。"""
    post = post or _httpx_post()
    deadline = time.monotonic() + max(0.0, timeout)
    payload = {
        "seDate": [since, until],
        "channelCode": ["listedNotice_disc"],
        "pageSize": max(1, min(int(limit), 50)),
        "pageNum": max(1, int(page_num)),
        "stock": [code],
    }
    headers = {"Content-Type": "application/json", "Referer": REFERER,
               "User-Agent": "Mozilla/5.0 (zhiyunbox-agent)"}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("公告列表查询预算已耗尽")
    resp = post(f"{LIST_URL}?random={random.random()}", json=payload, headers=headers,
                timeout=remaining)
    resp.raise_for_status()
    if time.monotonic() >= deadline:
        raise TimeoutError("公告列表响应已超过查询预算")
    data = resp.json()
    if time.monotonic() >= deadline:
        raise TimeoutError("公告列表JSON解析已超过查询预算")
    if isinstance(data, dict) and (data.get("error") or data.get("errors")):
        raise ValueError("公告列表响应包含错误，不能当作没有新公告")
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ValueError("公告列表响应缺少有效 data 数组，不能当作没有新公告")
    items = data["data"]
    out: list[Announcement] = []
    for item in items:
        attach = str(item.get("attachPath") or "")
        code_value = item.get("secCode") or code
        if isinstance(code_value, (list, tuple)):
            code_value = code_value[0] if code_value else code
        name = item.get("secName") or ""
        if isinstance(name, (list, tuple)):
            name = name[0] if name else ""
        out.append(Announcement(
            ann_id=_ann_id(str(code_value), str(item.get("publishTime") or ""),
                           str(item.get("title") or ""), attach),
            code=str(code_value),
            name=str(name),
            title=str(item.get("title") or "").strip(),
            publish_time=str(item.get("publishTime") or "")[:10],
            attach_path=attach,
            pdf_url=(DOWNLOAD_BASE + attach) if attach else "",
            format=str(item.get("attachFormat") or "pdf").lower(),
            size=int(item.get("attachSize") or 0),
        ))
    return out


class AnnouncementFetcher:
    """下载 + 抽取 + 落盘；失败按类型分开记账，不把空文本当读取成功。"""

    def __init__(self, out_dir: str | Path, *, timeout: float = 60.0,
                 download: Callable[..., Any] | None = None,
                 clock: Callable[[], str] | None = None) -> None:
        self.out_dir = Path(out_dir)
        self.raw_dir = self.out_dir / "raw"
        self.text_dir = self.out_dir / "text"
        self.index_path = self.out_dir / "index.jsonl"
        self.timeout = timeout
        self._download = download
        self._clock = clock or (lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        self._index_lock = Lock()

    def fetch(self, ann: Announcement, timeout: float | None = None) -> FetchResult:
        result = FetchResult(announcement=ann, fetched_at=self._clock(), meta={"parse_cache_hit": False})
        deadline = time.monotonic() + max(0.0, self.timeout if timeout is None else timeout)
        if not ann.attach_path:
            result.status = "no_attachment"
            result.error = "披露条目没有附件路径"
            return result

        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.text_dir.mkdir(parents=True, exist_ok=True)
        data = b""
        last_error = ""
        while time.monotonic() < deadline:
            result.attempts += 1
            try:
                headers = {"Referer": ann.referer or REFERER,
                           "User-Agent": "Mozilla/5.0 (zhiyunbox-agent)"}
                if self._download is None:
                    data = _download_pdf(ann.pdf_url, deadline, headers)
                else:
                    resp = self._download(ann.pdf_url, timeout=_pdf_remaining(deadline), headers=headers)
                    try:
                        resp.raise_for_status()
                        data = resp.content
                    finally:
                        close = getattr(resp, "close", None)
                        if callable(close):
                            close()
                _pdf_remaining(deadline)
                if len(data) > MAX_PDF_BYTES:
                    raise ValueError("PDF下载超过64MiB大小上限")
                if not data:
                    raise ValueError("下载内容为空")
                break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                data = b""
                if not _wait_retry(exc, result.attempts, deadline):
                    break
        if not data:
            result.status = "download_failed"
            result.error = (last_error or "下载预算已耗尽")[:300]
            return result

        result.sha256 = hashlib.sha256(data).hexdigest()
        # 同ID原URL修订后，旧index记录仍应指向它当时的原件；并发下载不能覆盖。
        pdf_path = self.raw_dir / f"{ann.ann_id}-{result.sha256}.pdf"
        _atomic_write(pdf_path, data)
        result.pdf_path = str(pdf_path)
        result.downloaded_bytes = len(data)
        cache_key = (result.sha256, PDF_PARSE_VERSION, TEXT_QUALITY_VERSION)
        try:
            _pdf_remaining(deadline)
            pages_states = _PAGE_PARSE_CACHE.get(cache_key)
            result.meta["parse_cache_hit"] = pages_states is not None
            parse_error = ""
            if pages_states is None:
                # 冷并发允许重复解析；下载、解析、JSON编解码都不占LRU锁。
                pages_states, parse_error = _extract_pdf_pages(data)
            _pdf_remaining(deadline)
        except TimeoutError as exc:
            result.status, result.error = "parse_failed", str(exc)
            return result  # 原件保留；迟到解析不标已读、不写页缓存。
        result.pages = len(pages_states)
        result.page_states = [asdict(p) for p in pages_states]
        body_chars = sum(p.chars for p in pages_states if p.status == "ok")
        # 正文字符数只算真实抽取到的正文：页码标记、失败提示都是本模块生成的，
        # 不能计入"读到了多少字"，否则空白 PDF 也会显示成有内容
        result.chars = body_chars
        failed_pages = [p.page for p in pages_states if p.status == "failed"]
        empty_pages = [p.page for p in pages_states if p.status == "empty"]
        quality_pages = [p.page for p in pages_states if p.status == "quality_failed"]
        result.meta["failed_pages"] = failed_pages
        result.meta["empty_pages"] = empty_pages
        result.meta["ok_pages"] = [p.page for p in pages_states if p.status == "ok"]
        _quality_metadata(result, pages_states)
        if parse_error and not pages_states:
            result.status = "parse_failed"
            result.error = parse_error[:300]
        elif failed_pages and len(failed_pages) == result.pages:
            result.status = "parse_failed"
            result.error = f"所有页面抽取失败：{failed_pages}"
        elif quality_pages and not result.meta["ok_pages"]:
            result.status = "text_unusable"
            result.error = f"正文编码质量不可用，页码 {quality_pages}；需原PDF复核或OCR，未算已读"
        elif body_chars < MIN_TEXT_CHARS:
            result.status = "empty_text"
            result.error = (f"抽取正文仅 {body_chars} 字符，可能是扫描件；"
                            f"空白页 {empty_pages}，失败页 {failed_pages}")
        elif failed_pages or empty_pages or quality_pages:
            # 部分页失败：保留原件与可用页，但明确记为 partial，
            # 不能等同于完整读取成功；缺页在核验时按覆盖缺口处理
            result.status = "partial"
            result.error = (f"{result.pages} 页中失败页 {failed_pages}、无正文页 {empty_pages}、编码质量缺口页 {quality_pages}；"
                            "已保留可用页，缺页/无正文页未经 OCR 或人工核实，不能算已查完")
        else:
            result.status = "ok"
        header = (f"# {ann.title}\n"
                  f"# code={ann.code} name={ann.name} published={ann.publish_time}\n"
                  f"# url={ann.pdf_url}\n# sha256={result.sha256} pages={result.pages}\n"
                  f"# body_chars={body_chars} status={result.status}\n"
                  f"# failed_pages={failed_pages} empty_pages={empty_pages}\n")
        # 落盘保留不可用页原抽取字符；模型正文只显示缺口提示，不投喂坏编码。
        text = "\n".join(_render_page(p, include_unusable=True) for p in pages_states)
        snapshot = (header + text).encode("utf-8")
        text_hash = hashlib.sha256(snapshot).hexdigest()
        text_path = self.text_dir / f"{ann.ann_id}-{text_hash}.txt"
        _atomic_write(text_path, snapshot)
        result.text_path = str(text_path)
        if (not result.meta["parse_cache_hit"] and result.status == "ok" and not parse_error
                and pages_states and all(page.status == "ok" for page in pages_states)):
            _PAGE_PARSE_CACHE.remember(cache_key, pages_states)
        return result

    def append_index(self, result: FetchResult) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        with self._index_lock:
            with self.index_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(result.record(), ensure_ascii=False) + "\n")

    def run(self, code: str, since: str, until: str, *, limit: int = 5,
            post: Callable[..., Any] | None = None) -> dict[str, Any]:
        """一次可重复执行的取证：列表 → 逐条下载/抽取 → 分类记账。"""
        started = time.time()
        summary: dict[str, Any] = {
            "code": code, "since": since, "until": until,
            "listed": 0, "downloaded": 0, "ok": 0, "partial": 0, "failed": 0,
            "by_status": {}, "records": [],
        }
        try:
            items = list_announcements(code, since, until, limit=limit, post=post)
        except Exception as exc:
            summary["error"] = f"列表获取失败：{type(exc).__name__}: {exc}"
            summary["elapsed"] = round(time.time() - started, 2)
            return summary
        summary["listed"] = len(items)
        for ann in items:
            result = self.fetch(ann)
            self.append_index(result)
            summary["by_status"][result.status] = summary["by_status"].get(result.status, 0) + 1
            if result.pdf_path:
                summary["downloaded"] += 1
            if result.status in ("ok", "partial"):
                summary["partial" if result.status == "partial" else "ok"] += 1
            else:
                summary["failed"] += 1
            summary["records"].append(result.record())
        summary["elapsed"] = round(time.time() - started, 2)
        return summary


def _extract_pdf_pages(data: bytes) -> tuple[list[PageState], str]:
    """逐页抽取并如实记录每页状态：成功 / 空白 / 抽取失败。

    单页异常不再被吞掉：失败页单独记账，整份材料的覆盖缺口因此可见——
    "读了 9 页中的 8 页"不能被显示成"完整读完"。
    """
    try:
        import io

        from pypdf import PdfReader
    except Exception as exc:  # pragma: no cover
        return [], f"pypdf 不可用：{exc}"
    try:
        reader = PdfReader(io.BytesIO(data))
        page_count = len(reader.pages)
    except Exception as exc:
        return [], f"PDF 解析失败：{type(exc).__name__}: {exc}"
    states: list[PageState] = []
    for index in range(1, page_count + 1):
        try:
            page = reader.pages[index - 1]
            text = (page.extract_text() or "").strip()
        except Exception as exc:
            states.append(PageState(page=index, status="failed", error=f"{type(exc).__name__}: {exc}"[:200]))
            continue
        if text:
            states.append(_check_page_quality(PageState(page=index, text=text)))
        else:
            states.append(PageState(page=index, status="empty"))
    return states, ""


def _atomic_write(path: Path, data: bytes) -> None:
    """写完临时文件再原子替换；读取方不会看见并发写到一半的原件或正文。"""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".fetch-", delete=False) as fh:
            temporary = Path(fh.name)
            fh.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _render_page(p: PageState, *, include_unusable: bool = False) -> str:
    """渲染一页：页码标记与失败提示是本模块生成的，不计入正文字符数。"""
    mark = PAGE_MARK.format(n=p.page)
    if p.status == "ok":
        return f"{mark}\n{p.text}"
    if p.status == "empty":
        return f"{mark}\n[本页无正文]"
    if p.status == "quality_failed":
        return f"{mark}\n[正文编码质量不可用：{p.error}]" + (f"\n{p.text}" if include_unusable else "")
    return f"{mark}\n[抽取失败：{p.error or '未知原因'}]"


def _check_page_quality(page: PageState) -> PageState:
    """只检测客观坏编码；合法Unicode乱码、数字/顺序错误仍需原件核对。

    不以语言、缺ToUnicode、私用字符或少量异常符号判坏。允许所有Unicode空白
    控制符（包括正常TAB/LF/CR/FORMFEED），不剥字符或尝试猜测还原。
    """
    text = page.text
    controls = sum(unicodedata.category(c) == "Cc" and not c.isspace() for c in text)
    replacements = text.count("\ufffd")
    size = max(1, len(text))
    reasons = []
    for name, count in (("非空白控制字符", controls), ("Unicode替换字符", replacements)):
        if count >= TEXT_QUALITY_MIN_COUNT and count / size >= TEXT_QUALITY_MIN_RATIO:
            reasons.append(f"{name} {count}/{len(text)}（{count / size:.2%}）")
    quality = {"version": TEXT_QUALITY_VERSION, "extracted_chars": len(text),
               "non_whitespace_controls": controls, "replacement_chars": replacements,
               "control_ratio": controls / size, "replacement_ratio": replacements / size,
               "minimum_count": TEXT_QUALITY_MIN_COUNT, "minimum_ratio": TEXT_QUALITY_MIN_RATIO,
               "reasons": reasons}
    return replace(page, status="quality_failed" if reasons else "ok",
                   chars=0 if reasons else len(text.replace("\n", "")), quality=quality,
                   error="；".join(reasons) if reasons else "")


def _snapshot_pages(text: str) -> list[PageState]:
    """兼容旧缓存的分页文本；没有页码时按单页复核，不猜页数。"""
    parts = re.split(r"\[\[page (\d+)\]\]\s*", text)
    if len(parts) == 1:
        return [_check_page_quality(PageState(1, text=text))] if text.strip() else []
    return [_check_page_quality(PageState(int(parts[i]), text=parts[i + 1]))
            for i in range(1, len(parts), 2)]


def _quality_metadata(result: FetchResult, pages: list[PageState]) -> None:
    result.meta["text_quality_version"] = TEXT_QUALITY_VERSION
    result.meta["ok_pages"] = [p.page for p in pages if p.status == "ok"]
    result.meta["failed_pages"] = [p.page for p in pages if p.status == "failed"]
    result.meta["empty_pages"] = [p.page for p in pages if p.status == "empty"]
    result.meta["quality_failed_pages"] = [p.page for p in pages if p.status == "quality_failed"]
    result.meta["review_pages"] = [
        {"page": p.page, "reason": p.error, "quality": p.quality,
         "pdf_url": f"{result.announcement.pdf_url}#page={p.page}",
         "local_pdf": f"{result.pdf_path}#page={p.page}" if result.pdf_path else ""}
        for p in pages if p.status == "quality_failed"]


def recheck_text_quality(result: FetchResult) -> FetchResult:
    """重验旧ok缓存/注入快照；返回新记录，不覆盖旧index、原件或文本文件。

    不信旧status或版本标记免检。外部缓存回放也应在构造Document前调用此函数。
    """
    if result.status not in ("ok", "partial", "text_unusable"):
        return result
    if result.page_states:
        pages = [PageState(**p) for p in result.page_states]
        pages = [_check_page_quality(p) if p.status in ("ok", "quality_failed") else p for p in pages]
    elif result.text_path:
        try:
            pages = _snapshot_pages(Path(result.text_path).read_text(encoding="utf-8"))
        except OSError:
            return result       # 来源已有文件缺失路径，不能伪造复核成功。
    else:
        return result
    checked = replace(result, page_states=[asdict(p) for p in pages], meta=dict(result.meta),
                      pages=result.pages or len(pages), chars=sum(p.chars for p in pages if p.status == "ok"))
    _quality_metadata(checked, pages)
    bad = checked.meta["quality_failed_pages"]
    if bad:
        checked.chars = sum(p.chars for p in pages if p.status == "ok")
        checked.status = "partial" if any(p.status == "ok" for p in pages) else "text_unusable"
        checked.error = (result.error + "；" if result.error else "") + f"正文编码质量缺口页 {bad}；需原PDF复核或OCR，未算已读"
    return checked


def _extract_pdf_text(data: bytes) -> tuple[str, int, str]:
    """分页抽取正文，保留页码标记；返回 (文本, 页数, 错误)。

    文本里保留页码与失败提示便于人工核对，但字符数统计只看真实正文
    （见 FetchResult.chars），生成内容不冒充读到的正文。
    """
    states, error = _extract_pdf_pages(data)
    if error:
        return "", 0, error
    return "\n".join(_render_page(p) for p in states), len(states), ""


def _ann_id(code: str, publish_time: str, title: str, attach: str) -> str:
    raw = f"{code}|{publish_time}|{title}|{attach}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _httpx_post():
    import httpx

    return httpx.post


def _pdf_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("PDF取证总预算已耗尽，未算完整读取")
    return remaining


def _download_pdf(url: str, deadline: float, headers: dict[str, str]) -> bytes:
    """分块核总预算与解码后大小；退出上下文即关闭响应，包括错误路径。"""
    import httpx

    chunks, size = [], 0
    with httpx.stream("GET", url, headers=headers, timeout=_pdf_remaining(deadline)) as response:
        response.raise_for_status()
        declared = response.headers.get("Content-Length", "")
        if declared.isdecimal() and int(declared) > MAX_PDF_BYTES:
            raise ValueError("PDF下载超过64MiB大小上限")
        for chunk in response.iter_bytes():
            _pdf_remaining(deadline)
            size += len(chunk)
            if size > MAX_PDF_BYTES:
                raise ValueError("PDF下载超过64MiB大小上限")
            chunks.append(chunk)
        _pdf_remaining(deadline)
    return b"".join(chunks)


def _wait_retry(exc: Exception, attempts: int, deadline: float) -> bool:
    """本调用内有限重试；服务器等待超过剩余预算时交还上层后续恢复。"""
    if not _recoverable(exc):
        return False
    delay = min(2.0, 0.2 * attempts)
    value = getattr(getattr(exc, "response", None), "headers", {}).get("Retry-After", "")
    if value:
        try:
            retry_after = float(value)
            if not math.isfinite(retry_after) or retry_after < 0:
                raise ValueError("invalid Retry-After")
        except ValueError:
            try:
                target = parsedate_to_datetime(value)
                target = target.replace(tzinfo=timezone.utc) if target.tzinfo is None else target
                retry_after = max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                retry_after = 0.0
        delay = max(delay, retry_after)
    if delay >= deadline - time.monotonic():
        return False
    time.sleep(delay)
    return time.monotonic() < deadline


def _recoverable(exc: Exception) -> bool:
    """只重试网络/上游暂态失败；凭据、请求和解析错误不会随等待改善。"""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return status in (408, 409, 425, 429) or status >= 500
    import httpx

    return isinstance(exc, (OSError, TimeoutError, httpx.TransportError))


def default_window(days: int = 30) -> tuple[str, str]:
    from datetime import timedelta

    today = date.today()
    return (today - timedelta(days=days)).isoformat(), today.isoformat()
