"""应用上下文：把配置、存储、注册表、来源、模型与抽取器装配起来。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .capacity import CapacityGate
from .config import Settings
from .extraction import ExtractionService
from .llm import build_model
from .registry import load_registry
from .sources import build_source
from .storage import Store

# 取证线程池 join 等待上限：被放弃批次的工作线程是纯计算（不碰数据库），
# 关库前仍等待它们结束，避免"库里还有线程在用"；超时只告警不阻塞关闭。
INFLIGHT_JOIN_GRACE_SECONDS = 10.0


def _extend_registry_with_announcements(registry, settings) -> None:
    """把公告注册表里的主体并入业务注册表（仍然是显式注册，不是相似匹配）。

    公告来源的公司/项目不在受控语料里；不并进来的话需求理解无法把
    "当升科技"解析到规范对象。并的是注册表里显式登记过的主体，
    来源侧同样只认这份映射，两边一致。
    """
    mode = str(getattr(settings, "source_mode", "corpus") or "corpus").lower()
    if mode not in ("announcements", "announcement", "szse", "cninfo"):
        return
    from .announcement_source import load_registry as load_announcement_registry
    from .registry import derive_aliases
    from .sources import SourceUnavailable

    code_companies = {}
    for subject in load_announcement_registry(settings.announcement_registry):
        cid, code = subject.company_id, subject.code
        if code_companies.setdefault(code, cid) != cid:
            raise SourceUnavailable("公告注册表的公司标识与证券代码归属冲突")
        existing = registry.companies.get(cid)
        name = subject.company_name or cid
        aliases = derive_aliases(name)
        if existing and (name not in [existing["name"], *existing["aliases"]] and
                         existing["name"] not in aliases):
            raise SourceUnavailable(f"公告公司标识 {cid} 已被其他公司名称使用")
        if not existing:
            registry.companies[cid] = {"id": cid, "name": name, "aliases": aliases}
        for project in subject.projects:
            pid, name = project.get("project_id", ""), project.get("project_name", "")
            if not pid or not name:
                raise SourceUnavailable("公告项目必须提供非空标识与名称")
            existing = registry.projects.get(pid)
            if existing and (existing["company_id"] != cid or
                             name not in [existing["name"], *existing["aliases"]]):
                raise SourceUnavailable(f"公告项目标识 {pid} 的公司归属或项目名称冲突")
            if not existing:
                registry.projects[pid] = {"id": pid, "company_id": cid, "name": name,
                                          "aliases": derive_aliases(name)}


@dataclass
class AppContext:
    settings: Settings
    store: Store
    registry: Any
    source: Any
    model: Any
    extractor: ExtractionService
    # 取证阶段在途批次的线程池：登记在这里，直到最后一个工作线程真正结束
    # （完成回调关闭并移除）才释放，因此登记数始终反映尚未退出的工作，
    # close() 时统一 join——绝不放任后台写库或在库仍被使用时关库
    inflight_pools: list[Any] = field(default_factory=list)
    # 取证容量门：启动前原子预留剩余名额，线程真正结束后才释放，
    # 已占 1、上限 3 时最多再开 2，多个检查竞争也不会突破上限
    capacity_gate: CapacityGate = field(default_factory=CapacityGate)
    # 记忆后端（ReMe 本地 BM25）：同一进程/同一 owner 复用一个实例，
    # 由 close() 统一关闭；为 None 表示未启用或不可用
    memory_backend: Any = None
    _closed: bool = field(default=False, init=False, repr=False)

    @property
    def owner_id(self) -> str:
        return self.settings.owner_id

    @classmethod
    def load(cls, **overrides: Any) -> "AppContext":
        settings = Settings.load(**overrides)
        settings.ensure_dirs()
        store = Store(settings.db_path)
        try:
            registry = load_registry(
                (settings.corpus_dir / "index.json") if settings.corpus_dir else ""
            )
            _extend_registry_with_announcements(registry, settings)
            source = build_source(settings)
            model = build_model(settings)
            return cls(
                settings=settings, store=store, registry=registry, source=source,
                model=model, extractor=ExtractionService(model, registry),
            )
        except BaseException:
            # 初始化尚未返回上下文时，调用方还没有机会负责关闭。
            store.close()
            raise

    def describe_model(self) -> str:
        reason = getattr(self.model, "degraded_reason", "")
        return self.model.name + (f"（降级：{reason}）" if reason else "")

    def model_ready(self) -> bool:
        return self.model.name != "heuristic"

    def join_inflight_pools(self, grace: float = INFLIGHT_JOIN_GRACE_SECONDS) -> dict[str, Any]:
        """有界地等待取证线程池结束。

        被放弃批次的工作线程是纯计算（不碰数据库），但"库还被线程用着就关库"
        仍然要避免：这里在 grace 内轮询等待。线程仍在运行的池保留登记，
        不清除——如实报告 still_running，释放本身可观测；登记要到线程
        真正结束（完成回调已移除）后才为空。
        """
        deadline = time.monotonic() + max(0.0, grace)
        joined, still_running = 0, 0
        still_registered: list[Any] = []
        for pool in list(self.inflight_pools):
            pool.shutdown(wait=False)
            threads = getattr(pool, "_threads", None)
            if threads is None:
                joined += 1
                continue
            while any(t.is_alive() for t in list(threads)) and time.monotonic() < deadline:
                time.sleep(0.01)
            if any(t.is_alive() for t in list(threads)):
                still_running += 1
                still_registered.append(pool)   # 仍在运行：保留登记，不清除
            else:
                joined += 1
        # 只移除已结束的池；仍在运行的如实保留，供调用方观测与后续 join
        self.inflight_pools[:] = still_registered
        return {"joined": joined, "still_running": still_running}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            # 记忆后端要在关库之前关闭：它的关闭路径会写索引/摘要，
            # 不依赖业务库；顺序固定后不会出现"库已关还在用"的收尾竞态
            backend = self.memory_backend
            if backend is not None:
                close_failed = False
                try:
                    backend.close()
                except Exception:
                    close_failed = True
                if close_failed or str(getattr(backend, "status", "")).startswith("close_failed:"):
                    logging.getLogger(__name__).warning("记忆后端未正常关闭")
                self.memory_backend = None
            self.join_inflight_pools()
        finally:
            self.store.close()
