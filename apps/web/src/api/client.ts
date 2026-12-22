const BASE = "/api";

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(BASE + path, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText}: ${text}`);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export type ProjectSummary = {
  project_id: string;
  title: string;
  current_stage: string;
  status: string;
  updated_at: string;
};

export type StageRecord = {
  stage: string;
  status: string;
  started_at: string | null;
  ended_at: string | null;
  message: string;
  artifacts: string[];
};

export type TargetDevice = "pcvr" | "quest";

/** What the player is: the engine's default hands, or a generated full body. */
export type PlayerExperience = "hands_only" | "full_avatar";

export type ProjectState = {
  project_id: string;
  title: string;
  prompt: string;
  created_at: string;
  updated_at: string;
  current_stage: string;
  status: string;
  target_device: TargetDevice;
  /** Absent on projects created before the choice existed (= full_avatar). */
  player_experience?: PlayerExperience;
  stages: StageRecord[];
  latest_build_exe: string | null;
  latest_build_dir: string | null;
  latest_scene_json: string | null;
  latest_build_apk: string | null;
  /** The New Project page's "Custom Quest Optimizations" text ("" = automatic). */
  custom_quest_optimizations?: string;
};

/** What the optimization_preferences stage makes of the user's wording. */
export type OptimizationPreview = {
  preferences: Record<string, unknown> | null;
  /** Human-readable overrides, unsupported requests and clamps. */
  lines: string[];
  differs_from_auto: boolean;
  /** The non-blocking warning text ("" when everything is automatic). */
  warning: string;
  error?: string;
};

export type MemoryStatus =
  | "verified_safe"
  | "estimated_safe_not_device_tested"
  | "at_risk"
  | "failed_on_device";

export type Artifact = {
  id: string;
  kind: string;
  path: string;
  size_bytes: number;
  sha256: string;
  stage: string;
  created_at: string;
  description: string | null;
};

export type Health = {
  ok: boolean;
  has_anthropic_key: boolean;
  has_openai_key: boolean;
  has_google_key: boolean;
  has_tripo_key: boolean;
  has_uthana_key?: boolean;
  cmake_generator: string;
  vcpkg_root: string | null;
};

export const api = {
  health: () => req<Health>("/health"),
  listProjects: () => req<ProjectSummary[]>("/projects"),
  getProject: (id: string) => req<ProjectState>(`/projects/${id}`),
  createProject: (
    title: string,
    prompt: string,
    target_device: TargetDevice = "quest",
    player_experience: PlayerExperience = "full_avatar",
    custom_quest_optimizations = "",
  ) =>
    req<{
      project_id: string;
      target_device: TargetDevice;
      player_experience: PlayerExperience;
    }>("/projects", {
      method: "POST",
      body: JSON.stringify({
        title,
        prompt,
        target_device,
        player_experience,
        custom_quest_optimizations,
      }),
    }),
  previewOptimizations: (prompt: string, custom_quest_optimizations: string) =>
    req<OptimizationPreview>("/optimization-preferences/preview", {
      method: "POST",
      body: JSON.stringify({ prompt, custom_quest_optimizations }),
    }),
  /** Always downloadable after a Quest build, whatever its memory status. */
  apkUrl: (id: string) => `${BASE}/projects/${id}/apk`,
  /** A project-relative JSON artifact, or null when it does not exist yet. */
  projectJson: async <T = Record<string, unknown>>(id: string, path: string) => {
    const res = await fetch(
      `${BASE}/projects/${id}/file?path=${encodeURIComponent(path)}`,
    );
    if (!res.ok) return null;
    return (await res.json()) as T;
  },
  listArtifacts: (id: string) => req<Artifact[]>(`/projects/${id}/artifacts`),
  listLogs: (id: string) => req<string[]>(`/projects/${id}/logs`),
  getLog: async (id: string, name: string) => {
    const res = await fetch(BASE + `/projects/${id}/logs/${name}`);
    if (!res.ok) return "";
    return res.text();
  },
  run: (
    id: string,
    opts?: { stage?: string; resume?: boolean; resume_from?: string },
  ) =>
    req<{ ok: boolean; mode: string; stage?: string }>(`/projects/${id}/run`, {
      method: "POST",
      body: JSON.stringify(opts ?? {}),
    }),
  /** Stop the in-flight run. Also clears a stale "running" state left by a
   *  server that was killed mid-stage, so the project becomes usable again. */
  abort: (id: string) =>
    req<{ ok: boolean; aborted: boolean; reconciled: boolean }>(
      `/projects/${id}/abort`,
      { method: "POST" },
    ),
  launch: (id: string, scene_json?: string) =>
    req<{ ok: boolean; exe?: string; apk?: string; package?: string }>(
      `/projects/${id}/launch`,
      {
        method: "POST",
        body: JSON.stringify({ scene_json: scene_json ?? null }),
      },
    ),
  /** Quest only: re-run the on-headset verification (report-only). */
  verify: (id: string) =>
    req<{ ok: boolean; mode: string; stage: string }>(`/projects/${id}/verify`, {
      method: "POST",
    }),
  /** Full Player Avatar only: re-condition the avatar's arms and fingers and
   *  rebuild (normalization, LODs, scene, build). Free. */
  refreshAvatar: (id: string) =>
    req<{ ok: boolean; mode: string; stage: string }>(
      `/projects/${id}/refresh-avatar`,
      { method: "POST" },
    ),
  launchSample: () =>
    req<{ ok: boolean; exe: string }>("/sample/launch", { method: "POST" }),
  launchQuestSample: () =>
    req<{ ok: boolean; apk: string; package: string }>("/sample/launch-quest", {
      method: "POST",
    }),
};

export function eventStream(projectId: string): EventSource {
  return new EventSource(`${BASE}/projects/${projectId}/events`);
}

/** URL for the raw bytes of an artifact (image preview, download, ...). The
 *  `path` is the artifact's repo-relative path from the /artifacts endpoint. */
export function fileUrl(projectId: string, path: string): string {
  return `${BASE}/projects/${projectId}/file?path=${encodeURIComponent(path)}`;
}
