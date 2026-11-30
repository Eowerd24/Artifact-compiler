"""WP5c (roadmap steps 21-22): `soloctl.manifest/1` built from the S2-1
records (docs/soloctl-manifest-v1.md), publication in the lifecycle, and
the `soloctl.index/1` search index (docs/soloctl-index-v1.md).

External tools are faked on an isolated PATH, as in test_approval.py."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from soloctl import catalog, cli
from soloctl.approval import (
    approve_artifact, approved_revisions, confirm_artifact, publishes_to_execution,
    revoke_artifact,
)
from soloctl.artifact_port import SoloctlArtifactPort
from soloctl.compiler.compile import compile_transcript
from soloctl.config import SoloctlConfig
from soloctl.emitters.base import PLACEHOLDER
from soloctl.errors import (
    AmbiguousArtifactError, CatalogError, ProjectionMismatchError, RecordRefusedError,
    RecordStateError, RegistryCorruptError,
)
from soloctl.library import manifest as M
from soloctl.library.collections import Collection, add_members, create_collection
from soloctl.library.headers import parse_header
from soloctl.library.index import INDEX_SCHEMA
from soloctl.library.paths import LibraryPaths
from soloctl.library.refs import ArtifactRef, read_compiled_stamp
from soloctl.library.repository import init_library
from soloctl.library.tags import add_tags
from soloctl.verification.service import verify_artifact
from ucc_contracts.ports import EligibilityRequest

POLYGLOT = Path(__file__).parent / "fixtures" / "transcript-polyglot.md"
TS = "2026-10-19T12:00:00.000+00:00"
ACTOR = "act_01JZ0000000000000000000000"
PY, SH, SQL, PS1 = ("scripts/disk_audit_python.py", "scripts/disk-audit.sh",
                    "scripts/largest-tables.sql", "scripts/disk-audit-powershell.ps1")
PROMPT, RUNBOOK = "prompts/summarize-audit.md", "runbooks/disk-full-runbook.md"
SCRIPTS = (PY, SH, SQL, PS1)
ALL = (PROMPT, RUNBOOK, PS1, SH, PY, SQL)


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------
@pytest.fixture
def bindir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    return d


def fake_tool(bindir: Path, name: str, script: str = "exit 0") -> None:
    path = bindir / name
    path.write_text(f"#!/bin/sh\nPATH=/usr/bin:/bin\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def tools(bindir) -> Path:
    """Fake bash, shellcheck and pwsh, so every script kind can pass."""
    for name in ("bash", "shellcheck", "pwsh"):
        fake_tool(bindir, name)
    return bindir


@pytest.fixture
def cfg(tmp_path, tools) -> SoloctlConfig:
    config = SoloctlConfig(library_root=tmp_path / "library", operator_actor_id=ACTOR)
    init_library(config)
    compile_transcript(config, POLYGLOT, compiled_at=TS)
    return config


@pytest.fixture
def cfg_auto(cfg) -> SoloctlConfig:
    """The same library with manual_verification_required = false."""
    return replace(cfg, manual_verification_required=False)


def lib(cfg: SoloctlConfig) -> LibraryPaths:
    return LibraryPaths(cfg.library_root)


def ready(cfg: SoloctlConfig, ref: str) -> None:
    path = lib(cfg).drafts / ref
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(f"verify-with: {PLACEHOLDER}", "verify-with: run it"),
                    encoding="utf-8")
    verify_artifact(cfg, ref, verified_at=TS)


def approve(cfg: SoloctlConfig, ref: str, **kw):
    ready(cfg, ref)
    return approve_artifact(cfg, ref, **kw)


def manifest(cfg: SoloctlConfig) -> dict:
    return json.loads(lib(cfg).manifest_file.read_text(encoding="utf-8"))


def entry(cfg: SoloctlConfig, ref: str) -> dict:
    (found,) = [a for a in manifest(cfg)["artifacts"] if a["ref"] == ref]
    return found


def canonical(cfg: SoloctlConfig) -> Path:
    return lib(cfg).root / "canonical" / "artifact-compiler"


def publications(cfg: SoloctlConfig) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((canonical(cfg) / "publications").glob("*.json"))]


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def eligible(cfg: SoloctlConfig, item: dict) -> bool:
    return SoloctlArtifactPort(cfg.library_root).verify_execution_eligibility(
        EligibilityRequest(revision_id=item["revision_id"], content_hash=item["content_hash"],
                           channel="execution", entrypoint=item["ref"])).eligible


def _recorded(**over) -> M.RecordedArtifact:
    base = dict(
        ref=PY, path=f"artifacts/approved/{PY}", artifact_id="art_x", revision_id="rev_x",
        title=PY, description="d", label="approved-verified",
        approval=M.RecordInfo("apr_x", "t1"), verification=M.RecordInfo("ver_x", "t2"),
        verification_state="passed", verification_scope="manual",
        publication=M.PublicationInfo("pub_x", "execution", "t3"),
        content_hash="sha256:c", entry_sha256="sha256:e", file_sha256="sha256:f",
        disk_sha256="sha256:f",
        content="#!/usr/bin/env python3\n# compiled:    S1\n# risk-flags:  sudo, rm-rf\nx\n")
    base.update(over)
    return M.RecordedArtifact(**base)


# --------------------------------------------------------------------------
# Pure assembly (contract-free)
# --------------------------------------------------------------------------
def test_launcher_table_and_runnable_languages_are_the_spec():
    assert M.RUNNABLE_LANGUAGES == ("bash", "powershell", "python")
    assert dict(M.LAUNCHERS) == {
        "bash": ("bash", "{artifact}"), "python": ("python3", "{artifact}"),
        "powershell": ("pwsh", "-NoProfile", "-NonInteractive", "-File", "{artifact}"),
        "sql": None}
    assert {r: M.language_of(r) for r in SCRIPTS} == {
        PY: "python", SH: "bash", SQL: "sql", PS1: "powershell"}
    assert [publishes_to_execution(r) for r in SCRIPTS] == [True, True, False, True]


@pytest.mark.parametrize("over, reasons", [
    ({}, []),
    ({"ref": SQL}, ["language-not-runnable"]),
    ({"label": "approved-unverified"}, ["manual-verification-required"]),
    ({"publication": None}, ["not-published"]),
    ({"disk_sha256": "sha256:other"}, ["projection-mismatch"]),
    ({"disk_sha256": None}, ["projection-mismatch"]),
    ({"ref": SQL, "label": "approved-unverified", "publication": None, "disk_sha256": None},
     sorted(M.REASON_CODES)),
])
def test_runnable_rule_reports_every_failing_condition_sorted(over, reasons):
    assert M.not_runnable_reasons(_recorded(**over), manual_verification_required=True) == reasons


def test_unverified_is_fine_when_manual_verification_is_not_required():
    item = _recorded(label="approved-unverified")
    assert M.not_runnable_reasons(item, manual_verification_required=False) == []


def test_assembly_filters_stale_tags_and_collection_members():
    a = _recorded()
    other = ArtifactRef(SH, "S1")                                # not listed
    colls = [Collection("zz", "Z", "", (ArtifactRef(PY, "S1"), other)),
             Collection("aa", "A", "x", (ArtifactRef(PY, "OLD"),)),
             Collection("empty", "", "", ())]
    doc = M.assemble_manifest([a], manual_verification_required=True,
                              tags={PY: ("S1", ("disk", "linux"))}, collections=colls)
    (e,) = doc["artifacts"]
    assert e["tags"] == ["disk", "linux"] and e["collections"] == ["zz"]
    assert e["risk_flags"] == ["sudo", "rm-rf"] and e["launcher"] == ["python3", "{artifact}"]
    assert [c["name"] for c in doc["collections"]] == ["aa", "empty", "zz"]
    assert [c["members"] for c in doc["collections"]] == [[], [], [PY]]
    stale = M.assemble_manifest([a], manual_verification_required=True,
                                tags={PY: ("OLD", ("disk",))}, collections=[])
    assert stale["artifacts"][0]["tags"] == []


def test_assembly_refuses_two_entries_for_one_ref():
    with pytest.raises(ValueError):
        M.assemble_manifest([_recorded(), _recorded(revision_id="rev_y")],
                            manual_verification_required=True, tags={}, collections=[])


def test_serialization_is_sorted_indented_with_a_trailing_newline():
    data = M.serialize({"b": 1, "a": {"d": [1], "c": "é"}})
    assert data == '{\n  "a": {\n    "c": "é",\n    "d": [\n      1\n    ]\n  },\n  "b": 1\n}\n'.encode()


def test_header_stamp_agrees_with_refs_for_every_draft(cfg):
    for ref in ALL:
        path = lib(cfg).drafts / ref
        assert parse_header(path.read_text()).compiled == read_compiled_stamp(path) is not None


def test_header_description_and_flags(cfg):
    runbook = parse_header((lib(cfg).drafts / RUNBOOK).read_text())
    assert runbook.risk_flags == ("sudo",) and runbook.description.startswith("Give me")
    assert parse_header((lib(cfg).drafts / PY).read_text()).risk_flags == ()
    text = f"# compiled:    x\n# description: {PLACEHOLDER}\n# risk-flags:  a, b\nbody\n"
    h = parse_header(text)
    assert (h.description, h.risk_flags) == (None, ("a", "b"))
    assert parse_header("x\n# compiled: y\n").compiled is None          # body never counts


# --------------------------------------------------------------------------
# Lifecycle: what is listed, publication, runnable
# --------------------------------------------------------------------------
def test_empty_library_builds_an_empty_manifest(cfg):
    result = catalog.build_manifest(cfg)
    assert result.changed and manifest(cfg) == {
        "schema": "soloctl.manifest/1", "artifacts": [], "collections": [],
        "policy": {"manual_verification_required": True,
                   "runnable_languages": ["bash", "powershell", "python"]}}
    assert not catalog.build_manifest(cfg).changed


def test_approve_lists_an_unverified_unpublished_entry(cfg):
    out = approve(cfg, PY)
    assert out.manifest.written and out.publication_id is None and not publications(cfg)
    e = entry(cfg, PY)
    assert e["label"] == "approved-unverified" and e["publication"] is None
    assert e["runnable"] is False
    assert e["not_runnable_reasons"] == ["manual-verification-required", "not-published"]
    assert e["verification"]["scope"] == "automatic" and e["verification"]["state"] == "passed"


def test_entry_fields_come_from_the_records(cfg):
    ready(cfg, PY)
    verified = (lib(cfg).drafts / PY).read_bytes()
    out = approve_artifact(cfg, PY)
    e = entry(cfg, PY)
    rev = json.loads((canonical(cfg) / "revisions" / out.revision_id / "revision.json").read_text())
    assert (e["artifact_id"], e["revision_id"]) == (out.artifact_id, out.revision_id)
    assert e["title"] == PY and e["path"] == f"artifacts/approved/{PY}"
    assert e["description"] == "Give me tooling to audit disk usage across the fleet."
    assert e["approval"]["id"] == out.approval_id
    assert e["verification"]["id"] == out.verification_id
    assert e["content_hash"] == rev["content_hash"]
    assert e["entry_sha256"] == sha(verified)
    assert e["file_sha256"] == sha((lib(cfg).approved / PY).read_bytes()) != e["entry_sha256"]
    assert e["language"] == "python" and e["launcher"] == ["python3", "{artifact}"]


def test_confirm_publishes_and_makes_it_runnable(cfg):
    approve(cfg, PY)
    out = confirm_artifact(cfg, PY)
    (pub,) = publications(cfg)
    assert out.publication_id == pub["id"] and pub["channel"] == "execution"
    assert pub["publication_state"] == "published" and pub["created_by"] == ACTOR
    e = entry(cfg, PY)
    assert e["runnable"] is True and e["not_runnable_reasons"] == []
    assert e["publication"] == {"id": pub["id"], "channel": "execution",
                                "created_at": pub["created_at"]}
    assert e["label"] == "approved-verified" and e["verification"]["scope"] == "manual"


def test_confirm_twice_keeps_one_publication(cfg):
    approve(cfg, PY)
    first = confirm_artifact(cfg, PY)
    again = confirm_artifact(cfg, PY)
    assert len(publications(cfg)) == 1 and again.publication_id == first.publication_id


def test_confirm_finishes_an_interrupted_publication(cfg, monkeypatch):
    """Crash after the manual verification record, before publishing: the
    re-run publishes without a second verification."""
    approve(cfg, PY)
    import soloctl.approval as A
    monkeypatch.setattr(A, "_publish", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        confirm_artifact(cfg, PY)
    monkeypatch.undo()
    out = confirm_artifact(cfg, PY)
    assert not out.recorded and out.publication_id and entry(cfg, PY)["runnable"]


def test_sql_is_listed_but_never_published_or_runnable(cfg):
    approve(cfg, SQL)
    out = confirm_artifact(cfg, SQL)
    assert out.publication_id is None and not publications(cfg)
    e = entry(cfg, SQL)
    assert e["launcher"] is None and e["runnable"] is False
    assert e["not_runnable_reasons"] == ["language-not-runnable", "not-published"]


def test_drafts_prompts_and_runbooks_are_not_listed(cfg):
    approve(cfg, PY)
    assert [a["ref"] for a in manifest(cfg)["artifacts"]] == [PY]


def test_without_manual_verification_approve_publishes(cfg_auto):
    out = approve(cfg_auto, PY)
    (pub,) = publications(cfg_auto)
    assert out.publication_id == pub["id"]
    m = manifest(cfg_auto)
    assert m["policy"]["manual_verification_required"] is False
    e = entry(cfg_auto, PY)
    assert e["label"] == "approved-unverified" and e["runnable"] is True
    sql = approve(cfg_auto, SQL)
    assert sql.publication_id is None and len(publications(cfg_auto)) == 1
    assert entry(cfg_auto, SQL)["not_runnable_reasons"] == ["language-not-runnable", "not-published"]
    assert confirm_artifact(cfg_auto, PY).publication_id == pub["id"]
    assert len(publications(cfg_auto)) == 1


def test_revoke_removes_the_entry_and_withdraws(cfg):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    out = revoke_artifact(cfg, PY, reason="retired")
    assert out.manifest.written and out.withdrawn_publication_id
    assert manifest(cfg)["artifacts"] == []
    assert publications(cfg)[0]["publication_state"] == "withdrawn"


def test_supersede_lists_only_the_replacement(cfg, tmp_path):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    t = tmp_path / "again.md"
    t.write_text(POLYGLOT.read_text().replace('print(f"{used / total:.0%} used")',
                                              'print(f"{used / total:.1%} used")'))
    compile_transcript(cfg, t, compiled_at="2026-10-20T12:00:00.000+00:00")
    new = next(p.name for p in (lib(cfg).drafts / "scripts").glob("disk_audit_python*.py"))
    out = approve(cfg, f"scripts/{new}", supersedes=PY)
    refs = [a["ref"] for a in manifest(cfg)["artifacts"]]
    assert refs == [f"scripts/{new}"] and out.superseded.withdrawn_publication_id
    assert entry(cfg, f"scripts/{new}")["artifact_id"] == out.artifact_id


# --------------------------------------------------------------------------
# runnable vs ArtifactPort.verify_execution_eligibility
# --------------------------------------------------------------------------
@pytest.mark.parametrize("auto", [False, True], ids=["manual-required", "manual-not-required"])
def test_runnable_agrees_with_port_eligibility_for_every_entry(cfg, auto):
    config = replace(cfg, manual_verification_required=not auto)
    checked = 0

    def agree() -> None:
        nonlocal checked
        for e in manifest(config)["artifacts"]:
            assert e["runnable"] == eligible(config, e), e
            checked += 1

    for ref in SCRIPTS:
        approve(config, ref)
        agree()
    for ref in SCRIPTS:
        confirm_artifact(config, ref)
        agree()
    revoke_artifact(config, SH, reason="retired")
    agree()
    runnable = {e["ref"] for e in manifest(config)["artifacts"] if e["runnable"]}
    assert runnable == {PY, PS1}
    assert checked >= 20


def test_a_withdrawn_publication_is_not_live(cfg):
    """Withdrawn behind soloctl's back while still approved: the entry stays
    listed, shows no publication, and agrees with the port (not eligible)."""
    approve(cfg, PY)
    out = confirm_artifact(cfg, PY)
    SoloctlArtifactPort(cfg.library_root).withdraw_publication({
        "publication_id": out.publication_id, "created_by": ACTOR,
        "idempotency_key": "test-withdraw", "reason": "paused"})
    catalog.build_manifest(cfg)
    e = entry(cfg, PY)
    assert e["publication"] is None and e["not_runnable_reasons"] == ["not-published"]
    assert e["runnable"] is False and not eligible(cfg, e)


def test_runnable_implies_eligible_even_with_a_bad_projection(cfg):
    """The port doesn't see projection files, so a mismatch makes the entry
    not runnable while the port still says eligible: never the reverse."""
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    (lib(cfg).approved / PY).write_text("tampered\n")
    catalog.build_manifest(cfg)
    e = entry(cfg, PY)
    assert e["runnable"] is False and e["not_runnable_reasons"] == ["projection-mismatch"]
    assert eligible(cfg, e)


# --------------------------------------------------------------------------
# Refusals, mismatches, check, rebuild after change
# --------------------------------------------------------------------------
def test_a_projection_mismatch_is_listed_not_refused(cfg):
    approve(cfg, PY)
    approve(cfg, SQL)
    (lib(cfg).approved / PY).write_bytes(b"edited\n")
    (lib(cfg).approved / SQL).unlink()
    catalog.build_manifest(cfg)
    assert "projection-mismatch" in entry(cfg, PY)["not_runnable_reasons"]
    assert "projection-mismatch" in entry(cfg, SQL)["not_runnable_reasons"]


def test_an_unexplained_approved_file_refuses_without_writing(cfg):
    approve(cfg, PY)
    before = tree(lib(cfg).root)
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("echo\n")
    with pytest.raises(ProjectionMismatchError, match="can't explain"):
        catalog.build_manifest(cfg)
    (lib(cfg).approved / "scripts" / "stray.sh").unlink()
    (lib(cfg).approved / "prompts" / "x.md").write_text("x\n")
    with pytest.raises(ProjectionMismatchError):
        catalog.build_manifest(cfg)
    (lib(cfg).approved / "prompts" / "x.md").unlink()
    assert tree(lib(cfg).root) == before


def test_atomic_write_temp_files_are_ignored(cfg):
    approve(cfg, PY)
    (lib(cfg).approved / "scripts" / ".disk_audit_python.py.abc.tmp").write_text("x")
    catalog.build_manifest(cfg)


def test_a_record_failing_validation_refuses_without_writing(cfg):
    out = approve(cfg, PY)
    rev = canonical(cfg) / "revisions" / out.revision_id / "revision.json"
    doc = json.loads(rev.read_text())
    doc["schema_version"] = 99
    rev.write_text(json.dumps(doc))
    before = lib(cfg).manifest_file.read_bytes()
    with pytest.raises(RecordRefusedError, match="validation_error"):
        catalog.build_manifest(cfg)
    assert lib(cfg).manifest_file.read_bytes() == before
    out2 = catalog.rebuild_after_change(cfg)           # a domain error, so it's caught
    assert out2.written is False and out2.removed_stale


def test_a_tampered_revision_content_refuses(cfg):
    out = approve(cfg, PY)
    content = canonical(cfg) / "revisions" / out.revision_id / "content" / PY
    content.write_text("evil\n")
    with pytest.raises(RecordRefusedError, match="content_hash_mismatch"):
        catalog.build_manifest(cfg)


def test_an_odd_verification_state_refuses(cfg):
    out = approve(cfg, PY)
    SoloctlArtifactPort(cfg.library_root).records.record_verification(
        {"revision_id": out.revision_id, "created_by": ACTOR, "verification_state": "pending"})
    with pytest.raises(RecordStateError):
        catalog.build_manifest(cfg)


def test_an_approved_revision_that_is_not_a_scripts_ref_refuses(cfg):
    port = SoloctlArtifactPort(cfg.library_root)
    made = port.create_script_revision({
        "created_by": ACTOR, "idempotency_key": "k1", "title": "t", "content": "echo\n",
        "verification_state": "passed"}).value
    port.approve_revision({"created_by": ACTOR, "idempotency_key": "k2",
                           "revision_id": made["revision"]["id"]})
    with pytest.raises(RecordStateError, match="can't place it"):
        catalog.build_manifest(cfg)


def test_check_detects_drift_and_hand_edits(cfg):
    approve(cfg, PY)
    assert catalog.check_manifest(cfg).up_to_date
    path = lib(cfg).manifest_file
    path.write_text(path.read_text().replace('"runnable": false', '"runnable": true'))
    result = catalog.check_manifest(cfg)
    assert result.present and not result.up_to_date
    path.unlink()
    assert not catalog.check_manifest(cfg).present
    assert not path.exists()                        # check never writes


def test_failed_rebuild_after_a_change_removes_the_stale_manifest(cfg):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    assert entry(cfg, PY)["runnable"]
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("echo\n")
    out = revoke_artifact(cfg, PY, reason="retired")
    assert out.manifest.written is False and out.manifest.removed_stale
    assert "can't explain" in out.manifest.error
    assert not lib(cfg).manifest_file.exists()
    assert (lib(cfg).revoked / PY).is_file()        # the revocation itself happened


def test_tags_and_collections_follow_the_registry(cfg):
    add_tags(cfg, PY, ["disk", "linux"])
    create_collection(cfg, "kit", title="Disk kit")
    create_collection(cfg, "empty")
    add_members(cfg, "kit", [SH, PY, SQL])
    approve(cfg, PY)
    approve(cfg, SQL)
    m = manifest(cfg)
    assert entry(cfg, PY)["tags"] == ["disk", "linux"] and entry(cfg, SQL)["tags"] == []
    assert entry(cfg, PY)["collections"] == ["kit"]
    assert m["collections"] == [
        {"name": "empty", "title": "", "description": "", "members": []},
        {"name": "kit", "title": "Disk kit", "description": "", "members": [PY, SQL]}]
    tags = lib(cfg).tags_file
    tags.write_text(tags.read_text().replace(TS, "2026-01-01T00:00:00.000+00:00"))
    catalog.build_manifest(cfg)
    assert entry(cfg, PY)["tags"] == []


def test_a_corrupt_tag_registry_refuses(cfg):
    approve(cfg, PY)
    lib(cfg).tags_file.write_text("{")
    with pytest.raises(RegistryCorruptError):
        catalog.build_manifest(cfg)


def test_build_writes_atomically(cfg, monkeypatch):
    calls = []
    real = catalog.atomic_write_bytes
    monkeypatch.setattr(catalog, "atomic_write_bytes",
                        lambda path, data, **kw: (calls.append(path), real(path, data, **kw)))
    catalog.build_manifest(cfg)
    catalog.build_index(cfg)
    assert calls == [lib(cfg).manifest_file, lib(cfg).index_file]


def test_rebuild_is_byte_identical(cfg):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    approve(cfg, SQL)
    first = lib(cfg).manifest_file.read_bytes()
    lib(cfg).manifest_file.unlink()
    catalog.build_manifest(cfg)
    assert lib(cfg).manifest_file.read_bytes() == first
    assert b"generated" not in first and b"tool_version" not in first


def test_approved_revisions_needs_no_actor(cfg):
    approve(cfg, PY)
    assert [a.ref for a in approved_revisions(replace(cfg, operator_actor_id=None))] == [PY]


def test_description_absent_when_the_draft_has_the_placeholder(cfg):
    path = lib(cfg).drafts / PY
    text = path.read_text()
    path.write_text(text.replace(
        "# description: Give me tooling to audit disk usage across the fleet.",
        f"# description: {PLACEHOLDER}"))
    approve(cfg, PY)
    assert entry(cfg, PY)["description"] is None


# --------------------------------------------------------------------------
# Search index
# --------------------------------------------------------------------------
def index(cfg: SoloctlConfig) -> dict:
    return json.loads(lib(cfg).index_file.read_text())


def test_index_lists_every_draft_after_compile(cfg):
    catalog.build_index(cfg)
    doc = index(cfg)
    assert doc["schema"] == INDEX_SCHEMA
    assert [a["ref"] for a in doc["artifacts"]] == sorted(ALL)
    by = {a["ref"]: a for a in doc["artifacts"]}
    assert {r: (a["kind"], a["language"], a["state"]) for r, a in by.items()} == {
        PROMPT: ("prompts", "markdown", "draft"), RUNBOOK: ("runbooks", "markdown", "draft"),
        PS1: ("scripts", "powershell", "draft"), SH: ("scripts", "bash", "draft"),
        PY: ("scripts", "python", "draft"), SQL: ("scripts", "sql", "draft")}
    assert by[RUNBOOK]["risk_flags"] == ["sudo"]
    assert all(a["description"].startswith("Give me") for a in by.values())
    assert set(by[PY]) == {"ref", "kind", "language", "state", "description", "tags",
                           "collections", "risk_flags"}


def test_index_states_follow_the_records(cfg):
    add_tags(cfg, PROMPT, ["ops"])
    create_collection(cfg, "kit")
    add_members(cfg, "kit", [PY, RUNBOOK])
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    approve(cfg, SQL)
    approve(cfg, SH)
    revoke_artifact(cfg, SH, reason="retired")
    catalog.build_index(cfg)
    by = {a["ref"]: a for a in index(cfg)["artifacts"]}
    assert SH not in by
    assert (by[PY]["state"], by[SQL]["state"], by[PS1]["state"]) == (
        "approved-verified", "approved-unverified", "draft")
    assert by[PROMPT]["tags"] == ["ops"]
    assert by[PY]["collections"] == by[RUNBOOK]["collections"] == ["kit"]
    tags = lib(cfg).tags_file                  # a stale stamp: left out, as in the manifest
    tags.write_text(tags.read_text().replace(TS, "2026-01-01T00:00:00.000+00:00"))
    catalog.build_index(cfg)
    assert {a["ref"]: a for a in index(cfg)["artifacts"]}[PROMPT]["tags"] == []


def test_reindex_is_deterministic_and_check_detects_drift(cfg):
    catalog.build_index(cfg)
    first = lib(cfg).index_file.read_bytes()
    assert catalog.check_index(cfg).up_to_date and not catalog.build_index(cfg).changed
    approve(cfg, PY)                         # lib commands don't touch the index
    assert lib(cfg).index_file.read_bytes() == first
    assert not catalog.check_index(cfg).up_to_date
    lib(cfg).index_file.unlink()
    catalog.build_index(cfg)
    second = lib(cfg).index_file.read_bytes()
    lib(cfg).index_file.unlink()
    catalog.build_index(cfg)
    assert lib(cfg).index_file.read_bytes() == second


def test_reindex_refuses_strays_and_ambiguity_without_writing(cfg):
    catalog.build_index(cfg)
    before = lib(cfg).index_file.read_bytes()
    stray = lib(cfg).drafts / "scripts" / "notes.sh"
    stray.write_text("echo hi\n")
    with pytest.raises(CatalogError, match="has no `compiled:` header line"):
        catalog.build_index(cfg)
    stray.unlink()
    (lib(cfg).drafts / "scripts" / "Bad Name.sh").write_text("x")
    with pytest.raises(CatalogError):
        catalog.build_index(cfg)
    (lib(cfg).drafts / "scripts" / "Bad Name.sh").unlink()
    (lib(cfg).drafts / "scripts" / ".x.tmp").write_text("x")      # ignored
    catalog.check_index(cfg)
    assert lib(cfg).index_file.read_bytes() == before


def test_reindex_refuses_a_ref_that_is_draft_and_approved(cfg):
    approve(cfg, PY)
    (lib(cfg).drafts / PY).write_bytes((lib(cfg).approved / PY).read_bytes())
    with pytest.raises(AmbiguousArtifactError):
        catalog.build_index(cfg)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _invoke(cfg: SoloctlConfig, monkeypatch, *args: str):
    monkeypatch.chdir(cfg.library_root.parent)
    (cfg.library_root.parent / "soloctl.toml").write_text(f'operator_actor_id = "{ACTOR}"\n')
    return CliRunner().invoke(cli.app, [*args, "--library", str(cfg.library_root)])


def test_cli_manifest_build_and_check(cfg, monkeypatch):
    r = _invoke(cfg, monkeypatch, "manifest", "check")
    assert r.exit_code == cli.EXIT_DRIFT == 9 and "missing" in r.output
    r = _invoke(cfg, monkeypatch, "manifest", "build")
    assert r.exit_code == 0 and "written" in r.output
    r = _invoke(cfg, monkeypatch, "manifest", "build")
    assert r.exit_code == 0 and "unchanged" in r.output
    assert _invoke(cfg, monkeypatch, "manifest", "check").exit_code == 0
    lib(cfg).manifest_file.write_text("{}\n")
    r = _invoke(cfg, monkeypatch, "manifest", "check")
    assert r.exit_code == 9 and "differs" in r.output
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("x")
    r = _invoke(cfg, monkeypatch, "manifest", "build")
    assert r.exit_code == 1 and lib(cfg).manifest_file.read_text() == "{}\n"


def test_cli_lib_commands_rebuild_and_report(cfg, monkeypatch):
    ready(cfg, PY)
    r = _invoke(cfg, monkeypatch, "lib", "approve", PY)
    assert r.exit_code == 0 and "manifest:     rebuilt (1 listed, 0 runnable)" in r.output
    r = _invoke(cfg, monkeypatch, "lib", "confirm", PY)
    assert r.exit_code == 0 and "published:" in r.output and "1 runnable" in r.output
    (lib(cfg).approved / "scripts" / "stray.sh").write_text("x")
    r = _invoke(cfg, monkeypatch, "lib", "revoke", PY, "--reason", "retired")
    assert r.exit_code == cli.EXIT_MANIFEST_NOT_REBUILT == 8, r.output
    assert "could not be rebuilt" in r.output and not lib(cfg).manifest_file.exists()


def test_cli_reindex(cfg, monkeypatch):
    r = _invoke(cfg, monkeypatch, "reindex", "--check")
    assert r.exit_code == 9 and not lib(cfg).index_file.exists()
    r = _invoke(cfg, monkeypatch, "reindex")
    assert r.exit_code == 0 and "6 entries" in r.output
    assert _invoke(cfg, monkeypatch, "reindex", "--check").exit_code == 0


# --------------------------------------------------------------------------
# Boundaries
# --------------------------------------------------------------------------
def test_pure_modules_stay_contract_free():
    edge = {"ucc_contracts", "ucc_events", "artifact_store", "artifact_port",
            "idempotency_store", "idempotent_import", "approval", "catalog"}
    mods = ["soloctl.library.manifest", "soloctl.library.index", "soloctl.library.headers",
            "soloctl.library.tags", "soloctl.library.paths"]
    code = (f"import sys\nfor m in {mods!r}: __import__(m)\n"
            "print(','.join(sorted(m for m in sys.modules "
            f"if set(m.split('.')) & set({sorted(edge)!r}))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, check=True)
    assert out.stdout.strip() == ""


def test_building_writes_no_record(cfg):
    approve(cfg, PY)
    confirm_artifact(cfg, PY)
    before = tree(canonical(cfg))
    events = lib(cfg).ucc_events_file.read_bytes()
    catalog.build_manifest(cfg)
    catalog.check_manifest(cfg)
    catalog.build_index(cfg)
    assert tree(canonical(cfg)) == before
    assert lib(cfg).ucc_events_file.read_bytes() == events
