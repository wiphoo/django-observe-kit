# Configuration Reference

All library configuration is loaded by `observe_kit.settings.get_observe_kit_settings()`.

**Resolution order for each key:**

1. `OBSERVE_KIT` dict in Django `settings.py`
2. Environment variable (only for keys marked below)
3. Hardcoded default

If a key is not in `OBSERVE_KIT` and no environment variable is set, the default applies.

## Minimal setup

```python
# settings.py
INSTALLED_APPS = [
    ...,
    "observe_kit",
    "observe_kit.audit",  # optional
]

OBSERVE_KIT = {
    "SERVICE_NAME": "my-app",
    "OTEL_ENDPOINT": "http://localhost:4318",
}
```

When `INSTALLED_APPS` includes `observe_kit`, `ObserveKitConfig.ready()` auto-calls `configure_logging()`, `init_tracing()` (if `SERVICE_NAME` is set), and `init_sentry()` (if `SENTRY_DSN` is set).

`init_redis()` and `init_postgres()` are not settings: call them yourself after Django setup. `init_redis()` takes `slow_ms`, `key_prefix` and `tracer_provider` arguments (see [Redis tracing](redis.md)).

## Key reference

### Service identity & exporters

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `SERVICE_NAME` | `str \| None` | `None` | `OTEL_SERVICE_NAME` | Required to enable OTEL tracing. Used as the `service.name` resource attribute. |
| `OTEL_ENDPOINT` | `str \| None` | `None` (SDK default `http://localhost:4318`) | `OTEL_EXPORTER_OTLP_ENDPOINT` | Base OTLP HTTP endpoint. `/v1/traces` and `/v1/logs` are appended automatically. |
| `OTEL_SAMPLE_RATE` | `float \| None` (0.0–1.0) | `None` (≡ 100% sampling, `ParentBased(ALWAYS_ON)`) | — | Trace sampling ratio. Values outside `[0,1]` are clamped. Invalid input falls back to `None`. |

### Logging

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `LOG_LEVEL` | `str` | `"INFO"` | `LOG_LEVEL` | Python logging level. Whitespace is stripped and the value uppercased; empty means `INFO`. An unrecognised value does not stop startup: it falls back to `INFO` and logs one warning naming the setting (the value is not echoed). `WARN`, `FATAL` and numeric strings such as `"20"` are not supported and also fall back to `INFO`. |

JSON log lines carry a `ts` field: the record's creation time in UTC, ISO-8601 with millisecond precision (truncated, not rounded) and a `Z` suffix (for example `2026-12-06T10:15:30.123Z`). `ts` is appended last, after the other keys. A `ts` you pass in `extra` is kept.

The OpenTelemetry log handler does not export records logged while telemetry is being exported (such as `urllib3` request lines and exporter errors), which prevents the direct export loop at `DEBUG`, and records logged on the thread `sentry-sdk` sends from, which prevents an indirect loop through Sentry. See [log record sanitization](pii.md#log-record-sanitization-logs-sink) for what else this skips.

### Sentry

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `SENTRY_DSN` | `str \| None` | `None` | `SENTRY_DSN` | Required to enable Sentry. |
| `SENTRY_ENVIRONMENT` | `str` | `"production"` | `SENTRY_ENVIRONMENT` | Sentry environment tag. |
| `SENTRY_TRACES_SAMPLE_RATE` | `float` (0.0–1.0) | `0.0` | — | Sentry performance tracing sample rate. Invalid input falls back to `0.0`. |

Stack-frame local variables are not sent with Sentry events. No `OBSERVE_KIT` key changes this: to send them, call `init_sentry(..., include_local_variables=True)` yourself, and leave the DSN out of `OBSERVE_KIT` and the `SENTRY_DSN` environment variable so that Sentry is not initialised twice. Scrubbing does not catch every value in local variables, so read the [Sentry limitations](pii.md#sentry) first. Note that `init_sentry()` called directly defaults `traces_sample_rate` to `0.1`.

### PII

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `PII_LEVEL` | `str` | `"BASIC"` | — | Global PII level (`NONE` / `BASIC` / `SENSITIVE`). Applied to every sink unless `PII_LEVELS` is set. Uppercased automatically. |
| `PII_LEVELS` | `dict[str, str] \| None` | `None` | — | Per-sink levels. Keys: `logs`, `otel`, `sentry`, `audit`. If set, overrides `PII_LEVEL` entirely. |
| `PII_HASH_SALT` | `str` | `""` | — | Salt prepended before hashing PII (e.g. IP, user-agent). Set per-environment to prevent rainbow-table reversal. |
| `EXTRA_DROP_HEADERS` | `list[str] \| frozenset[str]` | `frozenset()` | — | Additional header names to drop beyond the built-in set (see [pii.md](pii.md)). Values are lowercased. |
| `EXTRA_MASK_FIELDS` | `list[str] \| frozenset[str]` | `frozenset()` | — | Additional field names to mask. Values are lowercased. |
| `EXTRA_HASH_FIELDS` | `list[str] \| frozenset[str]` | `frozenset()` | — | Additional field names to hash at `SENSITIVE`. Values are lowercased. |

See [`docs/pii.md`](pii.md) for the level/sink action matrix.

### Request handling

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `DB_TRACKING` | `bool` | `True` | — | Enable per-request DB query counting and timing. Disable to remove the connection-wrapping overhead. |
| `TRUSTED_PROXIES` | `list[str]` | `[]` | — | Proxy IPs or CIDR ranges (e.g. `"10.0.0.0/8"`, `"2001:db8::/32"`) trusted for `X-Forwarded-For`. `X-Forwarded-For` is read from the right, skipping trusted proxies, and the first untrusted address is the client. Invalid entries are ignored with a warning. An unparsable `X-Forwarded-For` hop (e.g. `ip:port`) leaves the client IP unresolved. The same matcher gates `TENANT_HEADER_TRUSTED`. Use `["*"]` to trust any peer. When empty, `REMOTE_ADDR` is used directly. |
| `TENANT_HEADER_TRUSTED` | `bool` | `False` | `OBSERVE_KIT_TENANT_HEADER_TRUSTED` | Honour the `X-Tenant-ID` header as the tenant source. Off by default because the header is client-controlled. When on, it is used only if `REMOTE_ADDR` is in `TRUSTED_PROXIES` (so your proxy must set/overwrite it) and the value matches `[A-Za-z0-9._:-]{1,128}`; otherwise it is ignored. `request.tenant` and subdomain resolution are unaffected. An empty or whitespace-only value is the default (`False`); an unrecognised value raises at startup. See [Boolean settings](#boolean-settings). |
| `TENANT_FROM_HOST` | `bool` | `True` | `OBSERVE_KIT_TENANT_FROM_HOST` | Derive the tenant from the Host subdomain when nothing earlier resolved one. Set `False` to skip that step: a request with no `request.tenant`, trusted header or `TENANT_RESOLVER` result then has no tenant (metrics label `unknown`). See [Boolean settings](#boolean-settings). |
| `TENANT_RESOLVER` | `str` (dotted path) | `None` | `OBSERVE_KIT_TENANT_RESOLVER` | Callable `(request) -> Optional[str]` giving the tenant id. Consulted after `request.tenant` and the trusted `X-Tenant-ID` header, before the Host subdomain. The result must match `[A-Za-z0-9._:-]{1,128}` or it is dropped (not truncated); `None`, a bad value or an exception (logged at DEBUG) falls through to the Host step. An unimportable or non-callable path is reported as `observe_kit.E008` and raises `ImproperlyConfigured` naming `TENANT_RESOLVER` when used. |
| `CLASSIFY_UNRESOLVED_ROUTES` | `bool` | `True` | `OBSERVE_KIT_CLASSIFY_UNRESOLVED_ROUTES` | Label requests that matched no URL pattern with a fixed `route` instead of `unknown`: `static` (path under the path part of `STATIC_URL`, percent-decoded; a host-only CDN `STATIC_URL` disables it; a 404 under `STATIC_URL` is also `static`, so missing assets do not reach `unmatched`), `unmatched` (status 404), else `unknown` (redirects, 400). `MEDIA_URL` is not classified. The same value is used by the metrics `route` label, the `request_complete` log `route` and the span `http.route`. The span is renamed to just the HTTP method (`GET`, per OTel semantic conventions for requests with no matched route); both were the raw request path for unresolved requests. It is never derived from the path, so it adds no series. Set `False` to keep `unknown` (log `route` empty, span `http.route` and name the raw path). An empty or whitespace-only value (for example an unset templated `OBSERVE_KIT_CLASSIFY_UNRESOLVED_ROUTES=`) counts as unset and keeps the default `True`. An invalid value is reported by `manage.py check` as `observe_kit.E005` and treated as `True`. |
| `TRUST_INCOMING_TRACE_CONTEXT` | `bool` | `False` | `OBSERVE_KIT_TRUST_INCOMING_TRACE_CONTEXT` | Honour incoming W3C `traceparent` / `tracestate` headers. When off, they are ignored whatever `TRUSTED_TRACE_SOURCES` says. Turn it on only if callers can be trusted. As a string, `true`, `1`, `yes`, `y`, `on` and `t` are true; an empty or whitespace-only value is the default (`False`); any other value raises `ImproperlyConfigured` at startup, so a typo never enables or silently ignores trust. See [Boolean settings](#boolean-settings). |
| `VALIDATE_MIDDLEWARE_ORDER` | `bool` | `True` | `OBSERVE_KIT_VALIDATE_MIDDLEWARE_ORDER` | Report a misordered observe_kit `MIDDLEWARE` through the system check `observe_kit.W003` (`manage.py check`; it no longer logs at startup). Set `False` to skip the check. An empty or whitespace-only value is the default (`True`); an unrecognised value raises at startup. See [Boolean settings](#boolean-settings). |
| `SPAN_INCLUDE_QUERY` | `bool` | `True` | `OBSERVE_KIT_SPAN_INCLUDE_QUERY` | Include the sanitised query string in the span `http.target` attribute. Set `False` to export the scrubbed request path only: no query key or value (and no `?`) reaches any span attribute set by Observe Kit. Other instrumentations (for example the contrib Django instrumentor) may still emit `url.full` or `http.target`, which this setting does not affect. `request.GET` is not parsed on the span path in that case (`ContextMiddleware` still parses it into `context.query_params`). The path is scrubbed for emails and URL credentials either way, whether it arrives encoded (`%40`) or decoded; a secret that is part of the path itself (such as a `/reset/<token>/` segment) is not detected. An empty or whitespace-only value is the default (`True`); an unrecognised value raises at startup. See [Boolean settings](#boolean-settings). |
| `TRUSTED_TRACE_SOURCES` | `list[str]` | `[]` | `OBSERVE_KIT_TRUSTED_TRACE_SOURCES` (comma-separated) | Only **narrows** `TRUST_INCOMING_TRACE_CONTEXT`: when not empty, headers are honoured only if the client IP (resolved with `TRUSTED_PROXIES`) matches one of these IPs or CIDR ranges. Empty means every source. Malformed entries are ignored. |

#### Boolean settings

`METRICS_IN_PROGRESS`, `VALIDATE_MIDDLEWARE_ORDER`, `SPAN_INCLUDE_QUERY`, `TRUST_INCOMING_TRACE_CONTEXT`, `TENANT_HEADER_TRUSTED` and `TENANT_FROM_HOST` accept a real `bool` or, case-insensitively and ignoring surrounding whitespace, `true`, `1`, `yes`, `y`, `on`, `t` (true) and `false`, `0`, `no`, `n`, `off`, `f` (false). An empty or whitespace-only value means "not set" and uses the default (for `METRICS_IN_PROGRESS`, `VALIDATE_MIDDLEWARE_ORDER` and `SPAN_INCLUDE_QUERY` that is `True`, so an empty value does not turn them off). To disable one, set it to `false`.

A key present in the `OBSERVE_KIT` dict always wins over the environment variable, even when its value is blank: `OBSERVE_KIT = {"METRICS_IN_PROGRESS": ""}` with `OBSERVE_KIT_METRICS_IN_PROGRESS=false` gives the default (`True`), not `false`. Remove the key to let the environment variable apply.

An unrecognised value (for example `ture`, `2`, `1.0`) raises `InvalidBooleanSettingError`, an `ImproperlyConfigured` subclass, when Django starts (in `ObserveKitConfig.ready()`), so the process refuses to start. The message names the setting, the type of the value and the accepted spellings; it does not repeat the value. Before, such a value silently used the default (for the trust flags, `False`). `CLASSIFY_UNRESOLVED_ROUTES` parses the same spellings but keeps its own behaviour: an invalid value is reported as `observe_kit.E005` and treated as `True`. `ENABLED` and `DB_TRACKING` are read more loosely: anything except the string `false` is true.

`observe_kit.E007` is the id for this error when the settings are read by `django.core.checks.run_checks()` after a successful setup (for example in a test or a custom command); a plain `manage.py check` fails earlier, at startup, with the exception above.

The tenant is resolved in this order: `request.tenant.id`, a trusted `X-Tenant-ID`, the `TENANT_RESOLVER` result, then (unless `TENANT_FROM_HOST` is `False`) the Host subdomain. Without the first three, the tenant ID is the first label of the host name, if the host has three or more dot-separated labels, that label is not `www` or `localhost`, and the host is not an IP address. Its case is kept. The label must match `[A-Za-z0-9._:-]{1,128}`, otherwise the host gives no tenant (it is not truncated). `request.tenant.id` is not checked (`AuditLog.tenant_id` is declared with a maximum of 128). The client controls the host within `ALLOWED_HOSTS`, so do not use this tenant ID for authorization.

> **Warning:** with `["*"]` the proxy hop count is unknown, so the nearest (rightmost) `X-Forwarded-For` entry is returned. This is only safe when the app is reachable exclusively through your proxy. List your proxies explicitly to resolve the real client IP across multiple hops.

### Excluding paths

Leave probe and scrape traffic out of request logs, traces and metrics. The default excludes nothing.

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `EXCLUDE_PATHS` | `list[str]` | `[]` | `OBSERVE_KIT_EXCLUDE_PATHS` (comma-separated) | Paths left out of all three signals. |
| `EXCLUDE_PATHS_LOGGING` | `list[str]` | `[]` | `OBSERVE_KIT_EXCLUDE_PATHS_LOGGING` | Added to `EXCLUDE_PATHS` for the `request_complete` log only. |
| `EXCLUDE_PATHS_TRACING` | `list[str]` | `[]` | `OBSERVE_KIT_EXCLUDE_PATHS_TRACING` | Added to `EXCLUDE_PATHS` for tracing only. |
| `EXCLUDE_PATHS_METRICS` | `list[str]` | `[]` | `OBSERVE_KIT_EXCLUDE_PATHS_METRICS` | Added to `EXCLUDE_PATHS` for Prometheus request metrics only. |

```python
OBSERVE_KIT = {
    "EXCLUDE_PATHS": ["/healthz", "/readyz", "re:/api/v[0-9]+/ping"],
    # hide scrapes from logs and traces, but keep their duration in metrics:
    "EXCLUDE_PATHS_LOGGING": ["/metrics"],
    "EXCLUDE_PATHS_TRACING": ["/metrics"],
}
```

- An entry is an exact match on `request.path` and must start with `/`. An entry starting with `re:` is a regex matched with `re.fullmatch` (the whole path, so `re:/health` does not hide `/health/x`). Anchor patterns tightly: a broad regex hides real traffic, and exclusion applies whatever the status, so 404s and 5xx on an excluded path also vanish from logs, traces and metrics. There are no globs and no trailing-slash normalisation: list `/healthz` and `/healthz/` if both are served.
- **Regex cost:** patterns run with `fullmatch` on the client-controlled, percent-decoded `request.path`, and each request calls the matcher up to about four times (the context, logging, tracing and metrics middleware, plus the DRF exception handler on errors), so a slow pattern's cost multiplies. A decoded path longer than 512 characters is never tested against `re:` entries: a regex does not exclude it, so it is logged, traced and counted (an exact entry still excludes it). This is a partial mitigation only. It limits the cost of low-degree polynomial patterns (`re:.*.*.*x` takes about 0.02 s at 512 characters), but cost still grows as n^k with k nested `.*`: `re:.*.*.*.*x` took about 3.8 s at exactly 512 characters and `re:.*.*.*.*.*x` did not finish in 120 s. Exponential patterns are not protected at all: `re:(/?a+)+z` stalls a worker for seconds on about 26 characters, well under the limit. There is no timeout. Prefer exact entries, or simple anchored patterns with no repeated `.*` and no nested quantifiers. On Python 3.11+, atomic groups `(?>...)` and possessive quantifiers (`a++`) remove the backtracking.
- `request.path` is matched, without the query string but including any `SCRIPT_NAME` prefix.
- `/metrics` is never excluded implicitly; list it if you want it out of a signal.
- Env vars are comma-separated, so a regex containing a comma (`{1,3}`) must be a list item in the `OBSERVE_KIT` dict; a bare string, in the env var or the dict, is split on commas.
- **Tracing:** an excluded request gets no span, no `X-Trace-Id` response header and no `trace_id`/`span_id` on the request context, and an incoming `traceparent` is ignored. Spans that instrumentation opens during the request (database, HTTP client, cache) are not recorded either: the middleware makes an unsampled parent current, which the default `ParentBased` sampler honours. A custom sampler that ignores the parent can still record them.
- **Logging:** the `request_complete` line from `observed_exception_handler` (DRF 5xx) honours the same exclusions. Sentry capture does not.
- Request context, timing and DB tracking still run for excluded requests; only the log line, span and metrics are skipped.
- A path excluded from metrics is not counted in `http_requests_in_progress` either. Unresolved-route classification (`CLASSIFY_UNRESOLVED_ROUTES`) is skipped only for a path excluded from all three signals; if any signal still emits, it keeps its `route` label.
- Sentry error capture and transactions, and `audit()`, are not affected by these settings.
- An invalid entry (not a string, not starting with `/` or `re:`, bad regex) is reported by `manage.py check` as `observe_kit.E006`, and the logging, tracing and metrics middleware raise `ImproperlyConfigured` when loaded. Other components are not affected. `RequestContextMiddleware` only logs a warning for an invalid entry instead of raising: it must not stop the app before `manage.py check` can report `E006`.

### Metrics endpoint access control

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `METRICS_AUTH` | `str` | `"none"` | `OBSERVE_KIT_METRICS_AUTH` | Access mode for the `/metrics` endpoint. One of `"none"` (allow all), `"staff"` (require `request.user.is_staff`), or `"token"` (require `Authorization: Bearer <token>`). Case and surrounding whitespace are ignored; any other value raises `ImproperlyConfigured` at runtime and is reported by `manage.py check` (`observe_kit.E001`; `observe_kit.W001` warns when `"token"` has no `METRICS_TOKEN`). When `"none"` and Django `DEBUG` is `False`, one structured log notice is emitted on the first unauthenticated scrape per process, unless `METRICS_AUTH` was set explicitly (including to `"none"`). A `None` dict value counts as not set, so the env var and default apply. |
| `METRICS_TOKEN` | `str \| None` | `None` | `OBSERVE_KIT_METRICS_TOKEN` | Bearer token required when `METRICS_AUTH == "token"`. Compared with `hmac.compare_digest`; a non-ASCII token must be sent as UTF-8. Empty / missing token rejects every request. |

Recommended for production: configure `"token"` mode and pass the token to your Prometheus scrape config under `authorization.credentials`. Use `"staff"` mode when only humans on the Django admin should be able to scrape.

### Label cardinality cap

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `METRICS_MAX_LABEL_CARDINALITY` | `int` | `1000` | `OBSERVE_KIT_METRICS_MAX_LABEL_CARDINALITY` | Maximum number of distinct `route` values and, separately, of distinct `tenant` values a process puts in metric labels. Further values are counted under the fixed label `__observe_kit_overflow__`, so client-controlled paths or tenant IDs cannot create unbounded series. `0` disables the cap. A negative number counts as `0`; a value that is not an integer falls back to `1000`. The cap is per process: with `PROMETHEUS_MULTIPROC_DIR` the limit is N workers x the cap (see [Multi-process servers](metrics-multiprocess.md)). Read once, at first use, so changing it needs a restart. |

The `method` label uses a fixed set: `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`, `TRACE`, `CONNECT`; any other value is recorded as `_OTHER`.

### In-flight requests gauge

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `METRICS_IN_PROGRESS` | `bool` | `True` | `OBSERVE_KIT_METRICS_IN_PROGRESS` | Emit `http_requests_in_progress`. Set `False` to emit no such series. An empty or whitespace-only value counts as unset and keeps the default `True`. |

`http_requests_in_progress` is a gauge with no labels (one series): the number of requests being handled, as a saturation signal. It is on by default.

- It counts a request from `PrometheusRequestMiddleware.process_request` to its `process_response`, and is also released on an exception or if the request is cancelled (for example an ASGI client disconnect). A cancellation landing in the microsecond window while the increment runs in the worker thread can leave the gauge one too high until the worker restarts. Requests short-circuited by middleware listed before it are not counted.
- A streamed response (`StreamingHttpResponse`) stops counting once its headers are ready, not when the body finishes.
- With `PROMETHEUS_MULTIPROC_DIR` it uses `multiprocess_mode="livesum"`: `/metrics` sums the live workers. Without it, the value is the answering worker's own.

### Metrics histogram buckets

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `METRICS_DURATION_BUCKETS` | `list[float] \| str` | `(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)` | `OBSERVE_KIT_METRICS_DURATION_BUCKETS` | Upper bounds (seconds) of `http_request_duration_seconds`. |
| `METRICS_DB_TIME_BUCKETS` | `list[float] \| str` | `(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5)` | `OBSERVE_KIT_METRICS_DB_TIME_BUCKETS` | Upper bounds (seconds) of `db_time_per_request_seconds`. |
| `METRICS_DB_QUERIES_BUCKETS` | `list[float] \| str` | `(1, 5, 10, 25, 50, 100, 250)` | `OBSERVE_KIT_METRICS_DB_QUERIES_BUCKETS` | Upper bounds (queries) of `db_queries_per_request`. |

A value is a list or tuple of numbers (numeric strings are accepted inside a list) or a comma-separated string such as `"0.005,0.01,0.05"` (whitespace is ignored). It must not be empty, and the numbers must be finite, greater than 0 and strictly increasing; do not add `+Inf`, it is appended automatically. An invalid value raises `MetricsBucketsError`, an `ImproperlyConfigured` subclass (never a silent fall back to the defaults) and is reported by `manage.py check` as `observe_kit.E004`. Buckets are validated only where they are used, so an invalid value does not affect other components: `/metrics` raises `MetricsBucketsError` naming the setting, the first observed request logs a warning and records no histogram, and `manage.py check` reports the error.

- Buckets are read once, at first use in each process, so changing them needs a restart. With `PROMETHEUS_MULTIPROC_DIR`, also empty the directory, otherwise the old files keep the old `le` values (see [Multi-process servers](metrics-multiprocess.md)).
- Whole numbers render as `le="1.0"` in `/metrics`.
- Each label combination costs the number of buckets, plus 1 (`+Inf`), plus 2 (`_sum` and `_count`) series; for `http_request_duration_seconds` multiply by routes x methods x statuses x tenants. The default change from 7 to 11 buckets takes that histogram from 10 to 14 series per combination (about 40% more).
- Upgrade note: the set of `le` values of `http_request_duration_seconds` changes. Quantile queries spanning the upgrade mix old and new buckets for a while; `le="0.1"` and every bound above it are kept. To keep the old buckets: `"METRICS_DURATION_BUCKETS": [0.1, 0.25, 0.5, 1, 2.5, 5, 10]`.

### Multi-process servers

Under gunicorn or any server with several worker processes, set the `PROMETHEUS_MULTIPROC_DIR` environment variable (to an existing, writable, empty directory, before the app starts) so `/metrics` sums counters and histograms across workers. This is disabled by default (variable unset) and has no `OBSERVE_KIT` key. See [Multi-process servers](metrics-multiprocess.md) for the gunicorn setup and trade-offs.

### Master switch

| Key | Type | Default | Env var | Notes |
|---|---|---|---|---|
| `ENABLED` | `bool` | `True` | — | When `False`, `ObserveKitConfig.ready()` is a no-op. Any string other than `"false"` (case-insensitive) evaluates to `True`. |

### System checks

`python manage.py check` reports these ids (they are also listed in the `observe_kit.checks` docstring). An invalid `METRICS_AUTH` (E001) or boolean setting (E007) can also stop Django at startup, before `check` runs:

| Id | Level | Meaning |
|---|---|---|
| `observe_kit.E001` | Error | Invalid `METRICS_AUTH`. |
| `observe_kit.E002` | Error | `PROMETHEUS_MULTIPROC_DIR` was set after `prometheus_client` was imported, so storage is in memory. |
| `observe_kit.E003` | Error | `PROMETHEUS_MULTIPROC_DIR` is set but empty. |
| `observe_kit.E004` | Error | Invalid `METRICS_*_BUCKETS` setting. |
| `observe_kit.E005` | Error | Invalid `CLASSIFY_UNRESOLVED_ROUTES`. |
| `observe_kit.E006` | Error | Invalid `EXCLUDE_PATHS*` entry. |
| `observe_kit.E007` | Error | Unrecognised value of a [boolean setting](#boolean-settings). |
| `observe_kit.E008` | Error | `TENANT_RESOLVER` cannot be imported or is not callable. |
| `observe_kit.W001` | Warning | `METRICS_AUTH` is `"token"` but `METRICS_TOKEN` is empty. |
| `observe_kit.W002` | Warning | `PROMETHEUS_MULTIPROC_DIR` is missing or not a writable directory. |
| `observe_kit.W003` | Warning | observe_kit middleware is misordered or missing in `MIDDLEWARE` (skipped when `VALIDATE_MIDDLEWARE_ORDER` is false, `ENABLED` is false or `OBSERVE_KIT` is absent). See [Validating your MIDDLEWARE](middleware.md#validating-your-middleware). |

## Examples

### Production with env vars

```bash
export OTEL_SERVICE_NAME=my-app
export OTEL_EXPORTER_OTLP_ENDPOINT=https://otel.example.com
export SENTRY_DSN=https://key@sentry.io/123
export SENTRY_ENVIRONMENT=production
export LOG_LEVEL=INFO
```

```python
# settings.py — only library-specific keys without env-var coverage
OBSERVE_KIT = {
    "PII_LEVELS": {
        "logs": "BASIC",
        "otel": "BASIC",
        "sentry": "SENSITIVE",
        "audit": "NONE",
    },
    "PII_HASH_SALT": os.environ["PII_HASH_SALT"],
    "TRUSTED_PROXIES": ["10.0.0.1"],
    "OTEL_SAMPLE_RATE": 0.1,
    "SENTRY_TRACES_SAMPLE_RATE": 0.05,
}
```

### Disable observe_kit in tests

```python
OBSERVE_KIT = {"ENABLED": False}
```

### Manual initialization (no auto-init)

Omit `OBSERVE_KIT` entirely from settings and call the init functions yourself, from an `AppConfig.ready()` as in the [README](../README.md#manual-initialisation). Calling `flush()` on the OpenTelemetry log handler does not export queued records; see [Exporting logs at shutdown](../README.md#exporting-logs-at-shutdown).

```python
from observe_kit.logging import configure_logging
from observe_kit.otel import init_tracing
from observe_kit.sentry import init_sentry

configure_logging(level="INFO")
init_tracing(service_name="my-app", endpoint="http://localhost:4318")
init_sentry(dsn="https://key@sentry.io/123", environment="production")
```

## Related

- [`docs/middleware.md`](middleware.md) — middleware chain and order
- [`docs/pii.md`](pii.md) — PII fields, levels, and per-sink actions
- [`docs/HYPERDX_QUICKSTART.md`](HYPERDX_QUICKSTART.md) — full onboarding example
