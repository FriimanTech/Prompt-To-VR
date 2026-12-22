"""Is a conditioned avatar better than the one Uthana delivered? Per part.

Runs twice: on the full-resolution file as it is conditioned, and on the
decimated LOD0 the headset really draws, against an LOD0 made from the original
in the same way. Both meshes are put through the same poses (``pose_check``) and
compared; a part that comes out worse is refused, and the caller conditions the
avatar again without it.

The absolute floors matter as much as the comparison: a clean original must not
make a hair's worth of stretching a failure, and a ruined original must not
excuse a ruined result.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from . import rig_conditioning as rc
from .gltf_io import Glb, read_animation
from .pose_check import Edges, PosedAvatar, check_arm, check_hand

#: Share of a hand's skin (by edge length) that may tear / crush before it
#: counts, at half and at full curl. A full fist folds skin on any mesh.
HAND_TORN = {"curl_25": 0.002, "curl_50": 0.004, "curl_75": 0.012, "curl_100": 0.02}
HAND_CRUSHED = {"curl_25": 0.004, "curl_50": 0.008, "curl_75": 0.02, "curl_100": 0.03}
ARM_TORN = 0.004
ARM_CRUSHED = 0.008
#: Worse than the original by more than this factor is worse.
WORSE = 1.15
FOREARM_SLIDE_MM = 5.0
WRIST_THICKNESS = 0.85

#: Uthana's own clips: how far skin may move from where Uthana's rig puts it.
#: The body must not move at all. Arms: a vertex that needed a fifth joint
#: gives one up (see rig_conditioning._fit_four), which a few feel.
CLIP_FRAMES = 12
CLIP_BODY_MM = 0.1
CLIP_ARM_P99_MM = 1.0
CLIP_ARM_MAX_MM = 4.0


def _worse(new: float, old: float, floor: float) -> bool:
    return new > floor and new > WORSE * old


def _hand(new: dict[str, Any], old: dict[str, Any]) -> str:
    for step in HAND_TORN:
        a, b = new[step], old[step]
        if _worse(a["torn"], b["torn"], HAND_TORN[step]):
            return (f"{100 * a['torn']:.1f}% of its skin tears at {step[5:]}% curl "
                    f"({100 * b['torn']:.1f}% as rigged)")
        if _worse(a["crushed"], b["crushed"], HAND_CRUSHED[step]):
            return (f"{100 * a['crushed']:.1f}% of its skin is crushed at {step[5:]}% curl "
                    f"({100 * b['crushed']:.1f}% as rigged)")
    return ""


def _arm(new: dict[str, Any], old: dict[str, Any]) -> str:
    if _worse(new["torn"], old["torn"], ARM_TORN):
        return (f"{100 * new['torn']:.1f}% of its skin tears as the palm turns "
                f"({100 * old['torn']:.1f}% as rigged)")
    if _worse(new["crushed"], old["crushed"], ARM_CRUSHED):
        return f"{100 * new['crushed']:.1f}% of its skin is crushed as the palm turns"
    if new["forearm_slide_mm"] > max(FOREARM_SLIDE_MM, old["forearm_slide_mm"]):
        return f"the forearm slides {new['forearm_slide_mm']:.1f} mm off its bone"
    if new["wrist_thickness"] < min(WRIST_THICKNESS, old["wrist_thickness"]):
        return f"the wrist keeps only {100 * new['wrist_thickness']:.0f}% of its thickness"
    return ""


def compare(original: Glb, conditioned: Glb) -> tuple[dict[str, str], dict[str, Any]]:
    """({part: why it is refused}, the measurements)."""
    a, b = PosedAvatar(original), PosedAvatar(conditioned)
    bad: dict[str, str] = {}
    seen: dict[str, Any] = {}
    for side, label in enumerate(rc.SIDES):
        for part, check, judge in (("hand", check_hand, _hand), ("arm", check_arm, _arm)):
            old, new = check(a, side), check(b, side)
            name = f"{label} {part}"
            seen[name] = {"original": old, "conditioned": new}
            if new["status"] != "ok" or old["status"] != "ok":
                continue
            why = judge(new, old)
            if why:
                bad[name] = why
    return bad, seen


def compare_clips(original: Glb, conditioned: Glb, *, shipped: bool = False
                  ) -> tuple[dict[str, str], dict[str, Any]]:
    """Play every clip in the file on both. Clips an avatar does not have are
    simply not there to compare.

    ``shipped``: these are LODs. They are judged on how the skeleton moves and
    whether skin tears, not on where each vertex is: decimation keeps different
    vertices, and even an undecimated LOD has its weights rounded to 8 bits,
    which alone moves an arm by a few tenths of a millimetre."""
    a, b = PosedAvatar(original), PosedAvatar(conditioned)
    same_mesh = not shipped and a.pos.shape == b.pos.shape and \
        np.allclose(a.pos, b.pos, atol=1e-6)
    joints = np.asarray(a.joints)
    regions: dict[str, np.ndarray] = {}
    taken = np.zeros(a.pos.shape[0], dtype=bool)
    for part in ("hand", "arm"):
        for side, label in enumerate(rc.SIDES):
            hand, fore, upper = (a.node(p, side) for p in
                                 (rc._HAND, rc._FOREARM, rc._UPPER_ARM))
            if min(hand, fore, upper) < 0:
                continue
            nodes = a.subtree(hand) if part == "hand" else {fore, upper}
            on = (np.isin(joints, list(nodes))[a.jidx] * a.wts).sum(axis=1) > 0.0
            regions[f"{label} {part}"] = on & ~taken
            taken |= on
    regions["body"] = ~taken
    kept = [i for i in range(len(original.nodes))]
    moved = {i for i in kept if not np.allclose(a.trs[i][0], b.trs[i][0], atol=1e-9)}
    below = set().union(*(a.subtree(i) for i in moved)) if moved else set()
    edges = {
        label: [Edges.near(x, x.weight_on(x.subtree(x.node(rc._HAND, side))) > 0.5)
                for x in (a, b)]
        for side, label in enumerate(rc.SIDES) if a.node(rc._HAND, side) >= 0}

    clips, bad = [], {}
    for i, anim in enumerate(original.doc.get("animations") or []):
        ca, cb = read_animation(original, i), read_animation(conditioned, i)
        end = max((c.times[-1] for c in ca if c.times), default=0.0)
        far = np.zeros(a.pos.shape[0])
        turned = drift = 0.0
        torn = {label: [0.0, 0.0] for label in edges}
        for t in np.linspace(0.0, end, CLIP_FRAMES):
            wa, wb = a.clip_world(i, t, ca), b.clip_world(i, t, cb)
            # Every existing joint turns exactly as Uthana meant it to; those
            # that were not moved are exactly where Uthana put them.
            turned = max(turned, float(np.abs(wa[kept, :3, :3] - wb[kept, :3, :3]).max()))
            still = [k for k in kept if k not in below]
            drift = max(drift, float(np.abs(wa[still, :3, 3] - wb[still, :3, 3]).max()))
            for label, pair in edges.items():
                for k, (x, w) in enumerate(((a, wa), (b, wb))):
                    torn[label][k] = max(torn[label][k], pair[k].measure(x, w)["torn"])
            if same_mesh:
                far = np.maximum(far, np.linalg.norm(a.skin(wa) - b.skin(wb), axis=1))
        row: dict[str, Any] = {
            "clip": anim.get("name"), "seconds": round(end, 2),
            "joint_turn_error": round(turned, 6), "joint_drift_mm": round(1000 * drift, 4),
            "hand_torn_pct": {label: {"original": round(100 * t[0], 2),
                                      "conditioned": round(100 * t[1], 2)}
                              for label, t in torn.items()}}
        if turned > 1e-4 or drift > 1e-4:
            bad["animation"] = f"{anim.get('name')!r} no longer poses the skeleton the same way"
        if same_mesh:
            moved_mm = {}
            for name, on in regions.items():
                if not on.any():
                    continue
                p99, top = 1000 * float(np.percentile(far[on], 99)), 1000 * float(far[on].max())
                moved_mm[name] = {"p99": round(p99, 3), "max": round(top, 3)}
                if name == "body" and top > CLIP_BODY_MM:
                    bad["animation"] = f"{anim.get('name')!r} moves the body {top:.2f} mm"
                if name.endswith("arm") and (p99 > CLIP_ARM_P99_MM or top > CLIP_ARM_MAX_MM):
                    bad.setdefault(name, f"{anim.get('name')!r} moves it {top:.1f} mm")
            row["moved_mm"] = moved_mm
        for label, (old, new) in torn.items():
            if _worse(new, old, HAND_TORN["curl_50"]):
                bad.setdefault(f"{label} hand", f"its skin tears in {anim.get('name')!r}")
        clips.append(row)
    return bad, {"clips": clips, "same_mesh": same_mesh}


def gate(original: Glb, conditioned: Glb, *, shipped: bool = False
         ) -> tuple[dict[str, str], dict[str, Any]]:
    """Posed checks and clips together. ``"animation"`` in the problems means
    the file as a whole, not one part."""
    bad, seen = compare(original, conditioned)
    clip_bad, clips = compare_clips(original, conditioned, shipped=shipped)
    return {**clip_bad, **bad}, {**seen, **clips}


def summary(measured: dict[str, Any]) -> dict[str, Any]:
    """The few numbers worth keeping in a report."""
    out: dict[str, Any] = {}
    for part in rc.PARTS:
        m = measured.get(part)
        if not m or m["conditioned"]["status"] != "ok":
            continue
        rows = {}
        for which in ("original", "conditioned"):
            r = m[which]
            if r["status"] != "ok":
                continue
            rows[which] = (
                {k: {"torn_pct": round(100 * r[k]["torn"], 2),
                     "crushed_pct": round(100 * r[k]["crushed"], 2)}
                 for k in ("curl_50", "curl_100")} if part.endswith("hand") else
                {"torn_pct": round(100 * r["torn"], 2),
                 "forearm_slide_mm": r["forearm_slide_mm"],
                 "wrist_thickness": r["wrist_thickness"]})
        out[part] = rows
    out["clips"] = measured.get("clips", [])
    return out
