"""Cross-sections: elevation profiles of the surface along a line, with the base surface of every volume the
line crosses (so cut and fill show up between them)."""
from __future__ import annotations

import csv
import string
from dataclasses import dataclass, field
from typing import Optional

import numpy as np


@dataclass
class Section:
    """A section line (polyline, at least two points) in the surface's coordinates."""
    name: str
    coords: list = field(default_factory=list)  # [[x, y], ...]

    def to_dict(self) -> dict:
        return {"name": self.name, "coords": [list(map(float, c[:2])) for c in self.coords]}

    @classmethod
    def from_dict(cls, d: dict) -> "Section":
        return cls(str(d.get("name", "Section")), [list(map(float, c[:2])) for c in d.get("coords", [])])

    @property
    def xy(self) -> np.ndarray:
        return np.asarray(self.coords, float).reshape(-1, 2)

    @property
    def length(self) -> float:
        p = self.xy
        return float(np.hypot(*np.diff(p, axis=0).T).sum()) if len(p) > 1 else 0.0

    def end_labels(self) -> tuple:
        """("A", "A′") for a section named "A–A′" (or "A"), else the start and end of the name."""
        n = self.name.strip()
        for sep in ("–", "-", " to "):
            if sep in n:
                a, b = n.split(sep, 1)
                return a.strip(), b.strip()
        return n, n + "′"


def next_name(existing) -> str:
    """A–A′, B–B′, … then AA–AA′ …: the first label not used yet."""
    used = {Section(n).end_labels()[0] for n in existing}
    letters = list(string.ascii_uppercase)
    for k in range(1, 4):
        for i in range(len(letters) ** k):
            lab, j = "", i
            for _ in range(k):
                lab = letters[j % 26] + lab
                j //= 26
            if lab not in used:
                return f"{lab}–{lab}′"
    return f"Section {len(used) + 1}"


@dataclass
class Profile:
    """Samples along a section: chainage s (from the start), x, y, surface z, and per volume the base z
    (NaN where the line is outside the volume)."""
    s: np.ndarray
    x: np.ndarray
    y: np.ndarray
    z: np.ndarray
    vertex_s: np.ndarray  # chainage of the section's own vertices
    bases: list = field(default_factory=list)  # [(volume name, base z array)]
    units: dict = field(default_factory=dict)  # {"xy": .., "z": ..}

    @property
    def length(self) -> float:
        return float(self.s[-1]) if len(self.s) else 0.0

    def at(self, s: float) -> dict:
        """Values at chainage s (nearest sample): x, y, z and each volume's base and depth to it."""
        if not len(self.s):
            return {}
        i = int(np.clip(np.searchsorted(self.s, s), 0, len(self.s) - 1))
        if i > 0 and abs(self.s[i - 1] - s) < abs(self.s[i] - s):
            i -= 1
        out = {"s": float(self.s[i]), "x": float(self.x[i]), "y": float(self.y[i]), "z": float(self.z[i]),
               "bases": []}
        for name, zb in self.bases:
            if np.isfinite(zb[i]):
                out["bases"].append((name, float(zb[i]), float(self.z[i] - zb[i])))
        return out

    def xy_at(self, s: float) -> tuple:
        return float(np.interp(s, self.s, self.x)), float(np.interp(s, self.s, self.y))


def densify(coords: np.ndarray, step: float):
    """Points every `step` along a polyline, keeping its vertices -> (xy, chainage, vertex chainages)."""
    p = np.asarray(coords, float).reshape(-1, 2)
    seg = np.hypot(*np.diff(p, axis=0).T)
    vs = np.r_[0.0, np.cumsum(seg)]
    xs, ss = [p[:1]], [np.zeros(1)]
    for k, L in enumerate(seg):
        if L <= 0:
            continue
        n = max(1, int(np.ceil(L / step)))
        t = np.arange(1, n + 1) / n
        xs.append(p[k] + np.outer(t, p[k + 1] - p[k]))
        ss.append(vs[k] + t * L)
    return np.vstack(xs), np.concatenate(ss), vs


def profile(surface, section, volumes=(), step: Optional[float] = None) -> Profile:
    """Profile of `surface` along `section` (Section or (N, 2) coordinates), sampled about every cell (or
    `step`). volumes: [(name, polygon, result)] — a computed volume's base surface is added where the line is
    inside its polygon."""
    from shapely import contains_xy

    coords = section.xy if isinstance(section, Section) else np.asarray(section, float).reshape(-1, 2)
    if len(coords) < 2:
        raise ValueError("A section needs at least two points.")
    step = step or max(min(surface.dx, abs(surface.dy)), 1e-9)
    xy, s, vs = densify(coords, step)
    z = surface.sample(xy[:, 0], xy[:, 1])
    bases = []
    for name, poly, res in volumes:
        if res is None or getattr(res, "base_surface", None) is None or poly is None:
            continue
        inside = contains_xy(poly, xy[:, 0], xy[:, 1])
        if not inside.any():
            continue
        zb = np.full(len(s), np.nan)
        zb[inside] = res.base_surface.evaluate(xy[inside, 0], xy[inside, 1])
        bases.append((name, zb))
    from .units import units_from_crs

    u = units_from_crs(surface.crs)
    return Profile(s, xy[:, 0], xy[:, 1], np.asarray(z, float), vs, bases, {"xy": u.xy_name, "z": u.z_name})


def cut_fill_area(prof: Profile) -> list:
    """Cross-sectional cut and fill areas (xy unit x z unit) between the surface and each volume's base:
    [(name, cut, fill)]."""
    out = []
    for name, zb in prof.bases:
        d = prof.z - zb
        ok = np.isfinite(d)
        ds = np.gradient(prof.s)
        out.append((name, float(np.sum(np.where(ok & (d > 0), d, 0) * ds)),
                    float(np.sum(np.where(ok & (d < 0), -d, 0) * ds))))
    return out


def write_profile_csv(path: str, prof: Profile, name: str = "") -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        if name:
            w.writerow([f"# Cross-section {name}: chainage and coordinates in {prof.units.get('xy', '')}, "
                        f"elevations in {prof.units.get('z', '')}"])
        w.writerow(["chainage", "x", "y", "z_surface"] + [f"z_base_{n}" for n, _ in prof.bases]
                   + [f"depth_{n}" for n, _ in prof.bases])
        for i in range(len(prof.s)):
            row = [f"{prof.s[i]:.3f}", f"{prof.x[i]:.3f}", f"{prof.y[i]:.3f}",
                   "" if not np.isfinite(prof.z[i]) else f"{prof.z[i]:.3f}"]
            row += ["" if not np.isfinite(zb[i]) else f"{zb[i]:.3f}" for _n, zb in prof.bases]
            row += ["" if not (np.isfinite(zb[i]) and np.isfinite(prof.z[i])) else f"{prof.z[i] - zb[i]:.3f}"
                    for _n, zb in prof.bases]
            w.writerow(row)


def plot_profile(ax, prof: Profile, name: str = "", exaggeration: Optional[float] = None, dark: bool = False):
    """Draw a profile on a matplotlib axes (report pages, PNG export)."""
    fg = "#dddddd" if dark else "#222222"
    ax.plot(prof.s, prof.z, color=fg if dark else "#1f3b63", lw=1.4, label="Surface", zorder=3)
    labelled = set()

    def once(lab):  # legend entries only for what is drawn
        if lab in labelled:
            return None
        labelled.add(lab)
        return lab

    for n, zb in prof.bases:
        ax.plot(prof.s, zb, color="#d4a017", lw=1.1, ls="--", zorder=2, label=once("Base"))
        d = prof.z - zb
        for sel, colour, lab in ((d > 0, "#e05252", "Cut"), (d < 0, "#3fae5a", "Fill")):
            m = np.isfinite(d) & sel
            if (np.abs(np.where(m, d, 0.0)) > 1e-3).any():  # not just rounding at the toe
                ax.fill_between(prof.s, zb, prof.z, where=m, color=colour, alpha=0.35, lw=0, interpolate=True,
                                zorder=1, label=once(lab))
        ok = np.where(np.isfinite(zb))[0]
        if len(ok):
            mid = ok[len(ok) // 2]
            top = np.nanmax(np.r_[prof.z[ok], zb[ok]])
            ax.annotate(n, (prof.s[mid], top), xytext=(0, 4), textcoords="offset points", ha="center",
                        fontsize=7, color=fg)
    a, b = Section(name).end_labels() if name else ("", "")
    if a:
        ax.annotate(a, (0, 1), xycoords="axes fraction", xytext=(3, -3), textcoords="offset points", va="top",
                    fontsize=9, fontweight="bold", color=fg)
        ax.annotate(b, (1, 1), xycoords="axes fraction", xytext=(-3, -3), textcoords="offset points", va="top",
                    ha="right", fontsize=9, fontweight="bold", color=fg)
    for v in prof.vertex_s[1:-1]:
        ax.axvline(v, color="#999999", lw=0.5, ls=":", zorder=0)
    ax.set_xlim(0, prof.length or 1)
    zs = np.concatenate([prof.z, *[zb for _n, zb in prof.bases]]) if prof.bases else prof.z
    zs = zs[np.isfinite(zs)]
    if len(zs):
        lo, hi = float(zs.min()), float(zs.max())
        pad = max((hi - lo) * 0.12, 0.5)
        ax.set_ylim(lo - pad, hi + pad)
    if exaggeration:
        ax.set_aspect(exaggeration, adjustable="datalim")
    ax.set_xlabel(f"Chainage ({prof.units.get('xy', '')})", fontsize=8)
    ax.set_ylabel(f"Elevation ({prof.units.get('z', '')})", fontsize=8)
    ax.tick_params(labelsize=7)
    ax.grid(True, color="#cccccc", lw=0.4)
    if prof.bases:
        ax.legend(fontsize=7, loc="lower right", frameon=False)


def save_profile_png(path: str, prof, name: str = "", exaggeration=None, size=(9.0, 3.2), dpi=150):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=size, dpi=dpi)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    plot_profile(ax, prof, name, exaggeration)
    if name:
        ax.set_title(f"Cross-section {name}", fontsize=9)
    fig.tight_layout()
    fig.savefig(path)
