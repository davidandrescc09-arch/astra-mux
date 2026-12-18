"""Routing, failover, and cooldown logic."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterator, Mapping

from . import __version__
from .config import Config, Provider

PATH_BY_API = {"chat": "/chat/completions", "responses": "/responses"}

# Upstream statuses that mean "try another provider".
RETRYABLE_STATUS = frozenset(
    {401, 402, 403, 404, 408, 409, 425, 429, 500, 502, 503, 504, 509}
)

# Upstream statuses that describe the caller's request; relay them as-is.
CLIENT_ERROR_STATUS = frozenset({400, 405, 406, 413, 415, 422})

MAX_ERROR_CHARS = 400


class TransportError(RuntimeError):
    """Network or timeout failure while talking to a provider."""


class AllProvidersFailed(RuntimeError):
    def __init__(self, attempts: list[dict[str, Any]]):
        super().__init__("all providers failed")
        self.attempts = attempts


@dataclass
class UpstreamResponse:
    status: int
    headers: dict[str, str]
    chunks: Iterator[bytes]
    close: Any
    provider: str


@dataclass
class ProviderState:
    cooldown_until: float = 0.0
    last_error: str = ""
    last_status: int | None = None
    last_success_at: float | None = None
    failures: int = 0


@dataclass
class ProbeResult:
    provider: str
    api: str
    stream: bool
    ok: bool
    status: int | None
    elapsed_ms: int
    detail: str = ""


def _read_bounded(chunks: Iterator[bytes], limit: int | None) -> bytes:
    buf = bytearray()
    for chunk in chunks:
        if not chunk:
            continue
        if limit is None:
            buf.extend(chunk)
            continue
        remaining = limit - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= limit:
            break
    return bytes(buf)


class Mux:
    def __init__(self, config: Config, *, environ: Mapping[str, str] | None = None):
        self.config = config
        self._lock = threading.Lock()
        self._states: dict[str, ProviderState] = {
            p.name: ProviderState() for p in config.providers
        }
        self._keys: dict[str, str] = {
            p.name: p.api_key(environ) for p in config.providers
        }
        self._cursor = 0

    # ------------------------------------------------------------------ routing
    def _ordered(self, api: str, model: str) -> list[Provider]:
        eligible = [p for p in self.config.providers if p.supports(api, model)]
        if not eligible:
            return []
        groups: dict[int, list[Provider]] = {}
        for provider in eligible:
            groups.setdefault(provider.priority, []).append(provider)
        ordered: list[Provider] = []
        with self._lock:
            cursor = self._cursor
            self._cursor += 1
        for priority in sorted(groups):
            group = sorted(groups[priority], key=lambda p: p.name)
            offset = cursor % len(group)
            ordered.extend(group[offset:] + group[:offset])
        return ordered

    def _cooling(self, provider: Provider) -> bool:
        with self._lock:
            return self._states[provider.name].cooldown_until > time.monotonic()

    def _record_success(self, provider: Provider, status: int) -> None:
        with self._lock:
            state = self._states[provider.name]
            state.cooldown_until = 0.0
            state.last_error = ""
            state.last_status = status
            state.last_success_at = time.time()
            state.failures = 0

    def _record_failure(
        self, provider: Provider, status: int | None, message: str
    ) -> None:
        with self._lock:
            state = self._states[provider.name]
            state.cooldown_until = time.monotonic() + provider.cooldown_seconds
            state.last_error = message[:MAX_ERROR_CHARS]
            state.last_status = status
            state.failures += 1

    def models(self) -> list[str]:
        found: list[str] = []
        for provider in self.config.providers:
            for name in (*provider.models, *provider.model_map.keys()):
                if name not in found:
                    found.append(name)
        return sorted(found)

    def health(self) -> dict[str, Any]:
        now = time.monotonic()
        providers: list[dict[str, Any]] = []
        with self._lock:
            for provider in self.config.providers:
                state = self._states[provider.name]
                providers.append(
                    {
                        "name": provider.name,
                        "base_url": provider.base_url,
                        "priority": provider.priority,
                        "apis": sorted(provider.apis),
                        "models": list(provider.models),
                        "cooldown_remaining": round(
                            max(0.0, state.cooldown_until - now), 1
                        ),
                        "last_status": state.last_status,
                        "last_error": state.last_error,
                        "failures": state.failures,
                    }
                )
        return {"ok": True, "providers": providers}

    # ------------------------------------------------------------------- http
    def _http_post(
        self, provider: Provider, path: str, body: Mapping[str, Any]
    ) -> UpstreamResponse:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            provider.base_url + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self._keys[provider.name]}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": f"astra-mux/{__version__}",
            },
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=provider.timeout_seconds)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            return UpstreamResponse(
                status=exc.code,
                headers=headers,
                chunks=iter([raw]),
                close=lambda: None,
                provider=provider.name,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"{type(exc).__name__}: {exc}") from exc

        headers = {k.lower(): v for k, v in response.headers.items()}
        status = response.status

        def generate() -> Iterator[bytes]:
            try:
                while True:
                    chunk = response.read(16384)
                    if not chunk:
                        break
                    yield chunk
            finally:
                response.close()

        return UpstreamResponse(
            status=status,
            headers=headers,
            chunks=generate(),
            close=response.close,
            provider=provider.name,
        )

    # ------------------------------------------------------------------- post
    def post(
        self, api: str, body: Mapping[str, Any], *, stream: bool = False
    ) -> UpstreamResponse:
        if api not in PATH_BY_API:
            raise ValueError(f"unsupported api: {api}")
        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("body.model must be a non-empty string")

        path = PATH_BY_API[api]
        ordered = self._ordered(api, model)
        if not ordered:
            raise AllProvidersFailed(
                [{"error": "no provider configured for this api/model", "api": api, "model": model}]
            )

        attempts: list[dict[str, Any]] = []
        for provider in ordered:
            if self._cooling(provider):
                attempts.append({"provider": provider.name, "error": "cooldown"})
                continue
            payload = dict(body)
            payload["model"] = provider.target_model(model)
            try:
                result = self._http_post(provider, path, payload)
            except TransportError as exc:
                message = str(exc)
                self._record_failure(provider, None, message)
                attempts.append({"provider": provider.name, "error": message})
                continue

            if 200 <= result.status < 300:
                self._record_success(provider, result.status)
                return result

            raw = _read_bounded(result.chunks, MAX_ERROR_CHARS)
            try:
                result.close()
            except Exception:
                pass
            message = " ".join(raw.decode("utf-8", "replace").split())[:MAX_ERROR_CHARS]

            if result.status in CLIENT_ERROR_STATUS:
                return UpstreamResponse(
                    status=result.status,
                    headers=result.headers,
                    chunks=iter([raw]),
                    close=lambda: None,
                    provider=provider.name,
                )

            self._record_failure(provider, result.status, message or "upstream error")
            attempts.append(
                {
                    "provider": provider.name,
                    "status": result.status,
                    "error": message or "upstream error",
                }
            )

        raise AllProvidersFailed(attempts)

    # ------------------------------------------------------------------ probe
    def probe(
        self,
        provider: Provider,
        model: str,
        *,
        api: str | None = None,
        stream: bool = False,
    ) -> ProbeResult:
        if provider.models and model not in provider.models:
            return ProbeResult(
                provider.name,
                api or "",
                stream,
                False,
                None,
                0,
                f"model {model!r} is not listed for this provider",
            )

        apis = [api] if api else [a for a in ("chat", "responses") if a in provider.apis]
        apis = [a for a in apis if a in provider.apis]
        if not apis:
            return ProbeResult(
                provider.name, "", stream, False, None, 0, "no supported api configured"
            )

        target = provider.target_model(model)
        last_detail = "probe failed"
        last_elapsed = 0
        last_api = apis[0]
        last_stream = stream

        for current_api in apis:
            modes = [stream] if stream else [False, True]
            for mode in modes:
                if current_api == "chat":
                    payload: dict[str, Any] = {
                        "model": target,
                        "messages": [{"role": "user", "content": "Reply with OK."}],
                        "stream": mode,
                    }
                else:
                    payload = {
                        "model": target,
                        "input": "Reply with OK.",
                        "stream": mode,
                    }
                started = time.perf_counter()
                try:
                    result = self._http_post(
                        provider, PATH_BY_API[current_api], payload
                    )
                except TransportError as exc:
                    last_detail = str(exc)
                    last_api = current_api
                    last_stream = mode
                    continue
                last_elapsed = int((time.perf_counter() - started) * 1000)
                last_api = current_api
                last_stream = mode
                try:
                    raw = _read_bounded(result.chunks, 512)
                finally:
                    try:
                        result.close()
                    except Exception:
                        pass
                if 200 <= result.status < 300:
                    return ProbeResult(
                        provider.name,
                        current_api,
                        mode,
                        True,
                        result.status,
                        last_elapsed,
                        f"ok ({len(raw)} bytes read)",
                    )
                detail = " ".join(raw.decode("utf-8", "replace").split())[:200]
                last_detail = f"HTTP {result.status}: {detail}"
                if result.status in CLIENT_ERROR_STATUS:
                    continue
                break

        return ProbeResult(
            provider.name,
            last_api,
            last_stream,
            False,
            None,
            last_elapsed,
            last_detail,
        )

