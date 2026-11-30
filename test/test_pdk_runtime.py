from test.pdk_runtime import complete_ics55_pdk_available


def test_missing_ics55_pdk_is_unavailable(tmp_path):
    assert complete_ics55_pdk_available(str(tmp_path / "missing")) is False
