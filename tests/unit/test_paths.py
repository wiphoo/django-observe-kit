"""Unit tests for the shared path-exclusion matcher."""

import signal
from contextlib import contextmanager
from typing import Any, Iterator

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory

from observe_kit.paths import (
    MAX_REGEX_PATH_LENGTH,
    compile_matcher,
    matcher_for_signal,
    validate_entries,
)
from tests.unit.conftest import make_observe_kit_settings


def test_exact_entry_matches_only_identical_path() -> None:
    m = compile_matcher(["/healthz"], setting="EXCLUDE_PATHS")
    assert m.matches("/healthz")
    for other in ("/healthz/", "/healthz2", "/x/healthz"):
        assert not m.matches(other)


def test_regex_entry_uses_fullmatch() -> None:
    m = compile_matcher(["re:/health(/.*)?"], setting="EXCLUDE_PATHS")
    assert m.matches("/health") and m.matches("/health/x")
    assert not m.matches("/healthcheck-admin")
    assert not compile_matcher(["re:/health"], setting="S").matches("/health/x")


def test_empty_matcher_is_falsy_and_never_matches() -> None:
    m = compile_matcher([], setting="S")
    assert not m
    assert not m.matches("/x")


def test_query_string_not_part_of_path() -> None:
    request = RequestFactory().get("/healthz?probe=1")
    assert compile_matcher(["/healthz"], setting="S").matches(request.path)


@pytest.mark.parametrize("bad", [None, 123, "", "   ", "healthz", "re:", "re:("])
def test_validate_entries_reports_bad_entries(bad: Any) -> None:
    errors = validate_entries([bad], setting="EXCLUDE_PATHS")
    assert len(errors) == 1
    assert "EXCLUDE_PATHS" in errors[0]
    assert repr(bad) in errors[0]


@pytest.mark.parametrize(
    ("raw", "decoded"), [("/a%3Fb", "/a?b"), ("/a%23b", "/a#b"), ("/a%20", "/a ")]
)
def test_exact_entry_matches_percent_decoded_path(raw: str, decoded: str) -> None:
    assert RequestFactory().get(raw).path == decoded
    assert compile_matcher([decoded], setting="S").matches(RequestFactory().get(raw).path)


def test_validate_entries_accepts_valid() -> None:
    assert validate_entries(["/a", "re:/b/.*"], setting="S") == []


def test_compile_matcher_raises_improperly_configured_on_invalid() -> None:
    with pytest.raises(ImproperlyConfigured, match="EXCLUDE_PATHS"):
        compile_matcher(["nope"], setting="EXCLUDE_PATHS")


def test_matcher_for_signal_adds_shared_and_per_signal() -> None:
    cfg = make_observe_kit_settings(exclude_paths=("/a",), exclude_paths_logging=("/b",))
    logging_m = matcher_for_signal(cfg, "logging")
    assert logging_m.matches("/a") and logging_m.matches("/b")
    tracing_m = matcher_for_signal(cfg, "tracing")
    assert tracing_m.matches("/a") and not tracing_m.matches("/b")
    assert not matcher_for_signal(make_observe_kit_settings(), "metrics")


@pytest.mark.parametrize(
    "ok",
    [
        "/a b",
        "/a%20b",
        "re:/a\\?x",
        "re:/healthz#?",
        "re:/a ",
        "/a{1,3}",
        "/healthz?x",
        "/a#",
        "/healthz ",
    ],
)
def test_legitimate_entries_still_accepted(ok: str) -> None:
    assert validate_entries([ok], setting="S") == []


def test_inner_space_entry_matches_decoded_path() -> None:
    assert compile_matcher(["/a b"], setting="S").matches("/a b")


@contextmanager
def _time_limit(seconds: float) -> Iterator[None]:
    """Raise TimeoutError after ``seconds`` so a regression fails instead of hanging CI."""

    def _raise(signum: int, frame: Any) -> None:
        raise TimeoutError(f"took longer than {seconds}s")

    old = signal.signal(signal.SIGALRM, _raise)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def test_regex_checked_at_the_limit_and_skipped_above_it() -> None:
    m = compile_matcher(["re:/a+"], setting="S")
    assert m.matches("/" + "a" * (MAX_REGEX_PATH_LENGTH - 1))  # length == limit
    assert not m.matches("/" + "a" * MAX_REGEX_PATH_LENGTH)  # length == limit + 1


def test_limit_counts_characters_not_bytes() -> None:
    m = compile_matcher(["re:.*"], setting="S")
    assert m.matches("\u00e9" * MAX_REGEX_PATH_LENGTH)
    assert not m.matches("\u00e9" * (MAX_REGEX_PATH_LENGTH + 1))


def test_exact_entry_still_matches_a_very_long_path() -> None:
    long_path = "/" + "a" * 5000
    assert compile_matcher([long_path], setting="S").matches(long_path)


@pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="needs SIGALRM")
def test_long_path_with_polynomial_regex_returns_quickly() -> None:
    # `.*.*.*x` is cubic: about 19 s on 4094 characters before the guard. The 5 s alarm only
    # turns a regression into a failure; it is not a performance threshold.
    m = compile_matcher(["re:.*.*.*x"], setting="S")
    with _time_limit(5.0):
        assert m.matches("a" * 4094) is False
