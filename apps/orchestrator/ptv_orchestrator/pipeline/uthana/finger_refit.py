"""Move a rig's finger joints into the fingers, and skin the fingers to them.

Uthana's auto-rig puts finger joints a median 12-22 mm (up to 30 mm) from the
middle of the finger they bend; many are outside it. A finger that turns about
a point outside itself looks broken however good its weights are, so the
joints are placed again from the mesh:

1. **Find the fingers on the surface.** Walk the hand from the wrist and look
   at how far each vertex is along the surface. Each finger is a peak of that
   distance; its web is where the peak joins the rest of the hand. A hand that
   does not show exactly five clear peaks is left alone.
2. **Trace each finger's centreline** from rings cut at equal distances from
   the fingertip, and put the three joints on it at anatomical proportions.
3. **Skin over the connected surface**: soft blends at every joint and into the
   palm, then diffused along mesh edges. A finger never pulls its neighbour's
   skin above the web.

Only positions and weights come out of here. Joint rotations are not touched,
which is what keeps existing animation clips valid. Pure numpy on arrays; the
GLB editing is in ``rig_conditioning``.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field

import numpy as np

FINGERS = ("thumb", "index", "middle", "ring", "pinky")

#: A surface peak must rise this far (metres) above where it joins the hand to
#: be a finger rather than a knuckle or a seam.
MIN_FINGER_M = 0.012
#: The hand: no vertex further than this from the wrist, in palm lengths.
HAND_RADIUS_PALMS = 2.7

#: Joint distances from the fingertip, in lengths of the visible finger
#: (fingertip to web). Phalanx lengths run about 1 : 1.35 : 2.4, and the web
#: sits a little under half way along the first one.
FINGER_FRACTIONS = (1.24, 0.65, 0.31)  # knuckle, middle joint, last joint
#: The thumb's web is not at a fixed place along it, so its joints are measured
#: in lengths of the whole index finger (fingertip to knuckle) instead.
THUMB_FRACTIONS = (1.12, 0.68, 0.33)

#: Blends, in bone lengths along the finger (0 = knuckle, 1 = middle joint...).
PALM_BLEND = (-0.35, 0.60)
JOINT_BLEND = 0.48
#: The thumb's root lies inside the palm, so "past the knuckle" does not end its
#: reach the way it does for a finger. Its pull fades with distance from the
#: bone instead: all of it within the first, none past the second, in lengths
#: of the index finger. (Uthana's clips swing the thumb 45 degrees.)
THUMB_REACH = (0.10, 0.60)
#: Neighbouring fingers may share skin only around the web, below this.
SHARE_BELOW = (0.25, 0.60)
#: Weight diffusion distance along the surface (metres).
SMOOTH_M = 0.009


class FingerRefitError(ValueError):
    """The mesh does not show five clear fingers, or the result is not a hand."""


@dataclass
class Finger:
    joints: np.ndarray            # (3, 3) knuckle, middle, last joint
    tip: np.ndarray               # (3,)
    visible_m: float              # fingertip to web along the surface
    moved_m: list[float] = field(default_factory=list)


@dataclass
class HandFit:
    fingers: dict[str, Finger]
    vertices: np.ndarray          # welded vertex ids of the hand
    weights: np.ndarray           # (len(vertices), 1 + 15): palm, then 5 x 3


def smoothstep(x: np.ndarray) -> np.ndarray:
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    if n < 1e-9:
        raise FingerRefitError("degenerate direction")
    return v / n


# ---------------------------------------------------------------------------
# Surface
# ---------------------------------------------------------------------------


def weld(points: np.ndarray, tolerance: float = 5e-5) -> tuple[np.ndarray, np.ndarray]:
    """(unique positions, index of each input point among them). UV and normal
    seams split vertices that are one point of the surface."""
    key = np.round(points / tolerance).astype(np.int64)
    _, first, inverse = np.unique(key, axis=0, return_index=True, return_inverse=True)
    return points[first], inverse.ravel()


def edges_of(triangles: np.ndarray) -> np.ndarray:
    e = np.concatenate([triangles[:, [0, 1]], triangles[:, [1, 2]], triangles[:, [2, 0]]])
    e = np.unique(np.sort(e, axis=1), axis=0)
    return e[e[:, 0] != e[:, 1]]


class _Surface:
    """The hand's part of the mesh as a graph."""

    def __init__(self, points: np.ndarray, triangles: np.ndarray, keep: np.ndarray):
        self.points = points
        self.triangles = triangles[keep[triangles].all(axis=1)]
        self.edges = edges_of(self.triangles)
        self.lengths = np.linalg.norm(
            points[self.edges[:, 0]] - points[self.edges[:, 1]], axis=1)
        self.adjacent: dict[int, list[tuple[int, float]]] = {}
        for (a, b), d in zip(self.edges.tolist(), self.lengths.tolist()):
            self.adjacent.setdefault(a, []).append((b, d))
            self.adjacent.setdefault(b, []).append((a, d))
        self.ids = np.array(sorted(self.adjacent), dtype=np.int64)

    def distances(self, sources) -> dict[int, float]:
        dist = {int(i): 0.0 for i in sources}
        queue = [(0.0, i) for i in dist]
        heapq.heapify(queue)
        while queue:
            d, i = heapq.heappop(queue)
            if d > dist[i]:
                continue
            for j, step in self.adjacent[i]:
                e = d + step
                if e < dist.get(j, np.inf):
                    dist[j] = e
                    heapq.heappush(queue, (e, j))
        return dist


def _peaks(surface: _Surface, dist: dict[int, float]) -> list[tuple[int, float]]:
    """(tip vertex, visible length) of every finger-like peak of ``dist``.

    Vertices are added from the furthest inward; two regions that meet join at
    a web, and the lower peak's height above it is that finger's length."""
    parent: dict[int, int] = {}
    top: dict[int, int] = {}
    found: dict[int, float] = {}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    highest_web = None
    for i in sorted(dist, key=dist.get, reverse=True):
        parent[i] = i
        top[i] = i
        for j, _ in surface.adjacent[i]:
            if j not in parent:
                continue
            a, b = root(i), root(j)
            if a == b:
                continue
            if dist[top[a]] < dist[top[b]]:
                a, b = b, a
            height = dist[top[b]] - dist[i]
            if height > MIN_FINGER_M:
                found[top[b]] = height
                if highest_web is None:
                    highest_web = dist[i]
            parent[b] = a
    if not found or highest_web is None:
        return []
    longest = max(dist, key=dist.get)
    # The longest finger never joins anything longer: its web is the first one.
    found[longest] = dist[longest] - highest_web
    return sorted(found.items(), key=lambda kv: -kv[1])


def _name_fingers(tips: list[int], points: np.ndarray, wrist: np.ndarray,
                  forward: np.ndarray, across: np.ndarray) -> dict[str, int]:
    """Thumb = the tip least far along the hand; the rest in order across it."""
    thumb = min(tips, key=lambda t: float((points[t] - wrist) @ forward))
    rest = [t for t in tips if t != thumb]
    order = sorted(rest, key=lambda t: float((points[t] - wrist) @ across))
    by_distance = sorted(rest, key=lambda t: float(np.linalg.norm(points[t] - points[thumb])))
    if order != by_distance:
        raise FingerRefitError("the fingers are not in order across the hand")
    return dict(zip(FINGERS, [thumb, *order]))


# ---------------------------------------------------------------------------
# Centrelines
# ---------------------------------------------------------------------------


def _ring_centre(points: np.ndarray, triangles: np.ndarray, level: np.ndarray,
                 at: float) -> np.ndarray | None:
    """Middle of the loop where ``level`` equals ``at``, weighted by length so
    a dense side of the finger does not pull it over."""
    v = level[triangles]
    above = v > at
    crossing = triangles[above.any(axis=1) & ~above.all(axis=1)]
    if crossing.shape[0] < 3:
        return None
    ends = []
    for a, b in ((0, 1), (1, 2), (2, 0)):
        ia, ib = crossing[:, a], crossing[:, b]
        la, lb = level[ia], level[ib]
        hit = (la > at) != (lb > at)
        t = np.where(hit, (at - la) / np.where(hit, lb - la, 1.0), 0.0)
        ends.append((hit, points[ia] + t[:, None] * (points[ib] - points[ia])))
    hits = np.stack([h for h, _ in ends], axis=1)
    pts = np.stack([p for _, p in ends], axis=1)
    two = hits.sum(axis=1) == 2
    if two.sum() < 3:
        return None
    pts, hits = pts[two], hits[two]
    order = np.argsort(~hits, axis=1, kind="stable")[:, :2]
    rows = np.arange(pts.shape[0])
    p, q = pts[rows, order[:, 0]], pts[rows, order[:, 1]]
    w = np.linalg.norm(p - q, axis=1)
    total = float(w.sum())
    if total < 1e-6:
        return None
    return ((p + q) * 0.5 * w[:, None]).sum(axis=0) / total


class _Centreline:
    """A smooth curve through ring centres, by distance from the fingertip."""

    def __init__(self, at: np.ndarray, centres: np.ndarray, tip: np.ndarray, end: float):
        degree = 2 if at.size >= 6 else 1
        self.coeffs = [np.polyfit(at, centres[:, k], degree) for k in range(3)]
        self.end = end
        self.back = unit(self._poly(end) - self._poly(0.7 * end))  # toward the palm
        self.tip = tip

    def _poly(self, d: float) -> np.ndarray:
        return np.array([np.polyval(c, d) for c in self.coeffs])

    def __call__(self, d: float) -> np.ndarray:
        if d <= self.end:
            return self._poly(d)
        return self._poly(self.end) + self.back * (d - self.end)


def _trace(surface: _Surface, mine: np.ndarray, from_tip: np.ndarray, tip: int,
           visible: float) -> _Centreline:
    tris = surface.triangles[mine[surface.triangles].all(axis=1)]
    at, centres = [], []
    for d in np.linspace(0.12, 0.95, 14) * visible:
        c = _ring_centre(surface.points, tris, from_tip, float(d))
        if c is not None:
            at.append(d)
            centres.append(c)
    if len(at) < 4:
        raise FingerRefitError("too few vertices to trace a finger")
    return _Centreline(np.array(at), np.array(centres), surface.points[tip], 0.95 * visible)


# ---------------------------------------------------------------------------
# Weights
# ---------------------------------------------------------------------------


def chain_param(chain: np.ndarray, verts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(position of each vertex along ``chain`` as k + fraction on bone k,
    extrapolated below the first joint and past the tip; distance from it)."""
    best_d = np.full(verts.shape[0], np.inf)
    best_s = np.zeros(verts.shape[0])
    last = chain.shape[0] - 2
    for k in range(chain.shape[0] - 1):
        a, seg = chain[k], chain[k + 1] - chain[k]
        tau = (verts - a) @ seg / max(float(seg @ seg), 1e-12)
        on = np.clip(tau, -np.inf if k == 0 else 0.0, np.inf if k == last else 1.0)
        near = a + np.clip(tau, 0.0, 1.0)[:, None] * seg
        d = np.linalg.norm(verts - near, axis=1)
        better = d < best_d
        best_d = np.where(better, d, best_d)
        best_s = np.where(better, k + on, best_s)
    return best_s, best_d


def _weights(surface: _Surface, owner: np.ndarray, fingers: dict[str, Finger],
             index_len: float, thumb_from_tip: np.ndarray) -> np.ndarray:
    ids = surface.ids
    out = np.zeros((ids.size, 16))
    free_thumb = 1.0 - smoothstep((thumb_from_tip[ids] / fingers["thumb"].visible_m - 0.9) / 0.5)
    param = np.full(ids.size, -1.0)
    for f, name in enumerate(FINGERS):
        rows = np.nonzero(owner[ids] == f)[0]
        if rows.size == 0:
            raise FingerRefitError(f"no vertices belong to the {name}")
        fit = fingers[name]
        s, off = chain_param(np.vstack([fit.joints, fit.tip]), surface.points[ids[rows]])
        lo, hi = PALM_BLEND
        x0 = smoothstep((s - lo) / (hi - lo))
        if name == "thumb":
            near, far = (r * index_len for r in THUMB_REACH)
            reach = 1.0 - smoothstep((off - near) / (far - near))
            # The free part (fingertip to web, along the surface) is all thumb.
            x0 = np.maximum(x0 * reach, free_thumb[rows])
        x1 = smoothstep((s - (1.0 - JOINT_BLEND)) / (2 * JOINT_BLEND))
        x2 = smoothstep((s - (2.0 - JOINT_BLEND)) / (2 * JOINT_BLEND))
        out[rows, 1 + 3 * f] = x0 * (1.0 - x1)
        out[rows, 2 + 3 * f] = x0 * x1 * (1.0 - x2)
        out[rows, 3 + 3 * f] = x0 * x1 * x2
        param[rows] = s
    out[:, 0] = 1.0 - out[:, 1:].sum(axis=1)

    # Diffuse along mesh edges. Steps are weighted by 1 / edge length and
    # repeated in proportion to the mesh's own density, so a 40k-vertex hand
    # and a 400-vertex hand end up equally soft.
    where = np.full(surface.points.shape[0], -1, dtype=np.int64)
    where[ids] = np.arange(ids.size)
    e = where[surface.edges]
    k = 1.0 / np.maximum(surface.lengths, 1e-4)
    total = np.bincount(e.ravel(), weights=np.repeat(k, 2), minlength=ids.size)[:, None]
    typical = float(np.median(surface.lengths))
    steps = int(np.clip(round(2.0 * (SMOOTH_M / max(typical, 1e-4)) ** 2), 2, 60))
    for _ in range(steps):
        near = np.zeros_like(out)
        np.add.at(near, e[:, 0], out[e[:, 1]] * k[:, None])
        np.add.at(near, e[:, 1], out[e[:, 0]] * k[:, None])
        out = 0.5 * out + 0.5 * near / total

    # A finger keeps its neighbours' pull only around the web.
    foreign_ok = 1.0 - smoothstep((param - SHARE_BELOW[0]) / (SHARE_BELOW[1] - SHARE_BELOW[0]))
    for f in range(5):
        cols = slice(1 + 3 * f, 4 + 3 * f)
        other = owner[ids] != f
        out[other, cols] *= foreign_ok[other, None]
    out[:, 0] = 0.0
    out[:, 0] = np.clip(1.0 - out.sum(axis=1), 0.0, 1.0)
    # Past the web the palm has no say either; the first bone takes it.
    past = np.where(owner[ids] == 0, smoothstep((free_thumb - 0.8) / 0.2),
                    smoothstep((param - PALM_BLEND[1]) / 0.2))
    give = out[:, 0] * past
    out[:, 0] -= give
    rows = np.arange(ids.size)
    own = 1 + 3 * owner[ids] + np.clip(np.floor(param), 0, 2).astype(np.int64)
    out[rows, own] += give
    return out / out.sum(axis=1, keepdims=True)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def fit_hand(points: np.ndarray, triangles: np.ndarray, wrist: np.ndarray,
             old: dict[str, np.ndarray]) -> HandFit:
    """Fit one hand. ``points``/``triangles`` are the welded rest-pose mesh in
    metres, ``wrist`` the hand joint, ``old`` each finger's three joints as
    rigged (used for which way the hand points, never for where joints go).

    Raises :class:`FingerRefitError` when the hand cannot be read."""
    if set(old) != set(FINGERS):
        raise FingerRefitError("the rig does not name all five fingers")
    knuckles = np.array([old[f][0] for f in FINGERS[1:]])
    forward = unit(knuckles.mean(axis=0) - wrist)
    across = knuckles[-1] - knuckles[0]
    across = unit(across - forward * float(across @ forward))
    palm = float(np.linalg.norm(knuckles.mean(axis=0) - wrist))

    rel = points - wrist
    keep = (rel @ forward > -0.1 * palm) & \
        (np.linalg.norm(rel, axis=1) < HAND_RADIUS_PALMS * palm)
    surface = _Surface(points, triangles, keep)
    if surface.ids.size < 60:
        raise FingerRefitError("too few vertices in the hand")
    start = surface.ids[np.abs(rel[surface.ids] @ forward) < 0.1 * palm]
    if start.size < 3:
        raise FingerRefitError("no ring of vertices at the wrist")
    from_wrist = surface.distances(start)
    surface_ids = np.array(sorted(from_wrist), dtype=np.int64)
    if surface_ids.size < surface.ids.size:
        # Loose shells (a bracelet, a watch) are not part of the hand.
        keep = np.zeros(points.shape[0], dtype=bool)
        keep[surface_ids] = True
        surface = _Surface(points, triangles, keep)

    peaks = _peaks(surface, from_wrist)
    if len(peaks) != 5:
        raise FingerRefitError(f"found {len(peaks)} fingers on the mesh, not 5")
    visible = dict(peaks)
    named = _name_fingers([t for t, _ in peaks], points, wrist, forward, across)

    n = points.shape[0]
    from_tip = np.full((5, n), np.inf)
    for f, name in enumerate(FINGERS):
        for i, d in surface.distances([named[name]]).items():
            from_tip[f, i] = d
    owner = np.argmin(from_tip, axis=0)

    fingers: dict[str, Finger] = {}
    for f, name in list(enumerate(FINGERS))[1:]:
        tip = named[name]
        line = _trace(surface, owner == f, from_tip[f], tip, visible[tip])
        fingers[name] = Finger(
            joints=np.array([line(r * visible[tip]) for r in FINGER_FRACTIONS]),
            tip=points[tip], visible_m=visible[tip])

    index_len = FINGER_FRACTIONS[0] * fingers["index"].visible_m
    tip = named["thumb"]
    line = _trace(surface, owner == 0, from_tip[0], tip, visible[tip])
    last, middle = line(THUMB_FRACTIONS[2] * index_len), line(THUMB_FRACTIONS[1] * index_len)
    # Its root is inside the heel of the hand, where there is nothing to trace:
    # half way between carrying straight on and heading for the wrist.
    toward = unit(unit(middle - last) + unit(wrist - middle))
    base = middle + toward * (THUMB_FRACTIONS[0] - THUMB_FRACTIONS[1]) * index_len
    fingers["thumb"] = Finger(joints=np.array([base, middle, last]), tip=points[tip],
                              visible_m=visible[tip])

    for name, fit in fingers.items():
        fit.moved_m = [float(np.linalg.norm(a - b)) for a, b in zip(fit.joints, old[name])]
        bones = np.linalg.norm(np.diff(np.vstack([fit.joints, fit.tip]), axis=0), axis=1)
        if bones.min() < 0.004 or bones.max() > 1.2 * palm:
            raise FingerRefitError(f"the {name} came out with impossible bone lengths")
    fingers = {name: fingers[name] for name in FINGERS}
    return HandFit(fingers=fingers, vertices=surface.ids,
                   weights=_weights(surface, owner, fingers, index_len, from_tip[0]))
