"""ID 与指纹生成。

事件身份必须是稳定的：同一公司事件跨来源合并，版本、检索时间、
来源文档 ID 与触发原因都不能单独生成新事件。
"""
from __future__ import annotations

import hashlib
import json
import uuid


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def sha_short(*parts: str) -> str:
    joined = "|".join(p if p is not None else "" for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def event_fingerprint(
    company_id: str,
    project_id: str,
    event_type: str,
    event_date_or_period: str,
) -> str:
    """公司 + 项目 + 事件类型 + 发生日或报告期。"""
    return sha_short(company_id, project_id, event_type, event_date_or_period)


def event_id(company_id: str, project_id: str, event_type: str, event_date_or_period: str) -> str:
    fp = event_fingerprint(company_id, project_id, event_type, event_date_or_period)
    return f"evt_{fp}"


def scoped_event_id(owner_id: str, watch_id: str, public_fingerprint: str) -> str:
    """User business instance of a public disclosure, independent of arrival."""
    if not owner_id or not watch_id:
        raise ValueError("披露业务事件必须绑定 owner/watch")
    identity = json.dumps(["watch-event-v1", owner_id, watch_id, public_fingerprint],
                          ensure_ascii=False, separators=(",", ":"))
    return "evt_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
