# Documentation

Django Observe Kit wires request context, structured logging, OpenTelemetry
tracing, Prometheus metrics, Sentry enrichment, and audit logging into Django,
DRF, and Wagtail — with PII-aware defaults.

## Guides

- **[Configuration Reference](configuration.md)** — every `OBSERVE_KIT` setting,
  loaded via `observe_kit.settings.get_observe_kit_settings()`.
- **[Middleware Reference](middleware.md)** — the middleware stack, required
  ordering, and the shared `RequestContext`.
- **[PII Sanitization](pii.md)** — how headers, query params, and bodies are
  sanitized for spans, Sentry, the audit log, log records, and the logging request context,
  and the [known limitations](pii.md#known-limitations).
- **[PostgreSQL tracing](postgres.md)** — a span for each query, with values
  replaced by `?`.
- **[Redis tracing](redis.md)** — spans, metrics and slow or failed command logs for
  Redis, without keys or values.
- **[Multi-process servers](metrics-multiprocess.md)** — correct `/metrics` under
  gunicorn with `PROMETHEUS_MULTIPROC_DIR`.
- **[HyperDX + ClickHouse Quickstart](HYPERDX_QUICKSTART.md)** — get traces and
  logs flowing into HyperDX in about 5 minutes.

## Feature overview

- **Context & tracing** — request-scoped `contextvars`, W3C trace-context
  propagation (incoming trace headers only when you opt in), and an `X-Trace-Id` response header.
- **Per-sink PII control** — `PiiConfig` sets independent sanitization levels for
  logs, OTEL, Sentry, and the audit sink.
- **DRF integration** — automatic ViewSet action detection and span renaming to
  `drf.<ViewSet>.<action>`.
- **Metrics** — Prometheus request counters, duration and DB histograms and an
  in-flight gauge, with label-cardinality caps and optional DB-query tracking.
- **Audit & Sentry** — audit entries carrying trace IDs and Sentry error
  enrichment.

## Runnable examples

Each subdirectory under [`examples/`](../examples) is a standalone `uv` project
demonstrating one feature area (`django-core`, `drf-observability`,
`otel-hyperdx`, `grafana-metrics`, `metrics-security`, `sentry`,
`pii-sanitization`, `audit-logs`, `tenant-trace-security`,
`wagtail-observability`). See [`examples/README.md`](../examples/README.md).

## Contributing & releases

- [`CONTRIBUTING.md`](../CONTRIBUTING.md) — development workflow and test commands.
- [`CHANGELOG.md`](../CHANGELOG.md) — user-facing release notes.
- [Release checklist](releasing.md) — how a version reaches PyPI.
- [`SECURITY.md`](../SECURITY.md) — how to report a vulnerability.
