"""Label placement for report maps: keeps labels from overlapping each other, the points they mark, and
map furniture (scale bar, north arrow, colour bar), and keeps them inside the map.

Each label first tries its preferred spot (centred on a volume, or just beside a point), then positions on
rings of increasing distance around its anchor, and takes the cheapest: overlaps with labels and obstacles
cost the most, then leaving the map, then distance from the anchor. Labels in crowded areas are placed first.
If labels still overlap each other (or the furniture, or the map edge), all of them are made smaller (down to `min_fontsize`) and placed again. Labels that
end up away from their anchor get a thin leader line.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np


@dataclass
class Label:
    x: float  # anchor in data coordinates
    y: float
    text: str
    mode: str = "point"  # "point": beside the anchor; "center": on the anchor (e.g. inside a volume)
    color: str = "black"
    box: dict = field(default_factory=lambda: dict(boxstyle="round,pad=0.15", fc="white", ec="none", alpha=0.8))
    weight: str = "normal"
    marker_px: float = 6.0  # size of the anchor's marker (kept clear for "point" labels)


def _overlap(a, b) -> float:  # used by labels_overlap()
    """Overlap area of two boxes (x0, y0, x1, y1)."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _candidates(mode, w, h, gap, rings=7):
    """Label-centre offsets (pixels) from the anchor, best first."""
    out = []
    if mode == "center":
        out.append((0.0, 0.0))
        step = 0.55 * h + 0.15 * w
        for k in range(1, rings + 1):
            r = k * step
            n = 8 + 4 * k
            for i in range(n):
                a = math.pi / 2 + 2 * math.pi * i / n  # start above, go round
                out.append((r * math.cos(a) * (w / max(h, 1)) ** 0.5, r * math.sin(a)))
        return out
    dx, dy = w / 2 + gap, h / 2 + gap
    # the eight classic positions: upper right first
    out += [(dx, dy), (-dx, dy), (dx, -dy), (-dx, -dy), (dx, 0), (-dx, 0), (0, dy), (0, -dy)]
    step = 0.8 * h
    for k in range(1, rings + 1):
        n = 12 + 4 * k
        for i in range(n):
            a = math.pi / 4 + 2 * math.pi * i / n
            out.append(((dx + k * step) * math.cos(a), (dy + k * step) * math.sin(a)))
    return out


def place_labels(ax, labels: list, fontsize: float = 7.0, min_fontsize: float = 5.0, obstacles: Optional[list] = None,
                 zorder: int = 12, leader_color: str = "#222222") -> dict:
    """Place `labels` (Label) on `ax`, whose limits and aspect must already be set.
    obstacles: extra boxes to keep clear, in display pixels (x0, y0, x1, y1), e.g. from artist_box().
    Returns {'fontsize', 'overlaps', 'moved', 'texts'}."""
    fig = ax.figure
    if not labels:
        return {"fontsize": fontsize, "overlaps": 0, "moved": 0, "texts": []}
    ax.apply_aspect()
    renderer = fig.canvas.get_renderer()
    frame = tuple(ax.get_window_extent(renderer).extents)
    obstacles = [tuple(b) for b in (obstacles or [])]
    anchors = ax.transData.transform(np.array([[lb.x, lb.y] for lb in labels], float))
    # markers of "point" labels are obstacles for every label
    marks = [(ax_ - lb.marker_px / 2 - 1, ay - lb.marker_px / 2 - 1, ax_ + lb.marker_px / 2 + 1,
              ay + lb.marker_px / 2 + 1) for lb, (ax_, ay) in zip(labels, anchors) if lb.mode == "point"]
    # crowded labels first: count neighbours within a few label heights
    d = np.hypot(*(anchors[:, None, :] - anchors[None, :, :]).transpose(2, 0, 1))
    order = list(np.argsort(-(d < 60).sum(axis=1), kind="stable"))

    fs = fontsize
    best_result = None
    while True:
        result = _place_once(ax, renderer, labels, anchors, order, fs, frame, obstacles, marks)
        if best_result is None or result["cost_overlap"] < best_result["cost_overlap"]:
            best_result = result
        if result["cost_overlap"] == 0 or fs <= min_fontsize + 1e-9:
            break
        fs = max(min_fontsize, round(fs * 0.9, 2))
    texts = []
    moved = 0
    for lb, (px, py), (cx, cy, w, h) in zip(labels, anchors, best_result["boxes"]):
        tx, ty = ax.transData.inverted().transform((cx, cy))
        t = ax.text(tx, ty, lb.text, ha="center", va="center", fontsize=best_result["fontsize"], color=lb.color,
                    fontweight=lb.weight, zorder=zorder, bbox=lb.box, clip_on=False)
        texts.append(t)
        # leader line when the label no longer touches its anchor
        bx0, by0, bx1, by1 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
        nx, ny = min(max(px, bx0), bx1), min(max(py, by0), by1)  # nearest point of the box to the anchor
        far = math.hypot(nx - px, ny - py) > (lb.marker_px / 2 + 4 if lb.mode == "point" else 3)
        if far:
            moved += 1
            ex, ey = ax.transData.inverted().transform((nx, ny))
            ax.plot([lb.x, ex], [lb.y, ey], "-", color=leader_color, lw=0.6, zorder=zorder - 1, clip_on=False)
    return {"fontsize": best_result["fontsize"], "overlaps": best_result["n_overlaps"], "moved": moved,
            "texts": texts}


def _measure(ax, renderer, lb, fs):
    t = ax.text(0, 0, lb.text, fontsize=fs, fontweight=lb.weight, bbox=lb.box)
    e = t.get_window_extent(renderer)
    t.remove()
    pad = 0.3 * fs * ax.figure.dpi / 72.0  # the rounded box around the text
    return e.width + 2 * pad, e.height + 2 * pad


def _overlaps(boxes: np.ndarray, others: np.ndarray) -> np.ndarray:
    """Total overlap area of each box (K, 4) with the set `others` (M, 4)."""
    if not len(others):
        return np.zeros(len(boxes))
    w = np.minimum(boxes[:, None, 2], others[None, :, 2]) - np.maximum(boxes[:, None, 0], others[None, :, 0])
    h = np.minimum(boxes[:, None, 3], others[None, :, 3]) - np.maximum(boxes[:, None, 1], others[None, :, 1])
    return (np.clip(w, 0, None) * np.clip(h, 0, None)).sum(axis=1)


def _place_once(ax, renderer, labels, anchors, order, fs, frame, obstacles, marks):
    sizes = [_measure(ax, renderer, lb, fs) for lb in labels]
    gap = 0.25 * fs * ax.figure.dpi / 72.0
    obst = np.array(obstacles, float).reshape(-1, 4)
    mark_arr = np.array(marks, float).reshape(-1, 4)
    fr = np.array(frame, float)
    placed = np.zeros((0, 4))
    boxes_out = [None] * len(labels)
    total_overlap, n_overlaps = 0.0, 0
    for i in order:
        lb, (px, py), (w, h) = labels[i], anchors[i], sizes[i]
        off = np.array(_candidates(lb.mode, w, h, gap), float)
        c = off + (px, py)
        boxes = np.column_stack([c[:, 0] - w / 2, c[:, 1] - h / 2, c[:, 0] + w / 2, c[:, 1] + h / 2])
        if lb.mode == "point" and len(mark_arr):  # its own marker is not an obstacle
            own = np.all(np.isclose(mark_arr, [px - lb.marker_px / 2 - 1, py - lb.marker_px / 2 - 1,
                                               px + lb.marker_px / 2 + 1, py + lb.marker_px / 2 + 1]), axis=1)
            m_arr = mark_arr[~own]
        else:
            m_arr = mark_arr
        sp = 0.35 * gap  # keep a small gap between labels, not just no overlap
        ov_l = _overlaps(boxes + (-sp, -sp, sp, sp), placed)
        ov_o = _overlaps(boxes, obst)
        ov_m = _overlaps(boxes, m_arr)
        out = w * h - _overlaps(boxes, fr[None, :])
        dist = np.hypot(off[:, 0], off[:, 1])
        cost = 10.0 * ov_l + 6.0 * ov_o + 4.0 * ov_m + 8.0 * out + 0.15 * dist
        k = int(np.argmin(cost))
        placed = np.vstack([placed, boxes[k]])
        boxes_out[i] = (c[k, 0], c[k, 1], w, h)
        hard = ov_l[k] + ov_o[k] + out[k]  # other labels, map furniture, outside the map
        total_overlap += hard
        n_overlaps += hard > 0.5
    return {"boxes": boxes_out, "fontsize": fs, "cost_overlap": total_overlap, "n_overlaps": n_overlaps}


def artist_box(artist, pad: float = 2.0) -> tuple:
    """Display-pixel box of an artist already on a figure (for use as an obstacle)."""
    renderer = artist.figure.canvas.get_renderer()
    e = artist.get_window_extent(renderer)
    return (e.x0 - pad, e.y0 - pad, e.x1 + pad, e.y1 + pad)


def labels_overlap(texts: list) -> int:
    """Number of overlapping pairs among drawn labels (their boxes), for tests."""
    if not texts:
        return 0
    texts[0].figure.canvas.draw()  # label boxes are only laid out when drawn
    renderer = texts[0].figure.canvas.get_renderer()
    boxes = []
    for t in texts:
        patch = t.get_bbox_patch()
        e = (patch or t).get_window_extent(renderer)
        boxes.append((e.x0, e.y0, e.x1, e.y1))
    return sum(_overlap(boxes[i], boxes[j]) > 0.5 for i in range(len(boxes)) for j in range(i + 1, len(boxes)))
