"""Field names that clash with ``LogRecord`` attributes are renamed, not rejected."""

import json
import logging
from typing import Any, Dict, Iterator, List

import pytest
from django.test import override_settings

from observe_kit.log_sanitize import LOG_RECORD_CORE_FIELDS
from observe_kit.logging import get_log_extra, log_request_complete
from observe_kit.logging.config import RequestFormatter
from observe_kit.pii_rules import PiiConfig, get_pii_config, set_pii_config


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(RequestFormatter())
        self.lines: List[Dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def logged() -> Iterator[Any]:
    original = get_pii_config()
    set_pii_config(PiiConfig())
    logger = logging.getLogger("tests.reserved_fields")
    handler = _Lines()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    def log(fields: Dict[str, Any]) -> Dict[str, Any]:
        log_request_complete(logger, **fields)
        return handler.lines[-1]

    try:
        yield log
    finally:
        logger.removeHandler(handler)
        set_pii_config(original)


@pytest.mark.parametrize("name", sorted(LOG_RECORD_CORE_FIELDS))
def test_clashing_name_is_logged_under_a_prefix(logged: Any, name: str) -> None:
    line = logged({name: "value"})
    assert line[f"field_{name}"] == "value"
    assert line["message"] == "request_complete"
    assert get_log_extra("e", **{name: 1}) == {"event": "e", f"field_{name}": 1}


def test_a_passed_field_is_never_overwritten(logged: Any) -> None:
    line = logged({"msg": "a", "field_msg": "b", "field_field_msg": "c"})
    assert line["field_field_field_msg"] == "a"
    assert line["field_msg"] == "b"
    assert line["field_field_msg"] == "c"


def test_renamed_fields_get_the_same_rules(logged: Any) -> None:
    with override_settings(OBSERVE_KIT={"EXTRA_MASK_FIELDS": ["name"]}):
        line = logged({"name": "Somchai", "msg": "a@example.com", "args": {"password": "zzq"}})
    assert line["field_name"] == "So***"
    assert line["field_msg"] == "a***@example.com"
    assert line["field_args"] == {"password": "[Filtered]"}
