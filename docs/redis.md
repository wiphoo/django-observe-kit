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

Call `init_redis()` once, after `init_tracing()` (the global tracer provider is looked
up at that moment). In `wsgi.py`:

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
up earlier with `RedisInstrumentor().instrument()`.

## Spans

Each command gets a span named after the command, for example `SET`. A failed command
has an error status and an `error.type` with the exception class name, for example
`ConnectionError`. Your code receives the exception unchanged. Arguments, search
queries and the exception message are not recorded on the span.

## Metrics

Both appear on `/metrics`.

| Metric | Labels |
|--------|--------|
| `redis_commands_total` | `command`, `status` (`ok` or `error`) |
| `redis_command_duration_seconds` | `command` |

`command` is the Redis command name in upper case, or `PIPELINE` for a pipeline
(counted once, not once per queued command). A name that is not a plain command name
is labelled `_OTHER`, and the number of distinct command labels is bounded.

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
  `BLMPOP`, `BZMPOP`, `WAIT`, `XREAD`, `XREADGROUP`) are never reported slow, because
  waiting is their job. They are still counted and timed.
- Failure logs are rate limited to one per exception type every 10 seconds. If Redis
  goes down and every call fails, the metric counts every call, and the log shows one
  line per exception type per 10 seconds.

## What is never recorded

Keys, values, command arguments and exception messages are not written to any span,
metric, log line or Sentry event by this feature. Failures record the exception type
only. The one exception is the opt-in key prefix.

## Key prefix

With `init_redis(key_prefix=True)`, a command whose first argument is a key records
the part of the key before the first `:`, if it is a plain word (letters, digits,
`_`, `.` or `-`, starting with a letter, 32 characters at most). `session:abc123`
records `session`; a leading `:1:` (Django's cache version) is skipped. Anything else
records nothing. The prefix appears as `redis.key_prefix` on the span and as
`key_prefix` in the log extra. It is never added to metrics, and never for commands
such as `AUTH`, `HELLO`, `CONFIG` or `EVAL`. Do not start keys with personal data.

## Sentry

Sentry's Redis integration puts key names in breadcrumbs and spans. Observe Kit's Sentry
scrubbing replaces them with `[Filtered]`: `SET session:abc [Filtered]` becomes
`SET [Filtered]`. Only the command name is kept. If `key_prefix=True` was set, the
plain-word prefix is kept too (`SET session:[Filtered]`). This works without the
`redis` extra, as part of `scrub_event`.

## Not covered

- Server health: use [redis_exporter](https://github.com/oliver006/redis_exporter) for
  memory, evictions, replication and connected clients. This feature measures your
  application's calls, not the server.
