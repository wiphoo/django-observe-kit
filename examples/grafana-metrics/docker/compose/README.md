# Local Grafana Metrics Stack

This stack provisions Prometheus and Grafana for the metrics example.

## Services

- `prometheus`: scrapes the host-run Django app at `/metrics`
- `grafana`: preconfigured with the Prometheus datasource and a starter dashboard

## Start

```bash
cp docker/compose/.env.example docker/compose/.env
docker compose -f docker/compose/integration.yml --env-file docker/compose/.env up -d
```

## Run The Django App

```bash
uv run python src/manage.py migrate
# Docker Desktop (macOS, Windows):
uv run python src/manage.py runserver 127.0.0.1:8000
# Linux with Docker Engine, instead of the line above (see the note below):
# uv run python src/manage.py runserver 172.17.0.1:8000
```

> On Linux, the Prometheus container cannot reach the host's `127.0.0.1`. Bind to the
> Docker bridge address (usually `172.17.0.1`) and use it in place of `127.0.0.1` and
> `localhost` in the app URLs on port 8000. If your bridge differs, find it with
> `docker network inspect bridge` and add it to `ALLOWED_HOSTS`.

## Verify

1. Send traffic to the app.
2. Open Prometheus at `http://localhost:9090/targets` and confirm the Django target is `UP`.
3. Open Grafana at `http://localhost:3000` and load the `Observe Kit Metrics Overview` dashboard.

## Stop

```bash
docker compose -f docker/compose/integration.yml --env-file docker/compose/.env down
```
