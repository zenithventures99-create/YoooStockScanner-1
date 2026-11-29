"""Screening engines for Project Artha.

Exactly two engines are authorized: RESULTS_SURGE and BIG_ORDERS.

This loader is deliberately defensive about sibling filenames. Files created
through web/mobile editors can acquire invisible Unicode whitespace
(U+2009 THIN SPACE, U+00A0 NBSP, U+200B ZWSP, U+FEFF BOM), which makes a
normal ``from . import big_orders`` fail even though the filename looks
correct in the GitHub UI.

Strategy:
1. Try the normal import (fast path, byte-exact filenames).
2. Otherwise locate the sibling file by a whitespace-insensitive,
   case-insensitive normalized name and load it with an explicit
   SourceFileLoader (so a malformed extension cannot block loading).
3. If still not found, raise an error listing the REAL filenames so the
   true cause is visible in the log.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from importlib.machinery import SourceFileLoader

_HERE = os.path.dirname(os.path.abspath(__file__))

# Characters that must never influence filename matching.
_INVISIBLE = frozenset("\u200b\u200c\u200d\u2060\ufeff\u00ad")


def _normalize(name: str) -> str:
    """Lowercase and remove ALL whitespace + invisible formatting chars."""
    kept = []
    for ch in name:
        if ch.isspace() or ch in _INVISIBLE:
            continue
        kept.append(ch)
    return "".join(kept).lower()


def _load_engine(canonical: str):
    # 1) Fast path: normal, byte-exact submodule import.
    try:
        return importlib.import_module("." + canonical, __name__)
    except ImportError:
        pass

    # 2) Tolerant path: match sibling files by normalized name.
    target = _normalize(canonical)
    try:
        entries = sorted(os.listdir(_HERE))
    except OSError:
        entries = []