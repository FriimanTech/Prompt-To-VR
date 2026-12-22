"""avatar_conditioning: arm twist joints + finger refit on real Uthana rigs.

``rigged_character.glb`` is the 52-joint download (Mixamo names, an ``Armature``
scaled 0.01 and rotated 90 degrees about X, a 157-vertex hand);
``uthana_walk_merged.glb`` is the same kind of rig with a walk clip merged in.
The mesh-offset variants reproduce the layout of the avatars that shipped with
stretched arms."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import numpy as np
import pytest

from ptv_orchestrator.events import EventBus
from ptv_orchestrator.pipeline import stage_avatar_conditioning as stage
from ptv_orchestrator.pipeline.character_artifacts import load_json
from ptv_orchestrator.pipeline.context import PipelineContext
from ptv_orchestrator.pipeline.orchestrator import _added_after_last_run
from ptv_orchestrator.pipeline.uthana import avatar_gate, finger_refit, pose_check
from ptv_orchestrator.pipeline.uthana import rig_conditioning as rc
from ptv_orchestrator.pipeline.uthana.gltf_io import Glb, GltfError
from ptv_orchestrator.settings import Settings
from ptv_orchestrator.storage import ProjectStore
from ptv_schemas import (
    AssetItem,
    AssetManifest,
    PlayerExperience,
    ProjectStage,
    ProjectStatus,
    ReferenceImageRequest,
)
from ptv_schemas.asset_manifest import AssetCategory, CharacterRole

REPO = Path(__file__).resolve().parents[3]
RIGGED = Path(__file__).parent / "fixtures" / "uthana" / "rigged_character.glb"
WALKING = REPO / "engine" / "runtime" / "tests" / "fixtures" / "uthana_walk_merged.glb"


def _conditioned(path: Path = RIGGED) -> tuple[Glb, rc.ConditioningReport]:
    glb = Glb.load(path)
    return glb, rc.condition(glb)


def _offset_mesh(dy: float) -> Glb:
    """The fixture with its mesh stored ``dy`` metres away from the skeleton and
    the offset folded into the inverse binds: the layout of real Uthana
    downloads (-0.958 m and +0.0375 m on the two avatars that shipped broken).
    It renders exactly like the fixture."""
    glb = Glb.load(RIGGED)
    skin = glb.doc["skins"][0]
    shift = np.eye(4)
    shift[1, 3] = dy
    ibms = rc._ibms(glb, skin) @ np.linalg.inv(shift)
    skin["inverseBindMatrices"] = rc.append_accessor(
        glb, ibms.transpose(0, 2, 1).reshape(-1, 16), "MAT4", 5126)
    for acc in {p["attributes"]["POSITION"] for m in glb.doc["meshes"] for p in m["primitives"]}:
        pos = rc.read_np(glb, acc) + [0.0, dy, 0.0]
        assert rc.write_in_place(glb, acc, pos)
        glb.doc["accessors"][acc]["min"] = pos.min(axis=0).tolist()
        glb.doc["accessors"][acc]["max"] = pos.max(axis=0).tolist()
    return glb


def _node(glb: Glb, normalized: str) -> int:
    return rc.names_of(glb)[normalized]


def _save(glb: Glb, path: Path) -> Path:
    glb.save(path)
    return path


# ---------------------------------------------------------------------------
# The mesh never moves at rest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dy", [0.0, -0.958, 0.0375])
def test_conditioning_never_moves_the_mesh_at_rest(dy):
    glb = _offset_mesh(dy)
    before = rc._skinned_prims(glb, 0, rc._world(glb))
    assert rc.condition(glb).status == "conditioned"
    after = rc._skinned_prims(glb, 0, rc._world(glb))
    assert rc.rest_shift(before, after) < rc.REST_TOLERANCE_M


def test_the_bind_matrix_that_stretched_the_arms_is_refused(monkeypatch):
    # What shipped: inv(world) with the mesh offset forgotten.
    monkeypatch.setattr(rc, "inverse_bind_for", lambda world, _skin: np.linalg.inv(world))
    original = _offset_mesh(-0.958)
    broken = _offset_mesh(-0.958)
    rc.condition(broken)
    assert any("rest pose" in p for p in rc.rule_problems(original, broken))
    # Every part it would ruin is handed back, and what comes out is safe.
    glb, report = rc.condition_checked(original)
    assert not report.changed
    assert {v["status"] for v in (*report.arms.values(), *report.hands.values())} == {"kept_original"}


# ---------------------------------------------------------------------------
# Arms
# ---------------------------------------------------------------------------


def test_twist_joints_sit_on_their_bones():
    glb, report = _conditioned()
    world = rc._world(glb)
    for side in rc.SIDES:
        assert report.arms[side]["status"] == "added"
        for bone, child, want in ((f"{side}forearm", f"{side}hand", rc.FOREARM_TWIST),
                                  (f"{side}arm", f"{side}forearm", rc.UPPER_ARM_TWIST)):
            b, c = _node(glb, bone), _node(glb, child)
            start, span = world[b][:3, 3], world[c][:3, 3] - world[b][:3, 3]
            twists = [k for k in glb.nodes[b]["children"] if "Twist" in glb.nodes[k]["name"]]
            at = [float((world[t][:3, 3] - start) @ span / (span @ span)) for t in twists]
            assert at == pytest.approx(list(want), abs=1e-4)
            for t in twists:
                assert t in glb.doc["skins"][0]["joints"]
                assert "rotation" not in glb.nodes[t]  # no rest roll of its own


@pytest.mark.parametrize("side", [0, 1])
def test_turning_the_palm_keeps_the_wrist_round_and_the_forearm_on_its_bone(side):
    before = pose_check.check_arm(pose_check.PosedAvatar(Glb.load(RIGGED)), side)
    after = pose_check.check_arm(pose_check.PosedAvatar(_conditioned()[0]), side)
    assert before["wrist_thickness"] < 0.85  # the candy wrapper
    assert after["wrist_thickness"] > 0.94
    assert after["forearm_slide_mm"] < 3.0
    assert after["torn_edges"] <= before["torn_edges"] + 2


def test_existing_twist_joints_are_left_alone():
    glb, _ = _conditioned()
    glb.doc["asset"]["extras"].pop(rc.MARKER)  # pretend it came like this
    report = rc.condition(glb, skip={"left hand": "test", "right hand": "test"})
    assert {a["status"] for a in report.arms.values()} == {"has_twist_joints"}
    assert not report.changed


# ---------------------------------------------------------------------------
# Hands
# ---------------------------------------------------------------------------


def _finger_joints(glb: Glb, side: int) -> dict[str, np.ndarray]:
    a = pose_check.PosedAvatar(glb)
    return {f: np.array([a.at(j) for j in chain]) for f, chain in a.fingers(side).items()}


def test_finger_joints_move_to_the_middle_of_the_finger():
    glb, report = _conditioned()
    a = pose_check.PosedAvatar(glb)
    for side, label in enumerate(rc.SIDES):
        assert report.hands[label]["status"] == "refitted", report.hands[label]
        for finger, chain in a.fingers(side).items():
            if finger == "thumb":
                continue  # its first joint is inside the heel of the hand
            tip = next(c for c in glb.nodes[chain[2]]["children"])
            assert tip in glb.doc["skins"][0]["joints"]
            for joint, toward in ((chain[1], chain[2]), (chain[2], tip)):
                p = a.at(joint)
                along = pose_check._unit(a.at(toward) - p)
                # Cut the finger's own surface at the joint; its middle is here.
                level = (a.welded - p) @ along
                own = a.weight_on(a.subtree(chain[0])) > 0.5
                tris = a.weld_of[a.raw_tris]
                centre = finger_refit._ring_centre(
                    a.welded, tris[own[tris].all(axis=1)], level, 0.0)
                assert centre is not None, (label, finger)
                middle = centre - p
                assert np.linalg.norm(middle) < 0.008, (label, finger)


def test_the_refit_does_not_depend_on_where_the_joints_were():
    """It reads the mesh: joints 2 cm out in any direction end up in the same
    place as joints that started close."""
    want = _finger_joints(_conditioned()[0], 1)
    glb = Glb.load(RIGGED)
    skin = glb.doc["skins"][0]
    world, ibms = rc._world(glb), rc._ibms(glb, skin)
    matrices = world[skin["joints"]] @ ibms
    a = pose_check.PosedAvatar(glb)
    for k, chain in enumerate(a.fingers(1).values()):
        shove = 0.02 * np.array([np.cos(k), np.sin(k), np.cos(2 * k)]) / np.sqrt(2)
        for j in chain:
            parent = glb.parents()[j]
            now = np.asarray(glb.world_matrices())
            target = np.append(world[j][:3, 3] + shove, 1.0)
            rc._set_translation(glb.nodes[j], (np.linalg.inv(now[parent]) @ target)[:3])
    world = rc._world(glb)
    ibms = np.stack([rc.inverse_bind_for(world[j], m) for j, m in zip(skin["joints"], matrices)])
    skin["inverseBindMatrices"] = rc.append_accessor(
        glb, ibms.transpose(0, 2, 1).reshape(-1, 16), "MAT4", 5126)
    assert rc.condition(glb).hands["right"]["status"] == "refitted"
    got = _finger_joints(glb, 1)
    for f in rc.FINGERS:
        np.testing.assert_allclose(got[f], want[f], atol=0.004, err_msg=f)


@pytest.mark.parametrize("side", [0, 1])
def test_curling_does_not_tear_the_hand(side):
    before = pose_check.check_hand(pose_check.PosedAvatar(Glb.load(RIGGED)), side)
    after = pose_check.check_hand(pose_check.PosedAvatar(_conditioned()[0]), side)
    assert after["curl_50"]["torn_edges"] == 0 and after["curl_50"]["crushed_edges"] == 0
    assert after["curl_100"]["torn"] <= max(before["curl_100"]["torn"], 0.01)


def test_a_finger_never_pulls_its_neighbour_above_the_web():
    glb, _ = _conditioned()
    a = pose_check.PosedAvatar(glb)
    chains = a.fingers(1)
    weight = {f: a.weight_on(a.subtree(c[0])) for f, c in chains.items()}
    for f, chain in chains.items():
        past = a.weight_on(a.subtree(chain[1])) > 0.5
        for other in rc.FINGERS:
            if other != f:
                assert weight[other][past].max(initial=0.0) < 0.02, (f, other)


def test_a_mesh_without_five_fingers_keeps_its_hand():
    glb = Glb.load(RIGGED)
    a = pose_check.PosedAvatar(glb)
    # Cut the little finger off the mesh.
    chain = a.fingers(1)["pinky"]
    base, tip = a.at(chain[0]), a.at(chain[2])
    along = pose_check._unit(tip - base)
    near = ((a.rest - base) @ along > -0.02) & \
        (np.linalg.norm(np.cross(a.rest - base, along), axis=1) < 0.018)
    prim = glb.doc["meshes"][0]["primitives"][0]
    tris = rc.read_np(glb, prim["indices"]).astype(int).reshape(-1, 3)
    keep = tris[~near[tris].any(axis=1)]
    prim["indices"] = rc.append_accessor(glb, keep.reshape(-1, 1), "SCALAR", 5125)
    report = rc.condition(glb)
    assert report.hands["right"]["status"] == "kept_original"
    assert "not 5" in report.hands["right"]["reason"] or "order" in report.hands["right"]["reason"]
    assert report.hands["left"]["status"] == "refitted"
    assert any("right hand" in w for w in report.warnings)


def test_the_hand_stays_put_on_the_controller():
    glb, report = _conditioned()
    old, new = pose_check.PosedAvatar(Glb.load(RIGGED)), pose_check.PosedAvatar(glb)
    for side, label in enumerate(rc.SIDES):
        assert report.hands[label]["grip"]["kept"] == "original"
        hand = _node(glb, f"{label}hand")
        marker = next(c for c in glb.nodes[hand]["children"]
                      if glb.nodes[c]["name"].endswith(rc.GRIP_FRAME))
        want = rc.grip_frame(side, old.at(hand), _finger_joints(Glb.load(RIGGED), side))
        got = new.rest_world[marker]
        np.testing.assert_allclose(pose_check._pure(got), want[:3, :3], atol=1e-4)
        np.testing.assert_allclose(got[:3, 3], want[:3, 3], atol=1e-5)
        np.testing.assert_allclose(new.palm_normal(side), old.palm_normal(side), atol=1e-4)


def test_the_curl_matches_the_engine():
    src = (REPO / "engine/runtime/src/mechanics/builtin/FingerCurl.h").read_text(encoding="utf-8")
    full = re.search(r"kFull\[3\] = \{([\d.]+)f \* kDeg, ([\d.]+)f \* kDeg, ([\d.]+)f", src)
    assert [float(v) for v in full.groups()] == pytest.approx(np.degrees(pose_check.FULL_CURL))
    assert "a * (1.25f - 0.25f * a)" in src and "a * (0.70f + 0.30f * a)" in src
    pose = (REPO / "engine/runtime/src/mechanics/builtin/hand_pose/HandPoseMechanic.cpp"
            ).read_text(encoding="utf-8")
    assert f"kThumbAdduct = {pose_check.THUMB_ADDUCT}f" in pose
    assert "kThumbFlex[3] = {0.15f, 0.35f, 0.40f}" in pose


# ---------------------------------------------------------------------------
# Uthana's animations
# ---------------------------------------------------------------------------


def test_every_clip_plays_the_same():
    original = Glb.load(WALKING)
    glb, report = rc.condition_checked(original)
    assert report.status == "conditioned"
    assert rc.rule_problems(original, glb) == []
    bad, seen = avatar_gate.compare_clips(original, glb)
    assert bad == {}
    assert [c["clip"] for c in seen["clips"]] == [a["name"] for a in original.doc["animations"]]
    for clip in seen["clips"]:
        assert clip["joint_turn_error"] < 1e-5 and clip["joint_drift_mm"] < 0.01
        assert clip["moved_mm"]["body"]["max"] < 0.1
        for side in rc.SIDES:
            assert clip["moved_mm"][f"{side} arm"]["p99"] < 1.0


def test_a_shipped_lod_is_not_judged_on_vertex_positions():
    """An undecimated LOD0 has the same vertices with weights rounded to 8 bits;
    that once cost an avatar both of its arms."""
    original = Glb.load(WALKING)
    glb, _ = rc.condition_checked(original)
    prim = glb.doc["meshes"][0]["primitives"][0]["attributes"]
    weights = rc.read_np(glb, prim["WEIGHTS_0"])
    rc.write_in_place(glb, prim["WEIGHTS_0"], np.round(weights * 60) / 60)  # coarser than 8 bits
    assert avatar_gate.compare_clips(original, glb)[0]
    bad, seen = avatar_gate.compare_clips(original, glb, shipped=True)
    assert bad == {}
    assert all("moved_mm" not in c for c in seen["clips"])


def test_an_avatar_with_no_clips_has_nothing_to_fail():
    original = Glb.load(RIGGED)
    bad, seen = avatar_gate.compare_clips(original, rc.condition_checked(original)[0])
    assert bad == {} and seen["clips"] == []


def _break_rename(g):
    g.nodes[_node(g, "spine")]["name"] = "Backbone"


def _break_rotation(g):
    g.nodes[_node(g, "leftforearm")]["rotation"] = [0.0, 0.0, 0.0, 1.0]


def _break_keys(g):
    out = g.doc["animations"][0]["samplers"][3]["output"]
    rc.write_in_place(g, out, rc.read_np(g, out) * 0.5)


def _break_channels(g):
    g.doc["animations"][0]["channels"].pop()


def _break_joint_order(g):
    j = g.doc["skins"][0]["joints"]
    j[3], j[4] = j[4], j[3]


@pytest.mark.parametrize("damage, says", [
    (_break_rename, "renamed"), (_break_rotation, "rest rotation"), (_break_keys, "keyframes"),
    (_break_channels, "channels"), (_break_joint_order, "skin joints")])
def test_each_animation_rule_catches_its_own_damage(damage, says):
    original = Glb.load(WALKING)
    glb, _ = _conditioned(WALKING)
    assert rc.rule_problems(original, glb) == []
    damage(glb)
    assert any(says in p for p in rc.rule_problems(original, glb))


def test_a_hand_whose_fingers_a_clip_moves_is_left_alone():
    glb = Glb.load(WALKING)
    anim = glb.doc["animations"][0]
    joint = _node(glb, "lefthandindex2")
    anim["samplers"].append({"input": rc.append_accessor(glb, np.array([[0.0], [1.0]]), "SCALAR", 5126),
                             "output": rc.append_accessor(glb, np.ones((2, 3)), "VEC3", 5126)})
    anim["channels"].append({"sampler": len(anim["samplers"]) - 1,
                             "target": {"node": joint, "path": "translation"}})
    report = rc.condition(glb)
    assert report.hands["left"]["status"] == "kept_original"
    assert "move these joints" in report.hands["left"]["reason"]
    assert report.hands["right"]["status"] == "refitted"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_the_gate_passes_a_good_result():
    original = Glb.load(RIGGED)
    glb, report = rc.condition_checked(original, lambda a, b: avatar_gate.gate(a, b)[0])
    assert report.warnings == []
    assert {h["status"] for h in report.hands.values()} == {"refitted"}


def test_the_gate_refuses_hard_weights_on_one_hand_only(monkeypatch):
    """Skin tied rigidly to single joints, as in the version that shipped."""
    real = finger_refit.fit_hand

    def rigid(points, triangles, wrist, old):
        fit = real(points, triangles, wrist, old)
        if wrist[0] < 0:  # one side of the body
            hard = np.zeros_like(fit.weights)
            hard[np.arange(len(hard)), fit.weights.argmax(axis=1)] = 1.0
            fit.weights = hard
        return fit

    monkeypatch.setattr(rc, "fit_hand", rigid)
    original = Glb.load(RIGGED)
    glb, report = rc.condition_checked(original, lambda a, b: avatar_gate.gate(a, b)[0])
    status = sorted(h["status"] for h in report.hands.values())
    assert status == ["kept_original", "refitted"]
    refused = next(s for s, h in report.hands.items() if h["status"] == "kept_original")
    assert "of its skin" in report.hands[refused]["reason"]
    # The refused hand is exactly Uthana's.
    a, b = pose_check.PosedAvatar(original), pose_check.PosedAvatar(glb)
    side = rc.SIDES.index(refused)
    for x, y in zip(a.fingers(side).values(), b.fingers(side).values()):
        for j, k in zip(x, y):
            np.testing.assert_allclose(a.at(j), b.at(k), atol=1e-6)


def test_the_gate_refuses_an_arm_pulled_off_its_bone():
    original = _offset_mesh(0.0375)  # the smaller, sideways-sliding case
    glb = _offset_mesh(0.0375)
    rc.condition(glb)
    skin = glb.doc["skins"][0]
    ibms = rc._ibms(glb, skin)
    world = rc._world(glb)
    for col, j in enumerate(skin["joints"]):
        if "Twist" in glb.nodes[j]["name"]:
            ibms[col] = np.linalg.inv(world[j])
    skin["inverseBindMatrices"] = rc.append_accessor(
        glb, ibms.transpose(0, 2, 1).reshape(-1, 16), "MAT4", 5126)
    assert any("rest pose" in p for p in rc.rule_problems(original, glb))


# ---------------------------------------------------------------------------
# Idempotency and skips
# ---------------------------------------------------------------------------


def test_deterministic_and_idempotent(tmp_path):
    first = _save(_conditioned()[0], tmp_path / "a.glb")
    second = _save(_conditioned()[0], tmp_path / "b.glb")
    assert first.read_bytes() == second.read_bytes()
    again = Glb.load(first)
    report = rc.condition(again)
    assert report.status == "already_conditioned" and not report.changed


def test_an_older_version_is_never_patched():
    glb, _ = _conditioned()
    glb.doc["asset"]["extras"][rc.MARKER]["version"] = 1
    with pytest.raises(GltfError, match="older version"):
        rc.condition(glb)


def test_a_glb_without_a_skin_is_skipped():
    glb = Glb.load(RIGGED)
    glb.doc["skins"] = []
    report = rc.condition(glb)
    assert report.status == "skipped" and not report.changed


# ---------------------------------------------------------------------------
# The stage
# ---------------------------------------------------------------------------


def _project(tmp_path: Path, experience: PlayerExperience, *, role=CharacterRole.player_avatar):
    settings = Settings(projects_dir=tmp_path / "projects", engine_dir=tmp_path / "engine",
                        samples_dir=tmp_path / "samples", repo_root=tmp_path,
                        openai_api_key=None)
    store = ProjectStore(settings.projects_dir)
    pid = store.create("Range", "A shooting range.", player_experience=experience).project_id
    items = [AssetItem(id="hero", name="Hero", category=AssetCategory.character,
                       character_role=role, style_notes="player body",
                       reference=ReferenceImageRequest(prompt="a soldier"),
                       target_scale_meters=1.8, rigged=True)]
    store.save_asset_manifest(pid, AssetManifest(prompt_id="range", items=items))
    d = store.dir_for(pid) / "assets" / "hero"
    d.mkdir(parents=True)
    shutil.copy(RIGGED, d / "model_rigged.glb")
    shutil.copy(WALKING, d / "model_animated.glb")
    ctx = PipelineContext(project_id=pid, settings=settings, store=store, bus=EventBus())
    return ctx, d


def _latest(ctx: PipelineContext):
    state = ctx.store.load_state(ctx.project_id)
    return next(r for r in reversed(state.stages) if r.stage == ProjectStage.avatar_conditioning)


def _report(ctx: PipelineContext) -> dict:
    return load_json(ctx.project_dir / stage.REPORT_NAME)


def test_stage_conditions_the_avatars_primary_glb_only(tmp_path):
    ctx, d = _project(tmp_path, PlayerExperience.full_avatar)
    rigged_before = (d / "model_rigged.glb").read_bytes()
    stage.run(ctx)
    assert _latest(ctx).status == ProjectStatus.succeeded
    assert rc.is_conditioned(Glb.load(d / "model_animated.glb"))
    assert (d / "model_rigged.glb").read_bytes() == rigged_before
    assert not list(d.rglob("*.tmp"))
    assert (d / stage.BACKUP_DIR / "model_animated.glb").read_bytes() == WALKING.read_bytes()
    from ptv_orchestrator.pipeline.stage_asset_normalize import pick_primary_glb
    assert pick_primary_glb(d) == d / "model_animated.glb"
    hero = _report(ctx)["avatars"]["hero"]
    assert hero["glb"].endswith("assets/hero/model_animated.glb")
    assert hero["measured"]["left hand"]["conditioned"]["curl_50"]["torn_pct"] < 0.5
    assert hero["measured"]["clips"]

    once = (d / "model_animated.glb").read_bytes()
    stage.run(ctx)
    assert (d / "model_animated.glb").read_bytes() == once
    again = _report(ctx)
    assert again["status"] == "unchanged"
    assert again["avatars"]["hero"]["measured"] == hero["measured"]  # not lost


def test_stage_redoes_an_older_version_from_the_original(tmp_path):
    ctx, d = _project(tmp_path, PlayerExperience.full_avatar)
    stage.run(ctx)
    want = (d / "model_animated.glb").read_bytes()
    old = Glb.load(WALKING)
    old.doc["asset"].setdefault("extras", {})[rc.MARKER] = {"version": 1}
    old.nodes[_node(old, "leftforearm")]["translation"] = [9.0, 9.0, 9.0]  # it did damage
    old.save(d / "model_animated.glb")
    stage.run(ctx)
    assert (d / "model_animated.glb").read_bytes() == want


def test_stage_refreshes_a_stale_original(tmp_path):
    ctx, d = _project(tmp_path, PlayerExperience.full_avatar)
    stage.run(ctx)
    # uthana_animation runs again and writes a different avatar.
    shutil.copy(RIGGED, d / "model_animated.glb")
    stage.run(ctx)
    assert (d / stage.BACKUP_DIR / "model_animated.glb").read_bytes() == RIGGED.read_bytes()
    assert "animations" not in Glb.load(d / "model_animated.glb").doc


def test_stage_says_what_to_do_when_the_original_is_gone(tmp_path):
    ctx, d = _project(tmp_path, PlayerExperience.full_avatar)
    old = Glb.load(WALKING)
    old.doc["asset"].setdefault("extras", {})[rc.MARKER] = {"version": 1}
    old.save(d / "model_animated.glb")
    with pytest.raises(stage.AvatarConditioningError, match="uthana_animation"):
        stage.run(ctx)


def test_stage_skips_hands_only_games_and_npcs(tmp_path):
    for i, (experience, role, reason) in enumerate((
            (PlayerExperience.hands_only, CharacterRole.player_avatar, "hands_only"),
            (PlayerExperience.full_avatar, CharacterRole.npc, "no_player_avatar"))):
        ctx, d = _project(tmp_path / str(i), experience, role=role)
        stage.run(ctx)
        assert _latest(ctx).status == ProjectStatus.succeeded
        assert (d / "model_animated.glb").read_bytes() == WALKING.read_bytes()
        assert _report(ctx)["reason"] == reason


def test_a_part_decimation_ruins_goes_back_to_uthana(tmp_path, monkeypatch):
    ctx, d = _project(tmp_path, PlayerExperience.full_avatar)
    stage.run(ctx)
    source = d / "model_animated.glb"
    lod0 = tmp_path / "lod0.glb"
    shutil.copy(source, lod0)
    copy_original = lambda original, out: shutil.copy(original, out)  # noqa: E731
    assert stage.check_shipped_lod(ctx, "hero", source, lod0, copy_original) == {}
    assert _report(ctx)["avatars"]["hero"]["shipped_lod0"]["sha256"]

    # The next LOD0 comes out with the right hand's weights scrambled.
    ruined = Glb.load(source)
    a = pose_check.PosedAvatar(ruined)
    prim = ruined.doc["meshes"][0]["primitives"][0]["attributes"]
    on = (np.isin(np.asarray(a.joints), list(a.subtree(_node(ruined, "righthand"))))[a.jidx]
          * a.wts).sum(axis=1) > 0.99
    joints = rc.read_np(ruined, prim["JOINTS_0"])
    joints[on] = np.random.default_rng(0).permutation(joints[on])
    rc.write_in_place(ruined, prim["JOINTS_0"], joints)
    ruined.save(lod0)
    bad = stage.check_shipped_lod(ctx, "hero", source, lod0, copy_original)
    assert "right hand" in bad and "left hand" not in bad
    stage.recondition(ctx, "hero", source, {"right hand": bad["right hand"]})
    hero = _report(ctx)["avatars"]["hero"]
    assert hero["hands"]["right"]["status"] == "kept_original"
    assert hero["hands"]["left"]["status"] == "refitted"
    assert "after decimation" in hero["kept_original"]["right hand"]


# ---------------------------------------------------------------------------
# Hand detail in the optimizer
# ---------------------------------------------------------------------------


def test_the_optimizer_reserves_triangles_for_the_hands(tmp_path):
    from ptv_orchestrator.pipeline import stage_asset_optimize as opt

    tools = sorted((t for t in (REPO / "engine" / "build").rglob("ptv_glb_optimize*")
                    if t.is_file() and t.suffix in ("", ".exe")), key=lambda t: t.stat().st_mtime)
    if not tools or not opt._knows_hand_detail(tools[-1]):
        pytest.skip("no current ptv_glb_optimize is built")
    tool = tools[-1]

    source = _save(_conditioned()[0], tmp_path / "avatar.glb")
    hands = opt._hand_joints(source)
    assert [rc.normalize_joint_name(h) for h in hands] == ["lefthand", "righthand"]

    def on_hands(path: Path) -> int:
        a = pose_check.PosedAvatar(Glb.load(path))
        on = a.weight_on(set().union(*(a.subtree(_node(a.glb, f"{s}hand")) for s in rc.SIDES)))
        return int((on[a.weld_of[a.raw_tris]] > 0.5).all(axis=1).sum())

    plain, kept = tmp_path / "plain.glb", tmp_path / "kept.glb"
    opt._decimate(tool, source, plain, 3000, [])
    opt._decimate(tool, source, kept, 3000, hands)
    total = pose_check.PosedAvatar(Glb.load(kept)).raw_tris.shape[0]
    assert total <= 3000 * 1.02
    assert on_hands(kept) > 1.5 * on_hands(plain)


# ---------------------------------------------------------------------------
# Resume on a project that predates the stage
# ---------------------------------------------------------------------------


def test_resume_does_not_rerun_a_finished_game_for_a_newly_added_stage():
    order = [ProjectStage.uthana_animation, ProjectStage.avatar_conditioning,
             ProjectStage.asset_normalization, ProjectStage.quest_build]
    done = {ProjectStage.uthana_animation: ProjectStatus.succeeded,
            ProjectStage.asset_normalization: ProjectStatus.succeeded,
            ProjectStage.quest_build: ProjectStatus.succeeded}
    assert _added_after_last_run(ProjectStage.avatar_conditioning, 1, order, done)
    # Never reached (the run stopped before it): resume runs it.
    stopped = {ProjectStage.uthana_animation: ProjectStatus.failed}
    assert not _added_after_last_run(ProjectStage.avatar_conditioning, 1, order, stopped)
    # Ran and failed: resume runs it.
    failed = {**done, ProjectStage.avatar_conditioning: ProjectStatus.failed}
    assert not _added_after_last_run(ProjectStage.avatar_conditioning, 1, order, failed)
