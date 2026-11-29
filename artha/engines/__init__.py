"""Screening engines for Project Artha.
Exactly two engines are authorized: RESULTS_SURGE and BIG_ORDERS.
Robust loader: tolerates stray whitespace/case in sibling filenames and
exposes the true directory contents if an engine cannot be located.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def _load_engine(canonical: str):
    # 1) Normal import path (works when filenames are byte-exact).
    try:
        return importlib.import_module("." + canonical, __name__)
    except ImportError:
        pass

    # 2) Tolerate malformed sibling filenames (trailing space, case, NBSP).
    target = canonical.lower()
    for fname in sorted(os.listdir(_HERE)):
        low = fname.lower()
        if low.endswith(".py.txt"):
            low = low[:-4]
        if not low.endswith(".py"):
            continue
        stem = low[:-3].strip().replace(" ", "_").replace("\u00a0", "")
        if stem == target:
            path = os.path.join(_HERE, fname)
            spec = importlib.util.spec_from_file_location(
                __name__ + "." + canonical, path
            )
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
            return mod

    raise ImportError(
        "engine {!r} not found in {}; actual files={!r}".format(
            canonical, _HERE, sorted(os.listdir(_HERE))
        )
    )


results_surge = _load_engine("results_surge")
big_orders = _load_engine("big_orders")

__all__ = ["results_surge", "big_orders"]