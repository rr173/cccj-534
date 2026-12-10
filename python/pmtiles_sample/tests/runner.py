"""Tiny dependency-free test runner (no pytest is installed in this env)."""

from __future__ import annotations

import os
import sys
import traceback
from typing import Callable

# Make both the package and the test-local helper modules importable when
# the interpreter runs in isolated (-I) mode.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for path in (_ROOT, _HERE):
    if path not in sys.path:
        sys.path.insert(0, path)


def run(test_modules: list[str]) -> int:
    failures = 0
    total = 0
    for module_name in test_modules:
        module = __import__(module_name, fromlist=["*"])
        for name in sorted(dir(module)):
            if not name.startswith("test_"):
                continue
            func: Callable = getattr(module, name)
            if not callable(func):
                continue
            total += 1
            try:
                func()
            except Exception:  # noqa: BLE001 - report every failure
                failures += 1
                print(f"FAIL {module_name}.{name}")
                traceback.print_exc()
            else:
                print(f"PASS {module_name}.{name}")
    print(f"\n{total - failures}/{total} tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
