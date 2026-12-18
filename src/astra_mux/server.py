"""Local HTTP server exposing the OpenAI-compatible routes."""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import Config
from .mux import AllProvidersFailed, Mux, UpstreamResponse

MAX_BODY_BYTES = 32 * 1024 * 1024


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "astra-mux/" + __version__
    mux: Mux
    client_key: str | None = None

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---------------------------------------------------------------- helpers
    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not self.client_key:
            return True
        header = self.headers.get("Authorization", "")
        if header == f"Bearer {self.client_key}":
            return True
        self.close_connection = True
        self._json(
            401,
            {
                "error": {
                    "message": "missing or invalid bearer token",
                    "type": "astra_mux_unauthorized",
                }
            },
        )
        return False

    def _error(self, status: int, message: str, kind: str) -> None:
        self._json(status, {"error": {"message": message, "type": kind}})

    # ------------------------------------------------------------------- GET
    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/healthz":
            self._json(200, self.mux.health())
            return
        if not self._authorized():
            return
        if path == "/v1/models":
            data = [
                {"id": name, "object": "model", "owned_by": "astra-mux"}
                for name in self.mux.models()
            ]
            self._json(200, {"object": "list", "data": data})
            return
        self._error(404, "not found", "astra_mux_not_found")

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:
        if not self._authorized():
            return
        path = urlsplit(self.path).path
        if path == "/v1/chat/completions":
            api = "chat"
        elif path == "/v1/responses":
            api = "responses"
        else:
            self.close_connection = True
            self._error(404, "not found", "astra_mux_not_found")
            return

        length_header = self.headers.get("Content-Length")
        try:
            length = int(length_header) if length_header is not None else -1
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self._error(411, "Content-Length is required", "astra_mux_length_required")
            return
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._error(413, "request body is too large", "astra_mux_body_too_large")
            return

        raw = self.rfile.read(length)
        if len(raw) != length:
            self._error(400, "incomplete request body", "astra_mux_bad_request")
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "invalid JSON body", "astra_mux_bad_request")
            return
        if not isinstance(body, dict):
            self._error(400, "body must be a JSON object", "astra_mux_bad_request")
            return

        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            self._error(400, "body.model must be a non-empty string", "astra_mux_bad_request")
            return
        if api == "chat":
            messages = body.get("messages")
            if not isinstance(messages, list) or not messages:
                self._error(
                    400, "body.messages must be a non-empty list", "astra_mux_bad_request"
                )
                return
        elif "input" not in body:
            self._error(400, "body.input is required", "astra_mux_bad_request")
            return

        stream_requested = bool(body.get("stream", False))
        try:
            result = self.mux.post(api, body, stream=stream_requested)
        except AllProvidersFailed as exc:
            self._json(
                502,
                {
                    "error": {
                        "message": "all providers failed",
                        "type": "astra_mux_no_provider",
                        "attempts": exc.attempts,
                    }
                },
            )
            return
        self._relay(result, stream_requested)

    # ----------------------------------------------------------------- relay
    def _relay(self, result: UpstreamResponse, stream_requested: bool) -> None:
        content_type = result.headers.get("content-type", "application/json")
        media_type = content_type.split(";")[0].strip().lower()
        is_stream = (
            stream_requested
            and 200 <= result.status < 300
            and media_type == "text/event-stream"
        )
        try:
            if is_stream:
                self.send_response(result.status)
                self.send_header("Content-Type", content_type)
                self.send_header("X-Astra-Mux-Provider", result.provider)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in result.chunks:
                    if not chunk:
                        continue
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                data = b"".join(result.chunks)
                self.send_response(result.status)
                self.send_header("Content-Type", content_type)
                self.send_header("X-Astra-Mux-Provider", result.provider)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                result.close()
            except Exception:
                pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_http_server(
    config: Config,
    mux: Mux,
    *,
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    client_key = config.client_api_key()
    handler = type(
        "AstraMuxHandler",
        (_Handler,),
        {"mux": mux, "client_key": client_key},
    )
    return _Server(
        (host if host is not None else config.host, config.port if port is None else port),
        handler,
    )


def serve(config: Config, mux: Mux, *, host: str | None = None, port: int | None = None) -> int:
    server = make_http_server(config, mux, host=host, port=port)
    bound_host, bound_port = server.server_address[:2]
    print(
        f"astra-mux listening on http://{bound_host}:{bound_port} (providers: "
        f"{', '.join(p.name for p in config.providers)})",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", file=sys.stderr)
    finally:
        server.server_close()
    return 0
