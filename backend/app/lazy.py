"""Modules imported on first use, so the backend's start doesn't pay for them.

`asyncssh` (with `cryptography`) takes ~0.1 s to import and is needed only for SSH engines. Use
`from app.lazy import asyncssh` and then `asyncssh.<name>` as with the module itself: the first
attribute read imports it. An `except (..., asyncssh.Error)` is evaluated only when an exception is
being matched, so it doesn't import the module on the normal path.
"""

import importlib
from types import ModuleType


class _Lazy:
    def __init__(self, name: str) -> None:
        self._name = name
        self._module: ModuleType | None = None

    def __getattr__(self, attr: str):
        if self._module is None:
            self._module = importlib.import_module(self._name)
        return getattr(self._module, attr)


asyncssh = _Lazy("asyncssh")
