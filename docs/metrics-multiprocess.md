# Multi-process servers (gunicorn, uWSGI)

By default each worker process keeps its own metrics in memory. With several workers,
every scrape of `/metrics` is answered by one worker only, so counters and histograms
jump up and down between scrapes and `rate()` is wrong. Multiprocess mode fixes this:
all workers write to files in a shared directory and `/metrics` sums them.

## Activation

Multiprocess mode is **disabled by default**. It is on if and only if the
`PROMETHEUS_MULTIPROC_DIR` environment variable is set to a non-empty value. There is no
`OBSERVE_KIT` setting for it.

- Set it in the process environment (container, systemd unit, shell), **not** in
  `settings.py`. `prometheus_client` chooses its storage when it is first imported, so the
  variable must exist before the application imports it.
- The directory must exist, be writable by every worker, and be empty when the server starts.
- If the variable was set after `prometheus_client` was imported (for example in
  `settings.py`, or another library imported it first), storage is still in memory. `/metrics`
  then raises `ImproperlyConfigured` instead of serving an empty page, and `manage.py check`
  reports the error `observe_kit.E002`.
- A missing or unwritable directory makes `/metrics` raise `ImproperlyConfigured`. `manage.py
  check` reports it only as the warning `observe_kit.W002`, so a build stage or pod init step
  that runs before the directory exists is not blocked.
- Do not export the variable empty. `prometheus_client` treats a variable that is set but
  empty as enabled and writes files, while this package treats it as disabled and serves the
  per-worker registry, which brings the wrong data back silently. `manage.py check` reports
  this as the error `observe_kit.E003` because it guarantees wrong data.
- `METRICS_AUTH` applies exactly as before.

## gunicorn

```bash
export PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus_multiproc
gunicorn -c gunicorn.conf.py myproject.wsgi
```

`gunicorn.conf.py` (without `--preload`, gunicorn runs `on_starting` in the master before the
app is imported and before any worker starts; the Kubernetes `emptyDir` below already gives
a clean start, so the cleanup is only needed on hosts where the directory persists across
restarts):

```python
import glob
import os

from prometheus_client import multiprocess


def on_starting(server):
    path = os.environ["PROMETHEUS_MULTIPROC_DIR"]
    os.makedirs(path, exist_ok=True)
    for stale in glob.glob(os.path.join(path, "*.db")):
        os.remove(stale)


def child_exit(server, worker):
    multiprocess.mark_process_dead(worker.pid)
```

In Kubernetes, mount an `emptyDir` volume at that path: it is per pod, writable, and wiped
on restart, which gives the clean start the directory needs.

**With `--preload`, do not clean up in `on_starting`.** gunicorn then imports the app in the
master first (checked with gunicorn 27.0.1: `app_import` ran before `on_starting`), so the
master has already opened its own metric files and the hook would delete them. Create and
empty the directory before gunicorn starts instead, for example in the container entrypoint:
`rm -rf "$PROMETHEUS_MULTIPROC_DIR" && mkdir -p "$PROMETHEUS_MULTIPROC_DIR" && exec gunicorn ...`.
Keep `child_exit` either way.

## Trade-offs

- Metrics are stored in memory-mapped files, and each scrape reads all of them, so scrapes
  are slower than in single-process mode.
- `process_*` and `python_gc_*` collectors are **absent** in multiprocess mode. They would
  describe only the worker that answered the scrape.
- The label cardinality cap (`METRICS_MAX_LABEL_CARDINALITY`) stays per process. The
  effective limit is N workers x the cap.
- Stale files from a previous run resurrect old series. Delete the directory contents at
  start (the snippet does). Changing histogram buckets (the `METRICS_DURATION_BUCKETS`,
  `METRICS_DB_TIME_BUCKETS` and `METRICS_DB_QUERIES_BUCKETS` settings, or upgrading to a
  release with different default buckets) also requires an empty directory, because old files
  keep the old `le` values. See [Metrics histogram buckets](configuration.md#metrics-histogram-buckets).
- `/metrics` is served from a fresh registry built per scrape, so collectors you registered on
  the default `prometheus_client.REGISTRY` (`REGISTRY.register(...)`) do not appear in
  multiprocess mode. Metrics created with the standard `Counter`/`Histogram`/`Gauge` classes
  are written to the shared files and do appear. A custom collector has no hook into the
  per-scrape registry (none is provided); make it aggregate across processes itself, or expose
  it on a separate endpoint.
- Counters and histograms keep the contribution of workers that exited, so they stay
  monotonic. Gauges must declare a `multiprocess_mode`: use `livesum` for in-progress
  values, which drops a dead worker once `mark_process_dead` runs. This library exports
  `http_requests_in_progress` this way. A worker killed without the gunicorn `child_exit`
  hook (see above) calling `mark_process_dead` leaves its last in-flight count in the sum.

## Startup warning

If `WEB_CONCURRENCY` is greater than 1 and `PROMETHEUS_MULTIPROC_DIR` is unset, `ready()`
logs one warning per process (logger `observe_kit.apps`). Set the variable, or filter that
logger. The check only reads `WEB_CONCURRENCY`, so it can miss workers configured elsewhere.
It is logged by every process that starts Django, including `manage.py` commands such as
`migrate` or `shell` when `WEB_CONCURRENCY` is exported in that environment; this cannot be
told apart reliably, so there is no switch for it. Silence it with
`logging.getLogger("observe_kit.apps").setLevel(logging.ERROR)` or a logging filter.

## Alternative: one process per server

Running `WEB_CONCURRENCY=1` (use threads for concurrency, or scale with replicas and let
Prometheus scrape each one) needs no multiprocess mode. The cost is less parallelism per
instance and, for a CPU-bound app, more replicas.
