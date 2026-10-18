"""SZSE/CNI共享公告资料核心：显式主体、公共列表续接与可审计正文。

与独立取样入口 `announcement_sample.py` 的区别：这里产出的是业务层
`Document`，交给同一条链路使用——CheckService / QwenPaw 工具 /
`CheckToolkit` / 事实核验 / 提醒 / 调度都不需要知道材料来自公告还是语料。

范围与边界（如实声明）：
- 默认SZSE实现与CNI子类各自提供真实列表与来源身份，不猜证券归属；
- 公司与项目必须来自**显式注册映射**（registry），不按名称相似自动归属；
- 列表以公共checkpoint跨进程续页；每轮正常页请求受max_pages约束，
  恢复验证额外最多2次，全部仍受同一deadline；未到底持续标记覆盖缺口；
- 完整窗口按披露日选择最旧未读，完整缓存复核首屏/尾边界并有界轮转中间页，
  不声称绝对实时快照；发现漂移、坏缓存或重复页时刷新或保留覆盖缺口；
- 历史公告保留披露日期，不当作实时发现；来源重放与新在线获取分开；
- 提供 known_hashes 时，在配置的日期窗口内每调用轮转复核少量已读资料；
  游标日前的原URL修订也可到达，不变资料不占新增材料名额；
- 下载失败/解析失败/空文本/缺页分别记账，覆盖缺口交给业务层 incomplete 规则。
"""
from __future__ import annotations

import inspect
import json
import re
import time
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from .announcements import (Announcement, AnnouncementFetcher, _atomic_write,
                            _snapshot_pages, list_announcements, recheck_text_quality)
from .announcement_listing import (LISTING_VERSION, ListingCheckpoint, inspect_pages,
                                    page_record, _file_lock)
from .models import Document
from .sources import SourceUnavailable

SOURCE_ID = "szse-announcements"
POLICY_ID = "szse-public-v1"
MAX_PAGE_SIZE = 50
_STATE_LOCKS: dict[str, Any] = {}
_STATE_LOCKS_GUARD = Lock()


def _state_lock(path: Path):
    """同进程不同来源实例共享文件锁；锁内只读写小型轮转状态，不做网络I/O。"""
    key = str(path.resolve()).casefold()
    with _STATE_LOCKS_GUARD:
        return _STATE_LOCKS.setdefault(key, Lock())


def _valid_ages(entry: Any) -> dict[str, int]:
    """只保留合法预留序号；损坏条目不能让降级路径再次抛错。"""
    value = entry.get("last_reserved") if isinstance(entry, dict) else None
    if not isinstance(value, dict):
        return {}
    return {key: age for key, age in value.items()
            if isinstance(key, str) and type(age) is int and age >= 0}


def _merge_reservations(persisted: Any, local: Any) -> dict[str, Any]:
    """合并两份同scope进度：每份资料取最大预留序号，谁也不重置谁。"""
    merged = _valid_ages(persisted)
    for key, age in _valid_ages(local).items():
        if age > merged.get(key, -1):
            merged[key] = age
    local = local if isinstance(local, dict) else {}
    base = dict(persisted) if isinstance(persisted, dict) else {}
    base.update({key: value for key, value in local.items() if key != "last_reserved"})
    if merged:
        base["last_reserved"] = merged
    else:
        base.pop("last_reserved", None)
    return base


class AnnouncementSearchResult(list[Document]):
    """列表兼容结果；覆盖报告属于本次调用，不依赖来源实例的共享展示状态。"""

    def __init__(self, documents: list[Document], report: dict[str, Any], gap: str) -> None:
        super().__init__(documents)
        self.report = deepcopy(report)
        self.coverage_gap = gap


@dataclass
class SubjectMapping:
    """一个已注册的主体：证券代码 -> 公司 + 项目（显式注册，不做相似匹配）。"""

    code: str
    company_id: str
    company_name: str
    projects: list[dict[str, str]] = field(default_factory=list)

    @property
    def project_ids(self) -> list[str]:
        return [str(p.get("project_id") or "") for p in self.projects]

    def project_name(self, project_id: str) -> str:
        for p in self.projects:
            if str(p.get("project_id") or "") == project_id:
                return str(p.get("project_name") or "")
        return ""


def load_registry(path: str | Path) -> list[SubjectMapping]:
    """读取注册映射；文件缺失或格式错误都直接报错，不退回模糊匹配。"""
    p = Path(path)
    if not p.exists():
        raise SourceUnavailable(f"公告主体注册表不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SourceUnavailable(f"公告主体注册表无法解析：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("subjects"), list):
        raise SourceUnavailable(f"公告注册表必须包含 subjects 数组：{p}")
    out: list[SubjectMapping] = []
    for row, item in enumerate(data["subjects"], 1):
        if not isinstance(item, dict) or any(
                not isinstance(item.get(key), str) or not item[key].strip()
                for key in ("code", "company_id")):
            raise SourceUnavailable(f"公告注册表第 {row} 项缺少有效证券代码或公司标识")
        name, projects = item.get("company_name", ""), item.get("projects", [])
        if not isinstance(name, str) or not isinstance(projects, list):
            raise SourceUnavailable(f"公告注册表第 {row} 项名称或 projects 类型无效")
        if any(not isinstance(project, dict) or any(
                not isinstance(project.get(key), str) or not project[key].strip()
                for key in ("project_id", "project_name")) for project in projects):
            raise SourceUnavailable(f"公告注册表第 {row} 项的项目必须包含非空标识与名称")
        out.append(SubjectMapping(code=item["code"].strip(), company_id=item["company_id"].strip(),
            company_name=name.strip(), projects=[{key: project[key].strip()
                for key in ("project_id", "project_name")} for project in projects]))
    if not out:
        raise SourceUnavailable(f"公告主体注册表为空：{p}")
    return out


class AnnouncementSource:
    """公告资料来源：列表 -> 下载 -> 分页抽取 -> Document，逐条如实记账。"""

    source_id = SOURCE_ID
    policy_id = POLICY_ID
    supported_code_prefixes = ("00", "20", "30")

    def __init__(self, registry: list[SubjectMapping], out_dir: str | Path, *,
                 window_days: int = 365, page_size: int = 20, max_pages: int = 5,
                 policy_id: str | None = None,
                 list_fn: Callable[..., Any] | None = None,
                 fetcher: AnnouncementFetcher | None = None,
                 clock: Callable[[], date] | None = None,
                 recheck_limit: int = 1) -> None:
        if not registry:
            raise SourceUnavailable("公告来源没有注册任何主体")
        for subject in registry:
            if not isinstance(subject.code, str) or not re.fullmatch(r"[0-9]{6}", subject.code):
                raise SourceUnavailable("公告证券代码必须为6位ASCII数字")
            if self.supported_code_prefixes and not subject.code.startswith(self.supported_code_prefixes):
                raise SourceUnavailable(
                    f"公告来源 {self.source_id} 不支持证券代码 {subject.code}；"
                    f"支持前缀：{'、'.join(self.supported_code_prefixes)}")
        self.registry = registry
        self.out_dir = Path(out_dir)
        self.window_days = max(1, int(window_days))
        self.page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
        # 最多翻多少页：翻满仍没到底就记为截断，不声称"区间内已查完"
        self.max_pages = max(1, int(max_pages))
        self.policy_id = type(self).policy_id if policy_id is None else policy_id
        self._list = list_fn or list_announcements
        self._clock = clock or date.today
        self.fetcher = fetcher or AnnouncementFetcher(self.out_dir, clock=None)
        # 已成功的旧资料也可能原URL修订。每轮轮转复核少量已知资料，避免按
        # 日期游标永久跳过，也避免每次重新下载整个查询窗口。
        self.recheck_limit = max(1, int(recheck_limit))
        self.recheck_state_path = self.out_dir / "recheck-state.json"
        self._recheck_reservations: dict[str, dict[str, Any]] = {}
        self._cache_lock = Lock()
        self._docs: dict[str, Document] = {}
        self.last_report: dict[str, Any] = {}

    # ---------------- 主体解析（只认注册映射） ----------------
    def _subjects(self, company_id: str = "", project_id: str = "") -> list[SubjectMapping]:
        out = []
        for s in self.registry:
            if company_id and s.company_id != company_id:
                continue
            if project_id and project_id not in s.project_ids:
                continue
            out.append(s)
        return out

    def resolve(self, company_id: str = "", project_id: str = "") -> dict[str, Any]:
        """把业务主体解析到证券代码；没有注册映射时明确返回空，不猜。"""
        subjects = self._subjects(company_id, project_id)
        return {"codes": [s.code for s in subjects],
                "company_id": company_id, "project_id": project_id,
                "registered": bool(subjects)}

    @staticmethod
    def cursor_of(doc: Document) -> str:
        return f"{doc.published_at or ''}|{doc.doc_id or ''}"

    @staticmethod
    def after_cursor(since: str) -> tuple[str, str]:
        if not since:
            return ("", "")
        if "|" in since:
            d, doc_id = since.split("|", 1)
            return (d, doc_id)
        return (since, "")

    def _reserve_rechecks(self, company_id: str, project_id: str,
                          known: list[Announcement], count: int, *,
                          active_ids: set[str] | None = None, deadline: float | None = None
                          ) -> tuple[list[Announcement], str]:
        """最久未预留的已知资料先复核，调用方的不同known子集互不重置进度。

        完整列表才清理离窗材料；先持久化预留，再在锁外下载。写失败退化为
        实例内轮转并报覆盖缺口；退化时仍只读尊重已落盘的其他进程进度，
        不重复刚被别人预留的材料。预留后崩溃不算读完，后续仍会再次访问。
        """
        # 静态来源/授权/窗口各自轮转；完整窄窗口不能清理另一窗口的材料。
        # 滚动日期不入键，跨日仍可接续；旧缺身份的键保留但安全重走一次。
        scope = json.dumps([self.source_id, self.policy_id, self.window_days, company_id, project_id],
                           ensure_ascii=False)
        def reserve(entry: dict[str, Any]) -> tuple[list[Announcement], dict[str, Any]]:
            if not isinstance(entry, dict):
                raise ValueError("轮转状态条目无效")
            ages = entry.get("last_reserved", {})
            if not isinstance(ages, dict) or any(not isinstance(key, str) or type(value) is not int or value < 0
                                               for key, value in ages.items()):
                raise ValueError("资料预留序号无效")
            ages = {key: value for key, value in ages.items() if active_ids is None or key in active_ids}
            selected = sorted(known, key=lambda ann: (ages.get(ann.ann_id, 0), ann.publish_time, ann.ann_id))[:count]
            sequence = max(ages.values(), default=0)
            for ann in selected:
                sequence += 1
                ages[ann.ann_id] = sequence
            # 旧after字段保留为历史元数据，缺last_reserved时仅安全重走一次。
            return selected, {**entry, "source_id": self.source_id, "policy_id": self.policy_id,
                              "window_days": self.window_days, "company_id": company_id,
                              "project_id": project_id, "last_reserved": ages}

        with _state_lock(self.recheck_state_path):
            try:
                with _file_lock(self.recheck_state_path.with_suffix(".lock"), deadline):
                    state: dict[str, Any] = {"version": 1, "scopes": {}}
                    if self.recheck_state_path.exists():
                        state = json.loads(self.recheck_state_path.read_text(encoding="utf-8"))
                    if not isinstance(state, dict) or state.get("version") != 1 or not isinstance(
                            state.get("scopes"), dict):
                        raise ValueError("轮转状态格式或版本无效")
                    selected, entry = reserve(state["scopes"].get(scope, {}))
                    state["scopes"][scope] = entry
                    _atomic_write(self.recheck_state_path,
                                  json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))
                self._recheck_reservations[scope] = entry
                return selected, ""
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                # 本轮不写状态，但仍可只读已落盘进度：替换是原子的，无锁读
                # 也不会看到半份JSON。这样超时降级不会重复别的进程刚预留的
                # 材料；读不到就退回实例内轮转，缺口照旧明确上报。
                selected, entry = reserve(_merge_reservations(
                    self._persisted_reservation(scope), self._recheck_reservations.get(scope, {})))
                self._recheck_reservations[scope] = entry
                return selected, f"复核轮转状态未能持久化，仅本实例内轮转：{type(exc).__name__}: {exc}"

    def _persisted_reservation(self, scope: str) -> dict[str, Any]:
        """只读一份已落盘的scope进度；失败一律当没有，不在降级路径里再抛错。"""
        try:
            state = json.loads(self.recheck_state_path.read_text(encoding="utf-8"))
            entry = state["scopes"].get(scope) if isinstance(state, dict) and state.get(
                "version") == 1 and isinstance(state.get("scopes"), dict) else None
            return entry if isinstance(entry, dict) else {}
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return {}

    # ---------------- 公共列表续接 ----------------
    def _list_subject(self, subject: SubjectMapping, start: str, until: str,
                      deadline: float | None) -> tuple[list[Announcement], dict[str, Any], list[str]]:
        scope = {"source_id": self.source_id, "policy_id": self.policy_id,
                 "code": subject.code, "start": start, "until": until,
                 "page_size": self.page_size, "listing_version": LISTING_VERSION}
        cache = ListingCheckpoint(self.out_dir, scope)
        state, token, load_error = cache.load(deadline)
        errors = [load_error] if load_error else []
        report: dict[str, Any] = {
            "code": subject.code, "new_page_requests": 0, "validation_requests": 0,
            "rotation_requests": 0, "validated_pages": [], "rotation_page": None,
            "cached_pages_before": len(state["pages"]), "saved_pages": len(state["pages"]),
            "resumed_from": state["next_page"], "next_page": state["next_page"],
            "generation": state["generation"], "complete": False, "made_progress": False,
            "cache_persisted": not load_error, "stop_reason": "page_budget", "reset_reason": "",
            "refresh_scope": "首屏/尾边界；完整缓存每轮另核一个中间页，不是绝对实时快照",
        }
        cache_boundaries_verified = not state["pages"]
        persisted_pages = len(state["pages"])
        persisted_generation = state["generation"]

        def fetch(number: int, *, validation: bool = False, rotation: bool = False):
            timeout = _remaining(deadline)
            key = ("validation_requests" if validation else
                   "rotation_requests" if rotation else "new_page_requests")
            report[key] += 1
            if rotation:
                report["rotation_page"] = number
            try:
                items = _call(self._list, subject.code, start, until, limit=self.page_size,
                              page_num=number, timeout=timeout)
            except Exception as exc:
                raise SourceUnavailable(f"{type(exc).__name__}: {exc}") from exc
            # A late response cannot write a checkpoint or become a valid page.
            _remaining(deadline)
            return page_record(items, number)

        def persist() -> None:
            nonlocal token, persisted_pages, persisted_generation
            _, state["complete"] = inspect_pages(state["pages"], scope)
            state["next_page"] = len(state["pages"]) + 1
            state["revision"] += 1
            token = cache.save(state, token, deadline)
            persisted_pages = len(state["pages"])
            persisted_generation = state["generation"]
            report["cache_persisted"] = True

        def refresh(head: dict, why: str) -> None:
            nonlocal state
            inspect_pages([head], scope)
            state = cache.fresh()
            state["pages"] = [head]
            report["reset_reason"] = why
            persist()

        try:
            if state["pages"]:
                head = fetch(1, validation=True)
                report["validated_pages"].append(1)
                if head["fingerprint"] != state["pages"][0]["fingerprint"]:
                    refresh(head, "首屏或总数变化，从头刷新")
                elif len(state["pages"]) > 1:
                    boundary = len(state["pages"])
                    tail = fetch(boundary, validation=True)
                    report["validated_pages"].append(boundary)
                    if tail["fingerprint"] != state["pages"][-1]["fingerprint"]:
                        refresh(head, "续接边界变化，从头刷新")
                cache_boundaries_verified = True
                if state["complete"] and len(state["pages"]) > 2:
                    # Middle-page checks use the normal page-request allowance,
                    # leaving the extra validation allowance bounded by two.
                    number = 2 + (state["rotation_page"] - 2) % (len(state["pages"]) - 2)
                    middle = fetch(number, rotation=True)
                    if middle["fingerprint"] != state["pages"][number - 1]["fingerprint"]:
                        refresh(head, "轮转中间页变化，从头刷新")
                    else:
                        state["rotation_page"] = number + 1
                        persist()

            while not state["complete"] and (
                    report["new_page_requests"] + report["rotation_requests"] < self.max_pages):
                if state["pages"] and not _accepts(self._list, "page_num"):
                    break
                record = fetch(len(state["pages"]) + 1)
                candidate = state["pages"] + [record]
                inspect_pages(candidate, scope)
                # Plain lists retain identity de-duplication, but a server that
                # repeats a whole full page cannot grow the checkpoint forever.
                if state["pages"] and record["items"] and any(
                        record["items"] == prior["items"] for prior in state["pages"]):
                    raise ValueError("列表重复整页且没有进展，不能确认窗口完整")
                state["pages"] = candidate
                persist()
                report["made_progress"] = True
            cache.confirm(token, deadline)
            report["stop_reason"] = "complete" if state["complete"] else "page_budget"
        except Exception as exc:
            report["stop_reason"] = ("source_error" if isinstance(exc, SourceUnavailable)
                                      else "deadline" if isinstance(exc, TimeoutError)
                                      else "checkpoint_or_page_error")
            report["cache_persisted"] = False
            label = "列表获取失败" if isinstance(exc, SourceUnavailable) else "列表续接校验失败"
            errors.append(f"{subject.code} {label}：{type(exc).__name__}: {exc}")

        # 保留已有报告键；它表示缓存所需的首屏及尾边界均已核对。
        report.update(saved_pages=persisted_pages, next_page=persisted_pages + 1,
                      generation=persisted_generation, head_verified=cache_boundaries_verified,
                      complete=state["complete"] and not errors)
        # Structurally valid public cache metadata can count deferred rechecks.
        # Until the head is verified it cannot authorize document downloads.
        documents = inspect_pages(state["pages"], scope)[0]
        return documents, report, errors

    # ---------------- 取数 ----------------
    def search(self, company_id: str = "", project_id: str = "", since: str = "",
               limit: int = 20, timeout: float | None = None,
               known_hashes: dict[str, str] | None = None) -> AnnouncementSearchResult:
        self.last_report = {"note": "本轮公告查询尚未完成", "window_complete": False}
        deadline = time.monotonic() + max(0.0, timeout) if timeout is not None else None
        limit = max(0, int(limit))
        known_hashes = dict(known_hashes) if known_hashes is not None else None
        subjects = self._subjects(company_id, project_id)
        if not subjects:
            # 未注册主体：明确无材料，不冒充"查过且没有变化"
            report = {"codes": [], "listed": 0, "returned": 0,
                      "by_status": {}, "gaps": [], "truncated": False,
                      "note": "该主体未在公告注册表里，未查询"}
            self.last_report = report
            return AnnouncementSearchResult([], report, self.coverage_gap(report))
        since_date, _ = self.after_cursor(since)
        today = self._clock()
        window_start = (today - timedelta(days=self.window_days)).isoformat()
        # 业务层提供已读hash时，日期游标只记录新材料进度，不能排除窗口内修订。
        # 不提供hash的旧调用保留日期起点，但仍包含游标当天（随机ID无时间顺序）。
        start = window_start if known_hashes is not None else (since_date or window_start)
        until = today.isoformat()
        api_page = self.page_size

        listed: list[Announcement] = []
        errors: list[str] = []
        truncated = False
        pages_used = 0
        # 接口倒序返回，游标却向前推进。必须先取到底才能挑出真正最旧的一批。
        window_complete = True
        listing_reports = []
        for subject in subjects:
            announcements, listing, listing_errors = self._list_subject(subject, start, until, deadline)
            listed.extend(announcements)
            listing_reports.append(listing)
            errors.extend(listing_errors)
            pages_used = max(pages_used, listing["saved_pages"])
            if not listing["complete"]:
                window_complete = False
                truncated = True

        # 去重：同一份披露可能重复出现在多页/多代码里，按 ann_id 只取一次
        seen: set[str] = set()
        unique: list[Announcement] = []
        for ann in listed:
            if ann.ann_id in seen:
                continue
            seen.add(ann.ann_id)
            unique.append(ann)
        unique.sort(key=lambda a: (a.publish_time or "", a.ann_id or ""))

        # 列表窗口只说明“哪些披露已经列到”，不等于本轮重新下载了全部历史资料。
        # 已读hash由事项业务层传入；已知资料有界复核，未知资料不按随机ID水位排除。
        outside = [a for a in unique if not start <= a.publish_time <= until]
        if outside:
            errors.append(f"列表包含 {len(outside)} 份查询窗口外公告，已过滤但不能确认窗口覆盖完整")
            window_complete = False
            affected = {ann.code for ann in outside}
            for listing in listing_reports:
                if listing["code"] in affected:
                    listing["complete"] = False
                    listing["stop_reason"] = "source_window_error"
        unique = [a for a in unique if start <= a.publish_time <= until]

        rechecks: list[Announcement] = []
        recheck_state_status = "unused"
        known = [a for a in unique if known_hashes is not None and a.ann_id in known_hashes]
        if known and limit:
            count = min(len(known), self.recheck_limit, limit)
            rechecks, state_error = self._reserve_rechecks(company_id, project_id, known, count,
                active_ids={ann.ann_id for ann in unique} if window_complete and not errors else None,
                deadline=deadline)
            recheck_state_status = "degraded" if state_error else "persisted"
            if state_error:
                errors.append(state_error)
        unseen = [a for a in unique if known_hashes is None or a.ann_id not in known_hashes]
        # 先复核已预留的少量旧材料，修订进入正常返回；不变hash不消耗新增限额。
        candidates = (rechecks + unseen if (window_complete or errors) and all(
            listing["head_verified"] for listing in listing_reports) else [])

        docs: list[Document] = []
        by_status: dict[str, int] = {}
        gaps: list[dict[str, Any]] = []
        downloads = 0
        unchanged = 0
        rechecked = 0
        attempted = 0
        for ann in candidates:
            if len(docs) >= limit:
                break
            subject = next(s for s in subjects if s.code == ann.code)
            try:
                remaining = _remaining(deadline)
                attempted += 1
                if known_hashes is not None and ann.ann_id in known_hashes:
                    rechecked += 1
                result = recheck_text_quality(_call(self.fetcher.fetch, ann, timeout=remaining))
                _remaining(deadline)  # 兼容注入式fetcher，也不准入任何迟到解析/落盘结果。
            except Exception as exc:
                gaps.append({"doc_id": ann.ann_id, "title": ann.title,
                             "reason": f"取证失败：{type(exc).__name__}: {exc}"})
                continue
            downloads += int(bool(result.pdf_path or result.downloaded_bytes or
                                  result.status in ("ok", "partial", "empty_text", "parse_failed", "text_unusable")))
            try:
                self.fetcher.append_index(result)
            except OSError as exc:
                reason = f"公告取证索引写入失败：{type(exc).__name__}: {exc}"
                self.last_report = {
                    "codes": [s.code for s in subjects], "listed": len(unique), "returned": 0,
                    "attempted": attempted, "downloaded": downloads, "window_complete": False,
                    "failure_category": "index_write_error", "failed_doc_id": ann.ann_id,
                    "note": reason, "errors": [reason],
                }
                raise  # 查询失败仍按原异常交上层重试，不能伪装成空材料。
            by_status[result.status] = by_status.get(result.status, 0) + 1
            if result.status in ("ok", "partial"):
                content = result.extracted_text() if result.page_states else ""
                if not content and result.text_path:
                    try:
                        content = Path(result.text_path).read_text(encoding="utf-8")
                    except OSError:
                        content = ""
                if not content.strip():
                    gaps.append({"doc_id": ann.ann_id, "title": ann.title,
                                 "reason": "正文文件缺失或为空，未当作读取成功"})
                    continue
                doc = Document(
                    doc_id=ann.ann_id, source_id=self.source_id, policy_id=self.policy_id,
                    company_id=subject.company_id,
                    company_name=subject.company_name or ann.name,
                    project_id=project_id,
                    project_name=subject.project_name(project_id),
                    title=ann.title, doc_type="announcement",
                    published_at=ann.publish_time, url=ann.pdf_url, content=content,
                    coverage_complete=result.status == "ok",
                    coverage_note=result.error if result.status != "ok" else "",
                )
                with self._cache_lock:
                    self._docs[doc.doc_id] = doc.model_copy(
                        update={"project_id": "", "project_name": ""}, deep=True)
                if result.status == "ok" and (known_hashes or {}).get(doc.doc_id) == doc.document_hash:
                    unchanged += 1
                    continue
                docs.append(doc)
                if result.status == "partial":
                    gaps.append({"doc_id": doc.doc_id, "title": ann.title,
                                 "reason": result.error or "部分页未读出",
                                 "review_pages": result.meta.get("review_pages", [])})
            else:
                gaps.append({"doc_id": ann.ann_id, "title": ann.title,
                             "reason": f"{result.status}：{result.error}",
                             "review_pages": result.meta.get("review_pages", [])})

        docs.sort(key=lambda d: (d.published_at or "", d.doc_id or ""))
        docs = docs[:limit]

        report = {
            "codes": [s.code for s in subjects], "since": since or "",
            "window": [start, until], "api_page_size": api_page,
            "pages_used": pages_used, "max_pages": self.max_pages,
            "listing_progress": listing_reports,
            "new_page_requests": sum(r["new_page_requests"] for r in listing_reports),
            "listing_validation_requests": sum(r["validation_requests"] for r in listing_reports),
            "listing_rotation_requests": sum(r["rotation_requests"] for r in listing_reports),
            "listed": len(unique), "downloaded": downloads, "returned": len(docs),
            "unchanged": unchanged,
            "attempted": attempted, "rechecked": rechecked,
            "recheck_candidates": len(known), "recheck_limit": self.recheck_limit,
            "recheck_state_status": recheck_state_status,
            "revalidation_deferred": max(0, len(known) - rechecked),
            "revalidation_mode": "bounded_rotation" if known_hashes is not None else "no_known_hashes",
            "by_status": by_status, "gaps": gaps, "truncated": truncated,
            "window_complete": window_complete, "errors": errors, "online": True,
        }
        self.last_report = report
        if errors and not docs and not listed:
            # 先更新失败报告，不能让 coverage_gap 仍看到上轮成功。
            # 证券归属不符是可审查的覆盖缺口；真正列表不可用才抛错。
            if any("列表获取失败" in error for error in errors):
                raise SourceUnavailable("；".join(errors))
        return AnnouncementSearchResult(docs, report, self.coverage_gap(report))

    def get(self, doc_id: str, timeout: float | None = None) -> Document:
        with self._cache_lock:
            if doc_id in self._docs:
                document = self._docs[doc_id].model_copy(deep=True)
                bad = [p for p in _snapshot_pages(document.content) if p.status == "quality_failed"]
                if bad:
                    raise SourceUnavailable(f"旧公告缓存正文编码质量不可用，页码 {[p.page for p in bad]}；"
                                            f"请复核原PDF {document.url}#page={bad[0].page}")
                return document
        raise SourceUnavailable(f"公告来源没有这份材料：{doc_id}")

    # ---------------- 覆盖缺口 ----------------
    def coverage_gap(self, report: dict[str, Any] | None = None) -> str:
        """返回本轮来源覆盖不完整的说明；完整时返回空串。

        业务层据此按 incomplete 收尾（不写成功水位、安排重试），
        而不是把"只取到一部分"说成"已查完"。
        """
        report = self.last_report if report is None else report
        # 主体没注册：来源根本没去查，不能让业务层按"查过且没有新材料"收尾
        note = str(report.get("note") or "")
        if note:
            return note
        parts: list[str] = []
        if report.get("truncated"):
            parts.append(
                f"列表窗口尚未完整（已保存 {report.get('pages_used')} 页，"
                f"本轮最多新增 {report.get('max_pages')} 页，每页 {report.get('api_page_size')} 条，"
                f"命中 {report.get('listed')} 条），区间内还有未取到或未核实的公告，后续按检查点续接")
        gaps = list(report.get("gaps") or [])
        if gaps:
            preview = "；".join(f"{g.get('title', '')[:24]}: {str(g.get('reason'))[:60]}"
                                for g in gaps[:3])
            parts.append(f"{len(gaps)} 份公告下载/解析不完整或失败（{preview}）")
        errors = list(report.get("errors") or [])
        if errors:
            parts.append("；".join(str(e)[:80] for e in errors[:2]))
        return "；".join(parts)

    def describe(self) -> dict[str, Any]:
        return {"source_id": self.source_id, "policy_id": self.policy_id,
                "out_dir": str(self.out_dir), "window_days": self.window_days,
                "page_size": self.page_size, "recheck_limit": self.recheck_limit,
                "recheck_state_path": str(self.recheck_state_path),
                "registered": [{"code": s.code, "company_id": s.company_id,
                                "projects": s.project_ids} for s in self.registry],
                "last_report": deepcopy(self.last_report)}


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("公告取数预算已耗尽")
    return seconds


def _accepts(fn: Callable[..., Any], name: str) -> bool:
    parameters = inspect.signature(fn).parameters
    return name in parameters or any(p.kind == p.VAR_KEYWORD for p in parameters.values())


def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """兼容注入的旧接口；不把接口内部 TypeError 当成签名不兼容再执行一次。"""
    parameters = inspect.signature(fn).parameters
    if any(p.kind == p.VAR_KEYWORD for p in parameters.values()):
        return fn(*args, **{k: v for k, v in kwargs.items() if v is not None})
    return fn(*args, **{k: v for k, v in kwargs.items()
                       if v is not None and k in parameters})


def build_announcement_source(settings, *, source_class=AnnouncementSource) -> AnnouncementSource:
    """按配置构造公告来源；未配置注册表时明确报错，不静默退回受控语料。"""
    registry_path = getattr(settings, "announcement_registry", None) or \
        (Path(settings.root) / "data" / "announcements" / "registry.json")
    out_dir = getattr(settings, "announcement_dir", None) or \
        (Path(settings.root) / "data" / "announcements")
    return source_class(
        load_registry(registry_path), out_dir,
        window_days=int(getattr(settings, "announcement_window_days", 365) or 365),
        page_size=int(getattr(settings, "announcement_page_size", 20) or 20),
        recheck_limit=int(getattr(settings, "announcement_recheck_limit", 1) or 1),
    )
