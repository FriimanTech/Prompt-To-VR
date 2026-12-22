"""Pose an avatar the way the engine does, and measure what the skin does.

The conditioning gate used to score how skin weights lined up with bones, and
passed hands that tore in the headset. This one bends the actual mesh:

* every finger curled 0-100 % about the axes ``HandRig.cpp`` measures;
* both arms in four natural poses with the palm turned from 90 degrees down to
  90 degrees up, bones rolled as ``builtin.avatar_body`` rolls them;
* any animation clip in the file.

and counts edges that tear (stretch past 2x) or crush (below 0.3x), how far the
forearm slides sideways off its bone, and how much of the wrist's thickness is
left. Everything is compared with the same poses on Uthana's own rig, so a
mesh that was always rough is not blamed on conditioning.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

import numpy as np

from . import rig_conditioning as rc
from .finger_refit import FINGERS, edges_of, weld
from .gltf_io import Glb, node_trs, read_animation, sample_channel

#: Mirrors FingerCurl.h.
FULL_CURL = tuple(np.radians((80.0, 95.0, 62.0)))
#: Mirrors HandPoseMechanic.cpp: the thumb resting on the stick (radians).
THUMB_ADDUCT = 0.45
THUMB_FLEX = (0.15, 0.35, 0.40)
CURL_STEPS = (0.0, 0.25, 0.5, 0.75, 1.0)
PALM_ROLLS = (-90, -60, -30, 0, 30, 60, 90)
#: Edges shorter than this at rest are noise: a hair's width doubling is not a
#: tear anyone can see.
MIN_EDGE_M = 3e-4
TORN = 2.0
CRUSHED = 0.3


def segment_angle(segment: int, amount: float) -> float:
    """FingerCurl.h: the middle joint leads, the last follows it, the knuckle
    finishes."""
    a = float(np.clip(amount, 0.0, 1.0))
    return FULL_CURL[segment] * (a * (0.70 + 0.30 * a) if segment == 0 else a * (1.25 - 0.25 * a))


def _quat(axis: np.ndarray, angle: float) -> np.ndarray:
    a = axis / max(float(np.linalg.norm(axis)), 1e-12)
    return np.array([*(a * np.sin(angle / 2)), np.cos(angle / 2)])


def _mul(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return np.array([aw * bx + ax * bw + ay * bz - az * by,
                     aw * by - ax * bz + ay * bw + az * bx,
                     aw * bz + ax * by - ay * bx + az * bw,
                     aw * bw - ax * bx - ay * by - az * bz])


def _mat(q: np.ndarray) -> np.ndarray:
    x, y, z, w = q / np.linalg.norm(q)
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def _to_quat(m: np.ndarray) -> np.ndarray:
    from .gltf_io import mat3_to_quat
    return np.asarray(mat3_to_quat(m))


def _unit(v: np.ndarray) -> np.ndarray:
    return v / max(float(np.linalg.norm(v)), 1e-12)


def _pure(m: np.ndarray) -> np.ndarray:
    r = m[:3, :3] / np.linalg.norm(m[:3, :3], axis=0)
    return r


def _frame(along: np.ndarray, hinge: np.ndarray) -> np.ndarray:
    x = _unit(along)
    z = _unit(hinge - x * float(hinge @ x))
    return np.stack([x, np.cross(z, x), z], axis=1)


def _twist(rot: np.ndarray, axis: np.ndarray) -> float:
    q = _to_quat(rot)
    a = 2.0 * np.arctan2(float(q[:3] @ axis), q[3])
    return float((a + np.pi) % (2 * np.pi) - np.pi)


class PosedAvatar:
    """A skinned GLB that can be posed joint by joint."""

    def __init__(self, glb: Glb, *, mesh: bool = True):
        self.glb = glb
        nodes = glb.nodes
        self.trs = [[np.asarray(v, dtype=np.float64) for v in node_trs(n)] for n in nodes]
        self.parent = glb.parents()
        self.order: list[int] = []
        stack = [i for i, p in enumerate(self.parent) if p < 0]
        while stack:
            i = stack.pop()
            self.order.append(i)
            stack += nodes[i].get("children") or []
        self.by_norm: dict[str, int] = {}
        for i, n in enumerate(nodes):
            key = rc.normalize_joint_name(n.get("name") or "")
            if key and key not in self.by_norm:
                self.by_norm[key] = i
        self.skin_index = rc.skin_for_arms(glb, self.by_norm)
        skin = glb.doc["skins"][self.skin_index]
        self.joints = list(skin["joints"])
        self.ibms = rc._ibms(glb, skin)
        self.rest_world = self.world({})
        if not mesh:
            return
        pos, jidx, wts, tris = [], [], [], []
        base = 0
        for node in nodes:
            if "mesh" not in node or node.get("skin") != self.skin_index:
                continue
            for prim in glb.doc["meshes"][node["mesh"]].get("primitives") or []:
                a = prim.get("attributes") or {}
                if not all(k in a for k in ("POSITION", "JOINTS_0", "WEIGHTS_0")):
                    continue
                p = rc.read_np(glb, a["POSITION"])
                w = rc.read_np(glb, a["WEIGHTS_0"])
                pos.append(p)
                jidx.append(rc.read_np(glb, a["JOINTS_0"]).astype(np.int64))
                wts.append(w / np.maximum(w.sum(axis=1, keepdims=True), 1e-9))
                idx = (rc.read_np(glb, prim["indices"]).astype(np.int64).ravel()
                       if "indices" in prim else np.arange(p.shape[0]))
                tris.append(idx.reshape(-1, 3) + base)
                base += p.shape[0]
        self.pos = np.concatenate(pos)
        self.jidx = np.concatenate(jidx)
        self.wts = np.concatenate(wts)
        self.raw_tris = np.concatenate(tris)
        self.rest = self.skin(self.rest_world)
        self.welded, self.weld_of = weld(self.rest)
        self.first = np.full(self.welded.shape[0], -1, dtype=np.int64)
        self.first[self.weld_of[::-1]] = np.arange(self.weld_of.size)[::-1]
        self.edges = edges_of(self.weld_of[self.raw_tris])

    # -- posing ------------------------------------------------------------

    def world(self, rotations: dict[int, np.ndarray],
              trs: Optional[dict[int, list]] = None) -> np.ndarray:
        """World matrices with some nodes' LOCAL rotations replaced."""
        out = np.zeros((len(self.trs), 4, 4))
        for i in self.order:
            t, r, s = (trs or {}).get(i, self.trs[i])
            m = np.eye(4)
            m[:3, :3] = _mat(rotations.get(i, r)) * s
            m[:3, 3] = t
            p = self.parent[i]
            out[i] = m if p < 0 else out[p] @ m
        return out

    def skin(self, world: np.ndarray, only: Optional[np.ndarray] = None) -> np.ndarray:
        m = world[self.joints] @ self.ibms
        p = self.pos if only is None else self.pos[only]
        j = self.jidx if only is None else self.jidx[only]
        w = self.wts if only is None else self.wts[only]
        out = np.zeros_like(p)
        for k in range(4):
            mk = m[j[:, k]]
            out += w[:, k, None] * (np.einsum("vij,vj->vi", mk[:, :3, :3], p) + mk[:, :3, 3])
        return out

    def node(self, patterns: list[str], side: int) -> int:
        return rc._find(self.by_norm, rc._sided(patterns, side))

    def at(self, node: int) -> np.ndarray:
        return self.rest_world[node][:3, 3]

    def clip_world(self, index: int, t: float, channels=None) -> np.ndarray:
        trs: dict[int, list] = {}
        for ch in channels if channels is not None else read_animation(self.glb, index):
            slot = {"translation": 0, "rotation": 1, "scale": 2}.get(ch.path)
            if slot is None or not ch.times:
                continue
            trs.setdefault(ch.node, list(self.trs[ch.node]))[slot] = \
                np.asarray(sample_channel(ch, t))
        return self.world({}, trs)

    # -- hands (HandRig.cpp) -----------------------------------------------

    def fingers(self, side: int) -> dict[str, list[int]]:
        out = {}
        for f in FINGERS:
            chain = [self.node(rc._finger_patterns(f, k), side) for k in (1, 2, 3)]
            if all(j >= 0 for j in chain):
                out[f] = chain
        return out

    def palm_normal(self, side: int) -> np.ndarray:
        """Out of the palm: from the grip marker when the hand has one."""
        hand = self.node(rc._HAND, side)
        for c in self.glb.nodes[hand].get("children") or []:
            if (self.glb.nodes[c].get("name") or "").endswith(rc.GRIP_FRAME):
                return _pure(self.rest_world[c])[:, 0] * (1.0 if side == 0 else -1.0)
        chains = self.fingers(side)
        w = self.at(self.node(rc._HAND, side))
        i, m, p = (self.at(chains[f][0]) for f in ("index", "middle", "pinky"))
        f = _unit(m - w)
        s = p - i
        s = _unit(s - f * float(s @ f))
        n = np.cross(f, s) if side == 1 else np.cross(s, f)
        agree = total = 0.0
        for name in FINGERS[1:]:
            c = self.at(chains[name][2]) - self.at(chains[name][0])
            c = c - f * float(c @ f)
            agree += float(c @ n)
            total += float(np.linalg.norm(c))
        return -n if total > 1e-4 and agree < -0.3 * total else n

    def curl(self, side: int, amounts: dict[str, float]) -> dict[int, np.ndarray]:
        """Local rotations for ``amounts`` (0-1) of curl per finger; for the
        thumb, how far it rests on the stick."""
        n = self.palm_normal(side)
        wrist = self.at(self.node(rc._HAND, side))
        chains = self.fingers(side)
        forward = _unit(self.at(chains["middle"][0]) - wrist)
        out: dict[int, np.ndarray] = {}
        for name, amount in amounts.items():
            chain = chains[name]
            prev = forward
            for k, joint in enumerate(chain):
                kids = [chain[k + 1]] if k < 2 else [
                    c for c in self.glb.nodes[joint].get("children") or [] if c in self.joints]
                d = _unit(self.at(kids[0]) - self.at(joint)) if kids else prev
                prev = d
                axis = np.cross(d, n)
                axis = _unit(axis if np.linalg.norm(axis) > 1e-6 else np.cross(forward, n))
                local = _pure(self.rest_world[joint]).T @ axis
                angle = amount * THUMB_FLEX[k] if name == "thumb" else segment_angle(k, amount)
                q = _quat(local, angle)
                if name == "thumb" and k == 0:
                    toward = _unit(self.at(chains["index"][0]) - self.at(joint))
                    swing = _unit(np.cross(d, toward))
                    q = _mul(_quat(_pure(self.rest_world[joint]).T @ swing, amount * THUMB_ADDUCT), q)
                out[joint] = _mul(self.trs[joint][1], q)
        return out

    # -- arms (AvatarBodyMechanic.cpp) -------------------------------------

    def body_axes(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(right, up, forward) from the shoulders."""
        across = self.at(self.node(rc._UPPER_ARM, 1)) - self.at(self.node(rc._UPPER_ARM, 0))
        up = np.array([0.0, 1.0, 0.0])
        right = _unit(across * [1.0, 0.0, 1.0])
        return right, up, np.cross(up, right)

    def arm(self, side: int, along_upper: np.ndarray, along_fore: np.ndarray,
            roll_deg: float) -> dict[int, np.ndarray]:
        """Local rotations for an arm pointing the given ways with the palm
        ``roll_deg`` from thumb-up (positive = palm up)."""
        right, up, fwd = self.body_axes()
        upper, fore, hand = (self.node(p, side) for p in (rc._UPPER_ARM, rc._FOREARM, rc._HAND))
        s, e, w = self.at(upper), self.at(fore), self.at(hand)
        ua, fa = _unit(e - s), _unit(w - e)
        u, f = _unit(along_upper), _unit(along_fore)
        hinge = _unit(np.cross(u, f))
        want_u = _frame(u, hinge) @ _frame(ua, np.cross(ua, fwd)).T @ _pure(self.rest_world[upper])
        want_f = _frame(f, hinge) @ _frame(fa, np.cross(fa, fwd)).T @ _pure(self.rest_world[fore])
        out: dict[int, np.ndarray] = {}
        parent_rot = _pure(self.rest_world[self.parent[upper]])
        lu, lf = parent_rot.T @ want_u, want_u.T @ want_f
        out[upper], out[fore] = _to_quat(lu), _to_quat(lf)

        ua_local = _pure(self.rest_world[upper]).T @ ua
        rest_lu = _mat(self.trs[upper][1])
        roll = _twist(rest_lu.T @ lu, ua_local)
        ahead = _frame(fwd, np.cross(-up, fwd)) @ _frame(ua, np.cross(ua, fwd)).T @ \
            _pure(self.rest_world[upper])
        centre = _twist(_pure(self.rest_world[upper]).T @ ahead, ua_local)
        roll = centre + (roll - centre + np.pi) % (2 * np.pi) - np.pi
        self._share(upper, fore, s, ua, 1.0, roll, out)

        # The hand: along the forearm, turned from thumb-up by the roll.
        palm = self.palm_normal(side) if len(self.fingers(side)) == 5 else -up
        palm = _unit(palm - fa * float(palm @ fa))
        thumb_up = np.cross(fa, fwd) * (1.0 if side == 0 else -1.0)
        neutral = np.arctan2(float(np.cross(palm, _unit(thumb_up)) @ fa), float(palm @ _unit(thumb_up)))
        # Palm up turns the two hands opposite ways about their own forearm.
        n0 = hinge if side == 0 else -hinge
        up_palm = _unit(-u + f * float(u @ f))
        sign = np.sign(float(np.cross(n0, up_palm) @ f))
        theta = neutral + sign * np.radians(roll_deg)
        self._share(fore, hand, e, fa, 0.0, theta, out)
        rest_lh = _pure(self.rest_world[fore]).T @ _pure(self.rest_world[hand])
        fa_local = _pure(self.rest_world[fore]).T @ fa
        out[hand] = _to_quat(_mat(_quat(fa_local, theta)) @ rest_lh)
        return out

    def _share(self, bone: int, child: int, start: np.ndarray, axis: np.ndarray,
               bone_share: float, roll: float, out: dict[int, np.ndarray]) -> None:
        length = float((self.at(child) - start) @ axis)
        for c in self.glb.nodes[bone].get("children") or []:
            if c == child or "twist" not in (self.glb.nodes[c].get("name") or "").lower():
                continue
            u = float(np.clip((self.at(c) - start) @ axis / length, 0.0, 1.0))
            local = _pure(self.rest_world[c]).T @ axis
            out[c] = _mul(self.trs[c][1], _quat(local, (u - bone_share) * roll))

    def arm_poses(self, side: int) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        right, up, fwd = self.body_axes()
        out = right if side == 1 else -right
        return {
            "at the side": (-up + 0.12 * out, fwd),
            "reaching": (0.8 * fwd - 0.6 * up, fwd + 0.05 * up),
            "raised": (0.7 * fwd - 0.2 * up + 0.3 * out, up + 0.35 * fwd),
            "across": (0.55 * fwd - 0.8 * up, 0.55 * fwd - 0.8 * out + 0.15 * up),
        }

    # -- measuring ---------------------------------------------------------

    def weight_on(self, nodes: Iterable[int]) -> np.ndarray:
        """Per welded vertex, how much of its weight is on ``nodes``."""
        cols = np.isin(np.asarray(self.joints), list(nodes))
        w = (cols[self.jidx] * self.wts).sum(axis=1)
        return w[self.first]

    def subtree(self, node: int) -> set[int]:
        out, stack = set(), [node]
        while stack:
            i = stack.pop()
            out.add(i)
            stack += self.glb.nodes[i].get("children") or []
        return out


def sample_skin_matrices(glb: Glb, clip_frames: int = 8) -> tuple[np.ndarray, np.ndarray]:
    """Skin matrices (P, J, 4, 4) of poses this avatar will really be in: every
    clip at ``clip_frames`` moments, and both arms in every natural pose with
    the palm down, thumb-up and up. Also which of them come from a clip."""
    a = PosedAvatar(glb, mesh=False)
    worlds = []
    for i, _ in enumerate(glb.doc.get("animations") or []):
        channels = read_animation(glb, i)
        end = max((c.times[-1] for c in channels if c.times), default=0.0)
        worlds += [a.clip_world(i, t, channels)
                   for t in np.linspace(0.0, end, clip_frames, endpoint=False)]
    clips = len(worlds)
    for side in (0, 1):
        if all(a.node(p, side) >= 0 for p in (rc._UPPER_ARM, rc._FOREARM, rc._HAND)):
            for au, af in a.arm_poses(side).values():
                worlds += [a.world(a.arm(side, au, af, roll)) for roll in (-90, 0, 90)]
    worlds = worlds or [a.rest_world]
    return np.stack([w[a.joints] @ a.ibms for w in worlds]), np.arange(len(worlds)) < clips


@dataclass
class Edges:
    """The mesh edges in one region, with their rest lengths."""
    pairs: np.ndarray
    rest: np.ndarray
    verts: np.ndarray      # raw vertex per welded id used
    lookup: np.ndarray

    @classmethod
    def near(cls, a: PosedAvatar, mask: np.ndarray) -> "Edges":
        pairs = a.edges[mask[a.edges].any(axis=1)]
        rest = np.linalg.norm(a.welded[pairs[:, 0]] - a.welded[pairs[:, 1]], axis=1)
        ok = rest > MIN_EDGE_M
        pairs, rest = pairs[ok], rest[ok]
        used = np.unique(pairs)
        lookup = np.full(a.welded.shape[0], -1, dtype=np.int64)
        lookup[used] = np.arange(used.size)
        return cls(lookup[pairs], rest, a.first[used], used)

    def measure(self, a: PosedAvatar, world: np.ndarray) -> dict[str, float]:
        p = a.skin(world, self.verts)
        r = np.linalg.norm(p[self.pairs[:, 0]] - p[self.pairs[:, 1]], axis=1) / self.rest
        total = float(self.rest.sum())
        return {
            # Shares of the region's edge length, so meshes of different
            # density compare.
            "torn": float(self.rest[r > TORN].sum()) / total,
            "crushed": float(self.rest[r < CRUSHED].sum()) / total,
            "torn_edges": int((r > TORN).sum()),
            "crushed_edges": int((r < CRUSHED).sum()),
            "stretch_p99": float(np.percentile(r, 99)),
            "stretch_max": float(r.max()),
        }


def _worst(rows: list[dict[str, float]]) -> dict[str, float]:
    return {k: round(max(r[k] for r in rows), 4) for k in rows[0]}


def check_hand(a: PosedAvatar, side: int) -> dict[str, Any]:
    """Each finger alone, then all five, at every curl step."""
    chains = a.fingers(side)
    if len(chains) != 5:
        return {"status": "no_fingers"}
    hand = a.node(rc._HAND, side)
    edges = Edges.near(a, a.weight_on(a.subtree(hand)) > 0.5)
    out: dict[str, Any] = {"status": "ok"}
    for step in CURL_STEPS:
        poses = [{f: step} for f in FINGERS] + [{f: step for f in FINGERS}]
        out[f"curl_{int(step * 100)}"] = _worst(
            [edges.measure(a, a.world(a.curl(side, p))) for p in poses])
    return out


def check_arm(a: PosedAvatar, side: int) -> dict[str, Any]:
    upper, fore, hand = (a.node(p, side) for p in (rc._UPPER_ARM, rc._FOREARM, rc._HAND))
    if min(upper, fore, hand) < 0 or len(a.fingers(side)) != 5:
        return {"status": "no_arm"}
    hand_tree = a.subtree(hand)
    arm_nodes = a.subtree(upper) - hand_tree
    on_arm = a.weight_on(arm_nodes)
    edges = Edges.near(a, on_arm > 0.5)
    e, w = a.at(fore), a.at(hand)
    length = float(np.linalg.norm(w - e))
    axis = (w - e) / length
    rel = a.welded - e
    u = rel @ axis / length
    fore_w = a.weight_on(a.subtree(fore))
    radial = np.linalg.norm(rel - np.outer(rel @ axis, axis), axis=1)
    bands = {}
    for name, lo, hi in (("elbow", 0.2, 0.4), ("middle", 0.4, 0.7), ("wrist", 0.8, 1.0)):
        sel = np.nonzero((fore_w > 0.9) & (u > lo) & (u < hi) & (radial > 2e-3)
                         & (radial < 0.6 * length))[0]
        if sel.size >= 8:
            bands[name] = sel
    rows, slide, thickness = [], 0.0, 1.0
    for pose, (au, af) in a.arm_poses(side).items():
        for roll in PALM_ROLLS:
            world = a.world(a.arm(side, au, af, roll))
            rows.append(edges.measure(a, world))
            # Take the forearm bone's own motion out; what is left is what the
            # skin did around it.
            back = a.rest_world[fore] @ np.linalg.inv(world[fore])
            for name, sel in bands.items():
                p = a.skin(world, a.first[sel])
                p = p @ back[:3, :3].T + back[:3, 3] - e
                off = p - np.outer(p @ axis, axis)
                off0 = rel[sel] - np.outer(rel[sel] @ axis, axis)
                slide = max(slide, float(np.linalg.norm(off.mean(axis=0)) -
                                         np.linalg.norm(off0.mean(axis=0))))
                if name == "wrist":
                    r = np.linalg.norm(off - off.mean(axis=0), axis=1)
                    r0 = np.linalg.norm(off0 - off0.mean(axis=0), axis=1)
                    good = r0 > 2e-3
                    thickness = min(thickness, float(np.median(r[good] / r0[good])))
    return {"status": "ok", **_worst(rows), "forearm_slide_mm": round(1000.0 * slide, 2),
            "wrist_thickness": round(thickness, 3)}
