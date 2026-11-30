"""`library/instance.json` (`soloctl.instance/1`): the library's one
`producer.instance_id` (docs/soloctl-ledger-v1.md §2).

`soloctl init` creates it once — the canonical owner creating its own ID —
and every `ucc.event` this library produces reuses it. Older libraries gain
it on their next `init`. It is never regenerated: an existing file is read
as is, and a corrupt one is refused, not overwritten.

Contract-free: the ID is `act_` + a ULID from `ledger_v1.new_ulid`, the same
form as `ucc_contracts.new_id("act")` (tests/test_ledger_v1.py checks the
two agree).
"""
from __future__ import annotations

import json
import re

from ..errors import MissingInstanceError
from ..ledger_v1 import new_ulid
from .atomic import atomic_write_bytes
from .paths import LibraryPaths

INSTANCE_SCHEMA = "soloctl.instance/1"
INSTANCE_ID_RX = re.compile(r"^act_[0-9A-HJKMNP-TV-Z]{26}$")


def load_instance_id(paths: LibraryPaths) -> str:
    """The library's instance ID. Raises `MissingInstanceError` if the file
    is absent or isn't a valid `soloctl.instance/1` document."""
    path = paths.instance_file
    if not path.is_file():
        raise MissingInstanceError(
            f"no {path}: this library has no producer instance ID for its "
            f"ucc.events. Run 'soloctl init --library {paths.root}' (it is "
            f"idempotent and adds the file). Nothing was written.")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MissingInstanceError(
            f"{path} can't be read as JSON ({exc}); fix or restore it by hand. "
            f"soloctl never replaces an instance ID. Nothing was written.") from exc
    if (not isinstance(document, dict)
            or document.get("schema") != INSTANCE_SCHEMA
            or not isinstance(document.get("instance_id"), str)
            or not INSTANCE_ID_RX.match(document["instance_id"])):
        raise MissingInstanceError(
            f"{path} isn't a {INSTANCE_SCHEMA} document with an `act_` "
            f"instance_id; fix or restore it by hand. soloctl never replaces "
            f"an instance ID. Nothing was written.")
    return str(document["instance_id"])


def ensure_instance(paths: LibraryPaths) -> bool:
    """Create `instance.json` if it is absent; return whether it was
    created. An existing file must be valid (`load_instance_id`)."""
    path = paths.instance_file
    if path.exists() or path.is_symlink():
        load_instance_id(paths)
        return False
    document = {"schema": INSTANCE_SCHEMA, "instance_id": f"act_{new_ulid()}"}
    data = (json.dumps(document, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, data, exist_ok=False)
    return True
