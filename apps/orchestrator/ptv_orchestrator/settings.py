"""Configuration loaded from .env or the environment."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


REPO_ROOT = Path(__file__).resolve().parents[3]

# What ``reasoning.effort`` values GPT-6.2 Sol actually accepts. Note that
# ``none`` -- valid on gpt-5.6-sol and on the cheaper gpt-6 Terra/Luna tiers --
# is NOT offered on Sol, and ``minimal`` (valid on gpt-5) was dropped even
# earlier. Either one is exactly the kind of silent 400 the validator below
# turns into a startup error. Verified against
# https://developers.openai.com/api/docs/models
# (low | medium (default) | high | xhigh | max).
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# ``text.verbosity`` on the Responses API / ``verbosity`` on Chat Completions.
VERBOSITY_LEVELS = ("low", "medium", "high")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Server ----------------------------------------------------------
    orchestrator_host: str = "127.0.0.1"
    orchestrator_port: int = 8787
    web_port: int = 5173

    # --- Repo paths ------------------------------------------------------
    repo_root: Path = REPO_ROOT
    projects_dir: Path = REPO_ROOT / "projects"
    engine_dir: Path = REPO_ROOT / "engine"
    samples_dir: Path = REPO_ROOT / "samples"

    # "Run full pipeline" moves the previous run's output into
    # projects/<id>/previous_runs/<stamp>/ before starting. How many of those
    # archives to keep (0 = delete the previous run instead of keeping it).
    full_run_archive_keep: int = Field(default=1, ge=0, le=20)

    # --- Provider keys ---------------------------------------------------
    anthropic_api_key: str | None = None
    # ChatGPT fallback used automatically when Claude is unavailable.
    openai_api_key: str | None = None
    google_api_key: str | None = None
    tripo_api_key: str | None = None

    # --- Provider models -------------------------------------------------
    claude_hard_model: str = "claude-opus-4-7"
    claude_light_model: str = "claude-sonnet-4-6"
    # The ChatGPT fallback tiers, used when Claude is missing or errors.
    # Both are gpt-6.2-sol: OpenAI's go-to model for everyday coding and
    # agents, ~1.05M context and 128K max output. What separates the tiers
    # now is REASONING EFFORT, not the model -- see the two knobs below.
    openai_hard_model: str = "gpt-6.2-sol"
    openai_light_model: str = "gpt-6.2-sol"
    # Effort for the hard tier (build_spec: the master planner every later
    # stage derives from). gpt-5 sent no effort at all, so this was
    # implicitly the API default; making it explicit is what OpenAI's
    # upgrade guidance asks for.
    openai_hard_reasoning_effort: str = "high"
    # Effort for the light tier (asset_manifest). Deliberately ``medium``
    # rather than ``low``: this is the call that decides which assets are
    # ``rigged`` and which get ``animations``, at roughly 30 and 20 Tripo
    # credits each. Saving a fraction of a cent on the call that spends the
    # credits is a false economy. ``medium`` is also gpt-6.2 Sol's own default.
    openai_light_reasoning_effort: str = "medium"
    # Reference images (Stage 5): Gemini native image generation. Imagen 4
    # endpoints are discontinued after 2026-08-17; Google recommends
    # ``gemini-3.1-flash-image`` via ``generate_content``.
    gemini_image_model: str = "gemini-3.1-flash-image"
    # Output size for character / avatar reference images (``image_config.
    # image_size``: 1K | 2K | 4K). A T-posed body spans the frame, so at 1K
    # each hand is ~60 px and Tripo cannot see the fingers.
    reference_character_image_size: str = "2K"
    reference_avatar_image_size: str = "4K"
    # Hands QA (reference image, Tripo multiview, finished mesh): how many
    # regenerations before keeping the best attempt with a warning.
    hand_qa_max_retries: int = 2
    hand_qa_enabled: bool = True
    # Humanoid characters are reconstructed by Tripo from four views
    # (image-to-multiview -> multiview-to-model) instead of one image.
    tripo_multiview_humanoids: bool = True
    # Held and thrown items are never smaller than this in VR (metres).
    vr_min_handheld_size_m: float = 0.12
    # Leave empty to use the client's default (v3.1-20260211, Tripo's latest
    # image-to-3D checkpoint). V3 has no server-side default, so an empty
    # value here resolves to that constant rather than omitting the field.
    tripo_model_version: str | None = None
    # Tripo V3 base URL. Defaults to the international endpoint; set to
    # https://openapi.tripo3d.com/v3 for a China-mainland account (a key only
    # validates in its own region).
    tripo_base_url: str | None = None
    # Auto-rigging (Stage 6b). rig-check is free but each rig is ~30 credits,
    # so this exists to turn the whole stage off for a cost-sensitive run
    # without editing the pipeline. Assets stay un-rigged and render as static
    # geometry; nothing downstream breaks.
    tripo_rigging_enabled: bool = True
    # Animation retarget (Stage 6c). Billed PER ANIMATION (~20 credits each),
    # so the cap matters: four clips on six enemies is already ~480 credits.
    # Disabling leaves rigged assets as static skinned meshes.
    tripo_animation_enabled: bool = True
    tripo_animation_max_per_asset: int = 4

    # --- LLM output budgets ---------------------------------------------
    # Caps the visible output (Claude) and the COMBINED reasoning +
    # visible output (OpenAI gpt-6 / gpt-5 / o-series) per call. Pipeline stages
    # that produce large structured artifacts (BuildSpec, MechanicPlan,
    # SceneSpec, CodeTask) rely on these being generous enough that a
    # 900+ line user prompt does not silently truncate. The OpenAI
    # client also auto-retries with a doubled budget on
    # ``finish_reason='length'`` up to ``openai_max_tokens_ceiling``
    # (default 128K, the per-call max for ``gpt-6.2-sol``).
    openai_max_tokens: int = Field(default=96_000, ge=4_000, le=200_000)
    openai_max_tokens_ceiling: int = Field(
        default=128_000, ge=4_000, le=200_000
    )
    claude_max_tokens: int = Field(default=32_000, ge=4_000, le=200_000)

    # Per-request HTTP timeout for the LLM providers, in seconds. The
    # OpenAI / Anthropic SDK defaults are 10 minutes which is enough to
    # make a stalled scene_spec / mechanic_plan call appear hung
    # indefinitely. We cap at 5 minutes by default; a complex gpt-6.2-sol
    # reasoning call against a large schema finishes well under that
    # budget. Tune via the matching ``*_REQUEST_TIMEOUT_SECONDS`` env
    # variables when running behind a slow proxy.
    openai_request_timeout_seconds: float = Field(
        default=300.0, ge=30.0, le=1800.0
    )
    claude_request_timeout_seconds: float = Field(
        default=300.0, ge=30.0, le=1800.0
    )

    # --- Code-generation stage (Stage 8, multi-agent) --------------------
    # How many OpenAI Agents SDK sessions may be in flight at the same
    # time. Each worker claims one ``CodeTask`` from the shared
    # ``codegen_board.json`` ledger, runs one ``Runner.run_sync``
    # session (with the hosted ``WebSearchTool`` enabled, NO cap on
    # search calls), writes the multi-file result, and claims the next
    # eligible task. Default 3 matches Part B of the multi-agent
    # update spec.
    codegen_max_parallel_agents: int = Field(default=3, ge=1, le=16)

    # After all CodeTasks are written, verify the generated C++ actually
    # COMPILES by building the ``ptv_runtime`` target (which globs in every
    # generated mechanic). On failure, the compiler errors are fed back to
    # the owning task's agent to regenerate the file, then the stage rebuilds
    # -- up to ``codegen_max_repair_rounds`` times. This mirrors the
    # world-generation compile-and-repair loop and stops a mechanic that
    # merely passes include validation but does not compile from sinking the
    # later cmake_build stage. Set to False to skip verification (e.g. on a
    # machine without the C++ toolchain).
    codegen_verify_compile: bool = True
    # How many compile+repair rounds to attempt before giving up and failing
    # the stage (0 = verify once, never repair). Each round can repair several
    # tasks in parallel; 3 gives the exe-link verify room to heal multiple
    # independent defects (compile errors, cross-task duplicate symbols, and
    # signature mismatches) in a single code-generation run.
    codegen_max_repair_rounds: int = Field(default=3, ge=0, le=10)
    # Quest projects: after the MSVC compile check passes, also syntax-check
    # the generated C++ with the NDK's clang (the compiler the APK is built
    # with). The two disagree on real code -- MSVC accepts a requires-probe of
    # a function signature that does not exist; clang rejects it -- and
    # without this the error only surfaces in quest_build, after code
    # generation has stopped repairing. Skipped (with a warning) when no NDK
    # is installed.
    codegen_quest_syntax_check: bool = True
    # Codegen has its OWN model knobs rather than borrowing
    # ``openai_hard_model``. That field means "which OpenAI model do we use
    # when Claude is unavailable"; codegen is not a fallback, it always runs
    # on OpenAI through the Agents SDK, and it now needs an effort of its own
    # (the fallback tier's effort belongs to a Chat Completions path).
    codegen_model: str = "gpt-6.2-sol"
    # This one MUST be explicit. The Agents SDK back-fills model settings
    # from the model NAME when an Agent passes none, and its table has
    # mapped gpt-5 family models to a low/none effort -- so leaving it unset
    # risks silently stripping reasoning from the hardest C++ generation in
    # the pipeline. ``high``: this C++ has to compile against the engine API,
    # and every avoidable error burns a repair round.
    codegen_reasoning_effort: str = "high"
    codegen_verbosity: str = "medium"
    # Per-request HTTP timeout for the Agents SDK client, in seconds.
    #
    # This exists because the SDK's default client caps a request at 600s
    # and retries twice, and a large CodeTask at effort ``high`` can exceed
    # that: the run burns ~25 minutes and then dies with a bare "Request
    # timed out", which fails the task, blocks every dependent, and fails
    # the whole stage after every other task has already been paid for.
    # 1800s is chosen to be longer than any single task has ever taken
    # rather than to be tight -- the cost of waiting is time, the cost of
    # cutting a task off is the stage.
    codegen_request_timeout_seconds: float = Field(
        default=1800.0, ge=60.0, le=7200.0
    )
    # Retries for a task whose agent call raised. A timeout, a 500 and a
    # transient connection reset are all worth one more attempt in-process:
    # the alternative is failing the stage and re-running it by hand, which
    # is what a human would do anyway.
    codegen_max_task_attempts: int = Field(default=2, ge=1, le=5)

    # --- MechanicPlan stage (Stage 3, agentic) ---------------------------
    # The mechanic planner is an OpenAI Agents SDK agent with no tools
    # (structured MechanicPlan output only). It classifies each BuildSpec
    # mechanic (builtin / builtin+config / builtin+config_code_edit /
    # generate), assigns controller bindings, and emits nested CodeTasks.
    mechanic_plan_model: str = "gpt-6.2-sol"
    # reasoning.effort: one of REASONING_EFFORTS.
    #
    # ``high``, raised from ``medium``: this stage authors the nested
    # CodeTasks that ALL of code generation works from, so a misclassified
    # mechanic costs a whole generate-and-compile cycle downstream rather
    # than a re-plan.
    mechanic_plan_reasoning_effort: str = "high"
    mechanic_plan_verbosity: str = "medium"
    # Turn budget for the single planning run.
    mechanic_plan_agent_max_turns: int = Field(default=40, ge=4, le=200)
    # Retries when the model's output does not validate. The stage used to
    # have none, so one hallucinated key in a 40 KB plan failed it outright;
    # the retry restates the brief with the actual field errors attached.
    mechanic_plan_max_retries: int = Field(default=1, ge=0, le=4)

    # --- NPC plan stage (what every character is supposed to do) ---------
    # Runs before rigging, because "does this character need animation at
    # all" is the most expensive question in the pipeline: a rig is ~30
    # credits and each clip another ~20. Also feeds the mechanic planner,
    # the scene composer and codegen so all three agree on which characters
    # are combatants and what they can do.
    npc_plan_model: str = "gpt-6.2-sol"
    npc_plan_reasoning_effort: str = "high"
    npc_plan_verbosity: str = "medium"
    npc_plan_agent_max_turns: int = Field(default=30, ge=4, le=200)
    # Retries when the output does not validate, with the real field errors
    # attached (see mechanic_plan_max_retries).
    npc_plan_max_retries: int = Field(default=1, ge=0, le=4)

    # --- Game design stage (the rules of the game loop) ------------------
    # Health, lives, respawn, objectives, win/lose, end screens and resets,
    # decided once from the prompt. High effort: it separates what the
    # prompt states from what the game obviously needs, and a wrong call is
    # either a missing Game Over screen or a health bar on a book reader.
    game_design_model: str = "gpt-6.2-sol"
    game_design_reasoning_effort: str = "high"
    game_design_verbosity: str = "medium"
    game_design_agent_max_turns: int = Field(default=20, ge=4, le=200)
    game_design_max_retries: int = Field(default=1, ge=0, le=4)
    # Agent rounds spent fixing validator findings before the remaining
    # problems are repaired deterministically.
    game_design_max_repair_rounds: int = Field(default=2, ge=0, le=6)

    # --- Interaction design stage (how each item is held / fired) --------
    # Hold profile, sockets to find, weapon + projectile decisions. High
    # effort with web search: real-world dimensions and calibres are looked
    # up, and a wrong call is a gun held by its barrel or a beam rifle
    # spraying meshes.
    interaction_design_model: str = "gpt-6.2-sol"
    interaction_design_reasoning_effort: str = "high"
    interaction_design_verbosity: str = "medium"
    interaction_design_agent_max_turns: int = Field(default=40, ge=4, le=200)
    interaction_design_max_retries: int = Field(default=1, ge=0, le=4)
    interaction_design_max_repair_rounds: int = Field(default=2, ge=0, le=6)
    interaction_design_web_search: bool = True

    # --- Socket generation stage (vision + geometry) ---------------------
    # Gemini image understanding on multi-view renders of each GLB; the
    # geometry solvers turn its masks / keypoints into exact sockets.
    # gemini-3.8-flash: stable, trained for detection + segmentation
    # (docs: thinking_level "minimal" for segmentation).
    socket_vision_model: str = "gemini-3.8-flash"
    socket_vision_enabled: bool = True
    socket_vision_max_parallel: int = Field(default=6, ge=1, le=32)
    # scene_review: offline renders of the compiled scene (ptv_scene_views),
    # deterministic layout checks, then a Gemini vision check per layout /
    # placement requirement (socket_vision_model). Report-only.
    scene_review_enabled: bool = True
    scene_review_vision: bool = True
    scene_review_max_vision_checks: int = Field(default=16, ge=0, le=80)
    scene_review_image_size: int = Field(default=768, ge=256, le=2048)
    socket_view_size: int = Field(default=768, ge=256, le=1536)
    # Render-and-verify rounds after the first solve (0 = do not verify).
    socket_verify_rounds: int = Field(default=1, ge=0, le=3)
    socket_vision_timeout_s: float = Field(default=120.0, ge=10.0, le=900.0)

    # --- Character routing (Tripo vs Uthana) -----------------------------
    # Decides, after the Tripo models exist, which provider rigs and animates
    # each character. High effort: it weighs gameplay needs against two
    # animation libraries, and a wrong call costs credits and looks wrong.
    character_routing_model: str = "gpt-6.2-sol"
    character_routing_reasoning_effort: str = "high"
    character_routing_verbosity: str = "medium"
    character_routing_agent_max_turns: int = Field(default=30, ge=4, le=200)
    character_routing_max_retries: int = Field(default=1, ge=0, le=4)

    # --- Uthana (humanoid rig with fingers + locomotion) -----------------
    uthana_api_key: str | None = None
    # Turn every Uthana stage off; humanoids then route to Tripo (the avatar
    # without finger curls).
    uthana_enabled: bool = True
    # Auto-rig confidence at or below which the rig is not trusted and the
    # character falls back to Tripo (0-1, Uthana's own score).
    uthana_avatar_min_confidence: float = Field(default=0.20, ge=0.0, le=1.0)
    uthana_npc_min_confidence: float = Field(default=0.20, ge=0.0, le=1.0)
    # Stride pairs per generated locomotion clip (1-5). Five gives the
    # longest clip and therefore the smoothest loop.
    uthana_locomotion_strides: int = Field(default=5, ge=1, le=5)
    # How many organisation motions "List your motions" returns.
    uthana_motion_list_limit: int = Field(default=500, ge=1, le=100_000)
    # The shared idle every Uthana-animated character is given. It already
    # exists in the organisation; each character downloads it retargeted to
    # its own character_id, so nothing is generated.
    uthana_idle_motion_id: str = "msf9nhQ4yyTJ"
    # Ceiling on newly generated motion seconds in one run (cost guard).
    # Library motions and reused motions cost nothing and are not counted.
    uthana_max_generated_seconds_per_run: float = Field(default=600.0, ge=0.0)
    # Attempts per Uthana call after a transient failure (dropped connection,
    # rate limit, server outage). Free calls simply repeat; a paid motion
    # generation is only resubmitted after the organisation has been checked
    # for the motion, so a lost reply is never billed twice. Waits grow from
    # ``uthana_retry_base_seconds`` (x3 each time, capped at 60 s).
    uthana_max_attempts: int = Field(default=3, ge=1, le=6)
    uthana_retry_base_seconds: float = Field(default=5.0, ge=0.0, le=60.0)
    # The motion-plan agent's output is constrained and re-validated in code,
    # so medium effort is enough.
    uthana_motion_plan_model: str = "gpt-6.2-sol"
    uthana_motion_plan_reasoning_effort: str = "medium"
    uthana_motion_plan_verbosity: str = "medium"
    uthana_motion_plan_agent_max_turns: int = Field(default=20, ge=4, le=200)
    uthana_motion_plan_max_retries: int = Field(default=1, ge=0, le=4)

    # --- World-generation stage (agentic VR environment) -----------------
    # A single "world architect" agent (OpenAI Agents SDK) authors ALL the
    # C++ for the VR environment, bounded to the IWorldBuilder surface and
    # compiled + run offline in ptv_worldgen. World gen runs once per project
    # and the C++ must compile against the IWorldBuilder API first try, so we
    # default to a high reasoning tier (raise to ``xhigh`` for max quality).
    world_model: str = "gpt-6.2-sol"
    # reasoning.effort: one of REASONING_EFFORTS.
    # NOTE: a ``WORLD_REASONING_EFFORT`` entry in .env overrides this default;
    # keep it at ``high`` or ``xhigh`` -- ``medium`` risks first-try compile
    # failures in the generated IWorldBuilder C++.
    world_reasoning_effort: str = "high"
    world_verbosity: str = "medium"
    # How many compile-and-repair rounds the stage will attempt before
    # falling back to the deterministic world so the project still boots.
    world_max_repair_rounds: int = Field(default=6, ge=1, le=20)
    # Turn budget for one Agents SDK run (the agent loop). Generous so the
    # architect can iterate over each part; not unlimited to bound cost.
    world_agent_max_turns: int = Field(default=80, ge=4, le=1000)
    # How many environments are generated at once. Mirrors
    # ``scene_spec_max_parallel_workers``, and for the same reason: each
    # environment is an independent agent session with its own compile loop,
    # so they parallelize cleanly. Each one costs a full high-reasoning run
    # with web search, which is why this is not unbounded.
    world_max_parallel_workers: int = Field(default=3, ge=1, le=16)
    # Hard ceiling on environments per project. A prompt describing a hub plus
    # a dozen missions is legitimate; one describing fifty is a cost accident.
    world_max_environments: int = Field(default=12, ge=1, le=50)
    # Ceiling on declared interactives in one environment. Each costs runtime
    # bookkeeping, and Meta puts a busy Quest 3 scene at roughly 200-300 draw
    # calls, so an agent declaring thousands is a performance bug the stage
    # should catch rather than ship.
    world_max_interactives_per_env: int = Field(default=512, ge=1, le=4096)

    # --- SceneSpec stage (Stage 4, agentic) -----------------------------
    # SceneSpec composes one scene per ``BuildSpec.scenes`` entry via an
    # OpenAI Agents SDK agent (NO tools) with a deterministic
    # validate-and-repair loop, mirroring the mechanic_plan / world stages.
    # A long user prompt can produce 10-15+ scenes, so we fan out across a
    # ``ThreadPoolExecutor`` capped by this knob (default 3 mirrors the
    # codegen worker default). Each worker runs its own agent, so this many
    # SceneSpec agents may be in flight at once.
    scene_spec_max_parallel_workers: int = Field(default=3, ge=1, le=16)
    scene_spec_model: str = "gpt-6.2-sol"
    # reasoning.effort: one of REASONING_EFFORTS.
    # SceneSpec is a mapping/composition task (assets+mechanics -> entities),
    # not deep reasoning, so ``medium`` completes well under the request
    # timeout. Lower to ``low`` for faster/cheaper runs on simple scenes.
    scene_spec_reasoning_effort: str = "medium"
    # text.verbosity: low|medium|high. The SceneSpec output is data, not
    # prose, so higher verbosity buys nothing but tokens.
    scene_spec_verbosity: str = "medium"
    # Explicit output cap. Without one the model may generate until it hits
    # its own ceiling and get cut off mid-JSON, which used to surface as an
    # unexplained parse failure after several minutes. A cap makes the
    # truncation branch of the repair loop deterministic instead.
    scene_spec_max_output_tokens: int = Field(default=64_000, ge=4_000, le=128_000)
    # Turn budget for one Agents SDK run (the agent loop).
    scene_spec_agent_max_turns: int = Field(default=30, ge=4, le=200)
    # How many validate-and-repair rounds per scene before giving up and
    # failing the scene (0 = compose once, never repair).
    scene_spec_max_repair_rounds: int = Field(default=2, ge=0, le=6)
    # Entity budget handed to the composer. The environment and its dressing
    # are authored in C++ by the world architect and merged in by the scene
    # compiler, so this stage only places GAMEPLAY entities -- the old "up to
    # 1000, do not under-populate" instruction was asking for an output large
    # enough to run out of tokens.
    scene_spec_max_entities: int = Field(default=120, ge=8, le=1000)

    # --- Build toolchain -------------------------------------------------
    vcpkg_root: str | None = None
    cmake_generator: str = "Visual Studio 18 2026"
    cmake_generator_platform: str = "x64"
    cmake_build_config: str = "Release"

    # --- OpenXR / Vulkan hints ------------------------------------------
    optional_vulkan_sdk_path: str | None = None
    optional_openxr_runtime_hint: str | None = None

    # --- Quest / Android build toolchain --------------------------------
    # The Quest target reuses the user's Android Studio toolchain via the
    # standard env vars (ANDROID_HOME, ANDROID_NDK_HOME, JAVA_HOME) and PATH
    # (adb, cmdline-tools). These knobs let those be overridden if needed.
    android_sdk_root: str | None = None  # defaults to $ANDROID_HOME
    android_ndk_home: str | None = None  # defaults to $ANDROID_NDK_HOME
    adb_path: str | None = None  # defaults to `adb` on PATH
    # APK identity + SDK levels. Package name is "<prefix>.<sanitized_id>".
    android_package_prefix: str = "com.prompttovr"
    android_min_sdk: int = 32
    android_target_sdk: int = 34
    android_compile_sdk: int = 34
    # Khronos OpenXR Android loader (Meta requires >= 1.0.34).
    android_openxr_loader_version: str = "1.0.34"
    # Pin the NDK so externalNativeBuild is deterministic. Defaults to the NDK
    # installed with the documented Android Studio setup; override if a
    # different NDK is on the machine (must be installed under $ANDROID_HOME/ndk).
    android_ndk_version: str = "30.0.15729638"

    # --- Quest on-device verification (quest_runtime_verify) ------------
    # Quest projects only. After the APK builds, install it on the connected
    # headset, run it in verification mode (scripted player walk, player
    # cannot die) and check the NPC telemetry against the NPC plan.
    # Report-only; skipped when no headset is connected.
    quest_runtime_verify: bool = True
    # How long to watch after launch, on top of the encounter start delay.
    quest_verify_capture_seconds: float = 40.0
    # Which device to use when several are connected (``adb devices``).
    quest_verify_device_serial: str | None = None
    # Optional Meta Store PIN. When set, the stage uses Meta's Scriptable
    # Testing service (content://com.oculus.rc SET_PROPERTY) to disable
    # Guardian, system dialogs and auto-sleep for the run and restores them
    # afterwards -- the reliable way to launch on a headset nobody is wearing.
    quest_verify_store_pin: str | None = None
    # Memory pass (Quest 3 PSS): the soak walks the scripted player across the
    # level and checks PSS growth after warm-up; the pressure launch lowers
    # MemoryGuard's thresholds mid-game. 0 disables the soak.
    quest_memory_soak_seconds: float = 600.0
    quest_memory_pressure_test: bool = True
    # Memory failures re-run asset_optimization -> scene_compile ->
    # quest_build -> quest_runtime_verify with budgets scaled by the measured
    # ratio, at most this many times.
    quest_memory_max_correction_rounds: int = 2

    # --- Validation ------------------------------------------------------
    # Reasoning effort and verbosity are plain strings so they can come from
    # ``.env``, which means a typo (or a value a newer model dropped) would
    # otherwise surface as an opaque 400 from the provider partway through a
    # run. Catch it at startup instead. ``none`` is the live example:
    # valid on gpt-5.6-sol, gone on gpt-6.2 Sol.
    @field_validator(
        "openai_hard_reasoning_effort",
        "openai_light_reasoning_effort",
        "codegen_reasoning_effort",
        "mechanic_plan_reasoning_effort",
        "npc_plan_reasoning_effort",
        "game_design_reasoning_effort",
        "interaction_design_reasoning_effort",
        "character_routing_reasoning_effort",
        "uthana_motion_plan_reasoning_effort",
        "world_reasoning_effort",
        "scene_spec_reasoning_effort",
    )
    @classmethod
    def _check_reasoning_effort(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in REASONING_EFFORTS:
            raise ValueError(
                f"unknown reasoning effort {v!r}; gpt-6.2 Sol accepts "
                f"{' | '.join(REASONING_EFFORTS)}"
            )
        return normalized

    @field_validator(
        "codegen_verbosity",
        "mechanic_plan_verbosity",
        "npc_plan_verbosity",
        "game_design_verbosity",
        "interaction_design_verbosity",
        "character_routing_verbosity",
        "uthana_motion_plan_verbosity",
        "world_verbosity",
        "scene_spec_verbosity",
    )
    @classmethod
    def _check_verbosity(cls, v: str) -> str:
        normalized = v.strip().lower()
        if normalized not in VERBOSITY_LEVELS:
            raise ValueError(
                f"unknown verbosity {v!r}; accepts "
                f"{' | '.join(VERBOSITY_LEVELS)}"
            )
        return normalized


_cached: Settings | None = None


def get_settings() -> Settings:
    global _cached
    if _cached is None:
        _cached = Settings()
        _cached.projects_dir.mkdir(parents=True, exist_ok=True)
    return _cached
