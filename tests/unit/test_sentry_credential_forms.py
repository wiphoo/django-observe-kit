"""Credential values written as ``name: value`` in what the real Sentry SDK captures.

Goes through ``init_sentry()`` and the SDK's logging integration with a capturing
transport. Kept apart from the other credential-form tests: a real SDK client left
behind by a test that runs before ``test_log_sanitization.py`` stalls that file.
"""

import pytest
import sentry_sdk

from .test_sentry_log_records import LOGGER, Sentry, sentry  # noqa: F401

SDK_TEXTS = [
    "password: s3cr3t",
    '{"token": "s3cr3t"}',
    "run --password s3cr3t",
    "Authorization: Bearer s3cr3t",
    "x-api-key: s3cr3t",
]


@pytest.mark.parametrize("text", SDK_TEXTS)
def test_sdk_log_message_event(sentry: Sentry, text: str) -> None:  # noqa: F811
    sentry.init()

    LOGGER.error("bad: %s", text)
    sentry_sdk.flush()

    assert sentry.transport.events
    assert "s3cr3t" not in sentry.payload
    assert "REDACTED" in sentry.payload


@pytest.mark.parametrize("text", SDK_TEXTS)
def test_sdk_exception_message(sentry: Sentry, text: str) -> None:  # noqa: F811
    sentry.init()

    try:
        raise ValueError(text)
    except ValueError as exc:
        sentry_sdk.capture_exception(exc)
    sentry_sdk.flush()

    assert sentry.transport.events
    assert "s3cr3t" not in sentry.payload
    assert "REDACTED" in sentry.payload


@pytest.mark.parametrize("text", SDK_TEXTS)
def test_sdk_breadcrumb_message(sentry: Sentry, text: str) -> None:  # noqa: F811
    sentry.init()

    sentry_sdk.add_breadcrumb(message=text)
    crumbs = sentry.crumbs()

    assert "s3cr3t" not in sentry.payload
    assert any("REDACTED" in str(crumb.get("message")) for crumb in crumbs)


@pytest.mark.parametrize("text", SDK_TEXTS)
def test_sdk_logging_breadcrumb(sentry: Sentry, text: str) -> None:  # noqa: F811
    sentry.init()

    LOGGER.info("seen %s", text)
    sentry.send()

    assert "s3cr3t" not in sentry.payload
