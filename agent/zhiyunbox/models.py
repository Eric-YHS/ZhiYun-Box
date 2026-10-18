"""业务数据模型。

Pydantic 是本项目业务工具入参与结构化结果的唯一契约来源，
JSON Schema 由这些模型派生，不另写一套参数说明。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, PrivateAttr

CN_TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# 枚举
# --------------------------------------------------------------------------
class EventType(str, Enum):
    TRIAL_PRODUCTION = "trial_production"
    FORMAL_PRODUCTION = "formal_production"
    USABLE_STATE = "usable_state"
    PROJECT_COMPLETED = "project_completed"
    CONSTRUCTION_CANCELLED = "construction_cancelled"
    PLANNED_PRODUCTION = "planned_production"
    PROJECT_INCOME = "project_income"


EVENT_TYPE_LABEL = {
    "trial_production": "试生产",
    "formal_production": "正式投产",
    "usable_state": "达到可使用状态",
    "project_completed": "项目结项",
    "construction_cancelled": "取消/终止建设",
    "planned_production": "计划投产",
    "project_income": "项目收入",
}


class StatementType(str, Enum):
    ACTUAL = "actual"
    PLANNED = "planned"
    FORECAST = "forecast"


class VerificationStatus(str, Enum):
    CANDIDATE = "candidate"
    ACCEPTED = "accepted"
    UNRESOLVED = "unresolved"
    REJECTED = "rejected"


class IncomeAssertion(str, Enum):
    REALIZED = "realized"
    NONE = "none"
    UNKNOWN = "unknown"


class DecisionState(str, Enum):
    MATCHED = "matched"
    NOT_MATCHED = "not_matched"
    UNRESOLVED = "unresolved"


class TriggerReason(str, Enum):
    INITIAL = "initial"
    RULE_REEVALUATION = "rule_reevaluation"
    SOURCE_UPDATE = "source_update"
    SCHEDULED_REVIEW = "scheduled_review"


class PresentationKind(str, Enum):
    EXISTING_RESULT = "existing_result"
    NEW_CHANGE = "new_change"
    REVIEW_DUE = "review_due"
    NO_ALERT = "no_alert"


class TaskKind(str, Enum):
    RETRIEVAL = "retrieval"
    VERIFY = "verify"
    NOTIFY = "notify"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STOPPED = "stopped"


class WatchStatus(str, Enum):
    ACTIVE = "active"
    STOPPED = "stopped"


class DraftStatus(str, Enum):
    NEEDS_CLARIFICATION = "needs_clarification"
    READY = "ready"
    CREATED = "created"
    CANCELLED = "cancelled"


class Intent(str, Enum):
    CREATE_WATCH = "create_watch"
    CORRECT_WATCH = "correct_watch"
    HANDLE_NOTIFICATION = "handle_notification"
    QUERY_CONTEXT = "query_context"
    UNKNOWN = "unknown"


class ConditionMode(str, Enum):
    PRODUCTION = "production"
    INCOME_EVIDENCE = "income_evidence"


# --------------------------------------------------------------------------
# 需求理解
# --------------------------------------------------------------------------
class SubjectCandidate(BaseModel):
    company_id: str = ""
    company_name: str = ""
    project_id: str = ""
    project_name: str = ""
    source_span: str = ""
    confidence: float = 0.0
    ambiguity: str = ""


class ConditionProposal(BaseModel):
    mode: ConditionMode | None = None
    raw_text: str = ""
    source_span: str = ""
    supported: bool = False
    unsupported_reason: str = ""


class NegatedCondition(BaseModel):
    text: str
    source_span: str = ""


class UnknownCondition(BaseModel):
    text: str
    source_span: str = ""
    reason: str = ""


class FieldPatch(BaseModel):
    """明确修改的字段；逐字段带原话出处与前后值。"""
    field: Literal["question", "reason", "condition", "schedule", "status"]
    before: str = ""
    after: str = ""
    source_span: str = ""


class UnderstandingResult(BaseModel):
    """模型输出的结构化理解候选；是否可执行由业务层校验决定。"""
    intent: Intent = Intent.UNKNOWN
    subject_candidates: list[SubjectCandidate] = Field(default_factory=list)
    question: str = ""
    question_source_span: str = ""
    question_derived_from_condition: bool = False
    reason: str = ""
    reason_source_span: str = ""
    condition: ConditionProposal | None = None
    negated_conditions: list[NegatedCondition] = Field(default_factory=list)
    unknown_conditions: list[UnknownCondition] = Field(default_factory=list)
    missing_required_fields: list[str] = Field(default_factory=list)
    explicit_patch: list[FieldPatch] = Field(default_factory=list)
    affected_scope: str = ""
    target_watch_ids: list[str] = Field(default_factory=list)
    multi_target: bool = False
    drop_unknown_conditions: bool = False
    clarification_question: str = ""
    explanation: str = ""


# --------------------------------------------------------------------------
# 关注事项
# --------------------------------------------------------------------------
class WatchCondition(BaseModel):
    """现行提醒条件。首版仅支持正式投产与项目收入证据两类。"""
    mode: ConditionMode
    raw_text: str = ""
    source_span: str = ""
    params: dict[str, Any] = Field(default_factory=dict)

    def label(self) -> str:
        if self.mode == ConditionMode.PRODUCTION:
            return "正式投产时提醒"
        return "有项目收入证据时提醒"


class Watch(BaseModel):
    watch_id: str
    owner_id: str
    company_id: str = ""
    company_name: str = ""
    project_id: str = ""
    project_name: str = ""
    question: str = ""
    question_source: str = ""
    reason_original: str = ""
    reason_current: str = ""
    # reason_current的用户原话出处；最初理由/出处由reason_original及创建草稿/事件保留。
    reason_source: str = ""
    condition: WatchCondition
    condition_origin: str = ""
    negated_conditions: list[NegatedCondition] = Field(default_factory=list)
    unknown_conditions: list[UnknownCondition] = Field(default_factory=list)
    version: int = 1
    status: WatchStatus = WatchStatus.ACTIVE
    schedule: str = "30 19 * * *"
    review_at: str = ""
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class WatchDraft(BaseModel):
    draft_id: str
    owner_id: str
    version: int = 1
    status: DraftStatus = DraftStatus.NEEDS_CLARIFICATION
    original_user_text: str = ""
    subject_candidates: list[SubjectCandidate] = Field(default_factory=list)
    resolved_company_id: str = ""
    resolved_company_name: str = ""
    resolved_project_id: str = ""
    resolved_project_name: str = ""
    question: str = ""
    question_source_span: str = ""
    reason: str = ""
    reason_source_span: str = ""
    condition: WatchCondition | None = None
    negated_conditions: list[NegatedCondition] = Field(default_factory=list)
    unknown_conditions: list[UnknownCondition] = Field(default_factory=list)
    missing_required_fields: list[str] = Field(default_factory=list)
    clarification_answers: list[dict[str, str]] = Field(default_factory=list)
    next_question: str = ""
    created_watch_id: str = ""
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


# --------------------------------------------------------------------------
# 资料与事实
# --------------------------------------------------------------------------
class Document(BaseModel):
    doc_id: str
    source_id: str = "local-corpus"
    policy_id: str = ""
    company_id: str = ""
    company_name: str = ""
    project_id: str = ""
    project_name: str = ""
    title: str = ""
    doc_type: str = ""
    published_at: str = ""
    url: str = ""
    content: str = ""
    coverage_complete: bool = True
    coverage_note: str = ""
    retrieved_at: str = Field(default_factory=now_iso)

    @property
    def document_hash(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()[:16]


class Evidence(BaseModel):
    evidence_id: str
    owner_id: str = ""
    watch_id: str = ""
    company_id: str = ""
    project_id: str = ""
    source_id: str = ""
    doc_id: str = ""
    source_url: str = ""
    document_hash: str = ""
    title: str = ""
    published_at: str = ""
    retrieved_at: str = Field(default_factory=now_iso)
    content: str = ""
    read_coverage: dict[str, Any] = Field(default_factory=dict)
    rights_policy_id: str = ""
    supersedes_evidence_id: str = ""


class Fact(BaseModel):
    fact_id: str
    evidence_id: str = ""
    owner_id: str = ""
    watch_id: str = ""
    company_id: str = ""
    project_id: str = ""
    event_type: EventType
    statement_type: StatementType = StatementType.ACTUAL
    event_date: str = ""          # 事实发生日
    effective_at: str = ""        # 状态截至日
    effective_period: str = ""    # 报告期
    time_source_span: str = ""
    metric: str = ""
    income_assertion: IncomeAssertion | None = None
    value: float | None = None
    unit: str = ""
    source_span: str = ""
    verification_status: VerificationStatus = VerificationStatus.CANDIDATE
    contradicts_fact_ids: list[str] = Field(default_factory=list)
    note: str = ""
    created_at: str = Field(default_factory=now_iso)

    def period_sort_key(self) -> tuple[str, float]:
        from .timeutil import period_end

        return (self.effective_period, period_end(self.effective_period))


class DisclosureEvent(BaseModel):
    event_id: str
    fingerprint: str
    # Empty fields denote legacy history; never infer a current business owner
    # from public company/project identity or a mixed historical Fact list.
    owner_id: str = ""
    watch_id: str = ""
    company_id: str = ""
    project_id: str = ""
    event_type: str = ""
    event_date_or_period: str = ""
    event_revision: int = 1
    fact_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    supersedes_revision: int = 0


# --------------------------------------------------------------------------
# 任务 / 执行 / 检查
# --------------------------------------------------------------------------
class Task(BaseModel):
    task_id: str
    owner_id: str
    watch_id: str
    kind: TaskKind
    dependency_fields: list[str] = Field(default_factory=list)
    plan_version: int = 1
    status: TaskStatus = TaskStatus.PENDING
    next_run_at: str = ""
    last_attempt_at: str = ""
    last_success_at: str = ""
    source_cursors_by_provider: dict[str, str] = Field(default_factory=dict)
    coverage: dict[str, Any] = Field(default_factory=dict)
    evaluated_version: int = 0
    lease_generation: int = 0
    consecutive_failures: int = 0
    last_error: str = ""
    updated_at: str = Field(default_factory=now_iso)


class WatchExecution(BaseModel):
    owner_id: str
    watch_id: str
    lease_owner: str = ""
    lease_generation: int = 0
    lease_until: str = ""
    pending_trigger_reasons: list[str] = Field(default_factory=list)
    updated_at: str = Field(default_factory=now_iso)


class CheckRun(BaseModel):
    run_id: str
    task_id: str
    owner_id: str
    watch_id: str
    rule_version: int = 0
    trigger_reason: TriggerReason = TriggerReason.SCHEDULED_REVIEW
    # 同步初查/补查与 Outbox 使用同一请求身份；空值保留旧记录/手动检查语义。
    request_event_id: str = ""
    # 补查服务的原始初查请求；由已落盘的失败运行和事件因果核对后填写。
    origin_request_event_id: str = ""
    # 仅描述本次调用是否复用了历史结果，不改写原 run 的审计记录。
    _request_reused: bool = PrivateAttr(default=False)
    lease_generation: int = 0
    lease_owner: str = ""
    notification_id: str = ""
    tool_trace: list[dict[str, Any]] = Field(default_factory=list)
    budget: dict[str, Any] = Field(default_factory=dict)
    started_at: str = Field(default_factory=now_iso)
    finished_at: str = ""
    documents_seen: int = 0
    # None 表示旧记录未记覆盖；0 才能证明本轮没有尚未读取的材料。
    unread_documents: int | None = Field(default=None, ge=0)
    evidence_ids: list[str] = Field(default_factory=list)
    fact_ids: list[str] = Field(default_factory=list)
    decision: DecisionState = DecisionState.UNRESOLVED
    matched_fact_ids: list[str] = Field(default_factory=list)
    decision_reason: str = ""
    relevance_to_reason: str = ""
    interpretation: str = ""
    error: str = ""
    stale_reason: str = ""
    status: str = "running"  # running | committed | stale | failed
    source_status: str = "ok"  # ok | no_material | failed | incomplete
    # 本轮由哪个运行时执行：framework=qwenpaw|builtin_toolloop，model=实际模型标记，
    # 降级时带 fallback_reason。不得把降级写成 QwenPaw 成功。
    runtime: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# 提醒 / 变更
# --------------------------------------------------------------------------
class Notification(BaseModel):
    notification_id: str
    owner_id: str
    watch_id: str
    # Generation-time version; reassessment must not rewrite this historical
    # rule/condition/reason snapshot to authorize an obsolete pending delivery.
    rule_version: int = 0
    evidence_ids: list[str] = Field(default_factory=list)
    event_id: str = ""
    event_fingerprint: str = ""
    trigger_reason: str = ""
    event_revision: int = 1
    presentation_kind: PresentationKind = PresentationKind.NO_ALERT
    reason_snapshot: str = ""
    condition_snapshot: str = ""
    before: str = ""
    after: str = ""
    interpretation: str = ""
    title: str = ""
    body: str = ""
    delivery_state: str = "pending"   # pending | claimed | sent | cancelled
    attention_state: str = "unread"   # unread | read | snoozed | withdrawn
    snooze_until: str = ""
    revision: int = 1
    dispatch_claim_generation: int = 0
    created_at: str = Field(default_factory=now_iso)


class ChangeSet(BaseModel):
    change_id: str
    owner_id: str
    watch_id: str = ""
    expected_version: int = 0
    # 批量纠正：逐目标绑定预期版本与前后值，整批成功才生效
    target_watch_ids: list[str] = Field(default_factory=list)
    expected_versions_by_watch: dict[str, int] = Field(default_factory=dict)
    before_by_watch: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Full before/after condition and derived question provenance, per target.
    # Old JSON defaults to empty; services keeps its legacy undo path.
    field_states_by_watch: dict[str, dict[str, Any]] = Field(default_factory=dict)
    scope: str = ""
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    affected_task_ids: list[str] = Field(default_factory=list)
    confirmation_required: bool = False
    confirmation_token: str = ""
    confirmation_expires_at: str = ""
    preview_hash: str = ""
    applied_at: str = ""
    inverse_patch: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = ""
    field_sources: dict[str, str] = Field(default_factory=dict)
    # 未支持的附加条件：整批变更在用户确认"只按可支持部分生效"前不得应用，
    # 原规则继续有效；确认后这些条件原样留存到事项上备后续澄清
    unknown_conditions: list[str] = Field(default_factory=list)
    # 元数据删除与现行规则改动分开：只删待支持要求不增加规则版本或重评。
    drop_unknown_texts: list[str] = Field(default_factory=list)
    removed_unknown_by_watch: dict[str, list[UnknownCondition]] = Field(default_factory=dict)
    changed_watch_ids: list[str] = Field(default_factory=list)
    simplification_note: str = ""
    status: str = "preview"  # preview | applied | undone | rejected
    created_at: str = Field(default_factory=now_iso)


class OutboxEvent(BaseModel):
    event_id: str
    owner_id: str
    watch_id: str = ""            # 撤销/停止时按事项取消，不能只按 aggregate_id
    aggregate_type: str = ""
    aggregate_id: str = ""
    version: int = 0
    kind: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"  # pending | processing | done | failed | cancelled
    attempts: int = 0
    available_at: str = Field(default_factory=now_iso)
    last_error: str = ""
    claim_owner: str = ""         # 领取者：崩溃后靠 claim_until 过期回收
    claim_until: str = ""
    created_at: str = Field(default_factory=now_iso)


class BusinessEvent(BaseModel):
    event_id: str
    owner_id: str
    object_type: str = ""
    object_id: str = ""
    object_version: int = 0
    kind: str = ""
    original_user_text: str = ""
    confirmed_fields: dict[str, Any] = Field(default_factory=dict)
    explanation: str = ""
    created_at: str = Field(default_factory=now_iso)


class MemoryProjection(BaseModel):
    projection_id: str
    owner_id: str
    agent_id: str = ""
    working_dir: str = ""
    watch_id: str = ""
    scope: str = ""
    source_event_id: str = ""
    business_version: int = 0
    # 生命周期类型：rule（随版本更替的规则/条件）/ reason（关注理由与主体）/
    # fact（来自证据的历史事实）/ history（纠正、撤销等来由记录）。
    # rule 随版本替代，reason 只在理由字段被修改时替代。
    kind: str = ""
    reason_snapshot: str | None = None
    file_ref: str = ""
    content_hash: str = ""
    projection_version: int = 1
    status: str = "pending"  # pending | indexed | degraded
    created_at: str = Field(default_factory=now_iso)
