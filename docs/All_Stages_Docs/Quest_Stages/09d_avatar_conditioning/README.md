> **Shared content:** Identical to [PC_VR_Stages/09d_avatar_conditioning](../../PC_VR_Stages/09d_avatar_conditioning/README.md). Update both copies when this stage changes.

# Stage 9d: Avatar Conditioning

> **Pipeline position:** after `uthana_animation` → before `asset_normalization`  
> **Target:** shared (PC VR and Quest)  
> **Primary code:** [`stage_avatar_conditioning.py`](../../../../apps/orchestrator/ptv_orchestrator/pipeline/stage_avatar_conditioning.py), and in [`pipeline/uthana/`](../../../../apps/orchestrator/ptv_orchestrator/pipeline/uthana): `rig_conditioning.py` (the edits and the rules), `finger_refit.py` (finding fingers on the mesh), `pose_check.py` (posing the mesh as the engine does), `avatar_gate.py` (better or worse than Uthana's?)  
> **Runtime side:** `builtin.avatar_body` with [`TwoBoneIk.h`](../../../../engine/runtime/src/mechanics/builtin/TwoBoneIk.h) and [`TwistDistribution.h`](../../../../engine/runtime/src/mechanics/builtin/TwistDistribution.h); `builtin.hand_pose` with [`FingerCurl.h`](../../../../engine/runtime/src/mechanics/builtin/FingerCurl.h)  
> **Primary artifacts:** the player avatar's primary GLB (normally `assets/<id>/model_animated.glb`, edited in place), `assets/<id>/.pre_conditioning/<file>.glb` (Uthana's original), `avatar_conditioning.json`

## Main stage summary

### What this stage is

It prepares the player's own full-body avatar to be looked at from inside. Uthana still rigs and animates every avatar; this corrects the arms and hands of the result.

1. **Arm twist joints.** Three per forearm (1/3, 2/3, wrist) and two per upper arm (shoulder, half way). The bone's skin weight is split across them by position.
2. **Finger joints moved into the fingers.** The fingers are found on the mesh, each joint is placed on its finger's centreline, a fingertip joint is added, and the fingers are skinned to them.

Free and deterministic: no provider call, no model call.

### Why it exists

- **Wrists wrung like a candy wrapper.** Turning a palm rolls the whole forearm. A Uthana rig has nothing between elbow and wrist to share that roll over.
- **Fingers bending outside themselves.** Uthana's finger joints are a median 12-22 mm (up to 30 mm) from the middle of the finger. No skin weights can make a finger look right when it turns about a point beside it.

### Inputs

| Input | Location | Used for |
|-------|----------|----------|
| Project state | `project_state.json` | Only `player_experience: full_avatar` is conditioned |
| Asset manifest | `asset_manifest.json` | The item with `character_role: player_avatar` |
| Avatar GLB | `pick_primary_glb(assets/<id>/)` | Mesh, skin, joints, clips |

### Outputs

| Output | Contents |
|--------|----------|
| The same GLB, replaced atomically | 22 more joints on a Uthana rig (52 → 74): 10 twist, 10 fingertip, 2 grip markers. New finger joint positions, weights and inverse binds. Stamped `asset.extras.ptv_avatar_conditioning.version` |
| `.pre_conditioning/<file>.glb` | The file as Uthana's merge wrote it. Every conditioning starts from it. Replaced whenever `uthana_animation` writes a new avatar |
| `avatar_conditioning.json` | Per avatar: what was done to each hand and arm, how far each joint moved, what was refused and why, and the posed-mesh measurements before and after, for the source and for the shipped LOD0 |

### Cost

Free.

### Failure behavior

- **Hands Only game, or no player avatar:** succeeds without touching anything.
- **A hand or arm that cannot be conditioned, or comes out worse:** that one part stays exactly as Uthana made it, with a warning and the reason in the report. The others are unaffected. A mesh that does not show five separate fingers is the usual reason.
- **A file from an older version of this stage** is redone from the original, never patched. If the original is gone, the stage fails and says to run `uthana_animation` again (free: every clip is reused).
- **An unreadable GLB or a failed write** fails the stage. The file is only replaced once the new one is fully written.

---

## Detailed stage deep dive

### The mesh offset (read this before adding a joint)

A skinned vertex is placed by `joint world × inverse bind`. That product is **not** the identity in Uthana's files: they keep a constant offset between mesh and skeleton (-0.958 m on one avatar, +0.0375 m on another), folded into every inverse bind. Version 1 gave its twist joints `inverse(joint world)`, dropped the offset, and dragged the forearm skin up to 96 cm away. Every added or moved joint now goes through `inverse_bind_for`, which keeps the offset of the joint it takes over from.

### Finding the fingers

`finger_refit.fit_hand` measures how far each vertex is from the wrist *along the surface*. Every finger is a peak of that distance, and its web is where the peak joins the rest of the hand. Exactly five peaks, in order across the hand, are required. Rings cut at equal distances from each fingertip give the centreline; the joints go on it at anatomical proportions. Uthana's own joint positions are only used for which way the hand points.

Weights blend softly at each joint and into the palm, then are diffused along mesh edges. Neighbouring fingers share skin only around the web. The thumb's pull also fades with distance, because its root is inside the palm.

### Uthana's animations

Clips are rotation keys per joint, so they keep their meaning exactly while these hold. `rule_problems` checks all of them on every run:

- existing nodes and skin joints keep their order; new ones are appended;
- rest rotations, scales and every keyframe are unchanged;
- a joint that moves has no translation or scale keys;
- no vertex moves in the rest pose (0.1 mm);
- vertices keep to four joints. Where a split needs a fifth, every way of folding one weight into another is tried against real poses and the least visible is used.

Then every clip in that avatar's file is played on both versions. The body must be within 0.1 mm; an arm's skin within 1 mm for 99% of its vertices and 4 mm at most; hands must not tear more than Uthana's.

### The gate

`avatar_gate` bends both meshes through the poses the player will use: each finger and all together at 0-100% curl, and both arms in four poses with the palm turned from 90° down to 90° up. It compares the share of skin that tears (stretches past 2×) or is crushed (below 0.3×), how far the forearm slides off its bone, and how much of the wrist's thickness is left.

It runs here on the full mesh, and again in `asset_optimization` on the decimated LOD0 the headset draws, against an LOD0 made from the original in the same way.

| Measured (left / right) | Uthana | Conditioned |
|---|---|---|
| Rescue avatar: wrist thickness kept | 76% / 75% | 97% / 97% |
| Range avatar: wrist thickness kept | 79% / 79% | 98% / 98% |
| Range avatar: skin torn in a full fist | 0.49% / 2.46% | 0.02% / 0.02% |

### The grip does not move

The engine works out how a hand sits on the controller from the knuckle joints, so moving them would tilt the hand, and anything it holds, by 6-11°. The frame from before the move is compared with the palm's real surface and kept when it is as good or better. It is stored as a marker joint, `<Hand>GripFrame`, which `HandRig.cpp` reads.

### Hand detail in the LODs

`asset_optimization` reserves 13% of the avatar's triangles for each hand on LOD0 and LOD1 (`ptv_glb_optimize --detail-joints`). Sharing one budget with the body had left an index finger 44 triangles out of 1,046.

### Runtime

- **Elbow.** Which way the elbow bends depends only on where the hand is, never on how the palm is turned. The rule has one direction where it is undefined, and that is straight behind the shoulder.
- **Bone roll.** Both arm bones are oriented so the elbow hinge lies across the shoulder-elbow-wrist plane. Thumb-up is then the same forearm twist wherever the arm points.
- **Sharing the roll.** The hand's roll from thumb-up is shared along the forearm's twist joints (soft limit `twist_limit_deg`, 100°). The upper arm's twist joints hand its roll back toward the shoulder. A rig without twist joints takes half of each on the bone.
- **Losing tracking.** The arm is held for 0.3 s, then blended joint by joint into the clip, and back when the controller returns.
- **Finger curl.** 80° / 95° / 62° at full curl. The middle joint leads, the last follows it, the knuckle finishes.

### Checking an avatar without wearing the headset

```
python apps/orchestrator/scripts/verify_avatar.py <project_id>
```

Runs the game with `debug.ptv.verify_avatar`, puts scripted hands and buttons through 27 poses, and takes a Quest screenshot of each, with a contact sheet, in `projects/<id>/logs/runtime/avatar_<time>/`. Look at it after changing anything on this page. Version 1 passed its numeric check and looked terrible.

### Existing games: Refresh player avatar

- **Project page:** **Refresh player avatar** (Full Player Avatar games only).
- **API:** `POST /api/projects/<id>/refresh-avatar`.
- **CLI** (`cmake_build` instead of `quest_build` on PC VR):

  ```
  python apps/orchestrator/scripts/run_stages.py <project_id> avatar_conditioning asset_normalization asset_optimization scene_compile quest_build
  ```

A plain **Resume** on a finished project skips this stage if it was added after that project ran; see [`run-lifecycle.md`](../../../run-lifecycle.md).

To undo: copy `.pre_conditioning/<file>.glb` over the avatar's GLB and run the same sequence from `asset_normalization`.

## See also

- [`docs/uthana.md`](../../../uthana.md): the Uthana flow this follows
- [`docs/locomotion.md`](../../../locomotion.md): the full-body avatar
- [`docs/input-and-bindings.md`](../../../input-and-bindings.md): which control curls which finger
- [`docs/troubleshooting.md`](../../../troubleshooting.md): stretched arms, twisted wrists, broken fingers
