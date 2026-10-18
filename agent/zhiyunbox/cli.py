"""智云盒 Agent 命令行入口。

    python -m zhiyunbox.cli doctor
    python -m zhiyunbox.cli ask "帮我盯华曦新材料的一期项目，正式投产时提醒我，我看好新增产能"
    python -m zhiyunbox.cli watches
    python -m zhiyunbox.cli check <watch_id>
    python -m zhiyunbox.cli ask "我关心的是这条产线能否贡献收入，不是投产就提醒" --watch <watch_id>
    python -m zhiyunbox.cli inbox
    python -m zhiyunbox.cli serve
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# 绝对脚本入口也走同一个main，复制提示到新目录无需重设PYTHONPATH。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "zhiyunbox"

from .app import AppContext
from .config import Settings
from .orchestrator import Orchestrator
from .runtime import OutboxConsumer, WatchExecutor, recover
from .storage import NotFound


def _flag_bool(value: str) -> bool:
    if value not in ("0", "1"):
        raise argparse.ArgumentTypeError("开关取0或1")
    return value == "1"


# 一处定义：参数解析、上下文装配和后续提示共用；从不包含密钥值。
_CONTEXT_FLAGS = {
    "root": ("root", str), "db": ("db_path", str), "owner": ("owner_id", str),
    "provider": ("model_provider", str), "source": ("source_mode", str),
    "corpus": ("corpus_dir", str), "replay": ("replay_path", str),
    "memory": ("memory_enabled", _flag_bool), "memory_backend": ("memory_backend", str),
    "memory_dir": ("memory_working_dir", str), "memory_agent": ("memory_agent_id", str),
    "announcement_registry": ("announcement_registry", str), "announcement_dir": ("announcement_dir", str),
    "model_profile": ("model_profile", str), "model_url": ("model_base_url", str),
    "model": ("model_name", str), "api_key_env": ("api_key_env", str),
    "framework": ("framework_mode", str), "framework_model": ("framework_model", str),
    "source_url": ("http_base_url", str), "timezone": ("timezone", str),
    "default_cron": ("default_cron", str), "request_timeout": ("request_timeout", float),
    "disable_thinking": ("disable_thinking", _flag_bool),
    **{name: (name, int) for name in ("announcement_window_days", "announcement_page_size",
        "max_react_rounds", "max_tool_calls", "max_tool_concurrency", "max_documents_per_check")},
    **{name: (name, float) for name in ("max_round_seconds", "max_tool_seconds")},
}


def _context_args(ctx) -> list[str]:
    values = []
    for flag, (field, _type) in _CONTEXT_FLAGS.items():
        value = getattr(ctx.settings, field)
        if isinstance(value, Path):
            value = value.resolve()
        if flag == "provider" and ctx.model.name in ("heuristic", "replay", "openai_compat"):
            value = ctx.model.name
        value = int(value) if isinstance(value, bool) else value if value is not None else ""
        values.append(f"--{flag.replace('_', '-')}={value}")
    return values


_URL_CONTINUATION = ("地址带身份或查询字段，未生成可复制命令。请沿用本次完整配置继续操作"
                     "（同一数据库、用户、记忆目录及原地址配置）。")


def _command(ctx, *args: str) -> str | None:
    """PowerShell5.1原样传参；--key=也能保留空profile，且不执行参数中的$。"""
    try:
        for value in (ctx.settings.model_base_url, ctx.settings.http_base_url):
            parts = urlsplit(value or "")
            if "@" in parts.netloc or parts.query:
                return None  # 不猜供应商凭据字段名，也不删改地址生成错误目标。
    except ValueError:
        return None
    values = [sys.executable, str(Path(__file__).resolve()), *_context_args(ctx)]
    return "& " + " ".join("'" + str(value).replace("'", "''") + "'" for value in [*values, *args])


def _reply_commands(ctx, reply) -> list[tuple[str, tuple[str, ...]]]:
    data = reply.data
    change, watch = data.get("change_id"), data.get("watch_id")
    if change and data.get("pending"):
        return [("确认生效", ("ask", f"确认 chg={change} tok={data['confirmation_token']}")),
                ("取消预览", ("ask", f"取消 chg={change}"))]
    if change and ("reevaluation" in data or "reevaluations" in data):
        actions = [("查看这次变化", ("change", change)), ("撤销这次修改", ("undo", change))]
        watches = []
        for wid in data.get("targets") or ([watch] if watch else []):
            try:
                watches.append(ctx.store.get_watch(wid))
            except NotFound:
                continue
        return actions + [(label, args) for label, args in _watch_continuation_actions(ctx, watches)
                          if args[0] == "serve"]
    if watch:
        actions = [("查看事项", ("watch", watch)), ("修改条件", ("ask", "你的新要求", "--watch", watch))]
        if data.get("first_check", {}).get("source_status") == "incomplete":
            actions.insert(0, ("继续查证", ("check", watch)))
        if "first_check" in data:
            actions.append(("启动本用户调度（15分钟）", ("serve", "--seconds", "900")))
        return actions
    if data.get("draft_id"):
        return [("补充回答", ("ask", "你的补充", "--draft", data["draft_id"]))]
    return []


def _watch_continuation_actions(ctx, watches) -> list[tuple[str, tuple[str, ...]]]:
    owned = {w.watch_id: w for w in watches if w.owner_id == ctx.owner_id}
    actions = [("查看事项", ("watch", wid)) for wid in owned]
    if any(w.status.value == "active" for w in owned.values()):
        actions.append(("启动本用户调度（15分钟）", ("serve", "--seconds", "900")))
    return actions


def _print_watch_continuation(ctx, watches) -> None:
    actions = _watch_continuation_actions(ctx, watches)
    _print_actions(ctx, actions, binding="、".join(args[1] for _label, args in actions if args[0] == "watch"))


def _print_actions(ctx, actions, *, binding: str = "") -> None:
    if any(args[0] == "serve" for _label, args in actions):
        print("\n本命令返回后不会驻留调度。下方 serve 处理本用户活动事项的到期任务与队列补办，"
              "运行15分钟；未完成可沿同一配置继续，停止事项不会恢复。")
    for label, args in actions:
        command = _command(ctx, *args)
        if command is None:
            print("\n" + _URL_CONTINUATION)
            print("后续操作：" + "、".join(label for label, _args in actions))
            print(f"操作标识：{binding}")
            return
        print(f"\n{label}：{command}")


def _print_reply(ctx, reply) -> None:
    print(reply.text)
    binding = next((reply.data[key] for key in ("change_id", "watch_id", "draft_id") if reply.data.get(key)), "")
    _print_actions(ctx, _reply_commands(ctx, reply), binding=binding)


def _managed_contexts(command):
    """命令返回、报错或中断都先关闭其创建的上下文。"""
    @wraps(command)
    def run(args):
        contexts = []
        args._contexts = contexts
        try:
            return command(args)
        finally:
            command_failed = sys.exc_info()[0] is not None
            close_error = None
            # 先关后开的资源；一个关闭失败不妨碍其余资源收尾。
            for ctx in reversed(contexts):
                try:
                    ctx.close()
                except Exception as exc:
                    print(f"关闭资源失败：{exc.__class__.__name__}", file=sys.stderr)
                    close_error = close_error or exc
            del args._contexts
            if close_error is not None and not command_failed:
                raise close_error
    return run


def _load_ctx(args, **overrides) -> AppContext:
    fields = {field: getattr(args, flag) for flag, (field, _type) in _CONTEXT_FLAGS.items()
              if getattr(args, flag, None) is not None}
    ctx = AppContext.load(**{**fields, **overrides})
    args._contexts.append(ctx)
    return ctx


def _ctx(args) -> AppContext:
    return _load_ctx(args)


def _print(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1, default=str))


@_managed_contexts
def cmd_doctor(args) -> int:
    # 报告的就是实际生效的配置：--db/--owner 等覆盖必须体现在输出里，
    # 不能报了默认路径却用另一个库（所见非所用）
    ctx = _ctx(args)
    s = ctx.settings
    s.ensure_dirs()
    info = {
        "python": sys.version.split()[0],
        "db_path": str(s.db_path),
        "corpus": str(s.corpus_dir),
        "owner": s.owner_id,
        "timezone": s.timezone,
        "default_cron": s.default_cron,
        "model_provider": s.resolved_provider(),
        "model_in_use": ctx.describe_model(),
        "model_ready": ctx.model.name != "heuristic",
        "missing_model": s.missing_model_reason() if s.resolved_provider() != "openai_compat" else "",
        "source_mode": s.source_mode,
        "source_id": getattr(ctx.source, "source_id", "?"),
        "memory": _memory_info(ctx),
        "registry_companies": len(ctx.registry.companies),
        "registry_projects": len(ctx.registry.projects),
        "qwenpaw_installed": _qwenpaw_installed(),
    }
    _print(info)
    return 0


def _qwenpaw_installed() -> bool:
    try:
        import qwenpaw  # noqa: F401
        return True
    except Exception:
        return False


def _memory_info(ctx) -> dict[str, Any]:
    from .memory import MemoryAdapter

    return MemoryAdapter(ctx).describe()


def _drain(ctx) -> None:
    """同进程顺便消费 Outbox：提交后的异步工作在这里落地（首版投递到本地收件箱）。"""
    try:
        OutboxConsumer(ctx).process()
    except Exception:
        pass


@_managed_contexts
def cmd_ask(args) -> int:
    ctx = _ctx(args)
    orch = Orchestrator(ctx)
    reply = orch.handle(args.text, draft_id=args.draft or "", clarification_answer=args.answer or "",
                        active_watch_id=args.watch or "")
    _drain(ctx)
    _print_reply(ctx, reply)
    if args.json:
        print("\n--- 结构化结果 ---")
        _print(reply.data)
    return 0


@_managed_contexts
def cmd_watches(args) -> int:
    ctx = _ctx(args)
    rows = []
    for w in ctx.store.list_watches(ctx.owner_id):
        rows.append({"watch_id": w.watch_id, "company": w.company_name, "project": w.project_name,
                     "condition": w.condition.label(), "version": w.version,
                     "status": w.status.value, "schedule": w.schedule,
                     "question": w.question, "reason": w.reason_current})
    _print(rows)
    return 0


@_managed_contexts
def cmd_watch(args) -> int:
    ctx = _ctx(args)
    svc = Orchestrator(ctx)
    reply = svc._query(args.watch_id)
    print(reply.text)
    return 0


@_managed_contexts
def cmd_inbox(args) -> int:
    ctx = _ctx(args)
    rows = []
    for n in ctx.store.list_notifications(ctx.owner_id, watch_id=args.watch):
        rows.append({"id": n.notification_id, "watch": n.watch_id, "kind": n.presentation_kind.value,
                     "revision": n.event_revision, "state": n.attention_state,
                     "delivery": n.delivery_state, "title": n.title})
    _print(rows)
    return 0


@_managed_contexts
def cmd_read(args) -> int:
    ctx = _ctx(args)
    n = ctx.store.get_notification(args.notification_id)
    if n.owner_id != ctx.owner_id:
        raise PermissionError("提醒不属于当前用户")
    print(n.title)
    print(n.body)
    return 0


@_managed_contexts
def cmd_check(args) -> int:
    ctx = _ctx(args)
    ex = WatchExecutor(ctx)
    result = ex.wake(args.watch_id, args.reason)
    _drain(ctx)
    _print(result)
    return 0


@_managed_contexts
def cmd_change(args) -> int:
    ctx = _ctx(args)
    ch = ctx.store.get_change(args.change_id)
    if ch.owner_id != ctx.owner_id:
        raise PermissionError("变更不属于当前用户")
    _print({"change_id": ch.change_id, "watch_id": ch.watch_id, "status": ch.status,
            "scope": ch.scope, "before": ch.before, "after": ch.after,
            "affected_tasks": ch.affected_task_ids, "applied_at": ch.applied_at,
            "inverse_patch": ch.inverse_patch, "field_sources": ch.field_sources})
    return 0


@_managed_contexts
def cmd_undo(args) -> int:
    ctx = _ctx(args)
    from .services import ChangeService
    from .orchestrator import format_change_lines

    ch, w, conflicts = ChangeService(ctx).undo(args.change_id)
    if conflicts:
        print("存在冲突，未覆盖：")
        for c in conflicts:
            print(f"  - {c}")
        return 2
    # 撤销后现行条件变了：按新版本补记现行规则（旧版规则自动失效）与来由，
    # 保留"条件曾改过又被撤销"的历史证据，不让旧规则冒充现行规则
    restored_watches = [ctx.store.get_watch(wid) for wid in ch.target_watch_ids or [ch.watch_id]]
    try:
        from .memory import MemoryAdapter

        mem = MemoryAdapter(ctx)
        for restored in restored_watches:
            mem.project_change(ch, restored, undo=True)
    except Exception:
        pass
    print(f"已撤销 {ch.change_id}：")
    for restored in restored_watches:
        print("\n".join(format_change_lines(ch, restored, undo=True)))
    _print_watch_continuation(ctx, restored_watches)
    return 0


@_managed_contexts
def cmd_stop(args) -> int:
    ctx = _ctx(args)
    from .services import WatchService

    w = WatchService(ctx).stop(args.watch_id)
    print(f"已停止 {w.watch_id}（v{w.version}），历史与条件保留，可 resume 恢复")
    return 0


@_managed_contexts
def cmd_resume(args) -> int:
    ctx = _ctx(args)
    from .services import WatchService

    w = WatchService(ctx).resume(args.watch_id)
    print(f"关注当前为进行中：{w.watch_id}（v{w.version}）。")
    _print_watch_continuation(ctx, [w])
    return 0


@_managed_contexts
def cmd_serve(args) -> int:
    ctx = _ctx(args)
    info = recover(ctx)
    print(f"对账完成：{info}")
    print("到期任务与待处理队列交由调度器执行。")
    from .runtime import SchedulerService

    service = SchedulerService(ctx)
    if args.seconds is not None or args.until or args.heartbeat or args.stop_file:
        summary = service.run_until(
            seconds=args.seconds, until=args.until or "",
            heartbeat_file=args.heartbeat or "", stop_file=args.stop_file or "",
            tick_seconds=args.tick, heartbeat_every=args.heartbeat_every)
        _print(summary)
        return 0
    service.run_forever()
    return 0


@_managed_contexts
def cmd_recover(args) -> int:
    ctx = _ctx(args)
    _print(recover(ctx))
    return 0


@_managed_contexts
def cmd_outbox(args) -> int:
    ctx = _ctx(args)
    consumer = OutboxConsumer(ctx)
    _print(consumer.process())
    return 0


@_managed_contexts
def cmd_tools(args) -> int:
    from .tools import tool_schemas

    _print(tool_schemas())
    return 0


@_managed_contexts
def cmd_runs(args) -> int:
    ctx = _ctx(args)
    from .services import WatchService
    WatchService(ctx).get(args.watch_id)
    _print([{"run_id": r.run_id, "status": r.status, "reason": r.trigger_reason.value,
             "rule_version": r.rule_version, "docs": r.documents_seen,
             "decision": r.decision.value, "decision_reason": r.decision_reason,
             "error": r.error, "stale_reason": r.stale_reason}
            for r in ctx.store.list_runs(args.watch_id) if r.owner_id == ctx.owner_id])
    return 0


@_managed_contexts
def cmd_facts(args) -> int:
    ctx = _ctx(args)
    from .rules import format_fact

    _print([{"fact_id": f.fact_id, "status": f.verification_status.value,
             "project": f.project_id, "type": f.event_type.value,
             "statement": f.statement_type.value, "event_date": f.event_date,
             "effective_at": f.effective_at, "period": f.effective_period,
             "value": f.value, "unit": f.unit, "summary": format_fact(f),
             "note": f.note, "span": f.source_span[:60]}
            for f in ctx.store.list_facts(ctx.owner_id, watch_id=args.watch)])
    return 0


@_managed_contexts
def cmd_memory(args) -> int:
    ctx = _ctx(args)
    from .status import collect_memory

    info = collect_memory(ctx, args.query or "", watch_id=args.watch or "",
                          include_history=bool(getattr(args, "history", False)))
    if args.record:
        from .memory import MemoryAdapter

        p = MemoryAdapter(ctx).record(args.record, watch_id=args.watch or "",
                                      business_version=args.version or 0)
        info["recorded"] = p.projection_id
    _print(info)
    return 0


@_managed_contexts
def cmd_status(args) -> int:
    ctx = _ctx(args)
    from .status import collect_status

    _print(collect_status(ctx))
    return 0


@_managed_contexts
def cmd_trace(args) -> int:
    ctx = _ctx(args)
    from .status import collect_trace

    _print(collect_trace(ctx, args.ident or ""))
    return 0


@_managed_contexts
def cmd_demo(args) -> int:
    """最短体验路径：一条命令跑完建关注、查看记忆、触发检查、纠正与撤销。"""
    import uuid
    from .orchestrator import Orchestrator

    # 默认每次新建隔离库，绝不借用环境变量中的业务库或删除现有库。
    db = Path(getattr(args, "db", "") or (
        Path(__file__).resolve().parents[2] / "output" / "demo" /
        uuid.uuid4().hex / "demo.db")).resolve()
    for suffix in ("", "-wal", "-shm"):
        if Path(str(db) + suffix).exists():
            raise ValueError(f"演示库已存在，已保留原文件；请指定新的 --db 路径：{db}")
    ctx = _load_ctx(args, db_path=db, source_mode="corpus", model_provider="heuristic",
                    model_profile="", framework_mode="builtin", framework_model="offline",
                    memory_enabled=False, memory_working_dir=db.parent / "memory")
    orch = Orchestrator(ctx)

    def step(title: str) -> None:
        print(f"\n{'=' * 60}\n{title}\n{'=' * 60}")

    step("1) 用自然语言交代需求")
    r1 = orch.handle(CREATE_TEXT)
    _print_reply(ctx, r1)
    watch_id = r1.data["watch_id"]

    step("2) 换一个进程读取同一份状态（重启恢复）")
    print(_subprocess_read(db, "watch", watch_id, owner_id=ctx.owner_id, context=ctx))

    step("3) 触发一次定时复核（水位已推进，无新材料也不重复提醒）")
    print(_subprocess_read(db, "check", watch_id, owner_id=ctx.owner_id, context=ctx))

    step("4) 纠正：从「正式投产提醒」改成「只有项目收入证据时提醒」")
    r2 = orch.handle(CORRECT_TEXT, active_watch_id=watch_id)
    _print_reply(ctx, r2)
    change_id = r2.data["change_id"]

    step("5) 再建一个独立事项，验证互不污染")
    r3 = orch.handle("帮我盯住远澜智控的精密结构件扩产项目，有收入证据时提醒我")
    _print_reply(ctx, r3)

    step("6) 撤销第 4 步的修改")
    from .services import ChangeService

    restored_change, w, conflicts = ChangeService(ctx).undo(change_id)
    if not conflicts:
        orch.memory.project_change(restored_change, w, undo=True)
    print(f"撤销后条件：{w.condition.label()}（v{w.version}），冲突：{conflicts or '无'}")

    _drain(ctx)
    step("7) 收件箱")
    for n in ctx.store.list_notifications(ctx.owner_id):
        print(f"- [{n.attention_state}/{n.delivery_state}] {n.title}")
    print(f"\n第4步的修改已在第6步撤销。查看当前关注："
          f"{_command(ctx, 'watch', watch_id) or _URL_CONTINUATION}")
    # demo 只演示受控语料 + 本地记忆投影：不把其它独立入口（ReMe、公告来源、
    # 常驻调度）的成果并入这条命令的说法里
    print(f"\n本命令启用：来源=受控语料（{ctx.source.source_id}）；"
          f"记忆后端={'开启' if ctx.settings.memory_enabled else '未开启'}"
          f"（{ctx.settings.memory_backend}）；"
          f"运行时={'QwenPaw' if ctx.settings.framework_mode != 'builtin' else 'builtin'}。"
          f"\n完整隔离体验（QwenPaw/受控语料；先按agent/docs/INSTALLATION.md安装框架依赖）："
          f"{_command(ctx, '--framework=qwenpaw', 'trial', '--source', 'corpus') or _URL_CONTINUATION}")
    print(f"\n数据库：{db}\n用户：{ctx.owner_id}")
    return 0


ANNOUNCEMENT_TRIAL_TEXT = "帮我盯住当升科技的磷酸铁锂一体化项目，有项目收入证据时提醒我"
TRIAL_TEXTS = {
    "announcements": ANNOUNCEMENT_TRIAL_TEXT,
    "cninfo": ANNOUNCEMENT_TRIAL_TEXT,
    "corpus": "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我，我看好它的新增产能",
}


def _trial_dir(args) -> Path:
    return Path(args.dir or (Path(__file__).resolve().parents[2] / "output" / "trial")).resolve()


TRIAL_MARKER = ".zhiyunbox-trial.json"
TRIAL_FORMAT = {"format": "zhiyunbox-isolated-trial", "version": 1}
TRIAL_ARTIFACTS = ("trial.db", "trial.db-wal", "trial.db-shm", "memory", "announcements",
                   "heartbeat.json", "heartbeat.json.tmp", "trial-status.json")


def _validate_trial(dir_path: Path) -> None:
    """先检查所有清理/写入目标，再允许任何删除；拒绝跨出目录的链接。"""
    root = dir_path.resolve()
    marker = root / TRIAL_MARKER
    if marker.is_symlink() or marker.resolve() != marker:
        raise ValueError("体验目录标记不能是链接")
    try:
        valid = json.loads(marker.read_text(encoding="utf-8")) == TRIAL_FORMAT
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise ValueError("目录不是本程序创建的隔离体验目录；请使用新的空目录，旧文件已保留")
    for name in TRIAL_ARTIFACTS:
        target = root / name
        if target.is_symlink() or target.resolve() != target:
            raise ValueError(f"体验产物指向目录之外或经过链接，已保留全部文件：{name}")


def _prepare_trial(dir_path: Path) -> None:
    dir_path.mkdir(parents=True, exist_ok=True)
    marker = dir_path / TRIAL_MARKER
    if not any(dir_path.iterdir()):
        marker.write_text(json.dumps(TRIAL_FORMAT), encoding="utf-8")
    _validate_trial(dir_path)


def _reset_trial(dir_path: Path) -> list[str]:
    """只清理体验目录内的已知产物；绝不触碰体验目录之外的数据库或文件。"""
    removed: list[str] = []
    if not dir_path.exists():
        return removed
    _validate_trial(dir_path)
    for name in TRIAL_ARTIFACTS:
        target = dir_path / name
        if not target.exists():
            continue
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed.append(name)
    return removed


def _trial_request_key(owner_id: str, source_mode: str, text: str) -> str:
    identity = json.dumps([owner_id, source_mode, text], ensure_ascii=False)
    return "trial-request-v1:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _trial_request(ctx, orch, source_mode: str, text: str):
    """串行复跑只恢复有来源绑定的原请求；不重放原话覆盖当前事项。"""
    from .models import DraftStatus
    from .orchestrator import AgentReply

    store = ctx.store
    key = _trial_request_key(ctx.owner_id, source_mode, text)
    saved = store.get_idempotent(key)
    if saved is None:
        # 同原话只用于发现不能证明来源的遗留状态，绝不凭全文猜测绑定。
        known = set()
        for other_source in TRIAL_TEXTS:
            prior = store.get_idempotent(_trial_request_key(ctx.owner_id, other_source, text))
            if isinstance(prior, dict) and isinstance(prior.get("draft_id"), str):
                known.add(prior["draft_id"])
        unresolved = [d.draft_id for d in store.list_drafts(ctx.owner_id)
                      if d.original_user_text == text and d.draft_id not in known]
        if unresolved:
            commands = [f"草稿 {did}：{_command(ctx, 'ask', '你的补充', '--draft', did) or _URL_CONTINUATION}"
                        for did in unresolved]
            return AgentReply(text="发现同原话的历史草稿，但无法核对其体验来源；未自动绑定或新建关注。"
                              "请核对来源后选择绑定续答，或使用新的体验目录。\n" + "\n".join(commands),
                              data={"status": "unbound_trial_request", "draft_candidates": unresolved})
        return orch.handle(text, idempotency_key=key)
    if not isinstance(saved, dict) or not isinstance(saved.get("draft_id"), str) or not saved["draft_id"]:
        raise ValueError("体验请求的草稿绑定无效；状态已保留，未新建关注")
    draft = store.get_draft(saved["draft_id"])
    if draft.owner_id != ctx.owner_id or draft.original_user_text != text:
        raise PermissionError("体验请求与草稿的用户或原话不一致；未恢复")
    if draft.status == DraftStatus.CREATED:
        watch = orch.watches.get(draft.created_watch_id)
        return AgentReply(text=f"继续已有关注 {watch.watch_id}（v{watch.version}，{watch.status.value}）\n"
                          f"当前条件：{watch.condition.label()}\n当前理由：{watch.reason_current or '（未填写）'}\n"
                          "保留当前规则和停止状态；本次不重新初查，活动事项按原队列到期调度。",
                          data={"watch_id": watch.watch_id, "version": watch.version, "trial_reused": True})
    if draft.status in (DraftStatus.NEEDS_CLARIFICATION, DraftStatus.READY):
        message = (draft.next_question if draft.status == DraftStatus.NEEDS_CLARIFICATION
                   else "前次草稿已保存，但建立关注尚未完成；请用绑定草稿的命令继续。")
        return AgentReply(text=message, data={"draft_id": draft.draft_id, "status": draft.status.value,
                                            "unknown": [item.text for item in draft.unknown_conditions]})
    return AgentReply(text=f"原草稿状态为 {draft.status.value}，未重新建立关注；请使用新的需求或体验目录。",
                      data={"status": draft.status.value})


@_managed_contexts
def cmd_trial(args) -> int:
    """独立体验入口：一个目录 + 一个库，跑完启用清单与整条查证链路。

    与 `demo` 的区别：`demo` 只跑受控语料且不开记忆后端；本入口明确启用
    并展示：QwenPaw 运行时、ReMe 本地检索、公告/语料来源、
    APScheduler 有界运行，且库与记忆目录都在体验目录内。重置只作用于
    该目录。默认使用离线模型；--real-model 显式复用现有真实模型配置。
    """
    source_mode = args.source or "announcements"
    if source_mode not in TRIAL_TEXTS:
        raise ValueError("trial 资料来源只支持 announcements、cninfo 或 corpus")
    dir_path = _trial_dir(args)
    _prepare_trial(dir_path)
    if args.reset:
        print(f"已重置体验目录：{_reset_trial(dir_path) or '（原为空）'}")
    overrides: dict[str, Any] = {
        "db_path": dir_path / "trial.db",
        "memory_enabled": True,
        "memory_backend": "reme",
        "memory_working_dir": dir_path / "memory",
        "source_mode": source_mode,
        "announcement_dir": dir_path / "announcements",
    }
    real_model = bool(getattr(args, "real_model", False))
    if real_model:
        # 只选择现有配置的真实路径，不复制凭据、不新建另一套模型配置。
        overrides.update(model_provider="openai_compat", framework_mode="qwenpaw",
                         framework_model="bridge")
    else:
        overrides.update(model_provider="heuristic", model_profile="", framework_model="offline")
    ctx = _load_ctx(args, **overrides)
    from .framework import availability

    if (real_model or ctx.settings.framework_mode == "qwenpaw") and not availability()[0]:
        install = Path(__file__).resolve().parents[1] / "docs" / "INSTALLATION.md"
        raise RuntimeError(f"QwenPaw运行时不可用；请按{install}安装requirements-framework.txt，并运行doctor检查")
    if real_model:
        if ctx.model.name != "openai_compat" or not ctx.model_ready():
            raise RuntimeError("--real-model 需要已配置的 OpenAI 兼容模型，当前模型不可用")

    def line(title: str) -> None:
        print(f"\n{'=' * 60}\n{title}\n{'=' * 60}")

    line("1) 本次体验实际启用的组件")
    from .status import collect_status

    status = collect_status(ctx)
    enabled = {
        "目录": str(dir_path),
        "数据库": str(ctx.settings.db_path),
        "用户": ctx.owner_id,
        "运行时": status["runtime"],
        "记忆": {"status": status["memory"].get("status"),
                 "backend": (status["memory"].get("backend") or {}).get("backend"),
                 "n_docs": (status["memory"].get("backend") or {}).get("n_docs"),
                 "index_persisted": (status["memory"].get("backend") or {}).get("index_persisted")},
        "来源": {"source_id": status["source"].get("source_id"),
                 "mode": status["source"].get("mode")},
    }
    if source_mode in ("announcements", "announcement", "szse", "cninfo"):
        enabled["公告登记"] = [
            {"code": s.code, "company_id": s.company_id, "projects": s.project_ids}
            for s in getattr(ctx.source, "registry", [])]
    _print(enabled)

    line("2) 建立或继续原关注（走同一条执行链）")
    from .orchestrator import Orchestrator

    orch = Orchestrator(ctx)
    text = args.text or TRIAL_TEXTS.get(source_mode, TRIAL_TEXTS["corpus"])
    print(f"输入：{text}")
    reply = _trial_request(ctx, orch, source_mode, text)
    _print_reply(ctx, reply)
    watch_id = reply.data.get("watch_id") or ""
    if not watch_id:
        print("尚未进入关注查证；请按上方状态与绑定命令继续，体验状态已保留")
        return 1

    line("3) 用离线新进程恢复同一用户的记忆")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env["PYTHONIOENCODING"] = "utf-8"
    env["ZHIYUNBOX_DB"] = str(ctx.settings.db_path)
    env["ZHIYUNBOX_OWNER"] = ctx.owner_id
    env["ZHIYUNBOX_MEMORY"] = "1"
    env["ZHIYUNBOX_MEMORY_BACKEND"] = "reme"
    env["ZHIYUNBOX_MEMORY_DIR"] = str(dir_path / "memory")
    env["ZHIYUNBOX_SOURCE"] = source_mode
    env["ZHIYUNBOX_ANNOUNCEMENT_DIR"] = str(dir_path / "announcements")
    env["ZHIYUNBOX_MODEL_PROVIDER"] = "heuristic"
    env["ZHIYUNBOX_MODEL_PROFILE"] = ""
    env["ZHIYUNBOX_FRAMEWORK_MODEL"] = "offline"
    import subprocess
    import sys

    proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), *_context_args(ctx),
                           "--provider=heuristic", "--model-profile=", "--framework-model=offline", "status"],
                          capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
    if proc.returncode:
        raise RuntimeError(f"新进程状态读取失败（退出码 {proc.returncode}），记忆持久化尚未验证")
    readback = json.loads(proc.stdout)
    if (readback.get("owner_id") != ctx.owner_id
            or Path(readback.get("db") or "").resolve() != Path(ctx.settings.db_path).resolve()):
        raise RuntimeError("新进程读取的用户或数据库不一致，记忆恢复尚未验证")
    memory = readback.get("memory") or {}
    backend = memory.get("backend") or {}
    _print({"数据库": readback.get("db"), "用户": readback.get("owner_id"),
            "记忆": {"status": memory.get("status"),
                     "projections": memory.get("projections"),
                     "backend": backend.get("backend"), "n_docs": backend.get("n_docs"),
                     "index_persisted": backend.get("index_persisted")}})

    line("4) 有界调度运行（真实 APScheduler + 真实时间）")
    from .runtime import SchedulerService

    service = SchedulerService(ctx)
    beat = service.run_until(seconds=args.seconds, tick_seconds=args.tick,
                             heartbeat_every=max(1.0, args.seconds / 3),
                             heartbeat_file=str(dir_path / "heartbeat.json"),
                             log=lambda *a: None)
    _print({"uptime_seconds": beat["uptime_seconds"], "ticks": beat["ticks"],
            "triggers": len(beat["triggers"]), "errors": beat["errors"],
            "checks": beat["checks"], "last_failure": beat["last_failure"],
            "exit_reason": beat["exit_reason"]})

    line("5) 收件箱与最近一次查证的轨迹")
    for n in ctx.store.list_notifications(ctx.owner_id):
        print(f"- [{n.attention_state}/{n.delivery_state}] {n.title}")
    from .status import collect_trace

    trace = collect_trace(ctx, watch_id)
    _print({**{k: trace.get(k) for k in ("run_id", "status", "source_status", "framework",
                                       "model", "decision", "decision_reason")},
            "tool_calls": len(trace.get("tool_trace") or [])})
    reset = _command(ctx, "trial", "--reset", "--dir", str(dir_path), "--source", source_mode,
                     *(["--real-model"] if real_model else []))
    continuation = _command(ctx, "serve", "--seconds", str(args.seconds))
    print(f"\n体验目录：{dir_path}\n继续原队列调度：{continuation or _URL_CONTINUATION}\n"
          f"重置并重新体验：{reset or _URL_CONTINUATION}")
    return 0


def _subprocess_read(db: Path, cmd: str, arg: str, *, owner_id: str = "", context=None) -> str:
    """用独立进程读取，证明状态落盘而不是只在内存里。"""
    import subprocess
    import sys

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env["PYTHONIOENCODING"] = "utf-8"
    env["ZHIYUNBOX_DB"] = str(db)
    if owner_id:
        env["ZHIYUNBOX_OWNER"] = owner_id
    env["ZHIYUNBOX_SOURCE"] = "corpus"
    env["ZHIYUNBOX_MODEL_PROVIDER"] = "heuristic"
    env["ZHIYUNBOX_MODEL_PROFILE"] = ""
    env["ZHIYUNBOX_MEMORY"] = "0"
    env["ZHIYUNBOX_FRAMEWORK"] = "builtin"
    env["ZHIYUNBOX_FRAMEWORK_MODEL"] = "offline"
    proc = subprocess.run(
        ([sys.executable, str(Path(__file__).resolve()), *_context_args(context), cmd, arg]
         if context is not None else [sys.executable, "-m", "zhiyunbox.cli", cmd, arg]),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=60,
    )
    if proc.returncode:
        raise RuntimeError(f"演示子命令 {cmd} 失败（退出码 {proc.returncode}）")
    return (proc.stdout or proc.stderr).strip()[:1200]


CREATE_TEXT = "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我，我看好它的新增产能"
CORRECT_TEXT = "我关心的是这条产线能否贡献收入，不是投产就提醒"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="zhiyunbox", description="智云盒 Agent 首版（投产跟踪）")
    for flag, (field, value_type) in _CONTEXT_FLAGS.items():
        p.add_argument("--" + flag.replace("_", "-"), type=value_type,
                       help=f"覆盖{field}" + ("（0关闭/1开启）" if value_type is _flag_bool else ""))
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("doctor", help="检查环境与未接通项")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("ask", help="自然语言交代需求或纠正")
    sp.add_argument("text")
    sp.add_argument("--draft", default="", help="继续某个草稿")
    sp.add_argument("--answer", default="", help="对澄清问题的回答")
    sp.add_argument("--watch", default="", help="指定作用的关注事项")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_ask)

    sp = sub.add_parser("watches")
    sp.set_defaults(func=cmd_watches)

    sp = sub.add_parser("watch")
    sp.add_argument("watch_id")
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("inbox")
    sp.add_argument("--watch", default="")
    sp.set_defaults(func=cmd_inbox)

    sp = sub.add_parser("read")
    sp.add_argument("notification_id")
    sp.set_defaults(func=cmd_read)

    sp = sub.add_parser("check")
    sp.add_argument("watch_id")
    sp.add_argument("--reason", default="scheduled_review",
                    choices=["initial", "rule_reevaluation", "source_update", "scheduled_review"])
    sp.set_defaults(func=cmd_check)

    sp = sub.add_parser("change")
    sp.add_argument("change_id")
    sp.set_defaults(func=cmd_change)

    sp = sub.add_parser("undo")
    sp.add_argument("change_id")
    sp.set_defaults(func=cmd_undo)

    sp = sub.add_parser("stop")
    sp.add_argument("watch_id")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("resume")
    sp.add_argument("watch_id")
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("serve", help="常驻调度（APScheduler）")
    # 有界运行：给定 --seconds/--until 时到点退出，并持续写心跳；
    # 不带这些参数时与原来一样常驻到 Ctrl+C
    sp.add_argument("--seconds", type=float, default=None, help="运行多少秒后退出")
    sp.add_argument("--until", default="", help="运行到本地时间（ISO 或 HH:MM）")
    sp.add_argument("--heartbeat", default="", help="心跳 JSON 路径")
    sp.add_argument("--heartbeat-every", type=float, default=5.0, dest="heartbeat_every",
                    help="心跳写入间隔（秒）")
    sp.add_argument("--stop-file", default="", dest="stop_file",
                    help="出现该文件即优雅退出")
    sp.add_argument("--tick", type=float, default=1.0, help="主循环轮询间隔（秒）")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("recover", help="重启对账")
    sp.set_defaults(func=cmd_recover)

    sp = sub.add_parser("outbox", help="立刻消费 Outbox")
    sp.set_defaults(func=cmd_outbox)

    sp = sub.add_parser("tools", help="打印业务工具 JSON Schema")
    sp.set_defaults(func=cmd_tools)

    sp = sub.add_parser("runs")
    sp.add_argument("watch_id")
    sp.set_defaults(func=cmd_runs)

    sp = sub.add_parser("facts")
    sp.add_argument("--watch", default="")
    sp.set_defaults(func=cmd_facts)

    sp = sub.add_parser("demo", help="一条命令跑完最短体验路径")
    # 兼容 `--db X demo` 与 `demo --db X` 两种写法：子解析器这里不能再带
    # 默认值，否则空串会把主解析器已经解析到的 --db 覆盖掉（所见非所用）
    sp.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sp.add_argument("--owner", default=argparse.SUPPRESS, help="体验用户标识")
    sp.set_defaults(func=cmd_demo)

    sp = sub.add_parser("trial", help="独立体验目录跑完整链路（运行时/离线模型/ReMe/公告/调度）")
    sp.add_argument("--dir", default="", help="体验目录（默认 output/trial）")
    sp.add_argument("--reset", action="store_true", help="只清空体验目录内的体验产物")
    sp.add_argument("--source", default=argparse.SUPPRESS,
                    choices=["announcements", "cninfo", "corpus"], help="资料来源（默认 announcements）")
    sp.add_argument("--text", default="", help="自定义自然语言需求（默认按来源给一句）")
    sp.add_argument("--seconds", type=float, default=15.0, help="有界调度运行秒数")
    sp.add_argument("--tick", type=float, default=1.0, help="调度轮询间隔（秒）")
    sp.add_argument("--owner", default=argparse.SUPPRESS, help="体验用户标识")
    sp.add_argument("--real-model", action="store_true", help="使用现有真实模型配置；缺少凭据或运行时则失败")
    sp.set_defaults(func=cmd_trial)

    sp = sub.add_parser("memory")
    sp.add_argument("--query", default="")
    sp.add_argument("--record", default="")
    sp.add_argument("--watch", default="")
    sp.add_argument("--version", type=int, default=0)
    sp.add_argument("--history", action="store_true",
                    help="明确回看历史：包含已被替代的旧规则（逐条标注失效原因）")
    sp.set_defaults(func=cmd_memory)

    sp = sub.add_parser("status", help="运行时/模型/记忆后端/数据源/调度状态")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("trace", help="查看某轮的工具轨迹、事实与提醒依据")
    sp.add_argument("ident", nargs="?", default="", help="run_id 或 watch_id；留空看最近一轮")
    sp.set_defaults(func=cmd_trace)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except NotFound as exc:
        print(f"未找到：{exc}")
        return 1
    except Exception as exc:
        print(f"失败：{exc.__class__.__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
