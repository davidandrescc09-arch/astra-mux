# astra-mux

One local OpenAI-compatible endpoint in front of several providers, with
priority routing, round-robin inside a priority tier, and automatic cooldowns
when a provider fails.

## Why

Free, trial, and cheap OpenAI-compatible endpoints run out of quota, rate
limit, or go down. Clients such as Codex CLI, Cline, OpenCode, and Cherry
Studio only take one base URL and one key. `astra-mux` lets you keep one URL:
when provider A returns 429 or 5xx, the request goes to provider B; provider A
is skipped for a cooldown window and comes back later.

It also maps client-facing model names to provider-specific IDs, for example
`gpt-6.3-astra` to `openai/gpt-6.3-astra`.

## Features

- Serves `POST /v1/chat/completions` and `POST /v1/responses` as a
  pass-through. It does not translate between the two protocols.
- Streaming pass-through (`"stream": true`) using chunked transfer encoding.
- Routing by `model`: a provider can list supported models or accept any.
- Priority tiers with round-robin rotation inside each tier.
- Per-provider cooldown on transport errors and HTTP 401, 402, 403, 404, 408,
  409, 425, 429, and 5xx.
- Client errors (400, 405, 406, 413, 415, 422) are returned to the caller
  without failing over.
- Per-provider `model_map` for provider-specific model IDs.
- Optional bearer token for local clients via `client_api_key_env`.
- `GET /healthz` and `GET /v1/models`.
- Zero runtime dependencies. Python 3.10+.
- Binds to `127.0.0.1` by default.

## Non-goals

- No translation between Chat Completions and Responses. If you call
  `/v1/chat/completions`, the selected providers must implement it.
- No failover after a stream has started.
- No key vault: keys are read from environment variables and never written to
  disk or logs.
- No verification that an upstream really serves the model you requested.

## Install

```bash
git clone https://github.com/<you>/astra-mux.git
cd astra-mux
python -m pip install -e .
```

## Quick start

```bash
astra-mux init --config ~/.config/astra-mux/config.json
export PRIMARY_API_KEY="..."
export BACKUP_API_KEY="..."
astra-mux list  --config ~/.config/astra-mux/config.json
astra-mux check --config ~/.config/astra-mux/config.json --model gpt-6.3-astra
astra-mux serve --config ~/.config/astra-mux/config.json
```

Then point a client at `http://127.0.0.1:8317/v1`:

```bash
curl -sS http://127.0.0.1:8317/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"gpt-6.3-astra","messages":[{"role":"user","content":"ping"}]}'
```

Python SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8317/v1", api_key="not-needed")
reply = client.chat.completions.create(
    model="gpt-6.3-astra",
    messages=[{"role": "user", "content": "ping"}],
)
```

Codex CLI (`~/.codex/config.toml`):

```toml
model = "gpt-6.3-astra"
model_provider = "astra_mux"

[model_providers.astra_mux]
name = "astra-mux"
base_url = "http://127.0.0.1:8317/v1"
env_key = "ASTRA_MUX_KEY"
wire_api = "responses"
```

The same snippet lives in [`examples/codex-config.toml`](examples/codex-config.toml).

Codex requires the environment variable named by `env_key` to exist. Export a
placeholder if the proxy has no client token configured:

```bash
export ASTRA_MUX_KEY=local
```

The provider must support the Responses API for this configuration
(`"responses"` in its `apis` list).

## Configuration

Top-level fields:

| Field | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Bind address. |
| `port` | `8317` | Bind port. |
| `providers` | required | Non-empty list of provider objects. |
| `client_api_key_env` | unset | If set, `/v1/*` requests need `Authorization: Bearer <value of this env var>`. `/healthz` stays open. |

Provider object:

| Field | Default | Meaning |
|---|---|---|
| `name` | required | Unique label, used in `X-Astra-Mux-Provider` and `/healthz`. |
| `base_url` | required | OpenAI-compatible root including `/v1` when the provider needs it. No trailing slash. |
| `api_key_env` | required | Environment variable holding the provider key. |
| `priority` | `100` | Lower number is tried first. |
| `apis` | `["chat"]` | Subset of `chat`, `responses`. |
| `models` | `[]` | Client-facing model names this provider accepts. Empty means any model. |
| `model_map` | `{}` | Maps the client-facing model to the provider's model ID. |
| `timeout_seconds` | `120` | Socket timeout per request. |
| `cooldown_seconds` | `60` | How long a failed provider is skipped. |

Example with a model ID mapping:

```json
{
  "providers": [
    {
      "name": "gateway",
      "base_url": "https://gateway.example.com/v1",
      "api_key_env": "GATEWAY_API_KEY",
      "priority": 10,
      "apis": ["chat", "responses"],
      "models": ["gpt-6.3-astra"],
      "model_map": {"gpt-6.3-astra": "openai/gpt-6.3-astra"}
    }
  ]
}
```

## Routing and failures

1. Providers that support the requested `model` and API are sorted by
   `priority`.
2. Within the same priority, requests rotate by provider name so equal
   backends share load.
3. Providers in cooldown are skipped and reported in the 502 body if nothing
   else is available.
4. On a retryable status or transport error, the next provider is tried.
5. On success, the response is relayed with `X-Astra-Mux-Provider: <name>`.
6. If the request asks for streaming and the upstream answers
   `text/event-stream`, chunks are relayed as they arrive. A failure before
   response headers can still fail over; a failure after headers cannot.

## Health and checks

```bash
curl -sS http://127.0.0.1:8317/healthz
astra-mux check --config ~/.config/astra-mux/config.json --model gpt-6.3-astra
```

`check` sends a tiny prompt to each provider, tries the configured APIs and
falls back to a streaming request when a provider rejects the non-streaming
one, and prints status, latency, and a bounded error excerpt. It consumes a
small amount of quota.

## Security and privacy

- Provider API keys come from environment variables and are never logged or
  stored in the config file.
- Request and response bodies are not logged.
- The server binds to loopback by default. If you bind to another interface,
  set `client_api_key_env` and put the listener behind a firewall or reverse
  proxy; the built-in bearer token is plain HTTP, not TLS.
- Every provider you route through can see the prompts and completions sent
  to it, subject to its own privacy terms.
- This tool does not bypass quotas, billing, authentication, or provider
  terms. It routes requests that you are already able to make with your own
  configured endpoints.

## Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).
