"""Header fields of a compiled artifact, read without the records (WP5c).

The manifest and the search index need three header fields from an
artifact's text: `compiled:` (the generation stamp tags and collections are
keyed on), `description:` and `risk-flags:`. Scripts carry them in a `#`
(or SQL `--`) comment header after an optional shebang; `.md` artifacts
carry them in YAML front matter whose values are JSON (see
`emitters.base.yaml_front_matter`). Only the header is read: the same
field in the body never counts.

Contract-free (stdlib plus soloctl's emitter constants), like refs.py.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ..emitters.base import PLACEHOLDER

__all__ = ["HeaderFields", "parse_header", "header_items"]

_HEADER_SCAN_LINES = 40
_COMMENT_RX = re.compile(r"^(?:#|--) (?P<key>[a-z][a-z-]*):[ \t]*(?P<value>.*?)[ \t]*$")
_FRONT_RX = re.compile(r"^(?P<key>[a-z][a-z-]*):[ \t]*(?P<value>.*?)[ \t]*$")


@dataclass(frozen=True)
class HeaderFields:
    compiled: str | None          # None: no `compiled:` line (not a soloctl artifact)
    description: str | None       # None: absent, empty or the placeholder
    risk_flags: tuple[str, ...]   # in header order; () for `none` / `[]`


def _script_fields(lines: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    start = 1 if lines and lines[0].startswith("#!") else 0
    for line in lines[start:]:
        m = _COMMENT_RX.match(line)
        if not m:
            break
        fields.setdefault(m.group("key"), m.group("value"))
    return fields


def _front_matter_fields(lines: list[str]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for line in lines[1:]:
        if line in ("---", "..."):
            return fields
        m = _FRONT_RX.match(line)
        if not m:
            continue
        try:
            value: object = json.loads(m.group("value"))
        except ValueError:
            value = m.group("value")
        fields.setdefault(m.group("key"), value)
    return {}          # never closed: not front matter


def _description(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    flat = " ".join(value.split())
    return None if not flat or flat == PLACEHOLDER else flat


def parse_header(text: str) -> HeaderFields:
    """The header fields of an artifact's text (draft, projection or
    revision content: they differ only in the `review:` line)."""
    lines = text.split("\n")[:_HEADER_SCAN_LINES]
    if lines and lines[0] == "---":
        front = _front_matter_fields(lines)
        compiled = front.get("compiled")
        raw_flags = front.get("risk-flags")
        flags = (tuple(f for f in raw_flags if isinstance(f, str) and f)
                 if isinstance(raw_flags, list) else ())
        return HeaderFields(
            compiled=compiled if isinstance(compiled, str) and compiled else None,
            description=_description(front.get("description")),
            risk_flags=flags)
    fields = _script_fields(lines)
    raw = fields.get("risk-flags", "")
    flags = tuple(f.strip() for f in raw.split(",") if f.strip()) if raw != "none" else ()
    return HeaderFields(
        compiled=fields.get("compiled") or None,
        description=_description(fields.get("description")),
        risk_flags=flags)


def _display(value: object) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "none"
    return value if isinstance(value, str) else json.dumps(value)


def header_items(text: str) -> tuple[tuple[str, str], ...]:
    """Every header field as (key, display text), in header order, for
    `lib show`. Front-matter values are decoded (a list becomes
    "a, b", or "none" when empty); a key that appears twice keeps its
    first value, as in `parse_header`."""
    lines = text.split("\n")[:_HEADER_SCAN_LINES]
    if lines and lines[0] == "---":
        return tuple((k, _display(v)) for k, v in _front_matter_fields(lines).items())
    return tuple(_script_fields(lines).items())
