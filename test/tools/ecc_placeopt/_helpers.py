"""Unit tests for the standalone C++20 ecc-placeopt tool adapter."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from chipcompiler.data import (
    StepEnum,
    Workspace,
)


def _make_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_workspace(
    tmp_path: Path,
    *,
    sizer_cfg: dict[str, Any] | None = None,
    geometry_snapshot: bool = False,
) -> Workspace:
    ws_dir = tmp_path / "ws"
    cfg_dir = ws_dir / "config"
    pdk_dir = tmp_path / "pdk"
    cfg_dir.mkdir(parents=True)
    (pdk_dir / "rc").mkdir(parents=True)
    (pdk_dir / "lib").mkdir(parents=True)

    late_captbl = pdk_dir / "rc" / "late.captbl"
    early_captbl = pdk_dir / "rc" / "early.captbl"
    late_captbl.write_text("CAPTABLE\n", encoding="utf-8")
    early_captbl.write_text("CAPTABLE\n", encoding="utf-8")

    typ_lib = pdk_dir / "lib" / "std_typ.lib"
    min_lib = pdk_dir / "lib" / "std_min.lib"
    sdc_file = pdk_dir / "demo.sdc"
    typ_lib.write_text("library(std_typ) {}\n", encoding="utf-8")
    min_lib.write_text("library(std_min) {}\n", encoding="utf-8")
    sdc_file.write_text("create_clock -period 1.0 [get_ports clk]\n", encoding="utf-8")

    db_json = cfg_dir / "db_ecc.json"
    dp_json = cfg_dir / "dreamplace_ecc.json"
    cts_json = cfg_dir / "cts_ecc.json"
    rt_json = cfg_dir / "routing_ecc.json"
    sizer_json = cfg_dir / "sizer_ecc.json"
    sta_json = cfg_dir / "sta_ecc.json"

    db_json.write_text("{}", encoding="utf-8")
    dp_json.write_text("{}", encoding="utf-8")
    cts_json.write_text("{}", encoding="utf-8")
    rt_json.write_text(
        json.dumps({"RT": {"-bottom_routing_layer": "MET2", "-top_routing_layer": "MET5"}}),
        encoding="utf-8",
    )
    sta_json.write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "rc_corner": "Cworst", "path": [str(typ_lib)]},
                    {"corner": "MIN", "rc_corner": "Cbest", "path": [str(min_lib)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    sizer_payload = (
        sizer_cfg
        if sizer_cfg is not None
        else {
            "captbl": "rc/late.captbl",
            "early_res_captbl": "rc/early.captbl",
            "late_temp_c": 25.0,
            "early_temp_c": -40.0,
            "max_fanout": 32,
            "max_utilization": 0.96,
            "hold_margin": 0.05,
            "dont_use": ["*DEL*", "*X0*"],
            "setup_stage": {"global_routing_rc": {"corner": "TYP/Cworst"}},
            "hold_stage": {
                "global_routing_rc": {
                    "corner": "MIN/Cbest",
                    "layers": {
                        "MET2": {
                            "resistance_ohm_per_um": 0.1,
                            "capacitance_pf_per_um": 0.0001,
                        }
                    },
                    "vias": {},
                }
            },
            "placeopt": {"sta_threads": 4, "rt_threads": 4, "dr_mode": "fresh"},
        }
    )
    sizer_json.write_text(json.dumps(sizer_payload), encoding="utf-8")

    return cast(
        Workspace,
        SimpleNamespace(
            directory=ws_dir,
            design=SimpleNamespace(name="demo_top", top_module="demo_top"),
            pdk=SimpleNamespace(
                root=pdk_dir,
                libs=[typ_lib],
                tech=None,
                lefs=[],
                sdc=sdc_file,
                config_variant="",
            ),
            config={
                "db": db_json,
                "dreamplace": dp_json,
                "sizer": sizer_json,
                StepEnum.CTS.value: cts_json,
                StepEnum.ROUTING.value: rt_json,
                StepEnum.STA.value: sta_json,
            },
            flow=SimpleNamespace(read_only=False, data={"steps": []}, steps=lambda: []),
            parameters=SimpleNamespace(
                data={} if geometry_snapshot else {"geometry": {"snapshot": False}},
                path=None,
            ),
            options={},
        ),
    )
