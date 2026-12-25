# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Upgrade notes

- **More credential names are redacted.** `password1`, `password2`, `old_password`, `new_password1`, `new_password2`, `csrfmiddlewaretoken`, `client_secret` and `id_token` are now on the credential list. Their values become `[Filtered]` in Sentry request bodies and attached data, in `audit()` payloads and in log fields, and `REDACTED` in URL queries (Sentry URLs and query strings, and OpenTelemetry span text including the `http.target` attribute) and in `name=value` text.
- **More header names are removed.** `proxy-authorization`, `x-authorization`, `x-auth-token`, `x-token`, `x-api-token`, `x-vault-token`, `x-secret`, `x-csrftoken`, `x-csrf-token`, `x-xsrf-token`, `x-hub-signature`, `x-hub-signature-256`, `stripe-signature`, `x-slack-signature` and `api-key` are now in `DROP_HEADERS`. Like `authorization`, the key and its value are removed from Sentry request headers, `HTTP_*` environment keys, request and attached data and URL queries, from log and audit payloads, and from URL queries in OpenTelemetry span text. In the `http.target` attribute the key is kept and the value becomes `REDACTED`. `name=value` text is matched for the credential names only, as before for names such as `x-api-key`.
- **Operator rules:** an `EXTRA_MASK_FIELDS` or `EXTRA_HASH_FIELDS` rule for one of the new credential names is applied instead of `[Filtered]`, as for the existing names; in the `http.target` attribute the value stays `REDACTED`. For the new `DROP_HEADERS` names, removal wins over such a rule, as it does for `authorization`. Built-in names cannot be switched off one by one.
- **Audit rows permanently lose these values.** From this version on, `audit()` stores `[Filtered]` for the credential-list values and does not store the `DROP_HEADERS` keys, so the original values cannot be recovered from the audit log. Rows written by earlier versions are not changed. Anything that reads these values from Sentry, audit rows, logs or span attributes stops seeing them.
- **Ten more credential names are redacted.** `user_password`, `db_password`, `email_host_password`, `secret_key`, `private_key`, `auth_token`, `aws_secret_access_key`, `aws_session_token`, `passphrase` and `jwt` are now on the credential list. Their values become `[Filtered]` in Sentry request bodies and attached data, in `audit()` payloads and in log fields, and `REDACTED` in URL queries (Sentry URLs and query strings, and OpenTelemetry span text including the `http.target` attribute) and in `name=value` text. Names are matched exactly, so `private_key_id` and `secret_key_base` are unchanged. A value of any type under one of these names is replaced as a whole, so a settings-style dict under `jwt` or `secret_key` becomes `[Filtered]`.
- **Two more header names are removed.** `x-gitlab-token` and `x-telegram-bot-api-secret-token` are now in `DROP_HEADERS` and are handled like `authorization`.
- **Audit rows stop storing these values.** From this version on, `audit()` stores `[Filtered]` for these names and does not store the two header keys, so the original values cannot be recovered from the audit log. Rows written by earlier versions are not changed. Anything that reads these values from Sentry, audit rows, logs or span attributes stops seeing them. An `EXTRA_MASK_FIELDS` or `EXTRA_HASH_FIELDS` rule for one of the new credential names applies instead of `[Filtered]`; for the two header names removal wins.
- **Sentry events: in a list or tuple that you attach, the item after a listed credential name is now replaced with `[Filtered]`,** wherever the list sits. The names are the credential list and `DROP_HEADERS`. A list that holds such a name as its last item, or followed by an empty string or `None`, is kept with that item as it is. Ordinary lists of names are affected too: `["username", "password", "email"]` becomes `["username", "password", "[Filtered]"]`.
- **Sentry events: text you attach that contains a listed credential name used as a key is now replaced as a whole with `[Filtered]`.** This also applies to string values in a request body, so text a user typed into a form field can be replaced, and to `logentry.params` and the `extra` of a log call. The rest of that text is not sent either, including values that are not secrets: `The 'password', 'email' fields are required` and `{"token": null, "user": "bob"}` both become `[Filtered]`. The names are the credential list and `DROP_HEADERS`, matched exactly and case-insensitively. A name matches when it is quoted and followed by `:` or `,`, or when it is followed by `=` and a quote, or by `b` or `bytearray(b` and then a quote; in that form up to two hyphens may start the word (`--password='x'` matches, `x-password='x'` is kept). Text where a name is not used that way, such as `Please reset your password, then log in` or `['username', 'password']`, is kept.

### Changed

- Credential lists: eight more names are redacted and fifteen more header names are removed (see Upgrade notes).
- Credential lists: ten more names are redacted and two more header names are removed (see Upgrade notes).
- Sentry events: the item after a listed credential name in an attached list or tuple is replaced with `[Filtered]` (see Upgrade notes).
- Sentry events: attached text that contains a listed credential name used as a key is replaced as a whole with `[Filtered]` (see Upgrade notes).

### Fixed

- OpenTelemetry log export: with the `logs` PII level `NONE`, a log call whose message cannot be formatted (a bad format string, the wrong number of arguments, or an argument whose `__str__` or `__repr__` fails or that is nested too deeply) no longer raises into the application. The message is exported as `<unprintable>`. Before, these errors reached the caller at `NONE`.
- OpenTelemetry log export: with the `logs` PII level `NONE`, `logger.exception()` no longer raises into the application when the exception's first argument cannot be turned into text. The record is exported with the exception type only, without the exception message or stack trace.
- OpenTelemetry log export: with the `logs` PII level `NONE`, a log record class installed with `logging.setLogRecordFactory` whose `getMessage()` raises, or a handler formatter whose `format()` raises, no longer raises into the application. The record is exported with the body `<unprintable>`. Above `NONE`, a record whose formatter fails is now exported with that body instead of being dropped.

## [0.6.0] - 2026-12-23

### Added

- Redis support: `init_redis()` traces, measures and logs Redis commands. Install with `django-observe-kit[redis]`. See [Redis tracing](https://github.com/wiphoo/django-observe-kit/blob/main/docs/redis.md). It replaces OpenTelemetry Redis instrumentation set up earlier with `RedisInstrumentor().instrument()`, and raises `ConfigurationError` at startup while a client instrumented with `RedisInstrumentor().instrument_client()` exists. Cluster transaction pipelines (redis-py 6.2 or later) record `WATCH` and the commands run while watching, and a redirected cluster pipeline is counted once.

### Changed

- Sentry events: Redis key names are replaced with [Filtered].

### Fixed

- OpenTelemetry log export: with the `logs` PII level `NONE`, a log call whose `extra` holds a value that Python cannot turn into text (nested too deeply, or an object whose `repr` fails) no longer raises into the application. The attribute is exported as `<unprintable>`. The OpenTelemetry log sanitizer filter (`OTelLogRecordSanitizer`) no longer raises for such an extra, at any PII level.
- Sentry events: credential redaction now covers every pair-list shape that later scrubbing already handled.
- Sentry events: credential redaction now covers more value shapes.

## [0.5.0] - 2026-12-20

### Upgrade notes

- **Minimum Django is now 5.2.17 (`Django>=5.2.17`, was `>=5.2`).** Raise any pin or constraint that holds Django below that before upgrading. The requirement still admits 6.0 to 6.0.7 and 6.1.0: on those lines, use 6.0.8 or 6.1.1 or later.
- **Minimum OpenTelemetry versions are now `opentelemetry-sdk>=1.45.2` (was `>=1.38.0`), `opentelemetry-exporter-otlp>=1.45.2` (was `>=1.44.0`) and `opentelemetry-instrumentation-logging>=0.66b2` (was `>=0.61b0`).** `opentelemetry-api` follows the SDK at 1.45.2. Raise any pin on these or other `opentelemetry-*` packages to the matching release before upgrading.

### Added

- PostgreSQL tracing: `init_postgres()` adds a span for each query, with values replaced by `?`. Install with `django-observe-kit[postgres]`. See [PostgreSQL tracing](https://github.com/wiphoo/django-observe-kit/blob/main/docs/postgres.md).

### Fixed

- OpenTelemetry log export: with `opentelemetry-sdk` 1.46 and the `logs` PII level `NONE`, logging a dict or list that Python cannot turn into text (nested too deeply, or holding an object whose `repr` fails) no longer raises into the application.

## [0.4.1] - 2026-12-08

### Fixed

- Sentry events: handle pair lists the same way on both scrubbing paths.

## [0.4.0] - 2026-12-08

### Upgrade notes

- **Breaking: Django 4.2 is no longer supported.** The minimum is now Django 5.2 (`Django>=5.2`). Upgrade Django before upgrading Observe Kit.
- **Minimum Django REST framework is now 3.18.2 (`djangorestframework>=3.18.2`, was `>=3.16`).** Raise any pin or constraint that holds it below that before upgrading.
- **The `wagtail` extra now requires `wagtail>=7.4.3` (was `>=7.4.2`).** Raise any pin or constraint that holds Wagtail below that before upgrading.
- **Middleware-order problems are now the system check `observe_kit.W003`, not startup log lines (#324).** `manage.py check --fail-level WARNING` in CI now fails for an app whose observe_kit `MIDDLEWARE` is misordered or missing a required entry. Set `SILENCED_SYSTEM_CHECKS = ["observe_kit.W003"]` to silence it, or `VALIDATE_MIDDLEWARE_ORDER=False` to skip the validation. The `observe_kit.apps` startup warnings are gone, so log-based alerts on them stop firing.
- **Breaking: the log line shape changed (#321).** Request context fields (`method`, `path`, `route`, `status`, `tenant_id`, `user_id`, `trace_id`, `span_id`, `duration_ms`, `db_queries`, `db_time_ms`) are now emitted once, at the top level of the line. `request_complete` no longer repeats them under a nested `extra` object, so queries on `extra.status` or `extra.trace_id` stop matching: use the top-level field. Key presence now varies per line: lines logged outside a request no longer carry the null fields or `db_queries=0` and `db_time_ms=0.0` (only `trace_id` and `span_id`, when a trace is active), while every line logged during a request still carries all eleven. `get_log_extra(event, **fields)` now returns only `event` and your fields, and `log_request_complete` logs its fields at the top level. A field you pass in `extra` is no longer overwritten by the request context. See [Log line shape](https://github.com/wiphoo/django-observe-kit/blob/main/docs/middleware.md#log-line-shape).
- **Field names that `LogRecord` reserves get a `field_` prefix.** `get_log_extra` and `log_request_complete` write `message`, `msg`, `name`, `args` and the other `LogRecord` attribute names as `field_message`, `field_name` and so on, so queries and code that read those keys need the new name. PII field rules for the original name still apply. This also means an existing log field already spelled that way, such as `field_name`, now follows the rules for `name` too. A plain `logger.info(..., extra=...)` call with a reserved name still raises `KeyError`.
- **Sentry `request.headers` and `request.env` values inside containers are now scrubbed.** Header and env field rules now apply to the items of list, tuple, set and dict values, and env rules also apply to non-string values, so what Sentry receives can change. Tuples and sets are sent as lists; nesting past the depth limit, and items that cannot be turned into JSON (such as a custom object or `NaN`), become `[Filtered]`.
- **`OBSERVE_KIT["METRICS_AUTH"] = None` now counts as not set.** `OBSERVE_KIT_METRICS_AUTH` now applies if it is present, so the `/metrics` access mode can change. Otherwise the mode is still `none`, and the unauthenticated `/metrics` notice is now logged.
- **The metric `method` label is now a fixed set.** `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`, `TRACE` and `CONNECT` are kept; every other value, including the former `unknown`, is `_OTHER`. Update dashboards and alerts that match on other values.
- **A request passed as a log argument is now logged as `<METHOD path>`,** so message text, and anything that matches on it, changes.
- **A host name with a trailing dot now resolves like the same name without it.** For example, `example.com.` no longer gives the tenant `example`.
- **Wagtail audit rows, metrics and log events now cover more pages** (bulk actions, descendants and aliases), so counts can be higher than before.
- **The audit log admin no longer offers adding rows.**
- **Masking output can differ** in logs, spans and Sentry events, where more email encodings and URL paths are now handled.
- **Additions:** the settings `TENANT_FROM_HOST` and `TENANT_RESOLVER` (defaults keep the current behaviour) and `observe_kit.checks.validate_middleware_order` (#322, #324).

### Added

- `observe_kit.checks.validate_middleware_order(middleware)`: public validator returning the list of problems, for tests (#324). The private `observe_kit.apps._validate_middleware_order` and `_CANONICAL_MIDDLEWARE_ORDER` remain as aliases for one release.
- System check `observe_kit.W003` for misordered or missing observe_kit middleware (#324).
- Settings `TENANT_FROM_HOST` (default `True`, so no behaviour change; `False` skips the Host-subdomain tenant) and `TENANT_RESOLVER` (dotted path to a `(request) -> Optional[str]` callable, used after `request.tenant` and the trusted header, before the Host step). An unimportable resolver is `observe_kit.E008` (#322).

### Fixed

- `log_request_complete` and `get_log_extra` no longer lead to a `KeyError` for field names that `LogRecord` reserves (`message`, `msg`, `name`, `args`, ...): the field is logged as `field_message` and so on, with the same PII rules.
- The Sentry scrubber applies the header and env field rules to list, tuple and dict values in `request.headers` and `request.env`, item by item.
- Audit rows, metrics and log events from `observe_kit.wagtail_integration` now cover Wagtail's bulk publish, unpublish and delete actions, and the descendants of single-page unpublish and delete, with one row per affected page. This includes pages scheduled by a bulk publish, and aliases that are unpublished along with their source page (recorded as `unpublish`).
- The audit log admin is read-only: it no longer offers adding rows.
- A host name with a trailing dot (`example.com.`) gives the same tenant ID as without it.
- A request passed as a log argument (`LOGGER.error("hit %s", request)`, or in a single mapping argument) is now logged as `<METHOD path>` instead of its repr, so the query string no longer reaches the message, Sentry's `logentry` or breadcrumbs at any PII level; the logged message text changes accordingly. A request already formatted into the message or nested in another argument is not reduced.
- The Sentry scrubber redacts a URL path more reliably when an email address in it is still encoded after the decode limit (part of #95).
- Email masking in logs, spans and Sentry events handles more text encodings.
- The Sentry scrubber and log formatter accept any code point.
- The metric `method` label uses a fixed set: `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`, `TRACE`, `CONNECT`, else `_OTHER` (this includes the former `unknown`).
- `/metrics` token mode answers 401 for a non-matching non-ASCII bearer token instead of raising `TypeError`, and a non-ASCII `METRICS_TOKEN` matches when sent as UTF-8.
- `OBSERVE_KIT["METRICS_AUTH"] = None` counts as not set: `OBSERVE_KIT_METRICS_AUTH` applies if present, otherwise the mode is `none` and the unauthenticated `/metrics` notice is logged.

### Changed

- The Sentry example pins GlitchTip 7.0.1 and drops the separate `glitchtip-worker` service, and the otel-hyperdx and Wagtail example stacks no longer reference a ClickHouse client image that does not exist.
- Docker Compose stacks and example run commands bind demo services to localhost. On Linux, the Grafana and Wagtail examples bind the app to the Docker bridge address so Prometheus can scrape it.
- `RequestContextFilter` adds request fields only to lines logged inside a request, and `request_complete` has no nested `extra` object (#321).
- Internal: the Sentry scrubber's decode-cap exhaustion policy (redact when the bounded percent-decode is still changing) is now defined once in `scrub/decode.py` (`decode_or_none`, `scan_exhausted`) and shared by its callers. No behaviour change (part of #95).
- Internal: `bounded_unquote` now runs on `decode_scan`'s loop, and email masking uses the shared `still_encoded` check. No behaviour change (#95).
- CI no longer runs the placeholder `E2E Tests` job, and the `e2e` pytest marker and `make test-e2e` target are removed (`tests/e2e` held no tests).

## [0.3.1] - 2026-12-06

### Upgrade notes

- **Trace ids now appear when tracing is off (#317).** `X-Trace-Id`, `trace_id` in logs and the Sentry `otel.trace_id` tag are now present even when tracing is not configured. The ids are random per request, exported nowhere and not propagated. Do not use their presence to detect whether tracing is on. With `OTEL_SDK_DISABLED=true` there is still no trace id.
- **The unauthenticated `/metrics` notice is now a log record, not a `RuntimeWarning` (#323).** It is emitted on the `observe_kit.metrics.prometheus` logger. Update `-W error::RuntimeWarning`, `filterwarnings` entries and `pytest.warns` checks that looked for it. An explicit `METRICS_AUTH=none` is silent.
- **The `request` log extra no longer carries the query string (#316).** This holds at every PII level, including Sentry.
- **Additions:** the JSON log field `ts` (part of #321) and the setting `SPAN_INCLUDE_QUERY` (default `True`, so spans keep the query unless it is set to `False`) (#319). An invalid `LOG_LEVEL` now falls back to `INFO` with a warning instead of leaving no handler (#318).

### Added

- `SPAN_INCLUDE_QUERY` setting (env `OBSERVE_KIT_SPAN_INCLUDE_QUERY`, default `True`, so behaviour is unchanged). Set it to `False` to keep the span `http.target` attribute to the scrubbed request path with no query string (#319). Unrecognised values are rejected like the other boolean settings (`observe_kit.E007`).
- JSON log lines now include a `ts` field: UTC ISO-8601 with millisecond precision (truncated, not rounded; appended as the last key), from the record's creation time (part of #321; no existing field is changed or removed).

### Fixed

- Security (#316): the `request` log extra that Django attaches to every 4xx/5xx log record (`django.request`, `django.security.*` such as `DisallowedHost`) is now logged as `<METHOD path>`, with no query string, on the JSON console, in OTLP log export and in Sentry event `extra` and breadcrumb `data`. Before, its repr put the full query string in the log, including non-secret keys and values. This applies at every PII level, `NONE` included (at Sentry `NONE` only this reduction is applied, nothing else is scrubbed). Other `request` extras (strings, dicts) are unchanged. The path is logged raw at `NONE`, so a value embedded in the path is not masked there. The `django.server` (runserver) message text still carries the query; that is a development server and out of scope.
- A request with a `Host` not in `ALLOWED_HOSTS` (#320) no longer makes the trace and request-context middleware log WARNINGs with tracebacks ahead of Django's own error. The span is now created for such a request (with `X-Trace-Id`), without `server.address` and `http.host`, and there is no subdomain tenant (a header tenant is still tried first).
- **Invalid `LOG_LEVEL` no longer silences logging (#318).** An unrecognised `LOG_LEVEL` (for example `verbose`) previously made `ready()` swallow the error and leave the process with no root handler. It now falls back to `INFO` and logs one warning that names the setting without echoing the value. An empty or whitespace-only value counts as unset. Surrounding whitespace is stripped.

### Changed

- With no tracer provider installed (tracing not configured), requests no longer log "Created span with invalid context, trace may be incomplete" (#317), and now get a valid trace id. **Upgrade note:** `X-Trace-Id`, `trace_id` in logs and the Sentry `otel.trace_id` tag now appear when tracing is off, so consumers that treated a missing `X-Trace-Id` as "tracing off" must adapt. The kit uses a private provider with no exporter and does not install a global one, so your own provider can still be set; the ids are random per request, exported nowhere and not propagated downstream. With `OTEL_SDK_DISABLED=true` the bare provider yields a no-op tracer, so there is no trace id and the invalid-context warning can return.
- **Behaviour change: the unauthenticated `/metrics` notice is now a log record, not a `RuntimeWarning` (#323).** With `METRICS_AUTH` unset (or `none` by default) and `DEBUG=False`, one structured log record is emitted on the first scrape per process instead of a plain-text `RuntimeWarning` at that point. The warning is gone, so `-W error::RuntimeWarning`, `filterwarnings` entries and `pytest.warns(RuntimeWarning, match="/metrics endpoint is exposed")` no longer see it; assert on the `observe_kit.metrics.prometheus` logger instead. An explicit `METRICS_AUTH=none` (dict key or `OBSERVE_KIT_METRICS_AUTH`) is now silent.

## [0.3.0] - 2026-12-05

### Upgrade notes

- **Unrecognised boolean values now stop startup (#312): this release can stop your deployment from starting.** Django now refuses to start, with `InvalidBooleanSettingError` (an `ImproperlyConfigured`) naming the setting, when `METRICS_IN_PROGRESS`, `VALIDATE_MIDDLEWARE_ORDER`, `TRUST_INCOMING_TRACE_CONTEXT` or `TENANT_HEADER_TRUSTED` is set (in the `OBSERVE_KIT` dict or as an `OBSERVE_KIT_*` environment variable) to anything other than `true`, `1`, `yes`, `y`, `on`, `t`, `false`, `0`, `no`, `n`, `off` or `f` (any case, surrounding whitespace ignored), a real `bool`, or an empty value (the default). Rejected, for example: `ture`, `enabled`, `2`, `1.0` and lists. Before, such a value silently used the default (`False` for the two trust flags, `True` for the other two), so a typo went unnoticed. **A deployment with such a value will not start after this upgrade.** To find it, grep your settings and deployment env files for these four names, or run `python manage.py check` (or any `manage.py` command) on a staging copy: the error names the offending setting and the type of its value, not the value itself. The error is raised in `ObserveKitConfig.ready()`, before system checks run, so `manage.py check` shows the exception rather than a check message; the id `observe_kit.E007` is reported only when the checks run after a successful setup, for example with `django.core.checks.run_checks()`. `ENABLED` and `DB_TRACKING` are unchanged.
- **Empty boolean settings mean "not set" (#310).** For `METRICS_IN_PROGRESS`, `VALIDATE_MIDDLEWARE_ORDER`, `TRUST_INCOMING_TRACE_CONTEXT` and `TENANT_HEADER_TRUSTED`, an empty or whitespace-only value (from an `OBSERVE_KIT_*` environment variable or the `OBSERVE_KIT` dict) now uses the default, as `CLASSIFY_UNRESOLVED_ROUTES` already did. Before, it was read as false, which silently turned off `METRICS_IN_PROGRESS` and `VALIDATE_MIDDLEWARE_ORDER` (both on by default) when the variable was set but empty, for example from a templated env file. If you relied on an empty value to disable one of them, set it to `false`. The two trust flags default to false, so their behaviour does not change. A key present in the `OBSERVE_KIT` dict still wins over the environment variable even when blank.

### Fixed

- `re:` entries in `EXCLUDE_PATHS*` are no longer tried on decoded request paths longer than 512 characters: such a path is observed (logged, traced, counted) even if a regex would exclude it, and exact entries are unaffected. This is a partial mitigation: it only limits low-degree polynomial patterns. High-degree patterns (`re:.*.*.*.*x` took several seconds at 512 characters) and exponential ones (`re:(/?a+)+z`) are still slow, there is no timeout, and the matcher runs several times per request. Prefer exact or simple anchored entries. See [Excluding paths](https://github.com/wiphoo/django-observe-kit/blob/main/docs/configuration.md#excluding-paths).

### Changed

- CI now also runs the unit tests on Python 3.13.
- Package metadata now lists Python 3.13.
- The `init_sentry()` docstring now says that `before_send` output is not scrubbed when the Sentry PII level is `NONE`, as described in the [PII guide](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md).

## [0.2.0] - 2026-12-05

### Upgrade notes

- **Route labels (#295, on by default).** Requests without a matched route are now `route="static"` (under `STATIC_URL`), `route="unmatched"` (other 404s) or `route="unknown"` (everything else, such as redirects). Dashboards and alerts on `route="unknown"` must also match `static` and `unmatched`. Set `CLASSIFY_UNRESOLVED_ROUTES` to `False` to restore the old output. The span name of such a request is now just the HTTP method (`GET`) instead of the raw path.
- **New default histogram buckets (#296).** `http_request_duration_seconds` goes from 7 to 11 finite buckets, so its `le` series change. With `PROMETHEUS_MULTIPROC_DIR`, empty the directory on the deploy that changes buckets. Set `METRICS_DURATION_BUCKETS` to `[0.1, 0.25, 0.5, 1, 2.5, 5, 10]` to keep the old ones.
- **New dependency:** `opentelemetry-instrumentation-logging>=0.61b0`, needed for `opentelemetry-sdk` 1.46 and later (#304).
- **Default sampler (#298):** with no `OTEL_SAMPLE_RATE` it is now `ParentBased(ALWAYS_ON)`, so an inbound unsampled `traceparent` is honoured when `TRUST_INCOMING_TRACE_CONTEXT` accepts it. **Fewer spans may be recorded:** a service behind an upstream that sends an unsampled `traceparent` you trust now drops those spans. Before, a sample rate already used `ParentBased`.
- **New settings:** `CLASSIFY_UNRESOLVED_ROUTES` (#295), `METRICS_DURATION_BUCKETS`, `METRICS_DB_TIME_BUCKETS` and `METRICS_DB_QUERIES_BUCKETS` (#296; defaults are `(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)`, `(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5)` and `(1, 5, 10, 25, 50, 100, 250)`), `METRICS_IN_PROGRESS` (#297), and `EXCLUDE_PATHS`, `EXCLUDE_PATHS_LOGGING`, `EXCLUDE_PATHS_TRACING` and `EXCLUDE_PATHS_METRICS` (#298).
- **New `manage.py check` ids:** `observe_kit.E002`, `E003` and `W002` (multiprocess directory, see below), `E004` (bucket settings), `E005` (`CLASSIFY_UNRESOLVED_ROUTES`) and `E006` (`EXCLUDE_PATHS*`).
- **`PROMETHEUS_MULTIPROC_DIR` now changes what `/metrics` serves (#294).** If you already export it, `/metrics` now aggregates the files of all workers instead of returning only the answering worker's data. A missing directory makes `/metrics` raise `ImproperlyConfigured` instead of serving per-worker data; `manage.py check` warns with `observe_kit.W002` when it is missing or not writable. `observe_kit.E002` (the variable was set after `prometheus_client` was imported, so storage is in memory; `/metrics` raises too) and `observe_kit.E003` (the variable is set but empty) are errors in `manage.py check`. The `process_*` and `python_gc_*` metrics are absent in this mode. A startup warning is logged when `WEB_CONCURRENCY` is above 1 and the variable is unset. See [Multiprocess metrics](https://github.com/wiphoo/django-observe-kit/blob/main/docs/metrics-multiprocess.md).
- **`http_requests_in_progress` is on by default (#297):** every `/metrics` scrape gains one series. Set `METRICS_IN_PROGRESS` to `False` to turn it off.
- **`[key, value]` pair lists** are read as name/value data only under `form`, `headers`, `query_string`, `cookies` and `data` (#293, see Changed).

### Added

- **`EXCLUDE_PATHS` leaves probe and scrape traffic out of logs, traces and metrics (#298).** A shared `EXCLUDE_PATHS` list plus additive `EXCLUDE_PATHS_LOGGING`, `EXCLUDE_PATHS_TRACING` and `EXCLUDE_PATHS_METRICS` lists (env: `OBSERVE_KIT_EXCLUDE_PATHS*`, comma-separated). Entries are exact `request.path` matches starting with `/`, or `re:` regexes matched with `fullmatch`. Excluded requests get no `request_complete` log (including the DRF exception handler's 5xx line), no span (and no `X-Trace-Id`; child spans opened during the request are not recorded) and no request metrics; request context, timing and DB tracking are unchanged. A metrics-excluded path does not move `http_requests_in_progress`, and route classification is skipped only for a path excluded from all three signals. The default excludes nothing. The default sampler (no `OTEL_SAMPLE_RATE`) is now `ParentBased(ALWAYS_ON)` so an unsampled parent is honoured, as it already was with a sample rate; fewer spans may be recorded for a service behind an upstream that sends an unsampled `traceparent` you trust. Invalid entries are reported by `manage.py check` as `observe_kit.E006` and raise `ImproperlyConfigured` when the middleware loads. See [Excluding paths](https://github.com/wiphoo/django-observe-kit/blob/main/docs/configuration.md#excluding-paths).
- `http_requests_in_progress` gauge (#297): the number of requests being handled, with no labels. It is on by default, so every `/metrics` scrape gains one series; set `METRICS_IN_PROGRESS` to `False` (env `OBSERVE_KIT_METRICS_IN_PROGRESS`) to turn it off. It is released when the request finishes, including on an exception or a cancelled ASGI request (a cancellation landing in the microsecond window while the increment runs in the worker thread can leave the gauge one too high until the worker restarts), and uses `multiprocess_mode="livesum"` with `PROMETHEUS_MULTIPROC_DIR`.
- System checks for `PROMETHEUS_MULTIPROC_DIR`: `observe_kit.E002` (set after `prometheus_client` was imported, so storage is in memory), `observe_kit.E003` (set but empty) and the warning `observe_kit.W002` (not a writable directory); `/metrics` raises `ImproperlyConfigured` in the first and third case instead of an empty page, a startup warning when `WEB_CONCURRENCY` is above 1 and it is unset, and [`docs/metrics-multiprocess.md`](https://github.com/wiphoo/django-observe-kit/blob/main/docs/metrics-multiprocess.md) with a gunicorn setup.

### Changed

- **Unresolved requests are labelled `static`, `unmatched` or `unknown` instead of always `unknown` (#295).** A request under `STATIC_URL` is `static`, any other 404 is `unmatched`, and other requests without a route (redirects, 400) stay `unknown`. The label is the same in the metrics `route` label, the `request_complete` log (`route` was empty) and the span `http.route`; the span is renamed to just the HTTP method (`GET`, per OTel semantic conventions; both were the raw request path for unresolved requests). A 404 under `STATIC_URL` is `static`, and an empty value of the setting counts as unset (default on). It is one of three constants, never derived from the path. **Upgrade note, behaviour change on by default:** dashboards and alerts that filter `route="unknown"` now also need `static` and `unmatched`. Set `OBSERVE_KIT["CLASSIFY_UNRESOLVED_ROUTES"] = False` (or `OBSERVE_KIT_CLASSIFY_UNRESOLVED_ROUTES=false`) to restore the old output. An invalid value is reported by `manage.py check` as `observe_kit.E005` and treated as `True`.
- **`http_request_duration_seconds` has finer default buckets (#296).** It now uses `(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)` instead of `(0.1, 0.25, 0.5, 1, 2.5, 5, 10)`, so requests faster than 100 ms are no longer all in the first bucket. This goes from 7 to 11 finite buckets, or from 10 to 14 series per label combination including `+Inf`, `_sum` and `_count` (about 40% more for this metric). **Upgrade note:** the set of `le` values changes, so quantile queries spanning the upgrade mix old and new buckets for a while; `le="0.1"` and above are kept. To keep the old buckets set `METRICS_DURATION_BUCKETS` to `[0.1, 0.25, 0.5, 1, 2.5, 5, 10]`. With `PROMETHEUS_MULTIPROC_DIR`, empty the directory on the deploy that changes buckets.
- An invalid histogram bucket setting does not affect other components: it is validated only where it is used. `/metrics` (and the first observed request, which logs a warning and records no histogram) fail with `MetricsBucketsError` naming the setting, and `manage.py check` reports `observe_kit.E004`. `ObserveKitConfig.ready()` is unchanged: other invalid settings, such as `METRICS_AUTH`, still stop startup.
- The three metrics histograms (`HTTP_REQUEST_DURATION`, `DB_QUERIES_PER_REQUEST`, `DB_TIME_PER_REQUEST`) are built on first use instead of at import; the names stay importable from `observe_kit.metrics`.
- **Data under keys other than `form`, `headers`, `query_string`, `cookies` and `data` is no longer treated as name/value pairs.** Until now a list of `[key, value]` pairs under any key was scrubbed by name (a pair named `authorization` dropped, `email` masked, `password` redacted), which also altered positional data such as `[["authorization", "GET"], ["z", "1"]]` and changed its length. Now only a pair list under one of those five keys (case-insensitive, and nested below them) gets that treatment; anywhere else it is kept as a positional array. This applies to `sanitize_body`, log records, `audit()` payloads and Sentry events. **If you attach credentials as a pair list under another key, they are now sent as they are**: use a dict, or put them under one of those keys. Sentry's own pair-list fields (`request.headers`, `query_string`, `cookies`, `data`, `tags`) are unchanged. See [Body sanitization](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#body-sanitization). Part of #97.

### Fixed

- **`import observe_kit` no longer fails with `opentelemetry-sdk` 1.46.0.** That release deleted `LoggingHandler` and moved the logs SDK to `opentelemetry.sdk.logs`, so any fresh install raised `ImportError: cannot import name 'LoggingHandler' from 'opentelemetry.sdk._logs'`. The new layout is used when present, and SDK 1.38 to 1.45 keep working. With 1.46 the handler comes from `opentelemetry-instrumentation-logging`, now a dependency (`>=0.61b0`); `code.*` attributes and structured (non-string) log bodies are kept as before.
- `/metrics` now serves summed, monotonic counters and histograms across worker processes when `PROMETHEUS_MULTIPROC_DIR` is set (#294). Before, it returned only the answering worker's data. Behaviour change: projects that already export the variable now get the multiprocess registry on `/metrics`; a missing directory raises `ImproperlyConfigured` instead of serving per-worker data. `process_*` and `python_gc_*` metrics are absent in that mode.

## [0.1.1] - 2026-11-29

**0.1.0 users should upgrade.** This release fixes cases where secrets reached Sentry: credentials in data your application attaches, and some `token=...` text. It does not close every leak. Scrubbing is still a safety net with [documented gaps](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#known-limitations).

**Warning for Django 4.2 projects: name Django in the install command.** With pip, if Django REST framework is not already installed, installing this package into a Django 4.2 environment picks the latest Django REST framework, which needs Django 5.2 or later, and **upgrades Django** (in our tests with pip 26.3, to 6.1.3 on Python 3.12 and to 5.2.19 on Python 3.10 and 3.11). Django is also upgraded if the installed release is older than 4.2.30, the oldest this package accepts, even with Django REST framework installed (from 4.2.29 with Django REST framework 3.17.2 on Python 3.12, to 6.1.3). To stay on 4.2:

```bash
pip install -U django-observe-kit "Django~=4.2.30"
```

### Added

- Django 4.2.30 is now accepted, for compatibility only (0.1.0 required 5.2 or later): `Django>=4.2.30,!=5.0.*,!=5.1.*`. Django 5.0 and 5.1 remain unsupported. CI runs the unit suite on Django 4.2, 5.2, 6.0 and 6.1. **Django 4.2 is end-of-life (2026-04-07), and Django 4.2.30 and the newest Django REST framework that runs on it (3.17.2) have [security advisories with no fix](https://github.com/wiphoo/django-observe-kit/blob/main/SECURITY.md#django-42), including high severity ones. Use Django 5.2 or later.** The `wagtail` extra still needs Django 5.2 or later. Projects on Django 5.2 or later are not affected: resolvers still select current Django REST framework releases.

### Security

- Above the `NONE` level, Sentry events now redact [listed credential names](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#data-you-attach-to-sentry-yourself) in data the application attaches (`extra`, contexts, tags, user, breadcrumb and span data, `logentry.params`, stack-frame variables, and what a `before_send` hook adds). 0.1.0 did not redact these by name, so they could be sent raw, such as `access_token`, `refresh_token` or `signature` in `extra`, nested credentials, and credentials in contexts or tags; the Sentry SDK's own scrubber filtered only some exact names. The names and rules are those of `audit()`: `code`, `key`, `session` and `sig` are not included, other names such as `client_secret` are still sent, these name rules do not search inside strings, and active `EXTRA_*` rules apply instead.
- At every Sentry level, `NONE` included, the result of a `before_send` hook passed to `init_sentry()` is now copied, before any scrubbing, and may hold [only known types](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#what-your-before_send-hook-may-add): JSON data and containers, `datetime` (also as the event `timestamp`), `date`, `Decimal` and `UUID` as text, and bytes and `str` / `int` / `float` subclasses as their base value. Every other object, including a dataclass, is sent as `[Filtered]` without calling its `repr()`, `str()` or `__sentry_repr__`; cycles and very deep or very large data are filtered too. In 0.1.0, a `datetime`, `date`, `Decimal`, `UUID`, dataclass or other custom object added by the hook made the whole event fail to encode in the transport. The `init_sentry()` docstring no longer says the hook gets an unscrubbed event.
- `init_sentry()`'s event hooks no longer raise into the SDK. If scrubbing an error event fails, a [placeholder without the event's data or attachments](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#sinks-and-defaults) is sent instead of nothing; a transaction or check-in is dropped, and so is an event whose user hook raises. Each case logs a rate-limited warning that Sentry ignores. The SDK's client report now counts these drops as `before_send`, not `callback_error`.
- Above the `NONE` level, `name=value` and `?name=value` credentials in free text, such as `rejected token=...`, are now redacted in span text, sanitized log records and Sentry free text (such as messages, exception values and log data; [not every string you attach](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#credential-redaction-otel-sentry-and-audit-sinks)), for the listed credential names except `code`, `key`, `session` and `sig`. An unquoted `?name=` or `&name=` pair of a URL or path query is still left to the URL scrubbing. This is text matching with [gaps](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#tracing). It also redacts harmless text of that shape, such as `login(token=token)` in a stack trace, and `EXTRA_*` rules do not change it.
- Cost and limits of that free-text redaction: it can change characters such as `?`, `#` and `//` that the URL scrubbing goes by. So whenever it changes a string, the URL scrubbing also runs on the original, and [a word that run does not show is redacted too](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#credential-redaction-otel-sentry-and-audit-sinks), so that the new rule does not reveal text that the URL scrubbing hid in 0.1.0. In awkward text, such as an unencoded URL or `#` inside a value, more than the secrets can become `REDACTED`, including parameter names. Every string the new rule changes takes about two passes to scrub.

### Fixed

- Sentry log data with a `sentry-sdk` whose serializer internals are missing or changed type: events are no longer dropped silently. Events and breadcrumbs are sent with the [log data withheld](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#log-data-in-sentry), and one warning is logged.
- Sentry log data: a value that raises while being cleaned (such as a custom repr processor, or a tuple subclass's `_fields`) is sent as `[Filtered]` instead of replacing the whole log record with the placeholder.
- Sentry log data: in `[name, value]` pairs, the value is redacted too when its name cannot be told from what is shown (such as a raising or masking `__sentry_repr__` on the name), and one bad entry no longer stops the rules from applying to the other pairs.
- Sentry log data: a `datetime` subclass in `extra` or breadcrumb data is sent as the time, as the Sentry SDK does, not as its `repr()`.
- A lone surrogate character (such as `\ud800`) in a log message or `%` argument no longer makes the OTLP export of its whole batch fail. Observe Kit replaces lone surrogates with U+FFFD in the log records its OpenTelemetry handler exports and in the data it writes to spans, at every PII level. Other handlers still receive the original record.
- With the root log level at `DEBUG`, Sentry enabled and a failing collector, an idle process no longer keeps sending Sentry error events. The OpenTelemetry log handler now skips records logged on the thread `sentry-sdk` sends from, such as its `urllib3` lines; other handlers still receive them. Export errors and application errors still reach Sentry.

### Changed

- The README shows the PyPI version and supported Python versions badges, and advises keeping Django and Django REST framework on the latest patch release, because the minimum versions allow releases with security advisories.

## [0.1.0] - 2026-11-28

First release.

### Features

- **Request context and structured logging:** request-scoped context and JSON logs, including a `request_complete` event, with [log record sanitization](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#log-record-sanitization-logs-sink). With `OBSERVE_KIT` set and `observe_kit` in `INSTALLED_APPS`, logging, tracing (when `SERVICE_NAME` is set) and Sentry (when `SENTRY_DSN` is set) are initialised at startup.
- **OpenTelemetry:** traces and log export over OTLP/HTTP, and an `X-Trace-Id` response header. To prevent the direct export loop, the log handler does not export records logged while telemetry is being exported (such as `urllib3` request lines and exporter errors). An indirect loop through Sentry remains (see known limitations). The cost: anything else logged on the exporting thread during that call, for example by a `requests` hook, is not exported through it either. Other handlers still receive these records.
- **Prometheus:** HTTP request count and duration, database queries and time per request, audit and Wagtail page counters, and a `/metrics` view.
- **Sentry:** `init_sentry()` with PII scrubbing of error and transaction events, and request/trace/tenant context.
- **DRF:** ViewSet action detection, span renaming, and an exception handler.
- **Audit log:** the optional `observe_kit.audit` app stores audit entries with trace and tenant IDs, records logins and logouts, and refuses updates and deletes through ordinary ORM calls (`save()` and `delete()` on a row, `update()` and `delete()` through `AuditLog.objects`) and the admin. This is [not a guarantee](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#audit-sink): for example `AuditLog._base_manager`, `bulk_create(update_conflicts=True)`, deleting the actor's user (`actor` is cleared) and direct SQL bypass it. `user_agent` and `remote_addr` are cut to their column length after the mask and hash rules; in those columns and in `extra` / `before` / `after`, NUL and lone surrogate characters are stored as U+FFFD, and `NaN` and infinite floats in the JSON data as `"nan"` / `"inf"` / `"-inf"`.
- **Wagtail (optional, `[wagtail]` extra):** audit entries and counters for page publish, unpublish and delete. Add `observe_kit.wagtail_integration` to `INSTALLED_APPS` to register the hooks.
- **Tenant ID:** `request.tenant.id`, else a trusted `X-Tenant-ID`, else the first label of a host name with three or more labels (not `www` or `localhost`, never from an IP-address host). The client controls the host within `ALLOWED_HOSTS`, so do not use it for authorization. A host-derived value keeps its case and must match `[A-Za-z0-9._:-]{1,128}`, otherwise the host gives no tenant. `request.tenant.id` is not checked (`AuditLog.tenant_id` is declared with a maximum of 128).
- A startup warning for misordered middleware and system checks for the metrics access settings.

### Security and PII defaults

- Every PII sink (`logs`, `otel`, `sentry`, `audit`) defaults to `BASIC`. What each sink covers differs. See [PII sanitization](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md).
- Above the `NONE` level, log records on the JSON output of `configure_logging()` and on the OpenTelemetry log handler of `init_tracing()` are [sanitized](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#log-record-sanitization-logs-sink): field rules and credential redaction for `extra`, dict messages and container arguments, and email masking and URL scrubbing in text. This is a safety net with [many gaps](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#log-records), and other handlers receive the original record.
- With `init_sentry()`, breadcrumbs and events that the Sentry SDK makes from log records get the [log record rules](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#log-data-in-sentry) before the Sentry scrubbing, at the stricter of the `logs` and `sentry` levels, unless the Sentry level is `NONE`. `before_send` sees this data already cleaned (`hint["log_record"]` is still the original record). `logentry.params` is sent only when every argument is plain JSON. Objects in `extra` are generally shown as the SDK would show them (`__sentry_repr__` or `repr()`), then scrubbed as text; an object in which the log rules would change something, or which they cannot check completely, is sent as `[Filtered]`.
- Above the `NONE` level, the `otel` and `sentry` sinks redact credential-style query values such as `token` and `password` in URLs, and `audit()` stores such names in `extra`, `before` and `after` as `[Filtered]`. The matching is by [listed name](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#credential-redaction-otel-sentry-and-audit-sinks) only; `audit()` does not include `code`, `key`, `session` or `sig`, or look inside strings.
- Above the `NONE` level, what Observe Kit writes to its [spans](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#span-sanitization-otel-sink) (names, string attributes, exception events and status descriptions) has emails masked and URL credentials redacted. This has [gaps](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#tracing), and your own spans, attributes and events are not sanitized.
- Sentry events do not include stack-frame local variables unless you call `init_sentry(..., include_local_variables=True)`. The `OBSERVE_KIT["SENTRY_DSN"]` auto-initialisation has no setting for this. With it on, scrubbing misses values such as names, `client_secret`, and `password` / `token` keys nested in a local. Source lines around each frame are still sent.
- A `before_send` you pass to `init_sentry()` runs before the Sentry scrubbing, so it sees data Observe Kit has not yet scrubbed, apart from the log data above (the SDK's own `EventScrubber` has already run); its result is then scrubbed.
- Sentry metrics and Sentry logs are disabled, because they would bypass scrubbing.
- Incoming `traceparent` / `tracestate` headers are ignored unless `TRUST_INCOMING_TRACE_CONTEXT` is on. `TRUSTED_TRACE_SOURCES` only narrows that trust to listed client IPs; on its own it does nothing.
- `X-Tenant-ID` is ignored unless `TENANT_HEADER_TRUSTED` is on and the peer is in `TRUSTED_PROXIES`.
- `X-Forwarded-For` is only read from peers in `TRUSTED_PROXIES` (empty by default), taking the rightmost entry that is not a trusted proxy.
- Prometheus `route` and `tenant` labels are capped at 1000 distinct values each per process by default.
- **`/metrics` is unauthenticated by default.** Set `METRICS_AUTH` to `"token"` or `"staff"` in production.

### Requirements

- Python 3.10 or later; 3.11.5 or later is recommended with the `wagtail` extra (see [known limitations](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#wagtail-extra-on-older-python)).
- Django 5.2 or later and Django REST framework 3.16 or later.
- `sentry-sdk` 2.x only (`>=2.66.1,<3`).

### Known limitations

Scrubbing is a safety net, not a guarantee. Read [known limitations](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#known-limitations) before relying on it.

- **Logs:** free text other than emails and URL credentials is not cleaned (`password=hunter2`, bare tokens, phone numbers, names, positional arguments, the arguments of exception objects such as `ValueError({"password": ...})`), nor are unlisted field names (including nested `csrftoken` and `sessionid`). An `EXTRA_MASK_FIELDS` rule (even at `BASIC`), or at `SENSITIVE` an `EXTRA_HASH_FIELDS` rule, for a listed name replaces `REDACTED` in URL queries in log text, which can keep part of the value or a guessable hash. Only the outputs Observe Kit configures, and Sentry data made by `init_sentry()`, are cleaned; other handlers, including Django's `django` and `django.server` handlers, write the original. A lone surrogate character in a log message or `%` argument made the OTLP export of the whole batch it was in fail, while `force_flush()` still returned `True`.
- **Do not log `request.META` or large or sensitive objects.** Under `runserver`, `META` includes the process environment. Every sequence is opened, so logging a paginator `Page` runs its query. `memoryview` and `array.array` values are written as unscrubbed numbers, and other objects as their `str()`.
- **Log size and cost:** large data becomes `[Filtered]`, and a record whose `%` format then fails loses its fields, including `trace_id`. There is no limit on total text size (large crafted input can take many seconds of CPU), and sanitizing costs CPU on every record and output. If reading the settings fails at runtime, every record is replaced by a placeholder.
- **Tracing:** among other gaps, tokens in path segments, `token=...` or `?token=...` in free text with no URL or path before it, secrets written as literals in source lines shown in stack traces, and everything your own code adds (including exceptions the OpenTelemetry SDK records on your child spans) are exported as is. Path tokens also reach the `request_complete` and `django.request` logs and Sentry's `request.url`, `http.path` tag and, for unmatched URLs, transaction name. `logo@2x.png` is masked like an email. Request spans are named after the raw path (high cardinality), except for DRF ViewSets with `DRFIntegrationMiddleware`.
- **Exporting logs at shutdown:** `handler.flush()`, `logging.shutdown()` and `logging.config.dictConfig()` do not export the queued records of the log handler added by `init_tracing()`. Periodic export continues. A `LoggerProvider` with `shutdown_on_exit=True` (the default) also exports at a normal exit, but processes that end without running `atexit` (a `multiprocessing` fork child leaving through `os._exit`, an unhandled `SIGTERM`) lose queued records. With an unreachable collector, exit can take about `OTEL_EXPORTER_OTLP_TIMEOUT` (default 10 seconds) or longer, which may exceed a 10-second container stop timeout. This also slows management commands such as `check` and `migrate` (in our tests with default settings each took about 7 to 11 seconds, and it can be longer).
- **Credentials in data you attach to Sentry can be sent as is, at `BASIC` and `SENSITIVE`** ([details](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#data-you-attach-to-sentry-yourself)): Observe Kit does not redact by credential name in `set_extra`, `set_context`, `set_tag`, `set_user`, breadcrumb or `capture_message` data. Top-level names such as `password` and `token` in `extra` are filtered only by the Sentry SDK's own scrubber, which matches exact names (`user_password` is sent); nested values, contexts and tags, and top-level `access_token`, `refresh_token` and `signature`, are not. A log call's `extra` gets the log rules instead.
- **Sentry:** among other gaps, attachments, phone numbers and bare `token=...` in free text, and credential names such as `client_secret` and `csrfmiddlewaretoken` are not redacted. Source lines are sent, and cron check-ins are still sent. Calling `sentry_sdk.init()` yourself afterwards replaces the scrubbing client.
- **[Sentry log data](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#log-data-in-sentry):** the log gaps apply, and a top-level `bytes` key in `extra` is sent with its value. **Do not rely on `__repr__`, `__str__` or `__sentry_repr__` to hide secrets:** `%s` and a message object call `str()`, as `logging` and the plain SDK do, and what `repr()` or `__sentry_repr__` prints for an object in `extra` can be sent (also when `__str__` masks it). A raising custom repr processor, or a tuple subclass whose `_fields` raises, replaces the whole log record with the sanitizer placeholder, and a `datetime` subclass in `extra` is sent as its `repr()`. The console and OpenTelemetry outputs show dataclass fields and `str()` whatever a custom `__repr__` hides. In URLs in Sentry log data, mask and hash rules do not behave as elsewhere ([details](https://github.com/wiphoo/django-observe-kit/blob/main/docs/pii.md#credential-redaction-otel-sentry-and-audit-sinks)). Data not built from a log record, and apps that call `sentry_sdk.init()` themselves, get no log cleaning. With the SDK's debug output on, a breadcrumb dropped because cleaning failed is printed raw to local stderr. With `logs: SENSITIVE` and `sentry: BASIC`, hashes reach Sentry and `init_sentry()` does not warn about an empty `PII_HASH_SALT`.
- **Sentry cost:** cleaning runs synchronously inside the log call, on every record the SDK captures (by default `INFO` and above), before the SDK truncates anything. In our tests a 1 MB string full of URLs took about 1.5 to 4 seconds, and larger data took longer. It does not run a lazy `QuerySet` passed directly in `extra`, but a paginator `Page` there still runs its query, and the console and OpenTelemetry log outputs run both; a `QuerySet` passed as a `%` argument is run and its rows can reach Sentry.
- **`DEBUG` with Sentry and a failing collector:** with the root level at `DEBUG`, an idle process whose collector answered 503 or refused the connection kept sending Sentry error events (exporter error, then `urllib3` `DEBUG` lines from sending it, exported again), using Sentry quota. Keep the root level above `DEBUG`, or set the `urllib3` logger to `INFO`.
- **Audit:** unlisted names (such as `csrfmiddlewaretoken`) and text inside strings (including URL queries in header values such as `Referer`) are stored as given, as are `[key, value]` pairs in a set, or in a list that mixes them with other items. On PostgreSQL, `audit()` raises and writes no row for an `action` or tenant ID over 128 characters, an `object_id` over 256, an object class name over 128, or a NUL or lone surrogate in the `action`, tenant ID or object ID.

Notes from before this release are in the [development history](https://github.com/wiphoo/django-observe-kit/blob/main/docs/changelog-pre-0.1.0.md).
