function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(e0: number, e1: number, x: number): number {
  const d = e1 - e0;
  if (Math.abs(d) < 1e-6) return x >= e1 ? 1 : 0;
  const t = clamp((x - e0) / d, 0, 1);
  return t * t * (3 - 2 * t);
}

export interface SpringChain2Params {
  rootOmega: number;
  rootDamping: number;
  tipOmega: number;
  tipDamping: number;
  maxAbs: number;
}

/**
 * Asymmetric L/R side-hair spring tuning so the viewer-left strand (hair_side_R)
 * trails the viewer-right strand (hair_side_L) by ~0.10-0.12s across 25/30/60fps
 * with distinct root/tip damping and supple return, purely time-continuous (FPS-independent).
 */
export const SIDE_HAIR_L_SPRING: SpringChain2Params = {
  rootOmega: 6.6,
  rootDamping: 0.58,
  tipOmega: 4.3,
  tipDamping: 0.50,
  maxAbs: 1.55,
};

export const SIDE_HAIR_R_SPRING: SpringChain2Params = {
  rootOmega: 6.4,
  rootDamping: 0.59,
  tipOmega: 4.0,
  tipDamping: 0.46,
  maxAbs: 1.55,
};

export interface HairDriveInput {
  effBreath: number;
  breathLag: number;
  breathVel: number;
  bounceVel: number;
  blinkClose: number;
  hairScale: number;
}

export interface HairDriveTargets {
  sideL: number;
  sideR: number;
  frontL: number;
  frontC: number;
  frontR: number;
}

/**
 * Pure breath + speech-bounce + blink coupling for side locks and front bangs.
 * Strictly zero when static or microEnabled === false (no wind, no random noise, no frame-count logic).
 */
export function computeHairDriveTargets(input: HairDriveInput): HairDriveTargets {
  const s = Number.isFinite(input.hairScale) ? Math.max(0, input.hairScale) : 1.0;
  if (s === 0) {
    return { sideL: 0, sideR: 0, frontL: 0, frontC: 0, frontR: 0 };
  }
  const breathDiff = input.effBreath - input.breathLag;

  // Side locks: breath-coupled opening/closing + subtle speech bounce follow-through,
  // slightly more visible than before and balanced across L/R with a subtle phase offset.
  const sideL = (input.breathLag * 0.19 + input.breathVel * 0.10 - input.bounceVel * 0.045) * s;
  const sideR = (-input.breathLag * 0.23 - input.breathVel * 0.10 + input.bounceVel * 0.055) * s;

  // Front bangs: natural tip follow-through driven by breath, speech bounce, and blink rustle.
  const frontL =
    (input.breathLag * 0.13 + input.breathVel * 0.10 - input.bounceVel * 0.04 + input.blinkClose * 0.10) * s;
  const frontC =
    (input.breathLag * 0.11 -
      input.breathVel * 0.08 +
      breathDiff * 0.14 -
      input.bounceVel * 0.045 +
      input.blinkClose * 0.09) *
    s;
  const frontR =
    (-input.breathLag * 0.12 - input.breathVel * 0.09 + input.bounceVel * 0.04 + input.blinkClose * 0.09) * s;

  // Empirically calibrated output gains for normal-size / 390px visibility (at 1920px:
  // viewer-right sideL ~13-18px, viewer-left sideR ~18-25px, front bangs ~5-7px) while
  // keeping breath/speech/blink timing, L/R phase lag, hairScale, and strict zero at rest.
  return {
    sideL: sideL * 5.25,
    sideR: sideR * 3.55,
    frontL: frontL * 2.6,
    frontC: frontC * 3.25,
    frontR: frontR * 2.6,
  };
}

/**
 * Final-stage smooth gaze limiter active ONLY during chat_read.
 * Keeps both eyes moving together by ~4px with a clear reading impression while preventing
 * the inward-looking iris from slamming into the diagonal lower-inner sclera contour
 * (even when |eye_look_x| < 0.4 triggers internal auto-read offset).
 */
export function limitChatReadGaze(
  lookX: number,
  lookY: number,
  chatReadBlend: number,
): { lookX: number; lookY: number } {
  const b = clamp(chatReadBlend, 0, 1);
  if (b <= 1e-5) return { lookX, lookY };
  const limitedX = 0.41 * Math.tanh(lookX / 0.48);
  const limitedY = 0.24 * Math.tanh(lookY / 0.26);
  return {
    lookX: lookX + (limitedX - lookX) * b,
    lookY: lookY + (limitedY - lookY) * b,
  };
}

export interface ChatReadIrisCorrection {
  dy: number;
  scaleX: number;
  scaleY: number;
}

/**
 * Symmetric chat_read-only iris correction applied equally to both L and R eyes so left/right
 * iris size stays balanced while clearing the sloping lower-inner corner.
 * Applied identically to iris, caustic, and catchlight highlights.
 */
export function computeChatReadIrisCorrection(
  lookX: number,
  chatReadBlend: number,
  open: number,
): ChatReadIrisCorrection {
  const b = clamp(chatReadBlend, 0, 1);
  if (b <= 1e-5) return { dy: 0, scaleX: 1, scaleY: 1 };
  const mag = smoothstep(0.08, 0.36, Math.abs(lookX)) * b * smoothstep(0.50, 0.78, open);
  if (mag <= 1e-5) return { dy: 0, scaleX: 1, scaleY: 1 };
  const scale = 1.0 - mag * 0.035;
  return {
    dy: -mag * 1.1,
    scaleX: scale,
    scaleY: scale,
  };
}

/**
 * Localized lower-inner sclera & mask rounding active ONLY during chat_read on the inward-looking eye.
 * Applied identically to eye_sclera mesh vertices and maskG contour points so the iris stays strictly
 * clipped inside the sclera while the lower-inner diagonal corner curves cleanly around the iris.
 */
export function evalChatReadLowerInnerDrop(
  localX: number,
  localY: number,
  sclW: number,
  baseTopY: number,
  sideSign: 1 | -1,
  lookX: number,
  chatReadBlend: number,
  open: number,
): number {
  const b = clamp(chatReadBlend, 0, 1);
  if (b <= 1e-5) return 0;
  const inward = clamp(-lookX * sideSign, 0, 1) * b * smoothstep(0.55, 0.85, open);
  if (inward <= 1e-5) return 0;
  const u = clamp(localX / Math.max(12, sclW * 0.5), -1.25, 1.25);
  const s = u * sideSign; // -1 = inner corner (nose side), +1 = outer corner (ear side)
  const innerBand = smoothstep(0.10, -0.42, s) * smoothstep(-1.05, -0.52, s);
  const lowerBand = smoothstep(baseTopY * 0.52, baseTopY * 0.08, localY);
  return inward * 5.2 * innerBand * lowerBand;
}
