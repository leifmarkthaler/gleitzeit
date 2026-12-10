# Authentication

Gleitzeit uses **one API token**: a shared secret that every API request must
carry. Whoever has the token can use the API and the web UI - treat it like a
password.

There are no users: `author` on added tasks and `sender` on signals are names
the caller gives - attribution, not a checked identity
([guarantees](guarantees.md)).

## Where the token comes from

First match wins:

1. the environment variable `GLEITZEIT_API_TOKEN`
2. `auth.token` in `gleitzeit.yaml`
3. the token file `~/.gleitzeit/api_token` (path: `GLEITZEIT_TOKEN_FILE`)

If none is set, `gleitzeit serve` creates the token file with a random token on
first start (mode `0600`, directory `0700`) and prints where it is. The API, the
UI, the Python client and the CLI on the same machine find it the same way, so
nothing has to be configured locally.

```bash
gleitzeit token            # print it
gleitzeit token --create   # create the token file now, without starting serve
```

A new token (delete the file, or set a different one) takes effect when
Gleitzeit is restarted; it also logs out every UI session.

## Sending it

Every endpoint except the health probes (`/health/`, `/health/ready`,
`/health/live`) answers `401` without the token - also `/health/detailed`.

```bash
TOKEN=$(gleitzeit token)
curl -H "X-API-Key: $TOKEN" http://localhost:8000/workflows/list
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/workflows/list   # same
```

WebSockets (`/ws/events`) send it as a header too. It is never accepted in the
URL - URLs end up in access logs.

In `/docs` use **Authorize** and paste the token.

## Python client

```python
async with GleitzeitClient() as client:           # finds the token itself
    ...
async with GleitzeitClient("http://gleitzeit-host:8000", api_key=token) as client:
    ...                                            # another machine
```

A missing or wrong token raises `AuthenticationError`
(`from gleitzeit.client import AuthenticationError`). More on the client:
[CLIENT_GUIDE.md](CLIENT_GUIDE.md).

## Web UI

The UI asks for the token once and then keeps you logged in with a cookie:

- the cookie holds an HMAC derived from the token, not the token itself;
- it is `HttpOnly` and `SameSite=Strict` (and `Secure` over HTTPS);
- state-changing requests (retry, cancel, stop worker, ...) and the UI's
  WebSockets are only accepted from the UI's own pages (`Origin`/`Referer`
  check), so other websites cannot trigger them;
- the browser only talks to the UI server; the UI server talks to the API with
  the token (also for the live event stream).
- what a run produced is content from outside - a fetched page, a model's
  `report.html` or `.svg`, the name of a file in an extracted archive. The UI
  shows it as text, never as its own HTML, and opens a run's file in a
  sandbox (`Content-Security-Policy: sandbox`): an HTML or SVG file is shown,
  but its scripts do not run and it cannot act with your session (PDFs, which
  the browser's viewer cannot show sandboxed, are the exception).

"Log out" in the navigation removes the cookie.

## Docker

The compose setup keeps the generated token in the `gleitzeit_token` volume:

```bash
docker compose -f docker/docker-compose.yml exec gleitzeit gleitzeit token
GLEITZEIT_API_TOKEN=... docker compose -f docker/docker-compose.yml up -d   # your own
```

## Other machines and TLS

Workers on other machines don't need the token (they talk to Redis, not the
API - see [deployment.md](deployment.md)). Clients on other machines pass it as `api_key=` / `X-API-Key`.

The API and UI speak plain HTTP. Before making them reachable from other
machines, put a TLS-terminating proxy in front - otherwise the token travels
unencrypted. Redis has no authentication of its own here: keep it on a private
network.

## What this is not

There are no user accounts or roles and no rate limiting: everyone with the
token has full access.
