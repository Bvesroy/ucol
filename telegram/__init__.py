"""Telegram gateway package for the Phase 1 personal AI agent runtime."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path
from pkgutil import extend_path

__path__ = extend_path(__path__, __name__)


def _bootstrap_python_telegram_bot() -> None:
    """Expose python-telegram-bot symbols if installed alongside this local package."""
    local_root = os.path.abspath(str(Path(__file__).resolve().parent.parent))
    search_paths = [
        p for p in sys.path if os.path.abspath(p or ".") != local_root
    ]
    spec = importlib.machinery.PathFinder.find_spec("telegram", search_paths)
    if spec is None or spec.loader is None:
        return
    if spec.origin and Path(spec.origin).resolve() == Path(__file__).resolve():
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for attr in dir(module):
        if not attr.startswith("__"):
            globals().setdefault(attr, getattr(module, attr))


_bootstrap_python_telegram_bot()
