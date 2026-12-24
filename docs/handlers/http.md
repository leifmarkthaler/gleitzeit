# HTTP handler

Calls an HTTP API as a task (`type: http`; also `rest`, `api`). The task's
result is the parsed response body. The task fields are in
[workflows.md](../workflows.md).

```yaml
name: http-example
tasks:
  - name: login
    type: http
    method: http/post
    params:
      url: https://auth.example.com/token
      json: {client_id: reports, client_secret: "..."}

  - name: orders
    type: http
    depends_on: [login]
    params:
      url: https://api.example.com/orders
      params: {status: open, limit: 50}
      auth: {type: bearer, token: "${login.access_token}"}
      expected_status: 200

  - name: count
    type: python
    depends_on: [orders]
    params:
      code: result = len(inputs["orders"]["items"])
```

## Methods

The HTTP verb is the task's `method`: `http/get` (the default), `http/post`,
`http/put`, `http/patch`, `http/delete`. A `method` inside `params` is a
validation error ("'method' is not a parameter - the HTTP method is the task's
method").

## Parameters

| Parameter | Default | |
|---|---|---|
| `url` | required | The URL |
| `headers` | - | A dict of headers. Without a `User-Agent` of its own a task sends `gleitzeit/<version> (+https://github.com/leifmarkthaler/gleitzeit)` - or `handlers.http.config.user_agent` (some APIs refuse aiohttp's default) |
| `params` | - | Query parameters (a dict); `true`/`false` are sent as `true`/`false`, `null` as an empty value |
| `json` | - | A request body sent as JSON (sets `Content-Type: application/json`) |
| `data` | - | A form body (ignored when `json` is given) |
| `auth` | - | `{type: bearer, token: ...}`, `{type: basic, username: ..., password: ...}` or `{type: api_key, key: ..., header_name: X-API-Key}` |
| `timeout` | 30 | Seconds for the request (see below) |
| `expected_status` | - | A status code or a list; any other status fails the task |
| `response_type` | `auto` | `json`, `text`, `binary`, or `auto`: JSON for an `application/json` content type, text for `text/*`, else binary |
| `extract_path` | - | A JSONPath (`$.data.items`): the result is its first match instead of the whole body (JSON answers only - ignored for text) |
| `verify_ssl` | `true` | `false` skips certificate checks (test servers only) |
| `rate_limit` | - | Requests per second: requests with the same key start at least 1/N s apart - across all workers and machines (kept in Redis, on Redis's clock); if Redis cannot be reached, per worker process |
| `save_as` | - | Store the response body as a file of the run under this name ([files](../features/files.md)); the result is then `{file, size, content_type, status, url}` |
| `body_file` | - | One file of the run as the request body - `render/report.pdf` (a pattern must match one file); Content-Type from the file unless `headers` set one. Not with `json`, `data`, `files` |
| `files` | - | Files of the run as multipart/form-data - `["render/*.png"]`, each a part named `file` (`file_field`), `data` as form fields. Not with `json` |
| `file_field` | `file` | The form field name of the `files` parts |
| `rate_limit_key` | the URL | Requests sharing a key share the limit (e.g. one key per API) |

Values can come from other tasks (`${login.access_token}`, a whole result
`${order}` as the `json` body) and from the run (`${workflow.id}` - e.g. a
callback URL). A reference that cannot be resolved fails the task with
`[TASK_PARAMETER_ERROR]` instead of sending the `${...}` text. There is no
`${env.*}`: credentials are literal values in the definition or come from an
upstream task - either way they are stored in Redis and in the run's archive,
and they appear in its history, report and a `full` export. Use short-lived
tokens (a login task, as above) rather than long-lived keys.

**Two timeouts.** `params.timeout` (default 30 s) limits the request itself.
The task's `timeout` (default 300 s) is not applied to the request; it is the
time limit by which a lost attempt is detected - under a live worker, still
running 60 s past the longer of that limit and one hour
([recovery](../features/recovery.md#lost-task-attempts)).

**Rate limits** hold across all workers and machines (kept in Redis); only
when Redis cannot be reached, per worker process. They space out requests
that would start at the same time, e.g. the items of a map.

## Result

The result is the response body: a JSON value, or text. `${orders.items.0.id}`
and `inputs["orders"]` address the body directly. The status code, response
headers and final URL (after redirects) are stored in the task's metadata, not
in the result.

A body that is neither JSON nor text (by its content type) is text if it
decodes as UTF-8 - an empty body too - else `{base64, size, content_type}`;
with `response_type: binary` always the latter. To download a file, use
`save_as`: the body becomes a file of the run, not the result.

## Status codes, errors, retries

| Answer | The task |
|---|---|
| below 500, no `expected_status` | completes with the body (a 404 is a result - check it, or set `expected_status`) |
| 5xx, no `expected_status` | fails (`HTTP 503 from <url>: <body>`), retried |
| a status not in `expected_status` | fails (`[PROVIDER_ERROR] HTTP 404 from <url>: not an expected status [200]`); 4xx not retried (except 408, 429), 5xx retried |
| request timed out, connection error | fails (`HTTP request timed out after 30s`, `HTTP client error: ...`), retried |
| `extract_path` has no match | fails `[TASK_RESULT_INVALID]`, not retried |
| `auth` incomplete, unknown `response_type`, bad `rate_limit` | fails `[TASK_PARAMETER_ERROR]`, not retried |

`response_type: json` with a response whose content type is not JSON is a
client error (retried); use `auto` or `text` for such APIs. Retry settings:
[retries](../features/retries.md).

## Configuration

Everything about a request is a task parameter. In `gleitzeit.yaml`
(`handlers.http.config`): `user_agent` (see `headers`) and `max_response_mb`
(default 100) - a larger response body fails the task instead of being read
into memory.

Redirects are followed (at most 10). The credentials of `auth` go only to the
origin of the task's URL: `Authorization` (bearer, basic) and an `api_key`
header are not sent on when a redirect leads to another host, port or scheme.
Cookies are not kept - not between requests, tasks or runs.

**Which hosts tasks may call** is open by default. A URL that comes from
data - an upstream result, a model's answer, a redirect - can then point
inward: `127.0.0.1`, Redis, a cloud's metadata address. Restrict it:

```yaml
handlers:
  http:
    config:
      allow_hosts: [api.example.org, "*.ncbi.nlm.nih.gov"]   # only these (globs)
      deny_hosts: [admin.example.org]                       # never these
      deny_private: true      # no loopback / private / link-local / metadata addresses
```

Each host is checked before the request and at every redirect; with
`deny_private` a name is refused when it resolves to such an address - also
where the connection is made. A refused call fails the task with
`[FORBIDDEN]`, not retried.

## Example: one request per page

A [map](../patterns/map.md) makes one task per item - here per page, at most
two requests per second:

```yaml
name: http-example
tasks:
  - name: pages
    type: http
    map: [1, 2, 3, 4]
    max_items: 4
    params:
      url: https://api.example.com/orders
      params: {page: "${item}"}
      rate_limit: 2
      rate_limit_key: api.example.com

  - name: merge
    type: python
    depends_on: [pages]
    params:
      code: result = [order for page in inputs["pages"] for order in page["items"]]
```

For a number of pages known only at run time, let an earlier task return the
list (`map: ${first_page.page_numbers}`).

## Polling until something is ready

A [loop](../patterns/loop.md) with a timer task between requests:

```yaml
name: http-example
tasks:
  - name: wait_for_export
    loop:
      max_iterations: 20
      on_limit: fail
      until: check.status == 'done'
      tasks:
        - name: pause
          type: timer
          params: {duration: 30}
        - name: check
          type: http
          depends_on: [pause]
          params: {url: https://api.example.com/exports/42}
```
