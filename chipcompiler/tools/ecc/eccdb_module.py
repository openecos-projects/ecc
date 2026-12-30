"""ChipCompiler's native EccDB point-tool and artifact adapter."""

import gzip
import shutil
from collections.abc import Sequence
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.utility import json_read_strict, json_write
from chipcompiler.utility.binary_v3_toc import BUNDLE_DOMAIN, inspect_binary_v3
from chipcompiler.utility.path import (
    FileIdentity,
    PathArg,
    file_identity,
    has_gzip_magic,
    is_gzip_path,
)
from chipcompiler.utility.threads import thread_budget

from .liberty_cache import invalidate_liberty_cache
from .native_steps import NativeSteps
from .native_steps import eccdb_capability as eccdb_capability


def database_type():
    return import_module("ecc_tools_bin.ecc_py").eccdb.Database


def require_design_bundle(path: Path) -> None:
    if inspect_binary_v3(path).domain != BUNDLE_DOMAIN:
        raise ValueError(f"Design loading requires a self-contained Binary v3 bundle: {path}")


class EccDbModule(NativeSteps):
    """Keep one mutable native database alive for the lifetime of a step."""

    def __init__(self, database=None):
        super().__init__()
        self.eccdb_database = database
        self.liberty_files = []
        self.loaded_binary_path: Path | None = None
        self._loaded_file_identity: FileIdentity | None = None
        self._loaded_revision: int | None = None
        self.lefs = []
        self.exclude_cell_names = set()
        self.output_dir: PathArg = ""
        self.feature_dir: PathArg = ""

    @property
    def ecc(self):
        """Expose this session's geometry to the replay capture protocol."""
        return self

    def get_ecc(self):
        """Return the extension owning crash handlers without importing it in the parent."""
        return import_module("ecc_tools_bin.ecc_py")

    @property
    def _db(self):
        if self.eccdb_database is None:
            raise RuntimeError("ECC database is not initialized")
        return self.eccdb_database

    def close(self):
        invalidate_liberty_cache(self)
        self.eccdb_database = None
        self.liberty_files = []
        self._clear_loaded_bundle()

    def _clear_loaded_bundle(self) -> None:
        self.loaded_binary_path = None
        self._loaded_file_identity = None
        self._loaded_revision = None

    def init_config(self, db_config, output_dir, feature_dir):
        self.update_step_paths(output_dir, feature_dir)
        if db_config:
            inputs = json_read_strict(db_config).get("INPUT", {})
            paths = inputs.get("lib_path") or []
            self.liberty_files = [paths] if isinstance(paths, str) else list(paths)

    def update_step_paths(self, output_dir, feature_dir):
        self.output_dir = output_dir
        self.feature_dir = feature_dir

    def init_techlef(self, tech_lef_path):
        self.lefs = [tech_lef_path] if tech_lef_path else []

    def init_lefs(self, lef_paths):
        self.lefs.extend(lef_paths)

    def read_def(self, path):
        path = Path(path)
        with ExitStack() as stack:
            if (
                is_gzip_path(path)
                and path.suffix != ".gz"
                and not eccdb_capability("NATIVE_DEF_GZIP")
                and has_gzip_magic(path)
            ):
                scratch = Path(stack.enter_context(TemporaryDirectory()))
                plain = scratch / path.stem
                with gzip.open(path, "rb") as source, plain.open("wb") as target:
                    shutil.copyfileobj(source, target)
                path = plain
            self.eccdb_database = database_type().open_lef_def(self.lefs, path)
        self._clear_loaded_bundle()
        return True

    def read_verilog(self, verilog, top_module):
        self.eccdb_database = database_type().open_lef_verilog(self.lefs, verilog, top_module)
        self._clear_loaded_bundle()
        return True

    def is_db_data_exists(self, path):
        return bool(path and Path(path).is_file())

    def open_binary_netlist(self, path: Path) -> bool:
        """A partial read view must never qualify for full layout reuse."""
        self.eccdb_database = database_type().open_binary(path, load_mask="netlist_only")
        self._clear_loaded_bundle()
        return True

    def load_data(self, path):
        bundle = Path(path).resolve()
        identity = file_identity(bundle)
        require_design_bundle(bundle)
        database = database_type().open_binary(bundle)
        if file_identity(bundle) != identity:
            raise ValueError(f"Design bundle changed while loading: {bundle}")
        self.eccdb_database = database
        self._loaded_file_identity = identity
        self._loaded_revision = getattr(self.eccdb_database, "revision", None)
        self.loaded_binary_path = bundle
        return True

    def loaded_from_bundle(self, path: Path) -> bool:
        if self._loaded_revision is None or self.loaded_binary_path is None:
            return False
        try:
            bundle = path.resolve()
            if bundle != self.loaded_binary_path:
                return False
            identity = file_identity(bundle)
        except OSError:
            return False
        revision = getattr(self.eccdb_database, "revision", None)
        return identity == self._loaded_file_identity and revision == self._loaded_revision

    def save_data(self, path, *, codec="zlib"):
        if eccdb_capability("NATIVE_THREAD_OVERRIDES"):
            self._db.write_binary(path, codec=codec, compression_threads=thread_budget(default=8))
        else:
            self._db.write_binary(path, codec=codec)
        return True

    def replay_geometry(self) -> str:
        return self._db.replay_geometry()

    def def_save(self, def_path):
        path = Path(def_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not is_gzip_path(path):
            self._db.write_def(path)
            return True
        with TemporaryDirectory(dir=path.parent) as scratch:
            staged = Path(scratch) / path.name
            if eccdb_capability("NATIVE_DEF_GZIP"):
                self._db.write_def(staged)
            else:
                plain = Path(scratch) / path.stem
                self._db.write_def(plain)
                with plain.open("rb") as source, gzip.open(staged, "wb") as target:
                    shutil.copyfileobj(source, target)
            staged.replace(path)
        return True

    def set_exclude_cell_names(self, cell_names):
        self.exclude_cell_names = set(cell_names)

    def verilog_save(self, output_verilog, cell_names=None):
        excluded = self.exclude_cell_names if cell_names is None else set(cell_names)
        self._db.write_verilog(output_verilog, exclude_cell_names=excluded)
        return True

    def gds_save(
        self,
        output_path: PathArg,
        layer_map_path: PathArg,
        *,
        lib_gds_paths: Sequence[PathArg] = (),
    ) -> list[str] | dict[str, list[str]]:
        """Return verified master sets, or only missing names on older writers."""
        if not layer_map_path:
            raise ValueError(
                "PDK layer mapping file is required for GDS export; set pdk.mapping_file"
            )
        if eccdb_capability("GDS_TRANSITIVE_LIBRARY_MERGE") and eccdb_capability(
            "GDS_EXPORT_REPORT"
        ):
            report = self._db.write_gds(
                output_path, layer_map_path, lib_gds_paths, return_report=True
            )
            if "merged_masters" in report:
                return {key: list(report[key]) for key in ("merged_masters", "abstract_masters")}
            return list(report["abstract_masters"])
        self._db.write_gds(output_path, layer_map_path, lib_gds_paths)
        return []

    def write_abstract_lef(self, output_lef_path):
        self._db.write_abstract_lef(output_lef_path)

    def tcl_save(self, output_path):
        self._db.write_macro_tcl(output_path)
        return True

    def feature_sammry(self, json_path):
        return json_write(json_path, self._db.report_summary())

    def report_summary(self, path):
        sections = self._db.report_summary()
        lines = []
        for section, values in sections.items():
            lines.extend((section, *[f"  {key}: {value}" for key, value in values.items()], ""))
        Path(path).write_text("\n".join(lines), encoding="utf-8")

    def feature_eval_map(self, path, bin_cnt_x=256, bin_cnt_y=256):
        # Native EGR owns the routing grid. Keep its working files off the caller's CWD.
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="ecc-eval-map-") as scratch:
            self._db.eval_map(
                json_path=destination, work_dir=Path(scratch), threads=thread_budget(default=1)
            )
        return True

    def feature_step(self, step, json_path):
        if step == "filler":
            return json_write(json_path, {step: self._db.placement_eval()})

    def set_net(self, net_name, net_type):
        if net_type != "CLOCK":
            raise ValueError(f"Unsupported net type: {net_type}")
        return self._db.netlist.mark_clock_net(net_name)

    export_def = def_save
    export_verilog = verilog_save
    export_gds = gds_save

    def apply_route_patch(self, ops):
        return self._db.apply_route_patch(ops)

    def open_place_session(self, options: dict | None = None):
        settings = {"liberty_paths": self.liberty_files, **(options or {})}
        return self.get_ecc().eccdb.PlaceSession(self._db, settings)

    def pydb(self, options: dict | None = None):
        """Export the current placement as a Python table backed by native arrays."""
        return self.open_place_session(options).physical_table()

    def net_pin_names(self, net_name: str) -> list[str]:
        return self._db.net_pin_names(net_name, formatted=True)

    def validate_buffer_insert(
        self, action: dict, instance_name: str, input_net: str, output_net: str
    ) -> dict:
        return self._db.validate_buffer_insert(
            action, instance_name, input_net, output_net, liberty_files=self.liberty_files
        )

    def create_net(self, net_name: str, conn_type: str = "") -> bool:
        return self._db.create_net(net_name, conn_type)

    def delete_net(self, net_name: str) -> bool:
        return self._db.delete_net(net_name)

    def create_inst(
        self,
        inst_name: str,
        cell_master: str,
        coord_x: int = 0,
        coord_y: int = 0,
        orient: str = "N",
        status: str = "PLACED",
    ) -> bool:
        return self._db.create_inst(inst_name, cell_master, coord_x, coord_y, orient, status=status)

    def delete_inst(self, inst_name: str) -> bool:
        return self._db.delete_inst(inst_name)

    def connect_pin_to_net(self, inst_name: str, pin_name: str, net_name: str) -> bool:
        return self._db.connect_pin_to_net(inst_name, pin_name, net_name)


EccModule = EccDbModule
