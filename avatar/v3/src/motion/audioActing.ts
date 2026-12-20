import type { AudioActingDelta, AudioFeatures, MotionProfile, ResolvedTargets, SolvedChannels } from './types';

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = clamp((x - edge0) / Math.max(1e-6, edge1 - edge0), 0, 1);
  return t * t * (3 - 2 * t);
}

/**
 * Layer 4 — Audio Micro-Acting Layer (TTS-agnostic, 100% deterministic).
 * Accepts optional energy_peak / pitch_delta / pre_speech_cue and safely falls back
 * to existing rms / mouth_open / mouth_form signals when omitted.
 * Zero Math.random() / Date.now() / performance.now() / PixiJS imports.
 */
export class AudioActingLayer {
  private emaRms = 0;
  private emaForm = 0;
  private preSpeechEnv = 0;
  private smBrowY = 0;
  private smPitch = 0;
  private smCheekLift = 0;
  private smJawDy = 0;

  reset(): void {
    this.emaRms = 0;
    this.emaForm = 0;
    this.preSpeechEnv = 0;
    this.smBrowY = 0;
    this.smPitch = 0;
    this.smCheekLift = 0;
    this.smJawDy = 0;
  }

  step(
    dt: number,
    resolved: ResolvedTargets,
    solved: SolvedChannels,
    audio: AudioFeatures | undefined,
    profile: MotionProfile,
  ): AudioActingDelta {
    const h = clamp(dt, 1e-4, 0.05);
    const cfg = profile.audio_acting;
    const mOpen = clamp(solved.params.mouth_open, 0, 1);
    const mForm = clamp(solved.params.mouth_form, -1, 1);
    const eyeSmile = clamp(solved.params.eye_smile, 0, 1);

    // 1) Raw energy (prefer rms if provided, else fallback to mouth_open)
    const hasRms = typeof audio?.rms === 'number' && Number.isFinite(audio.rms);
    const rawEnergy = hasRms ? clamp((audio!.rms as number) * 4.5, 0, 1) : mOpen;
    this.emaRms += (rawEnergy - this.emaRms) * (1 - Math.exp(-h / 0.18));

    // 2) energy_peak (explicit or onset-spike fallback)
    const hasPeak = typeof audio?.energy_peak === 'number' && Number.isFinite(audio.energy_peak);
    const energyPeak = hasPeak
      ? clamp(audio!.energy_peak as number, 0, 1)
      : clamp((rawEnergy - this.emaRms) * 2.6, 0, 1);

    // 3) pitch_delta (explicit or mild mouth_form/energy proxy fallback)
    this.emaForm += (mForm - this.emaForm) * (1 - Math.exp(-h / 0.22));
    const hasPitch = typeof audio?.pitch_delta === 'number' && Number.isFinite(audio.pitch_delta);
    const pitchDelta = hasPitch
      ? clamp(audio!.pitch_delta as number, -1, 1)
      : clamp((mForm - this.emaForm) * 1.15 + energyPeak * 0.25, -1, 1) * (rawEnergy > 0.08 ? 1 : 0);

    // 4) pre_speech_cue envelope (fast 60ms inhale anticipation, gentle 180ms decay)
    const cueOn = resolved.preSpeechActive || Boolean(audio?.pre_speech_cue);
    const envTarget = cueOn ? 1.0 : 0.0;
    const envTau = cueOn ? 0.06 : 0.18;
    this.preSpeechEnv += (envTarget - this.preSpeechEnv) * (1 - Math.exp(-h / envTau));

    // 5) Compute target micro-acting offsets (all restrained for illustration protection)
    const tBrowY =
      energyPeak * cfg.energy_peak_brow_weight +
      Math.max(0, pitchDelta) * cfg.pitch_delta_brow_weight +
      this.preSpeechEnv * cfg.pre_speech_brow_boost;
    const tPitch = -energyPeak * cfg.energy_peak_nod_weight + pitchDelta * cfg.pitch_delta_pitch_weight;
    const tInhaleBoost = this.preSpeechEnv * cfg.pre_speech_inhale_boost;
    const tCheekLift =
      smoothstep(0.45, 0.85, eyeSmile) * smoothstep(0.18, 0.65, mOpen) * cfg.smile_peak_cheek_lift;
    const tJawDy = Math.pow(mOpen, 0.85) * cfg.jaw_coupling_max_px;

    // 6) Smooth lightly so transient spikes stay organic
    const aFast = 1 - Math.exp(-h / 0.055);
    const aSoft = 1 - Math.exp(-h / 0.09);
    const aJaw = 1 - Math.exp(-h / 0.035);
    this.smBrowY += (tBrowY - this.smBrowY) * aFast;
    this.smPitch += (tPitch - this.smPitch) * aSoft;
    this.smCheekLift += (tCheekLift - this.smCheekLift) * aSoft;
    this.smJawDy += (tJawDy - this.smJawDy) * aJaw;

    return {
      browYOffset: this.smBrowY,
      headPitchOffset: this.smPitch,
      inhaleBoost: tInhaleBoost,
      cheekLift: this.smCheekLift,
      jawCouplingDy: this.smJawDy,
    };
  }
}
