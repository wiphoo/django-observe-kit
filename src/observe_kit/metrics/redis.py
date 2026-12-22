"""Redis command metrics. Labels carry the command name only, never keys or arguments."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

from observe_kit.metrics.prometheus import _BoundedLabelSet

REDIS_COMMANDS_TOTAL = Counter(
    "redis_commands_total", "Redis commands by command and status", ["command", "status"]
)
REDIS_COMMAND_DURATION = Histogram(
    "redis_command_duration_seconds",
    "Redis command duration in seconds",
    ["command"],
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
_COMMANDS = _BoundedLabelSet(200)


def observe_redis(command: str, status: str, seconds: float) -> None:
    command = _COMMANDS.admit(command)
    REDIS_COMMANDS_TOTAL.labels(command=command, status=status).inc()
    REDIS_COMMAND_DURATION.labels(command=command).observe(seconds)
