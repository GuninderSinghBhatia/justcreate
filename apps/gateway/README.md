# JustCreate gateway

A small HTTPS service that holds the Hugging Face key, so the desktop app never ships it. Users sign up or log in and get an API token. The gateway checks that token, applies per-user rate limits and daily token budgets, then forwards chat completions to the HF endpoint and streams the replies back. It logs counts and timings, never prompts, images or replies.

## Run

```sh
cd apps/gateway
cp .env.example .env          # set HF_BASE_URL, HF_API_KEY, HF_MODEL
uv run python -m gateway invite 3     # sign-up codes (GATEWAY_SIGNUP=invite is the default)
uv run python -m gateway serve        # http://0.0.0.0:8200
uv run --group dev pytest             # tests (mock endpoint, no key needed)
```

Docker: `docker build -t justcreate-gateway .`, then run it with the three `HF_` variables set and a volume on `/data`. Run exactly one instance, because the limits live in memory and SQLite takes one writer. Put HTTPS in front of it (the platform's TLS or a reverse proxy), and set `GATEWAY_TRUST_PROXY=1` there so limits count the real client IP.

## Pointing the desktop app at it

The gateway speaks the OpenAI chat-completions API, so the worker's `hf` provider uses it unchanged:

```
LLM_PROVIDER=hf
HF_BASE_URL=https://<gateway host>/v1
HF_API_KEY=jcg_...            # the user's token from sign-up / login
HF_MODEL=justcreate           # any value; the gateway always sends its own HF_MODEL
```

## API

| Method | Path | Auth | Does |
|---|---|---|---|
| POST | `/v1/auth/signup` | – | `{email, password, invite?, device?}` → `201 {token, user}` |
| POST | `/v1/auth/login` | – | `{email, password, device?}` → `{token, user}`, a new token per device |
| POST | `/v1/auth/logout` | Bearer | revokes that token |
| GET | `/v1/me` | Bearer | today's usage, budget, remaining, `resets_at` |
| GET | `/v1/models` | Bearer | the one model served |
| POST | `/v1/chat/completions` | Bearer | forwarded; `stream: true` relays SSE |
| GET | `/health` | – | `{ok, version, upstream_configured}` |

Errors follow the OpenAI shape, `{"error": {"message", "type", "code"}}`:

- `401 invalid_token`: missing, unknown or revoked token.
- `403 account_disabled`
- `429 rate_limited` / `too_many_concurrent`: has a short `Retry-After`.
- `429 daily_budget_exceeded` / `service_budget_exceeded`: `Retry-After` runs to 00:00 UTC.
- `400` / `413` / `422` from the endpoint: passed through unchanged.
- `429` / `503` from the endpoint: kept, with their `Retry-After`.
- `502 upstream_config`: the endpoint refused the gateway's key.
- `502` / `504`: the endpoint failed or timed out.

## Admin

```sh
python -m gateway users                       # usage today and budget per user
python -m gateway token <email>               # issue a token (creates a password-less user if needed)
python -m gateway budget <email> 500000       # or `default`
python -m gateway disable <email>             # also revokes every token; `enable` to undo
```
