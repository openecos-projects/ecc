"""Database initialization when a worker executes a selected step."""

from types import SimpleNamespace

from test.test_engine_rerun import _make_run_flow


class TestInitDbEngineForStep:
    def test_creates_engine_for_the_selected_step(self, monkeypatch, tmp_path):
        from chipcompiler.engine import EngineDB

        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        created = []

        def create_db_engine(self, step):
            created.append(step)
            return True

        monkeypatch.setattr(EngineDB, "create_db_engine", create_db_engine)
        step = flow.workspace_steps[0]

        assert flow.init_db_engine_for_step(step) is True
        assert created == [step]
        assert isinstance(flow.engine_db, EngineDB)

    def test_reuses_initialized_engine(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        engine_db = SimpleNamespace(has_init=lambda: True)
        flow.engine_db = engine_db

        assert flow.init_db_engine_for_step(flow.workspace_steps[0]) is True
        assert flow.engine_db is engine_db

    def test_lec_step_never_initializes_a_native_db(self, tmp_path, monkeypatch):
        from chipcompiler.engine import EngineDB

        # LEC compares netlists and has no ECC DB: explicit reruns
        # (--only lec@cts) must not build one from the LEC workspace.
        flow = _make_run_flow(
            tmp_path, [("lec@cts", "Incomplete")], tools_by_name={"lec@cts": "kepler_formal"}
        )
        created = []

        def create_db_engine(self, step):
            created.append(step)
            return True

        monkeypatch.setattr(EngineDB, "create_db_engine", create_db_engine)

        assert flow.init_db_engine_for_step(flow.workspace_steps[0]) is True
        assert created == []
