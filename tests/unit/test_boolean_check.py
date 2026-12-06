"""System check ``observe_kit.E007`` for unrecognised boolean settings."""

from django.test import override_settings

from observe_kit.checks import check_boolean_settings, check_exclude_paths, check_metrics_auth


def test_invalid_boolean_reported_as_e007() -> None:
    with override_settings(OBSERVE_KIT={"TENANT_HEADER_TRUSTED": "ture"}):
        msgs = check_boolean_settings(None)
    assert [m.id for m in msgs] == ["observe_kit.E007"]
    assert "TENANT_HEADER_TRUSTED" in msgs[0].msg


def test_invalid_boolean_is_not_reported_as_other_ids() -> None:
    with override_settings(OBSERVE_KIT={"TENANT_HEADER_TRUSTED": "ture"}):
        assert check_metrics_auth(None) == []
        assert check_exclude_paths(None) == []


def test_metrics_auth_error_stays_e001_and_is_not_e007() -> None:
    with override_settings(OBSERVE_KIT={"METRICS_AUTH": "bogus"}):
        assert [m.id for m in check_metrics_auth(None)] == ["observe_kit.E001"]
        assert check_boolean_settings(None) == []


def test_valid_and_default_are_silent() -> None:
    with override_settings(OBSERVE_KIT={"METRICS_IN_PROGRESS": "off", "TENANT_HEADER_TRUSTED": ""}):
        assert check_boolean_settings(None) == []
    with override_settings(OBSERVE_KIT={}):
        assert check_boolean_settings(None) == []


def test_span_include_query_reported_as_e007() -> None:
    with override_settings(OBSERVE_KIT={"SPAN_INCLUDE_QUERY": "ture"}):
        (error,) = check_boolean_settings(None)
    assert error.id == "observe_kit.E007"
    assert "SPAN_INCLUDE_QUERY" in error.msg


def test_tenant_from_host_reported_as_e007() -> None:
    with override_settings(OBSERVE_KIT={"TENANT_FROM_HOST": "ture"}):
        (error,) = check_boolean_settings(None)
    assert error.id == "observe_kit.E007"
    assert "TENANT_FROM_HOST" in error.msg
