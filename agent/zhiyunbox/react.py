"""有界 plan -> tool -> observation 循环（Agent 工具调用层）。

与固定业务路径的分工：
- 确定操作（新建、纠正、停止、确认、结果提交）走 services 的固定路径，
  模型只能提出候选，能不能执行由业务层按 owner、范围、版本与确认内容决定。
- 检索、阅读与补查由本模块的有界循环驱动：模型每轮只选一个工具和参数，
  参数用 Pydantic 校验，执行结果作为 Observation 回到下一轮，
  直到判定明确、预算耗尽或模型主动停止。

模型不能越过业务层：owner、权限域与执行代次一律由本层注入，
工具入参里出现的 owner/lease_generation 等字段会被丢弃而不是采信。
"""
from __future__ import annotations

import contextlib
import copy
import inspect
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from pydantic import BaseModel, ValidationError

from .ids import new_id
from .llm import ModelError
from .deadline import DeadlineExceeded, call_within_budget, io_timeout
from .models import Document, Evidence, now_iso
from .rules import materialize_event, verify_candidate_fact, build_fingerprint
from .income_assertions import _canonical_wan, _same_amount
from .tools import TOOLS

TOOL_PLAN_SYSTEM = """你是智云盒 Agent 的工具规划器（有界 ReAct）。

每一轮只从下面工具里选一个，并给出参数。参数必须来自 Observation，不要编造。
无法继续推进或已经查清时，输出 {"stop":"原因"} 结束循环。

只输出 JSON：
{"action":{"tool":"工具名","arguments":{...}}}
或 {"action":{"stop":"原因"}}
"""

STOP = "stop"


class ToolRejected(Exception):
    """模型选了不在允许范围内的工具，或参数没通过结构校验。"""


@dataclass
class ToolSpec:
    name: str
    input_model: type[BaseModel]
    handler: Callable[[BaseModel, dict[str, Any]], dict[str, Any]]
    writes: bool = False
    description: str = ""


@dataclass
class ToolCall:
    tool: str
    arguments: dict[str, Any]
    ok: bool
    observation: dict[str, Any] = field(default_factory=dict)
    error: str = ""


@dataclass
class LoopResult:
    calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = ""
    exhausted_reason: str = ""
    state: dict[str, Any] = field(default_factory=dict)
    # 框架侧（QwenPaw）原始轨迹：保留 elapsed/runtime 等字段；为 None 时
    # 由 calls 派生，自建循环的行为不变
    raw_trace: list[dict[str, Any]] | None = None

    def trace(self) -> list[dict[str, Any]]:
        if self.raw_trace is not None:
            return list(self.raw_trace)
        return [{"tool": c.tool, "arguments": c.arguments, "ok": c.ok,
                 "error": c.error, "observation_keys": sorted(c.observation)}
                for c in self.calls]


class ToolRegistry:
    """工具注册表：入参与结构化结果都由 Pydantic 定义，JSON Schema 从模型派生。"""

    def __init__(self, specs: Sequence[ToolSpec]) -> None:
        self.specs: dict[str, ToolSpec] = {s.name: s for s in specs}

    def names(self) -> list[str]:
        return list(self.specs)

    def schemas(self, allowed: Sequence[str] | None = None) -> list[dict[str, Any]]:
        out = []
        for name, spec in self.specs.items():
            if allowed is not None and name not in allowed:
                continue
            out.append({"name": name, "description": spec.description,
                        "writes_state": spec.writes,
                        "parameters": spec.input_model.model_json_schema()})
        return out

    def validate(self, name: str, arguments: dict[str, Any]) -> BaseModel:
        if name not in self.specs:
            raise ToolRejected(f"未注册的工具：{name}")
        try:
            return self.specs[name].input_model.model_validate(arguments or {})
        except ValidationError as exc:
            raise ToolRejected(f"参数未通过 {name} 的结构校验：{exc.errors()[:2]}") from exc


def retrieval_phase_complete(state: dict[str, Any], trace: list[dict[str, Any]]) -> bool:
    """只读取证可以结束；这不是业务判定或提交授权。

    必须证明本阶段真正查询过，且查询窗口内材料均经业务工具成功读取。
    空来源查询是有效完成；空状态、历史 fetch_done、预算内的部分提交不是。
    """
    if any(state.get(key) for key in ("_halt", "fetch_error", "incomplete", "_budget_stop",
                                       "coverage_gap", "pending_documents", "unfinished_documents")):
        return False
    if not trace or any(not call.get("ok") or call.get("error") for call in trace):
        return False
    if not any(call.get("tool") == "fetch_disclosures" for call in trace):
        return False
    report = state.get("source_report") or {}
    if (report.get("errors") or report.get("gaps") or report.get("truncated")
            or report.get("window_complete") is False):
        return False
    states = state.get("document_states") or {}
    if any(entry.get("status") in ("extract_failed", "extract_partial", "source_partial")
           or entry.get("error") for entry in states.values()):
        return False
    if unread_document_ids(state):
        return False
    return True


def unread_document_ids(state: dict[str, Any]) -> set[str]:
    """Unread means a missing successful receipt, not merely a nonempty queue."""
    documents = {doc.doc_id: doc for doc in state.get("window_docs") or []}
    required = set(documents)
    required.update(item.get("doc_id") for item in state.get("fetched") or [])
    required.discard(None)
    required.discard("")
    done = set(state.get("done_doc_ids") or [])
    states = state.get("document_states") or {}
    missing = set()
    for doc_id in required:
        entry = states.get(doc_id) or {}
        coverage = entry.get("read_coverage") or {}
        if (doc_id not in done or entry.get("status") != "extracted" or entry.get("error")
                or not getattr(documents.get(doc_id), "coverage_complete", True)
                or (coverage and (coverage.get("complete") is not True or coverage.get("error")))):
            missing.add(doc_id)
    pending = {getattr(doc, "doc_id", doc if isinstance(doc, str) else "")
               for doc in state.get("pending_documents") or []}
    return (missing | (pending - {""})
            | {str(doc_id) for doc_id in state.get("unfinished_documents") or [] if doc_id})


def body_read_progress(doc: Document, project_id: str, prior: dict[str, Any],
                       coverage: dict[str, Any], checkpoint: dict[str, Any]) -> dict[str, Any] | None:
    """证明同一原文/抽取语义的连续前缀新增；重置与未知覆盖不能取得续读资格。"""
    old = prior.get("checkpoint") or {}
    identity = {"doc_hash": doc.document_hash, "project_id": project_id,
                "model": coverage.get("model")}
    if (coverage.get("resume_valid") is not True or not identity["model"]
            or type(checkpoint.get("version")) is not int or checkpoint["version"] <= 0
            or any(coverage.get(k) != v or checkpoint.get(k) != v for k, v in identity.items())
            or (prior.get("status") == "extract_partial" and not old)
            or (old and (any(old.get(k) != v for k, v in identity.items())
                         or old.get("version") != checkpoint.get("version")))):
        return None
    previous = old.get("spans", [])
    spans = coverage.get("spans")
    if (not isinstance(previous, list) or coverage.get("initial_spans") != previous
            or not isinstance(spans, list) or spans[:len(previous)] != previous
            or len(spans) <= len(previous) or checkpoint.get("spans") != spans):
        return None
    end = 0
    for span in spans:
        if (not isinstance(span, list) or len(span) != 2
                or any(type(n) is not int for n in span)
                or not 0 <= span[0] <= end < span[1] <= len(doc.content)):
            return None
        end = span[1]
    if coverage.get("next_offset") != end or checkpoint.get("next_offset") != end:
        return None
    return {**identity, "version": checkpoint.get("version"),
            "from_offset": previous[-1][1] if previous else 0, "next_offset": end}


class ToolLoop:
    """有界循环：轮数、工具调用数、总时长与单工具时长都真正约束执行。"""

    def __init__(self, ctx, budget, registry: ToolRegistry,
                 allowed: Sequence[str], state: dict[str, Any] | None = None) -> None:
        self.ctx = ctx
        self.budget = budget
        self.registry = registry
        self.allowed = set(allowed)
        self.state: dict[str, Any] = state or {}
        self.result = LoopResult()

    # ---------------- 规划 ----------------
    def _io_timeout(self) -> float:
        """一次外部调用的截止时间 = min(单次时限, 剩余总时限)。"""
        per_tool = float(getattr(self.ctx.settings, "max_tool_seconds", 30.0))
        return io_timeout(self.budget, per_tool)

    def _budget_incomplete(self, reason: str) -> dict[str, Any]:
        """预算内没能完成外部调用：记下原因并让循环停止。

        不用离线规划器把没做完的事假装做完——模型路径超时与"模型不可用"
        是两回事：后者走降级规划，本轮按未完成收尾并安排重试。
        超时的调用结果已经被截止时间机制丢弃，晚回也不具写入权。
        """
        self.state["incomplete"] = reason
        return {"fallback": True, "budget_incomplete": True, "error": reason}

    def _plan(self, goal: str) -> dict[str, Any]:
        schemas = self.registry.schemas(sorted(self.allowed))
        prompt = (
            f"目标：{goal}\n"
            f"当前状态：{json.dumps(_brief(self.state), ensure_ascii=False)}\n"
            f"最近 Observation：{json.dumps(self._last_observation(), ensure_ascii=False)}"
        )
        timeout = self._io_timeout()
        planner = getattr(self.ctx.model, "plan_tool_call", None)
        if callable(planner):
            if timeout <= 0:
                return self._budget_incomplete(
                    f"发起模型规划前剩余预算不足：{self.budget.exhausted_reason or '总时限已用尽'}")
            try:
                # 调用前查剩余预算、实际 I/O 拿截止时间：超时未返回的结果
                # 直接丢弃，不会在晚回时被当成本轮动作
                self.state["_planner_requests"] = self.state.get("_planner_requests", 0) + 1
                action = call_within_budget(planner, TOOL_PLAN_SYSTEM, prompt, schemas,
                                            timeout=timeout)
            except DeadlineExceeded as exc:
                return self._budget_incomplete(f"模型规划未在预算内完成：{exc}")
            except Exception as exc:
                return self._planning_failure(exc)
            normalized = _normalize_action(action)
            if normalized is not None:
                return normalized
            return {"fallback": True, "error": "模型没有选择工具"}
        # 没有 Tool Calling 能力的模型退化为 JSON 规划，链路不断但方式不同
        if timeout <= 0:
            return self._budget_incomplete(
                f"发起模型规划前剩余预算不足：{self.budget.exhausted_reason or '总时限已用尽'}")
        try:
            self.state["_planner_requests"] = self.state.get("_planner_requests", 0) + 1
            payload = call_within_budget(self.ctx.model.complete_json, TOOL_PLAN_SYSTEM,
                                         prompt, timeout=timeout)
        except DeadlineExceeded as exc:
            return self._budget_incomplete(f"模型规划未在预算内完成：{exc}")
        except Exception as exc:
            return self._planning_failure(exc)
        if not isinstance(payload, dict):
            return {"fallback": True, "error": "模型返回的不是对象"}
        normalized = _normalize_action(payload)
        if normalized is not None:
            return normalized
        return {"fallback": True, "error": "模型没有给出可执行动作"}

    def _planning_failure(self, exc: Exception) -> dict[str, Any]:
        error = f"模型规划失败：{exc}"
        failure = {"error": error, "category": getattr(exc, "category", type(exc).__name__),
                   "model": getattr(self.ctx.model, "name", ""),
                   "model_name": getattr(self.ctx.model, "model", "")}
        self.state.setdefault("_planner_failures", []).append(failure)
        if isinstance(exc, ModelError):
            self.state["incomplete"] = error
            return {"fallback": True, "planning_incomplete": True, "error": error}
        return {"fallback": True, "error": error}

    def _last_observation(self) -> dict[str, Any]:
        if not self.result.calls:
            return {}
        last = self.result.calls[-1]
        return {"tool": last.tool, "ok": last.ok, "error": last.error, **last.observation}

    # ---------------- 执行 ----------------
    def run(self, goal: str, planner: Callable[[dict[str, Any], "ToolLoop"], dict[str, Any]] | None = None
            ) -> LoopResult:
        """planner 为离线确定性规划器；模型不可用时用它兜底，不是"模型已接通"。"""
        while self.budget.can_round():
            self.budget.rounds += 1
            action = self._plan(goal)
            used_model = True
            if action.get("fallback") or not self._action_ok(action):
                used_model = False
                if action.get("budget_incomplete") or action.get("planning_incomplete"):
                    # 模型路径超出预算：本轮按未完成收尾。晚回的规划结果
                    # 没有写入权，也不用离线规划器把没做完的事假装做完
                    self.result.exhausted_reason = str(action.get("error") or "预算不足")
                    break
                if planner is None:
                    self.result.stop_reason = f"模型未提供可行动作且无离线规划器：{action.get('error')}"
                    break
                self.state.setdefault("_offline_planning_reasons", []).append(
                    str(action.get("error") or "模型未提供可执行动作"))
                action = planner(self.state, self)
            if not self._action_ok(action):
                self.result.stop_reason = "规划器未给出可行动作"
                break

            if action.get("stop"):
                self.result.stop_reason = str(action["stop"])
                break
            name = str(action.get("tool") or "")
            raw_args = dict(action.get("arguments") or {})
            # 模型不能指定归属与执行代次
            for forbidden in ("owner_id", "lease_generation", "lease_owner", "generation"):
                raw_args.pop(forbidden, None)

            # 工具调用预算：调用前准入，超限就停，不假装继续查
            if not self.budget.can_call():
                self.result.exhausted_reason = self.budget.exhausted_reason
                break
            self.budget.note_call()
            started = time.monotonic()
            call = ToolCall(tool=name, arguments=raw_args, ok=False)
            try:
                if name not in self.allowed:
                    raise ToolRejected(f"该阶段不允许调用 {name}")
                args = self.registry.validate(name, raw_args)
                call.observation = self.registry.specs[name].handler(args, self.state) or {}
                call.ok = True
            except ToolRejected as exc:
                call.error = str(exc)
            except Exception as exc:
                call.error = f"{type(exc).__name__}: {exc}"
            # 单工具时限：超时的调用记入未完成范围，循环不等旧结果晚回
            if not self.budget.note_tool_elapsed(time.monotonic() - started):
                call.observation.setdefault("timeout", True)
                self.result.calls.append(call)
                self.result.exhausted_reason = self.budget.exhausted_reason
                break
            call.observation.setdefault("_planner", "model" if used_model else "offline")
            self.result.calls.append(call)
            if retrieval_phase_complete(self.state, self.result.trace()):
                self.result.stop_reason = "本阶段材料已完整取证，交回业务层复算三态"
                break
            if self.state.get("_halt"):
                # 准入失败（执行代次/规则版本已变化）：立即停止本轮取证，
                # 不再继续取数阅读，也不把后续结果当成本轮结论
                self.result.stop_reason = str(self.state["_halt"])
                break
            if self.state.get("incomplete"):
                # 取数/读取未在预算内完成：停止本轮取证，按未完成收尾，
                # 不把没取到的材料显示成"没有新材料"
                self.result.exhausted_reason = str(self.state["incomplete"])
                break
            if not call.ok and not self.budget.can_round():
                self.result.exhausted_reason = self.budget.exhausted_reason
                break
        if not self.result.stop_reason and not self.result.exhausted_reason:
            self.result.exhausted_reason = self.budget.exhausted_reason or "达到轮数上限"
        self.result.state = self.state
        return self.result

    def _action_ok(self, action: Any) -> bool:
        return isinstance(action, dict) and bool(action.get("tool") or action.get("stop"))


def _normalize_action(payload: Any) -> dict[str, Any] | None:
    """归一化模型给出的动作。

    真实 Tool Calling 客户端返回 {"action": {"tool": ..., "arguments": ...}}，
    JSON 规划可能直接给 {"tool": ...} 或包一层 "action"；两种形状都接受，
    取不到 tool/stop 就返回 None 让调用方走降级。
    """
    if not isinstance(payload, dict):
        return None
    inner = payload.get("action")
    if isinstance(inner, dict):
        payload = inner
    if payload.get("tool") or payload.get("stop"):
        return payload
    return None


def _brief(state: dict[str, Any]) -> dict[str, Any]:
    """给模型看的状态摘要；下划线开头的键是内部对象，不进提示词。"""
    out = {}
    for key, value in state.items():
        if key.startswith("_"):
            continue
        if isinstance(value, list):
            out[key] = f"{len(value)} 项"
        elif isinstance(value, dict):
            out[key] = {k: v for k, v in list(value.items())[:4]}
        else:
            out[key] = value
    return out


# --------------------------------------------------------------------------
# 查证阶段的工具实现
# --------------------------------------------------------------------------
class CheckToolkit:
    """模型可选择取证与上下文查询，不能直接修改关注、条件或通知。

    处理器通过业务准入后保存证据、事实与读取进度；模型不直接写库。

    结果生命周期（第二轮审查后的实现约束）：
    1. 工作线程是纯计算：只跑抽取器，不访问存储——没有任何工作线程
       能单方面写入业务状态；抽取异常按失败记账，绝不当作成功。
    2. 主线程在时限内收集已完成的结果，落库前核对执行代次与规则版本；
       迟到结果不落库；已完成文档可经准入保存，分块进度只存候选检查点。
    3. 每一次外部 I/O（取数、单份读取）都受剩余预算约束：调用前查剩余
       时间，实际 I/O 拿截止时间，超时未返回的结果直接丢弃——晚回的
       结果不具写入权，也不能显示成"没有新材料"。
    4. 保存历史原文（Evidence）与"已完成抽取/已核实/已接受用于本次执行"
       分开记账：逐文档处理状态持久化在检索任务上，游标只推进
       连续成功前缀，未完成文档下次按水位重新取到并重试。
    """

    def __init__(self, ctx, watch, admission=None, budget=None) -> None:
        self.ctx = ctx
        self.watch = watch
        self.admission = admission      # 接受结果前的准入核对：(ok, why)
        self.budget = budget            # 剩余总时限的来源

    def _io_timeout(self) -> float:
        """取数/读取的截止时间 = min(单工具时限, 剩余总时限)。"""
        per_tool = float(getattr(self.ctx.settings, "max_tool_seconds", 30.0))
        return io_timeout(self.budget, per_tool)

    def fetch_disclosures(self, args, state: dict[str, Any]) -> dict[str, Any]:
        if args.company_id and args.company_id != self.watch.company_id:
            raise ToolRejected(f"当前事项只查询公司 {self.watch.company_id}，不能查询 {args.company_id}")
        # 显式空水位（since_cursor=""）表示放宽查询补查更早材料；
        # 未给出（None）时才沿用状态里的现行水位——两者不能混为一谈
        since = args.since_cursor if args.since_cursor is not None else state.get("cursor", "")
        limit = self.ctx.settings.max_documents_per_check + 1
        timeout = self._io_timeout()
        if timeout <= 0:
            # 调用前就发现预算不足：不发起调用，按未完成记账
            state["incomplete"] = (f"发起取数前剩余预算不足："
                                   f"{getattr(self.budget, 'exhausted_reason', '') or '总时限已用尽'}")
            raise DeadlineExceeded(state["incomplete"])
        try:
            source_kwargs: dict[str, Any] = {}
            parameters = inspect.signature(self.ctx.source.search).parameters
            if "known_hashes" in parameters:
                if "project_id" in parameters:
                    source_kwargs["project_id"] = self.watch.project_id
                processed = state.get("document_states") or {}
                evidence = self.ctx.store.list_current_evidence(self.ctx.owner_id, self.watch.watch_id)
                source_kwargs["known_hashes"] = {
                    e.doc_id: e.document_hash for e in evidence
                    if processed.get(e.doc_id, {}).get("status", "extracted") == "extracted"
                    and e.doc_id not in (state.get("_reread_targets") or {})
                }
            docs = call_within_budget(
                self.ctx.source.search,
                company_id=args.company_id or self.watch.company_id,
                since=since, limit=limit, timeout=timeout, **source_kwargs)
        except DeadlineExceeded as exc:
            # 取数未在预算内完成：结果作废，不能显示成"没有新材料"
            state["incomplete"] = f"取数未在预算内完成：{exc}"
            raise
        except Exception as exc:
            # 取数失败必须显式记账，不能显示成"没有新材料"
            state["fetch_error"] = str(exc)
            state["incomplete"] = f"取数失败：{type(exc).__name__}: {exc}"
            raise
        state["fetched"] = [
            {"doc_id": d.doc_id, "title": d.title, "published_at": d.published_at}
            for d in docs
        ]
        # 合并而不是替换：上一批还没读完的材料不能因为再次取数被丢掉；
        # 取数窗口同样累积——放宽补查的取数受 limit 限制看不到全部文档，
        # 窗口丢了后续文档，游标的连续成功前缀就无从算起
        merged = {d.doc_id: d for d in (state.get("pending_documents") or [])}
        targets = state.get("_reread_targets") or {}
        for d in docs:
            target = targets.get(d.doc_id)
            if target and (d.document_hash != target["document_hash"] or not d.coverage_complete
                           or d.source_id != target["source_id"]):
                # A newer/partial live original wins over the archived reread.
                merged[d.doc_id] = d
                targets.pop(d.doc_id)
            else:
                merged.setdefault(d.doc_id, d)
        state["pending_documents"] = sorted(
            merged.values(), key=lambda d: (d.published_at, d.doc_id))
        state["fetch_since"] = since
        state["fetch_done"] = True
        # 来源自己报告的覆盖缺口（公告只取第一页、缺页、下载/解析失败等）：
        # 不在这里直接判失败——已取到的材料仍要读完，缺口交业务层按
        # incomplete 规则收尾（不写成功水位、安排重试）。
        if hasattr(docs, "coverage_gap"):
            state["coverage_gap"] = str(docs.coverage_gap or "")
            state["source_report"] = dict(getattr(docs, "report", {}) or {})
        else:
            gap_fn = getattr(self.ctx.source, "coverage_gap", None)
            try:
                state["coverage_gap"] = str(gap_fn() or "") if callable(gap_fn) else ""
            except Exception as exc:
                state["coverage_gap"] = f"来源覆盖缺口读取失败：{exc}"
        window = {d.doc_id: d for d in (state.get("window_docs") or [])}
        for d in docs:
            window[d.doc_id] = merged.get(d.doc_id, d)
        state["window_docs"] = sorted(window.values(),
                                      key=lambda d: (d.published_at, d.doc_id))
        archived = [{"doc_id": key, "title": target["document"].title,
                     "published_at": target["document"].published_at,
                     "origin": "stored_complete_evidence_reread", "evidence_id": target["evidence_id"]}
                    for key, target in targets.items() if key not in {d.doc_id for d in docs}]
        return {"documents": state["fetched"] + archived, "count": len(docs) + len(archived),
                "source_count": len(docs), "stored_rereads": len(targets), "since": since}

    def read_project_evidence(self, args, state: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._read_project_evidence(args, state)
        except ToolRejected:
            raise
        except Exception as exc:
            # An unknown model-selected ID is a recoverable tool observation.
            # Once selection succeeded, a failed read/persistence cannot erase it.
            if state.get("_read_selected") or isinstance(exc, DeadlineExceeded):
                state["incomplete"] = f"读取或保存材料失败：{type(exc).__name__}: {exc}"
                state["unfinished_documents"] = sorted(unread_document_ids(state))
            raise
        finally:
            state.pop("_read_selected", None)

    def _read_project_evidence(self, args, state: dict[str, Any]) -> dict[str, Any]:
        if args.project_id and args.project_id != self.watch.project_id:
            raise ToolRejected(f"当前事项只核验项目 {self.watch.project_id}")
        store = self.ctx.store
        pending = list(state.get("pending_documents") or [])
        wanted = list(dict.fromkeys(
            args.document_ids or ([args.document_id] if args.document_id else [])))
        # 一次调用只读并发上限内的份数：并发上限必须真的约束执行
        limit = max(1, self.ctx.settings.max_tool_concurrency)
        chosen: list[Document] = []
        if wanted:
            index = {d.doc_id: d for d in pending}
            for doc_id in wanted[:limit]:
                if doc_id in index:
                    d = index.pop(doc_id)
                    chosen.append(d)
                    pending = [d for d in pending if d.doc_id != doc_id]
                else:
                    # 模型指了语料里没有的文档：这一次调用失败即可，
                    # 作为 Observation 让循环继续，不算整轮取数失败。
                    # 取单份同样受剩余预算约束：晚回的结果不具写入权；
                    # 超时/预算不足要进入未完成收尾，不能伪装成已读完。
                    timeout = self._io_timeout()
                    if timeout <= 0:
                        state["incomplete"] = (
                            f"读取 {doc_id} 前剩余预算不足："
                            f"{getattr(self.budget, 'exhausted_reason', '') or '总时限已用尽'}")
                        raise DeadlineExceeded(state["incomplete"])
                    try:
                        chosen.append(call_within_budget(self.ctx.source.get, doc_id,
                                                         timeout=timeout))
                    except DeadlineExceeded as exc:
                        # 正文获取超时：结果作废，本轮按未完成收尾并安排重试
                        state["incomplete"] = f"读取正文未在预算内完成：{exc}"
                        raise
        else:
            chosen = pending[:limit]
            pending = pending[limit:]
        # Keep selected documents pending until their accepted receipt exists.
        state["pending_documents"] = list({d.doc_id: d for d in pending + chosen}.values())

        if not chosen:
            return {"documents": [], "facts": [], "note": "没有待读材料"}

        state["_read_selected"] = [doc.doc_id for doc in chosen]
        states = state.setdefault("document_states", {})
        todo: list[tuple[Document, Any]] = []
        unfinished: list[Document] = []
        cached: list[tuple[Document, Any, list[Any]]] = []
        for d in chosen:
            if d.company_id != self.watch.company_id:
                raise ToolRejected(f"材料 {d.doc_id} 不属于当前公司，不能用于本事项")
            if not d.coverage_complete:
                self._mark_doc(state, d, "source_partial", error=d.coverage_note)
                unfinished.append(d)
                state.setdefault("incomplete", f"材料 {d.doc_id} 来源未读取完整：{d.coverage_note}")
                continue
            prior = (states.get(d.doc_id) or {}).get("status", "")
            ev, needs = self._plan_document(d, prior)
            target = (state.get("_reread_targets") or {}).get(d.doc_id)
            if target:
                if (ev is None or ev.evidence_id != target["evidence_id"] or ev.content != d.content
                        or not self._reread_matches(target, d)):
                    raise RuntimeError("重抽原件或目标已变化，未接受缓存结果")
                entry = states.get(d.doc_id) or {}
                checkpoint = entry.get("checkpoint") or {}
                if (entry.get("reread_target") != self._reread_identity(target)
                        or checkpoint.get("complete") is not False):
                    entry = {k: v for k, v in entry.items() if k != "checkpoint"}
                    states[d.doc_id] = entry
                needs = True
            if needs:
                todo.append((d, ev))
            else:
                # 同 hash 且已抽取成功：直接按已完成记账，不重复跑抽取器
                self._mark_doc(state, d, "extracted", coverage=ev.read_coverage or None)
                known = [f for f in store.list_facts(self.ctx.owner_id, watch_id=self.watch.watch_id)
                         if f.evidence_id == ev.evidence_id]
                self._record_result(state, d, ev, known)
                cached.append((d, ev, known))

        failed: list[tuple[Document, str]] = []
        accepted: list[tuple[Document, Any, list[Any]]] = []
        if todo:
            accepted, extraction_unfinished, failed = self._extract_batch(
                todo, args.project_id or self.watch.project_id, state)
            unfinished.extend(extraction_unfinished)

        # 未在时限内读完的文档放回待读队列前端，游标不推进，下次继续
        if unfinished:
            state["pending_documents"] = list({d.doc_id: d for d in
                unfinished + list(state.get("pending_documents") or [])}.values())
            state["unfinished_documents"] = list(dict.fromkeys(
                list(state.get("unfinished_documents") or [])
                + [d.doc_id for d in unfinished]))
        for doc, ev, facts in accepted:
            self._mark_doc(state, doc, "extracted", coverage=state.get("_read_coverage", {}).get(doc.doc_id))
            self._record_result(state, doc, ev, facts)
        for doc, err in failed:
            # 抽取失败：留错误与重试安排，同 hash 下次重读仍会重试
            self._mark_doc(state, doc, "extract_failed", error=err)
            state.setdefault("incomplete", f"材料 {doc.doc_id} 抽取失败：{err}")

        read_facts: list[dict[str, Any]] = []
        for _doc, _ev, facts in cached + accepted:
            for f in facts:
                read_facts.append(self._fact_observation(f))
        out: dict[str, Any] = {
            "documents": [d.doc_id for d, _ev, _f in cached + accepted],
            "facts": read_facts,
            "remaining": len(state.get("pending_documents") or []),
            "extraction_failed": [{"doc_id": d.doc_id, "error": err} for d, err in failed],
        }
        if unfinished:
            out["unfinished"] = [d.doc_id for d in unfinished]
            out["note"] = f"{len(unfinished)} 份材料本轮未在时限内读完，已放回待读队列"
        if state.get("_halt"):
            out["blocked"] = str(state["_halt"])
            out["note"] = (out.get("note", "") + "；" if out.get("note") else "") + \
                f"本轮结果未被接受：{state['_halt']}"
        return out

    # ---- 主线程只读预检 ----
    def _plan_document(self, doc: Document, prior_status: str) -> tuple[Any, bool]:
        """决定文档是否需要抽取。

        最新版正文同 hash 且上次抽取成功 -> 不需要；同 hash 但上次抽取失败
        -> 必须重试（Evidence 同 hash 不代表抽取成功）；内容更新（hash
        变化）-> 重新抽取，并由 _accept 建立新的 Evidence 版本，旧版保留。
        """
        store = self.ctx.store
        ev = store.find_evidence_by_doc(self.ctx.owner_id, self.watch.watch_id, doc.doc_id)
        if ev is not None and ev.document_hash == doc.document_hash \
                and prior_status not in ("extract_failed", "extract_partial", "source_partial"):
            return ev, False
        return ev, True

    @staticmethod
    def _worker_extract(extractor, doc: Document, project_id: str,
                        timeout: float, checkpoint: dict | None = None):
        """工作线程：纯计算，不访问存储。返回 (doc, 候选事实, 错误)。"""
        try:
            options = {}
            parameters = inspect.signature(extractor.extract).parameters
            if "timeout" in parameters:
                options["timeout"] = timeout
            if "checkpoint" in parameters:
                options["checkpoint"] = checkpoint
            return doc, extractor.extract(doc, project_id, **options), ""
        except Exception as exc:
            return doc, [], f"{type(exc).__name__}: {exc}"

    def _batch_timeout(self) -> float:
        """单批读取时限 = min(单工具时限, 剩余总时限)：两者都真正约束执行。"""
        return self._io_timeout()

    def _active_workers(self) -> int:
        """当前在途取证线程池里仍在运行的工人线程总数。

        只有真正还在跑的线程才算占用容量；线程池登记在 ctx.inflight_pools，
        且在最后一个 future 完成（线程退出）后才释放，所以这里计的是
        尚未退出的工作——新检查据此决定要不要再开批次。
        """
        inflight = getattr(self.ctx, "inflight_pools", None)
        if not inflight:
            return 0
        total = 0
        for pool in inflight:
            threads = getattr(pool, "_threads", None)
            if threads is None:
                continue
            total += sum(1 for t in list(threads) if t.is_alive())
        return total

    def _extract_batch(self, todo: list[tuple[Document, Any]], project_id: str,
                       state: dict[str, Any]):
        """时限内并发抽取，主线程准入后落库。

        放弃的批次：结果既不读取也不落库；线程是纯计算不碰数据库，
        线程池登记在 ctx.inflight_pools，由 close() 统一 join——
        不用 shutdown(wait=True) 让工具调用超时，也不放任后台写库。

        返回 (已接受结果, 未完成文档对象, 失败文档与错误)。
        """
        timeout = self._batch_timeout()
        if state.get("incomplete"):
            state["_continuation_blocked"] = True
        if timeout <= 0:
            state.setdefault(
                "incomplete",
                f"抽取前剩余预算不足：{getattr(self.budget, 'exhausted_reason', '') or '总时限已用尽'}")
            return [], [d for d, _ev in todo], []
        # 开跑前先准入：执行代次或规则版本已经变化就不要浪费这次取证
        ok, why = self._admitted()
        if not ok:
            state["_halt"] = why
            return [], [d for d, _ev in todo], []

        limit = max(1, self.ctx.settings.max_tool_concurrency)
        # 统一容量控制：启动前原子预留"剩余名额"。已完成但线程尚未退出的
        # 工作仍占容量（预留只在最后 future 结束时释放），所以已占 1、
        # 上限 3 时最多再开 2——不能"先读数量，再开满一批"。
        gate = getattr(self.ctx, "capacity_gate", None)
        if gate is not None:
            granted = gate.reserve(limit, min(len(todo), limit))
        else:                                    # 兼容没有容量门的上下文
            granted = min(len(todo), max(0, limit - self._active_workers()))
        if granted <= 0:
            state.setdefault(
                "incomplete",
                f"并发容量已占满（上限 {limit}），本轮未启动抽取，"
                f"{len(todo)} 份材料留待下次")
            return [], [d for d, _ev in todo], []
        batch = todo[:granted]
        overflow = [d for d, _ev in todo[granted:]]
        if overflow:
            state["_continuation_blocked"] = True
            # 未取得容量的材料保留待处理，不得当成已读；本轮按未完成收尾
            state.setdefault(
                "incomplete",
                f"并发容量不足：本轮最多启动 {granted} 份，"
                f"{len(overflow)} 份材料留待下次")
        pool = ThreadPoolExecutor(max_workers=len(batch))
        inflight = getattr(self.ctx, "inflight_pools", None)
        if inflight is not None:
            inflight.append(pool)
        futures: dict[Any, tuple[Document, Any]] = {}
        unfinished: list[Document] = []
        collected: list[tuple[Document, Any, list[Any], str]] = []
        try:
            futures = {
                pool.submit(self._worker_extract, self.ctx.extractor, d, project_id, timeout,
                            copy.deepcopy((state.get("document_states", {}).get(d.doc_id) or {})
                                          .get("checkpoint"))): (d, ev)
                for d, ev in batch
            }
            deadline = time.monotonic() + timeout
            outstanding = set(futures)
            while outstanding:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break  # 不等旧结果晚回：超时部分按未完成记
                done, outstanding = wait_futures(outstanding, timeout=remaining)
                for fut in done:
                    (doc, ev), _d, cands, err = futures[fut], *fut.result()
                    collected.append((doc, ev, cands, err))
            unfinished = [futures[f][0] for f in outstanding] + overflow
            if outstanding:
                state["_continuation_blocked"] = True
                # 抽取超时要进入真实的未完成收尾：任务不标成功、不更新
                # 成功水位、安排可执行重试，而不是只在文案里说"未查完"
                state.setdefault(
                    "incomplete",
                    f"抽取未在预算内完成：{len(outstanding)} 份材料本轮未读完，"
                    "已放回待读队列")
        finally:
            # 线程真正结束才释放登记与容量：最后一个 future 完成时由完成回调
            # 关闭线程池、移除登记并释放预留，而不是 shutdown(wait=False)
            # 后立刻移除——否则放弃批次的后台线程仍在跑，登记与容量都会
            # 被错误地放开。所有 future 已结束的同步路径同样在此释放。
            released = {"done": False}
            release_lock = threading.Lock()

            def _release(_f, pool=pool, inflight=inflight, gate=gate, granted=granted):
                if not all(f.done() for f in futures):
                    return
                # Multiple workers may observe all futures done together.
                # Claim cleanup once before touching the shared capacity gate.
                with release_lock:
                    if released["done"]:
                        return
                    released["done"] = True
                pool.shutdown(wait=False)
                if inflight is not None:
                    with contextlib.suppress(ValueError):
                        inflight.remove(pool)
                if gate is not None:
                    gate.release(granted)

            done_now = all(f.done() for f in futures) if futures else True
            for f in futures:
                f.add_done_callback(_release)
            if done_now:
                # future 已结束（或根本没有启动）：确保登记与预留被释放
                _release(None)

        # 接受前核对：执行代次与规则版本（放弃与晚回的结果进不到这里）
        ok, why = self._admitted()
        if not ok:
            state["_halt"] = why
            return [], unfinished, []

        accepted: list[tuple[Document, Any, list[Any]]] = []
        failed: list[tuple[Document, str]] = []
        # Same-original repair verifies new candidates outside the write lock.
        prepared = {}
        feedback = {}
        for doc, ev, candidates, err in collected:
            target = (state.get("_reread_targets") or {}).get(doc.doc_id)
            coverage = dict(getattr(candidates, "coverage", {}) or {})
            if target and not err and coverage.get("complete") is True and not coverage.get("error"):
                prepared[doc.doc_id] = self._prepare_reread(ev, candidates)
                feedback[doc.doc_id] = [fact.fact_id for fact in prepared[doc.doc_id]
                    if fact.verification_status.value == "accepted"
                    and not any(self._same_verified_result(fact, old) for old in target["verified_facts"])]
        reread_fact_ids = []
        # 准入核对与落库必须在同一短事务里完成：校验通过后、写入前被执行
        # 代次/版本变化时，整批已收集结果一起不落库，不会出现半接受状态
        with self.ctx.store.tx():
            ok, why = self._admitted()
            if not ok:
                state["_halt"] = why
                return [], unfinished, []
            for doc, ev, cands, err in collected:
                if err:
                    failed.append((doc, err))
                    continue
                coverage = dict(getattr(cands, "coverage", {}) or {})
                target = (state.get("_reread_targets") or {}).get(doc.doc_id)
                if (coverage and not coverage.get("complete")) or (target and doc.doc_id not in prepared):
                    checkpoint = copy.deepcopy(getattr(cands, "checkpoint", {}) or {})
                    prior = state.get("document_states", {}).get(doc.doc_id) or {}
                    progress = body_read_progress(doc, project_id, prior, coverage, checkpoint)
                    if progress and coverage.get("stop_reason") == "document_budget":
                        state.setdefault("_body_read_progress", {})[doc.doc_id] = progress
                    self._mark_doc(state, doc, "extract_partial", error=str(coverage.get("error") or
                                   ("重抽未取得完整读取回执" if target else "")),
                                   coverage=coverage,
                                   checkpoint=checkpoint)
                    unfinished.append(doc)
                    state.setdefault("incomplete", f"材料 {doc.doc_id} 尚未完整读取，进度已保存")
                    continue
                if coverage:
                    state.setdefault("_read_coverage", {})[doc.doc_id] = coverage
                if target:
                    if not self._reread_matches(target, doc):
                        raise RuntimeError("保存前重抽原件或目标已变化，请重试")
                    facts = prepared[doc.doc_id]
                    for fact in facts:
                        self.ctx.store.save_fact(fact)
                        if fact.verification_status.value == "accepted":
                            materialize_event(self.ctx.store, fact, ev)
                    self._save_reread_receipt(state, target, facts)
                    reread_fact_ids.extend(feedback[doc.doc_id])
                    state["_reread_targets"].pop(doc.doc_id)
                    ev2 = ev  # Keep the original Evidence JSON/coverage unchanged.
                else:
                    ev2, facts = self._accept(doc, ev, cands, coverage=coverage)
                accepted.append((doc, ev2, facts))
        state.setdefault("_reread_new_fact_ids", []).extend(reread_fact_ids)
        return accepted, unfinished, failed

    @staticmethod
    def _same_verified_result(fact, prior) -> bool:
        if (build_fingerprint(fact) != build_fingerprint(prior)
                or fact.statement_type != prior.statement_type
                or fact.income_assertion != prior.income_assertion):
            return False
        if fact.event_type.value != "project_income":
            return True
        if fact.value is None or prior.value is None:
            return fact.value is prior.value
        left, right = _canonical_wan(fact.value, fact.unit), _canonical_wan(prior.value, prior.unit)
        return left is not None and right is not None and _same_amount(left, right)

    @staticmethod
    def _reread_identity(target) -> dict:
        return {key: target[key] for key in
                ("evidence_id", "source_id", "doc_id", "document_hash", "fact_fingerprints")}

    def _reread_matches(self, target, doc) -> bool:
        store = self.ctx.store
        if (doc.source_id != target["source_id"] or doc.document_hash != target["document_hash"]
                or doc.content != target["document"].content
                or not doc.coverage_complete):
            return False
        row = store.conn.execute("SELECT data FROM evidence WHERE evidence_id=? AND owner_id=? AND watch_id=?",
            (target["evidence_id"], self.ctx.owner_id, self.watch.watch_id)).fetchone()
        latest = store.conn.execute("SELECT evidence_id FROM evidence WHERE owner_id=? AND watch_id=? "
            "AND doc_id=? AND json_extract(data,'$.source_id')=? ORDER BY retrieved_at DESC,rowid DESC LIMIT 1",
            (self.ctx.owner_id, self.watch.watch_id, target["doc_id"], target["source_id"])).fetchone()
        if not row or row[0] != target["evidence_raw"] or not latest or latest[0] != target["evidence_id"]:
            return False
        for identifier, raw in target["fact_raws"].items():
            row = store.conn.execute("SELECT data FROM fact WHERE fact_id=? AND owner_id=? AND watch_id=?",
                (identifier, self.ctx.owner_id, self.watch.watch_id)).fetchone()
            if not row or row[0] != raw:
                return False
        return True

    def _prepare_reread(self, evidence, candidates) -> list:
        facts = []
        for candidate in candidates:
            if self._io_timeout() <= 0:
                raise DeadlineExceeded("重抽候选核验总预算已耗尽")
            fact = candidate.model_copy(deep=True)
            fact.fact_id = new_id("fact")
            fact.owner_id, fact.watch_id, fact.evidence_id = self.ctx.owner_id, self.watch.watch_id, evidence.evidence_id
            facts.append(verify_candidate_fact(fact, evidence, self.watch))
        if self._io_timeout() <= 0:
            raise DeadlineExceeded("重抽候选核验总预算已耗尽")
        return facts

    def _save_reread_receipt(self, state, target, facts) -> None:
        """Atomic with new candidates; a full empty extraction is still a receipt."""
        store = self.ctx.store
        task = store.get_task(state["_retrieval_task_id"])
        if (task.owner_id, task.watch_id) != (self.ctx.owner_id, self.watch.watch_id):
            raise PermissionError("重抽收据不属于当前事项")
        coverage = dict(task.coverage or {})
        saved = coverage.get("reread_receipts")
        receipts = dict(saved) if isinstance(saved, dict) else {}
        prior = receipts.get(target["evidence_id"])
        prior = prior if isinstance(prior, dict) else {}
        identity = self._reread_identity(target)
        compatible = all(prior.get(key) == target[key] for key in
                         ("evidence_id", "source_id", "doc_id", "document_hash"))
        processed = prior.get("fact_fingerprints")
        fingerprints = dict(processed) if compatible and isinstance(processed, dict) else {}
        fingerprints.update(target["fact_fingerprints"])
        # Fingerprints accumulate; new_fact_ids describes this extraction batch,
        # including unresolved candidates, not every fact ever read from the doc.
        receipts[target["evidence_id"]] = {**identity, "fact_fingerprints": fingerprints,
            "completed_at": now_iso(), "new_fact_ids": [f.fact_id for f in facts],
            "semantic_completeness": "not_guaranteed"}
        task.coverage = {**coverage, "reread_receipts": receipts}
        store.save_task(task)

    def _admitted(self) -> tuple[bool, str]:
        if self.admission is None:
            return True, ""
        try:
            return self.admission()
        except Exception as exc:
            return False, f"准入核对失败：{exc}"

    # ---- 主线程落库 ----
    def _accept(self, doc: Document, ev, candidates: list[Any], *, coverage: dict | None = None):
        """主线程落库：证据原文、候选事实校验、事件身份，全部在这里完成。

        同 doc_id 的新正文（hash 变化）建立可追溯的新 Evidence 身份：
        旧版本原样保留（supersedes_evidence_id 指回旧版），新候选只与
        它实际读取的这个版本核验；同 hash 重读仍复用同一证据，不重复建档。
        """
        store = self.ctx.store
        if ev is None or (ev.document_hash and ev.document_hash != doc.document_hash):
            prior_id = ev.evidence_id if ev is not None else ""
            ev = Evidence(
                evidence_id=new_id("ev"), owner_id=self.ctx.owner_id, watch_id=self.watch.watch_id,
                company_id=doc.company_id, project_id=doc.project_id, source_id=doc.source_id,
                doc_id=doc.doc_id, source_url=doc.url, document_hash=doc.document_hash,
                title=doc.title, published_at=doc.published_at, content=doc.content,
                rights_policy_id=doc.policy_id, supersedes_evidence_id=prior_id,
            )
        if coverage:
            ev.read_coverage = coverage
        store.save_evidence(ev)
        facts = []
        for c in candidates:
            c.owner_id = self.ctx.owner_id
            c.watch_id = self.watch.watch_id
            c.evidence_id = ev.evidence_id
            verified = verify_candidate_fact(c, ev, self.watch)
            store.save_fact(verified)
            if verified.verification_status.value == "accepted":
                materialize_event(store, verified, ev)
            facts.append(verified)
        return ev, facts

    # ---- 逐文档处理状态（随任务持久化） ----
    def _mark_doc(self, state: dict[str, Any], doc: Document, status: str,
                  error: str = "", coverage: dict | None = None,
                  checkpoint: dict | None = None) -> None:
        states = state.setdefault("document_states", {})
        entry: dict[str, Any] = {"status": status, "cursor": self._doc_cursor(doc)}
        if error:
            entry["error"] = error
        if coverage is not None:
            entry["read_coverage"] = coverage
        if checkpoint is not None:
            entry["checkpoint"] = checkpoint
        target = (state.get("_reread_targets") or {}).get(doc.doc_id)
        if target:
            entry["reread_target"] = self._reread_identity(target)
        states[doc.doc_id] = entry

    def _doc_cursor(self, doc: Document) -> str:
        cursor_of = getattr(self.ctx.source, "cursor_of", None)
        if callable(cursor_of):
            try:
                return str(cursor_of(doc))
            except Exception:
                pass
        return f"{getattr(doc, 'published_at', '') or ''}|{getattr(doc, 'doc_id', '') or ''}"

    def _record_result(self, state: dict[str, Any], doc: Document, ev, facts) -> None:
        state.setdefault("evidence_ids", [])
        if ev.evidence_id not in state["evidence_ids"]:
            state["evidence_ids"].append(ev.evidence_id)
        state.setdefault("done_doc_ids", [])
        if doc.doc_id not in state["done_doc_ids"]:
            state["done_doc_ids"].append(doc.doc_id)
        recorded = state.setdefault("facts", [])
        known = {f["fact_id"] for f in recorded}
        for f in facts:
            if f.fact_id not in known:
                recorded.append(self._fact_observation(f))
                known.add(f.fact_id)
        # The accepted evidence/fact receipt exists; this document may now leave
        # the queue even if a later document in this tool call fails.
        state["pending_documents"] = [d for d in state.get("pending_documents") or []
                                      if d.doc_id != doc.doc_id]
        state["unfinished_documents"] = [doc_id for doc_id in state.get("unfinished_documents") or []
                                         if doc_id != doc.doc_id]

    @staticmethod
    def _fact_observation(fact) -> dict[str, Any]:
        """首次与缓存读取采用同一事实口径；日期和否定依据不能截断丢失。"""
        return {"fact_id": fact.fact_id, "event_type": fact.event_type.value,
                "status": fact.verification_status.value,
                "statement_type": fact.statement_type.value,
                "event_date": fact.event_date, "effective_at": fact.effective_at,
                "period": fact.effective_period, "value": fact.value, "unit": fact.unit,
                "source_span": fact.source_span, "note": fact.note}


def build_check_registry(ctx, watch, admission=None, budget=None) -> ToolRegistry:
    """注册取数、阅读与上下文查询，不向模型开放修改关注或通知的命令。"""
    from .tools import FetchDisclosuresInput, GetWatchContextInput, ReadProjectEvidenceInput

    kit = CheckToolkit(ctx, watch, admission=admission, budget=budget)

    def get_watch_context(args, state):
        from .services import WatchService

        if args.watch_id != watch.watch_id:
            raise ToolRejected(f"当前事项为 {watch.watch_id}，不能读取 {args.watch_id}")
        state["context"] = WatchService(ctx).context(args.watch_id)
        return {"watch_id": args.watch_id, "version": state["context"].get("version")}

    return ToolRegistry([
        ToolSpec("fetch_disclosures", FetchDisclosuresInput, kit.fetch_disclosures,
                 description=TOOLS["fetch_disclosures"]["input"].__doc__ or "按公司与水位取新材料"),
        ToolSpec("read_project_evidence", ReadProjectEvidenceInput, kit.read_project_evidence,
                 description="读取指定材料并按事实契约抽取候选事实"),
        ToolSpec("get_watch_context", GetWatchContextInput, get_watch_context,
                 description="读取当前事项的条件、版本与已有材料"),
    ])


def heuristic_planner(state: dict[str, Any], loop: "ToolLoop") -> dict[str, Any]:
    """离线确定性规划器：模型不可用时驱动同一条循环，不是"模型已接通"。

    顺序：先取数 -> 逐份阅读 -> 还没查清就放宽水位补查 -> 停止。
    """
    pending = state.get("pending_documents") or []
    if not state.get("fetched") and not state.get("fetch_done"):
        return {"tool": "fetch_disclosures", "arguments": {"company_id": state.get("company_id", "")}}
    if pending:
        # 一次读并发上限内的若干份，并发上限在这里真正生效
        limit = max(1, getattr(loop.ctx.settings, "max_tool_concurrency", 3))
        return {"tool": "read_project_evidence",
                "arguments": {"document_ids": [d.doc_id for d in pending[:limit]]}}
    if not state.get("widened") and state.get("cursor"):
        state["widened"] = True
        return {"tool": "fetch_disclosures", "arguments": {"company_id": state.get("company_id", ""),
                                                           "since_cursor": ""}}
    return {"stop": "本轮材料已读完，交回业务层复算三态"}
