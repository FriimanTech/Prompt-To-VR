---
name: Avatar arm and finger repair
overview: Fix the bug from my last update that stretched the arms, make the forearm roll from the real elbow position, move Uthana's finger joints into the actual fingers, and keep enough hand detail in the shipped mesh. Every fix is judged on posed, shipped meshes and on headset screenshots before it is called done.
todos:
  - id: twist-ibm
    content: Fix twist joint inverse bind matrices (derive from parent IBM) and add the rest-pose-unchanged invariant plus an offset-mesh fixture test
    status: completed
  - id: elbow-roll
    content: Roll upper arm and forearm from the elbow bend plane, new neutral, upper-arm twist joints, near-straight stability, C++ arm-solve tests
    status: completed
  - id: finger-refit
    content: "New finger_refit.py: detect fingers from the mesh, refit joints to centrelines, add fingertip joints, smooth surface weights"
    status: completed
  - id: curl-angles
    content: Update HandPoseMechanic curl angles and joint coupling; check avatar and default Hands Only hands
    status: completed
  - id: hand-detail
    content: Protect hand and wrist vertices during decimation in glb_optimize for the player avatar's LOD0 and LOD1
    status: completed
  - id: pose-gate
    content: Replace the alignment gate with posed-mesh checks on the shipped LOD0, with per-hand and per-arm fallback to the original
    status: completed
  - id: animation-rules
    content: "Enforce the animation safety rules in rig_conditioning: node and joint order, rest rotations, keyframes, no translation or scale keys on moved joints, 4-weight limit; fall back per hand or arm"
    status: completed
  - id: clip-compare
    content: Compare every clip in the avatar's own GLB against Uthana's original, in pytest and in the pipeline gate on the shipped LOD0
    status: completed
  - id: handover-test
    content: Fade the upper-arm and forearm roll with tracking loss; C++ test for clip to IK and back with no pop or leftover twist
    status: completed
  - id: grip-check
    content: Measure old and refitted palm frames against the real palm surface, keep the closer one, and check hand and weapon placement before and after
    status: completed
  - id: upgrade-v2
    content: "Version 2 conditioning: restore v1 avatars from .pre_conditioning, refresh stale backups, keep Refresh player avatar free"
    status: completed
  - id: verify-avatar-mode
    content: Add debug.ptv.verify_avatar with scripted controller poses and button values, plus screenshot capture
    status: completed
  - id: headset-verify
    content: Run full pytest and ctest, refresh both games, capture and review headset screenshots, iterate until correct, then update the sample APK
    status: completed
  - id: docs
    content: Correct 09d docs (both trees), uthana.md, troubleshooting.md and AGENTS.md
    status: completed
isProject: false
---

# Avatar arm and finger repair

## What went wrong

The controller input is fine, and Uthana's retargeting did not stretch the arms. I measured both games in memory and changed nothing. There are four separate causes, and the first two came from my last update.

**1. Stretched arms (Game 1) and forearms sliding sideways (Game 2): one bug, mine**
- Uthana's files keep a constant offset between mesh and skeleton: -0.958 m in Game 1, +0.0375 m in Game 2. My new twist joints were given an offset of zero, so the skin they control is pulled away by that distance.
- This is why `model_animated.glb` is stretched and the rigged file is not: my stage edits only the animated file.
- Correcting the matrix in memory:
  - Game 1 median forearm skin offset: 70-81 cm to 0. Worst edge stretch: 41.7x to 1.5x.
  - Game 2 sideways shift when the palm turns: 2.3-4.2 cm to 1.2 cm or less.
- My test missed it because it checked for the wrong matrix.

**2. Forearm roll measured from the wrong neutral: mine**
- I took "thumb up" from the T-pose. With the elbow at the side and the palm down, 67-72 degrees of roll is still left on the wrist.

**3. Fingers bending in the wrong place: Uthana's joints, made worse by my re-skin**
- Uthana's finger joints are a median 12-22 mm (up to 30 mm) from the centre of the finger. Many are outside it.
- I tied the skin more tightly to those misplaced joints and left hard weight edges. Torn edges (stretched over 2x) at half curl:

  - Game 1 left / right: Uthana 0 / 0, shipped 32 / 21, prototype 0 / 0
  - Game 2 left / right: Uthana 31 / 45, shipped 212 / 132, prototype 1 / 2

- At full curl the prototype still has 9-15 torn edges in Game 1 and 83-88 in Game 2, so the weights need more tuning during the build.

**4. Angular fingertips (Game 2): too few triangles**
- Decimation cuts the left index finger from 1,046 triangles to 44. Game 1 is not decimated at LOD0, so this does not affect it there.

## Fixes, in order

### 1. Twist joint matrices
In [rig_conditioning.py](apps/orchestrator/ptv_orchestrator/pipeline/uthana/rig_conditioning.py), derive each new joint from its parent's bind matrix, never from the node pose:

```python
ibm_new = np.linalg.inv(local_new) @ ibm_parent   # keeps the parent's mesh offset
```

- One helper is used for every joint the stage adds or moves.
- New invariant: adding joints must not move any vertex at rest (0.1 mm tolerance).

### 2. Forearm roll from the real elbow
In [AvatarBodyMechanic.cpp](engine/runtime/src/mechanics/builtin/avatar_body/AvatarBodyMechanic.cpp) and [TwistDistribution.h](engine/runtime/src/mechanics/builtin/TwistDistribution.h):
- After the IK solve, roll the upper arm and forearm so the elbow hinge matches the shoulder-elbow-wrist plane. Neutral is then thumb-up in any arm pose. In the prototype this held in all four poses tried, on both avatars.
- Measure palm roll from that neutral and share it along the forearm twist joints. The hand still lands exactly on the controller.
- Elbow position stays independent of palm roll, so turning the palm cannot swing the arm.
- The upper arm now rolls too, so add two twist joints per upper arm to protect the shoulder.
- When the arm is almost straight, keep the last stable bend plane so the roll cannot flip.
- Fade all of this roll (upper arm and forearm) with the existing `release` value when tracking is lost, so the clip takes the arm back with no leftover twist.

### 3. Finger joints refitted to the mesh
New module `uthana/finger_refit.py`. Uthana still rigs every avatar; this corrects its result.
- Find the five fingers from the mesh surface. This found exactly five on all six hands tested, including a 157-vertex hand.
- Trace each finger's centreline and place its three joints on it at anatomical proportions. Add a fingertip joint so the last bone has a true direction.
- Re-skin with smooth weights over the connected surface: no hard cut-offs, no sharing between neighbouring fingers, and a soft blend into the palm.
- Joint names, order and rest rotations stay the same. Fix 7 checks that this keeps the animations intact.

In [HandPoseMechanic.cpp](engine/runtime/src/mechanics/builtin/hand_pose/HandPoseMechanic.cpp):
- Full curl becomes about 80 / 95 / 62 degrees (knuckle / middle / tip), down from 77 / 89 / 66 with an over-bent tip. Published fist measurements are 79-97 / 87-90 / 52-68.
- The middle joint leads and the tip follows it. Button mapping does not change.
- Check the default Hands Only hands too, since they share this code.

### 4. Keep hand detail
In [glb_optimize.cpp](engine/tools/glb_optimize.cpp), which currently passes no vertex locks:
- For the player avatar, protect hand and wrist vertices in LOD0 and LOD1. The player's own body always draws LOD0.
- Target at least 400 triangles per finger where the source has them, inside the existing avatar budget.

### 5. A quality gate that looks at the result
Replace the "alignment" score, which passed bad hands. After decimation, pose the shipped LOD0 and measure it:
- Rest pose unchanged; palm roll from -90 to +90 in four arm poses; each finger at 0, 25, 50, 75 and 100% curl.
- Limits on torn edges, crushed edges, forearm sideways shift and wrist thickness, always compared with Uthana's original.
- If a hand is worse than the original, that hand keeps the original. If an arm fails, its twist joints are left out and the engine fallback is used. Both are reported as warnings.

### 6. Safe upgrade for games already changed
In [stage_avatar_conditioning.py](apps/orchestrator/ptv_orchestrator/pipeline/stage_avatar_conditioning.py):
- Bump to version 2. A version 1 avatar is restored from `.pre_conditioning/` first, then conditioned again.
- Refresh that backup whenever Uthana produces a new file. Today an old backup would be kept.
- **Refresh player avatar** stays free and is the only step existing games need.

### 7. Keep Uthana's animations intact
No retargeting or keyframe edits are planned. I compared the original and conditioned avatars at 24 points through every clip (idle, walk, run). This run had the forearm twist joints only, not the finger refit or upper-arm joints:

- **Game 1, largest vertex difference:** shipped 956.7 mm, corrected matrix 0.000 mm
- **Game 2, largest vertex difference:** shipped 37.4 mm, corrected matrix 0.032 mm

Channels, node order, joint order and rest transforms were unchanged in both games.

**Safety rules**, enforced in `rig_conditioning.py`. If one fails, that hand or arm keeps Uthana's original:
- Existing nodes and skin joints keep their order; new ones are only appended.
- Existing rest rotations and all keyframes stay unchanged.
- Moved joints must have no translation or scale keyframes. Today only `Hips` has any.
- Each vertex keeps at most 4 joints. 22-25% of forearm vertices already use all 4, so splitting drops their smallest weight. That is harmless on the forearm (included in the numbers above) but must be checked on the upper arm.

**Clip comparison.** Test whichever clips are in that avatar's own GLB. Clips it does not have are skipped, not failed.
- Conditioned file against Uthana's original: body, legs and head within 0.1 mm; arms within 1 mm; fingers keep the same joint rotations with no more torn edges than the original.
- Shipped LOD0 has different vertices, so it is compared with an LOD0 made from the original in the same way, using joint poses and torn edges.

**Double rotation.** The engine already skips a clip's keyframes on any joint that IK or finger posing sets that frame, and returns undriven joints to rest. A test will lock this in for the twist joints.

**Grip on the controller.** `HandRig.cpp` derives the grip from the knuckle joints. With the prototype refit, the hand would tilt 6-11 degrees and the palm would move 4-11 mm on the controller.
- Measure the old and refitted palm frames against the real palm surface and keep the closer one.
- If the old one wins, pass it to the engine through `asset_contract.json` and `scene.json`.
- Either way, a held weapon must keep its place relative to the hand and its aim relative to the controller.

## Proving it works

**Automated tests**
- Fixtures with a mesh offset (the case I missed), misplaced finger joints and low-poly hands.
- The clip comparison and safety rules from fix 7, including a deliberately broken file that must be rejected.
- Handover from clip to IK and back: no pop and no leftover twist.
- C++ tests that run the real arm solve across arm poses and palm rolls, checking hand accuracy, no flips and wrist residual.
- Full pytest and ctest runs.

**On your headset**
- Add a `debug.ptv.verify_avatar` mode beside the existing verify modes. It feeds scripted controller poses and button values through the normal input path, so you do not need to hold anything.
- Capture palm up, palm down and each finger curl in both games, and compare them with your ten images.
- Capture idle, walk and run, a held weapon where the game has one, and a tracking loss and return.
- I will look at every screenshot and keep fixing until they are right. Then you do the final check by hand, because only you can judge how it feels.

**Then**
- Refresh both games. Replace `samples/quest-sample/TheShootingRangeGame.apk`, which currently contains the broken version, only after the screenshots pass.
- Correct the 09d stage docs (both trees), `uthana.md`, `troubleshooting.md` and `AGENTS.md`.

## Not included
- **Meta body tracking (`XR_FB_body_tracking`).** It infers the elbow from the headset and controllers and needs an extra app permission. None of the four causes needs it. It is a sensible later upgrade for elbow position.
- **NPC rigs.** They stay untouched.

## Sources used
- Khronos glTF skinning tutorial: a joint matrix is the joint's global transform times its inverse bind matrix, and any mesh offset is folded into the inverse binds. This is the rule my code broke.
- Meta body joint reference: a separate wrist-twist joint sits between the lower arm and the hand.
- Bounded Biharmonic Weights: smooth, shape-aware, local weights.
- Finger motion studies (PubMed 21452110, 24859993) for curl angles and joint coupling.
- I have not read every link you sent. I will go through the IK and swing-twist ones (ozz-animation, theorangeduck, cmt, Unreal twist bones) while building fix 2.
