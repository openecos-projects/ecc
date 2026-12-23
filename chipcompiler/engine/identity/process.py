"""Optional run-start evidence for the bound process and ordered STA models.

Only the controller's PDK binding authorizes external reads. A stored workspace
can name a model but cannot add a file to the standard release catalog. These
identities describe inputs at launch, not a tool's subsequent use of them.
"""

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from chipcompiler.analysis.quality.comparison.provenance import digest
from chipcompiler.analysis.quality.files import MIB, ArtifactTree
from chipcompiler.analysis.quality.reader import identifier
from chipcompiler.data.pdk.builtins import PDK_ICS55
from chipcompiler.data.pdk.profile_catalog import CCS, NLDM, SCHEMA
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.data.workspace.sta_liberty import validate_liberty_groups
from chipcompiler.project.config import resolve_env_pdk_root
from chipcompiler.utility.json import finite_number

# Verification budgets, independent of the physical design. Stream each
# distinct file once, including any Liberty shared with synthesis.
_INPUT_LIMIT = 2 * 1024 * MIB
_MAX_GROUPS = 16
_MAX_MODELS = 32
_CATALOG = frozenset(path for group in (*NLDM.values(), *CCS.values()) for path in group)


class _Inputs(ArtifactTree):
    """Use descriptor-relative reads from / so parent symlinks are rejected too."""

    def __init__(self):
        super().__init__(Path("/"))
        self.remaining = _INPUT_LIMIT
        self.hashes: dict[Path, str] = {}

    @contextmanager
    def _open(self, relative: Path, limit: int) -> Iterator[BinaryIO]:
        with super()._open(relative, min(self.remaining, limit)) as stream:
            stamp = os.fstat(stream.fileno())
            if stamp.st_nlink != 1 or not 0 < stamp.st_size <= self.remaining:
                raise ValueError("Unverifiable input")
            self.remaining -= stamp.st_size
            yield stream

    def metadata(self, path: Path) -> bytes:
        value = self.read_bytes(path.relative_to(self.path), limit=MIB)
        if not value:
            raise ValueError("Missing or untrusted metadata")
        return value

    def present(self, path: Path) -> bool:
        # An optional manifest appearing or disappearing during verification
        # changes the identity of the release we would have selected.
        relative = path.relative_to(self.path)
        stamp = self._stat(relative)
        self._record(relative, stamp)
        return stamp is not None

    def checksum(self, path: Path) -> str:
        if path not in self.hashes:
            value = self.digest(path.relative_to(self.path), limit=self.remaining)
            if not value:
                raise ValueError("Missing or untrusted view")
            self.hashes[path] = value
        return self.hashes[path]


def _release(files: _Inputs, root: Path) -> tuple[list[str | None], dict[str, str]]:
    # Same layouts as data.pdk.profiles. Restrict reads to the named manifests,
    # never use an entry from a checksum file as an instruction to open a path.
    base = root / "sha256/release-files.sha256"
    ccs = root / "sha256/release-ccs-lib-files.sha256"
    legacy = root / "release-files.sha256"
    active = {path for path in (base, ccs, legacy) if files.present(path)}
    if active not in ({legacy}, {base}, {base, ccs}):
        raise ValueError("Missing or ambiguous release manifests")

    hashes: dict[str, str] = {}
    manifests: list[str | None] = []
    for path in (legacy if legacy in active else base, ccs):
        if path not in active:
            manifests.append(None)
            continue
        raw = files.metadata(path)
        manifests.append(hashlib.sha256(raw).hexdigest())
        for line in raw.decode().splitlines():
            match = re.fullmatch(r"([0-9a-f]{64}) [ *](\S.*)", line)
            if not match or match[2] in hashes:
                raise ValueError("Invalid release manifest")
            entry = Path(match[2])
            if entry.is_absolute() or ".." in entry.parts or entry.as_posix() != match[2]:
                raise ValueError("Invalid release entry")
            hashes[match[2]] = match[1]
    return manifests, hashes


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous configuration")
    return result


def _configuration(files: _Inputs, workspace: Workspace, name: str) -> dict:
    path = workspace_config_paths(workspace.directory)[name]
    if workspace.config.get(name) != path:
        raise ValueError("Configuration outside workspace")
    config = json.loads(files.metadata(path), object_pairs_hook=_unique_object)
    if not isinstance(config, dict):
        raise ValueError("Invalid configuration")
    return config


def _declared_groups(sta: dict, root: Path) -> list[dict]:
    groups = sta["liberty"]
    if not isinstance(groups, list) or not 0 < len(groups) <= _MAX_GROUPS:
        raise ValueError("Missing or excessive Liberty groups")
    validate_liberty_groups(groups)
    allowed = {str(root / path): path.as_posix() for path in _CATALOG}
    declared = []
    remaining = _MAX_MODELS
    for group in groups:
        paths = group["path"]
        if (
            set(group) != {"corner", "temperature", "path"}
            or not identifier(group["corner"])
            or finite_number(group["temperature"]) is None
            or not isinstance(paths, list)
            or not 0 < len(paths) <= remaining
            or len(set(paths)) != len(paths)
        ):
            raise ValueError("Unsupported Liberty declaration")
        remaining -= len(paths)
        declared.append({**group, "path": [allowed[path] for path in paths]})
    # Only attest a complete set of declared models used by the selected
    # signoff scenarios. Unreferenced or ambiguous groups stay unverified.
    scenarios = sta["signoff"]
    if not isinstance(scenarios, list) or not all(isinstance(s, dict) for s in scenarios):
        raise ValueError("Invalid STA scenarios")
    selected = set()
    for scenario in scenarios:
        for corner, names in scenario.items():
            if not isinstance(names, list) or not names or not all(identifier(n) for n in names):
                raise ValueError("Invalid STA scenario")
            selected.add(corner)
    if selected != {g["corner"] for g in declared}:
        raise ValueError("STA scenario mismatch")
    return declared


def _verified(files: _Inputs, workspace: Workspace, root: Path) -> dict:
    marker = files.metadata(root / "VERSION")
    if marker.decode().strip() != SCHEMA:
        return {}
    manifests, published = _release(files, root)
    # The default PDK factory is the authority on technology, cell views and
    # ordering. A workspace's db config may have overridden its in-memory PDK.
    expected = PDK_ICS55(root)
    db = _configuration(files, workspace, "db")["INPUT"]
    if (
        not expected.tech
        or any(
            getattr(workspace.pdk, field) != getattr(expected, field)
            for field in ("tech", "lefs", "libs", "mapping_file")
        )
        or db["tech_lef_path"] != str(expected.tech)
        or db["lef_paths"] != list(map(str, expected.lefs))
        or db["lib_path"] != list(map(str, expected.libs))
    ):
        return {}
    groups = _declared_groups(_configuration(files, workspace, "sta"), root)
    synthesis = [path.relative_to(root).as_posix() for path in expected.libs]
    models = dict.fromkeys(synthesis + [path for group in groups for path in group["path"]])
    if not models.keys() <= published.keys():
        return {}
    views = [expected.tech, *expected.lefs]
    if expected.mapping_file:
        views.append(expected.mapping_file)
    inputs = [(path.relative_to(root).as_posix(), files.checksum(path)) for path in views]
    for path in models:
        if files.checksum(root / path) != published[path]:
            return {}
    if not files.unchanged():
        return {}
    marker_hash = hashlib.sha256(marker).hexdigest()
    return {
        "schema_version": 1,
        "pdk_marker_sha256": marker_hash,
        "pdk_sha256": digest([marker_hash, *manifests, inputs, synthesis]),
        "libraries": [
            {
                "corner": group["corner"],
                "temperature": group["temperature"],
                "paths_sha256": digest(group["path"]),
                "sha256": [published[path] for path in group["path"]],
            }
            for group in groups
        ],
    }


def process_identities(workspace: Workspace) -> dict:
    """Return all verified identities or omit the observation without failing a run."""
    try:
        configured, _ = resolve_env_pdk_root(require_dir=False)
        params = workspace.parameters.data
        if (
            not configured
            or workspace.pdk.config_variant != SCHEMA
            or workspace.pdk.root != Path(configured)
            or params.get("pdk_config")
            or params.get("pdk_overrides")
        ):
            return {}
        return _verified(_Inputs(), workspace, Path(configured))
    except (
        AttributeError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
    ):
        return {}
