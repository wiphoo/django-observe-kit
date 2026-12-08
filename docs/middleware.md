# Middleware Reference

Observe Kit ships several middlewares that share state via a single `RequestContext` stored in a `ContextVar`. They must be registered in a specific order because each step has dependencies on what earlier steps wrote to the context — and because Django runs `process_response` **bottom-up**.

## Canonical order

```python
MIDDLEWARE = [
    # ...Django's own middleware, up to and including AuthenticationMiddleware...
    "observe_kit.otel.middleware.TraceContextMiddleware",
    "observe_kit.logging.middleware.RequestLoggingMiddleware",
    "observe_kit.metrics.middleware.PrometheusRequestMiddleware",
    "observe_kit.context_middleware.RequestContextMiddleware",
    "observe_kit.context_middleware.UserLoggingContextMiddleware",
    # "observe_kit.drf.integration.DRFIntegrationMiddleware",  # optional, when using DRF
    "observe_kit.sentry.middleware.SentryContextMiddleware",
    # ...rest of your middleware...
]
```

The order of the Observe Kit entries relative to each other is the one used by the apps in `examples/` and by `docs/HYPERDX_QUICKSTART.md`; treat it as authoritative. Put the block after Django's `AuthenticationMiddleware`: `RequestContextMiddleware` reads `request.user` when the request comes in, so placed earlier it never records `user_id`.

## Why this order

Django middleware semantics:

- `process_request` runs **top-to-bottom**.
- `process_view` runs **top-to-bottom** for each registered middleware that defines it, after URL resolution.
- `process_exception` runs **bottom-to-top** when a view raises.
- `process_response` runs **bottom-to-top**.

`RequestContextMiddleware.process_response` is the step that finalizes `status`, `duration_ms`, `db_queries`, and `db_time_ms` on the shared context. It must run **before** `RequestLoggingMiddleware` and `PrometheusRequestMiddleware` read those fields. Because response phase runs bottom-up, `RequestContextMiddleware` is placed *below* logging and metrics on purpose — that puts its `process_response` *earlier* in the response chain.

## Chain table

| # | Middleware | `process_request` | `process_view` | `process_response` | Reads from context | Writes to context |
|---|---|---|---|---|---|---|
| 1 | `TraceContextMiddleware` | Extracts W3C `traceparent` (only when [`TRUST_INCOMING_TRACE_CONTEXT`](configuration.md#request-handling) is on), starts a `SERVER` span, sets HTTP attributes, stores span on request. | — | Sets `http.response.status_code`, span status, renames the span to just the HTTP method when the route was classified as `static`/`unmatched`/`unknown` (`http.route` keeps the label), adds `X-Trace-Id` response header, ends span, resets context. | `route` (from later DRF detection) | `trace_id`, `span_id` |
| 2 | `RequestLoggingMiddleware` | — | — | Emits the JSON `request_complete` log via `observe_kit.request`. | `status` | — |
| 3 | `PrometheusRequestMiddleware` | — | — | Counts the request in `http_requests_in_progress` (from `process_request`), then records HTTP & DB Prometheus metrics for it. | `method`, `route`, `path`, `status`, `duration_ms`, `tenant_id`, `db_queries`, `db_time_ms` | — |
| 4 | `RequestContextMiddleware` | Builds a fresh `RequestContext` (method, path, sanitized headers/query params, user, tenant, framework). Starts the request timer and optional `QueryRecorder`. | Populates `route` from `resolver_match`. | Finalizes `status`, `duration_ms`, `db_queries`, `db_time_ms`. Removes DB wrappers. When no route resolved, sets `route` to `static`, `unmatched` or `unknown` (see [`CLASSIFY_UNRESOLVED_ROUTES`](configuration.md#request-handling)). | — | All the above |
| 5 | `UserLoggingContextMiddleware` | Re-binds the `ContextVar` to the per-request context so log filters see it. | — | — | — | — |
| 6 | `DRFIntegrationMiddleware` *(optional)* | — | Detects DRF ViewSet action and rewrites span name to `drf.<ViewSet>.<action>`. | — | — | `route` |
| 7 | `SentryContextMiddleware` | Attaches `otel.trace_id`, `tenant_id`, `http.method`, `http.path` to the current Sentry scope. | — | — | `trace_id`, `tenant_id`, `method`, `path` | — |

> Optional middlewares (DRF) only need to be installed when the relevant framework is in use. The library imports them lazily and skips work when the framework is missing.

> **No tracer provider installed:** `TraceContextMiddleware` still starts spans from a private SDK provider that has no processors, so `X-Trace-Id` and `trace_id` / `span_id` are present and valid but nothing is exported. Once your application installs a provider (for example through `init_tracing()`), its tracer is used instead.

## What runs when

`TraceContext`, `RequestLogging` and `PrometheusRequest` each skip their own work for paths listed in `EXCLUDE_PATHS` (or their per-signal list); `RequestContext` always runs. See [Excluding paths](configuration.md#excluding-paths).

### Request phase (top-to-bottom)

```
TraceContext         → start span (traceparent only if trusted), set trace_id/span_id
RequestLogging       → (no-op on request)
PrometheusRequest    → (no-op on request)
RequestContext       → build RequestContext, start timer, wrap DB connections
UserLoggingContext   → re-bind ContextVar (so log filters see it)
DRFIntegration       → (no-op on request)
SentryContext        → attach trace/tenant/method/path to Sentry scope
```

### View phase

```
TraceContext         → (no process_view)
RequestContext       → set context.route from resolver_match
DRFIntegration       → if ViewSet, set context.route = "drf.<ViewSet>.<action>" and rename span
```

### Response phase (bottom-to-top)

```
SentryContext        → (no process_response)
DRFIntegration       → (no process_response)
UserLoggingContext   → (no process_response)
RequestContext       → finalize status / duration_ms / db_queries / db_time_ms, unwrap DB
PrometheusRequest    → emit metrics using the now-finalized context
RequestLogging       → emit "request_complete" JSON log
TraceContext         → set HTTP status on span, write X-Trace-Id header, end span, reset context
```

## Validating your MIDDLEWARE

`python manage.py check` reports a misordered or incomplete Observe Kit block as `observe_kit.W003`, one warning per problem. The check is silent when `OBSERVE_KIT` is absent, `ENABLED` is false, `VALIDATE_MIDDLEWARE_ORDER` is false, or none of the Observe Kit middleware is listed. It replaces the startup log lines of earlier versions. To fail CI on it, run `manage.py check --fail-level WARNING`; to silence it, set `SILENCED_SYSTEM_CHECKS = ["observe_kit.W003"]`.

To assert it in your own test suite, use the public validator, which takes a list of dotted paths and returns messages (empty means valid):

```python
from django.conf import settings

from observe_kit.checks import validate_middleware_order


def test_observe_kit_middleware_order():
    assert validate_middleware_order(settings.MIDDLEWARE) == []
```

## Log line shape

Each JSON log line carries every request field once, at the top level. `RequestContextFilter` adds them.

- **Request lines** (a request context with a `method`, so `request_complete` and any log emitted while a request runs) carry all of `method`, `path`, `route`, `status`, `tenant_id`, `user_id`, `trace_id`, `span_id`, `duration_ms`, `db_queries` and `db_time_ms`. A value that is unknown is `null` (`tenant_id` is `null` for an IP-address host), so these keys are always present on a request line. `duration_ms`, `db_queries` and `db_time_ms` are final only on `request_complete`.
- **Other lines** (startup, workers, management commands) carry none of them, except `trace_id` and `span_id` when a trace is active.
- `request_complete` adds `event` and `status`, and `status` is the response status code. A field you pass in `extra` is never replaced by the context, and a `None` you pass is kept.
- `get_log_extra(event, **fields)` returns only `event` and your fields. There is no nested `extra` object.
- A field name that `logging` reserves (`message`, `asctime`, `msg`, `name`, `args` and the other `LogRecord` attributes) is logged with a `field_` prefix (`field_message`) by `get_log_extra` and `log_request_complete`; the prefix repeats if you also pass that name. PII field rules for the original name still apply. A plain `logger.info(..., extra=...)` call still raises `KeyError`.

```json
{"message": "request_complete", "event": "request_complete", "status": 200, "method": "GET", "path": "/", "route": "home", "tenant_id": null, "user_id": null, "trace_id": "...", "span_id": "...", "duration_ms": 4.2, "db_queries": 3, "db_time_ms": 1.1, "level": "INFO", "logger": "observe_kit.request", "ts": "2026-12-06T10:00:00.000Z"}
```

## Failure handling

Every middleware wraps its logic in `try/except`. A failure inside any single middleware logs a warning and lets the request continue. `RequestContextMiddleware.process_exception` and `process_response` always remove the DB connection wrappers so an exception cannot leak instrumentation between requests.

## Related

- [`docs/configuration.md`](configuration.md) — `OBSERVE_KIT` settings reference
- [`docs/pii.md`](pii.md) — what `RequestContextMiddleware` sanitizes from headers and query params
- [`docs/HYPERDX_QUICKSTART.md`](HYPERDX_QUICKSTART.md) — end-to-end onboarding
- `examples/*/settings.py` — runnable apps using this exact order
