"""Shared real ECCDB workspace fixtures for route editing."""

import hashlib
from functools import partial

import pytest

from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.engine.workspace.edit import routes, worker
from chipcompiler.engine.workspace.edit.worker import run_worker
from chipcompiler.engine.workspace.lifecycle import (
    read_committed_workspace,
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def route_database():
    native = pytest.importorskip("ecc_tools_bin.ecc_py")
    if not hasattr(native, "eccdb"):
        pytest.skip("requires ECCDB")
    return native.eccdb.Database


@pytest.fixture
def route_case(edit_workspace, tmp_path, monkeypatch, route_database):
    monkeypatch.setattr(worker, "run_worker", run_worker)
    workspace = read_committed_workspace(edit_workspace)
    current = read_engineering_snapshot(workspace)
    create_engineering_snapshot(
        workspace, workspace_id=current["workspaceId"], workspace_revision=1
    )
    lef = tmp_path / "route.lef"
    lef.write_text("""VERSION 5.8 ;
UNITS DATABASE MICRONS 1000 ; END UNITS
LAYER M1
 TYPE ROUTING ;
 DIRECTION HORIZONTAL ;
 PITCH 0.2 ;
 WIDTH 0.1 ;
END M1
MACRO BUF
 CLASS CORE ;
 ORIGIN 0 0 ;
 SIZE 1 BY 1 ;
END BUF
END LIBRARY
""")
    design = tmp_path / "route.def"

    def write(
        path,
        dx=0,
        name="gcd",
        protected=0,
        pdn=0,
        resize=0,
        die="( 0 0 ) ( 20000 20000 )",
        *,
        placed=False,
    ):
        component = "- u BUF + PLACED ( 12000 12000 ) N ;" if placed else ""
        design.write_text(f"""VERSION 5.8 ;
DESIGN {name} ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA {die} ;
COMPONENTS {int(placed)} ;
{component}
END COMPONENTS
NETS 2 ;
- signal + ROUTED M1 ( {1000 + dx} 1000 ) ( {4000 + dx + resize} 1000 ) ;
- protected + FIXED M1 ( {1000 + protected} 3000 ) ( {4000 + protected} 3000 ) ;
END NETS
SPECIALNETS 1 ;
- VDD + USE POWER + ROUTED M1 100 + SHAPE STRIPE ( {6000 + pdn} 1000 ) ( {8000 + pdn} 1000 ) ;
END SPECIALNETS
END DESIGN
""")
        route_database.open_lef_def([lef], design).write_binary(path, codec="none")

    def prepare(step="routing", **kwargs):
        layout = next(edit_workspace.glob(f"*/output/gcd_{step}.def.gz"))
        source = layout.parent / "design.edb"
        staged = layout.parents[1] / ".chip-viewer/layout-edit/commands/bridge-1/routes-7.edb"
        staged.parent.mkdir(parents=True, exist_ok=True)
        write(source, **{k: v for k, v in kwargs.items() if k in {"die", "placed"}})
        write(staged, **kwargs)
        request = dict(
            bridge_id="bridge-1",
            command_id=7,
            source_sha256=digest(source),
            staged_sha256=digest(staged),
        )
        publish = partial(
            routes.publish_routes,
            edit_workspace,
            step,
            request,
            command_id="bridge-1:7",
            expected_revision=1,
        )
        return publish, source, staged, layout, request

    return prepare
