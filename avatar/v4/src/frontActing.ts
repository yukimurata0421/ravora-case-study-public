import { SeededPrng } from './motion/prng';
import type { AudioFeatures, AvatarState } from './motion/types';
import { SpringDamper } from './physics';
import type { GazeMode } from './types';

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(e0: number, e1: number, x: number): number {
  const d = e1 - e0;
  if (Math.abs(d) < 1e-6) return x >= e1 ? 1 : 0;
  const t = clamp((x - e0) / d, 0, 1);
  return t * t * (3 - 2 * t);
}

const AUTO_SMILE_SCALE = {
  eyeNarrow: 0.5,
  eyeSmile: 0.5,
  mouthForm: 0.5,
  mouthCornerLift: 0.5,
} as const;

export interface FrontActingInput {
  state: AvatarState;
  microEnabled: boolean;
  gazeMode: GazeMode;
  activeGazeMode: Exclude<GazeMode, 'auto'>;
  preSpeechCue: boolean;
  mouthOpen: number;
  mouthForm: number;
  eyeSmile: number;
  eyeOpenL: number;
  eyeOpenR: number;
  browY: number;
  browAngle: number;
  extLookX: number;
  extLookY: number;
  audio?: AudioFeatures;
}

export interface FrontActingOutput {
  lookX: number;
  lookY: number;
  saccadeScale: number;
  browYOffset: number;
  eyeOpenOffset: number;
  eyeSmileOffset: number;
  mouthFormOffset: number;
  mouthCornerLift: number;
  breathBoost: number;
  eyeVitalityBoost: number;
}

export function zeroFrontActingOutput(): FrontActingOutput {
  return {
    lookX: 0,
    lookY: 0,
    saccadeScale: 1.0,
    browYOffset: 0,
    eyeOpenOffset: 0,
    eyeSmileOffset: 0,
    mouthFormOffset: 0,
    mouthCornerLift: 0,
    breathBoost: 0,
    eyeVitalityBoost: 0,
  };
}

/**
 * Front-only conversational micro-acting controller (PixiJS-free, 100% deterministic).
 * - Listening: one-shot 3-stage ~1.3s attentive response (gaze glance-and-return -> brow lift & eye widen ->
 *   gentle eye-narrowing smile + closed mouth-corner lift -> natural listening face).
 * - Speaking: onset inhale + eye/brow anticipation -> non-periodic phrase accents ->
 *   speaking-end exhale relief with a brief 0.25-0.8s gentle smile.
 * - Edge-triggered on actual state transitions (periodic same-state re-sends never retrigger).
 * - External gaze, closed eyes, wink, external smile/sad/strong emotion, and active lipsync always take priority.
 * - Zero time-varying output when microEnabled === false.
 */
export class FrontActingController {
  private readonly rng: SeededPrng;

  private prevState: AvatarState = 'idle';
  private prevPreSpeechCue = false;

  // Listening one-shot 3-stage sequence
  private listenSeqActive = false;
  private listenSeqAge = 0;
  private listenGlanceDir = 1;
  private listenAckWait = 3.8;
  private listenAckAge = -1;

  // Speaking onset sequence
  private speakInActive = false;
  private speakInAge = 0;

  // Speaking accent tracking
  private emaSpeech = 0;
  private accentCooldown = 0;
  private readonly accentSpring = new SpringDamper(13.0, 0.72, 1.0);

  // Speaking-end release & short relief smile
  private speakEndActive = false;
  private speakEndAge = 0;

  // Calm, non-periodic front-facing gaze fixation state
  private gazeWait = 2.0;
  private gazeTargetX = 0;
  private gazeTargetY = 0;
  private gazeX = 0;
  private gazeY = 0;
  private gazeReturning = false;

  // Smooth output filters for organic blending across sudden input changes
  private smBrowY = 0;
  private smEyeOpen = 0;
  private smEyeSmile = 0;
  private smMouthForm = 0;
  private smMouthCornerLift = 0;
  private smBreathBoost = 0;
  private smVitality = 0;

  constructor(seed = 20261219) {
    this.rng = new SeededPrng(seed ^ 0x51f3a9d1);
  }

  private clearRuntimeState(): void {
    this.listenSeqActive = false;
    this.listenSeqAge = 0;
    this.listenGlanceDir = 1;
    this.listenAckAge = -1;
    this.speakInActive = false;
    this.speakInAge = 0;
    this.accentSpring.reset(0);
    this.speakEndActive = false;
    this.speakEndAge = 0;
    this.gazeTargetX = 0;
    this.gazeTargetY = 0;
    this.gazeX = 0;
    this.gazeY = 0;
    this.gazeReturning = false;
    this.smBrowY = 0;
    this.smEyeOpen = 0;
    this.smEyeSmile = 0;
    this.smMouthForm = 0;
    this.smMouthCornerLift = 0;
    this.smBreathBoost = 0;
    this.smVitality = 0;
  }

  reset(seed?: number): void {
    if (typeof seed === 'number' && Number.isFinite(seed)) {
      this.rng.reset((seed ^ 0x51f3a9d1) >>> 0);
    } else {
      this.rng.reset();
    }
    this.prevState = 'idle';
    this.prevPreSpeechCue = false;
    this.listenAckWait = 3.8;
    this.emaSpeech = 0;
    this.accentCooldown = 0;
    this.gazeWait = 2.0;
    this.clearRuntimeState();
  }

  snap(): void {
    this.clearRuntimeState();
  }

  step(dt: number, input: FrontActingInput): FrontActingOutput {
    if (!input.microEnabled || dt <= 0) {
      return zeroFrontActingOutput();
    }

    const h = clamp(dt, 1e-4, 0.05);
    const state = input.state;
    const stateChanged = state !== this.prevState;
    const preCueRising = input.preSpeechCue && !this.prevPreSpeechCue;

    // 1) Strictly edge-triggered state transitions (periodic same-state messages NEVER retrigger!)
    if (stateChanged) {
      if (state === 'listening') {
        this.listenSeqActive = true;
        this.listenSeqAge = 0;
        this.listenGlanceDir = this.rng.sign();
        this.listenAckAge = -1;
        this.listenAckWait = this.rng.range(3.8, 6.4);
        this.gazeTargetX = 0;
        this.gazeTargetY = 0.02;
        this.gazeWait = this.rng.range(2.2, 3.8);
        this.gazeReturning = true;
      } else if (this.prevState === 'listening' && state !== 'cooldown') {
        this.listenSeqActive = false;
      }

      if (state === 'speaking') {
        // Avoid double-retriggering onset if preSpeechCue already started it within the last 0.35s
        if (!this.speakInActive || this.speakInAge > 0.35) {
          this.speakInActive = true;
          this.speakInAge = 0;
        }
        this.speakEndActive = false;
        this.listenSeqActive = false;
        this.gazeTargetX = 0;
        this.gazeTargetY = 0.02;
        this.gazeWait = this.rng.range(2.0, 3.4);
        this.gazeReturning = true;
      } else if (this.prevState === 'speaking') {
        // Speaking ended -> start release exhale + brief 0.25-0.8s relief smile
        this.speakEndActive = true;
        this.speakEndAge = 0;
        this.speakInActive = false;
      }

      if (state === 'interrupted') {
        this.speakInActive = false;
        this.speakEndActive = false;
        this.gazeTargetX = 0;
        this.gazeTargetY = 0.03;
        this.gazeReturning = true;
      }

      this.prevState = state;
    }

    if (preCueRising && state !== 'speaking' && (!this.speakInActive || this.speakInAge > 0.35)) {
      this.speakInActive = true;
      this.speakInAge = 0;
      this.speakEndActive = false;
      this.gazeTargetX = 0;
      this.gazeTargetY = 0.02;
      this.gazeReturning = true;
    }
    this.prevPreSpeechCue = input.preSpeechCue;

    // 2) Advance active sequence timers
    let targetBrowY = 0;
    let targetEyeOpen = 0;
    let targetEyeSmile = 0;
    let targetMouthForm = 0;
    let targetMouthCornerLift = 0;
    let targetBreathBoost = 0;
    let targetVitality = 0;
    let listenGlanceX = 0;
    let listenGlanceY = 0;
    let listenGlanceActive = false;

    // --- Listening one-shot 3-stage sequence (~1.3s):
    //     0.08..0.20s gaze glance & return -> ~0.15s lag brow lift + eye widen ->
    //     0.38..1.25s gentle eye-narrowing smile + closed mouth-corner lift -> 1.3s+ natural listening face ---
    if (this.listenSeqActive && state === 'listening') {
      this.listenSeqAge += h;
      const t = this.listenSeqAge;

      // Stage 0: brief one-way 2-3px iris glance (maxGazeX=11.7) & return in ~0.08..0.20s
      if (t < 0.28) {
        const glanceEnv = smoothstep(0.0, 0.07, t) * (1 - smoothstep(0.135, 0.22, t));
        listenGlanceX = this.listenGlanceDir * 0.25 * glanceEnv;
        listenGlanceY = 0.045 * glanceEnv;
        listenGlanceActive = true;
      }

      // Stage 1: ~0.15s lagged brow lift (2-3px, 1 unit = 6.05px) + brief eye widening
      const browRise = smoothstep(0.13, 0.28, t);
      const browHold = browRise * (1 - 0.72 * smoothstep(0.55, 1.30, t));
      const widenEnv = smoothstep(0.12, 0.24, t) * (1 - smoothstep(0.32, 0.48, t));

      // Stage 2 -> Stage 3: soft eye narrowing (never closing) + restrained lower-lid & mouth corner lift
      const narrowEnv = smoothstep(0.38, 0.58, t) * (1 - smoothstep(0.88, 1.32, t));
      const nodSmileEnv = smoothstep(0.38, 0.58, t) * (1 - 0.80 * smoothstep(0.88, 1.32, t));
      const mouthSmileEnv = smoothstep(0.40, 0.60, t) * (1 - 0.82 * smoothstep(0.88, 1.32, t));

      targetBrowY += 0.46 * browHold;
      targetEyeOpen += 0.095 * widenEnv - 0.165 * AUTO_SMILE_SCALE.eyeNarrow * narrowEnv;
      targetEyeSmile += 0.36 * AUTO_SMILE_SCALE.eyeSmile * nodSmileEnv;
      targetMouthForm += 0.08 * AUTO_SMILE_SCALE.mouthForm * mouthSmileEnv;
      targetMouthCornerLift += 0.92 * AUTO_SMILE_SCALE.mouthCornerLift * mouthSmileEnv;
      targetVitality += 0.24 * browRise * (1 - 0.55 * smoothstep(0.85, 1.32, t));

      // Occasional non-periodic gentle attentive micro-acknowledgment well after the initial sequence
      if (t > 2.2) {
        if (this.listenAckAge < 0) {
          this.listenAckWait -= h;
          if (this.listenAckWait <= 0) {
            this.listenAckAge = 0;
            this.listenAckWait = this.rng.range(3.8, 6.6);
          }
        } else {
          this.listenAckAge += h;
          const ackEnv =
            smoothstep(0.0, 0.16, this.listenAckAge) * (1 - smoothstep(0.28, 0.72, this.listenAckAge));
          targetBrowY += 0.12 * ackEnv;
          targetEyeOpen -= 0.04 * AUTO_SMILE_SCALE.eyeNarrow * ackEnv;
          targetEyeSmile += 0.10 * AUTO_SMILE_SCALE.eyeSmile * ackEnv;
          targetMouthCornerLift += 0.24 * AUTO_SMILE_SCALE.mouthCornerLift * ackEnv;
          targetVitality += 0.10 * ackEnv;
          if (this.listenAckAge >= 0.74) {
            this.listenAckAge = -1;
          }
        }
      }
    }

    // --- Speaking onset: inhale first (0..280ms), readable brow & eye lift slightly staggered ---
    if (this.speakInActive) {
      this.speakInAge += h;
      const inhaleEnv =
        smoothstep(0.0, 0.09, this.speakInAge) * (1 - smoothstep(0.16, 0.42, this.speakInAge));
      const openEnv =
        smoothstep(0.04, 0.16, this.speakInAge) * (1 - smoothstep(0.26, 0.58, this.speakInAge));

      targetBreathBoost += 0.38 * inhaleEnv;
      targetEyeOpen += 0.082 * openEnv;
      targetBrowY += 0.32 * openEnv;
      targetVitality += 0.26 * openEnv;

      if (this.speakInAge >= 0.62) {
        this.speakInActive = false;
      }
    }

    // --- Speaking accents: non-periodic emphasis pulses on RMS / mouth-open peaks ---
    const rms = typeof input.audio?.rms === 'number' && Number.isFinite(input.audio.rms) ? input.audio.rms : 0;
    const energyPeak =
      typeof input.audio?.energy_peak === 'number' && Number.isFinite(input.audio.energy_peak)
        ? clamp(input.audio.energy_peak, 0, 1)
        : 0;
    const speechLevel = clamp(Math.max(input.mouthOpen, rms * 3.8), 0, 1);
    this.emaSpeech += (speechLevel - this.emaSpeech) * (1 - Math.exp(-h / 0.16));
    this.accentCooldown = Math.max(0, this.accentCooldown - h);

    const speakingNow = state === 'speaking' || input.mouthOpen >= 0.10;
    if (speakingNow && this.accentCooldown <= 0) {
      const onsetDelta = speechLevel - this.emaSpeech;
      const accentStrength = Math.max(
        energyPeak >= 0.36 ? energyPeak : 0,
        onsetDelta >= 0.15 && input.mouthOpen >= 0.20 ? clamp(onsetDelta * 2.6, 0, 1) : 0,
      );
      if (accentStrength > 0.26) {
        this.accentSpring.impulse(clamp(accentStrength * 5.8, 2.2, 6.0));
        this.accentCooldown = this.rng.range(0.48, 0.84);
        if (Math.hypot(this.gazeTargetX, this.gazeTargetY) > 0.04) {
          this.gazeTargetX = 0;
          this.gazeTargetY = 0.02;
          this.gazeReturning = true;
        }
      }
    }
    const accentVal = clamp(this.accentSpring.step(0, h), 0, 1);
    targetBrowY += 0.28 * accentVal;
    targetEyeOpen += 0.065 * accentVal;
    targetBreathBoost += 0.10 * accentVal;
    targetVitality += 0.20 * accentVal;

    // --- Speaking end: exhale relief + brief gentle smile across 0.25..0.80s ---
    if (this.speakEndActive) {
      this.speakEndAge += h;
      const tEnd = this.speakEndAge;
      const exhaleEnv = smoothstep(0.0, 0.12, tEnd) * (1 - smoothstep(0.30, 0.72, tEnd));
      targetBreathBoost -= 0.32 * exhaleEnv;

      // Avoid fighting an immediate listening sequence if state jumped directly speaking -> listening
      if (!(this.listenSeqActive && state === 'listening')) {
        const relaxEnv = smoothstep(0.06, 0.22, tEnd) * (1 - smoothstep(0.45, 0.84, tEnd));
        const endSmileEnv = smoothstep(0.20, 0.34, tEnd) * (1 - smoothstep(0.58, 0.84, tEnd));

        targetBrowY -= 0.14 * relaxEnv;
        targetEyeOpen -= 0.11 * AUTO_SMILE_SCALE.eyeNarrow * endSmileEnv;
        targetEyeSmile += 0.28 * AUTO_SMILE_SCALE.eyeSmile * endSmileEnv;
        targetMouthForm += 0.08 * AUTO_SMILE_SCALE.mouthForm * endSmileEnv;
        targetMouthCornerLift += 0.74 * AUTO_SMILE_SCALE.mouthCornerLift * endSmileEnv;
      }

      if (tEnd >= 0.12 && tEnd <= 0.58) {
        this.gazeTargetX = 0;
        this.gazeTargetY = state === 'listening' ? 0.02 : 0;
        this.gazeReturning = true;
      }

      if (tEnd >= 0.88) {
        this.speakEndActive = false;
      }
    }

    // 3) Strict external-input priority guards (applied BEFORE smoothing so sudden changes never snap!)
    const explicitNonCenterGaze =
      input.gazeMode === 'chat_read' || input.gazeMode === 'think' || input.gazeMode === 'peek_shy';
    const extGazeMag = Math.hypot(input.extLookX, input.extLookY);
    const minOpen = Math.min(input.eyeOpenL, input.eyeOpenR);
    const openGuard = smoothstep(0.55, 0.82, minOpen);
    const winkGuard = 1 - smoothstep(0.08, 0.24, Math.abs(input.eyeOpenL - input.eyeOpenR));

    const extSmileAmt = Math.max(
      smoothstep(0.18, 0.48, input.eyeSmile),
      smoothstep(0.32, 0.62, input.mouthForm),
    );
    const extNegAmt = Math.max(
      smoothstep(-0.04, -0.30, input.mouthForm),
      smoothstep(0.16, 0.45, Math.abs(input.browAngle)),
      smoothstep(-0.12, -0.35, input.browY),
    );
    const extSurpriseAmt = Math.max(
      smoothstep(1.04, 1.12, minOpen),
      smoothstep(0.40, 0.68, input.browY),
    );
    const exprPriority = (1 - extSmileAmt) * (1 - extNegAmt) * (1 - extSurpriseAmt);
    const eyeGuard = openGuard * winkGuard * exprPriority;
    const gazePriority =
      (explicitNonCenterGaze ? 0 : 1 - smoothstep(0.06, 0.30, extGazeMag)) * openGuard * winkGuard;
    const closedMouthGuard =
      (speakingNow ? 0 : 1 - smoothstep(0.02, 0.10, input.mouthOpen)) * exprPriority * openGuard * winkGuard;

    // 4) Calm, non-periodic gaze micro-fixations (no frequent darting / キョロキョロ)
    if (!explicitNonCenterGaze) {
      this.gazeWait -= h;
      if (this.gazeWait <= 0) {
        if (state === 'listening') {
          this.gazeTargetX = this.rng.range(-0.028, 0.028);
          this.gazeTargetY = this.rng.range(0.004, 0.030);
          this.gazeWait = this.rng.range(2.2, 3.8);
          this.gazeReturning = false;
        } else if (state === 'speaking') {
          if (Math.hypot(this.gazeTargetX, this.gazeTargetY) > 0.045) {
            this.gazeTargetX = this.rng.range(-0.02, 0.02);
            this.gazeTargetY = 0.02;
            this.gazeWait = this.rng.range(2.2, 3.8);
            this.gazeReturning = true;
          } else if (this.rng.chance(0.42)) {
            this.gazeTargetX = this.rng.sign() * this.rng.range(0.055, 0.085);
            this.gazeTargetY = this.rng.range(-0.02, 0.035);
            this.gazeWait = this.rng.range(0.45, 0.78);
            this.gazeReturning = false;
          } else {
            this.gazeTargetX = this.rng.range(-0.025, 0.025);
            this.gazeTargetY = this.rng.range(0.0, 0.03);
            this.gazeWait = this.rng.range(1.8, 3.2);
            this.gazeReturning = false;
          }
        } else {
          this.gazeTargetX = this.rng.range(-0.032, 0.032);
          this.gazeTargetY = this.rng.range(-0.02, 0.025);
          this.gazeWait = this.rng.range(2.2, 4.0);
          this.gazeReturning = false;
        }
      }
    } else {
      this.gazeTargetX = 0;
      this.gazeTargetY = 0;
    }

    const desiredGazeX = (listenGlanceActive ? listenGlanceX : this.gazeTargetX) * gazePriority;
    const desiredGazeY = (listenGlanceActive ? listenGlanceY : this.gazeTargetY) * gazePriority;
    const gazeRate = listenGlanceActive ? 24.0 : this.gazeReturning ? 12.0 : 7.5;
    const gazeAlpha = 1 - Math.exp(-h * gazeRate);
    this.gazeX += (desiredGazeX - this.gazeX) * gazeAlpha;
    this.gazeY += (desiredGazeY - this.gazeY) * gazeAlpha;

    let saccadeScale = 0.30;
    if (input.gazeMode === 'chat_read') {
      saccadeScale = 0.78;
    } else if (input.gazeMode === 'think' || input.gazeMode === 'peek_shy') {
      saccadeScale = 0.58;
    } else if (state === 'listening' || state === 'speaking' || state === 'cooldown') {
      saccadeScale = 0.22;
    } else if (input.activeGazeMode === 'think' || input.activeGazeMode === 'peek_shy') {
      saccadeScale = 0.52;
    }

    // 5) Smooth guarded acting channels so transitions and sudden input changes never snap
    const aFace = 1 - Math.exp(-h / 0.055);
    const aBreath = 1 - Math.exp(-h / 0.075);
    this.smBrowY += (targetBrowY * eyeGuard - this.smBrowY) * aFace;
    this.smEyeOpen += (targetEyeOpen * eyeGuard - this.smEyeOpen) * aFace;
    this.smEyeSmile += (targetEyeSmile * eyeGuard - this.smEyeSmile) * aFace;
    this.smMouthForm += (targetMouthForm * closedMouthGuard - this.smMouthForm) * aFace;
    this.smMouthCornerLift += (targetMouthCornerLift * closedMouthGuard - this.smMouthCornerLift) * aFace;
    this.smBreathBoost += (targetBreathBoost - this.smBreathBoost) * aBreath;
    this.smVitality += (targetVitality * eyeGuard - this.smVitality) * aFace;

    return {
      lookX: clamp(this.gazeX, -0.28, 0.28),
      lookY: clamp(this.gazeY, -0.10, 0.10),
      saccadeScale,
      browYOffset: clamp(this.smBrowY, -0.18, 0.50),
      eyeOpenOffset: clamp(this.smEyeOpen, -0.19, 0.11),
      eyeSmileOffset: clamp(this.smEyeSmile, 0, 0.40),
      mouthFormOffset: clamp(this.smMouthForm, -0.06, 0.12),
      mouthCornerLift: clamp(this.smMouthCornerLift, 0, 1.0),
      breathBoost: clamp(this.smBreathBoost, -0.38, 0.45),
      eyeVitalityBoost: clamp(this.smVitality, 0, 0.35),
    };
  }
}
