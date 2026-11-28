"""Show an application object to Sentry no more openly than the SDK itself would.

The SDK walks only mappings and :data:`sentry_sdk.serializer.sequence_types` in
``extra``, and renders everything else with ``__sentry_repr__`` or ``repr()``;
``%`` formatting walks nothing. The console walk instead opens dataclasses and
calls ``str()``, which can show what a custom ``repr`` hides. Here:

- A value is opened only where its items would be shown anyway: the containers the
  SDK walks (``extra``), or ones whose ``repr`` prints their items (anywhere else).
- Anything else is shown as the SDK would show it, then scrubbed as text. The
  console walk still looks inside it: if a field or text rule would change anything
  there, the whole object is redacted, as text cannot be cleaned by key. So is an
  object holding an unevaluated QuerySet, which can't be checked without running it.
"""

from __future__ import annotations

import collections
import enum
from collections.abc import Mapping
from typing import Any, Callable, Dict, Tuple

from django.http import QueryDict
from django.http.request import HttpHeaders
from django.utils.datastructures import MultiValueDict
from sentry_sdk import serializer
from sentry_sdk.utils import safe_repr

from ..conf import BODY_REDACTED
from ..log_sanitize import _MAX_DEPTH, _SCALARS, _is_container, _plain, _plain_key, _Scrubber

# Below this nesting in ``extra``, only containers whose ``repr`` prints their items
# are opened: the SDK stops walking breadcrumb data there and sends ``repr()``.
_SDK_WALK_DEPTH = 3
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


class SentryScrubber(_Scrubber):
    """:class:`~observe_kit.log_sanitize._Scrubber` for what is sent to Sentry."""

    def arg(self, value: Any) -> Any:
        nodes = self.walk.nodes
        if super().arg(value) is value:  # no field rule applies: format the original
            return value
        self.walk.nodes = nodes
        return self._rules(self._show(value, in_extra=False))

    def structure(self, value: Any) -> Any:
        # A container as the whole message: the SDK sent ``str(value)``.
        return self.leaves(self._rules(self._show(value, in_extra=False, render=str)))

    def extras(self, extras: Dict[str, Any]) -> Any:
        shown = {name: self._show(value, in_extra=True) for name, value in extras.items()}
        return self.leaves(self._rules(shown))

    def _show(
        self, value: Any, in_extra: bool, depth: int = 0, render: Callable[[Any], Any] = safe_repr
    ) -> Any:
        cls = type(value)
        if cls in _AS_IS:
            return value
        sdk_walks = in_extra and depth < _SDK_WALK_DEPTH
        if in_extra:
            # Such as Django's, which names an unevaluated QuerySet without running it.
            hints = {"memo": serializer.Memo(), "remaining_depth": _SDK_WALK_DEPTH - depth}
            for processor in serializer.global_repr_processors:
                result = processor(value, hints)
                if result is not NotImplemented:
                    return result
            sentry_repr = getattr(cls, "__sentry_repr__", None)
            if callable(sentry_repr):
                return self._opaque(value, sentry_repr)
        if cls in (bytes, bytearray) or (sdk_walks and isinstance(value, (bytes, bytearray))):
            return bytes(value).decode("utf-8", "replace")
        if sdk_walks:
            # What the SDK sends by value, whatever the object's ``repr`` says.
            if isinstance(value, str):
                return str.__str__(value)
            if isinstance(value, int):
                return int.__int__(value)
            if isinstance(value, float):
                return float.__float__(value)
            walked = isinstance(value, (Mapping, *serializer.sequence_types))
        else:
            walked = _repr_shows_items(value)
        if not walked:
            return self._opaque(value, render)
        return self._open(value, in_extra, depth)

    def _open(self, value: Any, in_extra: bool, depth: int) -> Any:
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
                for key, item in value.items():
                    if not walk.spend():
                        result[BODY_REDACTED] = BODY_REDACTED
                        break
                    name, unknown = self._key(key, in_extra and depth < _SDK_WALK_DEPTH)
                    result[name] = (
                        BODY_REDACTED if unknown else self._show(item, in_extra, depth + 1)
                    )
                return result
            shown = []
            for item in value:
                if not walk.spend():
                    break
                shown.append(self._show(item, in_extra, depth + 1))
            # As in the console walk: a partly filtered pair list must not be sent.
            return BODY_REDACTED if walk.nodes < 0 else shown
        finally:
            walk.path.discard(identity)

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
        # ``__sentry_repr__`` may return anything; the rules apply to that too.
        return shown if type(shown) is str else _plain(shown, self.walk)
