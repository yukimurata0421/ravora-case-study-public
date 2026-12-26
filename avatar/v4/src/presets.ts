import type { ActingPoseName, AvatarParams, EmotionPresetName, ParamKey } from './types';

export const PARAM_BOUNDS: Record<ParamKey, { min: number; max: number; step: number; label: string }> = {
  head_yaw:     { min: -1, max: 1,   step: 0.02, label: 'Head Yaw (左右)' },
  head_pitch:   { min: -1, max: 1,   step: 0.02, label: 'Head Pitch (上下)' },
  head_roll:    { min: -1, max: 1,   step: 0.02, label: 'Head Roll (傾き)' },
  eye_look_x:   { min: -1, max: 1,   step: 0.02, label: 'Eye Look X' },
  eye_look_y:   { min: -1, max: 1,   step: 0.02, label: 'Eye Look Y' },
  eye_open_l:   { min: 0,  max: 1.2, step: 0.02, label: 'Eye Open L' },
  eye_open_r:   { min: 0,  max: 1.2, step: 0.02, label: 'Eye Open R' },
  eye_smile:    { min: 0,  max: 1,   step: 0.02, label: 'Eye Smile' },
  brow_l_y:     { min: -1, max: 1,   step: 0.02, label: 'Brow L Y' },
  brow_r_y:     { min: -1, max: 1,   step: 0.02, label: 'Brow R Y' },
  brow_l_angle: { min: -1, max: 1,   step: 0.02, label: 'Brow L Angle' },
  brow_r_angle: { min: -1, max: 1,   step: 0.02, label: 'Brow R Angle' },
  mouth_open:   { min: 0,  max: 1,   step: 0.02, label: 'Mouth Open' },
  mouth_form:   { min: -1, max: 1,   step: 0.02, label: 'Mouth Form' },
  mouth_o:      { min: 0,  max: 1,   step: 0.02, label: 'Mouth O-Shape' },
  cheek_blush:  { min: 0,  max: 1,   step: 0.02, label: 'Cheek Blush' },
};

export const NEUTRAL_PARAMS: AvatarParams = {
  head_yaw: 0,
  head_pitch: 0,
  head_roll: 0,
  eye_look_x: 0,
  eye_look_y: 0,
  eye_open_l: 1.0,
  eye_open_r: 1.0,
  eye_smile: 0,
  brow_l_y: 0,
  brow_r_y: 0,
  brow_l_angle: 0,
  brow_r_angle: 0,
  mouth_open: 0,
  mouth_form: 0.15,
  mouth_o: 0,
  cheek_blush: 0.24,
};

// Expressive over-reaction presets aligned to Reference Sheet A (neutral), B (smile), C (tease/allure), D (soft_smile)
export const EMOTION_PRESETS: Record<EmotionPresetName, { label: string; values: Partial<AvatarParams> }> = {
  neutral: {
    label: '通常 (neutral)',
    values: { ...NEUTRAL_PARAMS },
  },
  soft_smile: {
    // Reference Panel D: radiant slight-teeth bright smile + rosy cheeks + lively head tilt
    label: '明るい微笑み (soft_smile)',
    values: {
      head_yaw: 0.14,
      head_roll: -0.22,
      head_pitch: 0.08,
      eye_open_l: 0.96,
      eye_open_r: 0.96,
      eye_smile: 0.50,
      brow_l_y: 0.28,
      brow_r_y: 0.28,
      mouth_open: 0.24,
      mouth_form: 0.72,
      mouth_o: 0,
      cheek_blush: 0.34,
    },
  },
  smile: {
    // Reference Panel B: lush hand-drawn smiling lashes + radiant white-teeth full grin + balanced brow height
    label: '本気の笑顔 (smile)',
    values: {
      head_yaw: -0.08,
      head_roll: -0.26,
      head_pitch: 0.06,
      eye_open_l: 0.04,
      eye_open_r: 0.04,
      eye_smile: 1.0,
      brow_l_y: 0.32,
      brow_r_y: 0.32,
      brow_l_angle: 0.18,
      brow_r_angle: 0.18,
      mouth_open: 0.66,
      mouth_form: 0.96,
      mouth_o: 0,
      cheek_blush: 0.46,
    },
  },
  shy: {
    // Expressive flustered duck & tilt + big averted gaze + deep rosy blush
    label: '照れ (shy)',
    values: {
      head_yaw: 0.38,
      head_pitch: -0.30,
      head_roll: 0.38,
      eye_look_x: -0.62,
      eye_look_y: -0.34,
      eye_open_l: 0.96,
      eye_open_r: 0.96,
      eye_smile: 0.16,
      brow_l_y: 0.32,
      brow_r_y: 0.32,
      brow_l_angle: -0.64,
      brow_r_angle: -0.64,
      mouth_open: 0,
      mouth_form: 0.26,
      mouth_o: 0,
      cheek_blush: 0.68,
    },
  },
  tease: {
    // Reference Panel C: confident poised half-lidded side gaze (open 0.86) + balanced playful brow & tilt
    label: '流し目・余裕 (tease)',
    values: {
      head_yaw: -0.34,
      head_pitch: -0.06,
      head_roll: -0.22,
      eye_look_x: 0.44,
      eye_look_y: -0.02,
      eye_open_l: 0.86,
      eye_open_r: 0.86,
      eye_smile: 0.08,
      brow_l_y: 0.26,
      brow_r_y: -0.10,
      brow_l_angle: 0.20,
      brow_r_angle: 0.22,
      mouth_open: 0,
      mouth_form: 0.74,
      mouth_o: 0,
      cheek_blush: 0.22,
    },
  },
  troubled: {
    // Dramatic sympathetic worried tilt + steep knit brows + downturned lip
    label: '考え込み・困り (troubled)',
    values: {
      head_yaw: 0.26,
      head_pitch: -0.36,
      head_roll: 0.34,
      eye_look_x: 0.24,
      eye_look_y: -0.44,
      eye_open_l: 0.84,
      eye_open_r: 0.84,
      eye_smile: 0,
      brow_l_y: -0.26,
      brow_r_y: -0.26,
      brow_l_angle: -0.88,
      brow_r_angle: -0.88,
      mouth_open: 0,
      mouth_form: -0.78,
      mouth_o: 0,
      cheek_blush: 0.12,
    },
  },
  surprise: {
    // Big startled pop-up + wide sparkling eyes + high arched brows + crisp open O-mouth
    label: '驚き (surprise)',
    values: {
      head_yaw: -0.06,
      head_pitch: 0.24,
      head_roll: -0.14,
      eye_look_x: 0,
      eye_look_y: 0.04,
      eye_open_l: 1.16,
      eye_open_r: 1.16,
      eye_smile: 0,
      brow_l_y: 0.86,
      brow_r_y: 0.86,
      brow_l_angle: -0.10,
      brow_r_angle: -0.10,
      mouth_open: 0.68,
      mouth_form: -0.15,
      mouth_o: 0.95,
      cheek_blush: 0.16,
    },
  },
  allure: {
    // Reference Panel C sultry poised half-lidded gaze (open 0.84) + calm lower brow + warm blush
    label: '伏し目・色気 (allure)',
    values: {
      head_yaw: -0.18,
      head_pitch: -0.14,
      head_roll: -0.22,
      eye_look_x: 0.12,
      eye_look_y: -0.02,
      eye_open_l: 0.84,
      eye_open_r: 0.84,
      eye_smile: 0.04,
      brow_l_y: -0.26,
      brow_r_y: -0.26,
      brow_l_angle: -0.18,
      brow_r_angle: -0.18,
      mouth_open: 0,
      mouth_form: 0.34,
      mouth_o: 0,
      cheek_blush: 0.32,
    },
  },
};

export const PRESET_LIST = Object.keys(EMOTION_PRESETS) as EmotionPresetName[];

// Extended acting poses aligned with ravora ray_acting.py for expressive testing & v3 verification.
export const ACTING_POSES: Record<
  ActingPoseName,
  { label: string; preset: EmotionPresetName; transitionMs: number; values: Partial<AvatarParams> }
> = {
  angry: {
    label: '怒り (angry)',
    preset: 'neutral',
    transitionMs: 320,
    values: {
      head_yaw: -0.05,
      head_pitch: -0.08,
      head_roll: -0.04,
      eye_look_x: 0,
      eye_look_y: 0.04,
      eye_open_l: 0.72,
      eye_open_r: 0.72,
      eye_smile: 0,
      brow_l_y: -0.45,
      brow_r_y: -0.45,
      brow_l_angle: 0.88,
      brow_r_angle: 0.88,
      mouth_open: 0,
      mouth_form: -0.65,
      mouth_o: 0,
      cheek_blush: 0.12,
    },
  },
  quiet_anger: {
    label: '静かな怒り (quiet_anger)',
    preset: 'neutral',
    transitionMs: 560,
    values: {
      head_yaw: 0,
      head_pitch: -0.06,
      head_roll: 0,
      eye_look_x: 0,
      eye_look_y: 0,
      eye_open_l: 0.78,
      eye_open_r: 0.78,
      eye_smile: 0,
      brow_l_y: -0.36,
      brow_r_y: -0.36,
      brow_l_angle: 0.4,
      brow_r_angle: 0.4,
      mouth_open: 0,
      mouth_form: -0.45,
      mouth_o: 0,
      cheek_blush: 0,
    },
  },
  disappointed: {
    label: '落胆 (disappointed)',
    preset: 'troubled',
    transitionMs: 520,
    values: {
      head_yaw: 0.12,
      head_pitch: -0.34,
      head_roll: 0.14,
      eye_look_x: 0.06,
      eye_look_y: -0.44,
      eye_open_l: 0.74,
      eye_open_r: 0.74,
      eye_smile: 0,
      brow_l_y: -0.28,
      brow_r_y: -0.28,
      brow_l_angle: -0.48,
      brow_r_angle: -0.48,
      mouth_open: 0,
      mouth_form: -0.52,
      mouth_o: 0,
      cheek_blush: 0.00,
    },
  },
  weary: {
    label: '呆れ (weary)',
    preset: 'neutral',
    transitionMs: 440,
    values: {
      head_yaw: 0.28,
      head_pitch: -0.18,
      head_roll: 0.22,
      eye_look_x: 0.30,
      eye_look_y: -0.04,
      eye_open_l: 0.78,
      eye_open_r: 0.78,
      eye_smile: 0,
      brow_l_y: -0.12,
      brow_r_y: -0.12,
      brow_l_angle: -0.22,
      brow_r_angle: -0.22,
      mouth_open: 0,
      mouth_form: -0.25,
      mouth_o: 0,
      cheek_blush: 0,
    },
  },
  listening: {
    label: '聞き取り (listening)',
    preset: 'soft_smile',
    transitionMs: 480,
    values: {
      head_yaw: 0.08,
      head_pitch: -0.04,
      head_roll: 0.14,
      eye_look_x: 0,
      eye_look_y: 0.02,
      eye_open_l: 1.0,
      eye_open_r: 1.0,
      eye_smile: 0.18,
      brow_l_y: 0.14,
      brow_r_y: 0.14,
      brow_l_angle: 0,
      brow_r_angle: 0,
      mouth_open: 0,
      mouth_form: 0.28,
      mouth_o: 0,
      cheek_blush: 0.08,
    },
  },
};

export const ACTING_POSE_LIST = Object.keys(ACTING_POSES) as ActingPoseName[];

export function clampParam(key: ParamKey, val: number): number {
  const b = PARAM_BOUNDS[key];
  return Math.min(b.max, Math.max(b.min, Number.isFinite(val) ? val : NEUTRAL_PARAMS[key]));
}

export function blendEmotion(preset: EmotionPresetName, intensity: number): AvatarParams {
  const k = Math.min(1, Math.max(0, intensity));
  const spec = EMOTION_PRESETS[preset]?.values ?? NEUTRAL_PARAMS;
  const out = { ...NEUTRAL_PARAMS };
  (Object.keys(NEUTRAL_PARAMS) as ParamKey[]).forEach((key) => {
    const base = NEUTRAL_PARAMS[key];
    const target = spec[key] ?? base;
    out[key] = clampParam(key, base + (target - base) * k);
  });
  return out;
}
