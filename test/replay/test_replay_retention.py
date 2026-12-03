import os

from chipcompiler.replay.retention import prune_completed
from chipcompiler.replay.storage import atomic_json


def test_cleanup_retains_current_previous_and_external_links(tmp_path):
    root = tmp_path / "replay"
    for i, status in enumerate(["complete", "diagnostic_only", "complete", "complete", "sealed"]):
        name = f"{i:032x}"
        path = root / "attempts" / name / "manifest.json"
        atomic_json(path, {"status": status, "attempt_id": name})
        os.utime(path, ns=(i + 1, i + 1))
    atomic_json(root / "manifest.json", {"status": "complete", "attempt_id": f"{3:032x}"})
    external = tmp_path / "external"
    external.mkdir()
    (root / "attempts" / f"{5:032x}").symlink_to(external, target_is_directory=True)
    bad = root / "attempts" / f"{6:032x}" / "manifest.json"
    bad.parent.mkdir()
    bad.write_text("{")
    retired = root / ".retired" / f"{7:032x}"
    retired.mkdir(parents=True)
    for i, status in [(8, "recording"), (9, "unavailable")]:
        atomic_json(
            root / "attempts" / f"{i:032x}" / "manifest.json",
            {"status": status, "attempt_id": f"{i:032x}"},
        )
    for i in (2, 3, 4, 10):
        (root / "attempts" / f"{i:032x}" / "capture").mkdir(parents=True)
    atomic_json(root / "attempts" / f"{11:032x}" / "manifest.json", [])
    atomic_json(
        root / "attempts" / f"{12:032x}" / "manifest.json",
        {"attempt_id": "wrong", "status": "complete"},
    )
    prune_completed(root)
    assert not list((root / "attempts").glob("*/capture"))
    assert sorted(p.name for p in (root / "attempts").iterdir()) == [f"{i:032x}" for i in [2, 3, 5]]
    assert external.is_dir()
    assert list((root / ".retired").iterdir()) == []


def test_symlinked_attempt_root_is_never_pruned(tmp_path):
    root = tmp_path / "replay"
    atomic_json(root / "manifest.json", {"status": "complete", "attempt_id": "current"})
    external = tmp_path / "external"
    for i in range(3):
        name = f"{i:032x}"
        atomic_json(external / name / "manifest.json", {"status": "complete", "attempt_id": name})
    (root / "attempts").symlink_to(external)
    prune_completed(root)
    assert len(list(external.iterdir())) == 3


def test_symlinked_replay_root_is_never_pruned(tmp_path):
    external = tmp_path / "external"
    for i in range(3):
        name = f"{i:032x}"
        atomic_json(
            external / "attempts" / name / "manifest.json",
            {
                "status": "complete",
                "attempt_id": name,
            },
        )
    atomic_json(external / "manifest.json", {"status": "complete", "attempt_id": f"{2:032x}"})
    root = tmp_path / "replay"
    root.symlink_to(external, target_is_directory=True)

    prune_completed(root)

    assert len(list((external / "attempts").iterdir())) == 3
    assert not (external / ".retired").exists()


def test_retired_cleanup_continues_after_a_busy_directory(tmp_path, monkeypatch):
    import errno

    from chipcompiler.replay import retention as replay_retention

    root = tmp_path / "replay"
    atomic_json(root / "manifest.json", {"status": "complete", "attempt_id": "current"})
    (root / "attempts").mkdir()
    for i in range(2):
        (root / ".retired" / f"{i:032x}").mkdir(parents=True)
    deleted = []
    rmtree = replay_retention.shutil.rmtree

    def delete(path):
        deleted.append(path.name)
        assert path.name.startswith(".deleting-")
        if len(deleted) == 1:
            # A competing pruner must leave both claimed directories alone.
            prune_completed(root)
            raise OSError(errno.EBUSY, "busy")
        rmtree(path)

    monkeypatch.setattr(replay_retention.shutil, "rmtree", delete)
    prune_completed(root)
    assert len(deleted) == 2
    assert len(list((root / ".retired").iterdir())) == 1
    prune_completed(root)
    assert len(deleted) == 3
    assert not list((root / ".retired").iterdir())
