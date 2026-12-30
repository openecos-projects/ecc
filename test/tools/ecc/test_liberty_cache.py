"""Liberty state belongs to the native binding, not individual Python wrappers."""

import os
from unittest.mock import Mock, call

import pytest

from chipcompiler.data.types import StepEnum
from chipcompiler.tools.ecc import native_steps, power_multicorner, runner
from chipcompiler.tools.ecc.liberty_cache import (
    ensure_liberty_loaded,
    invalidate_liberty_cache,
    liberty_signature,
)
from chipcompiler.tools.ecc.module import ECCToolsModule
from test.tools.ecc.sta_requests import signoff_step


@pytest.fixture
def libs(tmp_path):
    a, b = tmp_path / "a.lib", tmp_path / "b.lib"
    a.touch()
    b.touch()
    return a, b


def test_signature_tracks_relative_paths_and_file_identity(libs, monkeypatch):
    a, _ = libs
    monkeypatch.chdir(a.parent)
    st = a.stat()
    assert liberty_signature([a.name]) == (
        (str(a), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size),
    )


def test_reloads_after_mtime_change_and_same_size_same_mtime_replacement(loader, libs):
    a, b = libs
    assert ensure_liberty_loaded(loader, [a])
    timestamp = a.stat().st_mtime_ns + 2_000_000_000
    os.utime(a, ns=(timestamp, timestamp))
    assert ensure_liberty_loaded(loader, [a])
    os.utime(b, ns=(timestamp, timestamp))
    b.replace(a)
    assert ensure_liberty_loaded(loader, [a])
    assert loader.lib_init.call_args_list == [call(lib_paths=[a])] * 3


@pytest.mark.parametrize("names", [[], [""], ["a.lib", "missing.lib"]])
def test_uncacheable_loads_displace_the_previous_set(loader, libs, names, monkeypatch):
    a, _ = libs
    monkeypatch.chdir(a.parent)
    assert liberty_signature(names) is None
    requests = [[a], names, names, [a]]
    for paths in requests:
        assert ensure_liberty_loaded(loader, paths)
    assert loader.lib_init.call_args_list == [call(lib_paths=paths) for paths in requests]


def test_native_bindings_have_independent_state(loader, libs):
    a, _ = libs
    other = Mock()
    other.lib_init.return_value = True
    try:
        for native in (loader, other, loader):
            assert ensure_liberty_loaded(native, [a])
        loader.lib_init.assert_called_once_with(lib_paths=[a])
        other.lib_init.assert_called_once_with(lib_paths=[a])
    finally:
        invalidate_liberty_cache(other)


@pytest.mark.parametrize("failure", [False, RuntimeError("load failed")], ids=["false", "raise"])
def test_failed_switch_forgets_previous_set_and_does_not_cache_failure(loader, libs, failure):
    a, b = libs
    loader.lib_init.side_effect = [True, failure, True, failure, True]
    assert ensure_liberty_loaded(loader, [a])
    for retry in (a, b):
        if failure is False:
            assert ensure_liberty_loaded(loader, [b]) is False
        else:
            with pytest.raises(RuntimeError, match="load failed"):
                ensure_liberty_loaded(loader, [b])
        assert ensure_liberty_loaded(loader, [retry])
    assert loader.lib_init.call_args_list == [call(lib_paths=[p]) for p in (a, b, a, b, b)]


@pytest.fixture
def loader():
    binding = Mock(spec=["lib_init"])
    binding.lib_init.return_value = True
    yield binding
    invalidate_liberty_cache(binding)


def test_legacy_loader_reuses_only_matching_order_until_invalidated(loader, libs):
    a, b = libs
    for paths in ([a, b], [a, b], [b, a], [a, b]):
        assert ensure_liberty_loaded(loader, paths)
    invalidate_liberty_cache(loader)
    assert ensure_liberty_loaded(loader, [a, b])
    assert loader.lib_init.call_args_list == [
        call(lib_paths=paths) for paths in ([a, b], [b, a], [a, b], [a, b])
    ]


@pytest.fixture
def eccdb(monkeypatch):
    import sys
    from types import SimpleNamespace

    binding = SimpleNamespace(LIBERTY_CACHE=True, clear_liberty_cache=Mock())
    monkeypatch.setitem(sys.modules, "ecc_tools_bin.ecc_py", SimpleNamespace(eccdb=binding))
    return binding


def test_module_close_and_explicit_invalidation_clear_native_cache(eccdb, libs):
    module = ECCToolsModule(Mock())
    assert ensure_liberty_loaded(module, libs)
    eccdb.clear_liberty_cache.assert_not_called()
    module.close()
    invalidate_liberty_cache(None)
    assert eccdb.clear_liberty_cache.call_args_list == [call(), call()]
    eccdb.LIBERTY_CACHE = False
    invalidate_liberty_cache(module)
    assert eccdb.clear_liberty_cache.call_count == 2


@pytest.mark.parametrize(("capable", "reuse"), [(True, True), (True, False), (False, True)])
def test_sta_and_power_forward_ordered_liberty_and_gate_reuse(
    eccdb, libs, tmp_path, monkeypatch, capable, reuse
):
    eccdb.LIBERTY_CACHE = capable
    monkeypatch.setattr(native_steps, "publish_sta_artifacts", Mock())
    native = Mock()
    module = ECCToolsModule(native)
    a, b = libs
    module.run_timing(
        work_dir=tmp_path / "work",
        report_dir=tmp_path / "report",
        feature_dir=tmp_path / "feature",
        lib_paths=[a],
        min_lib_paths=[b],
        reuse_liberty=reuse,
    )
    module.init_pw(tmp_path, lib_paths=[a, b], reuse_liberty=reuse)
    module.run_pw()
    sta = native.run_sta.call_args.args[1]
    assert sta["min_lib_paths"] == [str(b)]
    for options in (sta, native.run_pw.call_args.kwargs["options"]):
        assert options["liberty_files"] == [str(a), str(b)]
        assert options.get("reuse_liberty") is (True if capable and reuse else None)


def test_serial_power_reuses_liberty_but_reloads_each_spef(
    eccdb, timing_workspace, tmp_path, monkeypatch
):
    monkeypatch.setattr(power_multicorner, "corner_workers", lambda _: 1)
    step = signoff_step(timing_workspace, StepEnum.POWER_ANALYSIS)
    items = runner.collect_sta_signoff_items(timing_workspace, step)
    nominal = runner.typical_signoff_item(items)
    assert nominal is not None
    other = dict(items[0], liberty_files=nominal["liberty_files"])
    jobs = power_multicorner._prepare_power_jobs(
        timing_workspace, step, [other, nominal], 1, tmp_path / "pw", tmp_path / "corners", ""
    )
    native = Mock()
    module = ECCToolsModule(native)
    native.run_pw.side_effect = [tmp_path / "nominal.tsv", tmp_path / "other.tsv"]
    dataset = power_multicorner._run_corner_analyses(timing_workspace, step, module, jobs, 1)
    assert dataset == tmp_path / "nominal.tsv"
    options = [c.kwargs["options"] for c in native.run_pw.call_args_list]
    assert [(o["reuse_liberty"], o["liberty_files"], o["spef_file"]) for o in options] == [
        (True, nominal["liberty_files"], item["spef_file"]) for item in (nominal, other)
    ]
