"""业务工具契约。

Pydantic 模型是入参与结构化结果的唯一来源，JSON Schema 由模型派生，
不另写一套参数说明。结构校验通过后，业务层还要核对 owner、
事项范围、当前版本与确认内容——结构合法不等于已获执行授权。
"""
from __future__ import annotations

from typing import Any, Callable

from pydantic import BaseModel, Field

from .models import PresentationKind


# --------------------------------------------------------------------------
# 入参 / 出参
# --------------------------------------------------------------------------
class ResolveSubjectInput(BaseModel):
    company_text: str = ""
    project_text: str = ""


class ResolveSubjectOutput(BaseModel):
    company_id: str = ""
    company_name: str = ""
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    ambiguity: str = ""


class SaveWatchDraftInput(BaseModel):
    draft_id: str = ""
    expected_draft_version: int | None = None
    original_user_text: str
    field_patch: dict[str, Any] = Field(default_factory=dict)
    clarification_answer: str = ""
    idempotency_key: str = ""


class SaveWatchDraftOutput(BaseModel):
    draft_id: str
    version: int
    status: str
    missing_required_fields: list[str] = Field(default_factory=list)
    subject_candidates: list[dict[str, Any]] = Field(default_factory=list)
    unresolved_conditions: list[str] = Field(default_factory=list)
    next_question: str = ""


class CreateWatchInput(BaseModel):
    draft_id: str
    expected_draft_version: int | None = None
    idempotency_key: str = ""


class CreateWatchOutput(BaseModel):
    watch_id: str
    version: int
    saved_fields: dict[str, Any] = Field(default_factory=dict)
    created_task_ids: list[str] = Field(default_factory=list)
    first_check_state: str = ""
    undo_id: str = ""


class GetWatchContextInput(BaseModel):
    watch_id: str


class GetWatchContextOutput(BaseModel):
    context: dict[str, Any] = Field(default_factory=dict)


class FetchDisclosuresInput(BaseModel):
    company_id: str
    # None = 未给出，沿用当前水位；显式传 "" = 放宽查询（补查更早材料）
    since_cursor: str | None = None
    policy_id: str = ""


class FetchDisclosuresOutput(BaseModel):
    documents: list[dict[str, Any]] = Field(default_factory=list)
    cursor: str = ""
    source_status: str = "ok"


class ReadProjectEvidenceInput(BaseModel):
    document_id: str = ""
    document_ids: list[str] = Field(default_factory=list)
    project_id: str = ""


class ReadProjectEvidenceOutput(BaseModel):
    facts: list[dict[str, Any]] = Field(default_factory=list)
    extraction_status: str = ""


class ProposeWatchChangeInput(BaseModel):
    watch_id: str
    expected_version: int | None = None
    explicit_patch: dict[str, Any]
    scope: str = ""
    target_watch_ids: list[str] = Field(default_factory=list)


class ProposeWatchChangeOutput(BaseModel):
    change_id: str
    affected_tasks: list[str] = Field(default_factory=list)
    confirmation_required: bool = False
    preview_hash: str = ""
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)


class ApplyWatchChangeInput(BaseModel):
    change_id: str
    expected_version: int | None = None
    confirmation_token: str = ""
    idempotency_key: str = ""


class ApplyWatchChangeOutput(BaseModel):
    new_version: int
    updated_task_ids: list[str] = Field(default_factory=list)
    undo_id: str = ""
    change_id: str = ""


class CommitCheckResultInput(BaseModel):
    run_id: str
    watch_id: str
    expected_version: int
    evidence_ids: list[str] = Field(default_factory=list)


class CommitCheckResultOutput(BaseModel):
    accepted: bool = False
    stale_reason: str = ""
    decision: str = ""
    decision_reason: str = ""
    event_fingerprint: str = ""
    presentation_kind: str = PresentationKind.NO_ALERT.value
    notification_id: str = ""
    title: str = ""


class HandleNotificationInput(BaseModel):
    notification_id: str
    action: str
    expected_revision: int | None = None


class HandleNotificationOutput(BaseModel):
    attention_state: str = ""
    next_time: str = ""
    undo_id: str = ""


class UndoWatchChangeInput(BaseModel):
    change_id: str
    expected_current_versions: dict[str, int] = Field(default_factory=dict)
    idempotency_key: str = ""


class UndoWatchChangeOutput(BaseModel):
    restored_fields: dict[str, Any] = Field(default_factory=dict)
    conflicts: list[str] = Field(default_factory=list)
    new_version: int = 0


# --------------------------------------------------------------------------
# 工具注册表
# --------------------------------------------------------------------------
TOOLS: dict[str, dict[str, Any]] = {
    "resolve_subject": {"input": ResolveSubjectInput, "output": ResolveSubjectOutput, "writes": False},
    "save_watch_draft": {"input": SaveWatchDraftInput, "output": SaveWatchDraftOutput, "writes": False},
    "create_watch": {"input": CreateWatchInput, "output": CreateWatchOutput, "writes": True},
    "get_watch_context": {"input": GetWatchContextInput, "output": GetWatchContextOutput, "writes": False},
    "fetch_disclosures": {"input": FetchDisclosuresInput, "output": FetchDisclosuresOutput, "writes": False},
    "read_project_evidence": {"input": ReadProjectEvidenceInput, "output": ReadProjectEvidenceOutput, "writes": False},
    "propose_watch_change": {"input": ProposeWatchChangeInput, "output": ProposeWatchChangeOutput, "writes": False},
    "apply_watch_change": {"input": ApplyWatchChangeInput, "output": ApplyWatchChangeOutput, "writes": True},
    "commit_check_result": {"input": CommitCheckResultInput, "output": CommitCheckResultOutput, "writes": True},
    "handle_notification": {"input": HandleNotificationInput, "output": HandleNotificationOutput, "writes": True},
    "undo_watch_change": {"input": UndoWatchChangeInput, "output": UndoWatchChangeOutput, "writes": True},
}


def tool_schemas() -> list[dict[str, Any]]:
    """派生 JSON Schema，供 Tool Calling 使用。"""
    out = []
    for name, spec in TOOLS.items():
        schema = spec["input"].model_json_schema()
        schema.pop("title", None)
        out.append({
            "name": name,
            "description": _DESCRIPTIONS.get(name, ""),
            "parameters": schema,
            "writes_state": spec["writes"],
        })
    return out


_DESCRIPTIONS = {
    "resolve_subject": "把公司或项目的自然语言称呼解析到规范对象候选；有歧义时返回候选而不是猜测。",
    "save_watch_draft": "保存需求草稿：保留原话、已明确字段与逐项来源，返回是否就绪与待澄清项。",
    "create_watch": "从就绪草稿建立关注：一次事务创建关注、依赖任务、首次检查事件与来源记录；幂等。",
    "get_watch_context": "读取当前事项的理由、问题、条件、版本、关联任务与已有材料。",
    "fetch_disclosures": "按公司与来源水位取新材料；失败与无新材料是不同的状态。",
    "read_project_evidence": "读取指定材料并按事实契约抽取候选事实；候选不能直接触发提醒。",
    "propose_watch_change": "生成待应用变更：逐字段前后值、影响的任务与是否需要确认。",
    "apply_watch_change": "应用已保存的变更：校验目标版本、确认令牌与幂等键后提交。",
    "commit_check_result": "提交检查结果：校验执行代次与规则版本后复算三态并按事件身份去重。",
    "handle_notification": "处理提醒：已看、延后或停止当前事项。",
    "undo_watch_change": "撤销一次变更：逐字段校验当前值，冲突不覆盖，不删除新材料。",
}
