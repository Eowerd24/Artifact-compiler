"""`lib list` and `lib search`: pure filtering over `soloctl.index/1`
entries (COMPILER_PLAN §4, "lib list|show|search").

The edge (`soloctl/browse.py`) builds the index document in memory, from
the same inputs `soloctl reindex` uses, and this module picks entries out
of it. It never reads `library/index.json`: a stale file would answer for
a library that has since changed, which is the half-fresh index the index
spec warns about. Nothing here reads a file or writes one.

Search is metadata only, the fields the index holds (COMPILER_PLAN §6
rules out full-text search: grep the tree for that). Each term must match,
as a case-insensitive substring, at least one field of the entry; all
terms must match. Results keep the index order (by ref), so the output is
deterministic. There is no ranking.

Contract-free: stdlib plus soloctl's library modules.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..errors import InvalidFilterError, InvalidNameError
from .index import INDEX_LANGUAGES, STATES
from .paths import ARTIFACT_KINDS
from .refs import validate_name

__all__ = ["STATE_FILTERS", "LANGUAGE_FILTERS", "Filters", "check_filters",
           "check_terms", "matches", "select"]

# `approved` is shorthand for either approved label.
STATE_FILTERS: tuple[str, ...] = (*STATES, "approved")
LANGUAGE_FILTERS: tuple[str, ...] = tuple(sorted(set(INDEX_LANGUAGES.values())))


@dataclass(frozen=True)
class Filters:
    kind: str | None = None
    language: str | None = None
    state: str | None = None
    tag: str | None = None
    collection: str | None = None
    risk: str | None = None


def _one_of(what: str, value: str | None, allowed: Sequence[str]) -> None:
    if value is not None and value not in allowed:
        raise InvalidFilterError(
            f"unknown {what} {value!r}: use one of {', '.join(allowed)}")


def check_filters(filters: Filters) -> Filters:
    """Refuse a filter that could never match; return it unchanged."""
    _one_of("kind", filters.kind, ARTIFACT_KINDS)
    _one_of("language", filters.language, LANGUAGE_FILTERS)
    _one_of("state", filters.state, STATE_FILTERS)
    for what, value in (("tag", filters.tag), ("collection", filters.collection)):
        if value is not None:
            try:
                validate_name(what, value)
            except InvalidNameError as exc:
                raise InvalidFilterError(str(exc)) from exc
    if filters.risk is not None and not filters.risk.strip():
        raise InvalidFilterError("empty --risk value: name a risk flag, e.g. sudo")
    return filters


def check_terms(terms: Iterable[str]) -> tuple[str, ...]:
    """Search terms, case-folded. An empty or blank term is refused: it
    would match everything and hide a quoting mistake."""
    out = []
    for term in terms:
        if not term.strip():
            raise InvalidFilterError("empty search term: give at least one word")
        out.append(term.strip().casefold())
    if not out:
        raise InvalidFilterError("no search terms given: give at least one word")
    return tuple(out)


def _state_matches(state: str, wanted: str) -> bool:
    if wanted == "approved":
        return state.startswith("approved-")
    return state == wanted


def _fields(entry: Mapping[str, Any]) -> list[str]:
    values = [entry["ref"], entry["kind"], entry["language"], entry["state"],
              entry["description"] or ""]
    for key in ("tags", "collections", "risk_flags"):
        values.extend(entry[key])
    return [v.casefold() for v in values]


def matches(entry: Mapping[str, Any], filters: Filters,
            terms: Sequence[str] = ()) -> bool:
    """True when an index entry passes every filter and every (case-folded)
    search term matches one of its fields."""
    f = filters
    if f.kind is not None and entry["kind"] != f.kind:
        return False
    if f.language is not None and entry["language"] != f.language:
        return False
    if f.state is not None and not _state_matches(entry["state"], f.state):
        return False
    if f.tag is not None and f.tag not in entry["tags"]:
        return False
    if f.collection is not None and f.collection not in entry["collections"]:
        return False
    if f.risk is not None and f.risk not in entry["risk_flags"]:
        return False
    fields = _fields(entry)
    return all(any(t in v for v in fields) for t in terms)


def select(document: Mapping[str, Any], filters: Filters,
           terms: Sequence[str] = ()) -> list[dict[str, Any]]:
    """The entries of an index document that match, in index order.
    `terms` must already be case-folded (`check_terms`)."""
    return [dict(e) for e in document["artifacts"] if matches(e, filters, terms)]
