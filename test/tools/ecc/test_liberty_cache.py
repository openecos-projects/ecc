"""Liberty state belongs to the native binding, not individual Python wrappers."""

import os
from unittest.mock import Mock, call

import pytest

from chipcompiler.data.types import StepEnum
from chipcompiler.tools.ecc import clock_tree, native_steps, power_multicorner, runner
from chipcompiler.tools.ecc.liberty_cache import (
    ensure_liberty_loaded,
    invalidate_liberty_cache,
    liberty_signature,
)
from chipcompiler.tools.ecc.module import ECCToolsModule
from test.tools.ecc.sta_requests import signoff_step


@pytest.fixture
def module():
    wrapper = ECCToolsModule.__new__(ECCToolsModule)
    wrapper._place_timing_active = False
    wrapper.ecc = Mock()
    wrapper.ecc.lib_init.return_value = True
    wrapper.ecc.init_pw.return_value = True
    wrapper.ecc.init_sta.return_value = True
    yield wrapper
    invalidate_liberty_cache(wrapper.ecc)


@pytest.fixture
def libs(tmp_path):
    a, b = tmp_path / "a.lib", tmp_path / "b.lib"
    a.touch()
    b.touch()
    return a, b


def test_power_reuses_only_current_libraries_across_wrappers(module, libs, tmp_path):
    a, b = libs
    other = ECCToolsModule.__new__(ECCToolsModule)
    other.ecc = module.ecc
    for wrapper, lib in ((module, a), (other, a), (other, b), (module, a)):
        assert wrapper.init_pw(tmp_path, lib_paths=[lib])
    assert module.ecc.lib_init.call_args_list == [call(lib_paths=[lib]) for lib in (a, b, a)]
    assert module.ecc.sdc_init.call_count == module.ecc.init_pw.call_count == 4


def test_init_pw_reloads_spef_even_with_cached_liberty(module, libs, tmp_path):
    a, _ = libs
    module.ecc.spef_init.return_value = True
    for spef in ("typ.spef", "worst.spef"):
        assert module.init_pw(tmp_path, lib_paths=[a], spef_path=spef)
        module.destroy_pw()
    module.ecc.lib_init.assert_called_once_with(lib_paths=[a])
    assert module.ecc.spef_init.call_args_list == [call("typ.spef"), call("worst.spef")]
    assert module.ecc.destroy_pw.call_count == 2


def test_serial_power_reuses_liberty_but_reloads_each_spef(
    module, timing_workspace, tmp_path, monkeypatch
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
    module.ecc.spef_init.return_value = True
    module.ecc.run_pw.side_effect = [tmp_path / "nominal.tsv", tmp_path / "other.tsv"]
    dataset = power_multicorner._run_corner_analyses(timing_workspace, step, module, jobs, 1)
    assert dataset == tmp_path / "nominal.tsv"
    module.ecc.lib_init.assert_called_once_with(lib_paths=nominal["liberty_files"])
    assert module.ecc.spef_init.call_args_list == [
        call(item["spef_file"]) for item in (nominal, other)
    ]
    assert module.ecc.destroy_pw.call_count == 2


def test_sta_includes_ordered_min_libraries_and_shares_state_with_power(
    module, libs, tmp_path, monkeypatch
):
    a, b = libs
    maximum = tmp_path / "max.lib"
    maximum.touch()
    monkeypatch.setattr(native_steps, "publish_sta_artifacts", Mock())
    minima = [[str(a)], [str(a)], [str(a), str(b)], [str(b), str(a)]]
    for paths in minima:
        module.run_timing(
            work_dir=tmp_path / "work",
            report_dir=tmp_path / "report",
            feature_dir=tmp_path / "feature",
            lib_paths=[maximum],
            min_lib_paths=paths,
        )
    assert module.init_pw(tmp_path, lib_paths=[maximum, b, a])
    assert module.ecc.lib_init.call_args_list == [
        call(lib_paths=[maximum, str(a)]),
        call(lib_paths=[maximum, str(a), str(b)]),
        call(lib_paths=[maximum, str(b), str(a)]),
    ]
    assert [c.kwargs["min_lib_paths"] for c in module.ecc.init_sta.call_args_list] == minima


def test_timing_model_reuses_only_matching_max_and_min_libraries(module, libs, tmp_path):
    a, b = map(str, libs)
    other = tmp_path / "other.lib"
    other.touch()
    raw = tmp_path / "timing_characterizer"
    raw.mkdir()
    module.ecc.extract_lib.side_effect = lambda: (raw / "core_max.lib").write_text("model")
    for maximum, minimum in [(a, b), (a, b), (str(other), b), (str(other), a)]:
        module.write_timing_model(
            tmp_path / "core.lib", lib_paths=[maximum], min_lib_paths=[minimum]
        )
    assert module.ecc.lib_init.call_args_list == [
        call(lib_paths=[a, b]),
        call(lib_paths=[str(other), b]),
        call(lib_paths=[str(other), a]),
    ]
    assert module.ecc.extract_lib.call_count == module.ecc.destroy_sta.call_count == 4


def test_signature_tracks_relative_paths_and_file_identity(libs, monkeypatch):
    a, _ = libs
    monkeypatch.chdir(a.parent)
    st = a.stat()
    assert liberty_signature([a.name]) == (
        (str(a), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size),
    )


def test_reloads_after_mtime_change_and_same_size_same_mtime_replacement(module, libs):
    a, b = libs
    assert ensure_liberty_loaded(module.ecc, [a])
    timestamp = a.stat().st_mtime_ns + 2_000_000_000
    os.utime(a, ns=(timestamp, timestamp))
    assert ensure_liberty_loaded(module.ecc, [a])
    os.utime(b, ns=(timestamp, timestamp))
    b.replace(a)
    assert ensure_liberty_loaded(module.ecc, [a])
    assert module.ecc.lib_init.call_args_list == [call(lib_paths=[a])] * 3


@pytest.mark.parametrize("names", [[], [""], ["a.lib", "missing.lib"]])
def test_uncacheable_loads_displace_the_previous_set(module, libs, names, monkeypatch):
    a, _ = libs
    monkeypatch.chdir(a.parent)
    assert liberty_signature(names) is None
    requests = [[a], names, names, [a]]
    for paths in requests:
        assert ensure_liberty_loaded(module.ecc, paths)
    assert module.ecc.lib_init.call_args_list == [call(lib_paths=paths) for paths in requests]


def test_native_bindings_have_independent_state(module, libs):
    a, _ = libs
    other = Mock()
    other.lib_init.return_value = True
    try:
        for native in (module.ecc, other, module.ecc):
            assert ensure_liberty_loaded(native, [a])
        module.ecc.lib_init.assert_called_once_with(lib_paths=[a])
        other.lib_init.assert_called_once_with(lib_paths=[a])
    finally:
        invalidate_liberty_cache(other)


@pytest.mark.parametrize(
    "mutate",
    [
        ECCToolsModule.reset_data,
        ECCToolsModule.close,
        lambda m: m.load_data("snapshot"),
        lambda m: m.update_sta_data_config("db", "work", ["other.lib"], "chip.sdc"),
    ],
    ids=["reset", "close", "load", "sta-config"],
)
def test_database_changes_invalidate_liberty(module, libs, mutate):
    a, _ = libs
    assert ensure_liberty_loaded(module.ecc, [a])
    mutate(module)
    assert ensure_liberty_loaded(module.ecc, [a])
    assert module.ecc.lib_init.call_args_list == [call(lib_paths=[a])] * 2


@pytest.mark.parametrize("failure", [False, RuntimeError("load failed")], ids=["false", "raise"])
def test_failed_switch_forgets_previous_set_and_does_not_cache_failure(
    module, libs, tmp_path, failure
):
    a, b = libs
    module.ecc.lib_init.side_effect = [True, failure, True, failure, True]
    assert module.init_pw(tmp_path, lib_paths=[a])
    for retry in (a, b):
        if failure is False:
            assert module.init_pw(tmp_path, lib_paths=[b]) is False
        else:
            with pytest.raises(RuntimeError, match="load failed"):
                module.init_pw(tmp_path, lib_paths=[b])
        assert module.init_pw(tmp_path, lib_paths=[retry])
    assert module.ecc.lib_init.call_args_list == [call(lib_paths=[p]) for p in (a, b, a, b, b)]


@pytest.mark.parametrize(
    "write",
    [
        lambda m, lib, root: m.prepare_place_timing({"lib": [lib], "sdc": "chip.sdc"}),
        lambda m, lib, root: m.refresh_place_timing({"lib": [lib], "sdc": "chip.sdc"}),
        lambda m, lib, root: m.prepare_placement_metadata({"lib": [lib], "sdc": "chip.sdc"}),
        lambda m, lib, root: m.write_timing_model(root / "out.lib", lib_paths=[str(lib)]),
        lambda m, lib, root: clock_tree._run_ista_clock_graph(
            m,
            sta_config=root / "sta.json",
            liberty_paths=[str(lib)],
            sdc_path=root / "chip.sdc",
            spef_path=root / "chip.spef",
            work_dir=root / "work",
        ),
    ],
    ids=["placement", "refresh", "metadata", "model", "clock"],
)
def test_other_native_writers_invalidate_before_lib_init(module, libs, tmp_path, write):
    a, b = libs
    module.ecc.lib_init.side_effect = [True, RuntimeError("load failed"), True]
    assert ensure_liberty_loaded(module.ecc, [a])
    with pytest.raises(RuntimeError, match="load failed"):
        write(module, b, tmp_path)
    assert ensure_liberty_loaded(module.ecc, [a])
    assert module.ecc.lib_init.call_args_list == [
        call(lib_paths=[a]),
        call(lib_paths=[str(b)]),
        call(lib_paths=[a]),
    ]
