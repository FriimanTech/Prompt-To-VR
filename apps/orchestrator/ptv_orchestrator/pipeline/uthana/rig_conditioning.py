"""Condition a full-body avatar rig so first-person arms and fingers deform well.

Two things about a Uthana rig do not survive being looked at from inside:

1. **No arm twist joints.** Turning a palm rolls the whole forearm, and holding
   an elbow rolls the upper arm. With nothing between the joints to share that
   roll over, it lands in a few centimetres of skin and wrings them. Added:
   three twist joints per forearm (1/3, 2/3, wrist) and two per upper arm
   (shoulder, half way), children of the bone they belong to, with the bone's
   skin weight split across them by position. ``builtin.avatar_body`` turns
   them.
2. **Finger joints outside the fingers.** Median 12-22 mm from the middle of
   the finger. ``finger_refit`` finds the fingers on the mesh, moves the joints
   in and skins the fingers to them; a fingertip joint is added so the last
   bone has a direction.

**Uthana's animations are not touched.** Its clips are rotation keys per joint,
so they keep meaning the same thing exactly as long as these hold, and
``rule_problems`` checks every one of them:

* existing nodes and skin joints keep their order; new ones are appended;
* existing rest rotations and scales, and all keyframes, are unchanged;
* a joint that moves has no translation or scale keys (they would undo it);
* no vertex moves in the rest pose;
* no vertex needs more than the four joints glTF gives it.

**Nor is the grip.** The engine works out how a hand sits on the controller
from where the knuckle joints are, so moving them would tilt the hand, and
whatever it holds, by 6-11 degrees. The frame from before the move is measured
against the palm's real surface; when it is as good or better (it has been on
every avatar so far) it is kept, as a marker joint HandRig.cpp reads.

Each hand and each arm is a separate *part*. A part that breaks a rule or fails
the posed-mesh gate is left as Uthana made it. Deterministic: same input, same
output.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

import numpy as np

from .finger_refit import FINGERS, FingerRefitError, fit_hand, weld
from .gltf_io import Glb, GltfError, mat3_to_quat, node_local, node_trs

VERSION = 2
MARKER = "ptv_avatar_conditioning"

#: Where twist joints sit along their bone. The position is also the share of
#: the bone's roll the skin there shows; the engine reads it back from the
#: joint's position.
FOREARM_TWIST = (1.0 / 3.0, 2.0 / 3.0, 1.0)
UPPER_ARM_TWIST = (0.0, 0.5)

#: Marker joint under a hand whose bind pose IS the OpenXR grip frame.
GRIP_FRAME = "GripFrame"
#: The new grip frame replaces the old one only when it faces the way the palm
#: does by this much better (degrees).
GRIP_MARGIN_DEG = 3.0

#: Conditioning may change how the skin bends, never where it rests.
REST_TOLERANCE_M = 1e-4

SIDES = ("left", "right")
#: Everything that can be conditioned, and refused, on its own.
PARTS = tuple(f"{side} {part}" for part in ("hand", "arm") for side in SIDES)

_NP = {5120: np.int8, 5121: np.uint8, 5122: np.int16, 5123: np.uint16,
       5125: np.uint32, 5126: np.float32}
_NORM = {5120: 127.0, 5121: 255.0, 5122: 32767.0, 5123: 65535.0}
_COMPS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


# ---------------------------------------------------------------------------
# Joint names (mirrors engine/runtime/src/animation/BodySlots.cpp)
# ---------------------------------------------------------------------------

_PREFIXES = ("mixamorig:", "mixamorig", "armature|")


def normalize_joint_name(name: str) -> str:
    low = (name or "").lower()
    for p in _PREFIXES:
        if len(low) > len(p) and low.startswith(p):
            low = low[len(p):]
            break
    return "".join(c for c in low if c.isalnum())


def _sided(patterns: list[str], side: int) -> list[str]:
    long_word, short = ("left", "l") if side == 0 else ("right", "r")
    return [normalize_joint_name(p.replace("{L}", long_word).replace("{s}", short))
            for p in patterns]


_UPPER_ARM = ["{L}Arm", "upperarm_{s}", "{L}UpperArm", "upper_arm_{s}",
              "shoulder_{s}", "{L}_upperarm", "{s}_Upperarm"]
_FOREARM = ["{L}ForeArm", "lowerarm_{s}", "{L}LowerArm", "forearm_{s}",
            "lower_arm_{s}", "elbow_{s}", "{L}_forearm", "{s}_Forearm"]
_HAND = ["{L}Hand", "hand_{s}", "{L}_hand", "wrist_{s}", "{L}Wrist", "{s}_Hand"]


def _finger_patterns(finger: str, seg: int) -> list[str]:
    cap = finger.capitalize()
    n, nn = str(seg), "0" + str(seg)
    return ["{L}Hand" + cap + n, f"{finger}_{nn}_{{s}}", f"{finger}_{n}_{{s}}",
            f"f_{finger}.{nn}.{{s}}"]


def _find(by_norm: dict[str, int], candidates: list[str]) -> int:
    for c in candidates:
        if c in by_norm:
            return by_norm[c]
    return -1


def names_of(glb: Glb) -> dict[str, int]:
    by_norm: dict[str, int] = {}
    for i, n in enumerate(glb.nodes):
        key = normalize_joint_name(n.get("name") or "")
        if key and key not in by_norm:
            by_norm[key] = i
    return by_norm


def skin_for_arms(glb: Glb, by_norm: dict[str, int]) -> int:
    """The skin the hands belong to (0 when the file has only one)."""
    hands = [_find(by_norm, _sided(_HAND, side)) for side in (0, 1)]
    return next((i for i, sk in enumerate(glb.doc.get("skins") or [])
                 if any(h >= 0 and h in sk.get("joints", []) for h in hands)), 0)


# ---------------------------------------------------------------------------
# Accessors (numpy)
# ---------------------------------------------------------------------------


def _layout(glb: Glb, index: int):
    acc = glb.doc["accessors"][index]
    if "bufferView" not in acc or acc.get("sparse"):
        return None
    comps = _COMPS[acc["type"]]
    dtype = np.dtype(_NP[acc["componentType"]]).newbyteorder("<")
    view = glb.doc["bufferViews"][acc["bufferView"]]
    base = int(view.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
    stride = int(view.get("byteStride") or comps * dtype.itemsize)
    return acc, comps, dtype, base, stride, int(acc["count"])


def read_np(glb: Glb, index: int) -> np.ndarray:
    """Accessor as float64 (count, comps); normalized ints mapped to [0, 1]."""
    lay = _layout(glb, index)
    if lay is None:
        return np.asarray(glb.read_accessor(index), dtype=np.float64)
    acc, comps, dtype, base, stride, count = lay
    raw = np.ndarray(shape=(count, comps), dtype=dtype, buffer=glb.bin, offset=base,
                     strides=(stride, dtype.itemsize))
    out = raw.astype(np.float64)
    if acc.get("normalized") and acc["componentType"] in _NORM:
        out = np.maximum(-1.0, out / _NORM[acc["componentType"]])
    return out


def write_in_place(glb: Glb, index: int, values: np.ndarray) -> bool:
    """Overwrite an accessor's data with ``values`` in its own format.
    False when the accessor cannot hold them (sparse, no view, index too big)."""
    lay = _layout(glb, index)
    if lay is None:
        return False
    acc, comps, dtype, base, stride, count = lay
    if values.shape != (count, comps):
        return False
    ct = acc["componentType"]
    if ct == 5126:
        data = values.astype(np.float32)
    elif acc.get("normalized") and ct in _NORM:
        data = np.clip(np.rint(values * _NORM[ct]), np.iinfo(dtype).min,
                       np.iinfo(dtype).max).astype(dtype)
    else:
        if values.size and float(values.max()) > np.iinfo(dtype).max:
            return False
        data = np.rint(values).astype(dtype)
    target = np.ndarray(shape=(count, comps), dtype=dtype, buffer=glb.bin, offset=base,
                        strides=(stride, dtype.itemsize))
    target[...] = data
    return True


def append_accessor(glb: Glb, values: np.ndarray, type_: str, component: int) -> int:
    """Append ``values`` as a new tightly packed accessor; return its index."""
    dtype = np.dtype(_NP[component]).newbyteorder("<")
    data = (values.astype(dtype) if component != 5126 else values.astype(np.float32))
    glb._pad_bin()
    offset = len(glb.bin)
    blob = np.ascontiguousarray(data).tobytes()
    glb.bin += blob
    views = glb.doc.setdefault("bufferViews", [])
    views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(blob)})
    acc: dict[str, Any] = {"bufferView": len(views) - 1, "componentType": component,
                           "count": int(values.shape[0]), "type": type_}
    accessors = glb.doc.setdefault("accessors", [])
    accessors.append(acc)
    return len(accessors) - 1


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass
class ConditioningReport:
    status: str = "conditioned"  # conditioned | already_conditioned | skipped
    reason: str = ""
    arms: dict[str, dict[str, Any]] = field(default_factory=dict)
    hands: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    joints_before: int = 0
    joints_after: int = 0
    changed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION, "status": self.status, "reason": self.reason,
            "arms": self.arms, "hands": self.hands, "warnings": self.warnings,
            "joints_before": self.joints_before, "joints_after": self.joints_after,
        }


# ---------------------------------------------------------------------------
# Skin model
# ---------------------------------------------------------------------------


@dataclass
class _Prim:
    """One skinned vertex set (accessors may be shared between primitives)."""
    pos_acc: int
    joints_acc: int
    weights_acc: int
    bind_pos: np.ndarray      # (V, 3) world, bind pose
    dense: np.ndarray         # (V, J) weights per skin joint
    original_joints: np.ndarray
    original_weights: np.ndarray
    changed: np.ndarray       # (V,) bool
    triangles: np.ndarray     # (T, 3) into this vertex set


def _world(glb: Glb) -> np.ndarray:
    return np.asarray(glb.world_matrices(), dtype=np.float64)


def _ibms(glb: Glb, skin: dict) -> np.ndarray:
    n = len(skin["joints"])
    if "inverseBindMatrices" not in skin:
        return np.repeat(np.eye(4)[None], n, axis=0)
    cols = read_np(glb, skin["inverseBindMatrices"])  # column-major rows of 16
    return cols.reshape(n, 4, 4).transpose(0, 2, 1)


def inverse_bind_for(world_joint: np.ndarray, skin_matrix: np.ndarray) -> np.ndarray:
    """Inverse bind matrix for a joint placed at ``world_joint``.

    ``skin_matrix`` is ``world @ inverse_bind`` of the joint it takes over from
    (the parent of an added joint; the same joint, before the move, for a moved
    one). That product is NOT the identity in general: Uthana's files keep a
    constant offset between mesh and skeleton (0.96 m on one avatar) and glTF
    folds it into every inverse bind. ``inv(world_joint)`` alone drops the
    offset and drags the joint's skin away by it."""
    return np.linalg.inv(world_joint) @ skin_matrix


def rest_shift(before: list["_Prim"], after: list["_Prim"]) -> float:
    """Largest distance (metres) any vertex moved in the rest pose."""
    if [p.bind_pos.shape for p in before] != [p.bind_pos.shape for p in after]:
        return float("inf")
    return max((float(np.linalg.norm(a.bind_pos - b.bind_pos, axis=1).max())
                for a, b in zip(after, before) if a.bind_pos.size), default=0.0)


def _skinned_prims(glb: Glb, skin_index: int, world: np.ndarray) -> list[_Prim]:
    skin = glb.doc["skins"][skin_index]
    joints = skin["joints"]
    jm = world[joints] @ _ibms(glb, skin)  # (J, 4, 4)
    seen: dict[tuple[int, int, int], _Prim] = {}
    out: list[_Prim] = []
    for node in glb.nodes:
        if "mesh" not in node or node.get("skin") != skin_index:
            continue
        for prim in glb.doc["meshes"][node["mesh"]].get("primitives") or []:
            a = prim.get("attributes") or {}
            if not all(k in a for k in ("POSITION", "JOINTS_0", "WEIGHTS_0")):
                continue
            key = (a["POSITION"], a["JOINTS_0"], a["WEIGHTS_0"])
            tris = (read_np(glb, prim["indices"]).astype(np.int64).reshape(-1, 3)
                    if "indices" in prim and prim.get("mode", 4) == 4
                    else np.zeros((0, 3), dtype=np.int64))
            if key in seen:
                seen[key].triangles = np.concatenate([seen[key].triangles, tris])
                continue
            p = read_np(glb, key[0])
            jidx = read_np(glb, key[1]).astype(np.int64)
            w = read_np(glb, key[2])
            if jidx.size and int(jidx.max()) >= len(joints):
                raise GltfError("JOINTS_0 references a joint outside the skin")
            m = np.zeros((p.shape[0], 4, 4))
            for k in range(4):
                m += w[:, k, None, None] * jm[jidx[:, k]]
            s = w.sum(axis=1)
            s[s <= 0.0] = 1.0
            m /= s[:, None, None]
            bind = np.einsum("vij,vj->vi", m[:, :3, :3], p) + m[:, :3, 3]
            del m
            dense = np.zeros((p.shape[0], len(joints)), dtype=np.float32)
            rows = np.arange(p.shape[0])
            for k in range(4):
                np.add.at(dense, (rows, jidx[:, k]), w[:, k])
            seen[key] = _Prim(key[0], key[1], key[2], bind, dense, jidx, w,
                              np.zeros(p.shape[0], dtype=bool), tris)
            out.append(seen[key])
    return out


def _top4(dense: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Four largest influences per row, renormalized; unused slots -> joint 0, 0."""
    if dense.shape[1] <= 4:
        pad = np.zeros((dense.shape[0], 4 - dense.shape[1]))
        idx = np.concatenate([np.tile(np.arange(dense.shape[1]), (dense.shape[0], 1)),
                              np.zeros_like(pad, dtype=np.int64)], axis=1)
        w = np.concatenate([dense, pad], axis=1)
    else:
        idx = np.argpartition(-dense, 3, axis=1)[:, :4]
        w = np.take_along_axis(dense, idx, axis=1)
    order = np.argsort(-w, axis=1)
    idx = np.take_along_axis(idx, order, axis=1)
    w = np.take_along_axis(w, order, axis=1)
    total = w.sum(axis=1)
    total[total <= 0.0] = 1.0
    w = w / total[:, None]
    idx = np.where(w > 0.0, idx, 0)
    return idx, w


def _set_translation(node: dict, t: np.ndarray) -> None:
    if "matrix" in node:
        node["matrix"][12:15] = [float(v) for v in t]
    else:
        node["translation"] = [float(v) for v in t]


@dataclass
class _Work:
    """One conditioning run over one GLB."""
    glb: Glb
    skin_index: int
    world: np.ndarray
    skin_matrices: np.ndarray           # world @ inverse bind, per skin joint
    ibms: list[np.ndarray]
    prims: list[_Prim]
    by_norm: dict[str, int]

    @property
    def joints(self) -> list[int]:
        return self.glb.doc["skins"][self.skin_index]["joints"]

    def add_joint(self, parent: int, name: str, world_pos_local: Iterable[float],
                  extras: dict[str, Any], rotation: Optional[Iterable[float]] = None) -> int:
        """Append a joint under ``parent``; returns its skin column."""
        nodes = self.glb.nodes
        taken = {n.get("name") for n in nodes}
        while name in taken:
            name += "_"
        node = {"name": name, "translation": [float(v) for v in world_pos_local],
                "extras": {MARKER: extras}}
        if rotation is not None:
            node["rotation"] = [float(v) for v in rotation]
        nodes.append(node)
        index = len(nodes) - 1
        nodes[parent].setdefault("children", []).append(index)
        placed = self.world[parent] @ np.asarray(node_local(node), dtype=np.float64)
        self.world = np.concatenate([self.world, placed[None]])
        source = self.skin_matrices[self.joints.index(parent)]
        self.joints.append(index)
        self.skin_matrices = np.concatenate([self.skin_matrices, source[None]])
        self.ibms.append(inverse_bind_for(placed, source))
        for prim in self.prims:
            prim.dense = np.concatenate(
                [prim.dense, np.zeros((prim.dense.shape[0], 1), dtype=prim.dense.dtype)], axis=1)
        return len(self.joints) - 1


# ---------------------------------------------------------------------------
# Hands
# ---------------------------------------------------------------------------


def _keyed_moves(glb: Glb, nodes: Iterable[int]) -> list[str]:
    """Names of ``nodes`` some clip translates or scales."""
    wanted = set(nodes)
    out = set()
    for anim in glb.doc.get("animations") or []:
        for ch in anim.get("channels") or []:
            t = ch.get("target") or {}
            if t.get("node") in wanted and t.get("path") in ("translation", "scale"):
                out.add(glb.nodes[t["node"]].get("name") or f"node {t['node']}")
    return sorted(out)


def grip_frame(side: int, wrist: np.ndarray, chains: dict[str, np.ndarray]) -> np.ndarray:
    """The OpenXR grip frame HandRig.cpp derives from a hand's joints: +X
    normal to the palm (out of the left one, into the right), -Y along the
    hand, origin at the palm's centre."""
    index, middle, pinky = (chains[f][0] for f in ("index", "middle", "pinky"))
    along = (middle - wrist) / np.linalg.norm(middle - wrist)
    s = pinky - index
    s = s - along * float(s @ along)
    s /= np.linalg.norm(s)
    n = np.cross(along, s) if side == 1 else np.cross(s, along)
    curls = [c[2] - c[0] - along * float((c[2] - c[0]) @ along)
             for f, c in chains.items() if f != "thumb"]
    if sum(float(c @ n) for c in curls) < -0.3 * sum(float(np.linalg.norm(c)) for c in curls):
        n = -n
    knuckles = 0.5 * (index + pinky)
    out = np.eye(4)
    out[:3, 0] = n if side == 0 else -n
    out[:3, 1] = -along
    out[:3, 2] = np.cross(out[:3, 0], out[:3, 1])
    out[:3, 3] = 0.5 * (wrist + knuckles) + n * 0.12 * float(np.linalg.norm(knuckles - wrist))
    return out


def palm_facing(points: np.ndarray, triangles: np.ndarray, wrist: np.ndarray,
                knuckles: np.ndarray, towards: np.ndarray) -> Optional[np.ndarray]:
    """Which way the palm's skin really faces, averaged over its middle."""
    along = knuckles - wrist
    length = float(np.linalg.norm(along))
    along /= length
    tri = points[triangles]
    normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    area = np.linalg.norm(normal, axis=1)
    rel = tri.mean(axis=1) - wrist
    at = rel @ along / length
    across = rel @ np.cross(along, towards) / length
    palm = (at > 0.3) & (at < 0.85) & (np.abs(across) < 0.35) & \
        (np.linalg.norm(rel, axis=1) < 1.5 * length) & (normal @ towards > 0.5 * area)
    total = normal[palm].sum(axis=0)
    size = float(np.linalg.norm(total))
    return total / size if size > 0.0 else None


def _nearest(points: np.ndarray, among: np.ndarray) -> np.ndarray:
    out = np.empty(points.shape[0], dtype=np.int64)
    for i in range(0, points.shape[0], 256):
        d = ((points[i:i + 256, None] - among[None]) ** 2).sum(axis=2)
        out[i:i + 256] = np.argmin(d, axis=1)
    return out


def _condition_hand(work: _Work, side: int, entry: dict[str, Any]) -> None:
    glb, joints = work.glb, work.joints
    hand = _find(work.by_norm, _sided(_HAND, side))
    chains = {}
    for finger in FINGERS:
        chain = [_find(work.by_norm, _sided(_finger_patterns(finger, k), side)) for k in (1, 2, 3)]
        if all(j in joints for j in chain):
            chains[finger] = chain
    if hand not in joints or len(chains) != 5:
        entry.update(status="no_fingers" if hand in joints else "no_hand")
        return
    moving = [j for c in chains.values() for j in c]
    keyed = _keyed_moves(glb, moving)
    if keyed:
        raise PartRefused(f"clips move these joints, not just turn them: {', '.join(keyed[:4])}")

    offsets = np.cumsum([0] + [p.bind_pos.shape[0] for p in work.prims])
    points = np.concatenate([p.bind_pos for p in work.prims])
    triangles = np.concatenate([p.triangles + o for p, o in zip(work.prims, offsets)])
    welded, weld_of = weld(points)
    try:
        fit = fit_hand(welded, weld_of[triangles], work.world[hand][:3, 3],
                       {f: work.world[c][:, :3, 3] for f, c in chains.items()})
    except FingerRefitError as exc:
        raise PartRefused(str(exc)) from exc

    wrist = work.world[hand][:3, 3]
    old_grip = grip_frame(side, wrist, {f: work.world[c][:, :3, 3] for f, c in chains.items()})
    new_grip = grip_frame(side, wrist, {f: fit.fingers[f].joints for f in chains})
    out_of = 1.0 if side == 0 else -1.0
    faces = palm_facing(welded, weld_of[triangles], wrist,
                        np.mean([fit.fingers[f].joints[0] for f in FINGERS[1:]], axis=0),
                        out_of * (old_grip[:3, 0] + new_grip[:3, 0]) / 2.0)
    off = [float(np.degrees(np.arccos(np.clip(out_of * g[:3, 0] @ faces, -1.0, 1.0))))
           if faces is not None else 0.0 for g in (old_grip, new_grip)]
    keep_grip = off[1] > off[0] - GRIP_MARGIN_DEG

    # Move the joints: new local translations only, parents first.
    tips: list[int] = []
    for finger, chain in chains.items():
        placed = fit.fingers[finger]
        for node, target in zip(chain, placed.joints):
            parent = next(i for i, n in enumerate(glb.nodes) if node in (n.get("children") or []))
            local = np.linalg.inv(work.world[parent]) @ np.append(target, 1.0)
            _set_translation(glb.nodes[node], local[:3])
            work.world[node] = work.world[parent] @ np.asarray(node_local(glb.nodes[node]))
            col = joints.index(node)
            work.ibms[col] = inverse_bind_for(work.world[node], work.skin_matrices[col])
        last = chain[2]
        local = np.linalg.inv(work.world[last]) @ np.append(placed.tip, 1.0)
        kids = [c for c in glb.nodes[last].get("children") or []]
        if not kids:
            stem = (glb.nodes[last].get("name") or finger).rstrip("0123456789")
            work.add_joint(last, f"{stem}4", local[:3], {"fingertip_of": finger})
            tips.append(1)
        elif not _keyed_moves(glb, kids[:1]):
            tip = kids[0]
            _set_translation(glb.nodes[tip], local[:3])
            work.world[tip] = work.world[last] @ np.asarray(node_local(glb.nodes[tip]))
            if tip in joints:
                col = joints.index(tip)
                work.ibms[col] = inverse_bind_for(work.world[tip], work.skin_matrices[col])

    if keep_grip:
        local = np.linalg.inv(work.world[hand]) @ old_grip
        turn = local[:3, :3] / np.linalg.norm(local[:3, :3], axis=0)
        work.add_joint(hand, f"{glb.nodes[hand].get('name') or 'Hand'}{GRIP_FRAME}", local[:3, 3],
                       {"grip_frame": SIDES[side]}, mat3_to_quat(turn))
    entry["grip"] = {"kept": "original" if keep_grip else "refitted",
                     "palm_error_deg": {"original": round(off[0], 1), "refitted": round(off[1], 1)}}

    # Skin: whatever weight a vertex had on this hand is dealt out again;
    # what it had on the forearm stays.
    columns = [joints.index(hand)] + [joints.index(j) for f in FINGERS for j in chains[f]]
    row_of = np.full(welded.shape[0], -1, dtype=np.int64)
    row_of[fit.vertices] = np.arange(fit.vertices.size)
    count = 0
    for prim, start in zip(work.prims, offsets):
        on_hand = prim.dense[:, columns].sum(axis=1)
        verts = np.nonzero(on_hand > 0.0)[0]
        rows = row_of[weld_of[verts + start]]
        loose = rows < 0
        if loose.any():
            # Separate shells (a fingernail, an armour plate) follow the
            # closest fitted skin.
            rows[loose] = _nearest(prim.bind_pos[verts[loose]], welded[fit.vertices])
        dealt = fit.weights[rows]
        # Four influences a vertex, and the forearm may need one of them.
        room = np.where(on_hand[verts] < 0.999, 3, 4)
        rank = np.argsort(np.argsort(-dealt, axis=1), axis=1)
        dealt = np.where(rank < room[:, None], dealt, 0.0)
        dealt /= dealt.sum(axis=1, keepdims=True)
        prim.dense[np.ix_(verts, columns)] = dealt * on_hand[verts, None]
        prim.changed[verts] = True
        count += int(verts.size)
    entry.update(
        status="refitted", vertices=count, fingertip_joints=len(tips),
        joints_moved_mm={f: [round(1000 * m, 1) for m in fit.fingers[f].moved_m] for f in FINGERS},
        finger_length_mm={f: round(1000 * fit.fingers[f].visible_m, 1) for f in FINGERS})


# ---------------------------------------------------------------------------
# Arms
# ---------------------------------------------------------------------------


def _split_bone(work: _Work, bone: int, child: int, positions: tuple[float, ...],
                bone_at: float) -> dict[str, Any]:
    """Add twist joints at ``positions`` along ``bone`` -> ``child`` and split
    the bone's skin weight over them. ``bone_at`` is where along itself the bone
    stands in that split: 0 when it does not roll (a forearm), 1 when it rolls
    fully and its twist joints roll back (an upper arm)."""
    nodes = work.glb.nodes
    if any("twist" in (nodes[c].get("name") or "").lower()
           for c in nodes[bone].get("children") or []):
        return {"status": "has_twist_joints"}
    start, end = work.world[bone][:3, 3], work.world[child][:3, 3]
    length = float(np.linalg.norm(end - start))
    if length < 1e-6:
        raise PartRefused("a bone of the arm has no length")
    axis = (end - start) / length
    child_t = np.asarray(node_trs(nodes[child])[0])
    name = nodes[bone].get("name") or f"joint{bone}"
    column = {bone_at: work.joints.index(bone)}
    names = []
    for i, u in enumerate(positions, start=1):
        col = work.add_joint(bone, f"{name}Twist{i}", u * child_t,
                             {"twist_of": name, "share": round(u, 4)})
        column[u] = col
        names.append(nodes[work.joints[col]]["name"])
    at = np.array(sorted(column))
    cols = np.array([column[u] for u in at])
    moved = 0
    for prim in work.prims:
        held = prim.dense[:, column[bone_at]].copy()
        rows = np.nonzero(held > 0.0)[0]
        if rows.size == 0:
            continue
        t = np.clip((prim.bind_pos[rows] - start) @ axis / length, 0.0, 1.0)
        k = np.clip(np.searchsorted(at, t, side="right") - 1, 0, at.size - 2)
        a = (t - at[k]) / (at[k + 1] - at[k])
        prim.dense[rows, column[bone_at]] = 0.0
        np.add.at(prim.dense, (rows, cols[k]), held[rows] * (1.0 - a))
        np.add.at(prim.dense, (rows, cols[k + 1]), held[rows] * a)
        prim.changed[rows] = True
        moved += int(rows.size)
    return {"status": "added", "twist_joints": names, "positions": [round(u, 4) for u in positions],
            "vertices": moved, "length_m": round(length, 4)}


def _condition_arm(work: _Work, side: int, entry: dict[str, Any]) -> None:
    upper, fore, hand = (_find(work.by_norm, _sided(p, side))
                         for p in (_UPPER_ARM, _FOREARM, _HAND))
    if min(upper, fore, hand) < 0 or any(j not in work.joints for j in (upper, fore, hand)):
        entry.update(status="no_arm")
        return
    entry["forearm"] = _split_bone(work, fore, hand, FOREARM_TWIST, 0.0)
    entry["upper_arm"] = _split_bone(work, upper, fore, UPPER_ARM_TWIST, 1.0)
    added = [entry[k]["status"] == "added" for k in ("forearm", "upper_arm")]
    entry["status"] = "added" if any(added) else "has_twist_joints"


#: Moving skin in Uthana's own clips counts this much more than moving it while
#: an arm rolls, when a weight has to be folded away.
CLIP_IMPORTANCE = 8.0


def _fit_four(prim: _Prim, points: np.ndarray, matrices: np.ndarray,
              importance: np.ndarray) -> None:
    """Bring vertices that need more than four joints back to four.

    Splitting a bone's weight gives a vertex one more joint than it had, and
    glTF stops at four. Dropping the smallest weight moved the arm up to 17 mm
    in the walk clip; undoing the split instead tore the sleeve when the arm
    rolled. So every way of folding one weight into another is tried against
    ``matrices`` -- the skin matrices of real poses, (P, J, 4, 4) -- and the one
    that moves the vertex least is taken, each pose counting ``importance``
    times. ``points`` are raw mesh positions."""
    while True:
        rows = np.nonzero((prim.dense > 0.0).sum(axis=1) > 4)[0]
        if rows.size == 0:
            return
        for chunk in np.array_split(rows, max(1, rows.size // 2000)):
            dense = prim.dense[chunk]
            k = int((dense > 0.0).sum(axis=1).max())
            joint = np.argsort(-dense, axis=1)[:, :k]
            weight = np.take_along_axis(dense, joint, axis=1).astype(np.float64)
            m = matrices[:, joint]                                    # (P, V, k, 4, 4)
            at = np.einsum("pvkij,vj->pvki", m[..., :3, :3], points[chunk]) + m[..., :3, 3]
            apart = np.linalg.norm(at[:, :, :, None] - at[:, :, None, :], axis=-1)
            apart = (apart * importance[:, None, None, None]).max(axis=0)
            cost = weight[:, :, None] * apart                          # fold row joint into column
            cost[weight <= 0.0] = np.inf
            cost = np.where((weight > 0.0)[:, None, :], cost, np.inf)
            cost[:, np.arange(k), np.arange(k)] = np.inf
            flat = cost.reshape(chunk.size, -1).argmin(axis=1)
            src, dst = np.unravel_index(flat, (k, k))
            v = np.arange(chunk.size)
            prim.dense[chunk, joint[v, dst]] += prim.dense[chunk, joint[v, src]]
            prim.dense[chunk, joint[v, src]] = 0.0


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


class PartRefused(ValueError):
    """This hand or arm cannot be conditioned; it stays as it was rigged."""


def rule_problems(before: Glb, after: Glb) -> list[str]:
    """Every way ``after`` breaks the promise not to touch the animations."""
    out: list[str] = []
    old, new = before.nodes, after.nodes
    if [n.get("name") for n in old] != [n.get("name") for n in new[:len(old)]]:
        out.append("existing nodes were renamed or reordered")
    for i, (a, b) in enumerate(zip(old, new)):
        ta, tb = node_trs(a), node_trs(b)
        if not (np.allclose(ta[1], tb[1], atol=1e-6) and np.allclose(ta[2], tb[2], atol=1e-6)):
            out.append(f"the rest rotation or scale of {a.get('name') or i} changed")
        if (a.get("children") or []) != (b.get("children") or [])[:len(a.get("children") or [])]:
            out.append(f"the children of {a.get('name') or i} were reordered")
    for sa, sb in zip(before.doc.get("skins") or [], after.doc.get("skins") or []):
        if sa["joints"] != sb["joints"][:len(sa["joints"])]:
            out.append("existing skin joints were reordered")
    anims_a, anims_b = (g.doc.get("animations") or [] for g in (before, after))
    if [(a.get("name"), a.get("channels")) for a in anims_a] != \
            [(a.get("name"), a.get("channels")) for a in anims_b]:
        out.append("animation channels changed")
    else:
        for a, b in zip(anims_a, anims_b):
            for x, y in zip(a["samplers"], b["samplers"]):
                if any(not np.array_equal(read_np(before, x[k]), read_np(after, y[k]))
                       for k in ("input", "output")):
                    out.append(f"keyframes of {a.get('name')!r} changed")
                    break
    moved = [i for i, (a, b) in enumerate(zip(old, new))
             if not np.allclose(node_trs(a)[0], node_trs(b)[0], atol=1e-9)]
    keyed = _keyed_moves(before, moved)
    if keyed:
        out.append(f"moved joints have translation or scale keys: {', '.join(keyed[:4])}")
    index = skin_for_arms(before, names_of(before))
    pa = _skinned_prims(before, index, _world(before))
    pb = _skinned_prims(after, index, _world(after))
    shift = rest_shift(pa, pb)
    if shift > REST_TOLERANCE_M:
        out.append(f"the mesh moved {1000 * shift:.2f} mm in its rest pose")
    for p in pb:
        if p.original_weights.size and abs(p.original_weights.sum(axis=1) - 1.0).max() > 0.01:
            out.append("some vertices' weights do not add up to 1")
            break
    return out


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def conditioned_version(glb: Glb) -> int:
    extras = (glb.doc.get("asset") or {}).get("extras") or {}
    mark = extras.get(MARKER) if isinstance(extras, dict) else None
    return int(mark.get("version") or 0) if isinstance(mark, dict) else 0


def is_conditioned(glb: Glb) -> bool:
    return conditioned_version(glb) >= VERSION


def condition(glb: Glb, *, skip: Optional[dict[str, str]] = None) -> ConditioningReport:
    """Condition ``glb`` in memory. ``skip`` maps parts (see :data:`PARTS`) to
    why they must be left alone. The caller saves the file when ``changed``."""
    report = ConditioningReport()
    skip = dict(skip or {})
    if is_conditioned(glb):
        report.status = "already_conditioned"
        return report
    if conditioned_version(glb):
        raise GltfError("this avatar was conditioned by an older version; condition its "
                        "original instead")
    skins = glb.doc.get("skins") or []
    if not skins:
        report.status = "skipped"
        report.reason = "the GLB has no skin"
        return report
    by_norm = names_of(glb)
    skin_index = skin_for_arms(glb, by_norm)
    skin = skins[skin_index]
    report.joints_before = report.joints_after = len(skin["joints"])
    world = _world(glb)
    prims = _skinned_prims(glb, skin_index, world)
    if not prims:
        report.status = "skipped"
        report.reason = "no skinned primitive uses this skin"
        return report
    ibms = _ibms(glb, skin)
    work = _Work(glb=glb, skin_index=skin_index, world=world,
                 skin_matrices=world[np.asarray(skin["joints"])] @ ibms, ibms=list(ibms),
                 prims=prims, by_norm=by_norm)

    for part, step, entries in (("hand", _condition_hand, report.hands),
                                ("arm", _condition_arm, report.arms)):
        for side, label in enumerate(SIDES):
            entry: dict[str, Any] = {}
            entries[label] = entry
            why = skip.get(f"{label} {part}")
            if why is None:
                try:
                    step(work, side, entry)
                    continue
                except PartRefused as exc:
                    why = str(exc)
            entry.clear()
            entry.update(status="kept_original", reason=why)
            report.warnings.append(f"{label} {part} kept as Uthana rigged it: {why}")

    report.joints_after = len(skin["joints"])
    report.changed = any(p.changed.any() for p in prims) or \
        report.joints_after != report.joints_before
    if not report.changed:
        report.status = "skipped"
        report.reason = report.reason or "nothing to condition on this rig"
        return report

    skin["inverseBindMatrices"] = append_accessor(
        glb, np.stack(work.ibms).transpose(0, 2, 1).reshape(-1, 16), "MAT4", 5126)
    poses = None
    for prim in prims:
        if not prim.changed.any():
            continue
        if ((prim.dense > 0.0).sum(axis=1) > 4).any():
            if poses is None:
                from .pose_check import sample_skin_matrices
                matrices, from_clip = sample_skin_matrices(glb)
                poses = (matrices, np.where(from_clip, CLIP_IMPORTANCE, 1.0))
            _fit_four(prim, read_np(glb, prim.pos_acc), *poses)
        rows = np.nonzero(prim.changed)[0]
        idx, w = _top4(prim.dense[rows])
        joints = prim.original_joints.copy()
        weights = prim.original_weights.copy()
        joints[rows], weights[rows] = idx, w
        if not write_in_place(glb, prim.joints_acc, joints.astype(np.float64)):
            new_acc = append_accessor(glb, joints, "VEC4",
                                      5121 if report.joints_after <= 255 else 5123)
            _repoint(glb, prim.joints_acc, "JOINTS_0", new_acc)
        if not write_in_place(glb, prim.weights_acc, weights):
            new_acc = append_accessor(glb, weights, "VEC4", 5126)
            _repoint(glb, prim.weights_acc, "WEIGHTS_0", new_acc)
    asset = glb.doc.setdefault("asset", {"version": "2.0"})
    asset.setdefault("extras", {})[MARKER] = {
        "version": VERSION, "kept_original": sorted(
            [f"{k} hand" for k, v in report.hands.items() if v["status"] == "kept_original"]
            + [f"{k} arm" for k, v in report.arms.items() if v["status"] == "kept_original"])}
    return report


#: ``gate(original, conditioned)`` -> {part: what is wrong with it}.
Gate = Callable[[Glb, Glb], dict[str, str]]


def condition_checked(original: Glb, gate: Optional[Gate] = None,
                      skip: Optional[dict[str, str]] = None) -> tuple[Glb, ConditioningReport]:
    """Condition a copy of ``original``, dropping any part the rules or the
    gate reject and starting again without it. ``original`` is not modified."""
    refused = dict(skip or {})
    while True:
        glb = Glb(doc=copy.deepcopy(original.doc), bin=bytearray(original.bin),
                  path=original.path)
        report = condition(glb, skip=refused)
        if not report.changed:
            return glb, report
        open_parts = [p for p in PARTS if p not in refused and
                      getattr(report, p.split()[1] + "s")[p.split()[0]]["status"]
                      in ("refitted", "added")]
        problems = rule_problems(original, glb)
        if problems:
            # A rule is about the whole file. Find the part to blame.
            bad = {}
            for part in open_parts:
                alone = Glb(doc=copy.deepcopy(original.doc), bin=bytearray(original.bin))
                others = {**refused, **{p: "" for p in PARTS if p != part}}
                condition(alone, skip=others)
                found = rule_problems(original, alone)
                if found:
                    bad[part] = found[0]
            if not bad:
                raise GltfError("conditioning broke an animation rule: " + problems[0])
        else:
            bad = {p: why for p, why in (gate(original, glb) if gate else {}).items()
                   if p in open_parts}
            if not bad:
                return glb, report
        refused.update(bad)


def _repoint(glb: Glb, old: int, attr: str, new: int) -> None:
    for mesh in glb.doc.get("meshes") or []:
        for prim in mesh.get("primitives") or []:
            a = prim.get("attributes") or {}
            if a.get(attr) == old:
                a[attr] = new
