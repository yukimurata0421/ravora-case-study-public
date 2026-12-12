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

export interface MicroMotionOutput {
  breath: number;        // -1..1 (4.1s prime-period organic breathing)
  blinkFactor: number;   // 0..1 (1 = open, 0 = closed)
  blinkClose: number;    // 0..1 (1 - blinkFactor, drives coupled eyebrow dip & bang rustle)
  irisJelly: number;     // anisotropic pupil squash/stretch wobble on blink-open & gaze snaps (-1..1)
  idleYaw: number;       // never-stopping prime-period drift + speech phrasing
  idlePitch: number;     // never-stopping prime-period drift + speech accent nods
  idleRoll: number;      // never-stopping prime-period drift + speech tilts
  bodyLeanX: number;     // 6.7s prime-period torso weight shift
  bodyBounceY: number;   // reaction bounce + speech emphasis bounce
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
}

/**
 * Pro Live2D-style Living Motion Grammar Engine:
 * 1) Never-stopping prime-ratio asynchronous idle waves (4.1s breath, 6.7s body sway, 5.3s roll, 7.9s yaw)
 * 2) Reflexive gaze/turn-coupled blinks + blink-to-brow & blink-to-bang coupling
 * 3) Anisotropic "pupil jelly" bounce on blink-open & rapid gaze snaps
 * 4) Speech RMS peak detection -> coupled conversational micro-nods & eyebrow emphasis accents
 */
export class MicroMotionController {
  private t = 0;
  private blinkWait = 2.9;
  private blinkElapsed = -1;
  private blinkCooldown = 0;
  private saccadeWait = 1.4;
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
  private wasBlinkClosed = false;

  triggerReaction(kind: 'joy' | 'surprise' | 'soft_settle' | 'tease' | 'nod'): void {
    if (kind === 'joy') {
      this.anticipationSpring.impulse(9.5); // ~70ms inhale lift anticipation!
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

  step(dt: number, enabled = true, ctx?: MicroMotionContext): MicroMotionOutput {
    if (!enabled) {
      return {
        breath: 0,
        blinkFactor: 1,
        blinkClose: 0,
        irisJelly: 0,
        idleYaw: 0,
        idlePitch: 0,
        idleRoll: 0,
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

    // 1) Prime-period asynchronous breathing (4.1s cycle, gentle inhale + poised exhale — NEVER stops!)
    const bPhase = (this.t * Math.PI * 2) / 4.1;
    const breath = Math.sin(bPhase) * 0.84 + Math.sin(bPhase * 2 - 0.75) * 0.16;

    // 2) Detect gaze/head shifts -> trigger turn-coupled reflexive blink & pupil jelly wobble!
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

    // Natural "turn-coupled blink" when head turns sharply (eliminates robotic servo-motor feel!)
    const turnBlinkProb = yawDelta > 0.34 ? 0.94 : 0.72;
    if (this.blinkElapsed < 0 && this.blinkCooldown <= 0 && (yawDelta > 0.22 || turnDelta > 0.26) && Math.random() < turnBlinkProb) {
      this.blinkElapsed = 0;
      this.blinkWait = 2.4 + Math.random() * 2.8;
      this.blinkCooldown = 0.72;
    }

    // 3) Auto blink (2.5–5.2s interval, 65ms fast close, 35ms calm hold, 145ms elastic open + pupil jelly!)
    let blinkFactor = 1.0;
    if (this.blinkElapsed < 0) {
      this.blinkWait -= h;
      if (this.blinkWait <= 0) {
        this.blinkElapsed = 0;
        this.blinkWait = 2.5 + Math.random() * 2.8;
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
          // Pro Live2D pupil jelly impulse right as eye opens (0 -> 1)!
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

    // 4) Expressive micro-saccades + natural conversational gaze play!
    // While speaking, occasionally glance briefly aside/up-aside as if thinking, then return to camera!
    this.saccadeWait -= h;
    if (this.saccadeWait <= 0) {
      const talking = this.speechEnergy > 0.22;
      const lookCamera = Math.random() < (talking ? 0.48 : 0.62);
      const nextX = lookCamera
        ? (Math.random() - 0.5) * 0.08
        : (Math.random() < 0.5 ? -1 : 1) * (talking ? 0.28 + Math.random() * 0.24 : 0.14 + Math.random() * 0.22);
      const nextY = lookCamera
        ? (Math.random() - 0.5) * 0.05
        : (Math.random() - 0.42) * (talking ? 0.28 : 0.20);
      const sacJump = Math.hypot(nextX - this.saccadeTargetX, nextY - this.saccadeTargetY);
      if (sacJump > 0.12) {
        this.irisJellySpring.impulse(Math.min(4.6, sacJump * 8.2));
      }
      this.saccadeTargetX = nextX;
      this.saccadeTargetY = nextY;
      this.saccadeWait = lookCamera
        ? (talking ? 1.1 + Math.random() * 1.5 : 1.6 + Math.random() * 2.2)
        : (talking ? 0.55 + Math.random() * 0.75 : 0.75 + Math.random() * 1.3);
    }
    const sacLerp = 1 - Math.exp(-h * 18.0);
    this.saccadeX += (this.saccadeTargetX - this.saccadeX) * sacLerp;
    this.saccadeY += (this.saccadeTargetY - this.saccadeY) * sacLerp;

    // 5) Speech RMS peak coupling -> head accent nods + eyebrow accent lifts + organic mouth width wave!
    const mOpen = ctx?.mouthOpen ?? 0;
    const mouthRise = Math.max(0, (mOpen - this.prevMouthOpen) / h);
    this.prevMouthOpen = mOpen;

    if (mouthRise > 1.8 && mOpen > 0.32) {
      // Syllable RMS peak! Trigger subtle natural head nod + brief eyebrow accent lift
      this.speechNodSpring.impulse(Math.min(3.8, mouthRise * 0.65));
      this.speechBrowSpring.impulse(Math.min(4.5, mouthRise * 0.85));
    }
    const spLerp = 1 - Math.exp(-h * (mOpen > 0.08 ? 9.5 : 3.2));
    this.speechEnergy += (Math.min(1, mOpen * 1.45) - this.speechEnergy) * spLerp;
    this.speechPhase += h * (3.2 + this.speechEnergy * 2.8);

    const speechNod = this.speechNodSpring.step(0, h);
    const speechBrowAccent = Math.max(0, Math.min(1, this.speechBrowSpring.step(this.speechEnergy * 0.22, h)));
    const speechWidthMod = this.speechEnergy * 0.12 * Math.sin(this.speechPhase * 1.35);

    const talkNodPitch =
      -speechNod * 0.11 +
      this.speechEnergy * (0.11 * Math.sin(this.speechPhase) + 0.045 * Math.cos(this.speechPhase * 1.7));
    const talkTiltRoll = this.speechEnergy * 0.12 * Math.sin(this.speechPhase * 0.62 + 0.9);
    const talkYaw = this.speechEnergy * 0.085 * Math.sin(this.speechPhase * 0.44 + 2.1);

    // 6) Prime-ratio asynchronous idle waves (4.1s, 5.3s, 6.7s, 7.9s, 11.3s — ZERO static frames ever!)
    const w53 = (this.t * Math.PI * 2) / 5.3;
    const w67 = (this.t * Math.PI * 2) / 6.7;
    const w79 = (this.t * Math.PI * 2) / 7.9;
    const w113 = (this.t * Math.PI * 2) / 11.3;

    const idleYaw = 0.11 * Math.sin(w79) + 0.05 * Math.sin(w113 + 1.4) + talkYaw;
    const idlePitch = 0.068 * Math.sin(w53 + 0.7) + 0.042 * breath + talkNodPitch;
    const idleRoll = 0.105 * Math.sin(w53 + 2.1) + 0.048 * Math.sin(w67 + 0.4) + talkTiltRoll;

    const bodyLeanX = 0.34 * Math.sin(w67 + 0.5) + 0.14 * Math.sin(w113 + 2.0);
    const reactionBounce = this.bounceSpring.step(0, h);
    const anticipationVal = Math.max(0, this.anticipationSpring.step(0, h));
    const anticipationLift = anticipationVal * 0.45;
    const anticipationEyeOpen = anticipationVal * 0.055;
    const bodyBounceY =
      reactionBounce - anticipationLift * 0.55 + this.speechEnergy * 0.14 * Math.sin(this.speechPhase) + speechNod * 0.12;
    const sparklePhase = 0.5 + 0.5 * Math.sin((this.t * Math.PI * 2) / 2.3);

    // Subtle slow non-periodic organic asymmetry (never mirror-flipped robotic symmetry!)
    const asymBrow = 0.048 * Math.sin(this.t * 0.37 + 0.8) + 0.022 * Math.sin(this.t * 0.71 + 2.1);
    const asymMouth = 0.055 * Math.sin(this.t * 0.29 + 1.9);

    return {
      breath,
      blinkFactor,
      blinkClose: 1 - blinkFactor,
      irisJelly,
      idleYaw,
      idlePitch,
      idleRoll,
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
