# Redis tracing

`init_redis()` adds a span, a metric sample and, for slow or failed commands, a log
line for each Redis command your application runs through `redis-py`, including
commands from Django's `RedisCache` backend. It works with the sync and asyncio
clients, pipelines and cluster clients.

## Install

```bash
pip install "django-observe-kit[redis]"
```

The extra installs `redis` 5.0 or later, `opentelemetry-instrumentation-redis` and
`wrapt`. `init_redis()` raises `ConfigurationError` if the extra is not installed.
Importing `observe_kit` works without it.

## Set up

Call `init_redis()` once per process. With the default `tracer_provider=None`, spans go
to the global tracer provider, including one that `init_tracing()` sets later. In
`wsgi.py`:

```python
from django.core.wsgi import get_wsgi_application
from observe_kit.redis_integration import init_redis

application = get_wsgi_application()  # Django setup, including init_tracing()
init_redis()
```

In `asgi.py`, call it the same way after `get_asgi_application()`. Processes that do
not load either file, such as most management commands, are not covered unless they
call it too.

| Option | Default | Meaning |
|--------|---------|---------|
| `slow_ms` | `100.0` | Commands taking this many milliseconds or longer log `redis command slow`. Must be 0 or more. |
| `key_prefix` | `False` | Opt in to recording a plain-word key prefix (see below). |
| `tracer_provider` | `None` | The provider to use. `None` uses the global provider. |

Only the first call has an effect; later calls in the same process do nothing, even
with different options. `init_redis()` replaces OpenTelemetry Redis instrumentation set
up earlier with `RedisInstrumentor().instrument()`, also when another library, such as
Sentry, patched Redis after it. A wrapper your application placed directly on top of
that earlier instrumentation is removed with it.

Per-client instrumentation from `RedisInstrumentor().instrument_client(client)` is
replaced too: `init_redis()` removes it from the clients and pipelines that exist at
that moment, and later `instrument_client()` calls do nothing. Both log a WARNING on
`observe_kit.redis`.

## Spans

Each command gets a span named after the command, for example `SET` or `CONFIG GET`;
a pipeline span is named after its first command. The command name is the first word of
the first argument, upper-cased, when it looks like a command name (a letter followed by
up to 31 letters, digits, `.`, `_` or `-`), plus a known subcommand such as `GET` in
`CONFIG GET`. It is recorded as given: an application that passes data as the command
name, as in `execute_command(user_id)`, records that data. The statement keeps the
command name and a `?` per argument (`SET ? ?`), even when the application passes
arguments inside the command string, as in `execute_command("SET user v")`. A failed command
has an error status and an `error.type` with the exception class name, for example
`ConnectionError`. Your code receives the exception unchanged. Arguments, search
queries and the exception message are not recorded on the span.

## Metrics

Both appear on `/metrics`.

| Metric | Labels |
|--------|--------|
| `redis_commands_total` | `command`, `status` (`ok` or `error`) |
| `redis_command_duration_seconds` | `command` |

`command` is the command name described under Spans, or `PIPELINE` for a pipeline
(counted once, not once per queued command). A first word that does not look like a
command name is labelled `_OTHER`. At most 200 distinct `command` values are kept per
process; later new values share one overflow label.

A `WatchError`, which an optimistic-locking pipeline raises when a watched key changed
and which your code is expected to retry, is counted as `ok` and is not logged.

## Logs

Both lines use the logger `observe_kit.redis`.

| Message | Level | When |
|---------|-------|------|
| `redis command slow` | WARNING | A command took `slow_ms` or longer. |
| `redis command failed` | ERROR | A command raised. |

Extra fields: `redis_command` and `duration_ms`. `redis command failed` also has
`error`, the exception class name. With `key_prefix=True`, `key_prefix` is added when
there is one.

- Blocking commands (`BLPOP`, `BRPOP`, `BLMOVE`, `BRPOPLPUSH`, `BZPOPMIN`, `BZPOPMAX`,
  `BLMPOP`, `BZMPOP`, `WAIT`, `WAITAOF`, `XREAD`, `XREADGROUP`) are never reported slow, because
  waiting is their job. They are still counted and timed.
- `redis command failed` is an ERROR log, so with Sentry's default logging integration
  it also becomes a Sentry event, at most one per exception type every 10 seconds.
- Failure logs are rate limited to one per exception type every 10 seconds. If Redis
  goes down and every call fails, the metric counts every call, and the log shows one
  line per exception type per 10 seconds.

## What is never recorded

Keys, values, command arguments and exception messages are not written to any span,
metric, log line or Sentry event by this feature. Failures record the exception type
only. Two things are recorded from the command itself: the command name as described
under Spans (the first word of the first argument, so data an application passes as the
command name is recorded), and the opt-in key prefix.

Stack-frame variables and source-context lines in Sentry error events are outside this
feature: if you turn on `include_local_variables`, frame variables can hold keys and
values. See [PII handling](pii.md).

## Key prefix

With `init_redis(key_prefix=True)`, a command whose first argument is a key records
the part of the key before the first `:`, if it is a plain word (letters, digits,
`_`, `.` or `-`, starting with a letter, 32 characters at most). `session:abc123`
records `session`; a leading `:1:` (Django's cache version) is skipped. Anything else
records nothing. The prefix appears as `redis.key_prefix` on the span and as
`key_prefix` in the log extra. It is never added to metrics, and never for commands
such as `AUTH`, `HELLO`, `CONFIG` or `EVAL`. The prefix may contain digits, so a key
such as `user-8472:cart` records `user-8472`: do not start keys with personal data or
identifiers you would not want recorded.

## Sentry

Sentry's Redis integration puts key names in breadcrumbs and spans. Observe Kit's Sentry
scrubbing replaces them with `[Filtered]`: `SET session:abc [Filtered]` becomes
`SET [Filtered]`. Only the command name is kept. If `key_prefix=True` was set, the
plain-word prefix is kept too (`SET session:[Filtered]`), except on cache spans, which
never keep a prefix. This works without the
`redis` extra, as part of `scrub_event`. The scrubbing covers the places Sentry's Redis
integration writes to: breadcrumbs, spans and the trace context of an error event. A
future Sentry SDK that writes Redis data elsewhere would need a new test and rule.

## Not covered

- Per-client instrumentation that `init_redis()` cannot reach: clients are found by
  scanning the objects Python's garbage collector tracks, so a client frozen with
  `gc.freeze()` before `init_redis()` keeps its earlier `instrument_client()`
  instrumentation, which records exception messages, and `init_redis()` records
  nothing for it. A client instrumented after `init_redis()` through a reference to
  `instrument_client()` saved before it also keeps that instrumentation. When another
  library wrapped a client's method on top of `instrument_client()`, the OpenTelemetry
  layer is removed and the other wrapper kept; commands through that wrapper then get
  no span or metric from `init_redis()`.
- Pub/sub: commands sent through `client.pubsub()` (`SUBSCRIBE`, `PSUBSCRIBE` and the
  like) get no span, metric or log line.
- Server health: use [redis_exporter](https://github.com/oliver006/redis_exporter) for
  memory, evictions, replication and connected clients. This feature measures your
  application's calls, not the server.
