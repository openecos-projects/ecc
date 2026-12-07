import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.flow.options import skip_display_plots_requested
from chipcompiler.data.parameter import Parameters
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.workspace.parameters import set_workspace_param


@pytest.mark.parametrize("stored", [{}, {"skip_display_plots": False}])
def test_old_workspaces_keep_display_plots(tmp_path, stored):
    workspace = Workspace(directory=tmp_path, parameters=Parameters(data=stored))
    assert not skip_display_plots_requested(workspace)
    schema = lookup_schema("flow.skip_display_plots")
    assert schema is not None
    set_workspace_param(workspace, schema, value=True)
    assert skip_display_plots_requested(workspace)
