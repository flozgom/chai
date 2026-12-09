"""Duck-typed conversion of numpy-like values to Python builtins. numpy is never imported."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def to_builtin(value: Any) -> Any:
    """``value.tolist()`` for numpy arrays and scalars (``np.float32(0.5)`` -> ``0.5``,
    ``ndarray`` -> ``list``); any other value is returned unchanged.

    Shared by inference, validation and search so that the three agree on what a numpy value
    is (docs/specs/ingest.md, "Existing tables"; docs/specs/search.md). Mappings are left alone
    even if they define ``tolist``, and a failing ``tolist()`` leaves the value as it was.
    """
    if isinstance(value, (bytearray, Mapping)):
        return value
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        try:
            return tolist()
        except Exception:
            return value
    return value
