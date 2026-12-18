"""Configuration loading for astra-mux."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

VALID_APIS = frozenset({"chat", "responses"})


class ConfigError(ValueError):
    """Raised when a configuration file is missing or invalid."""


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key_env: str
    priority: int = 100
    models: tuple[str, ...] = ()
    apis: frozenset[str] = field(default_factory=lambda: frozenset({"chat"}))
    timeout_seconds: float = 120.0
    cooldown_seconds: float = 60.0
    model_map: Mapping[str, str] = field(default_factory=dict)

    def supports(self, api: str, model: str) -> bool:
        if api not in self.apis:
            return False
        if self.models and model not in self.models:
            return False
        return True

    def target_model(self, model: str) -> str:
        return self.model_map.get(model, model)

    def api_key(self, environ: Mapping[str, str] | None = None) -> str:
        env = os.environ if environ is None else environ
        value = env.get(self.api_key_env, "").strip()
        if not value:
            raise ConfigError(
                f"environment variable {self.api_key_env} for provider {self.name!r} is not set"
            )
        return value


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    providers: tuple[Provider, ...]
    client_api_key_env: str | None = None

    def client_api_key(self, environ: Mapping[str, str] | None = None) -> str | None:
        if not self.client_api_key_env:
            return None
        env = os.environ if environ is None else environ
        value = env.get(self.client_api_key_env, "").strip()
        if not value:
            raise ConfigError(
                f"client_api_key_env {self.client_api_key_env!r} is set but the variable is empty"
            )
        return value


def _require_str(obj: Mapping[str, Any], key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{key} must be a non-empty string")
    return value.strip()


def _parse_provider(raw: Any, index: int) -> Provider:
    where = f"providers[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")

    name = _require_str(raw, "name", where)
    base_url = _require_str(raw, "base_url", where).rstrip("/")
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ConfigError(f"{where}.base_url must start with http:// or https://")
    api_key_env = _require_str(raw, "api_key_env", where)

    priority = raw.get("priority", 100)
    if not isinstance(priority, int) or isinstance(priority, bool):
        raise ConfigError(f"{where}.priority must be an integer")

    models_raw = raw.get("models", [])
    if not isinstance(models_raw, list) or any(
        not isinstance(m, str) or not m.strip() for m in models_raw
    ):
        raise ConfigError(f"{where}.models must be a list of non-empty strings")

    apis_raw = raw.get("apis", ["chat"])
    if (
        not isinstance(apis_raw, list)
        or not apis_raw
        or any(not isinstance(a, str) for a in apis_raw)
    ):
        raise ConfigError(f"{where}.apis must be a non-empty list")
    apis = frozenset(a.strip().lower() for a in apis_raw)
    unknown = apis - VALID_APIS
    if unknown:
        raise ConfigError(f"{where}.apis contains unsupported values: {sorted(unknown)}")

    timeout = raw.get("timeout_seconds", 120.0)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise ConfigError(f"{where}.timeout_seconds must be a positive number")

    cooldown = raw.get("cooldown_seconds", 60.0)
    if not isinstance(cooldown, (int, float)) or isinstance(cooldown, bool) or cooldown < 0:
        raise ConfigError(f"{where}.cooldown_seconds must be zero or positive")

    map_raw = raw.get("model_map", {})
    if not isinstance(map_raw, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or not k.strip() or not v.strip()
        for k, v in map_raw.items()
    ):
        raise ConfigError(f"{where}.model_map must be an object of string to string")

    return Provider(
        name=name,
        base_url=base_url,
        api_key_env=api_key_env,
        priority=priority,
        models=tuple(m.strip() for m in models_raw),
        apis=apis,
        timeout_seconds=float(timeout),
        cooldown_seconds=float(cooldown),
        model_map={k.strip(): v.strip() for k, v in map_raw.items()},
    )


def load_config(path: str | os.PathLike[str], *, require_keys: bool = False) -> Config:
    config_path = Path(path).expanduser()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {config_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("config root must be an object")

    host = raw.get("host", "127.0.0.1")
    if not isinstance(host, str) or not host.strip():
        raise ConfigError("host must be a non-empty string")

    port = raw.get("port", 8317)
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        raise ConfigError("port must be an integer between 1 and 65535")

    providers_raw = raw.get("providers")
    if not isinstance(providers_raw, list) or not providers_raw:
        raise ConfigError("providers must be a non-empty list")
    providers = tuple(_parse_provider(item, i) for i, item in enumerate(providers_raw))

    names = [p.name for p in providers]
    if len(set(names)) != len(names):
        raise ConfigError("provider names must be unique")

    client_env = raw.get("client_api_key_env")
    if client_env is not None:
        if not isinstance(client_env, str) or not client_env.strip():
            raise ConfigError("client_api_key_env must be a non-empty string when set")
        client_env = client_env.strip()

    cfg = Config(
        host=host.strip(),
        port=port,
        providers=providers,
        client_api_key_env=client_env,
    )
    if require_keys:
        for provider in providers:
            provider.api_key()
        if cfg.client_api_key_env:
            cfg.client_api_key()
    return cfg

