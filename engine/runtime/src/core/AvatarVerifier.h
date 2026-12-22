#pragma once

// The avatar pass of on-headset verification (``debug.ptv.verify_avatar``).
//
// The stretched arms and torn fingers of the first conditioned avatars passed
// every numeric check and were obvious the moment someone put the headset on.
// This pass shows them without anyone having to: a scripted player stands
// still while its controllers and buttons go through fixed poses -- palms down,
// thumb-up and up, every finger at every stage of its curl, reaching, across,
// at the hip, a held weapon, walking, running, tracking lost and found -- and a
// scripted camera looks at each from the player's own eyes or from outside, for
// a Quest screenshot.
//
// The poses go in at the same place tracked ones do and the buttons through the
// ordinary snapshot, so what is photographed is the real game: IK, twist, finger
// curl, clips, skinning and the shipped LOD. The headset can lie on a desk.
//
// ``apps/orchestrator/scripts/verify_avatar.py`` runs it and collects the shots
// named by the ``avatar: pose`` lines.

#include <cstdint>
#include <string>
#include <vector>

#include "ptv/api/InputSnapshot.h"
#include "ptv/api/MechanicContext.h"
#include "ptv/ecs/World.h"

namespace ptv {

class AvatarVerifier {
public:
    AvatarVerifier();
    /** The rig's world matrix this frame; poses are scripted relative to it. */
    void set_rig(const Mat4& rig) { rig_ = rig; }
    /** Hand ``h``'s scripted GRIP pose in the world. */
    bool scripted_pose(int h, Vec3* pos, Quat* rot, bool* valid) const;
    /** Hand ``h``'s AIM rotation in the world (a real controller reports it
     *  apart from the grip; weapons point along it). */
    Quat aim_rotation(int h) const;
    void patch(InputSnapshot& s) const;
    /** Where the eyes are drawn from, in rig space. */
    Mat4 camera() const;
    Quat head_rotation() const;
    void tick(float dt, World& world, MechanicContext& ctx);

    static constexpr float kEyeHeightM = 1.6f;

private:
    struct HandPose {
        Vec3 at{0.0f};
        /** Where the fingers point and what the palm faces, in rig space. */
        Vec3 fingers{0.0f, 0.0f, -1.0f};
        Vec3 palm{0.0f, -1.0f, 0.0f};
        bool tracked{true};
    };
    struct Step {
        std::string id;
        HandPose hands[2]{};
        float trigger{0.0f};
        float grip{0.0f};
        bool thumb{false};
        float stick{0.0f};  // forward on the left stick
        bool sprint{false};
        bool weapon{false};
        Vec3 eye{0.0f, kEyeHeightM, 0.0f};
        Vec3 look{0.0f, 1.2f, -0.5f};
        bool first_person{true};
    };
    static Quat grip_rotation(int h, const HandPose& p);
    void report(World& world, MechanicContext& ctx, const Step& s) const;

    std::vector<Step> steps_;
    std::size_t index_{0};
    float t_{0.0f};
    float start_s_{0.0f};
    bool said_{false};
    bool done_{false};
    bool held_asked_{false};
    std::uint32_t weapon_{0xFFFFFFFFu};
    Mat4 rig_{1.0f};
    // What the hands are at now, eased from step to step.
    Vec3 pos_[2]{Vec3(-0.17f, 1.2f, -0.35f), Vec3(0.17f, 1.2f, -0.35f)};
    Quat rot_[2]{Quat(1, 0, 0, 0), Quat(1, 0, 0, 0)};
    float trigger_{0.0f};
    float grip_{0.0f};
    float prev_trigger_{0.0f};
    float prev_grip_{0.0f};
    bool prev_click_{false};
};

}  // namespace ptv
