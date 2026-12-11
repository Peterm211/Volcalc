"""Synthetic stockpile scene with analytically known volumes (a state plane CRS in US survey feet).

Ground: tilted plane z = 600 + 0.03*(x-X0) + 0.015*(y-Y0)
  cone      R=40  h=20   at (X0-60, Y0)      V = pi R^2 h / 3
  paraboloid a=30 b=20 h=12 at (X0+70, Y0+40) V = pi a b h / 2
  pit (inverted cone) R=20 depth 6 at (X0+60, Y0-70)   fill = pi R^2 d / 3
A LiDAR-style dropout hole is punched in the cone and high/low noise points (class 7/18) are added.
"""
from __future__ import annotations

import json
import math
import os
import sys

import numpy as np

X0, Y0 = 3_000_000.0, 1_500_000.0
EPSG = 2232  # NAD83 / Colorado Central (ftUS): an arbitrary US-survey-feet test location

CONE = dict(cx=X0 - 60, cy=Y0, R=40.0, h=20.0)
PARA = dict(cx=X0 + 70, cy=Y0 + 40, a=30.0, b=20.0, h=12.0)
PIT = dict(cx=X0 + 60, cy=Y0 - 70, R=20.0, d=6.0)

TRUE = {
    "cone": math.pi * CONE["R"] ** 2 * CONE["h"] / 3,
    "paraboloid": math.pi * PARA["a"] * PARA["b"] * PARA["h"] / 2,
    "pit_fill": math.pi * PIT["R"] ** 2 * PIT["d"] / 3,
}


def ground(x, y):
    return 600 + 0.03 * (x - X0) + 0.015 * (y - Y0)


def height(x, y):
    z = ground(x, y)
    r = np.hypot(x - CONE["cx"], y - CONE["cy"])
    z = z + np.clip(CONE["h"] * (1 - r / CONE["R"]), 0, None)
    q = ((x - PARA["cx"]) / PARA["a"]) ** 2 + ((y - PARA["cy"]) / PARA["b"]) ** 2
    z = z + np.clip(PARA["h"] * (1 - q), 0, None)
    rp = np.hypot(x - PIT["cx"], y - PIT["cy"])
    z = z - np.clip(PIT["d"] * (1 - rp / PIT["R"]), 0, None)
    return z


# Fixed, irregular radius factors: like a hand-drawn perimeter, the vertices are not on one circle, so the
# triangulated base is unambiguous (perfectly regular polygons have many equally valid triangulations).
_JITTER = (1.000, 0.962, 1.031, 0.975, 1.018, 0.958, 1.040, 0.983, 1.012, 0.969)


def circle_poly(cx, cy, r, n, rot=0.0, name="", z=None):
    t = np.linspace(0, 2 * np.pi, n, endpoint=False) + rot
    pts = [[cx + r * _JITTER[i % len(_JITTER)] * np.cos(a), cy + r * _JITTER[i % len(_JITTER)] * np.sin(a)]
           for i, a in enumerate(t)]
    if z is not None:
        pts = [p + [float(z(p[0], p[1]))] for p in pts]
    pts.append(pts[0])
    return {"type": "Feature", "properties": {"name": name}, "geometry": {"type": "Polygon", "coordinates": [pts]}}


def main(out_dir: str, density: float = 8.0, noise: float = 0.05):
    import laspy
    import rasterio
    from pyproj import CRS
    from rasterio.transform import from_origin

    os.makedirs(out_dir, exist_ok=True)
    rng = np.random.default_rng(42)
    xmin, xmax, ymin, ymax = X0 - 150, X0 + 150, Y0 - 150, Y0 + 150
    n = int(density * (xmax - xmin) * (ymax - ymin))
    x = rng.uniform(xmin, xmax, n)
    y = rng.uniform(ymin, ymax, n)
    z = height(x, y) + rng.normal(0, noise, n)
    on_pile = height(x, y) - ground(x, y) > 0.01
    cls = np.where(on_pile, 1, 2).astype(np.uint8)
    # dropout (e.g. wet/black material) on the cone's flank
    hole = np.hypot(x - (CONE["cx"] + 15), y - (CONE["cy"] + 5)) < 4
    x, y, z, cls = x[~hole], y[~hole], z[~hole], cls[~hole]
    # noise points
    k = 2000
    nx, ny = rng.uniform(xmin, xmax, k), rng.uniform(ymin, ymax, k)
    nz = height(nx, ny) + rng.choice([-1, 1], k) * rng.uniform(5, 60, k)
    ncls = np.where(nz > height(nx, ny), 18, 7).astype(np.uint8)
    x, y, z, cls = np.r_[x, nx], np.r_[y, ny], np.r_[z, nz], np.r_[cls, ncls]
    inten = (rng.normal(1200, 200, len(x)) + 500 * (cls == 1)).clip(0, 65535).astype(np.uint16)

    hdr = laspy.LasHeader(point_format=1, version="1.4")
    hdr.scales = np.array([0.001, 0.001, 0.001])
    hdr.offsets = np.array([X0, Y0, 600.0])
    hdr.add_crs(CRS.from_epsg(EPSG))
    las = laspy.LasData(hdr)
    las.x, las.y, las.z = x, y, z
    las.classification = cls
    las.intensity = inten
    las.write(os.path.join(out_dir, "synthetic_piles.laz"))

    # exact DEM at 0.5 ft (with a nodata hole like the LiDAR dropout)
    res = 0.5
    xs = np.arange(xmin, xmax, res) + res / 2
    ys = np.arange(ymax, ymin, -res) - res / 2
    gx, gy = np.meshgrid(xs, ys)
    dem = height(gx, gy).astype("float32")
    dem[np.hypot(gx - (CONE["cx"] + 15), gy - (CONE["cy"] + 5)) < 4] = -9999
    with rasterio.open(os.path.join(out_dir, "synthetic_dem.tif"), "w", driver="GTiff", height=dem.shape[0],
                       width=dem.shape[1], count=1, dtype="float32", crs=f"EPSG:{EPSG}",
                       transform=from_origin(xmin, ymax, res, res), nodata=-9999) as ds:
        ds.write(dem, 1)

    fc = {"type": "FeatureCollection",
          "crs": {"type": "name", "properties": {"name": f"urn:ogc:def:crs:EPSG::{EPSG}"}},
          "features": [
              circle_poly(CONE["cx"], CONE["cy"], 46, 9, 0.2, "cone"),
              # ellipse-ish polygon around the paraboloid
              {"type": "Feature", "properties": {"name": "paraboloid"}, "geometry": {"type": "Polygon", "coordinates": [[
                  [PARA["cx"] + 34 * _JITTER[i % 10] * math.cos(t), PARA["cy"] + 24 * _JITTER[i % 10] * math.sin(t)]
                  for i, t in enumerate(np.linspace(0, 2 * math.pi, 11))]]}},
              circle_poly(PIT["cx"], PIT["cy"], 24, 8, 0.1, "pit"),
          ]}
    for f in fc["features"]:
        ring = f["geometry"]["coordinates"][0]
        ring[-1] = ring[0]
    with open(os.path.join(out_dir, "synthetic_polygons.geojson"), "w") as f:
        json.dump(fc, f)
    with open(os.path.join(out_dir, "truth.json"), "w") as f:
        json.dump(TRUE, f, indent=2)
    print(f"wrote {len(x):,} points; truth {TRUE}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "sample_data")


# ---------------------------------------------------------------------- accuracy test site
ACC_SHIFT = (0.03, -0.02, 0.04)  # the point cloud is offset from the survey by this much (dx, dy, dz in m)


def accuracy_site(out_dir: str, density: float = 250.0, seed: int = 7):
    """A 50 x 50 m LiDAR scene (EPSG:32613, metres) with 12 bright 0.6 m survey targets in the intensity,
    shifted from the 'survey' by ACC_SHIFT, plus a surveyed point file in P,N,E,Z,D order. GCP3 is marked
    as control (used in processing). Returns (laz path, points path)."""
    import laspy
    from pyproj import CRS

    os.makedirs(out_dir, exist_ok=True)
    rng = np.random.default_rng(seed)
    x0, y0, size = 430000.0, 4340000.0, 50.0

    def ground(x, y):
        return 200 + 0.03 * (x - x0) + 0.01 * (y - y0) + 0.4 * np.sin((x - x0) / 9.0)

    targets = [(f"GCP{k + 1}", x0 + 6 + (k % 4) * 12.5 + rng.uniform(-1, 1), y0 + 8 + (k // 4) * 16 + rng.uniform(-1, 1))
               for k in range(12)]
    n = int(density * size * size)
    x = rng.uniform(x0, x0 + size, n)
    y = rng.uniform(y0, y0 + size, n)
    z = ground(x, y) + rng.normal(0, 0.015, n)
    inten = rng.normal(400, 60, n)
    for _name, tx, ty in targets:  # bright squares, rotated a little
        a = rng.uniform(0, np.pi / 2)
        u = (x - tx) * np.cos(a) + (y - ty) * np.sin(a)
        v = -(x - tx) * np.sin(a) + (y - ty) * np.cos(a)
        inside = (np.abs(u) <= 0.3) & (np.abs(v) <= 0.3)
        inten[inside] = rng.normal(2400, 150, inside.sum())
    dx, dy, dz = ACC_SHIFT
    hdr = laspy.LasHeader(point_format=1, version="1.4")
    hdr.scales = np.array([0.001, 0.001, 0.001])
    hdr.offsets = np.array([x0, y0, 200.0])
    hdr.add_crs(CRS.from_epsg(32613))
    las = laspy.LasData(hdr)
    las.x, las.y, las.z = x + dx, y + dy, z + dz
    las.classification = np.full(n, 2, np.uint8)
    las.intensity = np.clip(inten, 0, 65535).astype(np.uint16)
    laz = os.path.join(out_dir, "accuracy_site.laz")
    las.write(laz)
    pts = os.path.join(out_dir, "accuracy_points.csv")
    with open(pts, "w") as f:  # P,N,E,Z,D with survey noise of about 1 cm
        for k, (name, tx, ty) in enumerate(targets):
            desc = "GCP control" if k == 2 else "checkpoint"
            f.write(f"{name},{ty + rng.normal(0, 0.007):.3f},{tx + rng.normal(0, 0.007):.3f},"
                    f"{float(ground(tx, ty)) + rng.normal(0, 0.01):.3f},{desc}\n")
    return laz, pts
