import type { MotionProfile } from './types';

export const DEFAULT_MOTION_PROFILE: MotionProfile = {
  version: '1.0.0',
  mode: 'pipeline',
  seed: 20261219,
  states: {
    cooldown_ms: 550,
    pre_speech_lead_ms: 150,
    interrupted_hold_ms: 260,
    cooldown_posture_decay: 0.65,
  },
  channels: {
    gaze:        { delay_ms: 15,  omega: 22.0, damping: 0.72 },
    brow_lid:    { delay_ms: 75,  omega: 11.5, damping: 0.72 },
    mouth_cheek: { delay_ms: 110, omega: 10.0, damping: 0.74 },
    lipsync:     { delay_ms: 0,   omega: 26.0, damping: 0.85 },
    head:        { delay_ms: 230, omega: 5.8,  damping: 0.68 },
    phase_cohesion_max_spread_ms: 210,
  },
  bio_noise: {
    breath: {
      base_period_sec: 4.2,
      period_jitter_sec: 0.55,
      inhale_ratio: 0.32,
      exhale_ratio: 0.53,
      pause_ratio: 0.15,
      deep_cycle_sec: 23.0,
      chest_amp: 0.0075,
      pitch_amp: 0.048,
    },
    blink: {
      min_interval_sec: 2.6,
      max_interval_sec: 5.4,
      min_cooldown_ms: 420,
      close_ms: 65,
      hold_ms: 35,
      open_ms: 145,
      gaze_jump_threshold: 0.24,
      emotion_jump_threshold: 0.45,
      on_turn_end_prob: 0.85,
      on_interrupted_prob: 0.95,
    },
  },
  audio_acting: {
    energy_peak_brow_weight: 0.24,
    energy_peak_nod_weight: 0.20,
    pitch_delta_brow_weight: 0.18,
    pitch_delta_pitch_weight: 0.14,
    pre_speech_inhale_boost: 0.45,
    pre_speech_brow_boost: 0.18,
    smile_peak_cheek_lift: 0.20,
    jaw_coupling_max_px: 2.8,
  },
  hard_limits: {
    head_yaw:     [-0.85, 0.85],
    head_pitch:   [-0.68, 0.68],
    head_roll:    [-0.72, 0.72],
    eye_look_x:   [-0.90, 0.90],
    eye_look_y:   [-0.65, 0.55],
    eye_open_l:   [0.0, 1.15],
    eye_open_r:   [0.0, 1.15],
    eye_smile:    [0.0, 1.0],
    brow_l_y:     [-0.80, 0.92],
    brow_r_y:     [-0.80, 0.92],
    brow_l_angle: [-0.95, 0.95],
    brow_r_angle: [-0.95, 0.95],
    mouth_open:   [0.0, 1.0],
    mouth_form:   [-0.95, 0.98],
    mouth_o:      [0.0, 1.0],
    cheek_blush:  [0.0, 0.85],
    max_combined_brow_lift_px: 14.0,
    max_combined_jaw_drop_px: 5.5,
  },
  secondary_physics: {
    hair_scale: 1.0,
    earring_scale: 1.0,
    torso_scale: 1.0,
  },
  lip_gloss: {
    enabled: true,
    strength: 1.0,
    light_azimuth_deg: -48.0,
    light_elevation_deg: 26.0,
    fill_strength: 0.28,
    shininess_broad: 22.0,
    shininess_sharp: 105.0,
  },
  body_lighting: {
    enabled: true,
    strength: 1.0,
    skin_spec: 0.15,
    fabric_spec: 0.15,
    rim_strength: 0.18,
    skin_harmony: 0.85,
  },
};

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function deepMerge(target: Record<string, unknown>, patch: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { ...target };
  for (const [k, val] of Object.entries(patch)) {
    if (val === undefined) continue;
    const baseVal = target[k];
    if (typeof val === 'number') {
      if (Number.isFinite(val)) out[k] = val;
    } else if (typeof val === 'boolean') {
      out[k] = val;
    } else if (Array.isArray(val) && val.length === 2 && typeof val[0] === 'number' && typeof val[1] === 'number') {
      if (Number.isFinite(val[0]) && Number.isFinite(val[1]) && val[0] <= val[1]) {
        out[k] = [val[0], val[1]];
      }
    } else if (isPlainObject(val) && isPlainObject(baseVal)) {
      out[k] = deepMerge(baseVal, val);
    } else if (typeof val === 'string' && (k === 'version' || (k === 'mode' && (val === 'legacy' || val === 'pipeline')))) {
      out[k] = val;
    }
  }
  return out;
}

export function mergeMotionProfile(base: MotionProfile, patch?: Partial<MotionProfile> | Record<string, unknown>): MotionProfile {
  if (!patch || !isPlainObject(patch)) return structuredClone(base);
  return deepMerge(
    structuredClone(base) as unknown as Record<string, unknown>,
    patch as Record<string, unknown>,
  ) as unknown as MotionProfile;
}

export async function loadMotionProfile(url = '/assets/motion_profile.json'): Promise<MotionProfile> {
  if (typeof fetch !== 'function') {
    return structuredClone(DEFAULT_MOTION_PROFILE);
  }
  try {
    const res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) return structuredClone(DEFAULT_MOTION_PROFILE);
    const json = (await res.json()) as Record<string, unknown>;
    return mergeMotionProfile(DEFAULT_MOTION_PROFILE, json);
  } catch {
    return structuredClone(DEFAULT_MOTION_PROFILE);
  }
}
