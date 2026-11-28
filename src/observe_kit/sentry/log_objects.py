"""Show an application object to Sentry no more openly than the SDK itself would.

The SDK walks only mappings and :data:`sentry_sdk.serializer.sequence_types` in
``extra``, and renders everything else with ``__sentry_repr__`` or ``repr()``;
``%`` formatting walks nothing. The console walk instead opens dataclasses and
calls ``str()``, which can show what a custom ``repr`` hides. Here:

- A value is opened only where its items would be shown anyway: the containers the
  SDK walks (``extra``), or ones whose ``repr`` prints their items (anywhere else).
- The SDK calls ``__sentry_repr__`` and its repr processors, and opens containers by
  type, only down to a nesting limit (one level less in breadcrumbs than in events);
  from there on it sends ``repr()``. It also sends only the first entries of each
  container. :class:`SentryScrubber` is told how many levels are left (none in
  ``%`` arguments and a message object), so that none of this is done where the SDK
  would not do it, and a dropped entry never lets a cut-off one move into view.
- Anything else is shown as the SDK would show it, then scrubbed as text. The
  console walk still looks inside it: if a field or text rule would change anything
  there, the whole object is redacted, as text cannot be cleaned by key. So is an
  object holding an unevaluated QuerySet, which can't be checked without running it.
- A value that raises while it is being shown (a repr processor, a property, an
  iterator) is redacted by itself; the rest of the record is kept.

All of this mirrors internals of ``sentry_sdk``. :func:`sdk_drift` names one that is
missing or changed type; :mod:`.logs` then withholds the log data. A change in how
the SDK *behaves* is only caught by the tests, against the installed version.
"""

from __future__ import annotations

import collections
import datetime
import enum
from collections.abc import Mapping
from itertools import islice
from typing import Any, Callable, Dict, List, Optional, Tuple

from django.db.models.query import QuerySet
from django.http import QueryDict
from django.http.request import HttpHeaders
from django.utils.datastructures import MultiValueDict
from django.utils.functional import Promise
from sentry_sdk import serializer
from sentry_sdk import utils as sentry_utils

from ..conf import BODY_REDACTED
from ..log_sanitize import (
    _MAX_DEPTH,
    _SCALARS,
    _is_container,
    _is_plain_json,
    _plain,
    _plain_key,
    _Scrubber,
    _Walk,
)
from ..pii_rules import PiiLevel

_AS_IS = frozenset((str, *_SCALARS))
_NAMEDTUPLE_REPR = collections.namedtuple("_Probe", "a").__repr__.__code__
_PRINTS_ITS_ITEMS = frozenset(
    (QueryDict, MultiValueDict, HttpHeaders, collections.OrderedDict, collections.defaultdict)
)


def _repr_shows_items(value: Any) -> bool:
    """True when ``repr(value)`` and ``str(value)`` print what iterating it yields."""
    cls: Any = type(value)
    if cls in _PRINTS_ITS_ITEMS:
        return True
    if cls.__str__ is not object.__str__:
        return False
    if isinstance(value, dict):
        return bool(
            cls.__repr__ is dict.__repr__
            and cls.items is dict.items
            and cls.__iter__ is dict.__iter__
        )
    for base in (list, tuple, set, frozenset):
        if isinstance(value, base) and cls.__iter__ is base.__iter__:
            if cls.__repr__ is base.__repr__:
                return True
            code = getattr(cls.__repr__, "__code__", None)
            return base is tuple and code is _NAMEDTUPLE_REPR
    return False


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def sdk_drift() -> Optional[str]:
    """The first ``sentry_sdk`` internal used here that is missing or changed, or ``None``."""
    checks: Tuple[Tuple[Any, str, Callable[[Any], bool]], ...] = (
        (serializer, "MAX_DATABAG_DEPTH", _positive_int),
        (serializer, "MAX_DATABAG_BREADTH", _positive_int),
        (serializer, "Memo", lambda memo: memo() is not None),
        (serializer, "global_repr_processors", lambda found: isinstance(found, list)),
        (
            serializer,
            "sequence_types",
            lambda found: isinstance(found, list) and all(isinstance(t, type) for t in found),
        ),
        (sentry_utils, "format_timestamp", callable),
    )
    for module, name, as_expected in checks:
        try:
            if as_expected(getattr(module, name)):
                continue
        except Exception:  # noqa: BLE001 - missing, or not usable as before
            pass
        return name
    return None


def _safe_repr(value: Any) -> str:
    """``repr(value)``, with the SDK's text for a broken one."""
    try:
        return repr(value)
    except Exception:  # noqa: BLE001
        return "<broken repr>"


def event_levels() -> int:
    """Levels the SDK still processes at a value in an event's ``extra``.

    Its depth budget starts at the ``extra`` dict itself.
    """
    return serializer.MAX_DATABAG_DEPTH - 1


def breadcrumb_levels() -> int:
    """The same for a value in breadcrumb ``data``: the budget starts at the breadcrumb."""
    return serializer.MAX_DATABAG_DEPTH - 2


def _printed(key: Any) -> Any:
    try:
        return str(key)
    except Exception:  # noqa: BLE001 - handled per entry by ``_key``
        return key


def _sdk_entries(mapping: "Mapping[Any, Any]") -> "List[Tuple[Any, Any]]":
    """The entries the SDK sends: the first few, and of keys that print alike the last."""
    breadth = serializer.MAX_DATABAG_BREADTH
    copied = dict(islice(mapping.items(), breadth + 1))
    return list({_printed(k): (k, v) for k, v in islice(copied.items(), breadth)}.values())


def _keep_pairs(originals: List[Any], shown: List[Any]) -> List[Any]:
    """Keep a list of pairs readable as one, or the other pairs lose the key rules.

    An entry that failed, or a sequence now shown as text, becomes a redacted pair.
    """
    if not any(isinstance(entry, list) and len(entry) == 2 for entry in shown):
        return shown
    result = []
    for original, entry in zip(originals, shown):
        if entry == BODY_REDACTED:
            entry = [BODY_REDACTED, BODY_REDACTED]
        elif isinstance(entry, str) and isinstance(original, (list, tuple)):
            entry = [entry, BODY_REDACTED]
        result.append(entry)
    return result


class SentryScrubber(_Scrubber):
    """:class:`~observe_kit.log_sanitize._Scrubber` for what is sent to Sentry.

    ``sdk_levels`` is how deep the SDK processes ``extra`` values where this goes:
    :func:`event_levels` or :func:`breadcrumb_levels`.
    """

    def __init__(
        self, level: PiiLevel, text_level: Optional[PiiLevel] = None, *, sdk_levels: int
    ) -> None:
        super().__init__(level, text_level)
        self.sdk_levels = sdk_levels

    def arg(self, value: Any) -> Any:
        nodes = self.walk.nodes
        if super().arg(value) is value:  # no field rule applies: format the original
            return value
        self.walk.nodes = nodes
        return self._rules(self._show(value, levels=0))

    def structure(self, value: Any) -> Any:
        # A container as the whole message: the SDK sent ``str(value)``.
        return self.leaves(self._rules(self._show(value, levels=0, render=str)))

    def extras(self, extras: Dict[str, Any]) -> Any:
        shown = {name: self._show(value, self.sdk_levels) for name, value in extras.items()}
        return self.leaves(self._rules(shown))

    def _show(self, value: Any, levels: int, render: Callable[[Any], Any] = _safe_repr) -> Any:
        """``value`` where the SDK still processes ``levels`` levels (0: ``repr`` only)."""
        try:
            return self._by_sdk_rules(value, levels, render)
        except Exception:  # noqa: BLE001 - lose this value, not the whole record
            return BODY_REDACTED

    def _by_sdk_rules(self, value: Any, levels: int, render: Callable[[Any], Any]) -> Any:
        cls = type(value)
        if cls in _AS_IS:
            return value
        if levels > 0:
            # Such as Django's, which names an unevaluated QuerySet without running it.
            hints = {"memo": serializer.Memo(), "remaining_depth": levels}
            for processor in serializer.global_repr_processors:
                result = processor(value, hints)
                if result is not NotImplemented:
                    return self._opaque(value, lambda _: result)
            # The SDK sends numbers as numbers, whatever hook they have.
            if isinstance(value, int):
                return int.__int__(value)
            if isinstance(value, float):
                return float.__float__(value)
            sentry_repr = getattr(cls, "__sentry_repr__", None)
            if callable(sentry_repr):
                return self._opaque(value, sentry_repr)
            if isinstance(value, datetime.datetime):  # a subclass: the SDK sends the time
                return self._opaque(value, sentry_utils.format_timestamp)
            # What the SDK sends by value, whatever the object's ``repr`` says.
            if isinstance(value, str):
                return str.__str__(value)
            if isinstance(value, (bytes, bytearray)):
                return bytes(value).decode("utf-8", "replace")
            walked = isinstance(value, (Mapping, *serializer.sequence_types))
        else:
            if cls in (bytes, bytearray):
                return bytes(value).decode("utf-8", "replace")
            if isinstance(value, QuerySet) and value._result_cache is None:
                return BODY_REDACTED  # its ``repr`` would run the query here, in the log call
            walked = _repr_shows_items(value)
        if not walked:
            return self._opaque(value, render)
        return self._open(value, levels)

    def _open(self, value: Any, levels: int) -> Any:
        walk = self.walk
        if id(value) in walk.path or len(walk.path) >= _MAX_DEPTH or walk.nodes < 0:
            return BODY_REDACTED
        identity = id(value)
        walk.path.add(identity)
        try:
            if isinstance(value, tuple) and hasattr(value, "_fields"):
                # Field names for the key rules, items as iterated: not ``_asdict()``.
                items = list(value)
                fields = type(value)._fields
                value = dict(zip(fields, items)) if len(fields) == len(items) else items
            if isinstance(value, Mapping):
                result: Dict[Any, Any] = {}
                for key, item in _sdk_entries(value) if levels > 0 else value.items():
                    if not walk.spend():
                        result[BODY_REDACTED] = BODY_REDACTED
                        break
                    name, unknown = self._key(key, levels > 0)
                    result[name] = BODY_REDACTED if unknown else self._show(item, levels - 1)
                return result
            originals, shown = [], []
            for item in islice(value, serializer.MAX_DATABAG_BREADTH if levels > 0 else None):
                if not walk.spend():
                    break
                originals.append(item)
                shown.append(self._show(item, levels - 1))
            if walk.nodes < 0:  # as in the console walk: no partly filtered pair list
                return BODY_REDACTED
            if len(shown) == 2:
                self._pair(originals[0], shown)
            return _keep_pairs(originals, shown)
        finally:
            walk.path.discard(identity)

    def _pair(self, first: Any, shown: List[Any]) -> None:
        """:meth:`_key` for a ``[name, value]`` pair, whose rules read the shown name.

        If the name cannot be told from what is shown, the value is redacted too.
        """
        if shown[0] != BODY_REDACTED:
            # Only name types: ``str()`` of another object could run a query.
            if type(first) is str or not isinstance(first, (str, bytes, enum.Enum, Promise)):
                return
            name = _plain(first, _Walk())
            if not isinstance(name, str):
                return
            if isinstance(shown[0], str) and name in shown[0]:
                shown[0] = name
                return
        # The name stays a string, or the list would no longer be read as pairs.
        shown[:] = [shown[0] if isinstance(shown[0], str) else BODY_REDACTED, BODY_REDACTED]

    def _key(self, key: Any, sdk_walks: bool) -> Tuple[Any, bool]:
        """``(name, unknown)``. The SDK shows ``str(key)``, ``repr`` inside formatted text.

        The key rules need the console's name for the key. If what is shown does not
        contain it, that name must not be sent, and the entry's value is redacted, as
        the rules cannot be applied under the shown one.
        """
        if key is None or type(key) in (str, int, float, bool):
            return key, False
        try:
            shown = str(key) if sdk_walks else repr(key)
        except Exception:  # noqa: BLE001 - a broken key must not lose the whole record
            return BODY_REDACTED, True
        name = _plain_key(key, self.walk)
        if name is not None and str(name) in shown:
            return name, False
        return shown, True

    def _opaque(self, value: Any, render: Callable[[Any], Any]) -> Any:
        """``render(value)``, unless the console walk finds something to redact inside."""
        if _is_container(value) or isinstance(value, enum.Enum):
            # At the full level: ``text_level`` leaves hashing to a later pass.
            probe = _Scrubber(self.opts.level)
            probe.walk.nodes = self.walk.nodes
            probe.walk.keep_lazy = True
            plain = _plain(value, probe.walk)
            cleaned = probe._rules(plain)
            self.walk.nodes = probe.walk.nodes
            if probe.walk.hidden or cleaned != plain or probe.leaves(cleaned) != cleaned:
                return BODY_REDACTED
        try:
            shown = render(value)
        except Exception:  # noqa: BLE001 - a broken ``__sentry_repr__``
            return BODY_REDACTED
        if isinstance(shown, str):
            return str.__str__(shown)
        # A hook may return anything, which the SDK sends as it is. Only JSON data can
        # be sent that way (the rules apply to it too); objects are not opened.
        return _plain(shown, self.walk) if _is_plain_json(shown) else BODY_REDACTED
