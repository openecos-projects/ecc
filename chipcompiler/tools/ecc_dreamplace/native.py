"""Identify native EccDB handles supplied by DreamPlace callers."""

import importlib


def database_api(database):
    module = type(database).__module__
    if module not in {"ecc_py.eccdb", "ecc_tools_bin.ecc_py.eccdb"}:
        return None
    api = importlib.import_module(module)
    return api if isinstance(database, api.Database) else None
