"""Screening engines for Project Artha.
Exactly two engines are authorized:
- RESULTS_SURGE - quarterly financial results with sudden substantial growth
- BIG_ORDERS - materially large orders relative to annual revenue
"""
from __future__ import annotations
from . import results_surge, big_orders

__all__ = ["results_surge", "big_orders"]