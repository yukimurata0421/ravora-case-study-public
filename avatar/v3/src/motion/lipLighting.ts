export interface HeadLocalLighting {
  lightLocal: [number, number, number];
  viewLocal: [number, number, number];
  fillLocal: [number, number, number];
  halfLocal: [number, number, number];
}

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function normalize3(x: number, y: number, z: number): [number, number, number] {
  const len = Math.hypot(x, y, z);
  if (len < 1e-8 || !Number.isFinite(len)) return [0, 0, 1];
  return [x / len, y / len, z / len];
}

/**
 * Transform a world-space unit vector (+X right, +Y up, +Z toward viewer) into head-local space
 * via R_head(yaw, pitch, headRollRad)^T = R_yaw^T * R_pitch^T * R_roll^T.
 *
 * Conventions matching RayAvatarRig:
 *  - +yaw: turns head toward viewer-right (+X)
 *  - +pitch: tilts head upward (+Y)
 *  - +headRollRad: clockwise screen tilt (frontHeadGroup.rotation = +headRollRad)
 */
function worldToHeadLocal(
  wx: number,
  wy: number,
  wz: number,
  yawRad: number,
  pitchRad: number,
  rollRad: number,
): [number, number, number] {
  // 1) Undo screen CW roll (+rollRad): local +X = (cos r, -sin r, 0), local +Y = (sin r, cos r, 0)
  const cr = Math.cos(rollRad);
  const sr = Math.sin(rollRad);
  const x0 = wx * cr - wy * sr;
  const y0 = wx * sr + wy * cr;
  const z0 = wz;

  // 2) Undo pitch (+pitchRad tilts head +Z toward +Y)
  const cp = Math.cos(pitchRad);
  const sp = Math.sin(pitchRad);
  const x1 = x0;
  const y1 = y0 * cp - z0 * sp;
  const z1 = y0 * sp + z0 * cp;

  // 3) Undo yaw (+yawRad turns head +Z toward +X)
  const cy = Math.cos(yawRad);
  const sy = Math.sin(yawRad);
  const x2 = x1 * cy - z1 * sy;
  const y2 = y1;
  const z2 = x1 * sy + z1 * cy;

  return normalize3(x2, y2, z2);
}

/**
 * Compute world-to-head-local lighting vectors for dynamic glossy lip shading.
 * Pure TypeScript (no PixiJS / DOM dependencies) so it can be unit-tested in Node.
 */
export function computeHeadLocalLighting(
  yaw: number,
  pitch: number,
  headRollRad: number,
  azimuthDeg: number,
  elevationDeg: number,
): HeadLocalLighting {
  const safeYaw = Number.isFinite(yaw) ? clamp(yaw, -1, 1) : 0;
  const safePitch = Number.isFinite(pitch) ? clamp(pitch, -1, 1) : 0;
  const safeRoll = Number.isFinite(headRollRad) ? clamp(headRollRad, -1.2, 1.2) : 0;
  const az = ((Number.isFinite(azimuthDeg) ? azimuthDeg : 20) * Math.PI) / 180;
  const el = ((Number.isFinite(elevationDeg) ? elevationDeg : 24) * Math.PI) / 180;

  const yawRad = safeYaw * 0.52;
  const pitchRad = safePitch * 0.42;

  const cosEl = Math.cos(el);
  const lwx = cosEl * Math.sin(az);
  const lwy = Math.sin(el);
  const lwz = cosEl * Math.cos(az);

  // Soft upper-left ambient fill light
  const [fwx, fwy, fwz] = normalize3(-0.36, 0.28, 0.89);

  const lightLocal = worldToHeadLocal(lwx, lwy, lwz, yawRad, pitchRad, safeRoll);
  const viewLocal = worldToHeadLocal(0, 0, 1, yawRad, pitchRad, safeRoll);
  const fillLocal = worldToHeadLocal(fwx, fwy, fwz, yawRad, pitchRad, safeRoll);
  const halfLocal = normalize3(
    lightLocal[0] + viewLocal[0],
    lightLocal[1] + viewLocal[1],
    lightLocal[2] + viewLocal[2],
  );

  return { lightLocal, viewLocal, fillLocal, halfLocal };
}
