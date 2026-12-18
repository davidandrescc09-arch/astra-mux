# Changelog

## 0.1.0

- Initial release.
- Local proxy for `/v1/chat/completions` and `/v1/responses`.
- Priority routing, round-robin inside a priority tier, per-provider cooldowns.
- Pass-through SSE streaming with chunked responses.
- Per-provider model allowlists and model ID mapping.
- Optional bearer token for local clients.
- `serve`, `list`, `check` and `init` commands.
- Zero runtime dependencies.

