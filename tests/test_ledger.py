"""Roadmap step 23: the v1 ledger and the ucc.event dual-write
(docs/soloctl-ledger-v1.md).

Covers the writer's envelope and invariants (one O_APPEND write + fsync,
0750/0640, monthly rotation, scrubbing, the 4 KB params cap, the 8 KB
`ledger.error` fallback, raise-on-failure), the library instance ID, the
required actor, one focused test per catalog action (action, target,
status, exit, links, the paired ucc.event and its subject), no-ops and dry
runs writing nothing, exit 10, the `error` status and the edge boundary.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import TEST_ACTOR
from soloctl import cli, services
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.emitters.base import PLACEHOLDER
from soloctl.errors import (
    AuditIncompleteError, LedgerError, LedgerWriteError, MissingInstanceError,
    MissingOperatorActorError,
)
from soloctl.ledger import load_scrub_patterns
from soloctl.ledger_v1 import ULID_RX, LedgerWriter, new_ulid
from soloctl.library import tags as tags_svc
from soloctl.library.instance import INSTANCE_SCHEMA, ensure_instance, load_instance_id
from soloctl.library.paths import LibraryPaths
from soloctl.library.repository import init_library
from soloctl.transcript.models import Transcript, Turn
from soloctl.transcript.render import render_transcript
from soloctl.ucc_events import build_event
from soloctl.verification.service import verify_artifact
from ucc_contracts import is_valid_id, validate_document

runner = CliRunner()
SROOT = Path(cli.__file__).parent
POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
PY, SH = "scripts/disk_audit_python.py", "scripts/disk-audit.sh"
PLAIN = "# t\n\nuser: hello\n\nassistant: hi\n"
TOKEN = "ghp_" + "A" * 36
TS_RX = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")
ENVELOPE = ["v", "id", "ts", "tool", "actor", "action", "target", "params", "status"]


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------
@pytest.fixture
def bindir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    return d


@pytest.fixture
def cfg(tmp_path, bindir, operator_toml) -> SoloctlConfig:
    """An initialized library with the polyglot drafts (compiled through the
    unaudited core, so the ledger starts empty), a configured actor in
    ./soloctl.toml, and an isolated PATH."""
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=TEST_ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    return config


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


def run(cfg: SoloctlConfig, *args: str):
    return runner.invoke(cli.app, [*args, "--library", str(cfg.library_root)])


def ledger(cfg: SoloctlConfig) -> list[dict]:
    out: list[dict] = []
    for f in sorted(lib(cfg).ledger_dir.glob("*.jsonl")) if lib(cfg).ledger_dir.is_dir() else []:
        out += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x]
    return out


def ucc(cfg: SoloctlConfig) -> list[dict]:
    path = lib(cfg).ucc_events_file
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def instance(cfg: SoloctlConfig) -> str:
    return load_instance_id(lib(cfg))


def only_new(before: list[dict], after: list[dict]) -> list[dict]:
    assert after[:len(before)] == before
    return after[len(before):]


def assert_pair(line: dict, event: dict, cfg: SoloctlConfig, *, event_type: str,
                subject_kind: str) -> None:
    """A command line and its ucc.event: linked, same operation, real actor
    and the library's instance, a placeholder subject naming the operation."""
    validate_document("event", event)
    assert event["event_type"] == event_type
    assert line["links"]["event_id"] == event["event_id"]
    assert event["subject"] == {"kind": subject_kind, "id": event["operation_id"]}
    assert line["links"]["operation_id"] == event["operation_id"]
    assert event["operation_id"].startswith("op_")
    assert event["actor"] == {"kind": "human", "id": TEST_ACTOR}
    assert event["producer"]["instance_id"] == instance(cfg)
    assert "causation_id" not in event


def assert_envelope(line: dict, *, action: str, target: str, status: str,
                    exit_code: int | None = None) -> None:
    assert list(line)[:9] == ENVELOPE
    assert line["v"] == 1 and line["tool"] == "soloctl"
    assert ULID_RX.match(line["id"]) and TS_RX.match(line["ts"])
    assert line["actor"] == f"human:{TEST_ACTOR}"
    assert (line["action"], line["target"], line["status"]) == (action, target, status)
    if exit_code is None:
        assert "exit" not in line
    else:
        assert line["exit"] == exit_code


def fill_verify_with(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    old = f"verify-with: {PLACEHOLDER}"
    assert text.count(old) == 1
    path.write_text(text.replace(old, "verify-with: run it in a scratch VM"), encoding="utf-8")


def ready(cfg: SoloctlConfig, ref: str) -> None:
    fill_verify_with(lib(cfg).drafts / ref)
    verify_artifact(cfg, ref, verified_at=TS)


def transcript(tmp_path: Path, *fences: tuple[str, str, str], where: Path | None = None) -> Path:
    body = "\n\n".join(f"## {h}\n\n````{label}\n{code}\n````" for h, label, code in fences)
    t = Transcript(source="markdown", adapter="markdown-v1", title="ledger chat",
                   conversation_id=None,
                   turns=(Turn(1, "user", "help"), Turn(2, "assistant", body)))
    base = where or tmp_path
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"t-{len(list(base.glob('t-*.md')))}.md"
    path.write_text(render_transcript(t), encoding="utf-8")
    return path


def writer(tmp_path: Path) -> LedgerWriter:
    return LedgerWriter(tmp_path / "ledger", load_scrub_patterns(tmp_path / "none.toml"))


def read_one(directory: Path) -> tuple[Path, dict, str]:
    files = list(directory.glob("*.jsonl"))
    assert len(files) == 1
    raw = files[0].read_text(encoding="utf-8")
    assert raw.endswith("\n") and raw.count("\n") == 1
    return files[0], json.loads(raw), raw


# --------------------------------------------------------------------------
# The writer: envelope and invariants
# --------------------------------------------------------------------------
def test_envelope_fields_order_and_formats(tmp_path):
    w = writer(tmp_path)
    eid = w.write(actor=f"human:{TEST_ACTOR}", action="lib.compile", target="library",
                  status="partial", params={"n": 1}, exit_code=8, duration_s=0.12345,
                  artifacts=["scripts/a.sh"], links={"event_id": "evt_x"}, note="hello")
    path, entry, raw = read_one(tmp_path / "ledger")
    assert list(entry) == ENVELOPE + ["exit", "duration_s", "artifacts", "links", "note"]
    assert entry["id"] == eid and ULID_RX.match(eid) and len(eid) == 26
    assert TS_RX.match(entry["ts"]) and path.name == f"{entry['ts'][:7]}.jsonl"
    assert entry["v"] == 1 and entry["tool"] == "soloctl" and entry["status"] == "partial"
    assert entry["exit"] == 8 and entry["duration_s"] == 0.123
    assert raw == json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"


def test_optional_fields_are_absent_when_empty(tmp_path):
    writer(tmp_path).write(actor="human:a", action="lib.reindex", target="library",
                           status="ok", exit_code=None, artifacts=[], links={}, note="")
    _, entry, _ = read_one(tmp_path / "ledger")
    assert list(entry) == ENVELOPE and entry["params"] == {}


def test_one_write_on_an_append_descriptor_then_fsync(tmp_path, monkeypatch):
    import soloctl.ledger_v1 as mod
    calls: list[tuple] = []
    real_open, real_write, real_fsync = os.open, os.write, os.fsync

    def spy_open(path, flags, *a):
        fd = real_open(path, flags, *a)
        if str(path).endswith(".jsonl"):
            calls.append(("open", fd, flags))
        return fd

    def spy_write(fd, data):
        calls.append(("write", fd, bytes(data)))
        return real_write(fd, data)

    def spy_fsync(fd):
        calls.append(("fsync", fd))
        return real_fsync(fd)

    monkeypatch.setattr(mod.os, "open", spy_open)
    monkeypatch.setattr(mod.os, "write", spy_write)
    monkeypatch.setattr(mod.os, "fsync", spy_fsync)
    writer(tmp_path).write(actor="human:a", action="lib.verify", target="library", status="ok")
    assert [c[0] for c in calls] == ["open", "write", "fsync"]
    assert calls[0][2] & os.O_APPEND and calls[1][1] == calls[2][1] == calls[0][1]
    assert calls[1][2].endswith(b"\n") and calls[1][2].count(b"\n") == 1


def test_directory_0750_and_file_0640_whatever_the_umask(tmp_path):
    old = os.umask(0o077)
    try:
        writer(tmp_path).write(actor="human:a", action="lib.verify", target="library",
                               status="ok")
    finally:
        os.umask(old)
    path, _, _ = read_one(tmp_path / "ledger")
    assert (tmp_path / "ledger").stat().st_mode & 0o777 == 0o750
    assert path.stat().st_mode & 0o777 == 0o640


def test_rotates_monthly_by_the_entry_timestamp(tmp_path, monkeypatch):
    import soloctl.ledger_v1 as mod
    stamps = iter(["2026-12-31T23:59:59.999+01:00", "2027-01-01T00:00:00.000+01:00"])
    monkeypatch.setattr(mod, "local_now_iso", lambda: next(stamps))
    w = writer(tmp_path)
    for _ in range(2):
        w.write(actor="human:a", action="lib.verify", target="library", status="ok")
    assert sorted(p.name for p in (tmp_path / "ledger").iterdir()) == [
        "2026-12.jsonl", "2027-01.jsonl"]


@pytest.mark.parametrize("bad", [{"status": "success"}, {"actor": ""}, {"target": ""}])
def test_invalid_entries_are_refused_not_rewritten(tmp_path, bad):
    fields = {"actor": "human:a", "action": "lib.verify", "target": "library",
              "status": "ok", **bad}
    with pytest.raises(LedgerError):
        writer(tmp_path).write(**fields)
    assert not (tmp_path / "ledger").exists()


def test_write_failures_raise_never_swallowed(tmp_path, monkeypatch):
    (tmp_path / "ledger").write_text("in the way")
    with pytest.raises(LedgerWriteError, match="a file is in the way"):
        writer(tmp_path).write(actor="human:a", action="x", target="library", status="ok")

    import soloctl.ledger_v1 as mod
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setattr(mod, "local_now_iso", lambda: "2026-11-30T10:00:00.000+01:00")
    (other / "ledger" / "2026-11.jsonl").mkdir(parents=True)
    with pytest.raises(LedgerWriteError, match="cannot open"):
        writer(other).write(actor="human:a", action="x", target="library", status="ok")

    short = tmp_path / "short"
    short.mkdir()
    monkeypatch.setattr(mod.os, "write", lambda fd, data: len(data) - 1)
    with pytest.raises(LedgerWriteError, match="short write"):
        writer(short).write(actor="human:a", action="x", target="library", status="ok")


def test_params_links_note_and_artifacts_are_scrubbed(tmp_path):
    writer(tmp_path).write(actor="human:a", action="lib.verify", target="library",
                           status="ok", params={"x": f"Bearer {TOKEN}", "n": [TOKEN]},
                           links={"y": TOKEN}, artifacts=[TOKEN], note=f"token={TOKEN}")
    _, entry, raw = read_one(tmp_path / "ledger")
    assert TOKEN not in raw
    assert entry["links"]["y"].startswith("[REDACTED:gh-token:")
    assert entry["params"]["x"].startswith("Bearer [REDACTED:")
    assert entry["artifacts"][0].startswith("[REDACTED:gh-token:")
    assert entry["note"].startswith("token=[REDACTED:")


def test_library_scrub_patterns_apply(tmp_path):
    toml = tmp_path / "scrub-patterns.toml"
    toml.write_text('[patterns]\ncorp = "CORP-[0-9]{6}"\n', encoding="utf-8")
    LedgerWriter(tmp_path / "ledger", load_scrub_patterns(toml)).write(
        actor="human:a", action="lib.verify", target="library", status="ok",
        params={"x": "id CORP-123456"})
    _, entry, _ = read_one(tmp_path / "ledger")
    assert entry["params"]["x"] == "id [REDACTED:corp:3456]"


def test_note_is_capped_at_1024_characters(tmp_path):
    writer(tmp_path).write(actor="human:a", action="x", target="library", status="ok",
                           note="n" * 5000)
    assert len(read_one(tmp_path / "ledger")[1]["note"]) == 1024


def test_params_over_4kb_are_truncated(tmp_path):
    writer(tmp_path).write(actor="human:a", action="x", target="library", status="ok",
                           params={"big": "x" * 5000})
    assert read_one(tmp_path / "ledger")[1]["params"] == {
        "_truncated": True, "_note": "params exceeded 4KB; see artifacts"}


def test_entry_over_8kb_becomes_the_ledger_error_entry(tmp_path):
    eid = writer(tmp_path).write(actor="human:a", action="lib.compile", target="library",
                                 status="ok", artifacts=[f"scripts/{i:0100d}.sh"
                                                         for i in range(100)])
    _, entry, raw = read_one(tmp_path / "ledger")
    assert entry == {"v": 1, "id": eid, "ts": entry["ts"], "tool": "soloctl",
                     "actor": "system", "action": "ledger.error", "target": "library",
                     "params": {"reason": "entry_too_large", "for_action": "lib.compile"},
                     "status": "error"}
    assert len(raw.encode()) < 8 * 1024


def test_ulids_are_contract_form_unique_and_ordered():
    ids = [new_ulid() for _ in range(2000)]
    assert len(set(ids)) == len(ids) and ids == sorted(ids)
    assert all(is_valid_id(f"act_{u}", expected_prefix="act") for u in ids[:50])


# --------------------------------------------------------------------------
# The library instance ID
# --------------------------------------------------------------------------
def test_init_creates_the_instance_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "library"
    r = runner.invoke(cli.app, ["init", "--library", str(root)])
    assert r.exit_code == 0 and "created instance.json" in r.output
    doc = json.loads((root / "instance.json").read_text())
    assert doc["schema"] == INSTANCE_SCHEMA == "soloctl.instance/1"
    assert is_valid_id(doc["instance_id"], expected_prefix="act")
    before = (root / "instance.json").read_bytes()
    r = runner.invoke(cli.app, ["init", "--library", str(root)])
    assert r.exit_code == 0 and "already initialized" in r.output
    assert (root / "instance.json").read_bytes() == before


def test_older_library_gains_the_instance_on_init(cfg):
    lib(cfg).instance_file.unlink()
    r = run(cfg, "tag", "add", PY, "disk")
    assert r.exit_code == 1 and "soloctl init" in r.output
    assert not lib(cfg).tags_file.exists() and ledger(cfg) == [] and ucc(cfg) == []
    result = init_library(cfg)
    assert lib(cfg).instance_file in result.created_files
    assert run(cfg, "tag", "add", PY, "disk").exit_code == 0
    assert ucc(cfg)[0]["producer"]["instance_id"] == instance(cfg)


@pytest.mark.parametrize("content", ["{", '{"schema": "soloctl.instance/1"}',
                                     '{"schema": "x", "instance_id": "act_01JZ0000000000000000000000"}'])
def test_a_corrupt_instance_is_refused_never_replaced(cfg, content):
    lib(cfg).instance_file.write_text(content)
    with pytest.raises(MissingInstanceError):
        init_library(cfg)
    assert lib(cfg).instance_file.read_text() == content
    r = run(cfg, "compile", str(POLYGLOT))
    assert r.exit_code == 1 and ledger(cfg) == []


def test_every_event_uses_the_library_instance(cfg):
    ready(cfg, PY)
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    assert run(cfg, "import", str(src)).exit_code == 0
    assert run(cfg, "lib", "approve", PY).exit_code == 0
    assert {e["producer"]["instance_id"] for e in ucc(cfg)} == {instance(cfg)}
    assert len(ucc(cfg)) == 3


def test_ensure_instance_is_idempotent(tmp_path):
    paths = LibraryPaths(tmp_path)
    assert ensure_instance(paths) is True
    first = load_instance_id(paths)
    assert ensure_instance(paths) is False and load_instance_id(paths) == first


# --------------------------------------------------------------------------
# The actor requirement (breaking, spec §5)
# --------------------------------------------------------------------------
CHANGING = [
    ("import", "{src}"), ("import", "{src}", "--idempotency-key", "k1"),
    ("compile", "{polyglot}"), ("verify", PY),
    ("tag", "add", PY, "disk"), ("tag", "remove", PY, "disk"),
    ("collection", "create", "ops"), ("collection", "add", "ops", PY),
    ("collection", "remove", "ops", PY),
    ("lib", "approve", PY), ("lib", "confirm", PY),
    ("lib", "revoke", PY, "--reason", "retired"), ("lib", "reproject"),
    ("manifest", "build"), ("reindex",),
]
EXEMPT = [
    ("import", "{src}", "--dry-run"), ("import", "{src}", "--dry-run", "--idempotency-key", "k"),
    ("import", "{src}", "--list"), ("compile", "{polyglot}", "--dry-run"),
    ("lib", "reproject", "--dry-run"), ("lib", "status", PY), ("tag", "list"),
    ("collection", "list"), ("manifest", "check"), ("reindex", "--check"),
]


def _argv(cfg: SoloctlConfig, argv: tuple[str, ...]) -> list[str]:
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    return [a.format(src=src, polyglot=POLYGLOT) for a in argv]


@pytest.mark.parametrize("argv", CHANGING, ids=lambda a: " ".join(a[:3]))
def test_event_writing_commands_refuse_without_an_actor(cfg, argv):
    (cfg.library_root.parent / "soloctl.toml").unlink()
    args = _argv(cfg, argv)
    before = tree(cfg.library_root)
    r = run(cfg, *args)
    assert r.exit_code == 1, r.output
    assert "operator_actor_id" in r.output and "soloctl never generates one" in r.output
    assert tree(cfg.library_root) == before


@pytest.mark.parametrize("argv", EXEMPT, ids=lambda a: " ".join(a[:3]))
def test_dry_runs_and_reads_need_no_actor_and_write_nothing(cfg, argv):
    (cfg.library_root.parent / "soloctl.toml").unlink()
    args = _argv(cfg, argv)
    before = tree(cfg.library_root)
    r = run(cfg, *args)
    assert r.exit_code in (0, cli.EXIT_DRIFT), r.output
    assert tree(cfg.library_root) == before


def test_build_event_never_invents_an_actor_or_instance():
    common = {"event_type": "artifact.tags_changed", "payload": {}, "producer_sequence": 0,
              "subject": {"kind": "artifact_curation_operation",
                          "id": "op_01JZ0000000000000000000000"}}
    with pytest.raises(MissingOperatorActorError):
        build_event(actor_id=None, instance_id=TEST_ACTOR, **common)
    with pytest.raises(MissingOperatorActorError):
        build_event(actor_id="me", instance_id=TEST_ACTOR, **common)
    with pytest.raises(MissingInstanceError):
        build_event(actor_id=TEST_ACTOR, instance_id=None, **common)


@pytest.mark.parametrize("module", ["ucc_events.py", "idempotent_import.py", "audit.py",
                                    "services.py", "cli.py", "artifact_port.py"])
def test_no_module_mints_an_actor_id(module):
    """`new_id("act")` is the made-up actor the spec removed; only init
    creates an `act_` (the instance), and it does so without new_id."""
    tree_ = ast.parse((SROOT / module).read_text(encoding="utf-8"))
    for node in ast.walk(tree_):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "new_id":
            assert not (node.args and getattr(node.args[0], "value", None) == "act"), module


def test_idempotent_import_requests_name_the_operator(cfg, monkeypatch):
    import soloctl.idempotent_import as mod
    seen: list[dict] = []
    real = mod.validate_document

    def capture(kind, doc):
        seen.append(doc)
        return real(kind, doc)

    monkeypatch.setattr(mod, "validate_document", capture)
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    assert run(cfg, "import", str(src), "--idempotency-key", "k1").exit_code == 0
    request = next(d for d in seen if d["schema"] == "ucc.request")
    assert request["requested_by"] == TEST_ACTOR


# --------------------------------------------------------------------------
# One focused test per catalog action
# --------------------------------------------------------------------------
def test_import_writes_the_frozen_line_a_v1_line_and_the_event(cfg):
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    assert run(cfg, "import", str(src)).exit_code == 0
    raw = lib(cfg).events_file.read_text(encoding="utf-8")
    old = json.loads(raw)
    assert list(old) == ["schema", "event", "ts", "result", "detail", "source_path",
                         "adapter", "conversation_id", "turns", "dry_run"]
    assert raw == json.dumps(old, ensure_ascii=False, separators=(",", ":")) + "\n"
    assert (old["schema"], old["event"], old["result"]) == (1, "transcript.import", "ok")
    [line], [event] = ledger(cfg), ucc(cfg)
    saved = old["detail"]
    assert_envelope(line, action="transcript.import", target=f"transcript:{saved}",
                    status="ok")
    assert line["artifacts"] == [saved] and line["params"]["turns"] == old["turns"]
    assert_pair(line, event, cfg, event_type="transcript.import_completed",
                subject_kind="transcript_import_operation")
    assert event["payload"]["detail"] == saved


def test_import_secret_refusal_is_denied_with_label_and_line_only(cfg):
    src = cfg.library_root.parent / "leak.md"
    src.write_text(f"# t\n\nuser: token={TOKEN}\n")
    r = run(cfg, "import", str(src))
    assert r.exit_code == 2
    [line], [event] = ledger(cfg), ucc(cfg)
    assert_envelope(line, action="transcript.import", target="library", status="denied",
                    exit_code=2)
    assert set(line["params"]["secret"]) == {"label", "line"}
    assert line["params"]["secret"]["label"] in ("gh-token", "kv-secret")
    assert_pair(line, event, cfg, event_type="transcript.import_refused",
                subject_kind="transcript_import_operation")
    for f in [*lib(cfg).ledger_dir.iterdir(), lib(cfg).ucc_events_file, lib(cfg).events_file]:
        assert TOKEN not in f.read_text()
    assert list(lib(cfg).transcripts.rglob("*.md")) == []


def test_compile_writes_one_line_and_drafts_compiled(cfg, tmp_path):
    path = transcript(tmp_path, ("Disk", "bash", "df -h"), ("Py", "python", "print(1)"),
                      where=lib(cfg).transcripts)
    r = run(cfg, "compile", str(path))
    assert r.exit_code == 0, r.output
    [line], [event] = ledger(cfg), ucc(cfg)
    assert_envelope(line, action="lib.compile",
                    target=f"transcript:transcripts/{path.name}", status="ok")
    assert line["params"]["written"] == 2 and line["params"]["include_user"] is False
    assert all(a.startswith("artifacts/drafts/scripts/") for a in line["artifacts"])
    assert_pair(line, event, cfg, event_type="artifact.drafts_compiled",
                subject_kind="artifact_compile_operation")
    assert [d.split("/")[0] for d in event["payload"]["drafts"]] == ["scripts", "scripts"]


def test_compile_with_nothing_to_write_writes_nothing(cfg, tmp_path):
    path = transcript(tmp_path, ("Shell", "console", "$ ls"))
    assert run(cfg, "compile", str(path)).exit_code == 0
    assert ledger(cfg) == [] and ucc(cfg) == []


def test_compile_secret_refusal_is_denied(cfg, tmp_path):
    path = transcript(tmp_path, ("Leak", "bash", f"T={TOKEN}"))
    before = tree(lib(cfg).drafts)
    r = run(cfg, "compile", str(path))
    assert r.exit_code == 2 and "except the audit of this refusal" in r.output
    [line], [event] = ledger(cfg), ucc(cfg)
    assert_envelope(line, action="lib.compile", target=f"transcript:{path}",
                    status="denied", exit_code=2)
    assert set(line["params"]["secret"]) == {"label", "line"}
    assert_pair(line, event, cfg, event_type="artifact.compile_refused",
                subject_kind="artifact_compile_operation")
    assert tree(lib(cfg).drafts) == before
    assert TOKEN not in json.dumps([line, event])


@pytest.mark.parametrize("ref,status,exit_code", [
    (PY, "ok", None), (SH, "partial", 6), ("scripts/broken.sql", "fail", 5)])
def test_verify_status_follows_the_verdict(cfg, tmp_path, ref, status, exit_code):
    if ref.endswith("broken.sql"):
        compile_transcript(cfg, transcript(tmp_path, ("Broken", "sql", "SELECT (1")))
        ref = next(f"scripts/{p.name}" for p in (lib(cfg).drafts / "scripts").glob("*.sql")
                   if "SELECT (1" in p.read_text())
    r = run(cfg, "verify", ref)
    assert r.exit_code == (exit_code or 0), r.output
    [line], [event] = ledger(cfg), ucc(cfg)
    assert_envelope(line, action="lib.verify", target=f"artifact:{ref}", status=status,
                    exit_code=exit_code)
    record = line["artifacts"][1]
    assert line["artifacts"][0] == ref and record.startswith("verification/scripts/")
    assert line["params"]["verdict"] == event["payload"]["verdict"]
    assert_pair(line, event, cfg, event_type="artifact.draft_verified",
                subject_kind="artifact_verify_operation")


def test_every_verify_run_is_in_the_ledger(cfg):
    for _ in range(2):
        assert run(cfg, "verify", PY).exit_code == 0
    assert [x["action"] for x in ledger(cfg)] == ["lib.verify"] * 2
    assert len(list((lib(cfg).verification / "scripts").glob("*.json"))) == 1


def test_tag_add_remove_and_no_ops(cfg):
    assert run(cfg, "tag", "add", PY, "disk", "linux").exit_code == 0
    assert run(cfg, "tag", "add", PY, "disk").exit_code == 0          # no-op
    assert run(cfg, "tag", "remove", PY, "linux").exit_code == 0
    assert run(cfg, "tag", "remove", PY, "linux").exit_code == 0      # no-op
    lines, events = ledger(cfg), ucc(cfg)
    assert [x["action"] for x in lines] == ["lib.tag.add", "lib.tag.remove"]
    assert len(events) == 2
    assert_envelope(lines[0], action="lib.tag.add", target=f"artifact:{PY}", status="ok")
    assert lines[0]["params"]["tags"] == ["disk", "linux"]
    assert lines[1]["params"]["tags"] == ["linux"]
    for line, event in zip(lines, events):
        assert_pair(line, event, cfg, event_type="artifact.tags_changed",
                    subject_kind="artifact_curation_operation")
    assert events[1]["payload"]["tags_after"] == ["disk"]


def test_collection_create_add_remove_and_no_ops(cfg):
    assert run(cfg, "collection", "create", "ops", "--title", "Ops kit").exit_code == 0
    assert run(cfg, "collection", "create", "ops", "--title", "Ops kit").exit_code == 0
    assert run(cfg, "collection", "add", "ops", PY, SH).exit_code == 0
    assert run(cfg, "collection", "add", "ops", PY).exit_code == 0
    assert run(cfg, "collection", "remove", "ops", SH).exit_code == 0
    assert run(cfg, "collection", "remove", "ops", SH).exit_code == 0
    lines, events = ledger(cfg), ucc(cfg)
    assert [x["action"] for x in lines] == [
        "lib.collection.create", "lib.collection.add", "lib.collection.remove"]
    assert {x["target"] for x in lines} == {"collection:ops"}
    assert lines[1]["artifacts"] == [PY, SH] and lines[2]["params"]["members"] == 1
    for line, event in zip(lines, events, strict=True):
        assert_pair(line, event, cfg, event_type="artifact.collection_changed",
                    subject_kind="artifact_curation_operation")
    assert [e["payload"]["change"] for e in events] == ["create", "add", "remove"]


def test_lib_approve_links_the_port_events_and_adds_none(cfg):
    ready(cfg, PY)
    r = run(cfg, "lib", "approve", PY)
    assert r.exit_code == 0, r.output
    [line], events = ledger(cfg), ucc(cfg)
    assert [e["event_type"] for e in events] == [
        "artifact.revision_created", "artifact.revision_approval_recorded"]
    assert_envelope(line, action="lib.approve", target=f"artifact:{PY}", status="ok")
    assert line["params"] == {"supersedes": None, "published": False,
                              "manifest_rebuilt": True}
    links = line["links"]
    assert links["event_ids"] == [e["event_id"] for e in events]
    assert "event_id" not in links
    assert links["revision_id"] == events[0]["subject"]["id"]
    assert links["approval_id"] == events[1]["payload"]["approval_id"]
    assert links["verification_id"].startswith("ver_")
    assert line["artifacts"] == [PY]


def test_lib_approve_supersedes(cfg):
    ready(cfg, PY)
    assert run(cfg, "lib", "approve", PY).exit_code == 0
    t = transcript(cfg.library_root.parent, ("Disk audit python", "python", "print('v2')"))
    (d,) = compile_transcript(cfg, t, compiled_at="2026-10-21T00:00:00.000+00:00").drafts
    new = d.relative_path.as_posix().split("/", 2)[2]
    ready(cfg, new)
    before = ucc(cfg)
    r = run(cfg, "lib", "approve", new, "--supersedes", PY)
    assert r.exit_code == 0, r.output
    line = ledger(cfg)[-1]
    added = only_new(before, ucc(cfg))
    assert line["params"]["supersedes"] == PY and line["artifacts"] == [new, PY]
    assert line["links"]["event_ids"] == [e["event_id"] for e in added]
    assert line["links"]["superseded_revision_id"] == ledger(cfg)[0]["links"]["revision_id"]
    assert line["links"]["revocation_id"].startswith("apr_")


def test_lib_approve_gate_refusal_is_denied_without_an_event(cfg):
    r = run(cfg, "lib", "approve", PY)                 # verify-with still a placeholder
    assert r.exit_code == 1
    [line] = ledger(cfg)
    assert_envelope(line, action="lib.approve", target=f"artifact:{PY}", status="denied",
                    exit_code=1)
    assert line["params"]["refusal"] == "VerifyWithPlaceholderError"
    assert "verify-with" in line["note"] and "links" not in line
    assert ucc(cfg) == []


def test_lib_approve_failed_verification_is_denied_exit_7(cfg, tmp_path):
    compile_transcript(cfg, transcript(tmp_path, ("Bad", "python", "def broken(:\n    pass")))
    ref = next(f"scripts/{p.name}" for p in (lib(cfg).drafts / "scripts").glob("*.py")
               if "def broken" in p.read_text())
    ready(cfg, ref)
    r = run(cfg, "lib", "approve", ref)
    assert r.exit_code == 7, r.output
    [line], [event] = ledger(cfg), ucc(cfg)
    assert_envelope(line, action="lib.approve", target=f"artifact:{ref}", status="denied",
                    exit_code=7)
    assert line["params"]["verdict"] == "failed"
    assert line["links"]["revision_id"] == event["subject"]["id"]
    assert line["links"]["verification_id"].startswith("ver_")
    assert line["links"]["event_ids"] == [event["event_id"]]


def test_lib_approve_partial_when_the_manifest_is_not_rebuilt(cfg):
    ready(cfg, PY)
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("x")
    r = run(cfg, "lib", "approve", PY)
    assert r.exit_code == 8, r.output
    [line] = ledger(cfg)
    assert_envelope(line, action="lib.approve", target=f"artifact:{PY}", status="partial",
                    exit_code=8)
    assert line["params"]["manifest_rebuilt"] is False and "stray.sh" in line["note"]


def test_lib_confirm_publishes_and_a_rerun_is_a_no_op(cfg):
    ready(cfg, PY)
    assert run(cfg, "lib", "approve", PY).exit_code == 0
    before = ucc(cfg)
    r = run(cfg, "lib", "confirm", PY, "--note", "ran it in a VM")
    assert r.exit_code == 0, r.output
    line = ledger(cfg)[-1]
    [published] = only_new(before, ucc(cfg))
    assert published["event_type"] == "artifact.revision_published"
    assert_envelope(line, action="lib.confirm", target=f"artifact:{PY}", status="ok")
    assert line["params"]["recorded"] is True and line["params"]["published"] is True
    assert line["links"]["publication_id"] == published["subject"]["id"]
    assert line["links"]["event_ids"] == [published["event_id"]]
    assert line["note"] == "ran it in a VM"
    snapshot = (ledger(cfg), ucc(cfg))
    assert run(cfg, "lib", "confirm", PY).exit_code == 0
    assert (ledger(cfg), ucc(cfg)) == snapshot


def test_lib_confirm_refusal_is_denied(cfg):
    r = run(cfg, "lib", "confirm", PY)                 # a draft: nothing to confirm
    assert r.exit_code == 1
    [line] = ledger(cfg)
    assert_envelope(line, action="lib.confirm", target=f"artifact:{PY}", status="denied",
                    exit_code=1)
    assert ucc(cfg) == []


def test_lib_revoke_links_the_revocation_and_withdrawal(cfg):
    ready(cfg, PY)
    assert run(cfg, "lib", "approve", PY).exit_code == 0
    assert run(cfg, "lib", "confirm", PY).exit_code == 0
    before = ucc(cfg)
    r = run(cfg, "lib", "revoke", PY, "--reason", "retired")
    assert r.exit_code == 0, r.output
    line = ledger(cfg)[-1]
    added = only_new(before, ucc(cfg))
    assert [e["event_type"] for e in added] == [
        "artifact.revision_approval_recorded", "artifact.publication_withdrawn"]
    assert_envelope(line, action="lib.revoke", target=f"artifact:{PY}", status="ok")
    assert line["links"]["approval_id"] == added[0]["payload"]["approval_id"]
    assert line["links"]["withdrawn_publication_id"] == added[1]["subject"]["id"]
    assert line["links"]["event_ids"] == [e["event_id"] for e in added]
    assert line["artifacts"] == [PY, f"artifacts/revoked/{PY}"] and line["note"] == "retired"


def test_lib_revoke_bad_reason_writes_nothing(cfg):
    r = run(cfg, "lib", "revoke", PY, "--reason", " ")
    assert r.exit_code == 1 and ledger(cfg) == []


def test_lib_reproject_no_op_dry_run_and_a_real_rebuild(cfg):
    ready(cfg, PY)
    assert run(cfg, "lib", "approve", PY).exit_code == 0
    snapshot = (ledger(cfg), ucc(cfg))
    assert run(cfg, "lib", "reproject").exit_code == 0               # nothing to do
    (lib(cfg).approved / PY).unlink()
    assert run(cfg, "lib", "reproject", "--dry-run").exit_code == 0
    assert (ledger(cfg), ucc(cfg)) == snapshot
    r = run(cfg, "lib", "reproject")
    assert r.exit_code == 0, r.output
    line = ledger(cfg)[-1]
    [event] = only_new(snapshot[1], ucc(cfg))
    assert_envelope(line, action="lib.reproject", target="library", status="ok")
    assert line["params"]["actions"] == {"write": 1}
    assert line["artifacts"] == [f"artifacts/approved/{PY}"]
    assert_pair(line, event, cfg, event_type="artifact.projections_rebuilt",
                subject_kind="library_maintenance_operation")


def test_lib_reproject_refusal_is_denied(cfg):
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("x")
    r = run(cfg, "lib", "reproject")
    assert r.exit_code == 1
    [line] = ledger(cfg)
    assert_envelope(line, action="lib.reproject", target="library", status="denied",
                    exit_code=1)
    assert line["params"]["refusal"] == "ProjectionMismatchError" and ucc(cfg) == []


@pytest.mark.parametrize("argv,action,event_type,rel", [
    (("manifest", "build"), "lib.manifest.build", "artifact.manifest_built", "manifest.json"),
    (("reindex",), "lib.reindex", "artifact.index_built", "index.json")])
def test_builds_audit_a_change_and_skip_an_unchanged_build(cfg, argv, action, event_type,
                                                          rel):
    assert run(cfg, *argv).exit_code == 0
    assert run(cfg, *argv).exit_code == 0                            # unchanged
    [line], [event] = ledger(cfg), ucc(cfg)
    assert_envelope(line, action=action, target="library", status="ok")
    assert line["artifacts"] == [rel]
    # The manifest has a policy and so a runnable count; the index doesn't.
    want = {"entries": 0, "runnable": 0} if rel == "manifest.json" else {"entries": 6}
    assert line["params"] == want and {k: event["payload"][k] for k in want} == want
    assert_pair(line, event, cfg, event_type=event_type,
                subject_kind="library_maintenance_operation")


def test_automatic_rebuilds_get_no_line_of_their_own(cfg):
    ready(cfg, PY)
    assert run(cfg, "lib", "approve", PY).exit_code == 0
    assert lib(cfg).manifest_file.is_file()
    assert [x["action"] for x in ledger(cfg)] == ["lib.approve"]


# --------------------------------------------------------------------------
# Exit 10: the change was made, the audit is incomplete
# --------------------------------------------------------------------------
def test_exit_10_when_the_ledger_append_fails(cfg):
    lib(cfg).ledger_dir.write_text("in the way")
    r = run(cfg, "tag", "add", PY, "disk")
    assert r.exit_code == cli.EXIT_AUDIT_INCOMPLETE == 10, r.output
    assert "AUDIT INCOMPLETE" in r.output and "the v1 ledger line" in r.output
    assert "added: disk" in r.output                                  # outcome rendered
    assert json.loads(lib(cfg).tags_file.read_text())              # change kept
    [event] = ucc(cfg)
    assert event["event_type"] == "artifact.tags_changed"


def test_exit_10_when_the_ucc_event_append_fails(cfg):
    (cfg.library_root / "events").write_text("in the way")
    r = run(cfg, "tag", "add", PY, "disk")
    assert r.exit_code == 10 and "the ucc.event evt_" in r.output
    [line] = ledger(cfg)
    assert line["links"]["event_id"].startswith("evt_")


def test_exit_10_when_imports_events_jsonl_line_fails(cfg):
    lib(cfg).events_file.unlink()
    lib(cfg).events_file.mkdir()
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    r = run(cfg, "import", str(src))
    assert r.exit_code == 10 and "the events.jsonl line" in r.output
    assert len(list(lib(cfg).transcripts.rglob("*.md"))) == 1
    assert len(ledger(cfg)) == 1 and len(ucc(cfg)) == 1


def test_exit_10_on_an_audited_refusal(cfg, tmp_path):
    lib(cfg).ledger_dir.write_text("in the way")
    r = run(cfg, "compile", str(transcript(tmp_path, ("Leak", "bash", f"T={TOKEN}"))))
    assert r.exit_code == 10
    assert "REFUSED" in r.output and "the refusal was decided" in r.output


def test_exit_10_on_a_port_command_keeps_the_records(cfg):
    ready(cfg, PY)
    lib(cfg).ledger_dir.write_text("in the way")
    r = run(cfg, "lib", "approve", PY)
    assert r.exit_code == 10 and "approved-unverified" in r.output
    assert (lib(cfg).approved / PY).is_file() and len(ucc(cfg)) == 2


def test_exit_10_idempotent_import_still_records_its_result(cfg):
    lib(cfg).ledger_dir.write_text("in the way")
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    r = run(cfg, "import", str(src), "--idempotency-key", "k1")
    assert r.exit_code == 10, r.output
    lib(cfg).ledger_dir.unlink()
    r = run(cfg, "import", str(src), "--idempotency-key", "k1")
    assert r.exit_code == 0, r.output                              # a replay
    assert len(list(lib(cfg).transcripts.rglob("*.md"))) == 1


def test_audit_incomplete_carries_the_outcome(cfg, tmp_path):
    lib(cfg).ledger_dir.write_text("in the way")
    path = transcript(tmp_path, ("Disk", "bash", "df -h"))
    with pytest.raises(AuditIncompleteError) as exc:
        services.perform_compile(cfg, path)
    assert exc.value.outcome.written and exc.value.refusal is None
    assert exc.value.missing[0].startswith("the v1 ledger line")


# --------------------------------------------------------------------------
# error status, and domain refusals writing nothing
# --------------------------------------------------------------------------
def test_an_unexpected_error_gets_an_error_line_and_propagates(cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(tags_svc, "add_tags", boom)
    r = run(cfg, "tag", "add", PY, "disk")
    assert isinstance(r.exception, RuntimeError)
    [line] = ledger(cfg)
    assert_envelope(line, action="lib.tag.add", target=f"artifact:{PY}", status="error")
    assert line["note"] == "RuntimeError: disk on fire" and ucc(cfg) == []


def test_an_unexpected_import_error_gets_an_error_line(cfg, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "save_transcript", boom)
    src = cfg.library_root.parent / "plain.md"
    src.write_text(PLAIN)
    r = run(cfg, "import", str(src))
    assert isinstance(r.exception, OSError)
    [line] = ledger(cfg)
    assert_envelope(line, action="transcript.import", target="library", status="error")
    assert line["note"] == "OSError: disk full"


@pytest.mark.parametrize("argv", [
    ("tag", "add", PY, "Not A Tag"), ("tag", "add", "scripts/nope.sh", "x"),
    ("collection", "add", "missing", PY), ("verify", "scripts/nope.sh"),
    ("lib", "approve", "prompts/summarize-audit.md")])
def test_argument_refusals_write_nothing(cfg, argv):
    before = tree(cfg.library_root)
    assert run(cfg, *argv).exit_code == 1
    assert tree(cfg.library_root) == before


# --------------------------------------------------------------------------
# Boundaries
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    SROOT / "compiler" / "compile.py", SROOT / "library" / "tags.py",
    SROOT / "library" / "collections.py", SROOT / "verification" / "service.py",
    SROOT / "verification" / "engine.py", SROOT / "catalog.py"], ids=lambda p: p.name)
def test_core_modules_never_import_the_audit_edge(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [a.name for a in node.names]
        for n in names:
            assert not set(n.split(".")) & {"audit", "services"}, f"{path.name} imports {n}"


def test_writer_and_instance_load_without_contracts():
    code = ("import sys, soloctl.ledger_v1, soloctl.library.instance, "
            "soloctl.library.repository\n"
            "print(','.join(sorted(m for m in sys.modules if m.split('.')[0] == "
            "'ucc_contracts' or m in ('soloctl.audit', 'soloctl.services', "
            "'soloctl.ucc_events'))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip() == ""
