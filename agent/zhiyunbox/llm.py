"""模型接入。

真实路径：OpenAI 兼容 HTTP 接口（DashScope 兼容模式、vLLM、OpenRouter 等）。
离线路径：HeuristicModel——不调用外部服务，供无凭据环境与回归测试使用，
它执行的是文本解析而不是返回预制答案；真实模型接入后同一链路改走 HTTP。
"""
from __future__ import annotations

import json
import math
from typing import Any, Protocol

import httpx

from .config import Settings

JSON_INSTRUCTION = (
    "只输出一个 JSON 对象，不要输出解释、markdown 代码块或多余文字。"
    "字段含义严格按给定 schema；无法从原文得到的内容留空字符串，不要推测。"
)


class ModelError(RuntimeError):
    def __init__(self, message: str, *, category: str = "model_error") -> None:
        super().__init__(message)
        self.category = category


class ModelClient(Protocol):
    name: str

    def complete_json(self, system: str, user: str, *, max_tokens: int = 1500,
                      timeout: float | None = None) -> dict[str, Any]: ...

    def plan_tool_call(self, system: str, user: str,
                       schemas: list[dict[str, Any]],
                       timeout: float | None = None) -> dict[str, Any] | None: ...


class OpenAICompatClient:
    """OpenAI 兼容 Chat Completions 接口。"""

    name = "openai_compat"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = (settings.model_base_url or "").rstrip("/")
        self.model = settings.model_name or ""
        self.api_key = settings.get_api_key()
        if not (self.base_url and self.model and self.api_key):
            raise ModelError(f"模型配置不完整：{settings.missing_model_reason()}")

    def plan_tool_call(self, system: str, user: str,
                       schemas: list[dict[str, Any]],
                       timeout: float | None = None) -> dict[str, Any] | None:
        """兼容原单动作规划器；原生消息历史走 plan_messages。"""
        result = self.plan_messages([
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ], schemas, timeout=timeout)
        action = dict(result["action"])
        action.pop("call_id", None)
        return {"action": action}

    def plan_messages(self, messages: list[dict[str, Any]],
                      schemas: list[dict[str, Any]],
                      timeout: float | None = None) -> dict[str, Any]:
        """发送标准消息历史，保留角色、工具调用编号及每份 Observation。

        输入由 AgentScope formatter 生成；不把 assistant/tool 改成用户文本。
        返回 actions 保留同一响应的全部调用，action 是首项兼容视图。
        每次只发一个 HTTP 请求，重试与总时限由外层业务预算负责。
        """
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": 800,
            "tools": [
                {"type": "function",
                 "function": {"name": s["name"], "description": s.get("description", ""),
                              "parameters": s.get("parameters", {})}}
                for s in schemas
            ],
            "tool_choice": "auto",
        }
        message = self._request_message(payload, timeout=timeout, purpose="模型工具调用失败")
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list):
            raise ModelError("模型工具调用失败：tool_calls 必须是列表")
        actions = []
        seen_ids = set()
        for call in calls:
            try:
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    raise ValueError()
                fn = call["function"]
                name = fn["name"]
                call_id = call.get("id") or ""
                if not isinstance(name, str) or not name or not isinstance(call_id, str):
                    raise ValueError()
                arguments = json.loads(fn.get("arguments") or "{}")
                if not isinstance(arguments, dict) or (call_id and call_id in seen_ids):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                # 非法参数不能被静默改为 {} 后交给工具执行。
                raise ModelError("模型工具调用失败：调用字段、参数对象或编号无效") from None
            if call_id:
                seen_ids.add(call_id)
            actions.append({"tool": name, "arguments": arguments, "call_id": call_id})
        if actions:
            return {"action": actions[0], "actions": actions}
        content = message.get("content") or ""
        if not isinstance(content, str):
            raise ModelError("模型工具调用失败：结束消息必须是文本")
        return {"action": {"stop": content[:200] or "模型未选择工具"}, "actions": []}

    def complete_json(self, system: str, user: str, *, max_tokens: int = 1500,
                      timeout: float | None = None) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        message = self._request_message(payload, timeout=timeout, purpose="模型调用失败")
        content = message.get("content")
        if not isinstance(content, str):
            raise ModelError("模型调用失败：JSON 回复必须是文本")
        return _parse_json(content)

    def _request_message(self, payload: dict[str, Any], *, timeout: float | None,
                         purpose: str) -> dict[str, Any]:
        """单次有界请求；错误不包含原异常、响应正文、URL 或鉴权信息。"""
        try:
            limit = float(self.settings.request_timeout)
            if timeout is not None:
                remaining = float(timeout)
                if not math.isfinite(remaining) or remaining <= 0:
                    raise ValueError()
                limit = min(limit, remaining)
        except (TypeError, ValueError):
            raise ModelError(f"{purpose}：请求预算必须是有限正数") from None
        if not math.isfinite(limit) or limit <= 0:
            raise ModelError(f"{purpose}：请求预算必须是有限正数")
        if self.settings.disable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        failure = ""
        category = "model_error"
        try:
            r = httpx.post(f"{self.base_url}/chat/completions", json=payload,
                           headers={"Authorization": f"Bearer {self.api_key}",
                                    "Content-Type": "application/json"}, timeout=limit)
            r.raise_for_status()
            choice = r.json()["choices"][0]
            message = choice["message"]
            if not isinstance(message, dict):
                raise ValueError()
        except httpx.TimeoutException:
            failure = "请求超时"
            category = "request_timeout"
        except httpx.HTTPStatusError as exc:
            failure = f"HTTP {exc.response.status_code}"
        except httpx.RequestError:
            failure = "网络请求失败"
        except (KeyError, IndexError, TypeError, ValueError):
            failure = "响应结构无效"
        except Exception as exc:
            failure = f"请求失败（{type(exc).__name__}）"
        if failure:
            # 在 except 之外抛出，避免原始异常成为 traceback 的 cause/context。
            raise ModelError(f"{purpose}：{failure}", category=category)
        finish = choice.get("finish_reason")
        if finish == "length":
            raise ModelError(f"{purpose}：输出达到长度上限，回复不完整",
                             category="response_truncated")
        if finish not in (None, "", "stop", "tool_calls", "function_call"):
            raise ModelError(f"{purpose}：模型回复未正常完成", category="response_incomplete")
        return message


class HeuristicModel:
    """离线解析型模型：按规则从文本中抽取结构化内容。

    用途：无模型凭据时让整条链路可运行，以及让回归测试确定性可复现。
    它不是"预制答案"：输入任意文本都会重新解析，未匹配到就返回空字段。
    """

    name = "heuristic"

    def __init__(self, settings: Settings | None = None, degraded_reason: str = "") -> None:
        self.settings = settings
        self.degraded_reason = degraded_reason

    def complete_json(self, system: str, user: str, *, max_tokens: int = 1500,
                      timeout: float | None = None) -> dict[str, Any]:
        if "你是需求理解" in system or "需求理解" in system[:40]:
            from .understand import heuristic_understanding

            return heuristic_understanding(user)
        if "披露事实抽取" in system or "事实抽取" in system[:40]:
            from .extraction import heuristic_extraction

            return heuristic_extraction(user)
        return {}

    def plan_tool_call(self, system: str, user: str,
                       schemas: list[dict[str, Any]],
                       timeout: float | None = None) -> dict[str, Any] | None:
        """离线模型没有工具调用能力：返回 None，由调用方用确定性规划器兜底。"""
        return None


def _parse_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
        raise ModelError(f"模型返回不是合法 JSON：{exc}") from exc


def build_model(settings: Settings) -> ModelClient:
    """优先真实模型；缺凭据时降级为离线解析型模型，并说明缺什么。"""
    provider = settings.resolved_provider()
    if provider == "openai_compat":
        return OpenAICompatClient(settings)
    if provider == "none":
        raise ModelError(
            "未配置可用模型。"
            f"缺少：{settings.missing_model_reason()}。"
            "可设置 ZHIYUNBOX_MODEL_PROVIDER=heuristic 使用离线解析型模型跑通链路。"
        )
    # auto 且没有凭据：降级，保证不依赖模型的工程与测试能继续跑
    return HeuristicModel(settings, degraded_reason=settings.missing_model_reason())
