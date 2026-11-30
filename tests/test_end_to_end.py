"""WP5c (roadmap step 24): the MVP definition of done, end to end through
the real CLI, in one library:

  import a ChatGPT export, select one conversation -> compile -> tag and
  collect -> verify -> approve -> confirm -> the manifest lists a runnable
  entry a consumer can launch -> revoke removes it -> delete manifest.json
  and index.json and rebuild them byte-identically.

External tools (bash, shellcheck, python3) are provided on an isolated
PATH: fakes for the checkers, and python3 as a link to this interpreter so
the consumer step can really run the approved script through its launcher."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from soloctl import cli
from soloctl.artifact_port import SoloctlArtifactPort
from soloctl.emitters.base import PLACEHOLDER
from ucc_contracts.ports import EligibilityRequest

ACTOR = "act_01JZ0000000000000000000000"
FENCE = "```"
PY_BODY = 'import sys\nprint("e2e-ok", len(sys.argv))'
ANSWER = (
    "## Disk report\n\n"
    f"{FENCE}python\n{PY_BODY}\n{FENCE}\n\n"
    "## Biggest tables\n\n"
    f"{FENCE}sql\nSELECT relname FROM pg_catalog.pg_statio_user_tables LIMIT 5;\n{FENCE}\n\n"
    "## Cleanup\n\n"
    f"{FENCE}bash\necho cleaning\n{FENCE}\n")


def _conversation(cid: str, title: str, question: str, answer: str) -> dict:
    return {
        "title": title, "create_time": 1751920000.0, "update_time": 1751920100.0,
        "conversation_id": cid, "current_node": "n2",
        "mapping": {
            "n0": {"id": "n0", "message": None, "parent": None, "children": ["n1"]},
            "n1": {"id": "n1", "parent": "n0", "children": ["n2"], "message": {
                "id": "m1", "author": {"role": "user"}, "create_time": 1751920001.0,
                "content": {"content_type": "text", "parts": [question]}}},
            "n2": {"id": "n2", "parent": "n1", "children": [], "message": {
                "id": "m2", "author": {"role": "assistant"}, "create_time": 1751920002.0,
                "content": {"content_type": "text", "parts": [answer]}}},
        },
    }


@pytest.fixture
def workspace(tmp_path, monkeypatch) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("bash", "shellcheck"):
        (bindir / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (bindir / name).chmod(0o755)
    (bindir / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "soloctl.toml").write_text(f'operator_actor_id = "{ACTOR}"\n', encoding="utf-8")
    export = [
        _conversation("conv-other", "Unrelated chat", "Hello?", "Hi there."),
        _conversation("conv-ops", "Disk ops", "Give me tooling to report disk usage.", ANSWER),
    ]
    (tmp_path / "export.json").write_text(json.dumps(export), encoding="utf-8")
    return tmp_path


def run(*args: str, code: int = 0) -> str:
    result = CliRunner().invoke(cli.app, list(args))
    assert result.exit_code == code, f"soloctl {' '.join(args)} -> {result.exit_code}\n{result.output}"
    return result.output


def fill_verify_with(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert f"verify-with: {PLACEHOLDER}" in text
    path.write_text(text.replace(f"verify-with: {PLACEHOLDER}", "verify-with: ran it locally"),
                    encoding="utf-8")


def test_mvp_definition_of_done(workspace):
    library = workspace / "library"
    run("init")

    # 1-3. Import a ChatGPT export, select one conversation, save the transcript.
    listing = run("import", "export.json", "--list")
    assert "conv-ops" in listing and "conv-other" in listing
    run("import", "export.json", "--conversation", "conv-ops")
    (transcript,) = sorted((library / "transcripts").rglob("*.md"))

    # 4-5. Compile to drafts.
    run("compile", str(transcript))
    drafts = library / "artifacts" / "drafts" / "scripts"
    py = next(p.name for p in drafts.glob("*.py"))
    sql = next(p.name for p in drafts.glob("*.sql"))
    sh = next(p.name for p in drafts.glob("*.sh"))
    PY, SQL, SH = f"scripts/{py}", f"scripts/{sql}", f"scripts/{sh}"

    # 6. Tag and collect.
    run("tag", "add", PY, "disk", "report")
    run("collection", "create", "disk-kit", "--title", "Disk kit")
    run("collection", "add", "disk-kit", PY, SQL, SH)

    # 7. Automatic verification, after the operator fills in verify-with.
    for ref in (PY, SQL, SH):
        fill_verify_with(library / "artifacts" / "drafts" / ref)
        run("verify", ref)

    # 8. Approve passing artifacts: manually unverified, nothing runnable yet.
    for ref in (PY, SQL, SH):
        assert "approved-unverified" in run("lib", "approve", ref)
    manifest = json.loads((library / "manifest.json").read_text())
    assert [a["ref"] for a in manifest["artifacts"]] == sorted([PY, SQL, SH])
    assert not any(a["runnable"] for a in manifest["artifacts"])

    # 9. Manually confirm the Python script: published, runnable.
    assert "published:" in run("lib", "confirm", PY)
    run("manifest", "check")
    manifest = json.loads((library / "manifest.json").read_text())
    by = {a["ref"]: a for a in manifest["artifacts"]}
    entry = by[PY]
    assert entry["runnable"] is True and entry["label"] == "approved-verified"
    assert entry["tags"] == ["disk", "report"] and entry["collections"] == ["disk-kit"]
    assert by[SQL]["runnable"] is False and by[SH]["runnable"] is False
    assert manifest["collections"][0]["members"] == [PY, SQL, SH]

    # 10. Consume it through the manifest, as the command center would:
    #     check the hash, then run the launcher with the absolute path.
    eligibility = SoloctlArtifactPort(library).verify_execution_eligibility(EligibilityRequest(
        revision_id=entry["revision_id"], content_hash=entry["content_hash"],
        channel="execution", entrypoint=entry["ref"]))
    assert eligibility.eligible
    target = (library / entry["path"]).resolve()
    assert "sha256:" + hashlib.sha256(target.read_bytes()).hexdigest() == entry["file_sha256"]
    argv = [str(target) if part == "{artifact}" else part for part in entry["launcher"]]
    out = subprocess.run(argv, capture_output=True, text=True, check=True,
                         env={"PATH": os.environ["PATH"]})
    assert out.stdout.strip() == "e2e-ok 1"

    # 11. Revoke it: gone from the manifest, publication withdrawn.
    run("lib", "revoke", PY, "--reason", "replaced by a better report")
    manifest = json.loads((library / "manifest.json").read_text())
    assert PY not in [a["ref"] for a in manifest["artifacts"]]
    assert not any(a["runnable"] for a in manifest["artifacts"])
    assert not SoloctlArtifactPort(library).verify_execution_eligibility(EligibilityRequest(
        revision_id=entry["revision_id"], content_hash=entry["content_hash"],
        channel="execution", entrypoint=entry["ref"])).eligible

    # 12. Rebuild manifest and index entirely from library state.
    run("reindex")
    index = json.loads((library / "index.json").read_text())
    states = {a["ref"]: a["state"] for a in index["artifacts"]}
    assert PY not in states and states[SQL] == states[SH] == "approved-unverified"
    before = {name: (library / name).read_bytes() for name in ("manifest.json", "index.json")}
    for name in before:
        (library / name).unlink()
    run("manifest", "check", code=cli.EXIT_DRIFT)
    run("reindex", "--check", code=cli.EXIT_DRIFT)
    run("manifest", "build")
    run("reindex")
    for name, data in before.items():
        assert (library / name).read_bytes() == data, name
    run("manifest", "check")
    run("reindex", "--check")

    # 13. Step 23: the audit trail. One v1 line per command that changed
    #     something (reads, checks and unchanged builds wrote none), and every
    #     ucc.event — the port's included — has a legacy counterpart: either
    #     the line's own event_id or one of its port event_ids.
    lines = [json.loads(x) for f in sorted((library / "ledger").glob("*.jsonl"))
             for x in f.read_text(encoding="utf-8").splitlines()]
    assert [x["action"] for x in lines] == [
        "transcript.import", "lib.compile", "lib.tag.add", "lib.collection.create",
        "lib.collection.add", "lib.verify", "lib.verify", "lib.verify",
        "lib.approve", "lib.approve", "lib.approve", "lib.confirm", "lib.revoke",
        "lib.reindex", "lib.manifest.build", "lib.reindex"]
    assert {x["status"] for x in lines} == {"ok"}
    linked = {x["links"].get("event_id") for x in lines} | {
        e for x in lines for e in x["links"].get("event_ids", [])}
    events = [json.loads(x) for x in
              (library / "events" / "artifact-compiler.jsonl").read_text().splitlines()]
    assert {e["event_id"] for e in events} <= linked
    instance = json.loads((library / "instance.json").read_text())["instance_id"]
    assert {e["producer"]["instance_id"] for e in events} == {instance}
    assert {e["actor"]["id"] for e in events} == {ACTOR}
    assert len((library / "events.jsonl").read_text().splitlines()) == 1
