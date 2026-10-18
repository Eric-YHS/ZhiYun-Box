"""巨潮公开网页公告入口；精确代码/orgId查询，不猜主体或静默跨来源兜底。"""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from typing import Any, Callable

import httpx

from .announcement_source import AnnouncementSource
from .announcements import Announcement, AnnouncementPage, _wait_retry
from .sources import SourceUnavailable

STOCK_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
LIST_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
REFERER = "https://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice"
DOWNLOAD_BASE = "https://static.cninfo.com.cn/"
POLICY_ID = "cninfo-public-v1"
_SHANGHAI = timezone(timedelta(hours=8))


def _integer(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"巨潮 {name} 必须为非负整数")
    return value


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"巨潮 {name} 缺失或不是非空字符串")
    return value.strip()


class CninfoClient:
    """共享一次调用的截止时间：股票表查询和公告列表共同消耗该预算。"""

    def __init__(self, *, get: Callable[..., Any] | None = None,
                 post: Callable[..., Any] | None = None):
        self._get, self._post = get or httpx.get, post or httpx.post
        self._stocks: list[dict[str, Any]] | None = None
        self._lock = Lock()

    @staticmethod
    def _json(call, url, deadline, **kwargs):
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("巨潮股票查询/公告列表预算已耗尽")
            try:
                attempts += 1
                response = call(url, timeout=remaining, headers={"Referer":REFERER,
                    "User-Agent":"Mozilla/5.0 (zhiyunbox-agent)"}, **kwargs)
                response.raise_for_status()
                if time.monotonic() >= deadline:
                    raise TimeoutError("巨潮响应已超过股票查询/列表共享预算")
                data = response.json()
                if time.monotonic() >= deadline:
                    raise TimeoutError("巨潮JSON解析已超过股票查询/列表共享预算")
                if isinstance(data, dict) and (data.get("error") or data.get("errors")):
                    raise ValueError("巨潮响应包含错误，不能缓存或当作无材料")
                return data
            except Exception as exc:
                if not _wait_retry(exc, attempts, deadline):
                    raise

    def _stock(self, code: str, deadline: float) -> dict[str, str]:
        with self._lock:
            stocks = self._stocks
        if stocks is None:
            data = self._json(self._get, STOCK_URL, deadline)
            if not isinstance(data, dict) or not isinstance(data.get("stockList"), list) or not data["stockList"]:
                raise ValueError("巨潮股票响应缺少非空 stockList，不能当作主体不存在")
            stocks = data["stockList"]
            if any(not isinstance(item, dict) for item in stocks):
                raise ValueError("巨潮股票列表条目不是对象")
            with self._lock:
                self._stocks = stocks
        matches = [item for item in stocks if item.get("code") == code]
        if len(matches) != 1:
            raise SourceUnavailable(f"巨潮代码 {code} 精确股票查询命中 {len(matches)} 条，未猜 orgId")
        item = matches[0]
        org = _text(item.get("orgId"), "orgId")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", org):
            raise ValueError("巨潮 orgId 格式无效")
        return {"code":code, "orgId":org, "name":_text(item.get("zwjc"), "证券简称")}

    def list_announcements(self, code: str, since: str, until: str, *, limit: int = 20,
                           page_num: int = 1, timeout: float | None = 20.0) -> AnnouncementPage:
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("巨潮证券代码必须为6位ASCII数字")
        if date.fromisoformat(since).isoformat() != since or date.fromisoformat(until).isoformat() != until or since > until:
            raise ValueError("巨潮查询日期必须是有效且顺序正确的 YYYY-MM-DD")
        if type(page_num) is not int or page_num < 1 or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("巨潮页码需为正整数，pageSize 范围为1至50")
        deadline = time.monotonic() + max(0.0, 20.0 if timeout is None else timeout)
        stock = self._stock(code, deadline)
        data = self._json(self._post, LIST_URL, deadline, data={
            "pageNum":page_num, "pageSize":limit, "column":"szse", "tabName":"fulltext",
            "plate":"", "stock":code + "," + stock["orgId"], "searchkey":"", "secid":"",
            "category":"", "trade":"", "seDate":since + "~" + until,
            "sortName":"", "sortType":"", "isHLtitle":"false"})
        if not isinstance(data, dict) or not isinstance(data.get("announcements"), list):
            raise ValueError("巨潮公告响应缺少 announcements 数组，不能当作无材料")
        total = _integer(data.get("totalAnnouncement"), "totalAnnouncement")
        if _integer(data.get("totalRecordNum"), "totalRecordNum") != total:
            raise ValueError("巨潮公告总数/记录总数矛盾，未声明完整覆盖")
        items, more = data["announcements"], data.get("hasMore")
        end = (page_num - 1) * limit + len(items)
        if type(more) is not bool or len(items) > limit or (items and end > total) or more != (end < total):
            raise ValueError("巨潮公告页长/总数/hasMore矛盾，未声明完整覆盖")
        if len(items) < limit and more:
            raise ValueError("巨潮公告不足一页但仍有剩余记录，存在覆盖缺口")
        out = [self._announcement(item, stock, since, until) for item in items]
        if len({item.ann_id for item in out}) != len(out):
            raise ValueError("巨潮同页公告ID重复，未声明完整覆盖")
        return AnnouncementPage(out, total=total, has_more=more)

    @staticmethod
    def _announcement(item, stock, since, until) -> Announcement:
        if not isinstance(item, dict) or item.get("secCode") != stock["code"] or item.get("orgId") != stock["orgId"]:
            raise ValueError("巨潮公告证券代码/orgId与精确查询主体不符")
        identifier = _text(item.get("announcementId"), "announcementId")
        if not re.fullmatch(r"[0-9]+", identifier):
            raise ValueError("巨潮 announcementId 不是数字标识")
        timestamp = _integer(item.get("announcementTime"), "announcementTime")
        day = datetime.fromtimestamp(timestamp / 1000, _SHANGHAI).date().isoformat()
        path = _text(item.get("adjunctUrl"), "adjunctUrl")
        match = re.fullmatch(r"finalpage/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9]+)\.[Pp][Dd][Ff]", path)
        if not match or match.group(1) != day or match.group(2) != identifier or not since <= day <= until:
            raise ValueError("巨潮附件路径/公告ID/披露日期或查询窗口不符")
        if _text(item.get("adjunctType"), "adjunctType").lower() != "pdf":
            raise ValueError("巨潮附件不是支持的PDF格式")
        return Announcement(ann_id=f"cninfo-{stock['code']}-{identifier}", code=stock["code"],
            name=_text(item.get("secName"), "secName"), title=_text(item.get("announcementTitle"), "announcementTitle"),
            publish_time=day, attach_path=path, pdf_url=DOWNLOAD_BASE + path,
            size=_integer(item.get("adjunctSize", 0), "adjunctSize") * 1024,
            source="cninfo", referer=REFERER)


class CninfoAnnouncementSource(AnnouncementSource):
    """独立来源身份；复用逐页读取、覆盖缺口、修订与已知hash轮转。"""

    source_id = "cninfo-announcements"
    policy_id = POLICY_ID
    supported_code_prefixes = ()

    def __init__(self, registry, out_dir, *, client: CninfoClient | None = None, **kwargs):
        self.client = client or CninfoClient()
        kwargs.setdefault("policy_id", POLICY_ID)
        kwargs.setdefault("list_fn", self.client.list_announcements)
        super().__init__(registry, out_dir, **kwargs)
