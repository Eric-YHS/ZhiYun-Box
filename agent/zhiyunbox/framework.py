"""真实 QwenPaw / AgentScope 运行路径。

目标：让 QwenPawAgent 自己完成"规划 → 调用已注册业务工具 → 接收 Observation →
继续或结束"。本模块只替换**工具循环的执行者**，不改变业务边界：

- 模型只能提出候选与动作；事项归属、确认令牌、版本、租约代次、事实核验与
  事务提交仍由 services / checks / rules 决定。
- 工具只注册三个只读工具（取数、阅读、读事项上下文），不注册 shell、
  文件、浏览器等无关工具。
- 轮数、工具次数、总时长、单工具时限与并发容量继续由 Budget 与
  CheckToolkit 真实约束；超时、停止、规则变更与旧结果晚回仍由业务层准入。

两种模型：
- QwenPawBridgeModel：把现有 OpenAI 兼容客户端接到 AgentScope 的
  ChatModelBase 上，有凭据时走真实模型。
- OfflineReActModel：**明确标记的离线模型适配器**，根据 Observation 选择
  下一个工具。它驱动的是真实 QwenPaw 循环，但不等价于真实大模型能力。

没有 QwenPaw 或显式配置 builtin 时，调用方降级到 react.ToolLoop，并在运行
记录里写 `framework="builtin_toolloop"` 与原因——不得显示成 QwenPaw 成功。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from typing import Any

from .deadline import accepts_timeout, io_timeout
from .react import (LoopResult, ToolCall, ToolLoop, build_check_registry, heuristic_planner,
                    retrieval_phase_complete)

RUNTIME_QWENPAW = "qwenpaw"
RUNTIME_BUILTIN = "builtin_toolloop"

_IMPORT_ERROR = ""
try:  # 真实框架可用时才走 QwenPaw；缺失时明确降级
    from agentscope.agent import ReActConfig
    from agentscope.formatter import OpenAIChatFormatter
    from agentscope.message import TextBlock, ToolCallBlock, UserMsg
    from agentscope.model import ChatModelBase
    from agentscope.model._model_response import ChatResponse, FinishedReason
    from agentscope.tool import FunctionTool, Toolkit
    from qwenpaw.agents.react_agent import QwenPawAgent
    from qwenpaw.config.config import AgentProfileConfig

    QWENPAW_AVAILABLE = True
except Exception as exc:  # pragma: no cover - 取决于运行环境
    QWENPAW_AVAILABLE = False
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    ReActConfig = None  # type: ignore
    ChatModelBase = object  # type: ignore
    QwenPawAgent = None  # type: ignore


SYSTEM_PROMPT = """你是智云盒 Agent 的取证执行器（QwenPaw ReAct）。

目标：按用户的取证目标，从允许的工具中选择一个执行，读取 Observation 后再决定
下一步；材料读完或无法推进时直接结束，不要编造材料与数字。

约束：
- 只能使用已注册的工具，参数必须来自 Observation 或目标里的信息。
- 工具返回的是业务层结果；事实是否成立、是否提醒由业务层判定，你不要下结论。
- 不要请求执行命令、读写本地文件或访问网络。
"""


def availability() -> tuple[bool, str]:
    return QWENPAW_AVAILABLE, _IMPORT_ERROR


def model_runner_stats() -> dict[str, int]:
    """模型调用线程的在途与丢弃计数：用于证明不会无限积累、晚回不写库。"""
    return _ModelCallRunner.stats()


def _tool_choice_mode(tool_choice: Any) -> str:
    """取出 AgentScope 的 tool_choice 模式（对象或字符串两种形态）。

    框架在到达轮数上限时会用 `mode="none"` 强制收尾；模型必须遵守，
    否则框架的"停止调用工具"指令被无视，只能靠强制终止兜底。
    """
    if tool_choice is None:
        return ""
    mode = getattr(tool_choice, "mode", None)
    if mode is None and isinstance(tool_choice, dict):
        mode = tool_choice.get("mode")
    if mode is None and isinstance(tool_choice, str):
        mode = tool_choice
    return str(mode or "").strip().lower()


class _LoopRunner:
    """后台事件循环；关闭时取消并排空协程，不等待纯 I/O 守护线程。"""

    _instance: "_LoopRunner | None" = None
    _lock = threading.Lock()

    @classmethod
    def get(cls) -> "_LoopRunner":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, *, on_exit=None, name="qwenpaw-loop") -> None:
        self.loop = asyncio.new_event_loop()
        self._on_exit = on_exit
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()
            if self._on_exit is not None:
                self._on_exit()

    def close(self) -> None:
        async def drain():
            current = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not current]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self.loop.stop()

        self.loop.call_soon_threadsafe(lambda: self.loop.create_task(drain()))

    def run(self, coro, timeout: float, *, on_timeout=None):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=max(0.0, timeout))
        except FuturesTimeout as exc:
            if on_timeout is not None:
                on_timeout()
            future.cancel()
            raise TimeoutError(f"超过 {timeout:.2f}s 未完成") from exc


class _RetrievalRunner:
    """每次取证独立循环：慢同步工具不占住其他事项的异步执行线程。

    登记即占位，循环线程真正退出才释放；超时只撤回准入与取消协程，
    不会把仍在收尾的处理器当成空闲容量。进程最多保留 16 个运行线程。
    """

    _lock = threading.Lock()
    _inflight: set[object] = set()

    @classmethod
    def run(cls, coro, *, timeout, cap, on_timeout):
        deadline = time.monotonic() + max(0.0, timeout)
        token = object()
        with cls._lock:
            if len(cls._inflight) >= min(16, max(1, int(cap))):
                coro.close()
                raise RuntimeError("取证运行线程容量已满，未启动本轮框架")
            cls._inflight.add(token)

        def release():
            with cls._lock:
                cls._inflight.discard(token)

        try:
            runner = _LoopRunner(on_exit=release, name="qwenpaw-retrieval")
        except BaseException:
            release()
            coro.close()
            raise
        try:
            return runner.run(coro, max(0.0, deadline - time.monotonic()),
                              on_timeout=on_timeout)
        finally:
            runner.close()
            # 正常完成也要排空循环后再返回，否则 cap=1 时紧接的补查会把
            # 已完成、尚未执行异步 close 的上轮当作在途，误报容量不足。
            # 等待只用本轮剩余时限；超时的同步处理器仍保持登记，不额外等待。
            runner.thread.join(max(0.0, deadline - time.monotonic()))


class _ModelCallRunner:
    """受容量约束的模型调用线程：超时即放弃，晚回结果没有写入权。

    为什么不用 `asyncio.to_thread`：它把任务交给默认 executor，而
    `asyncio.run` 收尾会调用 `shutdown_default_executor()` 等待所有
    executor 线程退出——于是"超时后立即返回"被抵消成"等慢模型跑完"。
    这里改为自己登记的守护线程：超时后线程仍在跑，但结果被丢弃，
    线程退出时自行注销，容量有上限，不会无限积累。
    """

    _lock = threading.Lock()
    _inflight: set[threading.Thread] = set()
    _spawned = 0
    _discarded = 0

    @classmethod
    def stats(cls) -> dict[str, int]:
        with cls._lock:
            alive = sum(1 for t in list(cls._inflight) if t.is_alive())
            return {"inflight": alive, "spawned": cls._spawned,
                    "discarded": cls._discarded, "registered": len(cls._inflight)}

    @classmethod
    def submit(cls, loop, fn, *, cap: int = 4, name: str = "qwenpaw-model"):
        """在专属线程里跑一次模型调用；容量已满时返回 None（不排队积压）。"""
        fut = loop.create_future()

        def _runner() -> None:
            try:
                try:
                    value, error = fn(), None
                except BaseException as exc:  # noqa: BLE001 - 如实回传给等待方
                    value, error = None, exc

                def _settle() -> None:
                    # 已经超时被取消/已结束：晚回结果直接丢弃，不进本轮决策
                    if fut.cancelled() or fut.done():
                        with cls._lock:
                            cls._discarded += 1
                        return
                    if error is not None:
                        fut.set_exception(error)
                    else:
                        fut.set_result(value)
                try:
                    loop.call_soon_threadsafe(_settle)
                except RuntimeError:      # 事件循环已关闭：无处可回，丢弃
                    with cls._lock:
                        cls._discarded += 1
            finally:
                with cls._lock:
                    cls._inflight.discard(threading.current_thread())

        t = threading.Thread(target=_runner, name=name, daemon=True)
        with cls._lock:
            # 登记即预留容量；尚未 start 的线程也占位，检查与预留不可拆开。
            if len(cls._inflight) >= max(1, int(cap)):
                return None
            cls._inflight.add(t)
            cls._spawned += 1
        try:
            t.start()
        except BaseException:
            with cls._lock:
                cls._inflight.discard(t)
                cls._spawned -= 1
            raise
        return fut


def _empty_params():
    from pydantic import BaseModel

    class _Params(BaseModel):
        pass

    return _Params()


class OfflineReActModel(ChatModelBase):  # type: ignore[misc]
    """离线模型适配器：读当前状态与上一条 Observation，选择下一个工具。

    **不是真实大模型。** 它的作用是让真实 QwenPaw 的 ReAct 循环在无凭据环境
    可运行、可回归；运行记录里 model 固定标为 `offline-react`。
    """

    name = "offline-react"

    def __init__(self, state: dict[str, Any], settings: Any, completion=None, progress=None) -> None:
        super().__init__(credential=None, model="zhiyunbox-offline-react",
                         parameters=_empty_params(), stream=False, max_retries=0)
        self.formatter = OpenAIChatFormatter()
        self.state = state
        self.settings = settings
        self.calls = 0
        self.action_rounds = 0
        self.completion = completion
        self.progress = progress
        self.last_action: dict[str, Any] = {}

    def _policy(self) -> dict[str, Any]:
        state = self.state
        # 业务层已判定本轮未完成/被拒绝：立即停止，不能再发起工具调用——
        # 否则同一批材料会被反复读取，既违背"未完成收尾"，也会重复占用容量。
        for key in ("_halt", "fetch_error", "incomplete"):
            if state.get(key):
                return {"stop": f"业务层已停止本轮：{state[key]}"}
        pending = state.get("pending_documents") or []
        if not state.get("fetched") and not state.get("fetch_done"):
            return {"tool": "fetch_disclosures",
                    "arguments": {"company_id": state.get("company_id", "")}}
        if pending:
            limit = max(1, int(getattr(self.settings, "max_tool_concurrency", 3)))
            return {"tool": "read_project_evidence",
                    "arguments": {"document_ids": [d.doc_id for d in pending[:limit]]}}
        if not state.get("widened") and state.get("cursor"):
            state["widened"] = True
            return {"tool": "fetch_disclosures",
                    "arguments": {"company_id": state.get("company_id", ""),
                                  "since_cursor": ""}}
        return {"stop": "本轮材料已读完，交回业务层复算三态"}

    async def _call_api(self, model_name: str, messages, tools=None,
                        tool_choice=None, **kwargs) -> Any:
        self.calls += 1
        if self.progress is not None:
            self.progress()
        if self.completion is not None and self.completion():
            return ChatResponse(content=[TextBlock(text="本阶段材料已完整取证，交回业务层复算三态")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        action = self._policy()
        self.last_action = action
        # 框架已要求不再调用工具（到达轮数上限的强制收尾）：照做，
        # 未读的材料留作"未完成范围"，不靠框架上限硬截断。
        if _tool_choice_mode(tool_choice) == "none":
            action = {"stop": "框架已要求收尾"}
        if action.get("stop") or self.calls > int(getattr(self.settings, "max_react_rounds", 4)):
            # 以文本结束而不是空回复：空回复在 AgentScope 里不算终态，
            # 会一直转到 max_iters 才被强制收尾，等于让"结束"看起来像"用满预算"。
            return ChatResponse(content=[TextBlock(text=str(action.get("stop") or "本轮取证结束"))],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        block = ToolCallBlock(id=f"qp-{self.calls}", name=str(action["tool"]),
                              input=json.dumps(action.get("arguments") or {},
                                               ensure_ascii=False))
        self.action_rounds += 1
        if self.progress is not None:
            self.progress()
        return ChatResponse(content=[block], is_last=True,
                            finished_reason=FinishedReason.COMPLETED)


class QwenPawBridgeModel(ChatModelBase):  # type: ignore[misc]
    """把现有 OpenAI 兼容客户端接到 AgentScope 的消息接口上。

    真实模型只在有凭据时使用；没有凭据不会走到这里。
    """

    name = "openai_compat_bridge"

    def __init__(self, client: Any, settings: Any,
                 state: dict[str, Any] | None = None,
                 budget: Any = None, completion=None, progress=None) -> None:
        super().__init__(credential=None, model=getattr(client, "model", "unknown"),
                         parameters=_empty_params(), stream=False, max_retries=0)
        self.formatter = OpenAIChatFormatter()
        self.client = client
        self.settings = settings
        self.state = state if state is not None else {}
        self.budget = budget
        self.calls = 0
        self.action_rounds = 0
        self.model_requests = 0
        self.completion = completion
        self.progress = progress
        self.last_timeout = 0.0

    def _deadline(self) -> float:
        """一次模型 I/O 的时限 = min(单次时限, 剩余总时限)。

        两者都必须真正约束执行：只取单次时限会超出本轮总预算，
        只取剩余总时限会让"单工具时限"形同虚设。
        """
        per_tool = float(getattr(self.settings, "max_tool_seconds", 30.0))
        return io_timeout(self.budget, per_tool)

    @staticmethod
    def _text(messages) -> str:
        parts: list[str] = []
        for msg in messages:
            for block in getattr(msg, "content", []) or []:
                kind = getattr(block, "type", "")
                if kind == "text":
                    parts.append(getattr(block, "text", ""))
                elif kind == "tool_result":
                    out = block.output
                    if isinstance(out, list):
                        out = "".join(getattr(b, "text", "") for b in out)
                    parts.append(f"Observation({getattr(block, 'name', '')}): {out}")
        return "\n".join(p for p in parts if p)

    async def _call_api(self, model_name: str, messages, tools=None,
                        tool_choice=None, **kwargs) -> Any:
        self.calls += 1
        if self.progress is not None:
            self.progress()
        # 与自建循环同一口径：业务层已判定本轮未完成/被拒/预算用尽时，
        # 不再向模型要下一个动作——否则超时的那一步之后还会继续读材料，
        # 把"未完成"做成"部分完成"。
        for key in ("_halt", "fetch_error", "incomplete", "_budget_stop"):
            if self.state.get(key):
                return ChatResponse(content=[TextBlock(text=f"业务层已停止本轮：{self.state[key]}")],
                                    is_last=True, finished_reason=FinishedReason.COMPLETED)
        # 由业务工具的查询/读取回执判断完成，避免再向模型请求结束语。
        # 这里不捕获已发生的模型错误，也不替业务层决定提醒或提交。
        if self.completion is not None and self.completion():
            return ChatResponse(content=[TextBlock(text="本阶段材料已完整取证，交回业务层复算三态")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        if self.state.get("_halt"):
            return ChatResponse(content=[TextBlock(text=f"业务层已停止本轮：{self.state['_halt']}")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        if _tool_choice_mode(tool_choice) == "none":
            return ChatResponse(content=[TextBlock(text="框架已要求本轮收尾")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        timeout = self._deadline()
        if timeout <= 0:
            # 调用前预算已用尽：不发起这次 I/O，按未完成收尾，不等慢调用
            reason = (getattr(self.budget, "exhausted_reason", "") or "总时限已用尽")
            self.state.setdefault("incomplete", f"发起模型规划前剩余预算不足：{reason}")
            return ChatResponse(content=[TextBlock(text=f"预算不足，本轮取证结束：{reason}")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        schemas = []
        for item in tools or []:
            fn = item.get("function") if isinstance(item, dict) else None
            if isinstance(fn, dict):
                schemas.append({"name": fn.get("name", ""),
                                "description": fn.get("description", ""),
                                "parameters": fn.get("parameters") or {}})
        native_planner = getattr(self.client, "plan_messages", None)
        if callable(native_planner):
            # ChatModelBase 传的是原生 Msg；与官方 OpenAIChatModel 一样，
            # 先格式化为标准角色/调用编号，再交给 HTTP 客户端。
            formatted = await self.formatter.format(messages)
            planner = native_planner
            planner_args = (formatted, schemas)
        else:
            # 保留已有客户端与测试替身的单动作接口。
            planner = self.client.plan_tool_call
            planner_args = (SYSTEM_PROMPT, self._text(messages), schemas)
        # formatter 也消耗本轮时间，不能沿用格式化前的剩余额度。
        timeout = min(timeout, self._deadline())
        if timeout <= 0:
            reason = "模型消息格式化后总时限已用尽，未发起模型调用"
            self.state.setdefault("incomplete", reason)
            self.state["_budget_stop"] = reason
            return ChatResponse(content=[TextBlock(text=reason)], is_last=True,
                                finished_reason=FinishedReason.COMPLETED)
        # 与自建循环同一口径：只有显式接受 timeout 的客户端才传截止时间，
        # 其余实现（含测试替身）靠线程等待兜底，不能把意外关键字塞给它。
        extra: dict[str, Any] = {}
        if accepts_timeout(planner):
            extra["timeout"] = timeout
        cap = max(1, int(getattr(self.settings, "max_tool_concurrency", 3) or 3))
        loop = asyncio.get_event_loop()
        fut = _ModelCallRunner.submit(
            loop, lambda: planner(*planner_args, **extra),
            cap=cap)
        if fut is None:
            # 在途模型调用已达上限：不再排队积压，本轮按未完成收尾
            self.state.setdefault(
                "incomplete", f"模型调用在途线程已达上限（{cap}），本轮不再发起模型调用")
            return ChatResponse(content=[TextBlock(text="模型调用容量已满，本轮取证结束")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        self.model_requests += 1
        self.action_rounds += 1
        if self.progress is not None:
            self.progress()
        try:
            action = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            # 超时立即返回：不等慢线程；晚回结果由 _ModelCallRunner 丢弃，
            # 且本轮已标记停止，不会再发起工具调用或写现行状态。
            self.last_timeout = timeout
            reason = f"模型规划未在预算内完成：超过 {timeout:.2f}s"
            self.state.setdefault("incomplete", reason)
            self.state["_budget_stop"] = reason
            if self.budget is not None:
                self.budget.exhausted_reason = reason
            raise RuntimeError(reason) from exc
        if not isinstance(action, dict):
            return ChatResponse(content=[TextBlock(text="模型未返回可解析的动作，本轮取证结束")],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        inner = action.get("action") if isinstance(action.get("action"), dict) else action
        if inner.get("stop") or not inner.get("tool"):
            self.action_rounds -= 1  # 成功的结束回复没有选择取证动作。
            if self.progress is not None:
                self.progress()
            return ChatResponse(content=[TextBlock(text=str(inner.get("stop") or "模型选择结束本轮取证"))],
                                is_last=True, finished_reason=FinishedReason.COMPLETED)
        actions = action.get("actions") or [inner]
        blocks = [ToolCallBlock(
            id=str(item.get("call_id") or (f"qp-{self.calls}" if index == 0
                                          else f"qp-{self.calls}-{index}")),
            name=str(item["tool"]),
            input=json.dumps(item.get("arguments") or {}, ensure_ascii=False),
        ) for index, item in enumerate(actions)]
        return ChatResponse(content=blocks, is_last=True,
                            finished_reason=FinishedReason.COMPLETED)


@dataclass
class _Trace:
    calls: list[dict[str, Any]] = field(default_factory=list)
    runtime: dict[str, Any] = field(default_factory=dict)

    def add(self, name: str, arguments: dict[str, Any], ok: bool,
            observation: dict[str, Any] | None = None, error: str = "",
            elapsed: float = 0.0) -> None:
        self.calls.append({
            "tool": name, "arguments": arguments, "ok": ok, "error": error,
            "observation_keys": sorted(observation or {}),
            "elapsed": round(elapsed, 3), "runtime": RUNTIME_QWENPAW,
        })


async def _register(toolkit, tools: list[Any]) -> None:
    for tool in tools:
        await toolkit.add_tool(tool)


def _model_identity(ctx) -> dict[str, Any]:
    client = ctx.model
    bridge = (getattr(ctx.settings, "framework_model", "auto") in ("auto", "bridge")
              and callable(getattr(client, "plan_tool_call", None))
              and getattr(client, "name", "") != "heuristic")
    return {"framework": RUNTIME_QWENPAW,
            "model": f"client:{getattr(client, 'name', '')}" if bridge else OfflineReActModel.name,
            "model_name": getattr(client, "model", "unknown") if bridge else "zhiyunbox-offline-react",
            "model_class": "QwenPawBridgeModel" if bridge else "OfflineReActModel"}


async def _run_agent(ctx, watch, budget, state, goal, admission, trace: _Trace):
    info = trace.runtime
    if not info:
        info.update(_model_identity(ctx))
    registry = build_check_registry(ctx, watch, admission=admission, budget=budget)
    allowed = ["fetch_disclosures", "read_project_evidence", "get_watch_context"]
    settings = ctx.settings
    model_kind = getattr(settings, "framework_model", "auto")
    client = ctx.model
    initial_rounds = budget.rounds

    def progress():
        # 即使外层先超时返回，已开始的规划/工具轮次也必须如实可见。
        budget.rounds = min(initial_rounds + model.action_rounds, budget.max_rounds)
        info.update(tool_calls=budget.tool_calls, model_rounds=model.calls,
                    model_requests=getattr(model, "model_requests", 0))

    def completion():
        if not retrieval_phase_complete(state, trace.calls):
            return False
        if admission is not None:
            accepted, reason = admission()
            if not accepted:
                state["_halt"] = reason
                return False
        return True

    planner = getattr(client, "plan_tool_call", None)
    if (model_kind in ("auto", "bridge") and callable(planner)
            and getattr(client, "name", "") != "heuristic"):
        model = QwenPawBridgeModel(client, settings, state, budget=budget,
                                  completion=completion, progress=progress)
    else:
        model = OfflineReActModel(state, settings, completion=completion, progress=progress)

    toolkit = Toolkit(tools=[])
    tools = []
    for name in allowed:
        spec = registry.specs[name]
        tools.append(_make_function_tool(spec, name, budget, state, admission, trace))
    await _register(toolkit, tools)

    # 框架轮数上限 = 业务轮数 + 1：AgentScope 的 max_iters 数的是"模型轮次"，
    # 最后还要留一轮给模型收尾；若直接等于 max_react_rounds，业务允许的第
    # N 次工具调用会被框架提前砍掉。真正的上限仍由 Budget.can_call/can_round 管。
    max_iters = max(2, int(settings.max_react_rounds) + 1)
    agent = QwenPawAgent(
        name="zhiyunbox-check",
        model=model,
        system_prompt=SYSTEM_PROMPT,
        toolkit=toolkit,
        react_config=ReActConfig(max_iters=max_iters),
        middlewares=[],
        agent_config=AgentProfileConfig(id="zhiyunbox-check", name="zhiyunbox-check",
                                        language="zh"),
    )
    info["agent_class"] = type(agent).__name__
    # 装配也消耗本轮总时限；不能移动预算起点来掩盖冷启动或慢装配。
    timeout = budget.remaining()
    if timeout <= 0:
        reason = "QwenPaw 装配后总时限已用尽，未发起模型或工具调用"
        state.setdefault("incomplete", reason)
        state["_budget_stop"] = reason
        budget.exhausted_reason = reason
        info.update(tool_calls=budget.tool_calls, model_rounds=0, model_requests=0)
        return info
    trusted = {"watch_id": watch.watch_id, "company_id": watch.company_id,
               "project_id": watch.project_id, "cursor": state.get("cursor", "")}
    request = (f"取证目标：{goal}\n"
               f"可信业务上下文：{json.dumps(trusted, ensure_ascii=False)}\n"
               "工具参数只能使用上述真实标识或 Observation 给出的材料标识，"
               "不要用 current、watch_current 等占位符。"
               "先成功查询本公司披露，再读取查询返回的待处理材料；"
               "没有成功查询、材料未读完或来源覆盖不完整时不能声称查证完成。")
    try:
        await asyncio.wait_for(agent.reply(UserMsg("user", request)), timeout=timeout)
    except asyncio.TimeoutError:
        state.setdefault("incomplete", f"QwenPaw 运行未在 {timeout:.1f}s 内完成")
        state["_budget_stop"] = state["incomplete"]
        budget.exhausted_reason = str(state["incomplete"])
    finally:
        # 失败的规划也消耗轮次；本地完成回执不消耗模型请求预算。
        progress()
    return info


def _make_function_tool(spec, name, budget, state, admission, trace):
    async def _invoke(kwargs: dict[str, Any]) -> str:
        if state.get("_budget_stop"):
            # 单工具已超限：本轮不再继续读材料，停在这里交回业务层收尾
            raise RuntimeError(f"本轮已停止继续取数：{state['_budget_stop']}")
        if admission is not None:
            ok, why = admission()
            if not ok:
                state["_halt"] = why
                raise RuntimeError(f"本轮结果未被接受：{why}")
        if not budget.can_call():
            state.setdefault("incomplete", budget.exhausted_reason or "预算已用尽")
            raise RuntimeError(budget.exhausted_reason or "预算已用尽")
        budget.note_call()
        try:
            args = spec.input_model.model_validate(kwargs or {})
        except Exception as exc:
            trace.add(name, kwargs, False, error=f"参数未通过结构校验：{exc}")
            raise RuntimeError(f"参数未通过 {name} 的结构校验：{exc}") from exc
        started = time.monotonic()
        try:
            # 直接调用处理器：处理器内部已有取数/读取/抽取的截止时间与容量门，
            # 不能再用线程池包一层——那会让 asyncio.run 收尾等待工作线程，
            # 把"超时未退出的线程仍占容量"的语义改掉。
            observation = spec.handler(args, state)
        except Exception as exc:
            elapsed = time.monotonic() - started
            # 失败/超时的调用同样要记单工具耗时：慢取数导致本轮未完成时，
            # 预算原因必须落成"单个工具耗时超限"，不能显示成"查完但没材料"。
            if not budget.note_tool_elapsed(elapsed):
                state.setdefault("incomplete", budget.exhausted_reason)
                state["_budget_stop"] = budget.exhausted_reason
            trace.add(name, kwargs, False, error=str(exc), elapsed=elapsed)
            raise
        elapsed = time.monotonic() - started
        if not budget.note_tool_elapsed(elapsed):
            state.setdefault("incomplete", budget.exhausted_reason)
            # 与自建循环一致：单工具超限即停止本轮，不再读下一份
            state["_budget_stop"] = budget.exhausted_reason
        trace.add(name, kwargs, True, observation=observation or {}, elapsed=elapsed)
        return json.dumps(observation or {}, ensure_ascii=False, default=str)

    async def _tool(**kwargs) -> str:
        return await _invoke(kwargs)

    _tool.__name__ = name
    _tool.__doc__ = spec.description or name
    return FunctionTool(_tool, name=name, input_schema=spec.input_model)


def run_retrieval(ctx, watch, budget, state: dict[str, Any], goal: str,
                  admission=None) -> LoopResult:
    """取证循环入口：优先真实 QwenPaw；显式 builtin 或框架缺失时降级并标记。"""
    settings = ctx.settings
    mode = str(getattr(settings, "framework_mode", "auto") or "auto").lower()
    ok, why = availability()
    if mode in ("builtin", "toolloop", "off") or not ok:
        reason = "" if mode in ("builtin", "toolloop", "off") else f"QwenPaw 不可用：{why}"
        result = ToolLoop(ctx, budget, build_check_registry(ctx, watch, admission=admission,
                                                            budget=budget),
                          allowed=["fetch_disclosures", "read_project_evidence",
                                   "get_watch_context"],
                          state=state).run(goal, planner=heuristic_planner)
        state["_runtime"] = {"framework": RUNTIME_BUILTIN, "model": getattr(ctx.model, "name", ""),
                             "fallback_reason": reason}
        setattr(result, "runtime", dict(state["_runtime"]))
        return result

    trace = _Trace(runtime=_model_identity(ctx))
    info = trace.runtime
    error = ""
    # 业务工具是同步处理器，不能共用一个循环线程：慢来源会阻塞其他事项。
    # 每轮使用受容量约束的独立循环，退出时销毁；纯模型线程另行登记与丢弃。
    overall = budget.remaining()
    cancelled = threading.Event()

    def active_admission():
        # 超时先撤回准入，再取消协程。同步业务工具可能正在收尾，不能让它
        # 依赖 asyncio 的下一次调度才得知本轮已被调用方放弃。
        if cancelled.is_set():
            return False, "本轮框架等待已超时，晚回结果不再准入"
        return admission() if admission is not None else (True, "")

    try:
        if overall <= 0:
            raise TimeoutError("剩余总时限已用尽，未启动框架线程")
        info = _RetrievalRunner.run(
            _run_agent(ctx, watch, budget, state, goal, active_admission, trace),
            timeout=overall, cap=settings.max_tool_concurrency, on_timeout=cancelled.set)
    except TimeoutError as exc:
        reason = f"QwenPaw 运行未在 {overall:.2f}s 内完成（{exc}）"
        error = reason
        state.setdefault("incomplete", reason)
        state["_budget_stop"] = reason
        budget.exhausted_reason = reason
    except Exception as exc:  # 框架内部失败：如实记账，按本轮失败处理
        error = f"{type(exc).__name__}: {exc}"
        state.setdefault("incomplete", f"QwenPaw 运行失败：{error}")
    info["fallback_reason"] = ""
    info["tool_calls"] = budget.tool_calls
    if error:
        info["error"] = error
    state["_runtime"] = info
    result = LoopResult(
        calls=[ToolCall(tool=c["tool"], arguments=c["arguments"], ok=c["ok"],
                        observation={}, error=c["error"]) for c in trace.calls],
        stop_reason="" if error else "QwenPaw 循环结束",
        exhausted_reason=str(state.get("incomplete") or ""),
        state=state,
        raw_trace=list(trace.calls),
    )
    setattr(result, "runtime", dict(info))
    return result
