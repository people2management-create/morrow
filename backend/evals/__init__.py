"""Offline evaluation harnesses for morrow.

This package deliberately has no import path into ``app`` so evaluation runs
cannot change production behavior or require a running morrow server.
"""

__all__ = ["judge_bench"]
