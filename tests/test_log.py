"""`soloctl log`: the read-only v1 ledger view (docs/soloctl-log.md)."""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from soloctl import cli
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.errors import InvalidFilterError, LedgerReadError, LibraryError
from soloctl.ledger_log import (
    LogFilters, check_filters, entry_matches, entry_refs, parse_bound, read_log,
)
from soloctl.ledger_v1 import LedgerWriter
from soloctl.library.paths import LibraryPaths
from soloctl.library.repository import init_library
from soloctl import services

ACTOR = "act_01JZ0000000000000000000000"
POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
SH = "scripts/disk-audit.sh"


@pytest.fixture
def cfg(tmp_path) -> SoloctlConfig:
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=ACTOR)
    init_library(config)
    return config


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


_seq = iter(range(10**6))


def entry(ts: str, action: str = "lib.tag.add", target: str = f"artifact:{SH}",
          status: str = "ok", **kw) -> dict:
    n = next(_seq)
    return LedgerWriter(Path("/nonexistent"), []).build(
        entry_id=f"01JZ{n:022d}", ts=ts, actor=f"human:{ACTOR}", action=action,
        target=target, status=status, **kw)


def write(cfg: SoloctlConfig, month: str, *entries: dict | str) -> Path:
    folder = lib(cfg).ledger_dir
    folder.mkdir(exist_ok=True)
    path = folder / f"{month}.jsonl"
    with path.open("a", encoding="utf-8") as f:
        for e in entries:
            f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")
    return path


def actions(result) -> list[str]:
    return [e.entry["action"] for e in result.entries]


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------
def test_no_ledger_yet_is_an_empty_log(cfg):
    result = read_log(cfg)
    assert result.entries == () and result.matched == 0


def test_uninitialized_library_is_refused(tmp_path):
    with pytest.raises(LibraryError):
        read_log(SoloctlConfig(library_root=tmp_path / "nowhere"))


def test_files_in_name_order_lines_in_append_order_never_resorted(cfg):
    write(cfg, "2026-11", entry("2026-11-30T10:00:00.000+01:00", "a.second"),
          entry("2026-11-01T10:00:00.000+01:00", "a.third"))   # out of ts order: kept
    write(cfg, "2026-10", entry("2026-10-31T10:00:00.000+01:00", "a.first"))
    (lib(cfg).ledger_dir / "notes.txt").write_text("not a ledger file\n")
    (lib(cfg).ledger_dir / "2026-12.jsonl.tmp").write_text("garbage\n")
    result = read_log(cfg)
    assert actions(result) == ["a.first", "a.second", "a.third"]
    assert [(e.file, e.line) for e in result.entries] == [
        ("2026-10.jsonl", 1), ("2026-11.jsonl", 1), ("2026-11.jsonl", 2)]


@pytest.mark.parametrize("line,why", [
    ('{"v": 1, "id": "x"', "not JSON"),
    ("[1, 2]", "not a JSON object"),
    ("", "not JSON"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "v": 2}), "v is 2"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "action": ""}), "`action`"),
    (json.dumps({k: v for k, v in entry("2026-11-30T10:00:00.000+01:00").items()
                 if k != "target"}), "`target`"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "status": "great"}),
     "unknown status"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "ts": "yesterday"}), "`ts`"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "ts": "2026-11-30T10:00:00"}),
     "no UTC offset"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "artifacts": "x"}),
     "`artifacts`"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "exit": "7"}), "`exit`"),
    (json.dumps({**entry("2026-11-30T10:00:00.000+01:00"), "exit": True}), "`exit`"),
])
def test_a_bad_line_is_refused_with_file_and_line(cfg, line, why):
    path = write(cfg, "2026-11", entry("2026-11-30T09:00:00.000+01:00"), line)
    with pytest.raises(LedgerReadError, match=why) as exc:
        read_log(cfg)
    assert f"{path}:2:" in str(exc.value)


def test_a_torn_last_line_is_refused_not_skipped(cfg):
    path = write(cfg, "2026-11", entry("2026-11-30T09:00:00.000+01:00"))
    with path.open("a") as f:
        f.write('{"v":1,"id":"01J')               # no newline: an interrupted write
    with pytest.raises(LedgerReadError, match=":2:"):
        read_log(cfg)


def test_the_writers_fallback_entry_reads(cfg):
    raw = LedgerWriter.fallback("01JZ" + "0" * 22, "2026-11-30T10:00:00.000+01:00",
                                "lib.compile", "library", reason="entry_too_large")
    write(cfg, "2026-11", raw.decode().rstrip("\n"))
    (e,) = read_log(cfg).entries
    assert (e.entry["action"], e.entry["status"]) == ("ledger.error", "error")


# --------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------
def test_action_matches_exactly_or_as_a_dotted_prefix():
    e = entry("2026-11-30T10:00:00.000+01:00", "lib.tag.add")
    for good in ("lib.tag.add", "lib.tag", "lib"):
        assert entry_matches(e, LogFilters(action=good))
    for bad in ("lib.ta", "lib.tag.ad", "lib.tag.add.x", "tag"):
        assert not entry_matches(e, LogFilters(action=bad))


def test_status_and_target_filters():
    e = entry("2026-11-30T10:00:00.000+01:00", target="collection:kit", status="denied")
    assert entry_matches(e, LogFilters(status="denied", target="collection:kit"))
    assert not entry_matches(e, LogFilters(status="ok"))
    assert not entry_matches(e, LogFilters(target="collection:ki"))


def test_entry_refs_reads_the_target_and_the_artifacts_list():
    e = entry("2026-11-30T10:00:00.000+01:00", "lib.compile", "transcript:/x/chat.md",
              artifacts=["artifacts/drafts/scripts/a.sh", "artifacts/approved/scripts/b.py",
                         "scripts/c.sql", "verification/scripts/c.sql.json", "junk"])
    assert entry_refs(e) == {"scripts/a.sh", "scripts/b.py", "scripts/c.sql"}
    t = entry("2026-11-30T10:00:00.000+01:00", target=f"artifact:{SH}")
    assert entry_refs(t) == {SH}
    assert entry_matches(e, LogFilters(artifact="scripts/b.py"))
    assert not entry_matches(e, LogFilters(artifact=SH))


@pytest.mark.parametrize("since,until,expected", [
    (date(2026, 11, 30), None, ["b", "c"]),
    (None, date(2026, 11, 30), ["a", "b"]),
    (date(2026, 11, 30), date(2026, 11, 30), ["b"]),
    # 2026-11-30T23:30+01:00 is 22:30Z: an aware bound compares instants.
    (datetime(2026, 11, 30, 22, 30, tzinfo=timezone.utc), None, ["b", "c"]),
    (datetime(2026, 11, 30, 22, 31, tzinfo=timezone.utc), None, ["c"]),
    (None, datetime(2026, 11, 30, 22, 30, tzinfo=timezone.utc), ["a", "b"]),
])
def test_date_bounds_are_inclusive(cfg, since, until, expected):
    write(cfg, "2026-11", entry("2026-11-29T12:00:00.000+01:00", "a"),
          entry("2026-11-30T23:30:00.000+01:00", "b"))
    write(cfg, "2026-12", entry("2026-12-01T00:10:00.000+01:00", "c"))
    assert actions(read_log(cfg, LogFilters(since=since, until=until))) == expected


def test_a_date_bound_uses_the_entrys_own_local_date(cfg):
    # 23:30+01:00 on the 30th is already the 1st in UTC; the date filter
    # follows the date the entry carries, as the text output shows it.
    write(cfg, "2026-11", entry("2026-11-30T23:30:00.000+01:00", "b"))
    assert actions(read_log(cfg, LogFilters(since=date(2026, 11, 30),
                                            until=date(2026, 11, 30)))) == ["b"]


def test_parse_bound():
    assert parse_bound("since", "2026-11-30") == date(2026, 11, 30)
    assert parse_bound("since", "2026-11-30T10:00:00Z") == datetime(
        2026, 11, 30, 10, tzinfo=timezone.utc)
    for bad in ("2026-13-01", "yesterday", "2026-11-30T10:00:00", ""):
        with pytest.raises(InvalidFilterError):
            parse_bound("since", bad)


@pytest.mark.parametrize("filters", [
    LogFilters(status="okay"), LogFilters(action=" "), LogFilters(target=""),
    LogFilters(artifact="disk-audit.sh"),
    LogFilters(since=date(2026, 12, 1), until=date(2026, 11, 30)),
])
def test_filters_that_can_never_match_are_refused(filters):
    with pytest.raises(InvalidFilterError):
        check_filters(filters)


def test_limit_keeps_the_most_recent_and_reports_the_match_count(cfg):
    write(cfg, "2026-11", *(entry(f"2026-11-{d:02d}T10:00:00.000+01:00", f"a{d}")
                            for d in range(1, 6)))
    result = read_log(cfg, limit=2)
    assert actions(result) == ["a4", "a5"] and result.matched == 5
    assert len(read_log(cfg, limit=0).entries) == 5
    assert len(read_log(cfg, limit=None).entries) == 5
    with pytest.raises(InvalidFilterError):
        read_log(cfg, limit=-1)


def test_artifact_arg_accepts_a_library_path_and_need_not_exist(cfg):
    write(cfg, "2026-11", entry("2026-11-30T10:00:00.000+01:00",
                                target="artifact:scripts/gone.sh"))
    assert read_log(cfg, artifact_arg="artifacts/revoked/scripts/gone.sh").matched == 1
    assert read_log(cfg, artifact_arg="scripts/gone.sh").matched == 1
    with pytest.raises(InvalidFilterError):
        read_log(cfg, artifact_arg="not an artifact")


# --------------------------------------------------------------------------
# Against real commands
# --------------------------------------------------------------------------
def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_log_shows_what_commands_wrote_and_writes_nothing(cfg):
    services.perform_compile(cfg, POLYGLOT)
    services.perform_tag_change(cfg, "add", SH, ["disk"])
    services.perform_collection_create(cfg, "kit")
    before = tree(lib(cfg).root)
    anonymous = replace(cfg, operator_actor_id=None)
    assert actions(read_log(anonymous)) == ["lib.compile", "lib.tag.add",
                                            "lib.collection.create"]
    assert actions(read_log(anonymous, artifact_arg=SH)) == ["lib.compile", "lib.tag.add"]
    assert actions(read_log(anonymous, LogFilters(target="collection:kit"))) == [
        "lib.collection.create"]
    assert tree(lib(cfg).root) == before


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _invoke(cfg: SoloctlConfig, monkeypatch, *args: str):
    monkeypatch.chdir(cfg.library_root.parent)
    return CliRunner().invoke(cli.app, [*args, "--library", str(cfg.library_root)])


def test_cli_log_text(cfg, monkeypatch):
    write(cfg, "2026-11",
          entry("2026-11-29T12:00:00.000+01:00", "lib.compile", "transcript:/x.md"),
          entry("2026-11-30T09:15:42.123+01:00", "lib.approve", f"artifact:{SH}",
                status="denied", exit_code=7, note="verification pending",
                params={"published": False}, links={"approval_id": "apr_X"}))
    r = _invoke(cfg, monkeypatch, "log")
    assert r.exit_code == 0, r.output
    assert "soloctl log — 2 entries" in r.output
    assert "2026-11-30 09:15:42  denied   lib.approve  artifact:scripts/disk-audit.sh  exit 7" in r.output
    assert "note: verification pending" in r.output and "params:" not in r.output
    r = _invoke(cfg, monkeypatch, "log", "--details", "--action", "lib.approve")
    assert 'params: {"published": false}' in r.output and "apr_X" in r.output
    assert "(2026-11.jsonl:2)" in r.output and "lib.compile" not in r.output
    r = _invoke(cfg, monkeypatch, "log", "--limit", "1")
    assert "(the last 1 of 2 matching)" in r.output and "lib.compile" not in r.output
    r = _invoke(cfg, monkeypatch, "log", "--status", "fail")
    assert r.exit_code == 0 and "(no matching entries)" in r.output


def test_cli_log_json_and_refusals(cfg, monkeypatch):
    e = entry("2026-11-30T10:00:00.000+01:00")
    write(cfg, "2026-11", e)
    r = _invoke(cfg, monkeypatch, "log", "--json")
    assert r.exit_code == 0 and json.loads(r.output) == {"entries": [e], "matched": 1}
    for args in (["--status", "nope"], ["--since", "2026-11-30T10:00"],
                 ["--since", "2026-12-01", "--until", "2026-11-01"], ["--limit", "-1"]):
        r = _invoke(cfg, monkeypatch, "log", *args)
        assert r.exit_code == 1 and "ERROR" in r.output, args
    write(cfg, "2026-11", "not json")
    r = _invoke(cfg, monkeypatch, "log")
    assert r.exit_code == 1 and "2026-11.jsonl:2" in r.output


def test_ledger_log_stays_contract_free():
    edge = {"ucc_contracts", "ucc_events", "artifact_store", "artifact_port",
            "idempotency_store", "idempotent_import", "approval", "catalog", "audit",
            "services"}
    code = ("import sys\nimport soloctl.ledger_log\n"
            "print(','.join(sorted(m for m in sys.modules "
            f"if set(m.split('.')) & set({sorted(edge)!r}))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, check=True)
    assert out.stdout.strip() == ""
