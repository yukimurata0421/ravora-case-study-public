import { SpringDamper } from '../physics';
import type { EmotionPresetName, GazeMode } from '../types';
import { SeededPrng } from './prng';
import type { BioNoiseOutput, MotionProfile, ResolvedTargets, SolvedChannels } from './types';

type ActiveGazeMode = Exclude<GazeMode, 'auto'>;

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

/**
 * Layer 3 — Bio-Noise & Cognitive Blink Layer.
 * 100% deterministic (accumulated simTime + SeededPrng; ZERO Math.random/Date.now).
 * - Asymmetric breathing waveform: brisk inhale -> slow exhale -> calm post-exhale pause,
 *   with per-cycle seeded period jitter for organic non-looping rhythm.
 * - Event-driven cognitive blink: periodic + large gaze jump + big emotion change +
 *   turn end (speaking -> cooldown) + interrupted, with strict min_cooldown_ms suppression.
 * - Seeded 5-mode intentional gaze state machine (camera / listen / think / chat_read / peek_shy).
 */
export class BioNoiseLayer {
  private readonly rng: SeededPrng;
  private t = 0;

  // Asymmetric breathing cycle state (phase-continuous across jittered cycles)
  private breathPhase = 0; // 0..1
  private currentBreathPeriod = 4.2;

  // Event-driven blink state
  private blinkWait = 2.9;
  private blinkElapsed = -1;
  private blinkCooldown = 0;
  private chatReadBlinkSuppressSec = 0;
  private inChatReadTransition = false;
  private blinkCount = 0;
  private lastBlinkReason = 'none';
  private wasBlinkClosed = false;

  // Intentional 5-mode gaze state machine
  private activeGazeMode: ActiveGazeMode = 'listen';
  private gazeWait = 0.85;
  private gazeStep = 0;
  private gazeSubPhase = false;
  private gazeThinkDir = 1;
  private speechPhraseTimer = 2.4;
  private speechGlanceBackTimer = 0;
  private saccadeTargetX = 0;
  private saccadeTargetY = 0;
  private saccadeX = 0;
  private saccadeY = 0;

  private speechEnergy = 0;
  private speechPhase = 0;
  private prevMouthOpen = 0;
  private postSpeechTimer = 0;

  private readonly bounceSpring = new SpringDamper(8.6, 0.52, 1.5);
  private readonly irisJellySpring = new SpringDamper(21.0, 0.38, 1.0);
  private readonly speechNodSpring = new SpringDamper(11.0, 0.56, 1.0);
  private readonly speechBrowSpring = new SpringDamper(13.5, 0.60, 1.0);
  private readonly anticipationSpring = new SpringDamper(24.0, 0.72, 1.0);
  private readonly gazeHeadYawSpring = new SpringDamper(4.2, 0.74, 0.40);
  private readonly gazeHeadPitchSpring = new SpringDamper(4.5, 0.76, 0.30);
  private readonly gazeHeadRollSpring = new SpringDamper(3.8, 0.78, 0.25);

  constructor(seed = 20261219) {
    this.rng = new SeededPrng(seed);
  }

  reset(seed?: number, profile?: MotionProfile): void {
    this.rng.reset(seed);
    this.t = 0;
    this.breathPhase = 0;
    const base = profile?.bio_noise.breath.base_period_sec ?? 4.2;
    this.currentBreathPeriod = base;
    this.blinkWait = 2.8;
    this.blinkElapsed = -1;
    this.blinkCooldown = 0;
    this.chatReadBlinkSuppressSec = 0;
    this.inChatReadTransition = false;
    this.blinkCount = 0;
    this.lastBlinkReason = 'none';
    this.wasBlinkClosed = false;

    this.activeGazeMode = 'listen';
    this.gazeWait = 0.85;
    this.gazeStep = 0;
    this.gazeSubPhase = false;
    this.gazeThinkDir = 1;
    this.speechPhraseTimer = 2.4;
    this.speechGlanceBackTimer = 0;
    this.saccadeTargetX = 0;
    this.saccadeTargetY = 0;
    this.saccadeX = 0;
    this.saccadeY = 0;

    this.speechEnergy = 0;
    this.speechPhase = 0;
    this.prevMouthOpen = 0;
    this.postSpeechTimer = 0;

    this.bounceSpring.reset(0);
    this.irisJellySpring.reset(0);
    this.speechNodSpring.reset(0);
    this.speechBrowSpring.reset(0);
    this.anticipationSpring.reset(0);
    this.gazeHeadYawSpring.reset(0);
    this.gazeHeadPitchSpring.reset(0);
    this.gazeHeadRollSpring.reset(0);
  }

  getBlinkStats(): { blinkCount: number; lastBlinkReason: string } {
    return { blinkCount: this.blinkCount, lastBlinkReason: this.lastBlinkReason };
  }

  getActiveGazeMode(): ActiveGazeMode {
    return this.activeGazeMode;
  }

  triggerReaction(kind: 'joy' | 'surprise' | 'soft_settle' | 'tease' | 'nod'): void {
    if (kind === 'joy') {
      this.anticipationSpring.impulse(9.5);
      this.bounceSpring.impulse(-5.2);
      this.irisJellySpring.impulse(3.5);
    } else if (kind === 'surprise') {
      this.anticipationSpring.impulse(12.0);
      this.bounceSpring.impulse(-7.0);
      this.irisJellySpring.impulse(6.0);
    } else if (kind === 'soft_settle') {
      this.bounceSpring.impulse(3.0);
    } else if (kind === 'tease') {
      this.anticipationSpring.impulse(6.0);
      this.bounceSpring.impulse(-3.0);
      this.irisJellySpring.impulse(2.8);
    } else if (kind === 'nod') {
      this.bounceSpring.impulse(3.5);
      this.speechNodSpring.impulse(4.2);
    }
  }

  triggerBlink(probability = 1.0, minCooldownSec = 0.42, reason = 'manual', profile?: MotionProfile): boolean {
    if (this.blinkElapsed >= 0 || this.blinkCooldown > 0) return false;
    const isGazeAutoBlink = reason === 'gaze_jump' || reason === 'gaze_return';
    if (isGazeAutoBlink && this.inChatReadTransition && this.chatReadBlinkSuppressSec > 0) return false;
    if (!this.rng.chance(probability)) return false;
    this.blinkElapsed = 0;
    const minI = profile?.bio_noise.blink.min_interval_sec ?? 2.6;
    const maxI = profile?.bio_noise.blink.max_interval_sec ?? 5.4;
    this.blinkWait = this.rng.range(minI, maxI);
    this.blinkCooldown = Math.max(0.25, minCooldownSec);
    if (this.inChatReadTransition) {
      this.chatReadBlinkSuppressSec = Math.max(this.chatReadBlinkSuppressSec, 0.95);
    }
    this.blinkCount++;
    this.lastBlinkReason = reason;
    return true;
  }

  private sampleAsymmetricBreath(h: number, profile: MotionProfile): number {
    const bp = profile.bio_noise.breath;
    const period = Math.max(2.0, this.currentBreathPeriod);
    this.breathPhase += h / period;
    if (this.breathPhase >= 1.0) {
      this.breathPhase -= 1.0;
      this.currentBreathPeriod = Math.max(
        2.2,
        bp.base_period_sec + this.rng.range(-bp.period_jitter_sec, bp.period_jitter_sec),
      );
    }

    const rSum = Math.max(1e-4, bp.inhale_ratio + bp.exhale_ratio + bp.pause_ratio);
    const inEnd = bp.inhale_ratio / rSum;
    const exEnd = (bp.inhale_ratio + bp.exhale_ratio) / rSum;
    const ph = this.breathPhase;

    if (ph < inEnd) {
      // Brisk, smooth inhale: -1 -> +1
      const u = ph / Math.max(1e-4, inEnd);
      const shaped = Math.pow(Math.sin(u * Math.PI * 0.5), 1.15);
      return -1.0 + 2.0 * shaped;
    }
    if (ph < exEnd) {
      // Longer, gentle exhale: +1 -> -1
      const u = (ph - inEnd) / Math.max(1e-4, exEnd - inEnd);
      const shaped = Math.pow(Math.cos(u * Math.PI * 0.5), 1.35);
      return -1.0 + 2.0 * shaped;
    }
    // Calm pause at the bottom of the exhale with micro-settling ripple
    const u = (ph - exEnd) / Math.max(1e-4, 1.0 - exEnd);
    return -1.0 + 0.04 * Math.sin(u * Math.PI);
  }

  private resolveGazeMode(
    requested: GazeMode,
    preset: EmotionPresetName,
    resolved: ResolvedTargets,
    solved: SolvedChannels,
  ): ActiveGazeMode {
    if (requested !== 'auto') return requested;
    if (resolved.state === 'interrupted') return 'camera';
    if (Math.abs(solved.params.eye_look_x) >= 0.45) return 'chat_read';
    if (preset === 'shy' || preset === 'tease' || preset === 'allure') return 'peek_shy';
    const browAngle = (solved.params.brow_l_angle + solved.params.brow_r_angle) * 0.5;
    if (resolved.state === 'thinking' || preset === 'troubled' || browAngle < -0.35) return 'think';
    if (resolved.state === 'speaking' || this.speechEnergy > 0.35) {
      return this.speechGlanceBackTimer > 0 ? 'think' : 'camera';
    }
    if (this.speechGlanceBackTimer > 0) return 'think';
    return 'listen';
  }

  private stepGazeStateMachine(
    h: number,
    mode: ActiveGazeMode,
    requested: GazeMode,
    mouthRise: number,
    mOpen: number,
    solved: SolvedChannels,
    profile: MotionProfile,
  ): { followYawTarget: number; followPitchTarget: number; followRollTarget: number } {
    const tLookX = solved.params.eye_look_x;
    const tLookY = solved.params.eye_look_y;
    const browAngle = (solved.params.brow_l_angle + solved.params.brow_r_angle) * 0.5;
    const mouthForm = solved.params.mouth_form;
    const eyeOpen = Math.min(solved.params.eye_open_l, solved.params.eye_open_r);
    const minCdSec = Math.max(0.25, profile.bio_noise.blink.min_cooldown_ms / 1000);

    if (mode !== this.activeGazeMode) {
      const prevMode = this.activeGazeMode;
      this.activeGazeMode = mode;
      this.gazeStep = 0;
      this.gazeSubPhase = false;
      this.gazeWait = 0;
      if ((prevMode === 'chat_read' || prevMode === 'think') && mode === 'camera') {
        this.triggerBlink(0.85, minCdSec, 'gaze_return', profile);
      }
      if (mode === 'think') {
        this.gazeThinkDir = tLookX < -0.05 ? -1 : tLookX > 0.05 ? 1 : this.rng.sign();
      }
    }

    if (this.speechEnergy > 0.35 && requested === 'auto') {
      if (this.speechGlanceBackTimer > 0) {
        this.speechGlanceBackTimer -= h;
        if (this.speechGlanceBackTimer <= 0) {
          this.triggerBlink(0.75, minCdSec, 'phrase_return', profile);
        }
      } else {
        this.speechPhraseTimer -= h;
        if (this.speechPhraseTimer <= 0) {
          this.speechGlanceBackTimer = this.rng.range(0.55, 0.90);
          this.speechPhraseTimer = this.rng.range(2.2, 3.8);
          this.gazeThinkDir = this.rng.sign();
        }
      }
    } else if (this.speechGlanceBackTimer > 0) {
      this.speechGlanceBackTimer = Math.max(0, this.speechGlanceBackTimer - h);
    }

    if (mode === 'think' && mouthRise > 1.5 && mOpen > 0.22 && this.speechGlanceBackTimer > 0) {
      this.speechGlanceBackTimer = 0;
      this.triggerBlink(0.8, minCdSec, 'syllable_return', profile);
      this.irisJellySpring.impulse(4.8);
    }

    let followYawTarget = 0;
    let followPitchTarget = 0;
    let followRollTarget = 0;
    this.gazeWait -= h;

    if (mode === 'chat_read') {
      const baseOffX = Math.abs(tLookX) >= 0.40 ? 0 : 0.68;
      const baseOffY = Math.abs(tLookX) >= 0.40 ? 0 : 0.10;
      const readDir = Math.abs(tLookX) >= 0.40 ? Math.sign(tLookX) : 1;
      if (this.gazeWait <= 0) {
        const pattern = this.gazeStep % 4;
        this.gazeStep++;
        if (pattern === 0) {
          this.saccadeTargetX = baseOffX - 0.08 * readDir;
          this.saccadeTargetY = baseOffY + 0.02;
          this.gazeWait = this.rng.range(0.32, 0.44);
        } else if (pattern === 1) {
          this.saccadeTargetX = baseOffX + 0.085 * readDir;
          this.saccadeTargetY = baseOffY + 0.01;
          this.gazeWait = this.rng.range(0.28, 0.42);
        } else if (pattern === 2) {
          this.saccadeTargetX = baseOffX - 0.04 * readDir;
          this.saccadeTargetY = baseOffY - 0.04;
          this.speechNodSpring.impulse(1.8);
          this.gazeWait = this.rng.range(0.34, 0.46);
        } else {
          this.saccadeTargetX = baseOffX + 0.06 * readDir;
          this.saccadeTargetY = baseOffY - 0.03;
          this.gazeWait = this.rng.range(0.36, 0.50);
        }
      }
      followYawTarget = readDir * 0.22;
      followPitchTarget = 0.03;
      followRollTarget = -readDir * 0.04;
    } else if (mode === 'think') {
      const downcast = mouthForm < -0.3 && browAngle < -0.25;
      const halfLid = eyeOpen < 0.86;
      const dir = this.gazeThinkDir;
      if (this.gazeWait <= 0) {
        const magX = this.rng.range(0.30, 0.44);
        if (downcast) {
          this.saccadeTargetX = dir * magX * 0.65;
          this.saccadeTargetY = -this.rng.range(0.22, 0.34);
        } else if (halfLid) {
          this.saccadeTargetX = dir * magX;
          this.saccadeTargetY = this.rng.range(-0.06, 0.02);
        } else {
          this.saccadeTargetX = dir * magX;
          this.saccadeTargetY = this.rng.range(0.16, 0.26);
        }
        this.gazeWait = this.rng.range(0.85, 1.60);
      }
      followYawTarget = clamp(this.saccadeTargetX * 0.34, -0.18, 0.18);
      followPitchTarget = clamp(this.saccadeTargetY * 0.32, -0.14, 0.12);
      followRollTarget = dir * (downcast ? 0.09 : -0.08);
    } else if (mode === 'peek_shy') {
      const hasAverted = Math.hypot(tLookX, tLookY) >= 0.14;
      const baseX = hasAverted ? tLookX : 0.34;
      const baseY = hasAverted ? tLookY : -0.06;
      if (this.gazeWait <= 0) {
        this.gazeSubPhase = !this.gazeSubPhase;
        if (this.gazeSubPhase) {
          this.saccadeTargetX = hasAverted ? -tLookX * 0.78 : -0.02;
          this.saccadeTargetY = hasAverted ? -tLookY * 0.65 : 0.03;
          this.gazeWait = this.rng.range(0.28, 0.42);
          this.irisJellySpring.impulse(3.2);
        } else {
          this.saccadeTargetX = hasAverted ? this.rng.range(-0.025, 0.025) : baseX * 0.85;
          this.saccadeTargetY = hasAverted ? this.rng.range(-0.02, 0.02) : baseY;
          this.gazeWait = this.rng.range(0.95, 1.65);
          this.triggerBlink(0.32, Math.max(0.75, minCdSec), 'shy_avert', profile);
        }
      }
      followYawTarget = this.gazeSubPhase ? -Math.sign(baseX) * 0.04 : Math.sign(baseX) * 0.06;
      followPitchTarget = this.gazeSubPhase ? 0.03 : -0.03;
      followRollTarget = this.gazeSubPhase ? 0.05 : -0.02;
    } else if (mode === 'listen') {
      if (this.gazeWait <= 0) {
        const phase = this.gazeStep % 5;
        this.gazeStep++;
        if (phase === 0) {
          this.saccadeTargetX = -0.04;
          this.saccadeTargetY = 0.02;
          this.gazeWait = this.rng.range(0.9, 1.5);
        } else if (phase === 1) {
          this.saccadeTargetX = 0.04;
          this.saccadeTargetY = 0.02;
          this.gazeWait = this.rng.range(0.8, 1.4);
        } else if (phase === 2) {
          this.saccadeTargetX = 0.0;
          this.saccadeTargetY = -0.09;
          this.gazeWait = this.rng.range(0.75, 1.25);
        } else if (phase === 3) {
          const d = this.rng.sign();
          this.saccadeTargetX = d * 0.20;
          this.saccadeTargetY = 0.06;
          this.gazeWait = this.rng.range(0.65, 0.90);
        } else {
          this.saccadeTargetX = this.rng.range(-0.02, 0.02);
          this.saccadeTargetY = 0.02;
          this.speechNodSpring.impulse(2.2);
          this.gazeWait = this.rng.range(1.0, 1.7);
        }
      }
      followYawTarget = this.saccadeTargetX * 0.25;
      followPitchTarget = this.saccadeTargetY * 0.22;
      followRollTarget = this.gazeStep % 5 === 4 ? 0.04 : 0;
    } else {
      // 'camera': lively conversational eye-contact (with subtle eye-to-eye micro-saccades during silent holds!)
      if (this.gazeWait <= 0) {
        const phase = this.gazeStep % 5;
        this.gazeStep++;
        if (phase === 0) {
          this.saccadeTargetX = -0.085;
          this.saccadeTargetY = 0.025;
          this.gazeWait = this.rng.range(0.45, 0.80);
        } else if (phase === 1) {
          this.saccadeTargetX = 0.085;
          this.saccadeTargetY = 0.020;
          this.gazeWait = this.rng.range(0.45, 0.80);
        } else if (phase === 2) {
          if (this.speechEnergy > 0.25) {
            const d = this.rng.sign();
            this.saccadeTargetX = d * 0.14;
            this.saccadeTargetY = -0.04;
            this.gazeWait = this.rng.range(0.36, 0.58);
          } else {
            this.saccadeTargetX = this.rng.sign() * 0.055;
            this.saccadeTargetY = -0.065;
            this.gazeWait = this.rng.range(0.45, 0.78);
          }
        } else if (phase === 3) {
          this.saccadeTargetX = this.speechEnergy > 0.25 ? this.rng.range(-0.025, 0.025) : -0.072;
          this.saccadeTargetY = this.speechEnergy > 0.25 ? 0.02 : -0.032;
          this.gazeWait = this.speechEnergy > 0.25 ? this.rng.range(0.65, 1.10) : this.rng.range(0.48, 0.82);
          this.irisJellySpring.impulse(1.8);
        } else if (this.speechEnergy > 0.25) {
          const d = this.rng.sign();
          this.saccadeTargetX = d * 0.18;
          this.saccadeTargetY = 0.03;
          this.gazeWait = this.rng.range(0.30, 0.48);
        } else {
          this.saccadeTargetX = 0.068;
          this.saccadeTargetY = 0.036;
          this.gazeWait = this.rng.range(0.48, 0.85);
        }
      }
      followYawTarget = this.saccadeTargetX * 0.28;
      followPitchTarget = this.saccadeTargetY * 0.25;
      followRollTarget = -this.saccadeTargetX * 0.14;
    }

    return { followYawTarget, followPitchTarget, followRollTarget };
  }

  step(
    dt: number,
    enabled: boolean,
    resolved: ResolvedTargets,
    solved: SolvedChannels,
    requestedGaze: GazeMode,
    preset: EmotionPresetName,
    profile: MotionProfile,
  ): BioNoiseOutput {
    if (!enabled) {
      return {
        breath: 0,
        deepBreath: 0,
        blinkFactor: 1,
        blinkClose: 0,
        irisJelly: 0,
        idleYaw: 0,
        idlePitch: 0,
        idleRoll: 0,
        gazeFollowYaw: 0,
        gazeFollowPitch: 0,
        gazeFollowRoll: 0,
        camZoomOffset: 0,
        camDropY: 0,
        eyeVitality: 0,
        rimBoost: 0,
        bodyLeanX: 0,
        bodyBounceY: 0,
        speechBrowAccent: 0,
        speechWidthMod: 0,
        saccadeX: 0,
        saccadeY: 0,
        sparklePhase: 0.5,
        anticipationLift: 0,
        anticipationEyeOpen: 0,
        asymBrow: 0,
        asymMouth: 0,
        activeGazeMode: this.activeGazeMode,
      };
    }

    const h = clamp(dt, 1e-4, 0.05);
    this.t += h;
    this.blinkCooldown = Math.max(0, this.blinkCooldown - h);
    this.chatReadBlinkSuppressSec = Math.max(0, this.chatReadBlinkSuppressSec - h);

    const nextModePreview = this.resolveGazeMode(requestedGaze, preset, resolved, solved);
    this.inChatReadTransition = this.activeGazeMode === 'chat_read' || nextModePreview === 'chat_read';

    const bp = profile.bio_noise.breath;
    const bl = profile.bio_noise.blink;
    const minCdSec = Math.max(0.25, bl.min_cooldown_ms / 1000);

    // 1) Asymmetric breathing + ~23s slow deep breath overlay + cooldown exhale settle
    const baseBreath = this.sampleAsymmetricBreath(h, profile);
    const deepCycle = (this.t * Math.PI * 2) / Math.max(8.0, bp.deep_cycle_sec);
    const deepPulse = Math.pow(Math.max(0, Math.sin(deepCycle - 0.6)), 3.0);

    if (resolved.enteredCooldown) {
      this.postSpeechTimer = Math.max(0.45, profile.states.cooldown_ms / 1000);
      this.triggerBlink(bl.on_turn_end_prob, minCdSec, 'turn_end', profile);
    }
    if (resolved.enteredInterrupted) {
      this.triggerBlink(bl.on_interrupted_prob, Math.min(minCdSec, 0.30), 'interrupted', profile);
      this.anticipationSpring.impulse(8.5);
      this.irisJellySpring.impulse(5.0);
    }
    if (resolved.bigEmotionChange) {
      this.triggerBlink(0.75, minCdSec, 'emotion_change', profile);
    }
    if (solved.gazeJump >= bl.gaze_jump_threshold) {
      this.irisJellySpring.impulse(Math.min(6.5, solved.gazeJump * 9.5));
      this.triggerBlink(0.72, minCdSec, 'gaze_jump', profile);
    } else if (solved.headTurnDelta >= 0.22) {
      this.triggerBlink(solved.headTurnDelta > 0.34 ? 0.90 : 0.65, minCdSec, 'head_turn', profile);
    }

    // 2) Periodic seeded blink envelope
    const closeSec = Math.max(0.03, bl.close_ms / 1000);
    const holdSec = Math.max(0.01, bl.hold_ms / 1000);
    const openSec = Math.max(0.06, bl.open_ms / 1000);
    let blinkFactor = 1.0;

    if (this.blinkElapsed < 0) {
      this.blinkWait -= h;
      if (this.blinkWait <= 0) {
        this.blinkElapsed = 0;
        this.blinkWait = this.rng.range(bl.min_interval_sec, bl.max_interval_sec);
        this.blinkCooldown = Math.max(this.blinkCooldown, minCdSec);
        if (this.inChatReadTransition) {
          this.chatReadBlinkSuppressSec = Math.max(this.chatReadBlinkSuppressSec, 0.95);
        }
        this.blinkCount++;
        this.lastBlinkReason = 'periodic';
      }
    } else {
      this.blinkElapsed += h;
      const e = this.blinkElapsed;
      if (e < closeSec) {
        const u = e / closeSec;
        blinkFactor = 1.0 - u * u;
      } else if (e < closeSec + holdSec) {
        blinkFactor = 0.0;
        this.wasBlinkClosed = true;
      } else if (e < closeSec + holdSec + openSec) {
        if (this.wasBlinkClosed) {
          this.wasBlinkClosed = false;
          this.irisJellySpring.impulse(7.2);
        }
        const u = (e - closeSec - holdSec) / openSec;
        blinkFactor = u * u * (3 - 2 * u);
      } else {
        blinkFactor = 1.0;
        this.blinkElapsed = -1;
      }
    }
    const irisJelly = this.irisJellySpring.step(0, h);

    // 3) Speech RMS proxy & post-speech exhale settle
    const mOpen = solved.params.mouth_open;
    const mouthRise = Math.max(0, (mOpen - this.prevMouthOpen) / h);
    this.prevMouthOpen = mOpen;
    if (mouthRise > 1.8 && mOpen > 0.32) {
      this.speechNodSpring.impulse(Math.min(3.8, mouthRise * 0.65));
      this.speechBrowSpring.impulse(Math.min(4.5, mouthRise * 0.85));
    }
    const spLerp = 1 - Math.exp(-h * (mOpen > 0.08 ? 9.5 : 3.2));
    this.speechEnergy += (Math.min(1, mOpen * 1.45) - this.speechEnergy) * spLerp;
    this.speechPhase += h * (3.2 + this.speechEnergy * 2.8);

    let postExhale = 0;
    if (this.postSpeechTimer > 0) {
      this.postSpeechTimer = Math.max(0, this.postSpeechTimer - h);
      const dur = Math.max(0.45, profile.states.cooldown_ms / 1000);
      const u = clamp(this.postSpeechTimer / dur, 0, 1);
      postExhale = Math.sin(u * Math.PI);
    }

    const deepBreath = clamp(deepPulse * 0.85 - postExhale * 0.72, -1, 1);
    const breath = clamp(baseBreath * 0.88 + deepBreath * 0.32, -1, 1);

    // 4) Seeded 5-mode intentional gaze state machine
    const mode = this.resolveGazeMode(requestedGaze, preset, resolved, solved);
    const followTargets = this.stepGazeStateMachine(h, mode, requestedGaze, mouthRise, mOpen, solved, profile);

    const sacLerp = 1 - Math.exp(-h * (mode === 'peek_shy' && this.gazeSubPhase ? 24.0 : 18.0));
    const prevSacX = this.saccadeX;
    const prevSacY = this.saccadeY;
    this.saccadeX += (this.saccadeTargetX - this.saccadeX) * sacLerp;
    this.saccadeY += (this.saccadeTargetY - this.saccadeY) * sacLerp;
    const sacVel = Math.hypot(this.saccadeX - prevSacX, this.saccadeY - prevSacY) / h;
    if (sacVel > 2.2) {
      this.irisJellySpring.impulse(Math.min(3.4, sacVel * 0.55));
    }

    // Continuous deterministic ocular micro-fixation drift (~1px alive motion between saccades!)
    const microDriftScale = mode === 'chat_read' ? 0.35 : 1.0;
    const driftX =
      (0.036 * Math.sin(this.t * 1.47 + 0.3) + 0.022 * Math.sin(this.t * 2.63 + 1.9)) * microDriftScale;
    const driftY =
      (0.022 * Math.sin(this.t * 1.21 + 1.1) + 0.014 * Math.sin(this.t * 2.19 + 0.5)) * microDriftScale;

    const gazeFollowYaw = this.gazeHeadYawSpring.step(followTargets.followYawTarget, h);
    const gazeFollowPitch = this.gazeHeadPitchSpring.step(followTargets.followPitchTarget, h);
    const gazeFollowRoll = this.gazeHeadRollSpring.step(followTargets.followRollTarget, h);

    // 5) Prime-ratio asynchronous idle waves & speech phrasing
    const speechNod = this.speechNodSpring.step(0, h);
    const speechBrowAccent = clamp(this.speechBrowSpring.step(this.speechEnergy * 0.22, h), 0, 1);
    const speechWidthMod = this.speechEnergy * 0.12 * Math.sin(this.speechPhase * 1.35);

    const talkNodPitch =
      -speechNod * 0.11 +
      this.speechEnergy * (0.11 * Math.sin(this.speechPhase) + 0.045 * Math.cos(this.speechPhase * 1.7));
    const talkTiltRoll = this.speechEnergy * 0.12 * Math.sin(this.speechPhase * 0.62 + 0.9);
    const talkYaw = this.speechEnergy * 0.085 * Math.sin(this.speechPhase * 0.44 + 2.1);

    const w53 = (this.t * Math.PI * 2) / 5.3;
    const w67 = (this.t * Math.PI * 2) / 6.7;
    const w79 = (this.t * Math.PI * 2) / 7.9;
    const w113 = (this.t * Math.PI * 2) / 11.3;

    const silentExhaleSettle =
      this.speechEnergy < 0.15 ? -Math.max(0, -breath) * 0.028 * (1 - this.speechEnergy / 0.15) : 0;
    const idleYaw = 0.11 * Math.sin(w79) + 0.05 * Math.sin(w113 + 1.4) + talkYaw;
    const idlePitch =
      0.068 * Math.sin(w53 + 0.7) + (bp.pitch_amp * 1.15) * breath + silentExhaleSettle + talkNodPitch;
    const idleRoll = 0.105 * Math.sin(w53 + 2.1) + 0.048 * Math.sin(w67 + 0.4) + talkTiltRoll;

    const bodyLeanX = 0.36 * Math.sin(w67 + 0.5) + 0.15 * Math.sin(w113 + 2.0);
    const reactionBounce = this.bounceSpring.step(0, h);
    const anticipationVal = Math.max(0, this.anticipationSpring.step(0, h));
    const anticipationLift = anticipationVal * 0.45;
    const anticipationEyeOpen = anticipationVal * 0.055;
    const bodyBounceY =
      reactionBounce - anticipationLift * 0.55 + this.speechEnergy * 0.14 * Math.sin(this.speechPhase) + speechNod * 0.12;
    const sparklePhase = 0.5 + 0.5 * Math.sin((this.t * Math.PI * 2) / 2.3);

    // 6) Virtual camera / vitality / rim cues
    const eyeSmile = solved.params.eye_smile;
    const blush = solved.params.cheek_blush;
    const mouthForm = solved.params.mouth_form;
    const browY = (solved.params.brow_l_y + solved.params.brow_r_y) * 0.5;
    const eyeOpen = Math.min(solved.params.eye_open_l, solved.params.eye_open_r);

    let camZoomOffset = breath * 0.0025;
    if (mode === 'listen') camZoomOffset += 0.008;
    else if (mode === 'chat_read') camZoomOffset += 0.010;
    else if (preset === 'smile' || preset === 'soft_smile' || preset === 'tease' || preset === 'allure') {
      camZoomOffset += 0.018;
    } else if (preset === 'shy') {
      camZoomOffset += 0.012;
    } else if (preset === 'surprise') {
      camZoomOffset += this.speechEnergy > 0.25 ? 0.004 : -0.014;
    }
    camZoomOffset = clamp(camZoomOffset, -0.018, 0.045);

    const dropFromExhale = postExhale * 4.5 + Math.max(0, -deepBreath) * 2.2;
    const dropFromMood =
      Math.max(0, -mouthForm - 0.25) * 6.0 + (preset === 'shy' ? 3.5 : 0) + (preset === 'troubled' ? 4.5 : 0);
    const camDropY = clamp(dropFromExhale + dropFromMood, 0, 12);

    const posVit = eyeSmile * 0.5 + blush * 0.25 + Math.max(0, eyeOpen - 1.02) * 1.4 + this.speechEnergy * 0.12;
    const negVit =
      Math.max(0, -mouthForm - 0.2) * 0.65 +
      Math.max(0, -browY - 0.12) * 0.55 +
      Math.max(0, 0.84 - eyeOpen) * 0.8 * (1 - eyeSmile);
    const eyeVitality = clamp(posVit - negVit, -1, 1);

    const rimBoost = clamp(
      (mode === 'chat_read' ? 0.55 : 0) + eyeSmile * 0.35 + blush * 0.25 + (solved.params.eye_look_x > 0.25 ? 0.25 : 0),
      0,
      1,
    );

    const asymBrow = 0.048 * Math.sin(this.t * 0.37 + 0.8) + 0.022 * Math.sin(this.t * 0.71 + 2.1);
    const asymMouth = 0.055 * Math.sin(this.t * 0.29 + 1.9);
    this.inChatReadTransition = false;

    return {
      breath,
      deepBreath,
      blinkFactor,
      blinkClose: 1 - blinkFactor,
      irisJelly,
      idleYaw,
      idlePitch,
      idleRoll,
      gazeFollowYaw,
      gazeFollowPitch,
      gazeFollowRoll,
      camZoomOffset,
      camDropY,
      eyeVitality,
      rimBoost,
      bodyLeanX,
      bodyBounceY,
      speechBrowAccent,
      speechWidthMod,
      saccadeX: clamp(this.saccadeX + driftX, -1, 1),
      saccadeY: clamp(this.saccadeY + driftY, -1, 1),
      sparklePhase,
      anticipationLift,
      anticipationEyeOpen,
      asymBrow,
      asymMouth,
      activeGazeMode: this.activeGazeMode,
    };
  }
}
