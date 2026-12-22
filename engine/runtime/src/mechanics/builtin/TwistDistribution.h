#pragma once

// ---------------------------------------------------------------------------
// Forearm twist distribution -- share the hand's roll along the forearm.
//
// Turning the palm up (supination) or down (pronation) is a rotation of the
// radius around the ulna along the whole forearm: the skin near the elbow
// barely turns, the skin at the wrist turns with the hand. An IK arm that
// only swings its forearm to point at the wrist puts ALL of that roll on the
// hand joint, and the few centimetres of skin blended between forearm and
// hand twist like a candy wrapper. Meta's Movement SDK fixes the same thing
// with its twist processor; this is the same idea:
//
//   1. Swing-twist decomposition: the hand's rotation relative to the
//      forearm, split into a twist about the forearm axis and the rest.
//   2. That twist is measured from a NEUTRAL roll (the thumb-up "handshake"
//      pose), so the 180-degree wrap of an angle sits at a pose a human arm
//      cannot reach -- turning the palm up never flips the forearm.
//   3. A soft limit (tanh knee) keeps the forearm within a human range; any
//      excess stays on the wrist.
//   4. Each twist joint along the forearm takes the fraction of the twist
//      that matches how far along the forearm it sits.
//
// The neutral roll only means anything if the forearm itself is rolled the
// way an elbow holds it, so the arm solve first puts the elbow hinge on the
// shoulder-elbow-wrist plane (two_bone_ik::oriented_bone). Thumb-up then is
// the same twist wherever the arm points. The upper arm takes that roll too,
// and its own twist joints hand it back toward the shoulder.
//
// Pure maths on glm types, so it is unit-testable without a skeleton.
// ---------------------------------------------------------------------------

#include <algorithm>
#include <cmath>

#include <glm/glm.hpp>
#include <glm/gtc/quaternion.hpp>

namespace ptv::twist {

inline constexpr float kPi = 3.14159265358979323846f;

/** ``a`` wrapped into (-pi, pi]. */
inline float wrap_pi(float a) {
    if (!std::isfinite(a)) return 0.0f;
    a = std::fmod(a + kPi, 2.0f * kPi);
    if (a < 0.0f) a += 2.0f * kPi;
    return a - kPi;
}

/** Signed angle of the twist component of ``q`` about unit ``axis``, in
 *  (-pi, pi]. The twist is the projection of q's vector part onto the axis;
 *  a pure swing has none. At exactly a 180-degree swing the twist is
 *  undefined and 0 is returned. */
inline float twist_angle(const glm::quat& q, const glm::vec3& axis) {
    const float d = q.x * axis.x + q.y * axis.y + q.z * axis.z;
    if (std::abs(d) < 1e-9f && std::abs(q.w) < 1e-9f) return 0.0f;
    return wrap_pi(2.0f * std::atan2(d, q.w));
}

/** Signed angle about unit ``axis`` that turns ``from`` onto ``to``, both
 *  projected onto the plane perpendicular to the axis. 0 when either
 *  projection vanishes. */
inline float signed_angle_about(const glm::vec3& from, const glm::vec3& to,
                                const glm::vec3& axis) {
    glm::vec3 a = from - axis * glm::dot(from, axis);
    glm::vec3 b = to - axis * glm::dot(to, axis);
    if (glm::length(a) < 1e-6f || glm::length(b) < 1e-6f) return 0.0f;
    a = glm::normalize(a);
    b = glm::normalize(b);
    return std::atan2(glm::dot(glm::cross(a, b), axis), glm::dot(a, b));
}

/** ``value`` passed through up to ``(1 - softness) * limit``, then eased
 *  toward ``limit`` with tanh, so the forearm slows into its range rather
 *  than stopping dead. */
inline float soft_clamp(float value, float limit, float softness = 0.25f) {
    if (limit <= 0.0f) return 0.0f;
    const float mag = std::abs(value);
    const float knee = limit * (1.0f - std::clamp(softness, 0.01f, 0.5f));
    if (mag <= knee) return value;
    const float span = std::max(limit - knee, 1e-4f);
    const float eased = knee + span * std::tanh((mag - knee) / span);
    return value >= 0.0f ? eased : -eased;
}

/** Twist (radians, about the forearm axis in the forearm's frame) the
 *  forearm's twist joints should share, given the hand's rotation in the
 *  forearm's frame now (``rel``) and at bind (``rel_bind``).
 *
 *  ``neutral`` is the bind-relative twist of the thumb-up pose; the result
 *  is ``neutral + soft_clamp(wrap_pi(twist - neutral), limit)``, so it is
 *  continuous through palm-up and palm-down and bounded to a human range
 *  around the handshake pose. */
inline float distributed_twist(const glm::quat& rel, const glm::quat& rel_bind,
                               const glm::vec3& axis_forearm, float neutral,
                               float limit) {
    const glm::quat delta = glm::normalize(rel * glm::inverse(rel_bind));
    const float theta = twist_angle(delta, axis_forearm);
    const float phi = wrap_pi(theta - neutral);
    return neutral + soft_clamp(phi, limit);
}

/** The fraction of a bone's twist a twist joint applies in its OWN local frame.
 *
 *  ``u`` is how far along the bone it sits, which is also the share of the
 *  twist it should show in the world. ``parent_u`` is the share its parent
 *  already carries: 0 for a forearm (the forearm does not roll with the hand),
 *  1 for an upper arm (which rolls fully with the elbow, so its twist joints
 *  roll BACK: -1 at the shoulder, -0.5 half way), or the parent's own ``u``
 *  when twist joints are chained (Twist02 under Twist01). */
inline float local_share(float u, float parent_u) { return u - parent_u; }

/** ``angle`` on the turn nearest ``centre``: continuous over a full turn
 *  around ``centre`` instead of around zero. */
inline float unwrap_near(float angle, float centre) {
    return centre + wrap_pi(angle - centre);
}

}  // namespace ptv::twist
