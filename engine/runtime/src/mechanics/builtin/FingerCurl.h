#pragma once

// ---------------------------------------------------------------------------
// How a finger closes: which joint bends, how far, and when.
//
// Measured fists bend the knuckle 79-97 degrees, the middle joint 87-90 and
// the last joint 52-68 (PubMed 21452110). The middle joint leads, the last
// joint is tied to it at roughly two thirds of its angle (it shares a tendon),
// and the knuckle finishes the movement. Bending all three in step instead
// makes a half-closed hand look like a claw.
//
// Mirrored by apps/orchestrator/.../uthana/pose_check.py, which checks an
// avatar's skin in exactly these poses.
// ---------------------------------------------------------------------------

#include <algorithm>

namespace ptv::finger_curl {

inline constexpr float kDeg = 3.14159265358979323846f / 180.0f;
/** Full curl per joint: knuckle, middle joint, last joint. */
inline constexpr float kFull[3] = {80.0f * kDeg, 95.0f * kDeg, 62.0f * kDeg};

/** Angle of joint ``segment`` (0 = knuckle) when the finger is ``amount``
 *  closed. Reaches the full angle at 1 and rises all the way. */
inline float segment_angle(int segment, float amount) {
    const float a = std::clamp(amount, 0.0f, 1.0f);
    const float lead = a * (1.25f - 0.25f * a);   // middle and last joint
    const float trail = a * (0.70f + 0.30f * a);  // knuckle
    const int s = std::clamp(segment, 0, 2);
    return (s == 0 ? trail : lead) * kFull[s];
}

}  // namespace ptv::finger_curl
