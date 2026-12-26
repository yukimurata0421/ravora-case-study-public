import { NEUTRAL_PARAMS } from '../presets';
import type { AvatarParams, ParamKey } from '../types';
import type { AudioActingDelta, BioNoiseOutput, MotionProfile } from './types';

const ALL_KEYS = Object.keys(NEUTRAL_PARAMS) as ParamKey[];

export interface ClampResult {
  params: AvatarParams;
  bio: BioNoiseOutput;
  audioDelta: AudioActingDelta;
  frameClamps: number;
  frameNanGuards: number;
  clampedKeys: string[];
}

/**
 * Layer 5 — Hard Clamp & NaN/Infinity Guard.
 * Protects illustration integrity against worst-case additive layer stacking
 * (e.g. smile peak + nod + inhale + energy brow spike) before secondary physics runs.
 */
export class HardClampGuard {
  totalClamps = 0;
  nanGuards = 0;

  reset(): void {
    this.totalClamps = 0;
    this.nanGuards = 0;
  }

  apply(
    rawParams: AvatarParams,
    rawBio: BioNoiseOutput,
    rawAudio: AudioActingDelta,
    profile: MotionProfile,
  ): ClampResult {
    const limits = profile.hard_limits;
    const clampedKeys: string[] = [];
    let frameClamps = 0;
    let frameNanGuards = 0;

    const sanitize = (key: string, v: number, fallback: number): number => {
      if (typeof v !== 'number' || !Number.isFinite(v)) {
        frameNanGuards++;
        this.nanGuards++;
        clampedKeys.push(`${key}:NaN`);
        return fallback;
      }
      return v;
    };

    const clampRange = (key: string, v: number, lo: number, hi: number): number => {
      if (v < lo) {
        frameClamps++;
        this.totalClamps++;
        clampedKeys.push(key);
        return lo;
      }
      if (v > hi) {
        frameClamps++;
        this.totalClamps++;
        clampedKeys.push(key);
        return hi;
      }
      return v;
    };

    // 1) Sanitize & clamp all 16 AvatarParams
    const params = { ...NEUTRAL_PARAMS };
    for (const k of ALL_KEYS) {
      const safe = sanitize(k, rawParams[k], NEUTRAL_PARAMS[k]);
      const [lo, hi] = limits[k];
      params[k] = clampRange(k, safe, lo, hi);
    }

    // 2) Sanitize BioNoiseOutput
    const bio: BioNoiseOutput = {
      ...rawBio,
      breath: clampRange('bio.breath', sanitize('bio.breath', rawBio.breath, 0), -1.0, 1.0),
      deepBreath: clampRange('bio.deepBreath', sanitize('bio.deepBreath', rawBio.deepBreath, 0), -1.0, 1.0),
      blinkFactor: clampRange('bio.blinkFactor', sanitize('bio.blinkFactor', rawBio.blinkFactor, 1), 0.0, 1.0),
      blinkClose: clampRange('bio.blinkClose', sanitize('bio.blinkClose', rawBio.blinkClose, 0), 0.0, 1.0),
      irisJelly: clampRange('bio.irisJelly', sanitize('bio.irisJelly', rawBio.irisJelly, 0), -1.0, 1.0),
      idleYaw: clampRange('bio.idleYaw', sanitize('bio.idleYaw', rawBio.idleYaw, 0), -0.35, 0.35),
      idlePitch: clampRange('bio.idlePitch', sanitize('bio.idlePitch', rawBio.idlePitch, 0), -0.30, 0.30),
      idleRoll: clampRange('bio.idleRoll', sanitize('bio.idleRoll', rawBio.idleRoll, 0), -0.30, 0.30),
      gazeFollowYaw: clampRange('bio.gazeFollowYaw', sanitize('bio.gazeFollowYaw', rawBio.gazeFollowYaw, 0), -0.40, 0.40),
      gazeFollowPitch: clampRange('bio.gazeFollowPitch', sanitize('bio.gazeFollowPitch', rawBio.gazeFollowPitch, 0), -0.30, 0.30),
      gazeFollowRoll: clampRange('bio.gazeFollowRoll', sanitize('bio.gazeFollowRoll', rawBio.gazeFollowRoll, 0), -0.25, 0.25),
      camZoomOffset: clampRange('bio.camZoomOffset', sanitize('bio.camZoomOffset', rawBio.camZoomOffset, 0), -0.018, 0.045),
      camDropY: clampRange('bio.camDropY', sanitize('bio.camDropY', rawBio.camDropY, 0), 0.0, 12.0),
      eyeVitality: clampRange('bio.eyeVitality', sanitize('bio.eyeVitality', rawBio.eyeVitality, 0), -1.0, 1.0),
      rimBoost: clampRange('bio.rimBoost', sanitize('bio.rimBoost', rawBio.rimBoost, 0), 0.0, 1.0),
      bodyLeanX: clampRange('bio.bodyLeanX', sanitize('bio.bodyLeanX', rawBio.bodyLeanX, 0), -1.2, 1.2),
      bodyBounceY: clampRange('bio.bodyBounceY', sanitize('bio.bodyBounceY', rawBio.bodyBounceY, 0), -1.5, 1.5),
      speechBrowAccent: clampRange('bio.speechBrowAccent', sanitize('bio.speechBrowAccent', rawBio.speechBrowAccent, 0), 0.0, 1.0),
      speechWidthMod: clampRange('bio.speechWidthMod', sanitize('bio.speechWidthMod', rawBio.speechWidthMod, 0), -0.25, 0.25),
      saccadeX: clampRange('bio.saccadeX', sanitize('bio.saccadeX', rawBio.saccadeX, 0), -0.90, 0.90),
      saccadeY: clampRange('bio.saccadeY', sanitize('bio.saccadeY', rawBio.saccadeY, 0), -0.65, 0.55),
      sparklePhase: clampRange('bio.sparklePhase', sanitize('bio.sparklePhase', rawBio.sparklePhase, 0.5), 0.0, 1.0),
      anticipationLift: clampRange('bio.anticipationLift', sanitize('bio.anticipationLift', rawBio.anticipationLift, 0), 0.0, 1.0),
      anticipationEyeOpen: clampRange('bio.anticipationEyeOpen', sanitize('bio.anticipationEyeOpen', rawBio.anticipationEyeOpen, 0), 0.0, 0.12),
      asymBrow: clampRange('bio.asymBrow', sanitize('bio.asymBrow', rawBio.asymBrow, 0), -0.15, 0.15),
      asymMouth: clampRange('bio.asymMouth', sanitize('bio.asymMouth', rawBio.asymMouth, 0), -0.18, 0.18),
    };

    // Keep blinkClose strictly consistent with blinkFactor
    bio.blinkClose = 1 - bio.blinkFactor;

    // 3) Sanitize Layer 4 AudioActingDelta
    const maxJaw = Math.max(0.0, limits.max_combined_jaw_drop_px);
    const audioDelta: AudioActingDelta = {
      browYOffset: clampRange('audio.browYOffset', sanitize('audio.browYOffset', rawAudio.browYOffset, 0), -0.25, 0.35),
      headPitchOffset: clampRange('audio.headPitchOffset', sanitize('audio.headPitchOffset', rawAudio.headPitchOffset, 0), -0.25, 0.25),
      inhaleBoost: clampRange('audio.inhaleBoost', sanitize('audio.inhaleBoost', rawAudio.inhaleBoost, 0), 0.0, 0.60),
      cheekLift: clampRange('audio.cheekLift', sanitize('audio.cheekLift', rawAudio.cheekLift, 0), 0.0, 0.35),
      jawCouplingDy: clampRange('audio.jawCouplingDy', sanitize('audio.jawCouplingDy', rawAudio.jawCouplingDy, 0), 0.0, Math.min(profile.audio_acting.jaw_coupling_max_px, maxJaw)),
    };

    // 4) Worst-case combined limits across additive layers
    // Combined head pitch: ensure head_pitch + idlePitch + gazeFollowPitch + audio.headPitchOffset stays inside safe bounds
    const totalPitch = params.head_pitch + bio.idlePitch + bio.gazeFollowPitch + audioDelta.headPitchOffset;
    if (totalPitch > limits.head_pitch[1]) {
      const excess = totalPitch - limits.head_pitch[1];
      bio.idlePitch = Math.max(-0.30, bio.idlePitch - excess * 0.5);
      audioDelta.headPitchOffset = Math.max(-0.25, audioDelta.headPitchOffset - excess * 0.5);
      frameClamps++;
      this.totalClamps++;
      clampedKeys.push('combined.head_pitch');
    } else if (totalPitch < limits.head_pitch[0]) {
      const excess = limits.head_pitch[0] - totalPitch;
      bio.idlePitch = Math.min(0.30, bio.idlePitch + excess * 0.5);
      audioDelta.headPitchOffset = Math.min(0.25, audioDelta.headPitchOffset + excess * 0.5);
      frameClamps++;
      this.totalClamps++;
      clampedKeys.push('combined.head_pitch');
    }

    // Combined brow lift (in approx pixels: 1.0 brow_y ≈ 6.05px, speechBrowAccent * 3.0px)
    const maxLiftPx = Math.max(4.0, limits.max_combined_brow_lift_px);
    const maxBrowCombinedY = Math.max(0.0, maxLiftPx / 6.05);
    for (const sideKey of ['brow_l_y', 'brow_r_y'] as const) {
      const combY = params[sideKey] + bio.speechBrowAccent * (3.0 / 6.05) + audioDelta.browYOffset;
      if (combY > maxBrowCombinedY) {
        const excess = combY - maxBrowCombinedY;
        bio.speechBrowAccent = Math.max(0, bio.speechBrowAccent - excess * 0.6);
        audioDelta.browYOffset = Math.max(-0.25, audioDelta.browYOffset - excess * 0.4);
        frameClamps++;
        this.totalClamps++;
        clampedKeys.push(`combined.${sideKey}`);
      }
    }

    return { params, bio, audioDelta, frameClamps, frameNanGuards, clampedKeys };
  }
}
