"""Pair test: the autouse fixture must undo a global PII config change.

The two tests rely on file order and run in the same xdist worker (one module, one worker).
"""

from observe_kit.pii_rules import PiiConfig, get_pii_config, set_pii_config


def test_a_changes_global_pii_config() -> None:
    set_pii_config(PiiConfig({"sentry": "NONE", "logs": "NONE", "otel": "NONE"}))


def test_b_sees_the_default_again() -> None:
    assert get_pii_config().get_level("sentry") != "NONE"
