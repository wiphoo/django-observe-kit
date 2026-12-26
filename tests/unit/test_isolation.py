"""Each test here mutates a process global and relies on the autouse fixtures to undo it.

The module-scoped ``_after_module`` fixture records the baseline when the module starts and
checks it again when the module ends, after every function-scoped fixture has torn down. No
test depends on a neighbour, so it holds under any xdist distribution (each worker runs its own
setup and teardown) and fails if an autouse restore fixture stops working.
"""

from collections.abc import Iterator

import pytest
import sentry_sdk

import observe_kit.pii_rules as pii_rules
from observe_kit.context import get_request_context, reset_request_context
from observe_kit.pii_rules import PiiConfig, get_pii_config, set_pii_config


@pytest.fixture(scope="module", autouse=True)
def _after_module() -> Iterator[None]:
    before = pii_rules._global_pii_config
    levels = dict(before._levels) if before is not None else None
    reset_request_context()
    active = sentry_sdk.get_client().is_active()
    yield
    assert pii_rules._global_pii_config is before, "global PII config object was not restored"
    after = pii_rules._global_pii_config
    assert (dict(after._levels) if after is not None else None) == levels, "PII levels leaked"
    assert get_request_context().route is None, "request context route leaked"
    assert sentry_sdk.get_client().is_active() == active, "global Sentry client leaked"


def test_replacing_the_global_pii_config_is_undone() -> None:
    set_pii_config(PiiConfig({"sentry": "NONE", "logs": "NONE", "otel": "NONE"}))


def test_in_place_mutation_of_the_pii_config_is_undone() -> None:
    # ``configure_logging(pii_level=...)`` edits the existing config object like this. It is not
    # called here: it also rebuilds the root logging config, which other tests would then see.
    get_pii_config().set_level("logs", "NONE")
    assert get_pii_config().get_level("logs").value == "NONE"


def test_a_leftover_request_route_is_undone() -> None:
    get_request_context().route = "leaked-route"


def test_a_global_sentry_client_is_detached() -> None:
    sentry_sdk.init(dsn="https://k@sentry.invalid/1")
    assert sentry_sdk.get_client().is_active()
