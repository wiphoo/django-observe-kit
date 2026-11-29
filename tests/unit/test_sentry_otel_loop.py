"""A failing collector must not keep an idle process sending Sentry events.

The exporter's error became a Sentry event, sending it made ``urllib3`` log DEBUG
lines on Sentry's thread, and exporting those failed again, forever.

Run in a subprocess against a real local Sentry endpoint and a real failing
collector. ``force_flush()`` drives every export, so nothing depends on timing.
"""

from __future__ import annotations

import gzip
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

_ROUNDS = 5

_APP = """
import logging, sys
import sentry_sdk
from opentelemetry._logs import get_logger_provider

endpoint, dsn, rounds, scrubbing = sys.argv[1:]
if scrubbing == "fails":
    from observe_kit.sentry import config

    def broken(*args, **kwargs):
        raise RuntimeError("scrubbing failed")

    config.scrub_event = broken
logging.basicConfig(level="DEBUG", format="%(threadName)s %(name)s %(message)s")

from observe_kit import init_tracing
from observe_kit.sentry.config import init_sentry

init_sentry(dsn=dsn, environment="test")
init_tracing(service_name="loop-test", endpoint=endpoint)
logging.getLogger("app").error("application-error")
for _ in range(int(rounds)):
    get_logger_provider().force_flush()
    sentry_sdk.flush(10)
"""


def _serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def read_body(self) -> bytes:
        return self.rfile.read(int(self.headers["Content-Length"]))

    def reply(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def sentry_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    events: list[dict[str, Any]] = []

    class Handler(_Quiet):
        def do_POST(self) -> None:
            body = self.read_body()
            encoding = self.headers.get("Content-Encoding")
            if encoding == "gzip":
                body = gzip.decompress(body)
            elif encoding == "br":
                import brotli

                body = brotli.decompress(body)
            lines = body.split(b"\n")
            # Envelope: a header line, then (item header, payload) line pairs.
            for header, payload in zip(lines[1::2], lines[2::2]):
                if json.loads(header).get("type") == "event":
                    events.append(json.loads(payload))
            self.reply(200)

    for port in _serve(Handler):
        yield f"http://public@127.0.0.1:{port}/1", events


@pytest.fixture(params=["503", "refused"])
def failing_collector(request: pytest.FixtureRequest) -> Iterator[str]:
    if request.param == "refused":
        with socket.socket() as bound:  # bound but not listening: connections are refused
            bound.bind(("127.0.0.1", 0))
            yield f"http://127.0.0.1:{bound.getsockname()[1]}"
        return

    class Handler(_Quiet):
        def do_POST(self) -> None:
            self.read_body()
            self.reply(503)

    for port in _serve(Handler):
        yield f"http://127.0.0.1:{port}"


@pytest.mark.parametrize("scrubbing", ["works", "fails"])
def test_failing_collector_does_not_keep_sending_sentry_events(
    failing_collector: str, sentry_server: tuple[str, list[dict[str, Any]]], scrubbing: str
) -> None:
    dsn, events = sentry_server
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "DJANGO_", "SENTRY_"))}
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"
    env["OTEL_EXPORTER_OTLP_TIMEOUT"] = "1"
    env["OTEL_BLRP_SCHEDULE_DELAY"] = env["OTEL_BSP_SCHEDULE_DELAY"] = "600000"
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)

    result = subprocess.run(
        [sys.executable, "-c", _APP, failing_collector, dsn, str(_ROUNDS), scrubbing],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert result.returncode == 0, result.stderr
    # Other handlers still receive what Sentry's thread logs while sending.
    assert "sentry-sdk.BackgroundWorker urllib3.connectionpool" in result.stderr
    if scrubbing == "fails":
        # Both events become placeholders. The warning about it is logged on the
        # thread that captured the event, not on the skipped sender thread.
        assert [e["fingerprint"] for e in events] == [["observe_kit.sanitize_failure"]] * 2
        assert "MainThread observe_kit.sentry.config.failures" in result.stderr
        assert "sentry-sdk.BackgroundWorker observe_kit" not in result.stderr
        return
    loggers = [event.get("logger", "") for event in events]
    # The application's error and the genuine export failure still reach Sentry, once.
    assert loggers.count("app") == 1, loggers
    assert len([n for n in loggers if n.startswith("opentelemetry")]) == 1, loggers
    assert len(loggers) == 2, loggers
