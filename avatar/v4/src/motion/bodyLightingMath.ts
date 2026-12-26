export interface TorsoLocalLighting {
  lightLocal: [number, number, number];
  viewLocal: [number, number, number];
  fillLocal: [number, number, number];
  halfLocal: [number, number, number];
  neutralLight: [number, number, number];
}

export interface LightingAuditInput {
  enabled: boolean;
  strength: number;
  skinSpec: number;
  fabricSpec: number;
  rimStrength: number;
  skinHarmony: number;
  neckShadowAlpha: number;
  lipAzimuthDeg: number;
  lipElevationDeg: number;
  bodyAzimuthDeg: number;
  bodyElevationDeg: number;
  bodyShaderCount: number;
  lipShaderCount: number;
}

export interface LightingAuditResult {
  overallScore: number;
  lightCoherenceScore: number;
  fresnelBalanceScore: number;
  skinHarmonyScore: number;
  deltaE: {
    neck: number;
    collarbone: number;
    shoulder: number;
    armR: number;
  };
  skinVerdict: '適正' | '首・腕やや暗め' | '補正強め';
  reflectionVerdict: '自然' | '反射強め(プラ感)' | '反射弱め' | 'OFF';
  bodyShaderCount: number;
  lipShaderCount: number;
}

// Measured baseline RGBs from ray_avatar_v3 asset audit (0..255)
const BASE_RGB = {
  face: [252.1, 235.2, 222.0] as const,
  upperNeckRaw: [215.0, 172.0, 163.5] as const,
  collarboneRaw: [244.2, 221.7, 208.4] as const,
  shoulderRaw: [247.2, 224.6, 211.5] as const,
  armRRaw: [203.4, 165.2, 161.2] as const,
};

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = clamp((x - edge0) / Math.max(1e-6, edge1 - edge0), 0, 1);
  return t * t * (3 - 2 * t);
}

function normalize3(x: number, y: number, z: number): [number, number, number] {
  const len = Math.hypot(x, y, z);
  if (len < 1e-8 || !Number.isFinite(len)) return [0, 0, 1];
  return [x / len, y / len, z / len];
}

function azElToVec(azimuthDeg: number, elevationDeg: number): [number, number, number] {
  const az = ((Number.isFinite(azimuthDeg) ? azimuthDeg : 20) * Math.PI) / 180;
  const el = ((Number.isFinite(elevationDeg) ? elevationDeg : 24) * Math.PI) / 180;
  const cosEl = Math.cos(el);
  return normalize3(cosEl * Math.sin(az), Math.sin(el), cosEl * Math.cos(az));
}

function worldToTorsoLocal(
  wx: number,
  wy: number,
  wz: number,
  yawRad: number,
  pitchRad: number,
  rollRad: number,
): [number, number, number] {
  const cr = Math.cos(rollRad);
  const sr = Math.sin(rollRad);
  const x0 = wx * cr - wy * sr;
  const y0 = wx * sr + wy * cr;
  const z0 = wz;

  const cp = Math.cos(pitchRad);
  const sp = Math.sin(pitchRad);
  const x1 = x0;
  const y1 = y0 * cp - z0 * sp;
  const z1 = y0 * sp + z0 * cp;

  const cy = Math.cos(yawRad);
  const sy = Math.sin(yawRad);
  const x2 = x1 * cy - z1 * sy;
  const y2 = y1;
  const z2 = x1 * sy + z1 * cy;

  return normalize3(x2, y2, z2);
}

/**
 * Compute world-to-torso-local lighting vectors sharing the exact same world key/fill light
 * as computeHeadLocalLighting() in lipLighting.ts.
 */
export function computeTorsoLocalLighting(
  bodyYaw: number,
  bodyPitch: number,
  bodyRollRad: number,
  azimuthDeg: number,
  elevationDeg: number,
): TorsoLocalLighting {
  const safeYaw = Number.isFinite(bodyYaw) ? clamp(bodyYaw, -1, 1) : 0;
  const safePitch = Number.isFinite(bodyPitch) ? clamp(bodyPitch, -1, 1) : 0;
  const safeRoll = Number.isFinite(bodyRollRad) ? clamp(bodyRollRad, -0.5, 0.5) : 0;

  const yawRad = safeYaw * 0.34;
  const pitchRad = safePitch * 0.24;

  const [lwx, lwy, lwz] = azElToVec(azimuthDeg, elevationDeg);
  const [fwx, fwy, fwz] = normalize3(-0.36, 0.28, 0.89);

  const lightLocal = worldToTorsoLocal(lwx, lwy, lwz, yawRad, pitchRad, safeRoll);
  const viewLocal = worldToTorsoLocal(0, 0, 1, yawRad, pitchRad, safeRoll);
  const fillLocal = worldToTorsoLocal(fwx, fwy, fwz, yawRad, pitchRad, safeRoll);
  const halfLocal = normalize3(
    lightLocal[0] + viewLocal[0],
    lightLocal[1] + viewLocal[1],
    lightLocal[2] + viewLocal[2],
  );
  // Neutral reference key light direction (azimuth 20°, elevation 24°) for subtle delta diffuse shading
  const neutralLight = azElToVec(20.0, 24.0);

  return { lightLocal, viewLocal, fillLocal, halfLocal, neutralLight };
}

/**
 * Approximate perceptual color difference (scaled weighted Euclidean RGB ≈ Lab ΔE)
 * between two 0..255 skin RGB triplets.
 */
function skinDeltaE(a: readonly [number, number, number], b: readonly [number, number, number]): number {
  const rMean = 0.5 * (a[0] + b[0]);
  const dr = a[0] - b[0];
  const dg = a[1] - b[1];
  const db = a[2] - b[2];
  const dist = Math.sqrt((2 + rMean / 256) * dr * dr + 4 * dg * dg + (2 + (255 - rMean) / 256) * db * db);
  // Map ~0..765 redmean range down to Lab-like ΔE scale (~0..40 for skin tones)
  return dist / 7.8;
}

function applySkinHarmonyModel(
  raw: readonly [number, number, number],
  harmony: number,
  extraShadowAlpha = 0,
): [number, number, number] {
  let r = raw[0] / 255;
  let g = raw[1] / 255;
  let b = raw[2] / 255;

  // Residual dynamic multiply chin-shadow darkening on upper neck
  if (extraShadowAlpha > 0) {
    const k = clamp(extraShadowAlpha, 0, 0.5);
    r *= 1 - k * (1 - 54 / 255);
    g *= 1 - k * (1 - 28 / 255);
    b *= 1 - k * (1 - 46 / 255);
  }

  // Exact match to bodyLighting.ts skin harmonization term (avoid reversed GLSL smoothstep!)
  const lum = 0.299 * r + 0.587 * g + 0.114 * b;
  const shadowW = 1.0 - smoothstep(0.62, 0.91, lum);
  const h = Math.max(0, harmony);
  r = clamp(r + 0.022 * shadowW * h, 0, 1);
  g = clamp(g + 0.056 * shadowW * h, 0, 1);
  b = clamp(b + 0.052 * shadowW * h, 0, 1);

  return [r * 255, g * 255, b * 255];
}

export function evaluateLightingNaturalness(input: LightingAuditInput): LightingAuditResult {
  const safeHarmony = input.enabled && Number.isFinite(input.skinHarmony) ? Math.max(0, input.skinHarmony) : 0;
  const safeStrength = input.enabled && Number.isFinite(input.strength) ? Math.max(0, input.strength) : 0;
  const safeSkinSpec = input.enabled && Number.isFinite(input.skinSpec) ? Math.max(0, input.skinSpec) : 0;
  const safeFabSpec = input.enabled && Number.isFinite(input.fabricSpec) ? Math.max(0, input.fabricSpec) : 0;
  const safeRim = input.enabled && Number.isFinite(input.rimStrength) ? Math.max(0, input.rimStrength) : 0;
  const safeNeckShadow = Number.isFinite(input.neckShadowAlpha) ? clamp(input.neckShadowAlpha, 0, 1) : 0;

  // 1) Light coherence between lip shader & body shader
  const lLip = azElToVec(input.lipAzimuthDeg, input.lipElevationDeg);
  const lBody = azElToVec(input.bodyAzimuthDeg, input.bodyElevationDeg);
  const alignDot = clamp(lLip[0] * lBody[0] + lLip[1] * lBody[1] + lLip[2] * lBody[2], -1, 1);
  const lightCoherenceScore = Math.round(clamp(((alignDot + 1) * 0.5) ** 2 * 100, 0, 100));

  // 2) Fresnel & specular energy balance (natural anime ceiling, penalizes OFF or plastic over-spec)
  let fresnelScore = 100;
  let reflectionVerdict: LightingAuditResult['reflectionVerdict'] = '自然';
  if (!input.enabled || safeStrength < 0.05) {
    fresnelScore = 45;
    reflectionVerdict = 'OFF';
  } else {
    const effSkin = safeSkinSpec * safeStrength;
    const effFab = safeFabSpec * safeStrength;
    const effRim = safeRim * safeStrength;
    if (effSkin > 0.24 || effFab > 0.24 || effRim > 0.28 || safeStrength > 1.35) {
      const over =
        Math.max(0, effSkin - 0.22) * 180 +
        Math.max(0, effFab - 0.22) * 160 +
        Math.max(0, effRim - 0.24) * 140 +
        Math.max(0, safeStrength - 1.25) * 60;
      fresnelScore = Math.round(clamp(96 - over, 25, 86));
      reflectionVerdict = '反射強め(プラ感)';
    } else if (safeStrength < 0.55 || (effSkin < 0.08 && effFab < 0.08)) {
      const under = Math.max(0, 0.7 - safeStrength) * 70 + Math.max(0, 0.1 - effSkin) * 200;
      fresnelScore = Math.round(clamp(92 - under, 35, 82));
      reflectionVerdict = '反射弱め';
    } else {
      // Gentle peak around strength=1.0, skinSpec=0.15, fabricSpec=0.15, rim=0.18
      const dev =
        Math.abs(safeStrength - 1.0) * 12 +
        Math.abs(effSkin - 0.15) * 60 +
        Math.abs(effFab - 0.15) * 55 +
        Math.abs(effRim - 0.18) * 45;
      fresnelScore = Math.round(clamp(98 - dev, 80, 99));
      reflectionVerdict = '自然';
    }
  }

  // 3) Skin-tone harmonization across neck, collarbone, shoulder, arm_R relative to face
  const neckRgb = applySkinHarmonyModel(BASE_RGB.upperNeckRaw, safeHarmony, safeNeckShadow);
  const collarRgb = applySkinHarmonyModel(BASE_RGB.collarboneRaw, safeHarmony, 0);
  const shoulderRgb = applySkinHarmonyModel(BASE_RGB.shoulderRaw, safeHarmony, 0);
  const armRRgb = applySkinHarmonyModel(BASE_RGB.armRRaw, safeHarmony, 0);

  const dNeck = skinDeltaE(neckRgb, BASE_RGB.face);
  const dCollar = skinDeltaE(collarRgb, BASE_RGB.face);
  const dShoulder = skinDeltaE(shoulderRgb, BASE_RGB.face);
  const dArmR = skinDeltaE(armRRgb, BASE_RGB.face);

  // Target artistic cast-shadow range calibrated to master.png anime lighting:
  // upper neck keeps its warm chin shadow (ΔE ≈ 12..22.5), collarbone/shoulder stay close (ΔE ≈ 1..6),
  // bare lower arm (arm_R) rests softly shaded (ΔE ≈ 10..21).
  const neckPen = Math.max(0, dNeck - 22.8) * 2.2 + Math.max(0, 10.0 - dNeck) * 2.0;
  const collarPen = Math.max(0, dCollar - 6.0) * 2.4;
  const shoulderPen = Math.max(0, dShoulder - 6.0) * 2.4;
  const armPen = Math.max(0, dArmR - 21.5) * 1.8;
  const overLiftPen = Math.max(0, safeHarmony - 1.1) * 45;
  const skinHarmonyScore = Math.round(clamp(98 - neckPen - collarPen - shoulderPen - armPen - overLiftPen, 25, 99));

  let skinVerdict: LightingAuditResult['skinVerdict'] = '適正';
  if (safeHarmony > 1.18) {
    skinVerdict = '補正強め';
  } else if (dNeck > 23.5 || dArmR > 22.0 || safeNeckShadow > 0.24) {
    skinVerdict = '首・腕やや暗め';
  }

  const overallScore = Math.round(
    clamp(0.35 * lightCoherenceScore + 0.35 * fresnelScore + 0.30 * skinHarmonyScore, 0, 100),
  );

  return {
    overallScore,
    lightCoherenceScore,
    fresnelBalanceScore: fresnelScore,
    skinHarmonyScore,
    deltaE: {
      neck: Math.round(dNeck * 10) / 10,
      collarbone: Math.round(dCollar * 10) / 10,
      shoulder: Math.round(dShoulder * 10) / 10,
      armR: Math.round(dArmR * 10) / 10,
    },
    skinVerdict,
    reflectionVerdict,
    bodyShaderCount: input.bodyShaderCount,
    lipShaderCount: input.lipShaderCount,
  };
}
