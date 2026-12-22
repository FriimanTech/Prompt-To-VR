"""Stage 9d: condition the player's full-body avatar rig for first person.

Runs after ``uthana_animation`` (the animated GLB exists) and before
``asset_normalization`` (so everything downstream -- validation, sockets,
decimation, the scene's skin -- sees the conditioned mesh). Free and
deterministic: no provider call, no model call.

Only the player's own avatar, and only in a Full Player Avatar game: it is
the one character whose forearms and fingers sit in front of the player's
eyes and follow the controllers. NPCs keep the rig they were given.

What it does (see ``uthana/rig_conditioning.py``):

* adds twist joints to the forearms and upper arms, so a turned palm rolls the
  whole forearm instead of wringing the wrist;
* moves the finger joints into the fingers and skins the fingers to them.

Each hand and arm is judged on the posed mesh, against Uthana's own, and one
that comes out worse stays as Uthana made it (``uthana/avatar_gate.py``). The
same check runs once more in ``asset_optimization`` on the decimated LOD0 the
headset really draws (:func:`check_shipped_lod`).

The avatar's primary GLB is edited in place and stamped with
``asset.extras.ptv_avatar_conditioning``; the file as Uthana's merge wrote it is
kept under ``.pre_conditioning/`` and is what every conditioning starts from, so
a file from an older version of this stage is redone from the original, never
patched. ``avatar_conditioning.json`` records what was done and measured.

To refresh an EXISTING game without re-running anything paid:
avatar_conditioning -> asset_normalization -> asset_optimization ->
scene_compile -> quest_build (or the project page's "Refresh player avatar").
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable, Optional

from ptv_schemas import PlayerExperience, ProjectStage, ProjectStatus
from ptv_schemas.asset_manifest import AssetCategory, CharacterRole

from ..fsutil import replace_with_retry, unlink_with_retry
from .character_artifacts import load_json, rel, save_json, sha256_file
from .context import PipelineContext, StageResult
from .stage_asset_normalize import pick_primary_glb
from .uthana import avatar_gate
from .uthana.gltf_io import Glb, GltfError
from .uthana.rig_conditioning import (
    PARTS,
    VERSION,
    ConditioningReport,
    condition_checked,
    conditioned_version,
)

_STAGE = ProjectStage.avatar_conditioning
REPORT_NAME = "avatar_conditioning.json"
BACKUP_DIR = ".pre_conditioning"


class AvatarConditioningError(RuntimeError):
    """The avatar's GLB could not be read, restored or written back."""


def player_avatar_ids(ctx: PipelineContext) -> list[str]:
    try:
        manifest = ctx.asset_manifest or ctx.store.load_asset_manifest(ctx.project_id)
    except Exception:  # noqa: BLE001
        return []
    return [
        i.id for i in manifest.items
        if i.category == AssetCategory.character
        and i.character_role == CharacterRole.player_avatar
    ]


def original_of(glb_path: Path) -> Path:
    """Where the file as Uthana's merge wrote it is kept."""
    return glb_path.parent / BACKUP_DIR / glb_path.name


def _replace(path: Path, write: Callable[[Path], None]) -> None:
    tmp = path.with_name(f"{path.name}.conditioning.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        write(tmp)
        replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            unlink_with_retry(tmp)


def _load_original(glb_path: Path) -> Glb:
    """The unconditioned avatar, keeping the copy of it up to date.

    A file with no stamp is what the animation stage just wrote, so it becomes
    the copy even when an older one is there: conditioning last month's avatar
    again would quietly undo a new rig or new clips."""
    current = Glb.load(glb_path)
    backup = original_of(glb_path)
    if not conditioned_version(current):
        _replace(backup, lambda tmp: shutil.copy2(glb_path, tmp))
        return current
    if not backup.is_file():
        raise AvatarConditioningError(
            f"{glb_path.name} was conditioned by version {conditioned_version(current)} of this "
            f"stage and its original ({BACKUP_DIR}/{glb_path.name}) is gone. Run "
            "uthana_animation again (free: every clip is reused), then this stage.")
    original = Glb.load(backup)
    if conditioned_version(original):
        raise AvatarConditioningError(f"{BACKUP_DIR}/{glb_path.name} is not an original")
    return original


def condition_avatar(glb_path: Path, skip: Optional[dict[str, str]] = None
                     ) -> tuple[ConditioningReport, dict[str, Any]]:
    """Condition one avatar from its original and write it back. ``skip`` maps
    parts to why they must stay as rigged."""
    original = _load_original(glb_path)
    measured: dict[str, Any] = {}

    def judge(before: Glb, after: Glb) -> dict[str, str]:
        nonlocal measured
        bad, measured = avatar_gate.gate(before, after)
        if "animation" in bad:
            raise GltfError(bad["animation"])
        return bad

    glb, report = condition_checked(original, judge, skip)
    if report.changed:
        _replace(glb_path, glb.save)
    elif conditioned_version(Glb.load(glb_path)):
        # Nothing is left to change, but an older version did change it.
        _replace(glb_path, lambda tmp: shutil.copy2(original_of(glb_path), tmp))
    return report, avatar_gate.summary(measured) if measured else {}


def check_shipped_lod(
    ctx: PipelineContext, asset_id: str, source: Path, lod0: Path,
    build_original_lod0: Callable[[Path, Path], None],
) -> dict[str, str]:
    """Judge the LOD0 that ships. Returns the parts that must go back to how
    Uthana rigged them; the caller conditions again without them and rebuilds.

    ``build_original_lod0(original, out)`` decimates the original exactly as
    ``lod0`` was made, so decimation itself is not held against anyone."""
    if not source.is_file() or conditioned_version(Glb.load(source)) != VERSION:
        return {}
    report_path = ctx.project_dir / REPORT_NAME
    report = load_json(report_path)
    entry = (report.get("avatars") or {}).get(asset_id) or {}
    key = sha256_file(lod0)
    done = entry.get("shipped_lod0") or {}
    if done.get("sha256") == key:
        return {}
    work = ctx.project_dir / "builds" / "avatar_check" / asset_id
    work.mkdir(parents=True, exist_ok=True)
    before = work / "original_lod0.glb"
    build_original_lod0(original_of(source), before)
    bad, measured = avatar_gate.gate(Glb.load(before), Glb.load(lod0), shipped=True)
    open_parts = {p for p in PARTS if p not in (entry.get("kept_original") or {})}
    whole = bad.pop("animation", None)
    if whole:
        raise AvatarConditioningError(f"{asset_id}: decimated avatar: {whole}")
    bad = {p: f"after decimation, {why}" for p, why in bad.items() if p in open_parts}
    if not bad:
        entry["shipped_lod0"] = {"sha256": key, **avatar_gate.summary(measured)}
        report.setdefault("avatars", {})[asset_id] = entry
        save_json(report_path, report)
    return bad


def recondition(ctx: PipelineContext, asset_id: str, source: Path,
                bad: dict[str, str]) -> None:
    """Condition again without ``bad`` parts, and say so in the report."""
    report_path = ctx.project_dir / REPORT_NAME
    report = load_json(report_path)
    entry = (report.get("avatars") or {}).get(asset_id) or {}
    result, measured = condition_avatar(source, {**(entry.get("kept_original") or {}), **bad})
    report.setdefault("avatars", {})[asset_id] = _entry(ctx, source, result, measured)
    save_json(report_path, report)


def _entry(ctx: PipelineContext, glb_path: Path, result: ConditioningReport,
           measured: dict[str, Any]) -> dict[str, Any]:
    kept = {f"{side} {part[:-1]}": e.get("reason", "")
            for part, sides in (("hands", result.hands), ("arms", result.arms))
            for side, e in sides.items() if e.get("status") == "kept_original"}
    return {"glb": rel(ctx.project_dir, glb_path), **result.as_dict(),
            "kept_original": kept, "measured": measured}


def run(ctx: PipelineContext) -> StageResult:
    ctx.emit(_STAGE, "running", "Conditioning the player avatar's arms and fingers")
    state = ctx.store.load_state(ctx.project_id)
    ctx.store.record_stage(state, _STAGE, ProjectStatus.running)
    log = lambda text: ctx.store.append_log(ctx.project_id, _STAGE.value, text)  # noqa: E731

    def finish(message: str, report: dict[str, Any]) -> StageResult:
        save_json(ctx.project_dir / REPORT_NAME, report)
        ctx.store.record_stage(state, _STAGE, ProjectStatus.succeeded, message=message)
        ctx.emit(_STAGE, "succeeded", message)
        return StageResult(stage=_STAGE)

    # ProjectState is the source of truth (BuildSpec only mirrors it).
    if state.player_experience != PlayerExperience.full_avatar:
        return finish("Hands Only game: no avatar to condition",
                      {"status": "skipped", "reason": "hands_only", "avatars": {}})
    ids = player_avatar_ids(ctx)
    if not ids:
        return finish("No player avatar in the manifest",
                      {"status": "skipped", "reason": "no_player_avatar", "avatars": {}})

    previous = (load_json(ctx.project_dir / REPORT_NAME).get("avatars") or {})
    avatars: dict[str, Any] = {}
    summary: list[str] = []
    for asset_id in ids:
        ctx.raise_if_cancelled()
        asset_dir = ctx.project_dir / "assets" / asset_id
        glb_path = pick_primary_glb(asset_dir) if asset_dir.is_dir() else None
        if glb_path is None:
            avatars[asset_id] = {"status": "skipped", "reason": "no GLB on disk"}
            summary.append(f"{asset_id}: no GLB")
            continue
        try:
            if conditioned_version(Glb.load(glb_path)) == VERSION and original_of(glb_path).is_file():
                avatars[asset_id] = previous.get(asset_id) or {
                    "glb": rel(ctx.project_dir, glb_path), "version": VERSION}
                avatars[asset_id]["status"] = "already_conditioned"
                summary.append(f"{asset_id}: already conditioned")
                continue
            result, measured = condition_avatar(glb_path)
        except (GltfError, OSError, ValueError) as exc:
            raise AvatarConditioningError(
                f"{asset_id}: {rel(ctx.project_dir, glb_path)}: {exc}") from exc
        avatars[asset_id] = _entry(ctx, glb_path, result, measured)
        for warning in result.warnings:
            log(f"{asset_id}: {warning}")
            ctx.emit(_STAGE, "warning", f"{asset_id}: {warning}")
        hands = ", ".join(f"{side} hand {h.get('status')}" for side, h in result.hands.items())
        arms = ", ".join(f"{side} arm {a.get('status')}" for side, a in result.arms.items())
        line = f"{asset_id}: {result.status}"
        if result.status == "conditioned":
            line += f" ({result.joints_before} -> {result.joints_after} joints; {arms}; {hands})"
        elif result.reason:
            line += f" ({result.reason})"
        log(line)
        summary.append(line)

    status = "conditioned" if any(a.get("status") == "conditioned" for a in avatars.values()) \
        else "unchanged"
    return finish("; ".join(summary), {"status": status, "avatars": avatars})
