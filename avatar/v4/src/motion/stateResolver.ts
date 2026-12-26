import { NEUTRAL_PARAMS } from '../presets';
import type { AvatarParams, ParamKey } from '../types';
import type { AvatarState, MotionProfile, ResolvedTargets, StageInput } from './types';

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = clamp((x - edge0) / Math.max(1e-6, edge1 - edge0), 0, 1);
  return t * t * (3 - 2 * t);
}

/**
 * Layer 1 — State & Target Resolver.
 * Resolves explicit 6-state machine:
 *   idle | listening | thinking | speaking | interrupted | cooldown
 * Guarantees speaking -> cooldown (300..600ms) -> idle/listening settle
 * and immediate interrupt override.
 */
export class StateResolver {
  private state: AvatarState = 'idle';
  private stateElapsedSec = 0;
  private cooldownDurationSec = 0.45;
  private speakingTailSnapshot: AvatarParams = { ...NEUTRAL_PARAMS };
  private lastEpoch = -1;
  private silenceHoldSec = 0;

  reset(initialTargets: AvatarParams = NEUTRAL_PARAMS): void {
    this.state = 'idle';
    this.stateElapsedSec = 0;
    this.cooldownDurationSec = 0.45;
    this.speakingTailSnapshot = { ...initialTargets };
    this.lastEpoch = -1;
    this.silenceHoldSec = 0;
  }

  getState(): AvatarState {
    return this.state;
  }

  resolve(dt: number, input: StageInput, profile: MotionProfile): ResolvedTargets {
    const h = Math.max(0, dt);
    const prevState = this.state;
    const cooldownSec = clamp(profile.states.cooldown_ms / 1000, 0.30, 0.60);
    const interruptHoldSec = clamp(profile.states.interrupted_hold_ms / 1000, 0.12, 0.80);

    const rms = typeof input.audio?.rms === 'number' && Number.isFinite(input.audio.rms) ? input.audio.rms : 0;
    const voiceActive = input.target.mouth_open >= 0.08 || rms >= 0.035;
    const preSpeechActive = Boolean(input.preSpeechCue || input.audio?.pre_speech_cue);

    if (voiceActive) {
      this.silenceHoldSec = 0;
    } else {
      this.silenceHoldSec += h;
    }

    let nextState: AvatarState = this.state;
    const explicit = input.explicitState;

    if (explicit === 'interrupted') {
      nextState = 'interrupted';
    } else if (this.state === 'interrupted') {
      // Hold interrupt reaction briefly unless speaking resumes explicitly
      if (explicit === 'speaking') {
        nextState = 'speaking';
      } else if (this.stateElapsedSec >= interruptHoldSec) {
        nextState = explicit ?? (voiceActive ? 'speaking' : input.gazeMode === 'think' ? 'thinking' : 'listening');
      }
    } else if (explicit === 'speaking') {
      nextState = 'speaking';
    } else if ((explicit === undefined && voiceActive) || (rms >= 0.035 && explicit !== 'thinking')) {
      nextState = 'speaking';
    } else if (this.state === 'speaking') {
      // Only enter cooldown once explicit speaking ends OR brief natural silence passes
      const endByExplicit = explicit !== undefined;
      const endBySilence = explicit === undefined && this.silenceHoldSec >= 0.12;
      if (endByExplicit || endBySilence) {
        this.speakingTailSnapshot = { ...input.target };
        this.cooldownDurationSec = cooldownSec;
        nextState = 'cooldown';
      }
    } else if (this.state === 'cooldown') {
      if (explicit === 'thinking' || explicit === 'listening' || explicit === 'idle') {
        // Let cooldown finish cleanly before settling into target resting state
        if (this.stateElapsedSec >= this.cooldownDurationSec) {
          nextState = explicit;
        }
      } else if (this.stateElapsedSec >= this.cooldownDurationSec) {
        if (input.gazeMode === 'think') nextState = 'thinking';
        else if (input.gazeMode === 'listen' || input.gazeMode === 'chat_read') nextState = 'listening';
        else nextState = 'idle';
      }
    } else if (explicit) {
      nextState = explicit;
    } else if (input.gazeMode === 'think') {
      nextState = 'thinking';
    } else if (input.gazeMode === 'listen' || input.gazeMode === 'chat_read') {
      nextState = 'listening';
    } else {
      nextState = 'idle';
    }

    const enteredCooldown = nextState === 'cooldown' && prevState !== 'cooldown';
    const enteredInterrupted = nextState === 'interrupted' && prevState !== 'interrupted';

    if (nextState !== prevState) {
      this.state = nextState;
      this.stateElapsedSec = 0;
    } else {
      this.stateElapsedSec += h;
    }

    // Track large emotion transition events
    let bigEmotionChange = false;
    if (input.transitionEpoch !== this.lastEpoch) {
      if (this.lastEpoch >= 0 && input.transitionMagnitude >= profile.bio_noise.blink.emotion_jump_threshold) {
        bigEmotionChange = true;
      }
      this.lastEpoch = input.transitionEpoch;
    }

    // Compute resolved target pose
    const outTargets: AvatarParams = { ...input.target };
    let cooldownProgress = 0;

    if (this.state === 'cooldown') {
      cooldownProgress = clamp(this.stateElapsedSec / Math.max(0.05, this.cooldownDurationSec), 0, 1);
      // Smoothly decay speaking posture & expression back toward resting target
      const decayFactor = (1 - smoothstep(0, 1, cooldownProgress)) * clamp(profile.states.cooldown_posture_decay, 0, 1);
      const blendKeys: ParamKey[] = [
        'head_yaw',
        'head_pitch',
        'head_roll',
        'eye_smile',
        'brow_l_y',
        'brow_r_y',
        'brow_l_angle',
        'brow_r_angle',
        'mouth_form',
        'cheek_blush',
      ];
      for (const k of blendKeys) {
        outTargets[k] = input.target[k] + (this.speakingTailSnapshot[k] - input.target[k]) * decayFactor;
      }
      // Always close mouth gently during cooldown
      outTargets.mouth_open = Math.min(outTargets.mouth_open, 0.02 * (1 - cooldownProgress));
    } else if (this.state === 'interrupted') {
      // Crisp alert reaction: eyes snap toward camera, slight open & brow lift, halt mouth cleanly
      const u = smoothstep(0, 0.09, this.stateElapsedSec);
      outTargets.eye_look_x = outTargets.eye_look_x * (1 - 0.85 * u);
      outTargets.eye_look_y = outTargets.eye_look_y * (1 - 0.75 * u) + 0.05 * u;
      outTargets.eye_open_l = Math.max(outTargets.eye_open_l, 1.06);
      outTargets.eye_open_r = Math.max(outTargets.eye_open_r, 1.06);
      outTargets.brow_l_y = clamp(outTargets.brow_l_y + 0.14 * u, -0.8, 0.92);
      outTargets.brow_r_y = clamp(outTargets.brow_r_y + 0.14 * u, -0.8, 0.92);
      outTargets.mouth_open = Math.min(outTargets.mouth_open, 0.04);
    }

    return {
      state: this.state,
      prevState,
      stateElapsedSec: this.stateElapsedSec,
      cooldownProgress,
      enteredCooldown,
      enteredInterrupted,
      bigEmotionChange,
      preSpeechActive,
      targets: outTargets,
      transitionEpoch: input.transitionEpoch,
      transitionMs: input.transitionMs,
    };
  }
}
