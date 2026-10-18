"""Read an explicitly selected local pi model profile without copying its secret."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path


@dataclass(frozen=True)
class ModelProfile:
    base_url: str
    model: str
    api_key: str = field(repr=False)


def load_profile(name: str, config_path: Path | None = None) -> ModelProfile:
    path = config_path or Path.home() / ".pi" / "agent" / "models.json"
    try:
        providers = json.loads(path.read_text(encoding="utf-8"))["providers"]
        provider = providers[name]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"无法读取模型配置 {name}（{path}）") from exc
    models = provider.get("models") or []
    if len(models) != 1:
        raise ValueError(f"模型配置 {name} 必须明确包含一个模型，请使用环境变量指定多模型接口")
    base_url = str(provider.get("baseUrl") or "").rstrip("/")
    model = str(models[0].get("id") or "")
    key = str(provider.get("apiKey") or "")
    if key.startswith("!"):
        raise ValueError("不执行模型配置中的密钥命令，请改用密钥环境变量")
    if key.startswith("${") and key.endswith("}"):
        key = os.environ.get(key[2:-1], "")
    if not base_url or not model or not key:
        raise ValueError(f"模型配置 {name} 缺少接口、模型或凭据")
    return ModelProfile(base_url, model, key)
