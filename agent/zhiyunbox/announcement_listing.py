"""Public announcement-list checkpoints; no documents, users or model state.

Network calls belong to AnnouncementSource. This module only validates public
page records and performs short, cross-process compare-and-swap file writes.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .announcements import Announcement, _atomic_write

LISTING_VERSION = 1
# 没给调用方期限时的等锁上限。临界区只有一次小文件读和一次原子替换，
# 正常情况下是毫秒级；原来固定 1 秒，在被调度的进程遇到系统调度/杀毒扫描
# 抖动时会先超时降级，于是同一份材料被两个进程各预留一次。这里给足余量，
# 真正拿不到锁仍然照常报覆盖缺口，不把降级说成成功。
LOCK_WAIT_SECONDS = 10.0


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("公告列表续接预算已耗尽")
    return seconds


def page_record(items, number: int) -> dict:
    payload = {"page_num": number, "items": [asdict(item) for item in items],
               "total": getattr(items, "total", None),
               "has_more": getattr(items, "has_more", None)}
    return {**payload, "fingerprint": fingerprint(payload)}


def inspect_pages(pages: list[dict], scope: dict) -> tuple[list[Announcement], bool]:
    """Validate contiguous pages and prove their end using distinct identities."""
    announcements: dict[str, Announcement] = {}
    rows = 0
    declared_total = None
    more = True
    origin = scope["source_id"].removesuffix("-announcements")
    expected_origin = origin if origin in ("szse", "cninfo") else None
    for number, record in enumerate(pages, 1):
        if set(record) != {"page_num", "items", "total", "has_more", "fingerprint"}:
            raise ValueError("列表页结构无效")
        payload = {key: record[key] for key in ("page_num", "items", "total", "has_more")}
        if record["page_num"] != number or record["fingerprint"] != fingerprint(payload):
            raise ValueError("列表页序号或指纹无效")
        total, explicit_more = record["total"], record["has_more"]
        if ((total is not None and (type(total) is not int or total < 0)) or
                (explicit_more is not None and not isinstance(explicit_more, bool))):
            raise ValueError("列表分页元数据无效")
        previous = len(announcements)
        items = [Announcement(**item) for item in record["items"]]
        for ann in items:
            if any(not isinstance(getattr(ann, key), str) for key in (
                    "ann_id", "code", "name", "title", "publish_time", "attach_path",
                    "pdf_url", "format", "source", "referer")):
                raise ValueError("列表公告原始字段类型无效")
            if type(ann.size) is not int or ann.size < 0:
                raise ValueError("列表公告附件大小无效")
            if date.fromisoformat(ann.publish_time).isoformat() != ann.publish_time:
                raise ValueError("列表公告披露日期无效")
            if ann.code != scope["code"] or not isinstance(ann.ann_id, str) or not ann.ann_id:
                raise ValueError("列表公告身份或证券归属不符")
            if expected_origin and ann.source != expected_origin:
                raise ValueError("列表公告实际来源与适配器不符")
            # An absent attachment is genuine list metadata; fetch reports the
            # missing attachment later. A cached credential-bearing URL is not.
            if not isinstance(ann.pdf_url, str) or not isinstance(ann.referer, str):
                raise ValueError("列表公告URL元数据无效")
            for url in (ann.pdf_url, ann.referer):
                parsed = urlsplit(url)
                if parsed.username is not None or parsed.password is not None:
                    raise ValueError("列表公告URL不能带凭据")
            if ann.pdf_url and ann.source in ("szse", "cninfo"):
                parsed = urlsplit(ann.pdf_url)
                host = "disc.static.szse.cn" if ann.source == "szse" else "static.cninfo.com.cn"
                if parsed.scheme != "https" or parsed.hostname != host:
                    raise ValueError("列表公告PDF实际域名与来源不符")
            old = announcements.get(ann.ann_id)
            if old is not None and asdict(old) != asdict(ann):
                raise ValueError("同一公告在分页期间改变，不能确认窗口完整")
            announcements.setdefault(ann.ann_id, ann)
        rows += len(items)
        if total is not None:
            if declared_total is not None and total != declared_total:
                raise ValueError("列表总数在分页期间变化，不能确认窗口完整")
            declared_total = total
            if rows > total:
                raise ValueError("列表行数超过声明总数")
            inferred_more = rows < total
            if explicit_more is not None and explicit_more != inferred_more:
                raise ValueError("列表总数与后续页标记不一致")
            more = inferred_more if explicit_more is None else explicit_more
        else:
            more = len(items) >= scope["page_size"] if explicit_more is None else explicit_more
        if total is not None and not more and len(announcements) != total:
            raise ValueError("唯一公告数与声明总数不一致")
        if (total is not None or explicit_more is not None) and len(announcements) - previous != len(items):
            raise ValueError("列表页包含重复公告，不能确认窗口完整")
        if not more and number != len(pages):
            raise ValueError("列表结束页后仍有缓存页")
    return list(announcements.values()), bool(pages) and not more


@contextmanager
def _file_lock(path: Path, deadline: float | None):
    """OS releases this lock on process death; network is never under it."""
    remaining(deadline)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.seek(0, os.SEEK_END) == 0:
            stream.write(b"0")
            stream.flush()
        lock_until = min(deadline or float("inf"), time.monotonic() + LOCK_WAIT_SECONDS)
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= lock_until:
                    raise TimeoutError("公告列表检查点正在更新，未覆盖其他执行的进度")
                time.sleep(min(0.01, max(0.0, lock_until - time.monotonic())))
        try:
            remaining(deadline)
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class ListingCheckpoint:
    def __init__(self, directory: Path, scope: dict):
        self.scope = scope
        self.path = directory / "listing-cache" / (fingerprint(scope) + ".json")
        self.lock_path = self.path.with_suffix(".lock")

    def fresh(self) -> dict:
        return {"version": LISTING_VERSION, "scope": self.scope,
                "generation": uuid4().hex, "revision": 0, "pages": [],
                "next_page": 1, "complete": False, "rotation_page": 2}

    def load(self, deadline: float | None) -> tuple[dict, str | None, str]:
        token = None
        try:
            with _file_lock(self.lock_path, deadline):
                if not self.path.exists():
                    return self.fresh(), None, ""
                raw = self.path.read_bytes()
                token = hashlib.sha256(raw).hexdigest()
            state = json.loads(raw)
            if (type(state["version"]) is not int or state["version"] != LISTING_VERSION
                    or fingerprint(state["scope"]) != fingerprint(self.scope)
                    or not isinstance(state["generation"], str) or not state["generation"]
                    or type(state["revision"]) is not int or state["revision"] < 0
                    or type(state["rotation_page"]) is not int or state["rotation_page"] < 2
                    or not isinstance(state["pages"], list)
                    or type(state["next_page"]) is not int
                    or state["next_page"] != len(state["pages"]) + 1
                    or type(state["complete"]) is not bool):
                raise ValueError("列表检查点scope、版本或结构不匹配")
            _, complete = inspect_pages(state["pages"], self.scope)
            if complete != state["complete"]:
                raise ValueError("列表检查点完成标记不实")
            remaining(deadline)
            return state, token, ""
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            return self.fresh(), token, f"列表检查点不可用，本轮未使用，将按预算重新获取：{type(exc).__name__}"

    def save(self, state: dict, token: str | None, deadline: float | None) -> str:
        """CAS rejects any late writer; callers keep an explicit coverage gap."""
        remaining(deadline)
        data = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
        with _file_lock(self.lock_path, deadline):
            current = self.path.read_bytes() if self.path.exists() else None
            actual = hashlib.sha256(current).hexdigest() if current is not None else None
            if actual != token:
                raise ValueError("列表检查点已由其他执行更新，本轮未覆盖其进度")
            remaining(deadline)
            _atomic_write(self.path, data)
        return hashlib.sha256(data).hexdigest()

    def confirm(self, token: str | None, deadline: float | None) -> None:
        """Even a read-only cache reuse must not return an overtaken snapshot."""
        with _file_lock(self.lock_path, deadline):
            current = self.path.read_bytes() if self.path.exists() else None
            actual = hashlib.sha256(current).hexdigest() if current is not None else None
            if actual != token:
                raise ValueError("列表检查点已由其他执行更新，本轮未使用过时完成状态")
