"""Command line interface for astra-mux."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .config import ConfigError, load_config
from .mux import Mux
from .server import serve

DEFAULT_CONFIG = "~/.config/astra-mux/config.json"

EXAMPLE_CONFIG = {
    "host": "127.0.0.1",
    "port": 8317,
    "providers": [
        {
            "name": "primary",
            "base_url": "https://api.example.com/v1",
            "api_key_env": "PRIMARY_API_KEY",
            "priority": 10,
            "apis": ["chat"],
            "models": ["gpt-6.3-astra"],
            "cooldown_seconds": 60,
            "timeout_seconds": 180,
        },
        {
            "name": "backup",
            "base_url": "https://gateway.example.com/v1",
            "api_key_env": "BACKUP_API_KEY",
            "priority": 20,
            "apis": ["chat", "responses"],
            "models": ["gpt-6.3-astra"],
            "model_map": {"gpt-6.3-astra": "openai/gpt-6.3-astra"},
            "cooldown_seconds": 60,
            "timeout_seconds": 180,
        },
    ],
}


def _expand(path: str) -> str:
    return str(Path(path).expanduser())


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.config).expanduser()
    if path.exists():
        print(f"config already exists: {path}", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(EXAMPLE_CONFIG, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {path}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    print(f"listen: http://{cfg.host}:{cfg.port}")
    for provider in cfg.providers:
        key_state = "set" if os.environ.get(provider.api_key_env, "").strip() else "MISSING"
        models = ",".join(provider.models) if provider.models else "*"
        print(
            f"{provider.name}\tpriority={provider.priority}\t"
            f"apis={','.join(sorted(provider.apis))}\tmodels={models}\t"
            f"key={provider.api_key_env}({key_state})\t{provider.base_url}"
        )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, require_keys=True)
    mux = Mux(cfg)
    providers = [p for p in cfg.providers if not args.provider or p.name == args.provider]
    if not providers:
        print(f"no provider named {args.provider!r}", file=sys.stderr)
        return 1
    failures = 0
    for provider in providers:
        model = args.model or (provider.models[0] if provider.models else "gpt-6.3-astra")
        result = mux.probe(provider, model, api=args.api or None, stream=args.stream)
        status = "OK" if result.ok else "FAIL"
        print(
            f"{status}\t{result.provider}\tapi={result.api}\tstream={result.stream}\t"
            f"status={result.status}\t{result.elapsed_ms}ms\t{result.detail}"
        )
        if not result.ok:
            failures += 1
    return 1 if failures else 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, require_keys=True)
    mux = Mux(cfg)
    try:
        return serve(cfg, mux, host=args.host, port=args.port)
    except OSError as exc:
        print(f"cannot bind server: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="astra-mux",
        description="Failover router for OpenAI-compatible Chat Completions and Responses endpoints.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="write an example config")
    p_init.add_argument("--config", default=DEFAULT_CONFIG)
    p_init.set_defaults(func=cmd_init)

    p_list = sub.add_parser("list", help="list configured providers")
    p_list.add_argument("--config", default=DEFAULT_CONFIG)
    p_list.set_defaults(func=cmd_list)

    p_check = sub.add_parser("check", help="send a tiny prompt to each provider")
    p_check.add_argument("--config", default=DEFAULT_CONFIG)
    p_check.add_argument("--provider", help="only check this provider")
    p_check.add_argument("--model", help="model to request (defaults to the provider's first listed model)")
    p_check.add_argument("--api", choices=["chat", "responses"], help="force a protocol")
    p_check.add_argument("--stream", action="store_true", help="request a streaming response")
    p_check.set_defaults(func=cmd_check)

    p_serve = sub.add_parser("serve", help="start the local proxy")
    p_serve.add_argument("--config", default=DEFAULT_CONFIG)
    p_serve.add_argument("--host", help="override bind host")
    p_serve.add_argument("--port", type=int, help="override bind port")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.config = _expand(args.config)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
