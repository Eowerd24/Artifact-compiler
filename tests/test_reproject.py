"""`soloctl lib reproject` (WP5b next step 2): rebuild approved/,
revoked/<kind>/ and superseded/<kind>/ from the S2-1 records, finishing
what an interrupted approve, confirm, revoke or supersession left.

Interruptions are simulated by making the real commands stop part-way
(a KeyboardInterrupt from a patched step), not by hand-building states."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

import soloctl.approval as A
from soloctl import catalog, cli
from soloctl.approval import (
    approve_artifact, artifact_status, confirm_artifact, render_projection,
    reproject_library, review_value, revoke_artifact,
)
from soloctl.artifact_port import SoloctlArtifactPort
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.emitters.base import PLACEHOLDER
from soloctl.errors import (
    MissingOperatorActorError, ProjectionMismatchError, RecordStateError,
    VerificationNotPassedError,
)
from soloctl.library.paths import LibraryPaths
from soloctl.library.repository import init_library
from soloctl.verification.service import verify_artifact

POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
ACTOR = "act_01JZ0000000000000000000000"
PY, SH, SQL = ("scripts/disk_audit_python.py", "scripts/disk-audit.sh",
               "scripts/largest-tables.sql")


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
def cfg(tmp_path, bindir) -> SoloctlConfig:
    for name in ("bash", "shellcheck"):
        (bindir / name).write_text("#!/bin/sh\nexit 0\n")
        (bindir / name).chmod(0o755)
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    return config


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


def ready(cfg: SoloctlConfig, ref: str) -> None:
    path = lib(cfg).drafts / ref
    path.write_text(path.read_text().replace(f"verify-with: {PLACEHOLDER}", "verify-with: run it"))
    verify_artifact(cfg, ref, verified_at=TS)


def approve(cfg: SoloctlConfig, ref: str, **kw):
    ready(cfg, ref)
    return approve_artifact(cfg, ref, **kw)


def tree(root: Path) -> dict[str, tuple[bytes, int]]:
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in sorted(root.rglob("*")) if p.is_file()}


def folders(cfg: SoloctlConfig) -> dict[str, tuple[bytes, int]]:
    """Everything under artifacts/ (drafts and the projections)."""
    return tree(lib(cfg).artifacts)


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def publications(cfg: SoloctlConfig) -> list[dict]:
    d = lib(cfg).root / "canonical" / "artifact-compiler" / "publications"
    return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))]


def actions(outcome) -> list[tuple[str, str]]:
    return [(s.action, s.target) for s in outcome.steps]


def interrupt(monkeypatch, name: str, *, after: int = 0) -> None:
    """Make approval.<name> raise KeyboardInterrupt on call number after+1."""
    real = getattr(A, name)
    calls = {"n": 0}

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > after:
            raise KeyboardInterrupt(name)
        return real(*args, **kwargs)

    monkeypatch.setattr(A, name, wrapped)


def rel(cfg: SoloctlConfig, folder: str, ref: str) -> str:
    return f"artifacts/{folder}/{ref}"


# --------------------------------------------------------------------------
# A consistent library: nothing to do
# --------------------------------------------------------------------------
def test_consistent_library_needs_no_change(cfg, tmp_path):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    approve(cfg, SQL)
    approve(cfg, SH)
    revoke_artifact(cfg, SH, reason="retired")
    before = folders(cfg)
    out = reproject_library(cfg)
    assert out.steps == () and out.revisions == 3
    assert folders(cfg) == before and out.manifest.written


def test_never_approved_revisions_leave_their_draft_alone(cfg, bindir):
    (bindir / "shellcheck").unlink()                 # Bash verify -> inconclusive
    ready(cfg, SH)
    with pytest.raises(VerificationNotPassedError):
        approve_artifact(cfg, SH)
    before = folders(cfg)
    out = reproject_library(cfg)
    assert out.steps == () and out.revisions == 0 and folders(cfg) == before


def test_second_run_is_a_no_op(cfg):
    out = approve(cfg, PY)
    out.projection.unlink()
    assert reproject_library(cfg).steps
    assert reproject_library(cfg).steps == ()


# --------------------------------------------------------------------------
# Crash windows
# --------------------------------------------------------------------------
def test_deleted_projection_is_written_with_its_mode(cfg):
    approve(cfg, PY)
    approve(cfg, SQL)
    expected = folders(cfg)
    (lib(cfg).approved / PY).unlink()
    (lib(cfg).approved / SQL).unlink()
    out = reproject_library(cfg)
    assert sorted(actions(out)) == [("write", rel(cfg, "approved", PY)),
                                    ("write", rel(cfg, "approved", SQL))]
    assert folders(cfg) == expected
    assert mode(lib(cfg).approved / PY) & 0o111 and not mode(lib(cfg).approved / SQL) & 0o111


def test_interrupted_approve_before_the_projection(cfg, monkeypatch):
    ready(cfg, PY)
    draft_mode = mode(lib(cfg).drafts / PY)
    interrupt(monkeypatch, "_move")
    with pytest.raises(KeyboardInterrupt):
        approve_artifact(cfg, PY)
    monkeypatch.undo()
    assert (lib(cfg).drafts / PY).is_file() and not (lib(cfg).approved / PY).exists()
    out = reproject_library(cfg)
    assert actions(out) == [("write", rel(cfg, "approved", PY)),
                            ("remove", rel(cfg, "drafts", PY))]
    assert not (lib(cfg).drafts / PY).exists()
    assert mode(lib(cfg).approved / PY) == draft_mode | ((draft_mode & 0o444) >> 2)
    assert artifact_status(cfg, PY).label == "approved-unverified"


def test_projection_written_but_draft_not_removed(cfg):
    ready(cfg, PY)
    verified = (lib(cfg).drafts / PY).read_bytes()
    approve_artifact(cfg, PY)
    (lib(cfg).drafts / PY).write_bytes(verified)            # the unlink never happened
    out = reproject_library(cfg)
    assert actions(out) == [("remove", rel(cfg, "drafts", PY))]
    assert artifact_status(cfg, PY).folder == "approved"


def test_interrupted_confirm_rewrites_the_review_line(cfg, monkeypatch):
    out = approve(cfg, PY)
    interrupt(monkeypatch, "atomic_write_bytes")
    with pytest.raises(KeyboardInterrupt):
        confirm_artifact(cfg, PY)
    monkeypatch.undo()
    before_mode = mode(out.projection)
    result = reproject_library(cfg)
    assert actions(result) == [("rewrite", rel(cfg, "approved", PY))]
    assert "APPROVED approved-verified" in out.projection.read_text()
    assert mode(out.projection) == before_mode
    status = artifact_status(cfg, PY)
    assert status.label == "approved-verified"


def test_interrupted_revoke_withdraws_and_moves(cfg, monkeypatch):
    out = approve(cfg, PY)
    confirm_artifact(cfg, PY)
    interrupt(monkeypatch, "_withdraw")
    with pytest.raises(KeyboardInterrupt):
        revoke_artifact(cfg, PY, reason="leaks a token")
    monkeypatch.undo()
    assert publications(cfg)[0]["publication_state"] == "published"
    result = reproject_library(cfg)
    assert actions(result) == [
        ("withdraw", publications(cfg)[0]["id"]),
        ("write", rel(cfg, "revoked", PY)), ("remove", rel(cfg, "approved", PY))]
    (pub,) = publications(cfg)
    assert pub["publication_state"] == "withdrawn" and pub["withdrawal_reason"] == "leaks a token"
    assert not out.projection.exists() and not mode(lib(cfg).revoked / PY) & 0o111
    assert artifact_status(cfg, PY).label == "revoked"
    assert json.loads(lib(cfg).manifest_file.read_text())["artifacts"] == []


def test_interrupted_supersession_finishes(cfg, monkeypatch, tmp_path):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    t = tmp_path / "again.md"
    t.write_text(POLYGLOT.read_text().replace('print(f"{used / total:.0%} used")',
                                              'print(f"{used / total:.1%} used")'))
    compile_transcript(cfg, t, compiled_at="2026-10-20T12:00:00.000+00:00")
    new = "scripts/" + next(p.name for p in (lib(cfg).drafts / "scripts").glob("disk_audit_python?*.py"))
    ready(cfg, new)
    interrupt(monkeypatch, "_withdraw")              # after both approvals, before anything moves
    with pytest.raises(KeyboardInterrupt):
        approve_artifact(cfg, new, supersedes=PY)
    monkeypatch.undo()
    old_pub = publications(cfg)[0]
    result = reproject_library(cfg)
    assert sorted(actions(result)) == sorted([
        ("withdraw", old_pub["id"]),
        ("write", rel(cfg, "approved", new)), ("remove", rel(cfg, "drafts", new)),
        ("write", rel(cfg, "superseded", PY)), ("remove", rel(cfg, "approved", PY))])
    assert publications(cfg)[0]["publication_state"] == "withdrawn"
    assert publications(cfg)[0]["withdrawal_reason"].startswith("superseded by rev_")
    assert artifact_status(cfg, PY).label == "superseded"
    assert artifact_status(cfg, new).label == "approved-unverified"
    assert [a["ref"] for a in json.loads(lib(cfg).manifest_file.read_text())["artifacts"]] == [new]


def test_supersession_interrupted_between_the_moves(cfg, monkeypatch, tmp_path):
    approve(cfg, PY)
    t = tmp_path / "again.md"
    t.write_text(POLYGLOT.read_text().replace('print(f"{used / total:.0%} used")',
                                              'print(f"{used / total:.1%} used")'))
    compile_transcript(cfg, t, compiled_at="2026-10-20T12:00:00.000+00:00")
    new = "scripts/" + next(p.name for p in (lib(cfg).drafts / "scripts").glob("disk_audit_python?*.py"))
    ready(cfg, new)
    interrupt(monkeypatch, "_move", after=1)          # new file written, old one not moved
    with pytest.raises(KeyboardInterrupt):
        approve_artifact(cfg, new, supersedes=PY)
    monkeypatch.undo()
    with pytest.raises(ProjectionMismatchError):
        artifact_status(cfg, PY)                      # WP5b's known window
    result = reproject_library(cfg)
    assert actions(result) == [("write", rel(cfg, "superseded", PY)),
                               ("remove", rel(cfg, "approved", PY))]
    assert artifact_status(cfg, PY).superseded_by == artifact_status(cfg, new).revision_id


def test_modes_are_corrected(cfg):
    approve(cfg, PY)
    approve(cfg, SH)
    revoke_artifact(cfg, SH, reason="retired")
    (lib(cfg).approved / PY).chmod(0o644)
    (lib(cfg).revoked / SH).chmod(0o755)
    out = reproject_library(cfg)
    assert sorted(actions(out)) == [("chmod", rel(cfg, "approved", PY)),
                                    ("chmod", rel(cfg, "revoked", SH))]
    assert mode(lib(cfg).approved / PY) == 0o755 and mode(lib(cfg).revoked / SH) == 0o644


# --------------------------------------------------------------------------
# Refusals: nothing is written
# --------------------------------------------------------------------------
def _refuses(cfg: SoloctlConfig, error: type[Exception], match: str) -> None:
    before = tree(lib(cfg).root)
    with pytest.raises(error, match=match):
        reproject_library(cfg)
    assert tree(lib(cfg).root) == before


def test_hand_edited_projection_is_refused(cfg):
    out = approve(cfg, PY)
    out.projection.write_text(out.projection.read_text() + "# my tweak\n")
    _refuses(cfg, ProjectionMismatchError, "isn't soloctl's copy")


def test_stale_label_with_an_edited_body_is_refused(cfg, monkeypatch):
    out = approve(cfg, PY)
    interrupt(monkeypatch, "atomic_write_bytes")
    with pytest.raises(KeyboardInterrupt):
        confirm_artifact(cfg, PY)
    monkeypatch.undo()
    out.projection.write_text(out.projection.read_text().replace("used", "USED"))
    _refuses(cfg, ProjectionMismatchError, "isn't soloctl's copy")


def test_a_copy_naming_another_revision_is_refused(cfg):
    """This revision's own bytes, but a review line naming a different
    revision: the bytes are consistent with the line they carry, so only
    the revision check refuses it."""
    a = approve(cfg, PY)
    b = approve(cfg, SQL)
    content = (lib(cfg).root / "canonical" / "artifact-compiler" / "revisions" / a.revision_id
               / "content" / PY).read_bytes()
    a.projection.write_bytes(render_projection(
        content, review_value("approved-unverified", b.revision_id)))
    _refuses(cfg, ProjectionMismatchError, "isn't soloctl's copy")


@pytest.mark.parametrize("folder", ["approved", "revoked", "superseded"])
def test_unexplained_files_are_refused(cfg, folder):
    approve(cfg, PY)
    (lib(cfg).artifacts / folder / "scripts" / "stray.sh").write_text("echo\n")
    _refuses(cfg, ProjectionMismatchError, "can't explain")


def test_unexplained_prompt_projection_is_refused(cfg):
    (lib(cfg).approved / "prompts" / "x.md").write_text("x\n")
    _refuses(cfg, ProjectionMismatchError, "can't explain")


def test_a_draft_that_differs_from_the_revision_is_refused(cfg):
    out = approve(cfg, PY)
    (lib(cfg).drafts / PY).write_text("# compiled:    other\nprint(1)\n")
    _refuses(cfg, ProjectionMismatchError, "isn't soloctl's copy")
    assert out.projection.is_file()


def test_a_symlink_is_refused(cfg, tmp_path):
    out = approve(cfg, PY)
    target = tmp_path / "elsewhere.py"
    target.write_bytes(out.projection.read_bytes())
    out.projection.unlink()
    out.projection.symlink_to(target)
    _refuses(cfg, ProjectionMismatchError, "isn't a regular file")


def test_two_approvals_for_one_ref_are_refused(cfg):
    approve(cfg, PY)
    port = SoloctlArtifactPort(cfg.library_root)
    made = port.create_script_revision({
        "created_by": ACTOR, "idempotency_key": "dup", "title": "dup", "content_path": PY,
        "content": "# review:      DRAFT — not executable until `soloctl lib approve`\n",
        "verification_state": "passed"}).value
    port.approve_revision({"created_by": ACTOR, "idempotency_key": "dup-apr",
                           "revision_id": made["revision"]["id"]})
    _refuses(cfg, RecordStateError, "both have an approval")


def test_a_withdrawal_needs_the_actor_and_writes_nothing_without_it(cfg, monkeypatch):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    interrupt(monkeypatch, "_withdraw")
    with pytest.raises(KeyboardInterrupt):
        revoke_artifact(cfg, PY, reason="retired")
    monkeypatch.undo()
    no_actor = replace(cfg, operator_actor_id=None)
    dry = reproject_library(no_actor, dry_run=True)        # a dry run needs no actor
    assert [s.action for s in dry.steps] == ["withdraw", "write", "remove"]
    before = tree(lib(cfg).root)
    with pytest.raises(MissingOperatorActorError):
        reproject_library(no_actor)
    assert tree(lib(cfg).root) == before


def test_without_withdrawals_no_actor_is_needed(cfg):
    out = approve(cfg, PY)
    out.projection.unlink()
    assert reproject_library(replace(cfg, operator_actor_id=None)).steps


# --------------------------------------------------------------------------
# Dry run, manifest, records
# --------------------------------------------------------------------------
def test_dry_run_writes_nothing_and_matches_the_real_run(cfg, monkeypatch):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    interrupt(monkeypatch, "_withdraw")
    with pytest.raises(KeyboardInterrupt):
        revoke_artifact(cfg, PY, reason="retired")
    monkeypatch.undo()
    before = tree(lib(cfg).root)
    dry = reproject_library(cfg, dry_run=True)
    assert tree(lib(cfg).root) == before and dry.dry_run and dry.manifest is None
    real = reproject_library(cfg)
    assert real.steps == dry.steps


def test_reproject_writes_no_record_except_a_withdrawal(cfg):
    out = approve(cfg, PY)
    confirm_artifact(cfg, PY)
    canonical = lib(cfg).root / "canonical"
    before = tree(canonical)
    out.projection.unlink()
    reproject_library(cfg)
    assert tree(canonical) == before


def test_manifest_is_rebuilt_and_checks_clean(cfg):
    out = approve(cfg, PY)
    confirm_artifact(cfg, PY)
    out.projection.write_bytes(out.projection.read_bytes())    # no change
    os.chmod(out.projection, 0o644)
    catalog.build_manifest(cfg)
    result = reproject_library(cfg)
    assert result.manifest.written and catalog.check_manifest(cfg).up_to_date


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _invoke(cfg: SoloctlConfig, monkeypatch, *args: str):
    monkeypatch.chdir(cfg.library_root.parent)
    (cfg.library_root.parent / "soloctl.toml").write_text(f'operator_actor_id = "{ACTOR}"\n')
    return CliRunner().invoke(cli.app, [*args, "--library", str(cfg.library_root)])


def test_cli_reproject(cfg, monkeypatch):
    out = approve(cfg, PY)
    out.projection.unlink()
    r = _invoke(cfg, monkeypatch, "lib", "reproject", "--dry-run")
    assert r.exit_code == 0 and "dry run: nothing written" in r.output
    assert "write" in r.output and not out.projection.exists()
    r = _invoke(cfg, monkeypatch, "lib", "reproject")
    assert r.exit_code == 0 and out.projection.is_file() and "manifest:     rebuilt" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "reproject")
    assert r.exit_code == 0 and "already match the records" in r.output
    out.projection.write_text("edited\n")
    r = _invoke(cfg, monkeypatch, "lib", "reproject")
    assert r.exit_code == 1 and "isn't soloctl's copy" in r.output


def test_cli_reproject_exits_8_when_the_manifest_cannot_be_rebuilt(cfg, monkeypatch):
    out = approve(cfg, PY)
    out.projection.unlink()

    def broken(config):
        raise RecordStateError("simulated")
    monkeypatch.setattr(catalog, "render_manifest", broken)
    r = _invoke(cfg, monkeypatch, "lib", "reproject")
    assert r.exit_code == cli.EXIT_MANIFEST_NOT_REBUILT, r.output
    assert out.projection.is_file()
