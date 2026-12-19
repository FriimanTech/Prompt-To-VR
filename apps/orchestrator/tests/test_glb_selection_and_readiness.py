"""Which GLB stands for an asset, and what happens when it is the wrong one.

The rescue-mission run: a Uthana character's run clip failed, its merge never
happened, and the primary-GLB picker -- which ranked any name containing
"animated" first -- chose Uthana's shared idle clip
``uthana_motions/Idle_Animation._Used_for_all_Uthana_Animated_3D_Assets.glb``,
a file with no mesh. asset_contract then failed with "no vertices to bound".
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from ptv_orchestrator.events import EventBus
from ptv_orchestrator.pipeline import model_frame, stage_asset_contract, stage_quest_build
from ptv_orchestrator.pipeline.context import PipelineContext
from ptv_orchestrator.pipeline.stage_asset_normalize import (
    NormalizationContractError,
    is_pipeline_working_file,
    pick_primary_glb,
    readiness_problems,
    run as normalize_run,
)
from ptv_orchestrator.settings import Settings
from ptv_orchestrator.storage import ProjectStore
from ptv_schemas import AssetItem, AssetManifest, ProjectStage, ProjectStatus, ReferenceImageRequest
from ptv_schemas.asset_manifest import AssetCategory

IDLE_CLIP = "Idle_Animation._Used_for_all_Uthana_Animated_3D_Assets.glb"


def _glb(doc: dict) -> bytes:
    j = json.dumps({"asset": {"version": "2.0"}, **doc}).encode()
    j += b" " * ((4 - len(j) % 4) % 4)
    chunk = struct.pack("<II", len(j), 0x4E4F534A) + j
    return struct.pack("<III", 0x46546C67, 2, 12 + len(chunk)) + chunk


MESH = _glb({"meshes": [{"primitives": [{"attributes": {}}]}], "materials": [{}],
             "nodes": [{"mesh": 0}]})
SKINNED = _glb({"meshes": [{"primitives": [{"attributes": {}}]}], "materials": [{}],
                "nodes": [{"mesh": 0, "skin": 0}, {"name": "hips"}],
                "skins": [{"joints": [1]}]})
CLIP_ONLY = _glb({"nodes": [{"name": "hips"}], "animations": [{"channels": [], "samplers": []}]})


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------------------
# Picker
# ---------------------------------------------------------------------------


def test_uthana_motion_clips_are_never_the_asset(tmp_path):
    d = tmp_path / "civilian"
    _write(d / "model.glb", MESH)
    _write(d / "model_uthana_rigged.glb", SKINNED)
    _write(d / "uthana_motions" / IDLE_CLIP, CLIP_ONLY)
    _write(d / "uthana_motions" / "neutral-str5-ms1.3-deg0.root.glb", CLIP_ONLY)
    assert pick_primary_glb(d).name == "model_uthana_rigged.glb"


def test_merged_animated_model_still_wins(tmp_path):
    d = tmp_path / "civilian"
    _write(d / "model_uthana_rigged.glb", SKINNED)
    _write(d / "model_animated.glb", SKINNED)
    _write(d / "uthana_motions" / IDLE_CLIP, CLIP_ONLY)
    assert pick_primary_glb(d).name == "model_animated.glb"


def test_a_meshless_candidate_is_skipped(tmp_path):
    d = tmp_path / "asset"
    _write(d / "model_animated.glb", CLIP_ONLY)
    _write(d / "model_rigged.glb", SKINNED)
    assert pick_primary_glb(d).name == "model_rigged.glb"


def test_a_retired_rig_never_wins(tmp_path):
    d = tmp_path / "asset"
    _write(d / ".superseded" / "model_rigged.glb", SKINNED)
    _write(d / "model_uthana_rigged.glb", SKINNED)
    assert pick_primary_glb(d).name == "model_uthana_rigged.glb"


def test_working_file_rule(tmp_path):
    d = tmp_path / "a"
    assert is_pipeline_working_file(d / "uthana_motions" / "x.glb", d)
    assert is_pipeline_working_file(d / ".superseded" / "model_rigged.glb", d)
    assert is_pipeline_working_file(d / ".rig_download" / "model.glb", d)
    assert is_pipeline_working_file(d / "walk.root.glb", d)
    assert not is_pipeline_working_file(d / "model_animated.glb", d)
    assert not is_pipeline_working_file(d / "a_lod0.glb", d)


# ---------------------------------------------------------------------------
# Normalization: meshless files and the readiness check
# ---------------------------------------------------------------------------


def _ctx(tmp_path: Path, items: list[str]) -> PipelineContext:
    settings = Settings(projects_dir=tmp_path / "projects", engine_dir=tmp_path / "engine",
                        samples_dir=tmp_path / "samples", repo_root=tmp_path)
    store = ProjectStore(settings.projects_dir)
    state = store.create("Rescue", "escort two civilians")
    store.save_asset_manifest(state.project_id, AssetManifest(prompt_id="p", items=[
        AssetItem(id=i, name=i, category=AssetCategory.character, style_notes="x",
                  reference=ReferenceImageRequest(prompt="x"), target_scale_meters=1.8)
        for i in items
    ]))
    return PipelineContext(project_id=state.project_id, settings=settings, store=store,
                           bus=EventBus())


def _ledger(ctx, name: str, data: dict) -> None:
    (ctx.project_dir / name).write_text(json.dumps(data), encoding="utf-8")


def _latest(ctx, stage):
    state = ctx.store.load_state(ctx.project_id)
    return [r for r in state.stages if r.stage == stage][-1].status


def test_a_meshless_glb_is_never_vouched_for(tmp_path):
    ctx = _ctx(tmp_path, ["fx"])
    _write(ctx.project_dir / "assets" / "fx" / "clip.glb", CLIP_ONLY)
    normalize_run(ctx)
    report = json.loads((ctx.project_dir / "asset_normalization.json").read_text())
    # The only file has no mesh, so nothing is picked: never ok / warn_no_material.
    assert report["fx"]["status"] == "missing"


def test_incomplete_uthana_animation_fails_normalization(tmp_path):
    ctx = _ctx(tmp_path, ["civilian_b"])
    _write(ctx.project_dir / "assets" / "civilian_b" / "model_uthana_rigged.glb", SKINNED)
    _write(ctx.project_dir / "assets" / "civilian_b" / "uthana_motions" / IDLE_CLIP, CLIP_ONLY)
    _ledger(ctx, "uthana_rig.json", {"civilian_b": {"status": "rigged"}})
    _ledger(ctx, "asset_animation.json", {"civilian_b": {
        "status": "incomplete", "provider": "uthana",
        "missing": [{"key": "run", "motion_name": "rushed-str5-ms3.6-deg0", "error": "x"}]}})
    with pytest.raises(NormalizationContractError, match="resume from uthana_animation"):
        normalize_run(ctx)
    assert _latest(ctx, ProjectStage.asset_normalization) == ProjectStatus.failed
    # The index is still written, and it names the rigged model, not the clip.
    report = json.loads((ctx.project_dir / "asset_normalization.json").read_text())
    assert report["civilian_b"]["glb_path"].endswith("model_uthana_rigged.glb")


def test_animated_record_must_match_the_picked_file(tmp_path):
    report = {"hero": {"status": "ok", "num_skins": 1,
                       "glb_path": "projects/p/assets/hero/model_uthana_rigged.glb"}}
    (tmp_path / "asset_animation.json").write_text(json.dumps({"hero": {
        "status": "animated", "provider": "uthana",
        "animated_glb": "projects/p/assets/hero/model_animated.glb"}}))
    problems = readiness_problems(tmp_path, report)
    assert len(problems) == 1 and "model_animated.glb" in problems[0]


def test_tripo_animation_left_off_is_not_a_problem(tmp_path):
    report = {"brute": {"status": "ok", "num_skins": 1,
                        "glb_path": "projects/p/assets/brute/model_rigged.glb"}}
    (tmp_path / "asset_rig.json").write_text(json.dumps({"brute": {"status": "rigged"}}))
    (tmp_path / "asset_animation.json").write_text(json.dumps({"brute": {"status": "not_rigged"}}))
    assert readiness_problems(tmp_path, report) == []


def test_rigged_asset_without_a_skin_is_a_problem(tmp_path):
    report = {"hero": {"status": "ok", "num_skins": 0,
                       "glb_path": "projects/p/assets/hero/model.glb"}}
    (tmp_path / "uthana_rig.json").write_text(json.dumps({"hero": {"status": "rigged"}}))
    assert "no skin" in readiness_problems(tmp_path, report)[0]


# ---------------------------------------------------------------------------
# Model frame + asset contract wording
# ---------------------------------------------------------------------------


def test_frame_of_a_meshless_clip_names_the_real_problem(tmp_path):
    clip = _write(tmp_path / "uthana_motions" / IDLE_CLIP, CLIP_ONLY)
    frame = model_frame.try_measure(clip, rigged=True)
    assert frame["status"] == "failed"
    assert "animation-only clip" in frame["reason"]


def test_contract_error_points_at_uthana_animation_and_skips_socket_footer():
    frame = {"status": "failed", "rigged": True,
             "reason": "x.glb has no mesh to measure; it looks like an animation-only clip",
             "source_glb": f"C:/p/assets/civilian_b/uthana_motions/{IDLE_CLIP}"}
    report = {"civilian_b": {"status": "skipped", "frame": frame}}
    frames, sockets = stage_asset_contract._blocking_failures(report, {})
    assert sockets == [] and len(frames) == 1
    text = stage_asset_contract._contract_error_text(frames, sockets)
    assert "Resume from uthana_animation" in text
    assert "model frames that could not be measured" in text
    assert "ptv_glb_sockets" not in text


def test_socket_failures_keep_their_footer():
    report = {"pistol": {"status": "missing", "reason": "not on disk"}}
    frames, sockets = stage_asset_contract._blocking_failures(report, {})
    text = stage_asset_contract._contract_error_text(frames, sockets)
    assert "ptv_glb_sockets" in text and "model frames" not in text


# ---------------------------------------------------------------------------
# APK packaging
# ---------------------------------------------------------------------------


def test_apk_skips_animation_working_files(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    assets = project / "assets" / "civilian"
    _write(assets / "model_animated.glb", SKINNED)
    _write(assets / "uthana_motions" / IDLE_CLIP, CLIP_ONLY)
    _write(assets / "uthana_motions" / "walk.root.glb", CLIP_ONLY)
    _write(assets / ".superseded" / "model_rigged.glb", SKINNED)
    for name in ("_package_textures", "_compile_shaders", "_package_engine_assets"):
        monkeypatch.setattr(stage_quest_build, name, lambda *a, **k: [])
    ctx = SimpleNamespace(project_dir=project, settings=SimpleNamespace(engine_dir=tmp_path))
    build = tmp_path / "build"
    notes = stage_quest_build._package_assets(ctx, build)
    staged = sorted(
        p.relative_to(build / "app" / "src" / "main" / "assets").as_posix()
        for p in (build / "app" / "src" / "main" / "assets").rglob("*.glb")
    )
    assert staged == ["assets/civilian/model_animated.glb"]
    assert any("3 pipeline working GLB" in n for n in notes)
