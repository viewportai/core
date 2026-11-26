"""``viewportai.core.matcher`` exports the same objects as the package root."""

from __future__ import annotations

import viewportai.core as root
from viewportai.core import matcher


def test_same_exports_as_the_root() -> None:
    assert matcher.__all__
    for name in matcher.__all__:
        assert getattr(matcher, name) is getattr(root, name)
