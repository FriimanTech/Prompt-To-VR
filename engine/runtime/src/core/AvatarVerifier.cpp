#include "AvatarVerifier.h"

#include <algorithm>
#include <cmath>

#include <glm/gtc/matrix_transform.hpp>
#include <glm/gtc/quaternion.hpp>

#include "ptv/api/BodySlots.h"
#include "ptv/core/Logger.h"

namespace ptv {
namespace {

constexpr std::uint32_t kNone = 0xFFFFFFFFu;
constexpr float kStartS = 4.0f;    // scene settles, meshes stream in
constexpr float kSettleS = 1.4f;   // into the pose, assists and curls settle
constexpr float kHoldS = 5.0f;     // long enough for a Quest screenshot
constexpr float kEaseTau = 0.12f;

Vec3 mirror(const Vec3& v) { return Vec3(-v.x, v.y, v.z); }

}  // namespace

AvatarVerifier::AvatarVerifier() {
    // Everything is written for the RIGHT hand and mirrored for the left.
    const auto both = [](Step& s, const Vec3& at, const Vec3& fingers, const Vec3& palm) {
        s.hands[1] = {at, fingers, palm, true};
        s.hands[0] = {mirror(at), mirror(fingers), mirror(palm), true};
    };
    const Vec3 front(0.17f, 1.16f, -0.27f);
    const Vec3 ahead(0.0f, 0.15f, -1.0f);
    const Vec3 down(0.0f, -1.0f, 0.0f), up(0.0f, 1.0f, 0.0f), inward(-1.0f, 0.0f, 0.0f);

    // --- Turning the palm, elbows at the side (the reported poses) --------
    for (const auto& [id, palm] : {std::pair<const char*, Vec3>{"palms_down", down},
                                   {"thumbs_up", inward},
                                   {"palms_up", up}}) {
        Step s;
        s.id = id;
        both(s, front, ahead, palm);
        steps_.push_back(s);
    }
    // --- Every stage of a curl, palms up so the fingers are in view -------
    for (const int pct : {25, 50, 75, 100}) {
        Step s;
        s.id = "curl_" + std::to_string(pct);
        both(s, front, ahead, up);
        s.trigger = s.grip = static_cast<float>(pct) / 100.0f;
        s.thumb = pct == 100;
        steps_.push_back(s);
    }
    // --- Each control on its own ------------------------------------------
    for (const char* id : {"trigger_only", "grip_only", "thumb_only"}) {
        Step s;
        s.id = id;
        both(s, front, ahead, up);
        s.trigger = s.id == "trigger_only" ? 1.0f : 0.0f;
        s.grip = s.id == "grip_only" ? 1.0f : 0.0f;
        s.thumb = s.id == "thumb_only";
        steps_.push_back(s);
    }
    // --- Hands raised in front of the face --------------------------------
    for (const int pct : {0, 50, 100}) {
        Step s;
        s.id = "raised_" + std::to_string(pct);
        both(s, Vec3(0.14f, 1.42f, -0.28f), Vec3(0.0f, 1.0f, -0.15f), Vec3(0.0f, 0.1f, 1.0f));
        s.trigger = s.grip = static_cast<float>(pct) / 100.0f;
        s.look = Vec3(0.0f, 1.42f, -0.5f);
        steps_.push_back(s);
    }
    // --- Where arms go ----------------------------------------------------
    {
        Step s;
        s.id = "reach";
        both(s, Vec3(0.2f, 1.3f, -0.46f), Vec3(0.0f, 0.0f, -1.0f), inward);
        s.look = Vec3(0.0f, 1.25f, -0.6f);
        steps_.push_back(s);
        s = Step{};
        s.id = "across";
        both(s, Vec3(-0.06f, 1.18f, -0.26f), Vec3(-0.9f, 0.1f, -0.5f), down);
        s.hands[0].at = Vec3(0.06f, 1.3f, -0.3f);
        steps_.push_back(s);
        s = Step{};
        s.id = "hip";
        both(s, Vec3(0.3f, 0.92f, 0.08f), Vec3(0.0f, -0.9f, -0.35f), inward);
        s.look = Vec3(0.12f, 0.9f, -0.12f);
        steps_.push_back(s);
    }
    // --- From outside -----------------------------------------------------
    for (const auto& [id, palm] : {std::pair<const char*, Vec3>{"outside_palms_down", down},
                                   {"outside_palms_up", up}}) {
        Step s;
        s.id = id;
        both(s, front, ahead, palm);
        s.first_person = false;
        s.eye = Vec3(0.75f, 1.5f, -0.95f);
        s.look = Vec3(0.12f, 1.18f, -0.15f);
        steps_.push_back(s);
    }
    for (const int pct : {50, 100}) {
        Step s;
        s.id = "close_" + std::to_string(pct);
        both(s, front, ahead, inward);
        s.trigger = s.grip = static_cast<float>(pct) / 100.0f;
        s.thumb = pct == 100;
        s.first_person = false;
        // From the palm side, 30 cm away.
        s.eye = front + Vec3(-0.22f, 0.10f, -0.20f);
        s.look = front + Vec3(0.0f, 0.02f, -0.03f);
        steps_.push_back(s);
    }
    {
        Step s;
        s.id = "weapon";
        both(s, Vec3(0.13f, 1.3f, -0.3f), Vec3(0.0f, 0.0f, -1.0f), inward);
        s.hands[0].at = Vec3(-0.25f, 1.05f, -0.2f);
        s.grip = 1.0f;
        s.weapon = true;
        steps_.push_back(s);
        s.id = "weapon_outside";
        s.first_person = false;
        s.eye = Vec3(0.7f, 1.55f, -0.8f);
        s.look = Vec3(0.12f, 1.28f, -0.3f);
        steps_.push_back(s);
    }
    // --- Uthana's clips: the controllers are gone, the clip has the arms --
    {
        Step s;
        both(s, front, ahead, inward);
        s.hands[0].tracked = s.hands[1].tracked = false;
        s.id = "tracking_lost";
        steps_.push_back(s);
        s.hands[0].tracked = s.hands[1].tracked = true;
        s.id = "tracking_back";
        steps_.push_back(s);
        s.hands[0].tracked = s.hands[1].tracked = false;
        s.first_person = false;
        s.eye = Vec3(1.5f, 1.35f, -1.7f);
        s.look = Vec3(0.0f, 0.95f, 0.0f);
        s.id = "clip_idle";
        steps_.push_back(s);
        s.id = "clip_walk";
        s.stick = 1.0f;
        steps_.push_back(s);
        s.id = "clip_run";
        s.sprint = true;
        steps_.push_back(s);
    }
}

Quat AvatarVerifier::grip_rotation(int h, const HandPose& p) {
    // OpenXR grip: +X out of the left palm and into the right one, fingers
    // along -Y (HandRig.cpp uses the same frame).
    const Vec3 f = glm::normalize(p.fingers);
    const Vec3 n = glm::normalize(p.palm - f * glm::dot(p.palm, f));
    const Vec3 x = h == 0 ? n : -n;
    return glm::normalize(glm::quat_cast(Mat3(x, -f, glm::cross(x, -f))));
}

bool AvatarVerifier::scripted_pose(int h, Vec3* pos, Quat* rot, bool* valid) const {
    if (done_) return false;
    *pos = Vec3(rig_ * Vec4(pos_[h], 1.0f));
    *rot = glm::normalize(glm::quat_cast(Mat3(rig_)) * rot_[h]);
    *valid = steps_[index_].hands[h].tracked;
    return true;
}

Quat AvatarVerifier::aim_rotation(int h) const {
    // Where a pointed controller aims: along the fingers, thumb side up.
    const Mat3 grip(rot_[h]);
    return glm::normalize(glm::quat_cast(Mat3(rig_)) *
                          glm::quatLookAtRH(-grip[1], -grip[2]));
}

Quat AvatarVerifier::head_rotation() const {
    const Step& s = steps_[index_];
    if (!s.first_person) return Quat(1, 0, 0, 0);
    return glm::normalize(glm::quatLookAtRH(
        glm::normalize(s.look - Vec3(0.0f, kEyeHeightM, 0.0f)), Vec3(0.0f, 1.0f, 0.0f)));
}

Mat4 AvatarVerifier::camera() const {
    const Step& s = steps_[index_];
    return glm::inverse(glm::lookAtRH(s.eye, s.look, Vec3(0.0f, 1.0f, 0.0f)));
}

void AvatarVerifier::patch(InputSnapshot& s) const {
    if (done_) return;
    const Step& step = steps_[index_];
    for (int h = 0; h < 2; ++h) {
        auto& hs = s.hands[h];
        // Only the right hand squeezes while a weapon is held: the left would
        // pick up whatever is near it.
        const float on = step.weapon && h == 0 ? 0.0f : 1.0f;
        hs.trigger = on * trigger_;
        hs.prev_trigger = on * prev_trigger_;
        hs.grip = on * grip_;
        hs.prev_grip = on * prev_grip_;
        hs.trigger_touched = hs.prev_trigger_touched = false;
        hs.thumbrest_touched = hs.prev_thumbrest_touched = false;
        hs.face_button_touched = hs.prev_face_button_touched = false;
        hs.thumbstick_touched = hs.prev_thumbstick_touched = step.thumb;
        hs.thumbstick = Vec2(0.0f, h == 0 ? step.stick : 0.0f);
        const bool click = h == 0 && step.sprint;
        hs.thumbstick_click = click;
        hs.prev_thumbstick_click = h == 0 && prev_click_;
    }
}

void AvatarVerifier::report(World& world, MechanicContext& ctx, const Step& s) const {
    std::uint32_t avatar = kNone;
    for (int h = 0; h < 2 && avatar == kNone; ++h) {
        if (ctx.hands != nullptr) avatar = ctx.hands->finger_target(h);
    }
    std::string measured;
    if (ctx.skeleton != nullptr && avatar != kNone && ctx.skeleton->has_skeleton(avatar)) {
        const ISkeleton& sk = *ctx.skeleton;
        const int n = sk.joint_count(avatar);
        for (int h = 0; h < 2; ++h) {
            const std::string sfx = body_side_suffix(h);
            const int hand = sk.joint_for_slot(avatar, ("hand" + sfx).c_str());
            for (int j = 0; j < n; ++j) {
                const std::string name = sk.joint_name(avatar, j);
                if (sk.joint_parent(avatar, j) != hand || name.size() < 9 ||
                    name.compare(name.size() - 9, 9, "GripFrame") != 0) {
                    continue;
                }
                // How far the drawn hand is from the controller.
                const Mat4 g = sk.joint_world(avatar, j);
                const Vec3 want(rig_ * Vec4(pos_[h], 1.0f));
                const Quat want_rot = glm::normalize(glm::quat_cast(Mat3(rig_)) * rot_[h]);
                const Quat have = glm::normalize(glm::quat_cast(Mat3(
                    glm::normalize(Vec3(g[0])), glm::normalize(Vec3(g[1])),
                    glm::normalize(Vec3(g[2])))));
                const float off = glm::length(Vec3(g[3]) - want) * 1000.0f;
                const float turn = glm::degrees(2.0f * std::acos(
                    std::clamp(std::fabs(glm::dot(have, want_rot)), 0.0f, 1.0f)));
                measured += fmt::format(" {}_off_mm={:.1f} {}_off_deg={:.1f}", h == 0 ? "left" : "right",
                                        off, h == 0 ? "left" : "right", turn);
            }
        }
        const char* clip = sk.current_clip(avatar);
        measured += fmt::format(" clip={}", clip != nullptr && *clip ? clip : "-");
    }
    if (s.weapon) {
        const std::uint32_t held = ctx.hands != nullptr ? ctx.hands->held_entity(1) : kNone;
        measured += fmt::format(" held={}", held == kNone ? std::string("none")
                                                          : std::to_string(held));
    }
    (void)world;
    PTV_INFO("avatar: pose id={} index={} of={}{}", s.id, index_, steps_.size(), measured);
}

void AvatarVerifier::tick(float dt, World& world, MechanicContext& ctx) {
    if (done_ || dt <= 0.0f) return;
    prev_trigger_ = trigger_;
    prev_grip_ = grip_;
    prev_click_ = steps_[index_].sprint;
    if (start_s_ < kStartS) {
        start_s_ += dt;
        if (start_s_ < kStartS) return;
        // Something to hold: the first grabbable with a hold profile.
        for (const auto e : world.registry().view<CHoldProfile, CTransform>()) {
            const auto id = static_cast<std::uint32_t>(e);
            if (has_tag(world, id, "template")) continue;
            weapon_ = id;
            break;
        }
        PTV_INFO("avatar: begin poses={} weapon={}", steps_.size(), weapon_ != kNone ? 1 : 0);
    }
    const Step& s = steps_[index_];
    t_ += dt;
    const float k = 1.0f - std::exp(-dt / kEaseTau);
    for (int h = 0; h < 2; ++h) {
        pos_[h] = glm::mix(pos_[h], s.hands[h].at, k);
        rot_[h] = glm::normalize(glm::slerp(rot_[h], grip_rotation(h, s.hands[h]), k));
    }
    trigger_ += (s.trigger - trigger_) * k;
    grip_ += (s.grip - grip_) * k;
    if (s.weapon && !held_asked_ && t_ > 0.6f && weapon_ != kNone && ctx.hands != nullptr) {
        ctx.hands->request_hold(1, weapon_);
        if (t_ > 0.9f) held_asked_ = true;
    }
    // Walk and run have to be seen moving: a wall ends them early.
    const float settle = s.stick > 0.0f ? 0.8f : kSettleS;
    if (!said_ && t_ >= settle) {
        said_ = true;
        report(world, ctx, s);
    }
    if (t_ < settle + kHoldS) return;
    t_ = 0.0f;
    said_ = false;
    ++index_;
    while (index_ < steps_.size() && steps_[index_].weapon && weapon_ == kNone) ++index_;
    if (index_ >= steps_.size()) {
        index_ = steps_.size() - 1;
        done_ = true;
        PTV_INFO("avatar: done");
    }
}

}  // namespace ptv
