import { SeededPrng } from './motion/prng';
import type { EmotionPresetName, GazeMode } from './types';

/**
 * 2nd-order implicit-Euler spring-damper supporting both critically-damped
 * and lively underdamped (organic 5-10% overshoot & settle) motion curves.
 */
export class SpringDamper {
  value = 0;
  velocity = 0;

  constructor(
    private readonly omega: number,
    private readonly damping: number,
    private readonly maxAbs: number,
  ) {}

  step(target: number, dt: number): number {
    const h = Math.min(Math.max(dt, 1e-4), 0.05);
    const f = 1 + 2 * h * this.damping * this.omega;
    const oo = this.omega * this.omega;
    const hoo = h * oo;
    const hhoo = h * hoo;
    const inv = 1 / (f + hhoo);
    this.value = (f * this.value + h * this.velocity + hhoo * target) * inv;
    this.velocity = (this.velocity + hoo * (target - this.value)) * inv;

    if (this.value > this.maxAbs) {
      this.value = this.maxAbs;
      if (this.velocity > 0) this.velocity = 0;
    } else if (this.value < -this.maxAbs) {
      this.value = -this.maxAbs;
      if (this.velocity < 0) this.velocity = 0;
    }
    return this.value;
  }

  impulse(deltaVel: number): void {
    this.velocity = Math.max(-this.maxAbs * 12, Math.min(this.maxAbs * 12, this.velocity + deltaVel));
  }

  reset(val = 0): void {
    this.value = val;
    this.velocity = 0;
  }
}

/**
 * 2-stage coupled spring chain (root + tip follow-through) for silky S-curve hair waves
 * and true delayed pendulum follow-through on earrings & side hair locks.
 */
export class SpringChain2 {
  readonly root: SpringDamper;
  readonly tip: SpringDamper;

  constructor(
    rootOmega: number,
    rootDamping: number,
    tipOmega: number,
    tipDamping: number,
    maxAbs = 1.4,
  ) {
    this.root = new SpringDamper(rootOmega, rootDamping, maxAbs);
    this.tip = new SpringDamper(tipOmega, tipDamping, maxAbs);
  }

  step(target: number, dt: number): { root: number; tip: number; wave: number } {
    const r = this.root.step(target, dt);
    // Tip follows root with distinct mass lag + velocity kick so motion settles ~0.18s AFTER head stops!
    const t = this.tip.step(r * 1.12 + this.root.velocity * 0.085, dt);
    return { root: r, tip: t, wave: t - r };
  }

  impulse(deltaVel: number): void {
    this.root.impulse(deltaVel);
    this.tip.impulse(deltaVel * 0.55);
  }

  reset(val = 0): void {
    this.root.reset(val);
    this.tip.reset(val);
  }
}

/**
 * 3-stage hierarchical coupled spring chain (Joint 1 -> Joint 2 -> Joint 3)
 * for multi-link articulated accessories such as 3-joint dangling earrings.
 * Motion propagates down the chain with progressively longer follow-through lag.
 */
export class SpringChain3 {
  readonly j1: SpringDamper;
  readonly j2: SpringDamper;
  readonly j3: SpringDamper;

  constructor(
    omega1: number,
    damp1: number,
    omega2: number,
    damp2: number,
    omega3: number,
    damp3: number,
    maxAbs = 1.6,
  ) {
    this.j1 = new SpringDamper(omega1, damp1, maxAbs);
    this.j2 = new SpringDamper(omega2, damp2, maxAbs);
    this.j3 = new SpringDamper(omega3, damp3, maxAbs);
  }

  step(target: number, dt: number): { j1: number; j2: number; j3: number; bend2: number; bend3: number } {
    const a1 = this.j1.step(target, dt);
    const a2 = this.j2.step(a1 * 1.08 + this.j1.velocity * 0.085, dt);
    const a3 = this.j3.step(a2 * 1.12 + this.j2.velocity * 0.095, dt);
    return {
      j1: a1,
      j2: a2,
      j3: a3,
      bend2: a2 - a1,
      bend3: a3 - a2,
    };
  }

  impulse(deltaVel: number): void {
    this.j1.impulse(deltaVel);
    this.j2.impulse(deltaVel * 0.6);
    this.j3.impulse(deltaVel * 0.35);
  }

  reset(val = 0): void {
    this.j1.reset(val);
    this.j2.reset(val);
    this.j3.reset(val);
  }
}

export interface MicroMotionOutput {
  breath: number;           // -1..1 (4.1s prime-period organic breathing + deep breath blend)
  deepBreath: number;       // -1..1 (~23s slow deep sigh/breath + post-speech exhale)
  blinkFactor: number;      // 0..1 (1 = open, 0 = closed)
  blinkClose: number;       // 0..1 (1 - blinkFactor, drives coupled eyebrow dip & bang rustle)
  irisJelly: number;        // anisotropic pupil squash/stretch wobble on blink-open & gaze snaps (-1..1)
  idleYaw: number;          // never-stopping prime-period drift + speech phrasing
  idlePitch: number;        // never-stopping prime-period drift + speech accent nods
  idleRoll: number;         // never-stopping prime-period drift + speech tilts
  gazeFollowYaw: number;    // delayed head yaw follow-through (~100-140ms after eyeball gaze)
  gazeFollowPitch: number;  // delayed head pitch follow-through
  gazeFollowRoll: number;   // subtle head roll tilt during thinking / reading / peeking
  camZoomOffset: number;    // virtual camera Z offset (-0.018..+0.045) for subtle lean-in / pull-back
  camDropY: number;         // subtle center-of-gravity drop (0..+12px, strictly >= 0)
  eyeVitality: number;      // -1..+1 eye highlight sparkle vs shadow dimming cue
  rimBoost: number;         // 0..1 right-side ambient rim light boost (chat reading / warm smile)
  bodyLeanX: number;        // 6.7s prime-period torso weight shift
  bodyBounceY: number;      // reaction bounce + speech emphasis bounce
  speechBrowAccent: number; // 0..1 subtle eyebrow lift on syllable RMS peaks!
  speechWidthMod: number;   // -0.15..0.15 organic vowel width micro-variation
  saccadeX: number;
  saccadeY: number;
  sparklePhase: number;
  anticipationLift: number;    // 60-80ms micro-inhale chest/shoulder lift before big expressions
  anticipationEyeOpen: number; // brief micro-widen right before joy/surprise settle
  asymBrow: number;            // subtle slow organic L/R brow height asymmetry
  asymMouth: number;           // subtle slow organic L/R mouth-corner asymmetry
}

export interface MicroMotionContext {
  mouthOpen: number;
  targetYaw: number;
  targetLookX: number;
  targetLookY: number;
  gazeMode?: GazeMode;
  preset?: EmotionPresetName;
  cheekBlush?: number;
  eyeSmile?: number;
  browY?: number;
  browAngle?: number;
  mouthForm?: number;
  eyeOpen?: number;
}

type ActiveGazeMode = Exclude<GazeMode, 'auto'>;

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

/**
 * Pro Live2D-style Living Motion Grammar Engine (v3):
 * 1) Never-stopping prime-ratio asynchronous idle waves + ~23s slow deep breath & post-speech exhale
 * 2) Intentional 5-mode Gaze State Machine (camera / listen / think / chat_read / peek_shy)
 *    with ~100-140ms delayed head follow-through and blink-coupled gaze returns
 * 3) Anisotropic "pupil jelly" bounce on blink-open & rapid gaze snaps
 * 4) Speech RMS peak coupling -> conversational micro-nods, eyebrow emphasis, & post-speech settle
 */
export class MicroMotionController {
  private readonly rng = new SeededPrng(20261219);
  private t = 0;
  private blinkWait = 2.9;
  private blinkElapsed = -1;
  private blinkCooldown = 0;

  // Intentional Gaze State Machine fields
  private activeGazeMode: ActiveGazeMode = 'listen';
  private gazeWait = 0.85;
  private gazeStep = 0;
  private gazeSubPhase = false;
  private gazeThinkDir = 1;
  private speechPhraseTimer = 2.4;
  private speechGlanceBackTimer = 0;
  private postSpeechTimer = 0;
  private prevSpeechEnergy = 0;
  private wasTalking = false;
  private saccadeTargetX = 0;
  private saccadeTargetY = 0;
  private saccadeX = 0;
  private saccadeY = 0;

  private prevTargetYaw = 0;
  private prevTargetLookX = 0;
  private prevTargetLookY = 0;
  private prevMouthOpen = 0;
  private speechEnergy = 0;
  private speechPhase = 0;

  private readonly bounceSpring = new SpringDamper(8.6, 0.52, 1.5);
  private readonly irisJellySpring = new SpringDamper(21.0, 0.38, 1.0);
  private readonly speechNodSpring = new SpringDamper(11.0, 0.56, 1.0);
  private readonly speechBrowSpring = new SpringDamper(13.5, 0.60, 1.0);
  private readonly anticipationSpring = new SpringDamper(24.0, 0.72, 1.0);

  // Delayed eye-to-head follow-through springs (~100-140ms lag behind eyeball movement!)
  private readonly gazeHeadYawSpring = new SpringDamper(4.2, 0.74, 0.40);
  private readonly gazeHeadPitchSpring = new SpringDamper(4.5, 0.76, 0.30);
  private readonly gazeHeadRollSpring = new SpringDamper(3.8, 0.78, 0.25);

  private wasBlinkClosed = false;

  resetSeed(seed = 20261219): void {
    this.rng.reset(seed);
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

  resetGaze(): void {
    this.saccadeTargetX = 0;
    this.saccadeTargetY = 0;
    this.saccadeX = 0;
    this.saccadeY = 0;
    this.gazeWait = 0.9;
    this.gazeStep = 0;
    this.gazeSubPhase = false;
    this.speechGlanceBackTimer = 0;
    this.postSpeechTimer = 0;
    this.gazeHeadYawSpring.reset(0);
    this.gazeHeadPitchSpring.reset(0);
    this.gazeHeadRollSpring.reset(0);
  }

  triggerBlink(probability = 1.0, minCooldown = 0.35): void {
    this.requestBlink(probability, minCooldown);
  }

  private requestBlink(probability: number, minCooldown = 0.55): void {
    if (this.blinkElapsed < 0 && this.blinkCooldown <= 0 && this.rng.next() < probability) {
      this.blinkElapsed = 0;
      this.blinkWait = 2.4 + this.rng.next() * 2.8;
      this.blinkCooldown = Math.max(0.45, minCooldown);
    }
  }

  private resolveGazeMode(ctx?: MicroMotionContext): ActiveGazeMode {
    const requested = ctx?.gazeMode ?? 'auto';
    if (requested !== 'auto') return requested;

    const tLookX = ctx?.targetLookX ?? 0;
    const preset = ctx?.preset;
    const browAngle = ctx?.browAngle ?? 0;

    if (Math.abs(tLookX) >= 0.45) return 'chat_read';
    if (preset === 'shy' || preset === 'tease' || preset === 'allure') return 'peek_shy';
    if (preset === 'troubled' || browAngle < -0.35) return 'think';

    if (this.speechEnergy > 0.35) {
      return this.speechGlanceBackTimer > 0 ? 'think' : 'camera';
    }
    if (this.speechGlanceBackTimer > 0) return 'think';
    return 'listen';
  }

  private stepGazeStateMachine(
    h: number,
    mode: ActiveGazeMode,
    mouthRise: number,
    mOpen: number,
    ctx?: MicroMotionContext,
  ): { followYawTarget: number; followPitchTarget: number; followRollTarget: number } {
    const tLookX = ctx?.targetLookX ?? 0;
    const tLookY = ctx?.targetLookY ?? 0;
    const browAngle = ctx?.browAngle ?? 0;
    const mouthForm = ctx?.mouthForm ?? 0;

    const modeChanged = mode !== this.activeGazeMode;
    if (modeChanged) {
      const prevMode = this.activeGazeMode;
      this.activeGazeMode = mode;
      this.gazeStep = 0;
      this.gazeSubPhase = false;
      this.gazeWait = 0;

      // Returning from reading/thinking to camera naturally triggers a blink!
      if ((prevMode === 'chat_read' || prevMode === 'think') && mode === 'camera') {
        this.requestBlink(0.85, 0.55);
      }
      if (mode === 'think') {
        this.gazeThinkDir = tLookX < -0.05 ? -1 : tLookX > 0.05 ? 1 : this.rng.next() < 0.5 ? -1 : 1;
      }
    }

    // Phrase-level brief thinking glance during long utterances
    if (this.speechEnergy > 0.35 && (ctx?.gazeMode ?? 'auto') === 'auto') {
      if (this.speechGlanceBackTimer > 0) {
        this.speechGlanceBackTimer -= h;
        if (this.speechGlanceBackTimer <= 0) {
          this.requestBlink(0.75, 0.55);
        }
      } else {
        this.speechPhraseTimer -= h;
        if (this.speechPhraseTimer <= 0) {
          this.speechGlanceBackTimer = 0.55 + this.rng.next() * 0.35;
          this.speechPhraseTimer = 2.2 + this.rng.next() * 1.6;
          this.gazeThinkDir = this.rng.next() < 0.5 ? -1 : 1;
        }
      }
    } else if (this.speechGlanceBackTimer > 0) {
      this.speechGlanceBackTimer = Math.max(0, this.speechGlanceBackTimer - h);
    }

    // On strong syllable onset while thinking, snap gaze cleanly back to camera!
    if (mode === 'think' && mouthRise > 1.5 && mOpen > 0.22 && this.speechGlanceBackTimer > 0) {
      this.speechGlanceBackTimer = 0;
      this.requestBlink(0.8, 0.5);
      this.irisJellySpring.impulse(4.8);
    }

    let followYawTarget = 0;
    let followPitchTarget = 0;
    let followRollTarget = 0;

    this.gazeWait -= h;

    if (mode === 'chat_read') {
      // Base reading gaze on right comment pane if targetLookX is neutral
      const baseOffX = Math.abs(tLookX) >= 0.40 ? 0 : 0.68;
      const baseOffY = Math.abs(tLookX) >= 0.40 ? 0 : 0.10;
      const readDir = Math.abs(tLookX) >= 0.40 ? Math.sign(tLookX) : 1;

      if (this.gazeWait <= 0) {
        const pattern = this.gazeStep % 4;
        this.gazeStep++;
        if (pattern === 0) {
          this.saccadeTargetX = baseOffX - 0.08 * readDir;
          this.saccadeTargetY = baseOffY + 0.02;
          this.gazeWait = 0.32 + this.rng.next() * 0.12;
        } else if (pattern === 1) {
          this.saccadeTargetX = baseOffX + 0.085 * readDir;
          this.saccadeTargetY = baseOffY + 0.01;
          this.gazeWait = 0.28 + this.rng.next() * 0.14;
        } else if (pattern === 2) {
          this.saccadeTargetX = baseOffX - 0.04 * readDir;
          this.saccadeTargetY = baseOffY - 0.04;
          this.speechNodSpring.impulse(1.8); // subtle comprehension nod while scanning
          this.gazeWait = 0.34 + this.rng.next() * 0.12;
        } else {
          this.saccadeTargetX = baseOffX + 0.06 * readDir;
          this.saccadeTargetY = baseOffY - 0.03;
          this.gazeWait = 0.36 + this.rng.next() * 0.14;
        }
      }
      followYawTarget = readDir * 0.22;
      followPitchTarget = 0.03;
      followRollTarget = -readDir * 0.04;
    } else if (mode === 'think') {
      const downcast = mouthForm < -0.3 && browAngle < -0.25;
      const halfLid = (ctx?.eyeOpen ?? 1) < 0.86;
      const dir = this.gazeThinkDir;
      if (this.gazeWait <= 0) {
        const magX = 0.30 + this.rng.next() * 0.14;
        if (downcast) {
          this.saccadeTargetX = dir * magX * 0.65;
          this.saccadeTargetY = -(0.22 + this.rng.next() * 0.12);
        } else if (halfLid) {
          this.saccadeTargetX = dir * magX;
          this.saccadeTargetY = -0.06 + this.rng.next() * 0.08;
        } else {
          this.saccadeTargetX = dir * magX;
          this.saccadeTargetY = 0.16 + this.rng.next() * 0.10;
        }
        this.gazeWait = 0.85 + this.rng.next() * 0.75;
      }
      followYawTarget = clamp(this.saccadeTargetX * 0.34, -0.18, 0.18);
      followPitchTarget = clamp(this.saccadeTargetY * 0.32, -0.14, 0.12);
      followRollTarget = dir * (downcast ? 0.09 : -0.08);
    } else if (mode === 'peek_shy') {
      // Base averted pose + brief 0.28-0.42s peek-backs straight toward camera!
      const hasAverted = Math.hypot(tLookX, tLookY) >= 0.14;
      const baseX = hasAverted ? tLookX : 0.34;
      const baseY = hasAverted ? tLookY : -0.06;

      if (this.gazeWait <= 0) {
        this.gazeSubPhase = !this.gazeSubPhase;
        if (this.gazeSubPhase) {
          // Peek back toward viewer!
          this.saccadeTargetX = hasAverted ? -tLookX * 0.78 : -0.02;
          this.saccadeTargetY = hasAverted ? -tLookY * 0.65 : 0.03;
          this.gazeWait = 0.28 + this.rng.next() * 0.14;
          this.irisJellySpring.impulse(3.2);
        } else {
          // Shyly avert gaze again
          this.saccadeTargetX = hasAverted ? (this.rng.next() - 0.5) * 0.05 : baseX * 0.85;
          this.saccadeTargetY = hasAverted ? (this.rng.next() - 0.5) * 0.04 : baseY;
          this.gazeWait = 0.95 + this.rng.next() * 0.70;
          this.requestBlink(0.32, 0.75);
        }
      }
      followYawTarget = this.gazeSubPhase ? -Math.sign(baseX) * 0.04 : Math.sign(baseX) * 0.06;
      followPitchTarget = this.gazeSubPhase ? 0.03 : -0.03;
      followRollTarget = this.gazeSubPhase ? 0.05 : -0.02;
    } else if (mode === 'listen') {
      // Gentle attentive triangle gaze: left eye -> right eye -> mouth -> brief side drift -> nod & return
      if (this.gazeWait <= 0) {
        const phase = this.gazeStep % 5;
        this.gazeStep++;
        if (phase === 0) {
          this.saccadeTargetX = -0.04;
          this.saccadeTargetY = 0.02;
          this.gazeWait = 0.9 + this.rng.next() * 0.6;
        } else if (phase === 1) {
          this.saccadeTargetX = 0.04;
          this.saccadeTargetY = 0.02;
          this.gazeWait = 0.8 + this.rng.next() * 0.6;
        } else if (phase === 2) {
          this.saccadeTargetX = 0.0;
          this.saccadeTargetY = -0.09;
          this.gazeWait = 0.75 + this.rng.next() * 0.5;
        } else if (phase === 3) {
          const d = this.rng.next() < 0.5 ? -1 : 1;
          this.saccadeTargetX = d * 0.20;
          this.saccadeTargetY = 0.06;
          this.gazeWait = 0.65 + this.rng.next() * 0.25;
        } else {
          this.saccadeTargetX = (this.rng.next() - 0.5) * 0.04;
          this.saccadeTargetY = 0.02;
          this.speechNodSpring.impulse(2.2); // gentle listening acknowledgment nod!
          this.gazeWait = 1.0 + this.rng.next() * 0.7;
        }
      }
      followYawTarget = this.saccadeTargetX * 0.25;
      followPitchTarget = this.saccadeTargetY * 0.22;
      followRollTarget = this.gazeStep % 5 === 4 ? 0.04 : 0;
    } else {
      // 'camera': lively conversational eye-contact (subtle L/R eye hops, brief speech flicks, return jelly)
      if (this.gazeWait <= 0) {
        const phase = this.gazeStep % 5;
        this.gazeStep++;
        if (phase === 0) {
          this.saccadeTargetX = -0.085;
          this.saccadeTargetY = 0.025;
          this.gazeWait = 0.55 + this.rng.next() * 0.40;
        } else if (phase === 1) {
          this.saccadeTargetX = 0.085;
          this.saccadeTargetY = 0.020;
          this.gazeWait = 0.50 + this.rng.next() * 0.40;
        } else if (phase === 2) {
          if (this.speechEnergy > 0.25) {
            const d = this.rng.next() < 0.5 ? -1 : 1;
            this.saccadeTargetX = d * 0.14;
            this.saccadeTargetY = -0.04;
            this.gazeWait = 0.36 + this.rng.next() * 0.22;
          } else {
            this.saccadeTargetX = 0;
            this.saccadeTargetY = -0.06;
            this.gazeWait = 0.55 + this.rng.next() * 0.35;
          }
        } else if (phase === 3) {
          this.saccadeTargetX = (this.rng.next() - 0.5) * 0.05;
          this.saccadeTargetY = 0.02;
          this.gazeWait = 0.65 + this.rng.next() * 0.45;
          this.irisJellySpring.impulse(1.8);
        } else if (this.speechEnergy > 0.25) {
          const d = this.rng.next() < 0.5 ? -1 : 1;
          this.saccadeTargetX = d * 0.18;
          this.saccadeTargetY = 0.03;
          this.gazeWait = 0.30 + this.rng.next() * 0.18;
        } else {
          this.saccadeTargetX = (this.rng.next() - 0.5) * 0.07;
          this.saccadeTargetY = 0.01;
          this.gazeWait = 0.65 + this.rng.next() * 0.45;
        }
      }
      followYawTarget = this.saccadeTargetX * 0.28;
      followPitchTarget = this.saccadeTargetY * 0.25;
      followRollTarget = -this.saccadeTargetX * 0.14;
    }

    return { followYawTarget, followPitchTarget, followRollTarget };
  }

  step(dt: number, enabled = true, ctx?: MicroMotionContext): MicroMotionOutput {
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
      };
    }

    const h = Math.min(Math.max(dt, 1e-4), 0.05);
    this.t += h;
    this.blinkCooldown = Math.max(0, this.blinkCooldown - h);

    // 1) Prime-period asynchronous breathing (4.1s) + ~23s slow deep breath overlay!
    const bPhase = (this.t * Math.PI * 2) / 4.1;
    const baseBreath = Math.sin(bPhase) * 0.84 + Math.sin(bPhase * 2 - 0.75) * 0.16;
    const deepCycle = (this.t * Math.PI * 2) / 23.0;
    const deepPulse = Math.pow(Math.max(0, Math.sin(deepCycle - 0.6)), 3.0);

    // 2) Detect gaze/head shifts -> turn-coupled reflexive blink & pupil jelly wobble
    const tYaw = ctx?.targetYaw ?? 0;
    const tLookX = ctx?.targetLookX ?? 0;
    const tLookY = ctx?.targetLookY ?? 0;
    const yawDelta = Math.abs(tYaw - this.prevTargetYaw);
    const gazeJump = Math.hypot(tLookX - this.prevTargetLookX, tLookY - this.prevTargetLookY);
    const turnDelta = yawDelta + gazeJump * 0.65;
    this.prevTargetYaw = tYaw;
    this.prevTargetLookX = tLookX;
    this.prevTargetLookY = tLookY;

    if (gazeJump > 0.14) {
      this.irisJellySpring.impulse(Math.min(6.5, gazeJump * 9.5));
    }

    const turnBlinkProb = yawDelta > 0.34 ? 0.94 : 0.72;
    if (yawDelta > 0.22 || turnDelta > 0.26) {
      this.requestBlink(turnBlinkProb, 0.72);
    }

    // 3) Auto blink (2.5–5.2s interval, 65ms fast close, 35ms calm hold, 145ms elastic open + pupil jelly!)
    let blinkFactor = 1.0;
    if (this.blinkElapsed < 0) {
      this.blinkWait -= h;
      if (this.blinkWait <= 0) {
        this.blinkElapsed = 0;
        this.blinkWait = 2.5 + this.rng.next() * 2.8;
        this.blinkCooldown = 0.75;
      }
    } else {
      this.blinkElapsed += h;
      const e = this.blinkElapsed;
      if (e < 0.065) {
        const u = e / 0.065;
        blinkFactor = 1.0 - u * u;
      } else if (e < 0.10) {
        blinkFactor = 0.0;
        this.wasBlinkClosed = true;
      } else if (e < 0.245) {
        if (this.wasBlinkClosed) {
          this.wasBlinkClosed = false;
          this.irisJellySpring.impulse(7.2);
        }
        const u = (e - 0.10) / 0.145;
        blinkFactor = u * u * (3 - 2 * u);
      } else {
        blinkFactor = 1.0;
        this.blinkElapsed = -1;
      }
    }
    const irisJelly = this.irisJellySpring.step(0, h);

    // 4) Speech RMS peak detection + post-speech settle exhale tracking
    const mOpen = ctx?.mouthOpen ?? 0;
    const mouthRise = Math.max(0, (mOpen - this.prevMouthOpen) / h);
    this.prevMouthOpen = mOpen;

    if (mouthRise > 1.8 && mOpen > 0.32) {
      this.speechNodSpring.impulse(Math.min(3.8, mouthRise * 0.65));
      this.speechBrowSpring.impulse(Math.min(4.5, mouthRise * 0.85));
    }
    const spLerp = 1 - Math.exp(-h * (mOpen > 0.08 ? 9.5 : 3.2));
    this.speechEnergy += (Math.min(1, mOpen * 1.45) - this.speechEnergy) * spLerp;
    this.speechPhase += h * (3.2 + this.speechEnergy * 2.8);

    if (this.speechEnergy > 0.28) this.wasTalking = true;
    if (this.wasTalking && this.prevSpeechEnergy >= 0.08 && this.speechEnergy < 0.08) {
      this.postSpeechTimer = 0.95; // gentle 0.95s post-speech exhale & relax settle!
      this.wasTalking = false;
    }
    this.prevSpeechEnergy = this.speechEnergy;
    let postExhale = 0;
    if (this.postSpeechTimer > 0) {
      this.postSpeechTimer = Math.max(0, this.postSpeechTimer - h);
      const u = this.postSpeechTimer / 0.95; // 1 -> 0
      postExhale = Math.sin(u * Math.PI);
    }

    const deepBreath = clamp(deepPulse * 0.85 - postExhale * 0.72, -1, 1);
    const breath = clamp(baseBreath * 0.88 + deepBreath * 0.32, -1, 1);

    // 5) Intentional 5-mode Gaze State Machine + delayed head follow-through
    const mode = this.resolveGazeMode(ctx);
    const followTargets = this.stepGazeStateMachine(h, mode, mouthRise, mOpen, ctx);

    const prevSacX = this.saccadeTargetX;
    const prevSacY = this.saccadeTargetY;
    const sacLerp = 1 - Math.exp(-h * (mode === 'peek_shy' && this.gazeSubPhase ? 24.0 : 18.0));
    const prevCurSacX = this.saccadeX;
    const prevCurSacY = this.saccadeY;
    this.saccadeX += (prevSacX - this.saccadeX) * sacLerp;
    this.saccadeY += (prevSacY - this.saccadeY) * sacLerp;
    const sacVel = Math.hypot(this.saccadeX - prevCurSacX, this.saccadeY - prevCurSacY) / h;
    if (sacVel > 2.2) {
      this.irisJellySpring.impulse(Math.min(3.4, sacVel * 0.55));
    }

    const gazeFollowYaw = this.gazeHeadYawSpring.step(followTargets.followYawTarget, h);
    const gazeFollowPitch = this.gazeHeadPitchSpring.step(followTargets.followPitchTarget, h);
    const gazeFollowRoll = this.gazeHeadRollSpring.step(followTargets.followRollTarget, h);

    // 6) Conversational micro-motion & prime-ratio asynchronous idle waves
    const speechNod = this.speechNodSpring.step(0, h);
    const speechBrowAccent = Math.max(0, Math.min(1, this.speechBrowSpring.step(this.speechEnergy * 0.22, h)));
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

    const idleYaw = 0.11 * Math.sin(w79) + 0.05 * Math.sin(w113 + 1.4) + talkYaw;
    const idlePitch = 0.068 * Math.sin(w53 + 0.7) + 0.042 * breath + talkNodPitch;
    const idleRoll = 0.105 * Math.sin(w53 + 2.1) + 0.048 * Math.sin(w67 + 0.4) + talkTiltRoll;

    const bodyLeanX = 0.36 * Math.sin(w67 + 0.5) + 0.15 * Math.sin(w113 + 2.0);
    const reactionBounce = this.bounceSpring.step(0, h);
    const anticipationVal = Math.max(0, this.anticipationSpring.step(0, h));
    const anticipationLift = anticipationVal * 0.45;
    const anticipationEyeOpen = anticipationVal * 0.055;
    const bodyBounceY =
      reactionBounce - anticipationLift * 0.55 + this.speechEnergy * 0.14 * Math.sin(this.speechPhase) + speechNod * 0.12;
    const sparklePhase = 0.5 + 0.5 * Math.sin((this.t * Math.PI * 2) / 2.3);

    // 7) Subtle virtual camera offset, drop, eye vitality, and ambient rim light cues
    const eyeSmile = ctx?.eyeSmile ?? 0;
    const blush = ctx?.cheekBlush ?? 0;
    const mouthForm = ctx?.mouthForm ?? 0;
    const browY = ctx?.browY ?? 0;
    const eyeOpen = ctx?.eyeOpen ?? 1;
    const preset = ctx?.preset;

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
      (mode === 'chat_read' ? 0.55 : 0) + eyeSmile * 0.35 + blush * 0.25 + (tLookX > 0.25 ? 0.25 : 0),
      0,
      1,
    );

    const asymBrow = 0.048 * Math.sin(this.t * 0.37 + 0.8) + 0.022 * Math.sin(this.t * 0.71 + 2.1);
    const asymMouth = 0.055 * Math.sin(this.t * 0.29 + 1.9);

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
      saccadeX: this.saccadeX,
      saccadeY: this.saccadeY,
      sparklePhase,
      anticipationLift,
      anticipationEyeOpen,
      asymBrow,
      asymMouth,
    };
  }
}
