"""Report map labels: no overlaps, inside the map, clear of furniture, smaller font only when needed."""
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from volcalc.labels import Label, artist_box, labels_overlap, place_labels


def _ax():
    fig = Figure(figsize=(7, 4.4), dpi=150)
    FigureCanvasAgg(fig)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_axis_off()
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 63)
    ax.set_aspect("equal", adjustable="box")
    return fig, ax


def _inside(fig, ax, texts):
    fig.canvas.draw()
    r = fig.canvas.get_renderer()
    fx0, fy0, fx1, fy1 = ax.get_window_extent(r).extents
    for t in texts:
        e = t.get_bbox_patch().get_window_extent(r)
        if e.x0 < fx0 - 1 or e.y0 < fy0 - 1 or e.x1 > fx1 + 1 or e.y1 > fy1 + 1:
            return False
    return True


def test_spread_labels_keep_their_place_and_size():
    fig, ax = _ax()
    labs = [Label(x, y, f"P{k}") for k, (x, y) in enumerate([(10, 10), (50, 30), (90, 55), (30, 50)])]
    r = place_labels(ax, labs, fontsize=7)
    assert r["fontsize"] == 7 and r["moved"] == 0 and labels_overlap(r["texts"]) == 0


def test_crowded_points_no_overlap_inside_map():
    rng = np.random.default_rng(5)
    fig, ax = _ax()
    centres = rng.uniform(10, 90, (6, 2)) * (1, 0.63)
    pts = centres[rng.integers(0, 6, 60)] + rng.normal(0, 1.2, (60, 2))
    labs = [Label(x, y, f"CHK-{k + 1:03d}") for k, (x, y) in enumerate(pts)]
    r = place_labels(ax, labs, fontsize=7, min_fontsize=4.5)
    assert labels_overlap(r["texts"]) == 0
    assert r["fontsize"] < 7  # crowded: made smaller
    assert r["moved"] > 0  # some moved away from their points (with leader lines)
    assert _inside(fig, ax, r["texts"])


def test_labels_avoid_furniture_and_edges():
    fig, ax = _ax()
    bar = ax.text(5, 3, "10 m scale bar here", fontsize=8)
    fig.canvas.draw()
    labs = [Label(6, 3.5, "Near the bar"), Label(99, 62, "Corner point"), Label(0.5, 30, "Left edge")]
    r = place_labels(ax, labs, fontsize=7, obstacles=[artist_box(bar)])
    rend = fig.canvas.get_renderer()
    b = bar.get_window_extent(rend)
    e = r["texts"][0].get_bbox_patch().get_window_extent(rend)
    assert e.x1 <= b.x0 or e.x0 >= b.x1 or e.y1 <= b.y0 or e.y0 >= b.y1  # not on the scale bar
    assert _inside(fig, ax, r["texts"])


def test_centre_labels_for_close_volumes():
    fig, ax = _ax()
    labs = [Label(40 + 3 * k, 30 + (k % 2), f"Washed stone {k}\n1,234 yd³", mode="center", color="white",
                  box=dict(boxstyle="round,pad=0.25", fc="#000000b0", ec="none")) for k in range(8)]
    r = place_labels(ax, labs, fontsize=7, min_fontsize=5)
    assert labels_overlap(r["texts"]) == 0 and _inside(fig, ax, r["texts"])
