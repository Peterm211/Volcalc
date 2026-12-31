"""Exclusion areas: parts of the surface to ignore (vehicles, loaders, conveyors, people on a pile).

The surface inside an exclusion area is removed and interpolated linearly from the ground around it, the
same way data voids are filled, so volumes, contours and measurements see the pile without the equipment.
The original surface is kept (`surface.raw`) so exclusions can be changed or removed at any time.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Optional

import numpy as np
from shapely.geometry import Polygon, shape
from shapely.ops import unary_union


@dataclass
class ExclusionArea:
    name: str
    polygon: Polygon
    enabled: bool = True

    def to_dict(self) -> dict:
        return {"name": self.name, "enabled": self.enabled,
                "polygon": [list(map(float, c)) for c in self.polygon.exterior.coords]}

    @classmethod
    def from_dict(cls, d: dict) -> "ExclusionArea":
        p = d["polygon"]
        poly = shape(p) if isinstance(p, dict) else Polygon([tuple(c) for c in p])
        return cls(str(d.get("name") or "Exclusion"), poly, bool(d.get("enabled", True)))


def raw_of(surface):
    """The surface as loaded, without exclusions."""
    return getattr(surface, "raw", None) or surface


def active_union(areas) -> Optional[object]:
    polys = [a.polygon for a in areas or [] if a.enabled and not a.polygon.is_empty]
    return unary_union(polys) if polys else None


def exclusion_mask(surface, areas) -> np.ndarray:
    """True for cells touched by an enabled exclusion area (all touched: equipment edges are removed too)."""
    from rasterio.features import rasterize

    geom = active_union(areas)
    if geom is None:
        return np.zeros(surface.z.shape, bool)
    return rasterize([(geom, 1)], out_shape=surface.z.shape, transform=surface.transform, all_touched=True,
                     fill=0, dtype="uint8").astype(bool)


def apply_exclusions(surface, areas, progress=None):
    """A copy of the (raw) surface with the excluded cells interpolated from their surroundings.

    Returns the raw surface itself when no area is enabled. The copy's `filled_mask` includes the excluded cells
    (so checkpoints there are flagged), its 3D display points inside the areas are dropped, and `excluded`
    holds the mask."""
    from .surface import fill_voids

    raw = raw_of(surface)
    mask = exclusion_mask(raw, areas)
    if not mask.any():
        return raw
    z = raw.z.copy()
    z[mask] = np.nan
    z, _ = fill_voids(z, where=mask, progress=progress)
    filled = mask if raw.filled_mask is None else (raw.filled_mask | mask)
    disp = dict(display_xyz=raw.display_xyz, display_rgb=raw.display_rgb, display_intensity=raw.display_intensity,
                display_class=raw.display_class, display_index=getattr(raw, "display_index", None))
    disp.update(raw.__dict__.get("_display_as_read") or {})  # the points as read: point edits are applied after
    if disp["display_xyz"] is not None and len(disp["display_xyz"]):
        import shapely

        geom = active_union(areas)
        keep = ~shapely.contains_xy(geom, disp["display_xyz"][:, 0], disp["display_xyz"][:, 1])
        for k, v in disp.items():
            if v is not None and len(v) == len(keep):
                disp[k] = v[keep]
    out = dataclasses.replace(raw, z=z, filled_mask=filled, **disp)
    out.__dict__.pop("_bilin", None)
    out.raw = raw
    out.excluded = mask
    out.exclusion_geom = active_union(areas)
    return out


def excluded_area_in(polygon, areas) -> float:
    """Planimetric area of the polygon covered by enabled exclusion areas."""
    geom = active_union(areas)
    if geom is None:
        return 0.0
    return float(polygon.intersection(geom).area)


def read_areas(path: str, name_field: Optional[str] = None, crs=None) -> list:
    """Exclusion areas from a polygon file (GeoJSON, Shapefile, GeoPackage, CSV x,y[,name])."""
    from .io_vector import read_polygons

    return [ExclusionArea(name or f"Exclusion {k}", poly) for k, (name, poly, _props) in
            enumerate(read_polygons(path, target_crs=crs), 1)]
