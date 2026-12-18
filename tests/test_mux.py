import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from astra_mux.config import Config, Provider
from astra_mux.mux import AllProvidersFailed, Mux
from astra_mux.server import make_http_server

MODEL = "gpt-6.3-astra"
CHAT_OK = {
    "id": "chatcmpl-test",
    "object": "chat.completion",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "OK"}}
    ],
}


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = None
        self.server.requests.append(
            {
                "path": self.path,
                "body": body,
                "authorization": self.headers.get("Authorization"),
            }
        )
        action = (
            self.server.actions.pop(0)
            if self.server.actions
            else {"status": 200, "json": CHAT_OK}
        )
        if action.get("stream"):
            chunks = action.get("chunks") or [
                b'data: {"delta":"OK"}\n\n',
                b"data: [DONE]\n\n",
            ]
            payload = b"".join(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = json.dumps(action.get("json", {})).encode("utf-8")
        self.send_response(action.get("status", 200))
        self.send_header("Content-Type", action.get("content_type", "application/json"))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


class MockUpstream:
    def __enter__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.server.requests = []
        self.server.actions = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}/v1"
        return self

    @property
    def requests(self):
        return self.server.requests

    def queue(self, *actions):
        self.server.actions.extend(actions)
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def make_provider(
    name,
    base_url,
    env,
    *,
    priority=10,
    apis=("chat",),
    models=(MODEL,),
    model_map=None,
    cooldown=60.0,
):
    return Provider(
        name=name,
        base_url=base_url,
        api_key_env=env,
        priority=priority,
        models=tuple(models),
        apis=frozenset(apis),
        timeout_seconds=5.0,
        cooldown_seconds=cooldown,
        model_map=model_map or {},
    )


def make_config(*providers, client_env=None):
    return Config(
        host="127.0.0.1",
        port=8317,
        providers=tuple(providers),
        client_api_key_env=client_env,
    )


class MuxTests(unittest.TestCase):
    def setUp(self):
        os.environ["TEST_KEY_A"] = "a"
        os.environ["TEST_KEY_B"] = "b"
        os.environ["CLIENT_TOKEN"] = "secret"

    def tearDown(self):
        for name in ("TEST_KEY_A", "TEST_KEY_B", "CLIENT_TOKEN"):
            os.environ.pop(name, None)

    def test_failover_model_map_and_cooldown(self):
        with MockUpstream() as up1, MockUpstream() as up2:
            up1.queue({"status": 429, "json": {"error": {"message": "rate limited"}}})
            up2.queue({"status": 200, "json": CHAT_OK})
            cfg = make_config(
                make_provider("p1", up1.base_url, "TEST_KEY_A"),
                make_provider(
                    "p2",
                    up2.base_url,
                    "TEST_KEY_B",
                    priority=20,
                    model_map={MODEL: "openai/gpt-6.3-astra"},
                ),
            )
            mux = Mux(cfg)
            result = mux.post(
                "chat",
                {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            data = b"".join(result.chunks)
            result.close()
            self.assertEqual(result.provider, "p2")
            self.assertEqual(result.status, 200)
            self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "OK")
            self.assertEqual(up1.requests[0]["path"], "/v1/chat/completions")
            self.assertEqual(up1.requests[0]["body"]["model"], MODEL)
            self.assertEqual(up2.requests[0]["body"]["model"], "openai/gpt-6.3-astra")
            self.assertEqual(up1.requests[0]["authorization"], "Bearer a")

            health = {p["name"]: p for p in mux.health()["providers"]}
            self.assertGreater(health["p1"]["cooldown_remaining"], 0)
            self.assertEqual(health["p2"]["last_status"], 200)

            up2.queue({"status": 200, "json": CHAT_OK})
            result2 = mux.post(
                "chat",
                {"model": MODEL, "messages": [{"role": "user", "content": "again"}]},
            )
            b"".join(result2.chunks)
            result2.close()
            self.assertEqual(len(up1.requests), 1)
            self.assertEqual(len(up2.requests), 2)

    def test_client_error_is_relayed_without_failover(self):
        with MockUpstream() as up1, MockUpstream() as up2:
            up1.queue({"status": 400, "json": {"error": {"message": "bad request"}}})
            cfg = make_config(
                make_provider("p1", up1.base_url, "TEST_KEY_A"),
                make_provider("p2", up2.base_url, "TEST_KEY_B", priority=20),
            )
            mux = Mux(cfg)
            result = mux.post(
                "chat",
                {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            data = b"".join(result.chunks)
            result.close()
            self.assertEqual(result.status, 400)
            self.assertEqual(result.provider, "p1")
            self.assertIn(b"bad request", data)
            self.assertEqual(up2.requests, [])
            health = {p["name"]: p for p in mux.health()["providers"]}
            self.assertEqual(health["p1"]["cooldown_remaining"], 0)

    def test_all_failed_and_cooldown_skip(self):
        with MockUpstream() as up1, MockUpstream() as up2:
            up1.queue({"status": 500, "json": {"error": {"message": "boom"}}})
            up2.queue({"status": 503, "json": {"error": {"message": "unavailable"}}})
            cfg = make_config(
                make_provider("p1", up1.base_url, "TEST_KEY_A"),
                make_provider("p2", up2.base_url, "TEST_KEY_B", priority=20),
            )
            mux = Mux(cfg)
            body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(AllProvidersFailed) as ctx:
                mux.post("chat", body)
            self.assertEqual(len(ctx.exception.attempts), 2)
            with self.assertRaises(AllProvidersFailed) as ctx:
                mux.post("chat", body)
            self.assertEqual(
                sorted(a["error"] for a in ctx.exception.attempts), ["cooldown", "cooldown"]
            )
            self.assertEqual(len(up1.requests), 1)
            self.assertEqual(len(up2.requests), 1)

    def test_responses_stream_passthrough(self):
        with MockUpstream() as up:
            chunks = [
                b'event: response.output_text.delta\ndata: {"delta":"OK"}\n\n',
                b"event: response.completed\ndata: [DONE]\n\n",
            ]
            up.queue({"stream": True, "chunks": chunks})
            cfg = make_config(
                make_provider("p1", up.base_url, "TEST_KEY_A", apis=("responses",))
            )
            mux = Mux(cfg)
            result = mux.post(
                "responses",
                {"model": MODEL, "input": "hi", "stream": True},
                stream=True,
            )
            data = b"".join(result.chunks)
            result.close()
            self.assertEqual(result.status, 200)
            self.assertEqual(result.headers.get("content-type"), "text/event-stream")
            self.assertIn(b"response.output_text.delta", data)
            self.assertEqual(up.requests[0]["path"], "/v1/responses")
            self.assertEqual(up.requests[0]["body"]["input"], "hi")

    def test_models(self):
        cfg = make_config(
            make_provider(
                "p1",
                "https://example.test/v1",
                "TEST_KEY_A",
                model_map={MODEL: "openai/gpt-6.3-astra"},
            )
        )
        self.assertEqual(Mux(cfg).models(), [MODEL])

    def test_server_chat_health_models_and_errors(self):
        with MockUpstream() as up:
            up.queue({"status": 200, "json": CHAT_OK})
            cfg = make_config(make_provider("p1", up.base_url, "TEST_KEY_A"))
            mux = Mux(cfg)
            server = make_http_server(cfg, mux, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address[:2]
            base = f"http://{host}:{port}"
            try:
                request = urllib.request.Request(
                    base + "/v1/chat/completions",
                    data=json.dumps(
                        {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get("X-Astra-Mux-Provider"), "p1")
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual(payload["choices"][0]["message"]["content"], "OK")

                with urllib.request.urlopen(base + "/healthz", timeout=5) as response:
                    health = json.loads(response.read().decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["providers"][0]["name"], "p1")

                with urllib.request.urlopen(base + "/v1/models", timeout=5) as response:
                    models = json.loads(response.read().decode("utf-8"))
                self.assertEqual(models["data"][0]["id"], MODEL)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(base + "/nope", timeout=5)
                self.assertEqual(ctx.exception.code, 404)

                bad = urllib.request.Request(
                    base + "/v1/chat/completions",
                    data=b"{",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_server_streaming(self):
        with MockUpstream() as up:
            up.queue(
                {
                    "stream": True,
                    "chunks": [
                        b'data: {"delta":"O"}\n\n',
                        b'data: {"delta":"K"}\n\n',
                        b"data: [DONE]\n\n",
                    ],
                }
            )
            cfg = make_config(make_provider("p1", up.base_url, "TEST_KEY_A"))
            mux = Mux(cfg)
            server = make_http_server(cfg, mux, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address[:2]
            base = f"http://{host}:{port}"
            try:
                request = urllib.request.Request(
                    base + "/v1/chat/completions",
                    data=json.dumps(
                        {
                            "model": MODEL,
                            "messages": [{"role": "user", "content": "hi"}],
                            "stream": True,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(
                        response.headers.get("Content-Type"), "text/event-stream"
                    )
                    body = response.read().decode("utf-8")
                self.assertIn('data: {"delta":"O"}', body)
                self.assertIn("data: [DONE]", body)
            finally:
                server.shutdown()
                server.server_close()

    def test_server_client_auth(self):
        with MockUpstream() as up:
            up.queue({"status": 200, "json": CHAT_OK})
            up.queue({"status": 200, "json": CHAT_OK})
            cfg = make_config(
                make_provider("p1", up.base_url, "TEST_KEY_A"), client_env="CLIENT_TOKEN"
            )
            mux = Mux(cfg)
            server = make_http_server(cfg, mux, host="127.0.0.1", port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address[:2]
            base = f"http://{host}:{port}"
            payload = json.dumps(
                {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
            ).encode("utf-8")
            try:
                request = urllib.request.Request(
                    base + "/v1/chat/completions",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(request, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                request = urllib.request.Request(
                    base + "/v1/chat/completions",
                    data=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer secret",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)

                with urllib.request.urlopen(base + "/healthz", timeout=5) as response:
                    self.assertEqual(response.status, 200)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

