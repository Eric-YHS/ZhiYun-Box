"""智云盒 Agent 首版运行配置。

配置优先级：显式参数 > 环境变量 > 默认值；显式模型档案补齐未设置项。
密钥只在内存使用，配置对象的 repr 不包含密钥。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_root() -> Path:
    """agent/ 目录（本文件位于 agent/zhiyunbox/config.py）。"""
    return Path(__file__).resolve().parents[1]


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


# 路径型字段：外部覆盖（CLI --db/--corpus 等传进来的是字符串）必须归一成 Path，
# 否则 ensure_dirs / Store 这些下游拿到 str 就会在 .parent 上炸
_PATH_FIELDS = ("root", "db_path", "corpus_dir", "replay_path", "memory_working_dir",
                "announcement_registry", "announcement_dir")


@dataclass
class Settings:
    root: Path = field(default_factory=_default_root)

    # 存储
    db_path: Path | None = None
    # 受控资料
    corpus_dir: Path | None = None
    # 模型回放（回归测试用）
    replay_path: Path | None = None

    # 身份与调度
    owner_id: str = "local-user"
    timezone: str = "Asia/Shanghai"
    default_cron: str = "30 19 * * *"

    # 模型接入
    model_provider: str = "auto"  # auto | openai_compat | replay | none
    model_base_url: str | None = None
    model_name: str | None = None
    api_key_env: str = "ZHIYUNBOX_API_KEY"
    model_profile: str = ""
    model_api_key: str = field(default="", repr=False)
    disable_thinking: bool = False
    request_timeout: float = 60.0

    # 资料来源
    source_mode: str = "corpus"  # corpus | http | announcements (SZSE) | cninfo
    http_base_url: str | None = None
    # 公开公告来源（深交所公开入口）：主体必须显式注册，不按名称相似归属
    announcement_registry: Path | None = None
    announcement_dir: Path | None = None
    announcement_window_days: int = 365
    announcement_page_size: int = 20

    # 有界 ReAct 预算
    max_react_rounds: int = 4
    max_tool_calls: int = 12
    max_round_seconds: float = 120.0
    max_tool_seconds: float = 30.0
    max_tool_concurrency: int = 3
    max_documents_per_check: int = 12

    # 记忆（ReMe/QwenPaw 适配）
    memory_enabled: bool = False
    memory_backend: str = "local"  # local | reme
    memory_working_dir: Path | None = None
    memory_agent_id: str = "zhiyunbox"

    # 工具循环运行时：auto（QwenPaw，缺框架时降级）/ qwenpaw / builtin
    framework_mode: str = "auto"
    framework_model: str = "auto"  # auto（有凭据走真实模型，否则离线适配器）| offline | bridge

    @classmethod
    def load(cls, **overrides: object) -> "Settings":
        root = Path(overrides.get("root") or _env("ZHIYUNBOX_ROOT", str(_default_root()))).resolve()
        s = cls(root=root)
        s.db_path = Path(_env("ZHIYUNBOX_DB", str(root / "data" / "zhiyunbox.db")))
        s.corpus_dir = Path(_env("ZHIYUNBOX_CORPUS", str(root / "data" / "corpus")))
        s.replay_path = Path(
            _env("ZHIYUNBOX_REPLAY", str(root / "data" / "replay" / "default.json"))
        )
        s.owner_id = _env("ZHIYUNBOX_OWNER", "local-user") or "local-user"
        if overrides.get("owner_id") is not None:
            s.owner_id = str(overrides["owner_id"])
        s.timezone = _env("ZHIYUNBOX_TZ", "Asia/Shanghai") or "Asia/Shanghai"
        s.default_cron = _env("ZHIYUNBOX_CRON", "30 19 * * *") or "30 19 * * *"

        s.model_provider = _env("ZHIYUNBOX_MODEL_PROVIDER", "auto") or "auto"
        s.model_base_url = _env("ZHIYUNBOX_MODEL_BASE_URL")
        s.model_name = _env("ZHIYUNBOX_MODEL")
        s.api_key_env = _env("ZHIYUNBOX_API_KEY_ENV", "ZHIYUNBOX_API_KEY") or "ZHIYUNBOX_API_KEY"
        s.model_profile = _env("ZHIYUNBOX_MODEL_PROFILE", "") or ""
        s.disable_thinking = (_env("ZHIYUNBOX_DISABLE_THINKING", "0") or "0").lower() in ("1", "true")

        s.source_mode = _env("ZHIYUNBOX_SOURCE", "corpus") or "corpus"
        s.http_base_url = _env("ZHIYUNBOX_SOURCE_URL")
        reg = _env("ZHIYUNBOX_ANNOUNCEMENT_REGISTRY")
        s.announcement_registry = Path(reg) if reg else root / "data" / "announcements" / "registry.json"
        adir = _env("ZHIYUNBOX_ANNOUNCEMENT_DIR")
        s.announcement_dir = Path(adir) if adir else root / "data" / "announcements"
        s.announcement_window_days = int(_env("ZHIYUNBOX_ANNOUNCEMENT_WINDOW_DAYS", "365") or 365)
        s.announcement_page_size = int(_env("ZHIYUNBOX_ANNOUNCEMENT_PAGE_SIZE", "20") or 20)

        s.memory_enabled = (_env("ZHIYUNBOX_MEMORY", "0") or "0") in ("1", "true", "True")
        s.memory_backend = (_env("ZHIYUNBOX_MEMORY_BACKEND", "local") or "local").lower()
        wd = _env("ZHIYUNBOX_MEMORY_DIR")
        s.memory_working_dir = Path(wd) if wd else root / "data" / "memory" / s.owner_id
        s.memory_agent_id = _env("ZHIYUNBOX_MEMORY_AGENT", "zhiyunbox") or "zhiyunbox"

        s.framework_mode = (_env("ZHIYUNBOX_FRAMEWORK", "auto") or "auto").lower()
        s.framework_model = (_env("ZHIYUNBOX_FRAMEWORK_MODEL", "auto") or "auto").lower()

        for k, v in overrides.items():
            if v is not None and hasattr(s, k):
                if k == "root":
                    v = root
                if k in _PATH_FIELDS and isinstance(v, str):
                    v = Path(v)
                setattr(s, k, v)
        if s.model_profile:
            from .model_profile import load_profile

            profile = load_profile(s.model_profile)
            s.model_base_url = s.model_base_url or profile.base_url
            s.model_name = s.model_name or profile.model
            s.model_api_key = profile.api_key
            # vLLM Qwen profiles can otherwise consume the JSON token budget in reasoning.
            s.disable_thinking = True
        return s

    # ---- 模型可用性判定 ----
    def resolved_provider(self) -> str:
        """auto 时按凭据是否存在决定真实模型或回放。"""
        if self.model_provider != "auto":
            return self.model_provider
        if self.has_model_credentials():
            return "openai_compat"
        # 无凭据时降级为离线解析型模型，保证不依赖模型的工程与测试可继续
        return "heuristic"

    def has_model_credentials(self) -> bool:
        if not self.model_base_url or not self.model_name:
            return False
        return bool(self.get_api_key())

    def get_api_key(self) -> str:
        explicit = os.environ.get(self.api_key_env) or self.model_api_key
        if explicit:
            return explicit
        for name in ("DASHSCOPE_API_KEY", "OPENAI_API_KEY"):
            if os.environ.get(name):
                return os.environ[name]
        return ""

    def missing_model_reason(self) -> str:
        miss = []
        if not self.model_base_url:
            miss.append("ZHIYUNBOX_MODEL_BASE_URL（OpenAI 兼容接口地址）")
        if not self.model_name:
            miss.append("ZHIYUNBOX_MODEL（模型名）")
        if not self.get_api_key():
            miss.append(f"模型密钥环境变量（当前读取 {self.api_key_env}，也接受 DASHSCOPE_API_KEY / OPENAI_API_KEY）")
        return "；".join(miss)

    def ensure_dirs(self) -> None:
        for p in (self.db_path.parent if self.db_path else None, self.corpus_dir, self.replay_path.parent if self.replay_path else None):
            if p:
                Path(p).mkdir(parents=True, exist_ok=True)
