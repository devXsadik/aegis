"""Model definitions for the weapon detector experiments (Ultralytics YAML).

    yolov8s-p2-weapon.yaml        E4: extra stride-4 head for 15-40 px weapons
    yolov8s-p2-cbam-weapon.yaml   E8: E4 + CBAM attention before the head

`arch_path("yolov8s-p2-weapon.yaml")` → absolute path; `register_custom_modules()` makes names that
Ultralytics ships but its YAML parser does not import (CBAM) usable in these files.
"""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent


def arch_path(name: str) -> str:
    """A file in this folder by name, else the name unchanged (an Ultralytics built-in such as
    yolov8s-p2.yaml, or a path)."""
    p = HERE / name
    return str(p) if p.is_file() else name


def register_custom_modules() -> None:
    from ultralytics.nn import tasks
    from ultralytics.nn.modules.conv import CBAM, ChannelAttention, SpatialAttention

    for cls in (CBAM, ChannelAttention, SpatialAttention):
        setattr(tasks, cls.__name__, cls)
