def complete_ics55_pdk_available(pdk_root: str = "", *, release: str | None = None) -> bool:
    """Return true when the selected ICS55 PDK has the integration test inputs."""
    from chipcompiler.data.pdk import PDK_ICS55

    try:
        pdk = PDK_ICS55(pdk_root)
    except ValueError:
        return False
    return (release is None or pdk.version == release) and not pdk.missing_files()
