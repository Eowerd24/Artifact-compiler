"""WP5b (roadmap step 20): approval, manual verification, revocation and
supersession through the S2-1 records, with approved/, revoked/<kind>/ and
superseded/<kind>/ as projections; `operator_actor_id`; the per-kind layout;
compile's collision namespace; `refs.status_of`; PowerShell's required parse.

External tools are faked on an isolated PATH, as in test_verification.py."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import soloctl.approval as approval_mod
from soloctl import cli
from soloctl.approval import (
    EXIT_NOT_PASSED, MEDIA_TYPES, approve_artifact, artifact_status,
    confirm_artifact, render_projection, review_value, revoke_artifact,
)
from soloctl.artifact_port import SoloctlArtifactPort
from soloctl.compiler.compile import KIND_DIRS, compile_transcript
from soloctl.config import (
    ACTOR_ID_RX, PLACEHOLDER_ACTOR_ID, SoloctlConfig, load_config,
)
from soloctl.emitters.base import DRAFT_REVIEW_LINE, PLACEHOLDER
from soloctl.emitters.registry import BUILTIN_EMITTERS
from soloctl.errors import (
    AmbiguousArtifactError, ApprovalStateError, ConfigError, LibraryError,
    MissingOperatorActorError, ProjectionMismatchError, RecordRefusedError,
    RecordStateError, UnknownArtifactError, UnsupportedApprovalKindError,
    VerificationNotCurrentError, VerificationNotPassedError,
    VerifyWithPlaceholderError,
)
from soloctl.library.collections import add_members, create_collection, show_collection
from soloctl.library.paths import ARTIFACT_KINDS, LibraryPaths
from soloctl.library.refs import (
    ArtifactRef, locate_retired, parse_artifact_arg, read_compiled_stamp, status_of,
)
from soloctl.library.repository import init_library
from soloctl.library.tags import add_tags, artifact_tags
from soloctl.transcript.models import Transcript, Turn
from soloctl.transcript.render import render_transcript
from soloctl.verification.service import record_path, verify_artifact
from ucc_contracts import is_valid_id, new_id
from ucc_contracts.ports import EligibilityRequest

POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
ACTOR = "act_01JZ0000000000000000000000"
PY, SH, SQL, PS1 = ("scripts/disk_audit_python.py", "scripts/disk-audit.sh",
                    "scripts/largest-tables.sql", "scripts/disk-audit-powershell.ps1")
PROMPT, RUNBOOK = "prompts/summarize-audit.md", "runbooks/disk-full-runbook.md"
SROOT = Path(approval_mod.__file__).parent


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------
@pytest.fixture
def bindir(tmp_path, monkeypatch) -> Path:
    """An isolated PATH holding only the fake tools a test writes."""
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    return d


def fake_tool(bindir: Path, name: str, script: str = "exit 0") -> None:
    path = bindir / name
    path.write_text(f"#!/bin/sh\nPATH=/usr/bin:/bin\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def cfg(tmp_path, bindir) -> SoloctlConfig:
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    return config


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


def draft(cfg: SoloctlConfig, ref: str) -> Path:
    return lib(cfg).drafts / ref


def approved(cfg: SoloctlConfig, ref: str) -> Path:
    return lib(cfg).approved / ref


def fill_verify_with(path: Path, value: str = "run it in a scratch VM") -> None:
    text = path.read_text(encoding="utf-8")
    old = f"verify-with: {PLACEHOLDER}"
    assert text.count(old) == 1
    path.write_text(text.replace(old, f"verify-with: {value}"), encoding="utf-8")


def ready(cfg: SoloctlConfig, ref: str) -> None:
    """Fill in verify-with and record a current verify result."""
    fill_verify_with(draft(cfg, ref))
    verify_artifact(cfg, ref, verified_at=TS)


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def canonical(cfg: SoloctlConfig) -> Path:
    return lib(cfg).root / "canonical" / "artifact-compiler"


def records(cfg: SoloctlConfig, kind: str) -> list[dict]:
    pattern = "*/revision.json" if kind == "revisions" else "*.json"
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((canonical(cfg) / kind).rglob(pattern))]


def port(cfg: SoloctlConfig) -> SoloctlArtifactPort:
    return SoloctlArtifactPort(cfg.library_root)


def line_diff(a: bytes, b: bytes) -> list[tuple[str, str]]:
    la, lb = a.decode().split("\n"), b.decode().split("\n")
    assert len(la) == len(lb)
    return [(x, y) for x, y in zip(la, lb) if x != y]


def _transcript(tmp_path: Path, *fences: tuple[str, str, str]) -> Path:
    body = "\n\n".join(f"## {h}\n\n````{label}\n{code}\n````" for h, label, code in fences)
    t = Transcript(source="markdown", adapter="markdown-v1", title="approve chat",
                   conversation_id=None,
                   turns=(Turn(1, "user", "help"), Turn(2, "assistant", body)))
    path = tmp_path / f"t-{len(list(tmp_path.glob('t-*.md')))}.md"
    path.write_text(render_transcript(t), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# operator_actor_id
# --------------------------------------------------------------------------
def _cfg_file(tmp_path: Path, line: str) -> Path:
    (tmp_path / "soloctl.toml").write_text(line + "\n", encoding="utf-8")
    return tmp_path


def test_actor_id_is_optional_and_never_defaulted(tmp_path):
    assert load_config(base_dir=tmp_path).operator_actor_id is None
    _cfg_file(tmp_path, 'library_root = "library"')
    assert load_config(base_dir=tmp_path).operator_actor_id is None


def test_actor_id_valid_value_loads(tmp_path):
    _cfg_file(tmp_path, f'operator_actor_id = "{ACTOR}"')
    assert load_config(base_dir=tmp_path).operator_actor_id == ACTOR


@pytest.mark.parametrize("value", [
    '"art_01JZ0000000000000000000000"',      # wrong prefix
    '"act_01jz0000000000000000000000"',      # lower case
    '"act_01JZ000000000000000000000"',       # 25 characters
    '"act_01JZ00000000000000000000000"',     # 27 characters
    '"act_01JZ000000000000000000000I"',      # I isn't Crockford base32
    '" act_01JZ0000000000000000000000"',     # whitespace is not trimmed
    '""', "42", "true",
])
def test_actor_id_malformed_is_a_config_error(tmp_path, value):
    _cfg_file(tmp_path, f"operator_actor_id = {value}")
    with pytest.raises(ConfigError, match="'operator_actor_id' must be a canonical actor ID"):
        load_config(base_dir=tmp_path)


def test_actor_id_docs_placeholder_is_refused(tmp_path):
    """Well-formed (X is Crockford base32), so it is refused by value."""
    assert ACTOR_ID_RX.match(PLACEHOLDER_ACTOR_ID)
    _cfg_file(tmp_path, f'operator_actor_id = "{PLACEHOLDER_ACTOR_ID}"')
    with pytest.raises(ConfigError, match="documentation placeholder"):
        load_config(base_dir=tmp_path)


@pytest.mark.parametrize("value", [
    ACTOR, "act_7ZZZZZZZZZZZZZZZZZZZZZZZZZ", new_id("act"), new_id("art"),
    "act_01JZ000000000000000000000I", "act_01jz0000000000000000000000",
    "act_01JZ000000000000000000000", "actx_01JZ0000000000000000000000", "",
])
def test_actor_id_pattern_agrees_with_the_vendored_contract(value):
    assert bool(ACTOR_ID_RX.match(value)) == is_valid_id(value, expected_prefix="act")


# --------------------------------------------------------------------------
# Layout, collisions, refs
# --------------------------------------------------------------------------
def test_init_lays_out_per_kind_revoked_and_superseded(tmp_path):
    config = SoloctlConfig(library_root=tmp_path / "library")
    init_library(config)
    paths = LibraryPaths(config.library_root)
    for state in ("revoked", "superseded"):
        for kind in ARTIFACT_KINDS:
            assert paths.kind_dir(state, kind).is_dir()


def test_init_adds_kind_directories_to_an_existing_library(tmp_path):
    config = SoloctlConfig(library_root=tmp_path / "library")
    init_library(config)
    paths = LibraryPaths(config.library_root)
    for state in ("revoked", "superseded"):
        for kind in ARTIFACT_KINDS:
            paths.kind_dir(state, kind).rmdir()      # the pre-WP5b flat layout
    result = init_library(config)
    assert len(result.created_directories) == 2 * len(ARTIFACT_KINDS)
    assert init_library(config).created_directories == ()


@pytest.mark.parametrize("state", ["revoked", "superseded"])
def test_compile_treats_retired_names_as_taken(tmp_path, state):
    config = SoloctlConfig(library_root=tmp_path / "library")
    init_library(config)
    paths = LibraryPaths(config.library_root)
    (paths.kind_dir(state, "scripts") / "disk-audit.sh").write_text("x", encoding="utf-8")
    (paths.kind_dir(state, "prompts") / "summarize-audit.md").write_text("x", encoding="utf-8")
    out = compile_transcript(config, POLYGLOT, compiled_at=TS)
    names = {d.path.name for d in out.drafts}
    assert {"disk-audit-2.sh", "summarize-audit-2.md"} <= names
    assert "disk-audit.sh" not in names and "summarize-audit.md" not in names


def test_retired_name_of_another_kind_is_not_taken(tmp_path):
    config = SoloctlConfig(library_root=tmp_path / "library")
    init_library(config)
    paths = LibraryPaths(config.library_root)
    # Per-kind: a revoked runbook named like the prompt doesn't block it.
    (paths.kind_dir("revoked", "runbooks") / "summarize-audit.md").write_text("x")
    out = compile_transcript(config, POLYGLOT, compiled_at=TS)
    assert "summarize-audit.md" in {d.path.name for d in out.drafts}


def test_status_of_reports_revoked_superseded_and_stale(cfg):
    stamp = read_compiled_stamp(draft(cfg, SQL))
    for state in ("revoked", "superseded"):
        dest = lib(cfg).kind_dir(state, "scripts") / "largest-tables.sql"
        draft(cfg, SQL).replace(dest)
        assert status_of(lib(cfg), ArtifactRef(SQL, stamp)) == state
        assert status_of(lib(cfg), ArtifactRef(SQL, "soloctl 0.1.0 other")) == "stale"
        dest.replace(draft(cfg, SQL))
    draft(cfg, SQL).unlink()
    assert status_of(lib(cfg), ArtifactRef(SQL, stamp)) == "missing"


def test_locate_retired_refuses_the_same_name_in_both(cfg):
    for state in ("revoked", "superseded"):
        (lib(cfg).kind_dir(state, "scripts") / "x.sh").write_text("x")
    with pytest.raises(AmbiguousArtifactError):
        locate_retired(lib(cfg), "scripts/x.sh")


@pytest.mark.parametrize("state", ["revoked", "superseded"])
def test_parse_artifact_arg_accepts_retired_paths(cfg, state):
    path = lib(cfg).kind_dir(state, "scripts") / "foo.sh"
    assert parse_artifact_arg(lib(cfg), str(path)) == "scripts/foo.sh"
    assert parse_artifact_arg(lib(cfg), f"artifacts/{state}/scripts/foo.sh") == "scripts/foo.sh"


# --------------------------------------------------------------------------
# PowerShell: pwsh-parse is required
# --------------------------------------------------------------------------
@pytest.mark.parametrize("script, verdict", [
    (None, "inconclusive"), ("exit 0", "passed"), ("exit 1", "failed")])
def test_powershell_verdict_follows_pwsh_parse(cfg, bindir, script, verdict):
    if script is not None:
        fake_tool(bindir, "pwsh", script)
    assert verify_artifact(cfg, PS1, verified_at=TS).report.verdict == verdict


# --------------------------------------------------------------------------
# lib approve: gates that refuse before anything is written
# --------------------------------------------------------------------------
def test_approve_without_actor_refuses_before_any_record(cfg):
    ready(cfg, PY)
    before = tree(lib(cfg).root)
    no_actor = SoloctlConfig(library_root=cfg.library_root)
    with pytest.raises(MissingOperatorActorError, match="operator_actor_id"):
        approve_artifact(no_actor, PY)
    assert tree(lib(cfg).root) == before and not canonical(cfg).exists()


@pytest.mark.parametrize("ref", [PROMPT, RUNBOOK])
@pytest.mark.parametrize("actor", [ACTOR, None])
def test_approve_refuses_prompts_and_runbooks_typed(cfg, ref, actor):
    before = tree(lib(cfg).root)
    config = SoloctlConfig(library_root=cfg.library_root, operator_actor_id=actor)
    with pytest.raises(UnsupportedApprovalKindError, match="only `artifact_type: \"script\"`"):
        approve_artifact(config, ref)
    assert tree(lib(cfg).root) == before and not canonical(cfg).exists()


def test_approve_refuses_the_verify_with_placeholder(cfg):
    verify_artifact(cfg, PY, verified_at=TS)       # a passing result exists
    before = tree(lib(cfg).root)
    with pytest.raises(VerifyWithPlaceholderError, match="still"):
        approve_artifact(cfg, PY)
    assert tree(lib(cfg).root) == before


def test_approve_refuses_a_missing_verify_with_line(cfg):
    path = draft(cfg, PY)
    path.write_text("\n".join(line for line in path.read_text().split("\n")
                              if "verify-with:" not in line), encoding="utf-8")
    verify_artifact(cfg, PY, verified_at=TS)
    with pytest.raises(VerifyWithPlaceholderError, match="no `verify-with:`"):
        approve_artifact(cfg, PY)


def test_verify_with_in_the_body_does_not_count(cfg):
    path = draft(cfg, PY)
    path.write_text(path.read_text() + "# verify-with: sneaky\n", encoding="utf-8")
    verify_artifact(cfg, PY, verified_at=TS)
    with pytest.raises(VerifyWithPlaceholderError):
        approve_artifact(cfg, PY)


def test_approve_refuses_without_a_verify_result(cfg):
    fill_verify_with(draft(cfg, PY))
    before = tree(lib(cfg).root)
    with pytest.raises(VerificationNotCurrentError, match="no verify result"):
        approve_artifact(cfg, PY)
    assert tree(lib(cfg).root) == before


def test_approve_refuses_a_result_for_other_bytes(cfg):
    ready(cfg, PY)
    path = draft(cfg, PY)
    path.write_text(path.read_text() + "print('changed')\n", encoding="utf-8")
    before = tree(lib(cfg).root)
    with pytest.raises(VerificationNotCurrentError, match="sha256 differs"):
        approve_artifact(cfg, PY)
    assert tree(lib(cfg).root) == before


def test_approve_refuses_a_result_for_another_stamp(cfg):
    ready(cfg, PY)
    rec = record_path(lib(cfg), PY)
    doc = json.loads(rec.read_text())
    rec.write_text(json.dumps({**doc, "compiled": "soloctl 0.1.0 other"}))
    with pytest.raises(VerificationNotCurrentError, match="not this file"):
        approve_artifact(cfg, PY)


@pytest.mark.parametrize("tamper", ["drop-required", "incomplete"])
def test_approve_refuses_a_result_from_another_plan(cfg, tamper):
    ready(cfg, PY)
    rec = record_path(lib(cfg), PY)
    doc = json.loads(rec.read_text())
    if tamper == "drop-required":
        doc["checks"] = [c for c in doc["checks"] if not c["required"]]
    else:
        doc["plan"]["complete"] = False
    rec.write_text(json.dumps(doc))
    with pytest.raises(VerificationNotCurrentError, match="different verification plan"):
        approve_artifact(cfg, PY)


def test_approve_refuses_unknown_approved_and_uninitialized(cfg, tmp_path):
    with pytest.raises(UnknownArtifactError):
        approve_artifact(cfg, "scripts/nope.sh")
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    with pytest.raises(ApprovalStateError, match="already approved"):
        approve_artifact(cfg, PY)
    bare = SoloctlConfig(library_root=tmp_path / "bare", operator_actor_id=ACTOR)
    with pytest.raises(LibraryError, match="soloctl init"):
        approve_artifact(bare, PY)


# --------------------------------------------------------------------------
# lib approve: verdict -> ucc.verification state
# --------------------------------------------------------------------------
def test_inconclusive_records_pending_and_never_approves(cfg):
    ready(cfg, SH)                                  # no bash/shellcheck on PATH
    with pytest.raises(VerificationNotPassedError) as exc:
        approve_artifact(cfg, SH)
    assert exc.value.verdict == "inconclusive" and exc.value.verification_state == "pending"
    states = [r["verification_state"] for r in records(cfg, "verifications")]
    assert sorted(states) == ["pending", "pending"]     # creation + the verify result
    assert "passed" not in states
    assert not (canonical(cfg) / "approvals").exists()
    assert draft(cfg, SH).is_file() and not approved(cfg, SH).exists()


def test_failed_records_failed_and_never_approves(cfg):
    path = draft(cfg, PY)
    path.write_text(path.read_text() + "def broken(:\n", encoding="utf-8")
    ready(cfg, PY)
    with pytest.raises(VerificationNotPassedError) as exc:
        approve_artifact(cfg, PY)
    assert exc.value.verification_state == "failed"
    latest = max(records(cfg, "verifications"), key=lambda r: (r["created_at"], r["id"]))
    assert latest["verification_state"] == "failed"
    assert latest["evidence"]["soloctl"]["verdict"] == "failed"
    assert not (canonical(cfg) / "approvals").exists()
    assert draft(cfg, PY).is_file() and not approved(cfg, PY).exists()


def test_retry_after_a_new_passing_result_reuses_the_revision(cfg, bindir):
    ready(cfg, SH)
    with pytest.raises(VerificationNotPassedError):
        approve_artifact(cfg, SH)
    first = records(cfg, "revisions")
    fake_tool(bindir, "bash")
    fake_tool(bindir, "shellcheck")
    verify_artifact(cfg, SH, verified_at=TS)
    out = approve_artifact(cfg, SH)
    assert records(cfg, "revisions") == first and len(records(cfg, "artifacts")) == 1
    assert out.revision_id == first[0]["id"]
    states = [r["verification_state"] for r in sorted(
        records(cfg, "verifications"), key=lambda r: (r["created_at"], r["id"]))]
    assert states == ["pending", "pending", "passed"]


def test_cli_inconclusive_exits_not_passed(cfg, monkeypatch):
    ready(cfg, SH)
    monkeypatch.chdir(cfg.library_root.parent)
    (cfg.library_root.parent / "soloctl.toml").write_text(f'operator_actor_id = "{ACTOR}"\n')
    r = CliRunner().invoke(cli.app, ["lib", "approve", SH, "--library", str(cfg.library_root)])
    assert r.exit_code == EXIT_NOT_PASSED == 7, r.output
    assert "pending" in r.output


# --------------------------------------------------------------------------
# lib approve: records and the approved/ projection
# --------------------------------------------------------------------------
def test_approve_writes_records_bound_to_the_verified_bytes(cfg):
    ready(cfg, PY)
    verified = draft(cfg, PY).read_bytes()
    out = approve_artifact(cfg, PY)
    (art,) = records(cfg, "artifacts")
    assert art["id"] == out.artifact_id and art["title"] == PY
    assert art["artifact_type"] == "script" and art["created_by"] == ACTOR
    rev = json.loads((canonical(cfg) / "revisions" / out.revision_id / "revision.json").read_text())
    assert rev["created_by"] == ACTOR and rev["provenance"]["source_kind"] == "operator_input"
    content = canonical(cfg) / "revisions" / out.revision_id / "content" / PY
    assert content.read_bytes() == verified
    latest = max(records(cfg, "verifications"), key=lambda r: (r["created_at"], r["id"]))
    assert latest["id"] == out.verification_id and latest["verification_state"] == "passed"
    ev = latest["evidence"]["soloctl"]
    assert ev["scope"] == "automatic" and ev["ref"] == PY
    assert ev["sha256"] == "sha256:" + json.loads(record_path(lib(cfg), PY).read_text())["sha256"]
    (apr,) = records(cfg, "approvals")
    assert apr["id"] == out.approval_id and apr["approval_state"] == "approved"
    assert {r["created_by"] for r in records(cfg, "verifications")} == {ACTOR}
    assert out.label == "approved-unverified"


def test_approved_projection_keeps_name_and_stamp_and_rewrites_only_review(cfg):
    ready(cfg, PY)
    before = draft(cfg, PY).read_bytes()
    stamp = read_compiled_stamp(draft(cfg, PY))
    out = approve_artifact(cfg, PY)
    assert out.projection == approved(cfg, PY) and not draft(cfg, PY).exists()
    after = approved(cfg, PY).read_bytes()
    ((old, new),) = line_diff(before, after)
    assert old == f"# review:      {DRAFT_REVIEW_LINE}"
    assert new == f"# review:      {review_value('approved-unverified', out.revision_id)}"
    assert read_compiled_stamp(approved(cfg, PY)) == stamp


@pytest.mark.parametrize("ref, executable", [(PY, True), (SQL, False)])
def test_approved_projection_mode_follows_the_emitter(cfg, ref, executable):
    ready(cfg, ref)
    draft_mode = draft(cfg, ref).stat().st_mode & 0o777
    out = approve_artifact(cfg, ref)
    mode = approved(cfg, ref).stat().st_mode & 0o777
    assert out.executable is executable
    assert bool(mode & 0o100) is executable
    assert mode & 0o666 == draft_mode & 0o666


def test_sql_header_review_line_is_rewritten(cfg):
    ready(cfg, SQL)
    out = approve_artifact(cfg, SQL)
    text = approved(cfg, SQL).read_text()
    assert f"-- review:      APPROVED approved-unverified {out.revision_id}" in text


def test_approve_emits_port_events(cfg):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    lines = lib(cfg).ucc_events_file.read_text().splitlines()
    types = [json.loads(line)["event_type"] for line in lines]
    assert types == ["artifact.revision_created", "artifact.revision_approval_recorded"]


def test_tags_and_collections_stay_valid_across_approval(cfg):
    add_tags(cfg, PY, ["audit"])
    create_collection(cfg, "ops")
    add_members(cfg, "ops", [PY])
    ready(cfg, PY)          # filling verify-with doesn't touch the stamp
    approve_artifact(cfg, PY)
    assert artifact_tags(cfg, PY).status == "approved"
    assert [m.status for m in show_collection(cfg, "ops").members] == ["approved"]


def test_every_scripts_extension_has_a_media_type():
    exts = {e.extension for e in (f(None) for f in BUILTIN_EMITTERS.values())
            if KIND_DIRS[e.artifact_type] == "scripts"}
    assert exts == set(MEDIA_TYPES)


# --------------------------------------------------------------------------
# lib confirm (manual verification)
# --------------------------------------------------------------------------
def test_confirm_records_a_manual_verification_and_reprojects(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    before = approved(cfg, PY).read_bytes()
    mode = approved(cfg, PY).stat().st_mode & 0o777
    c = confirm_artifact(cfg, PY, note="ran it in a VM")
    assert c.recorded and c.reprojected and c.label == "approved-verified"
    manual = [r for r in records(cfg, "verifications")
              if r.get("evidence", {}).get("soloctl", {}).get("scope") == "manual"]
    assert len(manual) == 1 and manual[0]["verification_state"] == "passed"
    assert manual[0]["reason"] == "ran it in a VM" and manual[0]["created_by"] == ACTOR
    ((_, new),) = line_diff(before, approved(cfg, PY).read_bytes())
    assert new.endswith(review_value("approved-verified", out.revision_id))
    assert approved(cfg, PY).stat().st_mode & 0o777 == mode
    assert artifact_status(cfg, PY).label == "approved-verified"


def test_confirm_is_idempotent(cfg):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    confirm_artifact(cfg, PY)
    snapshot = tree(lib(cfg).root)
    again = confirm_artifact(cfg, PY)
    assert not again.recorded and not again.reprojected
    assert tree(lib(cfg).root) == snapshot


def test_confirm_finishes_an_interrupted_confirm_without_a_second_record(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    unverified = approved(cfg, PY).read_bytes()
    confirm_artifact(cfg, PY)
    approved(cfg, PY).write_bytes(unverified)       # as if the rewrite never happened
    n = len(records(cfg, "verifications"))
    c = confirm_artifact(cfg, PY)
    assert not c.recorded and c.reprojected and len(records(cfg, "verifications")) == n
    assert review_value("approved-verified", out.revision_id) in approved(cfg, PY).read_text()


def test_confirm_refuses_drafts_and_revoked(cfg):
    with pytest.raises(ApprovalStateError, match="is a draft"):
        confirm_artifact(cfg, PY)
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    revoke_artifact(cfg, PY, reason="bad")
    with pytest.raises(ApprovalStateError, match="is revoked"):
        confirm_artifact(cfg, PY)


def test_confirm_needs_the_actor_and_a_script(cfg):
    with pytest.raises(UnsupportedApprovalKindError):
        confirm_artifact(cfg, PROMPT)
    with pytest.raises(MissingOperatorActorError):
        confirm_artifact(SoloctlConfig(library_root=cfg.library_root), PY)


# --------------------------------------------------------------------------
# lib revoke
# --------------------------------------------------------------------------
def test_revoke_records_and_moves_to_revoked_kind_dir(cfg):
    add_tags(cfg, PY, ["audit"])
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    before = approved(cfg, PY).read_bytes()
    r = revoke_artifact(cfg, PY, reason="uses an unsafe path")
    dest = lib(cfg).kind_dir("revoked", "scripts") / "disk_audit_python.py"
    assert r.projection == dest and dest.is_file() and not approved(cfg, PY).exists()
    ((_, new),) = line_diff(before, dest.read_bytes())
    assert new.endswith(review_value("revoked", out.revision_id))
    assert dest.stat().st_mode & 0o111 == 0
    latest = max(records(cfg, "approvals"), key=lambda a: (a["created_at"], a["id"]))
    assert latest["approval_state"] == "revoked" and latest["reason"] == "uses an unsafe path"
    assert artifact_status(cfg, PY).label == "revoked"
    assert artifact_tags(cfg, PY).status == "revoked"
    events = [json.loads(x)["event_type"]
              for x in lib(cfg).ucc_events_file.read_text().splitlines()]
    assert events[-1] == "artifact.revision_approval_recorded"


def test_revoke_withdraws_a_live_publication(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    pub = port(cfg).publish_revision({"revision_id": out.revision_id, "created_by": ACTOR,
                                      "channel": "execution", "idempotency_key": "p1"})
    assert pub.ok, pub.message
    r = revoke_artifact(cfg, PY, reason="retired")
    assert r.withdrawn_publication_id == pub.value["id"]
    doc = json.loads((canonical(cfg) / "publications" / f"{pub.value['id']}.json").read_text())
    assert doc["publication_state"] == "withdrawn" and doc["withdrawal_reason"] == "retired"
    rev = json.loads((canonical(cfg) / "revisions" / out.revision_id / "revision.json").read_text())
    eligible = port(cfg).verify_execution_eligibility(EligibilityRequest(
        revision_id=out.revision_id, content_hash=rev["content_hash"],
        channel="execution", entrypoint=PY))
    assert not eligible.eligible


def test_revoke_refusals(cfg):
    with pytest.raises(ApprovalStateError, match="is a draft"):
        revoke_artifact(cfg, PY, reason="x")
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    for bad in ("", "  ", "two\nlines"):
        with pytest.raises(ApprovalStateError, match="one-line --reason"):
            revoke_artifact(cfg, PY, reason=bad)
    revoke_artifact(cfg, PY, reason="x")
    with pytest.raises(ApprovalStateError, match="is revoked"):
        revoke_artifact(cfg, PY, reason="x")
    with pytest.raises(ApprovalStateError, match="never approved again"):
        approve_artifact(cfg, PY)


def test_revoke_replays_an_interrupted_revocation(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    # The records step of an earlier `revoke --reason x` ran; the move didn't.
    res = port(cfg).approve_revision({
        "revision_id": out.revision_id, "created_by": ACTOR, "approval_state": "revoked",
        "reason": "x", "idempotency_key": f"soloctl:lib-revoke:{out.revision_id}"})
    assert res.ok
    n = len(records(cfg, "approvals"))
    revoke_artifact(cfg, PY, reason="x")
    assert len(records(cfg, "approvals")) == n
    assert (lib(cfg).kind_dir("revoked", "scripts") / "disk_audit_python.py").is_file()


def test_revoke_works_when_the_records_hold_an_odd_verification(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    port(cfg).records.record_verification({
        "revision_id": out.revision_id, "created_by": ACTOR, "verification_state": "expired"})
    with pytest.raises(RecordStateError, match="'expired'"):
        artifact_status(cfg, PY)
    with pytest.raises(RecordStateError):
        confirm_artifact(cfg, PY)
    revoke_artifact(cfg, PY, reason="expired")
    assert artifact_status(cfg, PY).label == "revoked"


# --------------------------------------------------------------------------
# Supersession
# --------------------------------------------------------------------------
def _second_python(cfg: SoloctlConfig, tmp_path: Path) -> str:
    t = _transcript(tmp_path, ("Disk audit python", "python", "print('v2')"))
    (d,) = compile_transcript(cfg, t, compiled_at="2026-10-21T00:00:00.000+00:00").drafts
    return d.relative_path.as_posix().split("/", 2)[2]


def test_supersede_records_and_projections(cfg, tmp_path):
    add_tags(cfg, PY, ["audit"])
    ready(cfg, PY)
    old = approve_artifact(cfg, PY)
    new_ref = _second_python(cfg, tmp_path)
    assert new_ref == "scripts/disk_audit_python_2.py"
    ready(cfg, new_ref)
    before = approved(cfg, PY).read_bytes()
    out = approve_artifact(cfg, new_ref, supersedes=PY)
    assert out.artifact_id == old.artifact_id and out.revision_id != old.revision_id
    assert len(records(cfg, "artifacts")) == 1
    s = out.superseded
    assert s is not None and s.revision_id == old.revision_id
    revocation = next(a for a in records(cfg, "approvals") if a["id"] == s.revocation_id)
    assert revocation["approval_state"] == "revoked"
    assert out.revision_id in revocation["reason"]
    dest = lib(cfg).kind_dir("superseded", "scripts") / "disk_audit_python.py"
    assert s.projection == dest and dest.is_file() and not approved(cfg, PY).exists()
    ((_, new),) = line_diff(before, dest.read_bytes())
    assert new.endswith(review_value("superseded", old.revision_id, successor=out.revision_id))
    st = artifact_status(cfg, PY)
    assert st.label == "superseded" and st.superseded_by == out.revision_id
    assert artifact_status(cfg, new_ref).label == "approved-unverified"
    assert artifact_tags(cfg, PY).status == "superseded"


def test_supersede_refusals(cfg, tmp_path):
    ready(cfg, PY)
    with pytest.raises(ApprovalStateError, match="itself"):
        approve_artifact(cfg, PY, supersedes=PY)
    with pytest.raises(ApprovalStateError, match="is a draft"):
        approve_artifact(cfg, PY, supersedes=SQL)
    with pytest.raises(UnsupportedApprovalKindError):
        approve_artifact(cfg, PY, supersedes=PROMPT)
    approve_artifact(cfg, PY)
    revoke_artifact(cfg, PY, reason="x")
    new_ref = _second_python(cfg, tmp_path)
    ready(cfg, new_ref)
    with pytest.raises(ApprovalStateError, match="is revoked"):
        approve_artifact(cfg, new_ref, supersedes=PY)


def test_supersede_with_an_inconclusive_replacement_leaves_the_old_one(cfg, tmp_path):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    t = _transcript(tmp_path, ("Disk audit v2", "bash", "echo v2"))
    (d,) = compile_transcript(cfg, t, compiled_at="2026-10-21T00:00:00.000+00:00").drafts
    new_ref = d.relative_path.as_posix().split("/", 2)[2]
    ready(cfg, new_ref)
    old_bytes = approved(cfg, PY).read_bytes()
    with pytest.raises(VerificationNotPassedError):
        approve_artifact(cfg, new_ref, supersedes=PY)
    assert approved(cfg, PY).read_bytes() == old_bytes
    assert artifact_status(cfg, PY).label == "approved-unverified"


# --------------------------------------------------------------------------
# Projection integrity: the records are the authority
# --------------------------------------------------------------------------
def test_hand_edited_projection_is_refused_everywhere(cfg):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    path = approved(cfg, PY)
    path.write_text(path.read_text() + "print('injected')\n", encoding="utf-8")
    snapshot = tree(lib(cfg).root)
    for call in (lambda: confirm_artifact(cfg, PY),
                 lambda: revoke_artifact(cfg, PY, reason="x"),
                 lambda: artifact_status(cfg, PY)):
        with pytest.raises(ProjectionMismatchError, match="edited by hand"):
            call()
    assert tree(lib(cfg).root) == snapshot


def test_copied_projection_is_refused(cfg):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    copy = lib(cfg).approved / "scripts" / "copy.py"
    copy.write_bytes(approved(cfg, PY).read_bytes())
    with pytest.raises(ProjectionMismatchError, match="copied or renamed"):
        revoke_artifact(cfg, "scripts/copy.py", reason="x")


def test_review_line_claiming_verified_is_caught_by_status(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    path = approved(cfg, PY)
    path.write_text(path.read_text().replace(
        review_value("approved-unverified", out.revision_id),
        review_value("approved-verified", out.revision_id)), encoding="utf-8")
    with pytest.raises(ProjectionMismatchError, match="records say approved-unverified"):
        artifact_status(cfg, PY)


def test_projection_naming_an_unknown_revision_is_a_typed_refusal(cfg):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    path = approved(cfg, PY)
    path.write_text(path.read_text().replace(out.revision_id, new_id("rev")), encoding="utf-8")
    with pytest.raises(RecordRefusedError) as exc:
        revoke_artifact(cfg, PY, reason="x")
    assert exc.value.refusal_code == "revision_not_found"


def test_render_projection_needs_exactly_one_draft_review_line():
    with pytest.raises(ProjectionMismatchError):
        render_projection(b"#!/bin/sh\n# name: x\n", "v")
    with pytest.raises(ProjectionMismatchError):
        render_projection(
            f"# review:      {DRAFT_REVIEW_LINE}\n# review:      {DRAFT_REVIEW_LINE}\n".encode(), "v")
    with pytest.raises(ValueError):
        render_projection(f"# review:      {DRAFT_REVIEW_LINE}\n".encode(), "a\nb")


def test_occupied_revoked_destination_refuses_before_any_record(cfg):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    (lib(cfg).kind_dir("revoked", "scripts") / "disk_audit_python.py").write_text("x")
    snapshot = tree(lib(cfg).root)
    with pytest.raises(ApprovalStateError, match="already exists"):
        revoke_artifact(cfg, PY, reason="x")
    assert tree(lib(cfg).root) == snapshot


def test_occupied_superseded_destination_refuses_before_any_record(cfg, tmp_path):
    ready(cfg, PY)
    approve_artifact(cfg, PY)
    new_ref = _second_python(cfg, tmp_path)
    ready(cfg, new_ref)
    (lib(cfg).kind_dir("superseded", "scripts") / "disk_audit_python.py").write_text("x")
    snapshot = tree(lib(cfg).root)
    with pytest.raises(ApprovalStateError, match="already exists"):
        approve_artifact(cfg, new_ref, supersedes=PY)
    assert tree(lib(cfg).root) == snapshot


def test_misfiled_record_is_a_security_refusal(cfg, tmp_path):
    ready(cfg, PY)
    a = approve_artifact(cfg, PY)
    ready(cfg, SQL)
    b = approve_artifact(cfg, SQL)
    src = canonical(cfg) / "approvals" / a.revision_id / f"{a.approval_id}.json"
    (canonical(cfg) / "approvals" / b.revision_id / src.name).write_bytes(src.read_bytes())
    with pytest.raises(RecordRefusedError) as exc:
        artifact_status(cfg, SQL)
    assert exc.value.refusal_code == "security_violation"


def test_revision_for_other_bytes_is_never_approved(cfg, monkeypatch):
    ready(cfg, PY)
    real = SoloctlArtifactPort.create_script_revision

    def other_bytes(self, request):
        return real(self, {**request, "content": request["content"] + "# other\n"})
    monkeypatch.setattr(SoloctlArtifactPort, "create_script_revision", other_bytes)
    with pytest.raises(RecordStateError, match="doesn't match the verified bytes"):
        approve_artifact(cfg, PY)
    assert not (canonical(cfg) / "approvals").exists() and draft(cfg, PY).is_file()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _invoke(cfg: SoloctlConfig, monkeypatch, *args: str):
    monkeypatch.chdir(cfg.library_root.parent)
    (cfg.library_root.parent / "soloctl.toml").write_text(f'operator_actor_id = "{ACTOR}"\n')
    return CliRunner().invoke(cli.app, [*args, "--library", str(cfg.library_root)])


def test_cli_lib_round_trip(cfg, monkeypatch):
    ready(cfg, PY)
    r = _invoke(cfg, monkeypatch, "lib", "approve", PY)
    assert r.exit_code == 0 and "approved-unverified" in r.output and "(executable)" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "confirm", PY, "--note", "checked")
    assert r.exit_code == 0 and "approved-verified" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "status", PY)
    assert r.exit_code == 0 and "passed, manual" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "revoke", PY, "--reason", "done")
    assert r.exit_code == 0 and "artifacts/revoked/scripts/disk_audit_python.py" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "status", PY)
    assert r.exit_code == 0 and r.output.startswith(f"{PY}: revoked")


def test_cli_lib_refusals_exit_1(cfg, monkeypatch):
    r = _invoke(cfg, monkeypatch, "lib", "approve", PROMPT)
    assert r.exit_code == 1 and "only scripts/" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "status", PROMPT)
    assert r.exit_code == 0 and "draft (not an S2-1 record)" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "revoke", PY)
    assert r.exit_code == 2                        # --reason is required


def test_cli_lib_record_refusal_shows_the_code(cfg, monkeypatch):
    ready(cfg, PY)
    out = approve_artifact(cfg, PY)
    path = approved(cfg, PY)
    path.write_text(path.read_text().replace(out.revision_id, new_id("rev")), encoding="utf-8")
    r = _invoke(cfg, monkeypatch, "lib", "status", PY)
    assert r.exit_code == 1 and "[revision_not_found]" in r.output


# --------------------------------------------------------------------------
# Boundaries
# --------------------------------------------------------------------------
_SOLOCTL = sorted(SROOT.rglob("*.py"))


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {node.module or ""} | {a.name for a in node.names}
    return {part for n in names for part in n.split(".")}


@pytest.mark.parametrize("path", _SOLOCTL, ids=lambda p: p.relative_to(SROOT).as_posix())
def test_only_the_edge_imports_the_port_and_store(path):
    used = _imports(path) & {"artifact_port", "artifact_store"}
    allowed = {"approval.py": {"artifact_port", "artifact_store"},
               "artifact_port.py": {"artifact_store"}}.get(
        path.relative_to(SROOT).as_posix(), set())
    assert used <= allowed, f"{path.name} imports {used - allowed}"


def _calls(path: Path) -> list[tuple[str, str]]:
    """(receiver source, method) for every attribute call."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            out.append((ast.unparse(node.func.value), node.func.attr))
    return out


def test_edge_mutates_records_through_the_port_except_verification():
    calls = _calls(SROOT / "approval.py")
    mutations = {"create_script_revision", "approve_revision", "withdraw_publication",
                 "publish_revision", "record_verification"}
    used = {(recv, m) for recv, m in calls if m in mutations}
    # WP5c added ("port", "publish_revision"): confirm (or approve without
    # manual verification) publishes runnable languages through the port.
    assert used == {
        ("port", "create_script_revision"), ("port", "approve_revision"),
        ("port", "withdraw_publication"), ("port", "publish_revision"),
        ("port.records", "record_verification"),
    }


def test_core_modules_stay_contract_free():
    edge = {"ucc_contracts", "ucc_events", "artifact_store", "artifact_port",
            "idempotency_store", "idempotent_import", "approval"}
    mods = ["soloctl.config", "soloctl.compiler.compile", "soloctl.library.refs",
            "soloctl.library.tags", "soloctl.library.collections",
            "soloctl.library.repository", "soloctl.verification.service"]
    code = (f"import sys\nfor m in {mods!r}: __import__(m)\n"
            "print(','.join(sorted(m for m in sys.modules "
            f"if set(m.split('.')) & set({sorted(edge)!r}))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, check=True)
    assert out.stdout.strip() == ""
