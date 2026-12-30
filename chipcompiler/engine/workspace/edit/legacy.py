"""Versioned geometry operations for workspaces saved before ECCDB."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.tools.ecc.bindings import schema_kwargs
from chipcompiler.tools.ecc.thumbnail import save_placement_preview


@dataclass
class LegacyGeometry:
    """Adapt the old module-level geometry API inside the edit worker."""

    ecc: Any

    def init_config(self, config, output, feature):
        return self.ecc.db_init(config_path=config, output_path=output, feature_path=feature)

    def init_techlef(self, path):
        return self.ecc.tech_lef_init(path)

    def init_lefs(self, paths):
        return self.ecc.lef_init(lef_paths=paths)

    def read_def(self, path):
        return self.ecc.def_init(def_path=path)

    def def_save(self, path):
        return self.ecc.def_save(def_name=path)

    def layout_edit_inspect(self):
        return json.loads(self.ecc.layout_edit_inspect())

    def layout_edit_apply(self, patch, *, dry_run=False, geometry_schema_version=None):
        apply = self.ecc.layout_edit_apply
        kwargs = schema_kwargs(apply, "geometry_schema_version", geometry_schema_version)
        return json.loads(apply(json.dumps(patch), dry_run=dry_run, snap_to_grid=True, **kwargs))

    def geometry_snapshot_save(
        self, output_dir, *, schema_version, thumbnail_path, clock_tree_stage, clock_tree_graph=None
    ):
        save = self.ecc.geometry_snapshot_save
        kwargs = schema_kwargs(save, "schema_version", schema_version)
        thumbnail = getattr(self.ecc, "thumbnail_save", None)
        if thumbnail_path and not callable(thumbnail):
            kwargs["thumbnail_path"] = thumbnail_path
        if clock_tree_stage is not None:
            kwargs["clock_tree_stage"] = clock_tree_stage
        if clock_tree_graph is not None:
            kwargs["clock_tree_graph"] = clock_tree_graph
        saved = save(output_dir=output_dir, **kwargs)
        if saved and thumbnail_path:
            if callable(thumbnail):
                thumbnail(thumbnail_path)
            save_placement_preview(Path(output_dir), Path(thumbnail_path))
        return saved
