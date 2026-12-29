"""Values passed between sealing, publication and cleanup, and their store interface."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .metadata import ArtifactManifest, GenerationHead
from .pins import ReaderPinRegistry


class GenerationStoreProtocol(Protocol):
    """The store state needed while holding the generation lock."""

    step_dir: Path
    step_id: str
    staging_root: Path
    generations_root: Path
    pin_registry: ReaderPinRegistry

    def read_head(self) -> GenerationHead | None: ...


@dataclass(frozen=True)
class CommitResult:
    generation_id: str
    generation_dir: Path
    manifest: ArtifactManifest
    head: GenerationHead


@dataclass(frozen=True)
class SealedAssembly:
    """Writer-isolated assembly directory ready for atomic publish rename into ``gen_fd``."""

    parent_name: str
    parent_fd: int
    parent_inode: tuple[int, int]
    attempt_id: str
    attempt_fd: int
    attempt_id_inode: tuple[int, int]
    manifest: ArtifactManifest
    manifest_sha256: str
    manifest_inode: tuple[int, int]
    sealed_ctimes: dict[str, int]
    created_dirs: tuple[tuple[tuple[str, ...], tuple[int, int]], ...]
