import type { AvatarParams, EmotionPresetName, GazeMode, ParamKey } from '../types';

export type AvatarState = 'idle' | 'listening' | 'thinking' | 'speaking' | 'interrupted' | 'cooldown';
export type ExplicitAvatarState = Exclude<AvatarState, 'cooldown'>;
export type MotionMode = 'legacy' | 'pipeline';

export interface AudioFeatures {
  rms?: number;
  viseme?: string;
  mouth_o?: number;
  energy_peak?: number;
  pitch_delta?: number;
  pre_speech_cue?: boolean;
}

export interface StageInput {
  target: AvatarParams;
  preset: EmotionPresetName;
  gazeMode: GazeMode;
  explicitState?: ExplicitAvatarState;
  preSpeechCue?: boolean;
  audio?: AudioFeatures;
  transitionEpoch: number;
  transitionMs: number;
  transitionMagnitude: number;
}

export interface ChannelConfig {
  delay_ms: number;
  omega: number;
  damping: number;
}

export interface BreathProfile {
  base_period_sec: number;
  period_jitter_sec: number;
  inhale_ratio: number;
  exhale_ratio: number;
  pause_ratio: number;
  deep_cycle_sec: number;
  chest_amp: number;
  pitch_amp: number;
}

export interface BlinkProfile {
  min_interval_sec: number;
  max_interval_sec: number;
  min_cooldown_ms: number;
  close_ms: number;
  hold_ms: number;
  open_ms: number;
  gaze_jump_threshold: number;
  emotion_jump_threshold: number;
  on_turn_end_prob: number;
  on_interrupted_prob: number;
}

export interface AudioActingProfile {
  energy_peak_brow_weight: number;
  energy_peak_nod_weight: number;
  pitch_delta_brow_weight: number;
  pitch_delta_pitch_weight: number;
  pre_speech_inhale_boost: number;
  pre_speech_brow_boost: number;
  smile_peak_cheek_lift: number;
  jaw_coupling_max_px: number;
}

export type HardLimits = Record<ParamKey, [number, number]> & {
  max_combined_brow_lift_px: number;
  max_combined_jaw_drop_px: number;
};

export interface SecondaryPhysicsProfile {
  hair_scale: number;
  earring_scale: number;
  torso_scale: number;
}

export interface LipGlossConfig {
  enabled: boolean;
  strength: number;
  light_azimuth_deg: number;
  light_elevation_deg: number;
  fill_strength: number;
  shininess_broad: number;
  shininess_sharp: number;
}

export interface BodyLightingConfig {
  enabled: boolean;
  strength: number;
  skin_spec: number;
  fabric_spec: number;
  rim_strength: number;
  skin_harmony: number;
}

export interface MotionProfile {
  version: string;
  mode: MotionMode;
  seed: number;
  states: {
    cooldown_ms: number;
    pre_speech_lead_ms: number;
    interrupted_hold_ms: number;
    cooldown_posture_decay: number;
  };
  channels: {
    gaze: ChannelConfig;
    brow_lid: ChannelConfig;
    mouth_cheek: ChannelConfig;
    lipsync: ChannelConfig;
    head: ChannelConfig;
    phase_cohesion_max_spread_ms: number;
  };
  bio_noise: {
    breath: BreathProfile;
    blink: BlinkProfile;
  };
  audio_acting: AudioActingProfile;
  hard_limits: HardLimits;
  secondary_physics: SecondaryPhysicsProfile;
  lip_gloss?: LipGlossConfig;
  body_lighting?: BodyLightingConfig;
}

export interface ResolvedTargets {
  state: AvatarState;
  prevState: AvatarState;
  stateElapsedSec: number;
  cooldownProgress: number; // 0..1 while in cooldown
  enteredCooldown: boolean;
  enteredInterrupted: boolean;
  bigEmotionChange: boolean;
  preSpeechActive: boolean;
  targets: AvatarParams;
  transitionEpoch: number;
  transitionMs: number;
}

export interface SolvedChannels {
  params: AvatarParams;
  gazeJump: number;
  headTurnDelta: number;
}

export interface BioNoiseOutput {
  breath: number;              // -1..1 asymmetric respiration + deep breath blend
  deepBreath: number;          // -1..1 ~23s deep breath + post-speech exhale
  blinkFactor: number;         // 0..1 (1 = open, 0 = closed)
  blinkClose: number;          // 0..1 (1 - blinkFactor)
  irisJelly: number;           // anisotropic pupil wobble
  idleYaw: number;
  idlePitch: number;
  idleRoll: number;
  gazeFollowYaw: number;
  gazeFollowPitch: number;
  gazeFollowRoll: number;
  camZoomOffset: number;
  camDropY: number;
  eyeVitality: number;
  rimBoost: number;
  bodyLeanX: number;
  bodyBounceY: number;
  speechBrowAccent: number;
  speechWidthMod: number;
  saccadeX: number;
  saccadeY: number;
  sparklePhase: number;
  anticipationLift: number;
  anticipationEyeOpen: number;
  asymBrow: number;
  asymMouth: number;
  activeGazeMode: Exclude<GazeMode, 'auto'>;
}

/** Layer 4 additive micro-acting signals (zeroed hook in Phase 2; populated in Phase 3). */
export interface AudioActingDelta {
  browYOffset: number;
  headPitchOffset: number;
  inhaleBoost: number;
  cheekLift: number;
  jawCouplingDy: number;
}

export interface ClampTelemetry {
  state: AvatarState;
  simTimeSec: number;
  frameCount: number;
  activeGazeMode: Exclude<GazeMode, 'auto'>;
  totalClamps: number;
  lastFrameClamps: number;
  nanGuards: number;
  clampedKeys: string[];
  blinkCount: number;
  lastBlinkReason: string;
}

export interface MotionFrame {
  state: AvatarState;
  params: AvatarParams;
  bio: BioNoiseOutput;
  audioDelta: AudioActingDelta;
  telemetry: ClampTelemetry;
}
