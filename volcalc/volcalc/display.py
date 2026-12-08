"""How a volume is drawn (shared by the 2D map, the 3D view and PDF reports)."""
from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass
class DisplaySettings:
    vertex_color: str = "#33ff33"
    vertex_radius: int = 40  # 0-100 slider
    line_color: str = "#1f9e3a"
    line_width: int = 25  # 0-100 slider
    show_base: bool = True
    base_color: str = "#33ff33"
    base_shader: str = "Monochrome"
    show_terrain: bool = True
    terrain_color: str = "#ff2a2a"
    terrain_shader: str = "Monochrome"


def display_from_dict(d: dict) -> DisplaySettings:
    known = {f.name for f in fields(DisplaySettings)}
    return DisplaySettings(**{k: v for k, v in (d or {}).items() if k in known})
