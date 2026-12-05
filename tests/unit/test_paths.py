"""Unit tests for the shared path-exclusion matcher."""

from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory

from observe_kit.paths import compile_matcher, matcher_for_signal, validate_entries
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
