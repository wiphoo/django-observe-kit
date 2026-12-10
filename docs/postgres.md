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

Call `init_postgres()` after `init_tracing()` and before the first database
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

`init_postgres()` uses the global tracer provider; pass `tracer_provider=` to use
another one. It replaces any OpenTelemetry instrumentation already set up for
these two drivers. It raises `ConfigurationError` if the extra is not installed or
neither driver can be imported.

## What a span shows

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
- The exception message and stack trace are not recorded, because PostgreSQL
  error messages can quote row values.

Table and column names are recorded, including double-quoted ones, as are keywords
such as `true` and `NULL`. Do not build names from personal data. A statement is
cut to 2000 characters, and where it is unclear where a string or comment ends,
the rest of the statement is hidden.

## OpenTelemetry metrics

These rules apply to spans only. The OpenTelemetry instrumentation also records
the metrics `db.client.operation.duration` and
`db.client.response.returned_rows`, which are exported if your application sets up
an OpenTelemetry meter provider (Observe Kit does not). Their `db.operation.name`
attribute is **the first word of the SQL exactly as written**: for
`SELECT'jane@example.com'`, with no space, it contains the value. If you write raw
SQL like that and export these metrics, add whitespace after the first keyword or
drop the attribute with an OpenTelemetry
metric view.
