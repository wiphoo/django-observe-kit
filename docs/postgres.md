# PostgreSQL tracing

`init_postgres()` adds a span for each query your application runs through
`psycopg` or `psycopg2`, including queries made by the Django ORM.

## Install

```bash
pip install "django-observe-kit[postgres]"
```

The database driver is your application's own dependency. You need `psycopg` 3.1
or later, or `psycopg2` / `psycopg2-binary` 2.7.3.1 or later. **OpenTelemetry
skips an older driver and only logs an error, so no spans appear.**

## Set up

Call `init_postgres()` after `init_tracing()` (the provider is looked up at that moment) and before the first database
connection is opened. In `wsgi.py`:

```python
from django.core.wsgi import get_wsgi_application
from observe_kit.postgres_integration import init_postgres

application = get_wsgi_application()  # Django setup, including init_tracing()
init_postgres()
```

In `asgi.py`, call it the same way after `get_asgi_application()`. Processes that
do not load either file, such as most management commands, are not traced unless
they call it too.

Only the first call has an effect; later calls in the same process do nothing, even with a
different `tracer_provider`. `init_postgres()` uses the global tracer provider; pass `tracer_provider=` to use
another one. It replaces OpenTelemetry instrumentation set up earlier with
`instrument()` for these two drivers, for connections opened afterwards.
Connections that are already open, or set up with `instrument_connection()`, keep
their earlier instrumentation, which records SQL as written. `init_postgres()`
raises `ConfigurationError` if the extra is not installed, neither driver can be
imported, or the installed instrumentation version is not supported.

## What a span shows

Queries run with a cursor's `execute()`, `executemany()` or `callproc()` get a
span. With `psycopg` 3, server-side (named) cursors, including the one behind
Django's `QuerySet.iterator()`, `cursor.copy()` and `cursor.stream()` get none.

A query such as `INSERT INTO users VALUES ('jane@example.com')` gives a span like:

| Field | Value |
|-------|-------|
| name | `INSERT` |
| `db.system` | `postgresql` |
| `db.statement` | `INSERT INTO users VALUES (?)` |
| `db.name`, `db.user` | the database name and user |
| `net.peer.name`, `net.peer.port` | the database server |

A failed query has an error status and an `error.type` with the exception class
name, for example `UniqueViolation`. Your code receives the exception unchanged.

Attribute names follow the OpenTelemetry instrumentation, so
`OTEL_SEMCONV_STABILITY_OPT_IN` can change them (`db.query.text` instead of
`db.statement`, for example).

## What is hidden

- Quoted strings (including dollar-quoted ones) and numbers in the SQL are
  replaced by `?`.
- Query parameters are not recorded. Placeholders such as `%s` stay in the
  statement.
- SQL comments are removed.
- The exception message and stack trace are not recorded on the query span,
  because PostgreSQL error messages can quote row values. If the exception leaves
  your view, Observe Kit's request span in the same trace does record them, with
  [span sanitizing](pii.md#span-sanitization-otel-sink), which does not remove
  every row value (a person's name is kept, for example).

Table and column names are recorded, including double-quoted ones, as are keywords
such as `true` and `NULL`. Do not build names from personal data. Only the first
20,000 characters of a statement are read, and at most 2000 are recorded; a cut
statement ends in `...`. Where it is unclear where a string or comment ends, the
rest of the statement is hidden.

## OpenTelemetry metrics

If your application sets up an OpenTelemetry meter provider (Observe Kit does
not), the instrumentation can also record the metrics
`db.client.operation.duration` and `db.client.response.returned_rows`. With
OpenTelemetry instrumentation 0.66b2 this happens only if you set
`OTEL_SEMCONV_STABILITY_OPT_IN` to `database` or `database/dup`; with 0.67b1 it
happens without it too.
Their `db.operation.name` attribute is the leading word of the SQL, such as
`SELECT`, and is left out when there is none, as in a query that is only a
comment.
