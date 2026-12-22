"""Top-level pipeline orchestrator.

Runs are claimed through the :mod:`..runs` registry, which serves two
purposes. It enforces one run per project -- two concurrent cmake processes
on the same build dir race on the vcpkg install lock and one inevitably dies
with ``STATUS_CONTROL_C_EXIT`` -- and it carries the cancel flag and child
process handles that make Abort possible.

Every entry point here guarantees the project reaches a TERMINAL status.
Leaving ``running`` behind is not a cosmetic problem: the UI disables every
button while a project claims to be running, so a stage that died without
stamping a result locked the user out of their own project.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from ptv_schemas import ProjectStage, ProjectStatus, TargetDevice

from ..events import get_bus
from ..runs import ABORT_MESSAGE, RunCancelled, RunHandle, get_registry
from ..settings import Settings, get_settings
from ..storage import ProjectStore
from . import (
    stage_asset_contract,
    stage_asset_manifest,
    stage_asset_animation,
    stage_asset_normalize,
    stage_asset_optimize,
    stage_asset_rigging,
    stage_avatar_conditioning,
    stage_character_routing,
    stage_npc_plan,
    stage_build_spec,
    stage_cmake,
    stage_code_generation,
    stage_engine_promotion,
    stage_game_design,
    stage_interaction_design,
    stage_mechanic_plan,
    stage_optimization_preferences,
    stage_quest_build,
    stage_quest_verify,
    stage_reference_images,
    stage_requirements,
    stage_scene_compile,
    stage_scene_review,
    stage_scene_spec,
    stage_socket_generation,
    stage_tripo_models,
    stage_uthana_animation,
    stage_uthana_motion_plan,
    stage_uthana_rigging,
    stage_world_generation,
)
from .context import PipelineContext, StageResult
from .player_experience import sync_build_spec_experience
from .run_reset import archive_previous_run
from .target_device import sync_build_spec_device


StageFn = Callable[[PipelineContext], StageResult]


# Stages 1-9 are identical for both targets: prompt -> scene.json + generated
# C++ + GLBs. Only the build stage differs by target_device.
_SHARED_STAGES: list[tuple[ProjectStage, StageFn]] = [
    (ProjectStage.build_spec, stage_build_spec.run),
    # The user's optimization overrides; asset_optimization turns them into
    # locks. Never shapes gameplay.
    (ProjectStage.optimization_preferences, stage_optimization_preferences.run),
    # Every atomic requirement, quoted. The planning stages below claim them
    # and fail when one they own is left unclaimed.
    (ProjectStage.requirements, stage_requirements.run),
    (ProjectStage.asset_manifest, stage_asset_manifest.run),
    # How each item is held / fired. Directly after the manifest because it
    # appends projectile meshes before any image or Tripo money is spent,
    # and every later planning stage reads it.
    (ProjectStage.interaction_design, stage_interaction_design.run),
    # Before rigging (it decides what needs animating and what does not) and
    # before mechanic/scene planning (both need to know who the combatants
    # are).
    (ProjectStage.npc_plan, stage_npc_plan.run),
    # The loop's rules: after npc_plan (who can hurt the player, which waves
    # exist), before mechanic_plan (which maps the loop onto
    # builtin.game_flow instead of planning a generated one).
    (ProjectStage.game_design, stage_game_design.run),
    (ProjectStage.mechanic_plan, stage_mechanic_plan.run),
    (ProjectStage.scene_spec, stage_scene_spec.run),
    (ProjectStage.reference_images, stage_reference_images.run),
    (ProjectStage.tripo_models, stage_tripo_models.run),
    # Tripo vs Uthana, per character. Needs the finished meshes (Tripo's free
    # rig-check runs on them) and precedes every rigging stage, which all
    # read character_routing.json.
    (ProjectStage.character_routing, stage_character_routing.run),
    # Uthana auto-rig (with fingers) BEFORE Tripo rigging, so an avatar or
    # NPC whose Uthana rig fails or is not trusted falls back to Tripo in
    # the same run.
    (ProjectStage.uthana_rigging, stage_uthana_rigging.run),
    # Must precede asset_normalization: rigging REPLACES the primary GLB, so
    # everything downstream (validation, socket derivation, decimation, the
    # scene's mesh.skinned flag) has to see the rigged mesh. Rigging after
    # optimization would leave the entire LOD chain un-rigged.
    (ProjectStage.asset_rigging, stage_asset_rigging.run),
    # Retarget onto the skeleton the previous stage produced, still before
    # normalization so the ANIMATED GLB is the one everything downstream
    # validates, sockets, decimates and compiles. A rigged enemy with no
    # clips is a statue that slides across the floor.
    (ProjectStage.asset_animation, stage_asset_animation.run),
    # Plan every Uthana motion (no generation), then resolve, download and
    # merge them into one animated GLB per character -- still before
    # normalization, so the animated GLB is what everything downstream sees.
    (ProjectStage.uthana_motion_plan, stage_uthana_motion_plan.run),
    (ProjectStage.uthana_animation, stage_uthana_animation.run),
    # The player's avatar only: arm twist joints + refitted fingers, edited
    # into the animated GLB before normalization so every later stage (and
    # the LOD chain) carries them. Free; see "Refresh player avatar".
    (ProjectStage.avatar_conditioning, stage_avatar_conditioning.run),
    (ProjectStage.asset_normalization, stage_asset_normalize.run),
    # Vision + geometry finds the sockets interaction_design asked for on
    # the (rigged, validated) source GLB. Before asset_contract, which merges
    # them, and long before asset_optimization -- sockets are unit space and
    # survive the LOD chain.
    (ProjectStage.socket_generation, stage_socket_generation.run),
    # Must precede code_generation: the codegen agent needs asset_contract.json
    # in context so it writes ctx.sockets->socket_world(self, "muzzle") against
    # socket names that actually exist, instead of guessing a hard-coded
    # offset. Sockets are derived in unit space from the SOURCE GLB, so running
    # ahead of asset_optimization is safe -- the optimizer preserves the source
    # coordinate system.
    (ProjectStage.asset_contract, stage_asset_contract.run),
    # Runs BEFORE code_generation, which is the reverse of the original order.
    #
    # The worlds are what gameplay code acts on. A mechanic that opens a door,
    # routes an NPC through a building, or reacts to a lever needs the ids of
    # the things the world architect actually declared -- and until this stage
    # has run, nobody knows them. Generating C++ first meant the codegen agent
    # had to invent plausible names for objects that did not exist yet, and
    # every one of those guesses resolved to nothing at runtime.
    #
    # There is no dependency the other way: a world builder links no ECS and
    # never calls into a mechanic, so it has nothing to learn from the
    # generated gameplay code.
    (ProjectStage.world_generation, stage_world_generation.run),
    (ProjectStage.code_generation, stage_code_generation.run),
    # Runs here (not next to asset_normalization) so the engine build tree
    # already exists from the codegen compile-verify step -- ptv_glb_optimize
    # is then a cheap incremental target rather than a cold engine build.
    (ProjectStage.asset_optimization, stage_asset_optimize.run),
    (ProjectStage.scene_compile, stage_scene_compile.run),
    # Look at the compiled layout (offline renders + vision) against the
    # requirements before paying for a build. Report-only.
    (ProjectStage.scene_review, stage_scene_review.run),
]

# PC VR: build a Windows .exe with CMake/MSVC.
_PCVR_TAIL: list[tuple[ProjectStage, StageFn]] = [
    (ProjectStage.cmake_build, stage_cmake.run),
    (ProjectStage.engine_promotion, stage_engine_promotion.run),
]

def _verify_with_memory_corrections(ctx: PipelineContext) -> StageResult:
    """quest_runtime_verify, plus the memory correction loop.

    A memory failure measured on the headset writes ``memory_feedback.json``
    and records the measured / estimated ratio in the calibration, which
    widens the next estimate. Only the non-gameplay stages re-run
    (asset_optimization -> scene_compile -> quest_build -> verify), at most
    ``quest_memory_max_correction_rounds`` times; the APK of every round stays
    downloadable whatever the outcome."""
    max_rounds = int(getattr(ctx.settings, "quest_memory_max_correction_rounds", 2) or 0)
    feedback = ctx.project_dir / "memory_feedback.json"
    if feedback.exists():
        feedback.unlink()  # a previous run's; this run starts its own count
    rounds = 0
    while True:
        try:
            return stage_quest_verify.run(ctx)
        except RuntimeError:
            if not feedback.exists() or rounds >= max_rounds:
                raise
            rounds += 1
            ctx.emit(ProjectStage.quest_runtime_verify, "warning",
                     f"memory failed on the headset; correction round {rounds} of "
                     f"{max_rounds}: re-running asset_optimization, scene_compile and "
                     "quest_build with the measured memory")
            stage_asset_optimize.run(ctx)
            stage_scene_compile.run(ctx)
            stage_scene_review.reattach_viewpoints(ctx.project_dir)
            stage_quest_build.run(ctx)


# Quest: build a standalone Android APK with Gradle + the NDK, then (report-
# only, skipped when no headset is connected) run it on the headset and check
# the game does what it asked for. Quest only: never in the PC VR tail.
_QUEST_TAIL: list[tuple[ProjectStage, StageFn]] = [
    (ProjectStage.quest_build, stage_quest_build.run),
    (ProjectStage.quest_runtime_verify, _verify_with_memory_corrections),
    (ProjectStage.engine_promotion, stage_engine_promotion.run),
]


def _stages_for(target_device: TargetDevice) -> list[tuple[ProjectStage, StageFn]]:
    """The ordered stage list for a target device. Shared stages 1-9 then the
    device-specific build tail."""
    tail = _QUEST_TAIL if target_device == TargetDevice.quest else _PCVR_TAIL
    return _SHARED_STAGES + tail


def _stages_for_project(ctx: PipelineContext) -> list[tuple[ProjectStage, StageFn]]:
    device = getattr(
        ctx.store.load_state(ctx.project_id), "target_device", TargetDevice.pcvr
    )
    return _stages_for(device)


def _make_ctx(
    project_id: str,
    settings: Settings | None = None,
    run: Optional[RunHandle] = None,
) -> PipelineContext:
    settings = settings or get_settings()
    return PipelineContext(
        project_id=project_id,
        settings=settings,
        store=ProjectStore(settings.projects_dir),
        bus=get_bus(),
        run=run,
    )


@contextmanager
def _claimed_run(
    project_id: str,
    settings: Settings | None,
    busy_stage: ProjectStage,
) -> Iterator[Optional[PipelineContext]]:
    """Claim the project, yield a context, and always leave a terminal status.

    Yields ``None`` when another run already holds the project; the caller
    then does nothing. Emitting a "skipped" event rather than raising keeps
    FastAPI's BackgroundTasks from surfacing an unhelpful traceback for what
    is really just a double-click.
    """
    registry = get_registry()
    handle = registry.start(project_id)
    if handle is None:
        ctx = _make_ctx(project_id, settings)
        ctx.emit(
            busy_stage,
            "skipped",
            "another run is already in progress for this project",
        )
        yield None
        return

    ctx = _make_ctx(project_id, settings, run=handle)
    try:
        yield ctx
    except RunCancelled:
        _stamp(ctx, ProjectStatus.aborted, ABORT_MESSAGE)
        # Swallowed deliberately: the user asked for this, and a traceback
        # in the server log would imply something went wrong.
    except Exception as exc:
        _stamp(ctx, ProjectStatus.failed, _describe(exc))
        raise
    except BaseException as exc:
        # KeyboardInterrupt, SystemExit and asyncio.CancelledError derive from
        # BaseException, not Exception, so a process teardown used to escape
        # the arm above and leave a stage stamped with whatever the generic
        # handler managed -- in practice an EMPTY message, which is
        # indistinguishable from a real failure with a blank error.
        #
        # ``uvicorn --reload`` does exactly this on every .py edit: it kills
        # the worker mid-stage while the build's own child process (a Gradle
        # daemon, say) carries on and finishes. Saying so is the difference
        # between "my pipeline is broken" and "re-run that stage".
        _stamp(
            ctx,
            ProjectStatus.aborted,
            f"interrupted: the server process was terminated mid-stage "
            f"({_describe(exc)}). A dev-server reload does this on any code "
            f"edit. Nothing is wrong with the project -- re-run the stage.",
        )
        raise
    else:
        _settle(ctx)
    finally:
        handle.kill_processes()
        registry.finish(project_id)


def _describe(exc: BaseException) -> str:
    """A message that is never empty, however the exception was raised.

    ``str(exc)`` is blank for anything constructed without arguments --
    ``SystemExit()``, ``CancelledError()``, a bare ``RuntimeError()`` -- and a
    stage stamped ``failed`` with an empty message tells a reader nothing at
    all. The type name alone is enough to separate a build error from a
    process teardown.
    """
    text = str(exc).strip()
    if text:
        return f"{type(exc).__name__}: {text}"[:1000]
    return type(exc).__name__


def _stamp(ctx: PipelineContext, status: ProjectStatus, message: str) -> None:
    """Record a terminal status against whatever stage was current.

    Never raises: this runs while handling another exception, and losing the
    original error to a bookkeeping failure would be the worse outcome.
    """
    text = (message or "").strip() or f"{status.value} (no detail reported)"
    try:
        state = ctx.store.load_state(ctx.project_id)
        ctx.store.record_stage(
            state, state.current_stage, status, message=text[:1000]
        )
        ctx.emit(state.current_stage, status.value, text[:300])
    except Exception:  # pragma: no cover - defensive
        pass


def _settle(ctx: PipelineContext) -> None:
    """After a clean return, make sure the project is not still 'running'.

    A stage that returns without stamping a result (or a stage list that
    ended early) would otherwise leave the project looking busy forever.
    """
    state = ctx.store.load_state(ctx.project_id)
    if state.status != ProjectStatus.running:
        return
    ctx.store.record_stage(
        state,
        state.current_stage,
        ProjectStatus.succeeded,
        message="run finished",
    )


def _reconcile_build_spec_device(ctx: PipelineContext) -> None:
    """Re-stamp ``build_spec.json`` if it disagrees with the project.

    Projects created before the build_spec stage learned about the device
    have the schema default (``pcvr``) on disk regardless of what the user
    picked. Every stage that matters already reads
    ``ProjectState.target_device``, so this only repairs the mirrored copy --
    no need to pay for a BuildSpec regeneration to fix one enum.
    """
    state = ctx.store.load_state(ctx.project_id)
    try:
        spec = ctx.store.load_build_spec(ctx.project_id)
    except (FileNotFoundError, ValueError):
        return  # not planned yet, or unreadable: the stage will rewrite it
    spec, device_changed = sync_build_spec_device(spec, state.target_device)
    # The experience choice is mirrored the same way. Hands Only also pins
    # the avatar coverage; the manifest and scene stages drop the body.
    spec, experience_changed = sync_build_spec_experience(
        spec, state.player_experience
    )
    if not (device_changed or experience_changed):
        return
    ctx.build_spec = spec
    ctx.store.save_build_spec(ctx.project_id, spec)
    if device_changed:
        ctx.emit(
            ProjectStage.build_spec,
            "info",
            f"build_spec.target_device re-stamped to the project's "
            f"{state.target_device.value!r}",
        )
    if experience_changed:
        ctx.emit(
            ProjectStage.build_spec,
            "info",
            f"build_spec.player_experience re-stamped to the project's "
            f"{state.player_experience.value!r}",
        )


def _mark_running(ctx: PipelineContext) -> None:
    state = ctx.store.load_state(ctx.project_id)
    state.status = ProjectStatus.running
    ctx.store.save_state(state)


def run_pipeline(project_id: str, settings: Settings | None = None) -> None:
    with _claimed_run(project_id, settings, ProjectStage.build_spec) as ctx:
        if ctx is None:
            return
        # A full run starts from the prompt: the previous run's artifacts,
        # ledgers and generated C++ are moved aside so no stage reuses them.
        archive_previous_run(ctx)
        _mark_running(ctx)
        device = ctx.store.load_state(project_id).target_device
        for stage, fn in _stages_for(device):
            ctx.raise_if_cancelled()
            fn(ctx)


def resume_pipeline(project_id: str, settings: Settings | None = None) -> None:
    with _claimed_run(project_id, settings, ProjectStage.build_spec) as ctx:
        if ctx is None:
            return
        _mark_running(ctx)
        state = ctx.store.load_state(project_id)

        # For each stage, find the LATEST (not just any) record. A stage is only
        # safely skippable if its most recent record is ``succeeded``. Once we hit
        # a stage that is not, we re-run it and everything downstream --
        # downstream artefacts depend on upstream ones, so skipping a middle stage
        # while rerunning a later one would produce an inconsistent build.
        latest_status: dict[ProjectStage, ProjectStatus] = {}
        for s in state.stages:
            latest_status[s.stage] = s.status  # records are appended in order

        order = [stage for stage, _fn in _stages_for(state.target_device)]
        resume_from: ProjectStage | None = None
        for i, stage in enumerate(order):
            if latest_status.get(stage) == ProjectStatus.succeeded:
                continue
            if _added_after_last_run(stage, i, order, latest_status):
                ctx.emit(stage, "skipped",
                         "added to the pipeline after this project last ran; "
                         "run it explicitly (or Refresh player avatar) to apply it")
                continue
            resume_from = stage
            break

        _run_stages_from(ctx, resume_from)


def _added_after_last_run(
    stage: ProjectStage,
    index: int,
    order: list[ProjectStage],
    latest_status: dict[ProjectStage, ProjectStatus],
) -> bool:
    """A stage that has never run while the very next stage already
    succeeded was inserted into the pipeline after this project's run.

    Resuming from it would re-run every later stage -- paid sockets, worlds
    and gameplay code included -- on a finished project. A stage that was
    merely never REACHED has no successor that succeeded."""
    if stage in latest_status or index + 1 >= len(order):
        return False
    return latest_status.get(order[index + 1]) == ProjectStatus.succeeded


#: Everything that has to re-run after the player avatar's rig changes; all
#: free. Ends with the device's build stage.
_REFRESH_AVATAR_STAGES = (
    ProjectStage.avatar_conditioning,
    ProjectStage.asset_normalization,
    ProjectStage.asset_optimization,
    ProjectStage.scene_compile,
)


def refresh_player_avatar(project_id: str, settings: Settings | None = None) -> None:
    """Re-condition the player avatar of an existing game and rebuild it.

    avatar_conditioning -> asset_normalization -> asset_optimization ->
    scene_compile -> quest_build (cmake_build on PC VR). No provider or model
    call, nothing paid; every other stage's output is kept."""
    with _claimed_run(project_id, settings, ProjectStage.avatar_conditioning) as ctx:
        if ctx is None:
            return
        _mark_running(ctx)
        _reconcile_build_spec_device(ctx)
        device = ctx.store.load_state(project_id).target_device
        build = (ProjectStage.quest_build if device == TargetDevice.quest
                 else ProjectStage.cmake_build)
        fns = dict(_stages_for_project(ctx))
        for stage in (*_REFRESH_AVATAR_STAGES, build):
            ctx.raise_if_cancelled()
            fns[stage](ctx)


def _run_stages_from(ctx: PipelineContext, resume_from: ProjectStage | None) -> None:
    """Run ``resume_from`` and every stage after it; skip the ones before.

    ``resume_from is None`` means everything upstream already succeeded, so all
    stages are skipped (nothing to do). Downstream artefacts depend on upstream
    ones, so once we start we run every remaining stage in order.
    """
    _reconcile_build_spec_device(ctx)
    resuming = False
    for stage, fn in _stages_for_project(ctx):
        if not resuming:
            if resume_from is None or stage != resume_from:
                ctx.emit(stage, "skipped", "already done")
                continue
            resuming = True
        ctx.raise_if_cancelled()
        fn(ctx)


def resume_from_stage(
    project_id: str, stage: ProjectStage, settings: Settings | None = None
) -> None:
    """Resume the pipeline from an explicit stage: run ``stage`` and every
    stage after it (regardless of prior status); skip the ones before it.

    Unlike :func:`resume_pipeline` (which auto-detects the first not-yet-
    succeeded stage), this lets the operator force a re-run starting at a chosen
    stage -- e.g. pick ``world_generation`` to re-author the world and rebuild
    everything downstream.
    """
    with _claimed_run(project_id, settings, stage) as ctx:
        if ctx is None:
            return
        if stage not in [s for s, _ in _stages_for_project(ctx)]:
            # Not a pipeline-runnable stage (e.g. cmake_configure is folded into
            # cmake_build; created/ready_to_launch/failed are markers).
            ctx.emit(
                stage,
                "failed",
                f"stage '{stage.value}' cannot be run directly",
            )
            return
        _mark_running(ctx)
        _run_stages_from(ctx, stage)


def run_stage(project_id: str, stage: ProjectStage, settings: Settings | None = None) -> None:
    with _claimed_run(project_id, settings, stage) as ctx:
        if ctx is None:
            return
        _mark_running(ctx)
        _reconcile_build_spec_device(ctx)
        for s, fn in _stages_for_project(ctx):
            if s == stage:
                fn(ctx)
                return
        raise ValueError(f"Unknown stage: {stage}")
