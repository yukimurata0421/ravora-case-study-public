import { ColorMatrixFilter } from 'pixi.js';

export type SceneLightPresetName = 'cozy_night' | 'warm_lamp' | 'city_night' | 'neutral';

export interface SceneLightingParams {
  enabled: boolean;
  preset: SceneLightPresetName;
  roomWarmth: number;    // 0..1 warm indoor fairy lights & desk lamp intensity
  nightCool: number;     // 0..1 cool blue night-sky light from the window
  avatarBlend: number;   // 0..1 how strongly RAY's color grades into the room lighting
  sceneExposure: number; // 0.75..1.25 overall broadcast exposure
}

export interface ComputedSceneLighting {
  colorTempK: number;
  avatarGainRgb: [number, number, number];
  avatarLiftRgb: [number, number, number];
  avatarSaturation: number;
  avatarContrast: number;
  avatarCssFilter: string;
  bgCssFilter: string;
  fgCssFilter: string;
  bgColorCssFilter: string;
  fgColorCssFilter: string;
  fairyGlowAlpha: number;
  warmWashAlpha: number;
  coolWindowAlpha: number;
  recommendedAzimuthDeg: number;
  recommendedElevationDeg: number;
}

export const SCENE_LIGHT_PRESETS: Record<
  SceneLightPresetName,
  { label: string; roomWarmth: number; nightCool: number; avatarBlend: number; sceneExposure: number }
> = {
  cozy_night: {
    label: 'Cozy Night (標準・DEMO色基準)',
    roomWarmth: 0.56,
    nightCool: 0.30,
    // Keep RAY's skin/eye/hair color tone 100% faithful to the crisp DEMO (?bg=gray) baseline (zero sepia cast!)
    avatarBlend: 0.0,
    sceneExposure: 1.0,
  },
  warm_lamp: {
    label: 'Warm Lamp (暖色強め)',
    roomWarmth: 0.86,
    nightCool: 0.16,
    avatarBlend: 0.80,
    sceneExposure: 0.96,
  },
  city_night: {
    label: 'City Night (夜景クール)',
    roomWarmth: 0.28,
    nightCool: 0.72,
    avatarBlend: 0.68,
    sceneExposure: 0.98,
  },
  neutral: {
    label: 'Neutral (補正なし)',
    roomWarmth: 0.0,
    nightCool: 0.0,
    avatarBlend: 0.0,
    sceneExposure: 1.0,
  },
};

export const DEFAULT_SCENE_LIGHTING: SceneLightingParams = {
  enabled: true,
  preset: 'cozy_night',
  ...SCENE_LIGHT_PRESETS.cozy_night,
};

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

/**
 * Compute physically-inspired broadcast room lighting & matching color-harmony
 * grading for RAY so she sits naturally inside Ray's Desk instead of looking pasted on.
 */
export function computeSceneLighting(params: SceneLightingParams): ComputedSceneLighting {
  if (!params.enabled) {
    return {
      colorTempK: 6500,
      avatarGainRgb: [1, 1, 1],
      avatarLiftRgb: [0, 0, 0],
      avatarSaturation: 1.0,
      avatarContrast: 1.0,
      avatarCssFilter: 'none',
      bgCssFilter: 'none',
      fgCssFilter: 'none',
      bgColorCssFilter: '',
      fgColorCssFilter: '',
      fairyGlowAlpha: 0,
      warmWashAlpha: 0,
      coolWindowAlpha: 0,
      recommendedAzimuthDeg: -48,
      recommendedElevationDeg: 26,
    };
  }

  const w = clamp(params.roomWarmth, 0, 1);
  const c = clamp(params.nightCool, 0, 1);
  const b = clamp(params.avatarBlend, 0, 1);
  const exp = clamp(params.sceneExposure, 0.75, 1.25);

  // Effective room color temperature (K): warm indoor lamp (~3100K) vs cool night window (~7800K)
  const colorTempK = Math.round(clamp(5600 - w * 2350 + c * 1900, 2900, 8200));

  // RAY RGB gain: gently shifts RAY's white balance toward the warm indoor lamps & cool window fill
  // Kept strictly restrained so fair skin & vivid blue eyes stay clean and luminous!
  const warmR = 1.0 + w * 0.048 - c * 0.032;
  const warmG = 1.0 + w * 0.008 - c * 0.004;
  const warmB = 1.0 - w * 0.058 + c * 0.052;

  const gainR = (1.0 + (warmR - 1.0) * b) * (0.94 + 0.06 * exp) * (1.0 - (1.0 - exp) * 0.45);
  const gainG = (1.0 + (warmG - 1.0) * b) * (0.94 + 0.06 * exp) * (1.0 - (1.0 - exp) * 0.45);
  const gainB = (1.0 + (warmB - 1.0) * b) * (0.94 + 0.06 * exp) * (1.0 - (1.0 - exp) * 0.45);

  // Subtle dark-shadow ambient lift (indoor warm bounce + night window cool shadow tint)
  const liftR = (w * 0.014 - c * 0.004) * b;
  const liftG = (w * 0.005 + c * 0.003) * b;
  const liftB = (-w * 0.004 + c * 0.015) * b;

  // Gentle contrast & saturation harmony with the cozy night room
  const avatarContrast = 1.0 + (w * 0.035 + c * 0.025) * b;
  const avatarSaturation = 1.0 + (w * 0.03 - c * 0.02) * b;

  // Native GPU compositor CSS filter for RAY canvas (ZERO offscreen RenderTarget downsampling!)
  const avBright = clamp(1.0 + (exp - 1.0) * 0.55 - w * 0.015 * b - c * 0.01 * b, 0.80, 1.20);
  const avSepia = clamp(w * 0.11 * b * (1 - c * 0.55), 0, 0.14);
  const avHue = ((c - w) * 5.0 * b);
  const avatarCssFilter =
    b > 0.005 || Math.abs(exp - 1.0) > 0.005
      ? `brightness(${avBright.toFixed(3)}) contrast(${avatarContrast.toFixed(3)}) saturate(${avatarSaturation.toFixed(3)}) sepia(${avSepia.toFixed(3)}) hue-rotate(${avHue.toFixed(1)}deg)`
      : 'none';

  // Background & foreground desk CSS filters synchronized to the exact same lighting parameters
  const bgBright = clamp(exp * (0.94 + w * 0.08 - c * 0.04), 0.72, 1.25);
  const bgSat = clamp(0.96 + w * 0.10 + c * 0.06, 0.80, 1.25);
  const bgContrast = clamp(1.0 + w * 0.03 + c * 0.04, 0.90, 1.15);
  const bgSepia = clamp(w * 0.08 * (1 - c * 0.5), 0, 0.12);
  const bgHue = Math.round((c - w) * 4.5);

  const bgColorCssFilter = `brightness(${bgBright.toFixed(3)}) contrast(${bgContrast.toFixed(3)}) saturate(${bgSat.toFixed(3)}) sepia(${bgSepia.toFixed(3)}) hue-rotate(${bgHue}deg)`;
  const fgColorCssFilter = `brightness(${(bgBright * 0.99).toFixed(3)}) contrast(${bgContrast.toFixed(3)}) saturate(${bgSat.toFixed(3)}) sepia(${(bgSepia * 0.85).toFixed(3)})`;
  const bgCssFilter = `blur(1.5px) ${bgColorCssFilter}`;
  const fgCssFilter = `blur(1.0px) ${fgColorCssFilter}`;

  // Recommended 3-point Rembrandt key-light angles (sculptural angled key + cool opposite city rim)
  const recommendedAzimuthDeg = Math.round(clamp(-46 - w * 8 + c * 6, -58, -32));
  const recommendedElevationDeg = Math.round(clamp(22 + w * 8 - c * 3, 14, 38));

  return {
    colorTempK,
    avatarGainRgb: [gainR, gainG, gainB],
    avatarLiftRgb: [liftR, liftG, liftB],
    avatarSaturation,
    avatarContrast,
    avatarCssFilter,
    bgCssFilter,
    fgCssFilter,
    bgColorCssFilter,
    fgColorCssFilter,
    fairyGlowAlpha: clamp(0.18 + w * 0.42, 0, 0.65),
    warmWashAlpha: clamp(w * 0.16, 0, 0.22),
    coolWindowAlpha: clamp(c * 0.22, 0, 0.28),
    recommendedAzimuthDeg,
    recommendedElevationDeg,
  };
}

/**
 * Apply computed RAY color-harmony parameters onto a PixiJS ColorMatrixFilter
 * without allocating a new filter per frame.
 */
export function applyAvatarColorMatrix(filter: ColorMatrixFilter, lit: ComputedSceneLighting): void {
  const [gr, gg, gb] = lit.avatarGainRgb;
  const [lr, lg, lb] = lit.avatarLiftRgb;
  const c = lit.avatarContrast;
  const s = lit.avatarSaturation;

  // Contrast offset around mid-gray (0.5)
  const co = 0.5 * (1 - c);

  // Saturation matrix coefficients (Rec.709 luma)
  const sr = (1 - s) * 0.2126;
  const sg = (1 - s) * 0.7152;
  const sb = (1 - s) * 0.0722;

  const r0 = (sr + s) * c * gr;
  const r1 = sg * c * gr;
  const r2 = sb * c * gr;
  const r4 = (co + lr) * gr;

  const g0 = sr * c * gg;
  const g1 = (sg + s) * c * gg;
  const g2 = sb * c * gg;
  const g4 = (co + lg) * gg;

  const b0 = sr * c * gb;
  const b1 = sg * c * gb;
  const b2 = (sb + s) * c * gb;
  const b4 = (co + lb) * gb;

  filter.matrix = [
    r0, r1, r2, 0, r4,
    g0, g1, g2, 0, g4,
    b0, b1, b2, 0, b4,
    0,  0,  0,  1, 0,
  ];
}
