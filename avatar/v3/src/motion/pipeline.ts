import { NEUTRAL_PARAMS } from '../presets';
import type { AvatarParams } from '../types';
import { AudioActingLayer } from './audioActing';
import { BioNoiseLayer } from './bioNoise';
import { HardClampGuard } from './hardClamp';
import { DEFAULT_MOTION_PROFILE, mergeMotionProfile } from './profile';
import { StateResolver } from './stateResolver';
import { TemporalSolver } from './temporalSolver';
import type { AudioActingDelta, ClampTelemetry, MotionFrame, MotionProfile, StageInput } from './types';

function zeroAudioDelta(): AudioActingDelta {
  return {
    browYOffset: 0,
    headPitchOffset: 0,
    inhaleBoost: 0,
    cheekLift: 0,
    jawCouplingDy: 0,
  };
}

/**
 * Deterministic 5-layer evaluation pipeline (PixiJS-free):
 *   1. StateResolver       (idle/listening/thinking/speaking/interrupted/cooldown)
 *   2. TemporalSolver      (async per-channel delays + 2nd-order springs + phase cohesion)
 *   3. BioNoiseLayer       (asymmetric breathing + event-driven cognitive blink + seeded gaze)
 *   4. AudioActingHook     (zeroed in Phase 2; full micro-acting implemented in Phase 3)
 *   5. HardClampGuard      (NaN/Inf sanitization + single-axis & combined hard limits)
 */
export class MotionPipeline {
  private profile: MotionProfile;
  private readonly stateResolver = new StateResolver();
  private readonly temporalSolver: TemporalSolver;
  private readonly bioNoise: BioNoiseLayer;
  private readonly audioActing = new AudioActingLayer();
  private readonly hardClamp = new HardClampGuard();

  private simTimeSec = 0;
  private frameCount = 0;
  private lastTelemetry: ClampTelemetry = {
    state: 'idle',
    simTimeSec: 0,
    frameCount: 0,
    activeGazeMode: 'listen',
    totalClamps: 0,
    lastFrameClamps: 0,
    nanGuards: 0,
    clampedKeys: [],
    blinkCount: 0,
    lastBlinkReason: 'none',
  };

  constructor(profile: MotionProfile = DEFAULT_MOTION_PROFILE) {
    this.profile = mergeMotionProfile(DEFAULT_MOTION_PROFILE, profile);
    this.temporalSolver = new TemporalSolver(this.profile);
    this.bioNoise = new BioNoiseLayer(this.profile.seed);
  }

  getProfile(): MotionProfile {
    return this.profile;
  }

  setProfile(patch: Partial<MotionProfile>): void {
    const prevSeed = this.profile.seed;
    this.profile = mergeMotionProfile(this.profile, patch);
    if (typeof patch.seed === 'number' && Number.isFinite(patch.seed) && patch.seed !== prevSeed) {
      this.bioNoise.reset(this.profile.seed, this.profile);
    }
  }

  reset(seed?: number, initial: AvatarParams = NEUTRAL_PARAMS): void {
    if (typeof seed === 'number' && Number.isFinite(seed)) {
      this.profile = mergeMotionProfile(this.profile, { seed });
    }
    this.simTimeSec = 0;
    this.frameCount = 0;
    this.stateResolver.reset(initial);
    this.temporalSolver.reset(initial);
    this.bioNoise.reset(this.profile.seed, this.profile);
    this.audioActing.reset();
    this.hardClamp.reset();
    this.lastTelemetry = {
      state: 'idle',
      simTimeSec: 0,
      frameCount: 0,
      activeGazeMode: this.bioNoise.getActiveGazeMode(),
      totalClamps: 0,
      lastFrameClamps: 0,
      nanGuards: 0,
      clampedKeys: [],
      blinkCount: 0,
      lastBlinkReason: 'none',
    };
  }

  snap(values: AvatarParams): void {
    this.temporalSolver.snap(values);
  }

  triggerReaction(kind: 'joy' | 'surprise' | 'soft_settle' | 'tease' | 'nod'): void {
    this.bioNoise.triggerReaction(kind);
  }

  triggerBlink(probability = 1.0, minCooldownSec?: number, reason = 'manual'): boolean {
    const cd = minCooldownSec ?? this.profile.bio_noise.blink.min_cooldown_ms / 1000;
    return this.bioNoise.triggerBlink(probability, cd, reason, this.profile);
  }

  getTelemetry(): ClampTelemetry {
    return { ...this.lastTelemetry, clampedKeys: [...this.lastTelemetry.clampedKeys] };
  }

  step(dt: number, input: StageInput, microEnabled = true): MotionFrame {
    const h = Math.min(Math.max(Number.isFinite(dt) ? dt : 1 / 60, 1e-4), 0.05);
    this.simTimeSec += h;
    this.frameCount++;

    // Layer 1: State & Target Resolver
    const resolved = this.stateResolver.resolve(h, input, this.profile);

    // Layer 2: Per-Channel Temporal Solver
    const solved = this.temporalSolver.step(h, resolved, this.profile);

    // Layer 3: Bio-Noise & Cognitive Blink Layer
    const bio = this.bioNoise.step(h, microEnabled, resolved, solved, input.gazeMode, input.preset, this.profile);

    // Layer 4: Audio Micro-Acting Layer (TTS-agnostic, safe fallbacks)
    const audioDelta = microEnabled
      ? this.audioActing.step(h, resolved, solved, input.audio, this.profile)
      : zeroAudioDelta();

    // Layer 5: Hard Clamp & NaN/Infinity Guard
    const clamped = this.hardClamp.apply(solved.params, bio, audioDelta, this.profile);
    const blinkStats = this.bioNoise.getBlinkStats();

    this.lastTelemetry = {
      state: resolved.state,
      simTimeSec: this.simTimeSec,
      frameCount: this.frameCount,
      activeGazeMode: clamped.bio.activeGazeMode,
      totalClamps: this.hardClamp.totalClamps,
      lastFrameClamps: clamped.frameClamps,
      nanGuards: this.hardClamp.nanGuards,
      clampedKeys: clamped.clampedKeys,
      blinkCount: blinkStats.blinkCount,
      lastBlinkReason: blinkStats.lastBlinkReason,
    };

    return {
      state: resolved.state,
      params: clamped.params,
      bio: clamped.bio,
      audioDelta: clamped.audioDelta,
      telemetry: this.getTelemetry(),
    };
  }
}
