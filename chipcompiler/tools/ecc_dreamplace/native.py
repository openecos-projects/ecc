"""Identify native EccDB handles supplied by DreamPlace callers."""

import sys


def database_api(database):
    module = type(database).__module__
    if module not in {"ecc_py.eccdb", "ecc_tools_bin.ecc_py.eccdb"}:
        return None
    api = sys.modules[module]
    return api if isinstance(database, api.Database) else None
