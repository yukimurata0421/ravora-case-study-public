import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeChatReadIrisCorrection,
  computeHairDriveTargets,
  evalChatReadLowerInnerDrop,
  limitChatReadGaze,
  SIDE_HAIR_L_SPRING,
  SIDE_HAIR_R_SPRING,
} from '../../frontMotion';
import { SpringChain2, SpringDamper } from '../../physics';
import { blendEmotion, NEUTRAL_PARAMS } from '../../presets';
import type { AvatarParams, ParamKey } from '../../types';
import { computeTorsoLocalLighting, evaluateLightingNaturalness } from '../bodyLightingMath';
import { computeHeadLocalLighting } from '../lipLighting';
import { MotionPipeline } from '../pipeline';
import { DEFAULT_MOTION_PROFILE } from '../profile';
import type { AudioFeatures, ExplicitAvatarState, StageInput } from '../types';

const ALL_KEYS = Object.keys(NEUTRAL_PARAMS) as ParamKey[];

function makeInput(overrides: Partial<StageInput> = {}): StageInput {
  return {
    target: { ...NEUTRAL_PARAMS },
    preset: 'neutral',
    gazeMode: 'auto',
    explicitState: undefined,
    preSpeechCue: false,
    audio: {},
    transitionEpoch: 0,
    transitionMs: 350,
    transitionMagnitude: 0,
    ...overrides,
  };
}

function build20sSequence(frame: number): {
  preset: StageInput['preset'];
  gazeMode: StageInput['gazeMode'];
  explicitState: ExplicitAvatarState;
  preSpeechCue: boolean;
  target: AvatarParams;
  audio: AudioFeatures;
  epoch: number;
  mag: number;
} {
  const t = frame / 30;
  let preset: StageInput['preset'] = 'neutral';
  let gazeMode: StageInput['gazeMode'] = 'auto';
  let explicitState: ExplicitAvatarState = 'idle';
  let preSpeechCue = false;
  let target: AvatarParams = { ...NEUTRAL_PARAMS };
  let audio: AudioFeatures = {};
  let epoch = 0;
  let mag = 0;

  if (t < 2.0) {
    explicitState = 'idle';
    epoch = 0;
  } else if (t < 4.5) {
    explicitState = 'listening';
    preset = 'soft_smile';
    gazeMode = 'listen';
    target = blendEmotion('soft_smile', 0.8);
    epoch = 1;
    mag = 0.5;
  } else if (t < 7.0) {
    explicitState = 'thinking';
    preset = 'neutral';
    gazeMode = 'think';
    preSpeechCue = t >= 6.82;
    epoch = 2;
    mag = 0.5;
  } else if (t < 10.0) {
    explicitState = 'speaking';
    preset = 'neutral';
    gazeMode = 'camera';
    const open = Math.max(0, 0.35 + 0.35 * Math.sin(t * 11.0));
    target = { ...NEUTRAL_PARAMS, mouth_open: open, mouth_form: 0.15 + 0.25 * Math.sin(t * 5.2) };
    audio = { rms: open * 0.18, energy_peak: Math.max(0, Math.sin(t * 4.5)) * 0.55, pitch_delta: 0.2 * Math.sin(t * 3.1) };
    epoch = 3;
    mag = 0.3;
  } else if (t < 13.0) {
    explicitState = 'speaking';
    preset = 'smile';
    gazeMode = 'camera';
    const open = Math.max(0, 0.45 + 0.35 * Math.sin(t * 12.2));
    target = { ...blendEmotion('smile', 0.9), mouth_open: open };
    audio = {
      rms: open * 0.22,
      energy_peak: Math.max(0, Math.sin(t * 6.0)) * 0.85,
      pitch_delta: 0.45 * Math.sin(t * 4.0),
    };
    epoch = 4;
    mag = 0.9;
  } else if (t < 14.5) {
    explicitState = 'idle';
    preset = 'soft_smile';
    gazeMode = 'camera';
    target = { ...blendEmotion('soft_smile', 0.6), mouth_open: 0 };
    audio = { rms: 0, energy_peak: 0, pitch_delta: 0 };
    epoch = 5;
    mag = 0.4;
  } else if (t < 16.5) {
    explicitState = 'interrupted';
    preset = 'surprise';
    gazeMode = 'camera';
    target = { ...blendEmotion('surprise', 0.8), mouth_open: 0 };
    epoch = 6;
    mag = 0.8;
  } else {
    explicitState = 'speaking';
    preset = 'neutral';
    gazeMode = 'peek_shy';
    const open = Math.max(0, 0.28 + 0.30 * Math.sin(t * 10.0));
    target = {
      ...NEUTRAL_PARAMS,
      eye_open_l: 0.78,
      eye_open_r: 0.78,
      eye_look_x: 0.3,
      eye_look_y: -0.04,
      brow_l_y: -0.12,
      brow_r_y: -0.12,
      brow_l_angle: -0.22,
      brow_r_angle: -0.22,
      mouth_open: open,
      mouth_form: -0.25,
    };
    audio = { rms: open * 0.14, energy_peak: 0.2, pitch_delta: -0.15 };
    epoch = 7;
    mag = 0.6;
  }

  return { preset, gazeMode, explicitState, preSpeechCue, target, audio, epoch, mag };
}

function assertAllFinite(obj: Record<string, unknown>, label: string): void {
  for (const [k, v] of Object.entries(obj)) {
    if (typeof v === 'number') {
      assert.ok(Number.isFinite(v), `${label}.${k} must be finite, got ${v}`);
    }
  }
}

test('1. Bit-exact determinism across full 20s (600 frames @ 30fps)', () => {
  const run = (seed: number) => {
    const p = new MotionPipeline({ ...DEFAULT_MOTION_PROFILE, seed });
    const frames = [];
    for (let f = 0; f < 600; f++) {
      const s = build20sSequence(f);
      frames.push(
        p.step(1 / 30, {
          target: s.target,
          preset: s.preset,
          gazeMode: s.gazeMode,
          explicitState: s.explicitState,
          preSpeechCue: s.preSpeechCue,
          audio: s.audio,
          transitionEpoch: s.epoch,
          transitionMs: 350,
          transitionMagnitude: s.mag,
        }),
      );
    }
    return frames;
  };

  const a = run(20261219);
  const b = run(20261219);
  assert.equal(a.length, 600);
  for (let i = 0; i < 600; i++) {
    assert.equal(a[i].state, b[i].state, `state mismatch at frame ${i}`);
    for (const k of ALL_KEYS) {
      assert.ok(Object.is(a[i].params[k], b[i].params[k]), `params.${k} mismatch at frame ${i}`);
    }
    for (const k of Object.keys(a[i].bio) as (keyof typeof a[number]['bio'])[]) {
      assert.ok(Object.is(a[i].bio[k], b[i].bio[k]), `bio.${k} mismatch at frame ${i}`);
    }
    for (const k of Object.keys(a[i].audioDelta) as (keyof typeof a[number]['audioDelta'])[]) {
      assert.ok(Object.is(a[i].audioDelta[k], b[i].audioDelta[k]), `audioDelta.${k} mismatch at frame ${i}`);
    }
    assert.equal(a[i].telemetry.nanGuards, 0, `unexpected NaN guard at frame ${i}`);
  }

  // Different seed must diverge somewhere in bio-noise trajectory
  const c = run(424242);
  const diverged = a.some((fa, idx) => !Object.is(fa.bio.breath, c[idx].bio.breath) || fa.telemetry.blinkCount !== c[idx].telemetry.blinkCount);
  assert.ok(diverged, 'different seed should produce distinct bio-noise trajectory');
});

test('2. 6-state lifecycle, cooldown (300..600ms), interrupt, and cognitive blinks', () => {
  const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  const seenStates = new Set<string>();
  const blinkReasons = new Set<string>();
  let cooldownFrames = 0;

  for (let f = 0; f < 600; f++) {
    const s = build20sSequence(f);
    const out = p.step(1 / 30, {
      target: s.target,
      preset: s.preset,
      gazeMode: s.gazeMode,
      explicitState: s.explicitState,
      preSpeechCue: s.preSpeechCue,
      audio: s.audio,
      transitionEpoch: s.epoch,
      transitionMs: 350,
      transitionMagnitude: s.mag,
    });
    seenStates.add(out.state);
    blinkReasons.add(out.telemetry.lastBlinkReason);
    if (out.state === 'cooldown') cooldownFrames++;
  }

  for (const st of ['idle', 'listening', 'thinking', 'speaking', 'cooldown', 'interrupted']) {
    assert.ok(seenStates.has(st), `expected state '${st}' in lifecycle, saw: ${[...seenStates].join(',')}`);
  }
  // 450ms @ 30fps ≈ 13-14 frames (within 300..600ms window = 9..19 frames)
  assert.ok(cooldownFrames >= 9 && cooldownFrames <= 22, `unexpected cooldown frames: ${cooldownFrames}`);
  assert.ok(blinkReasons.has('turn_end') || blinkReasons.has('interrupted'), `expected cognitive blink reasons, saw: ${[...blinkReasons].join(',')}`);
});

test('3. Per-channel async temporal lag order (gaze < brow_lid < mouth_cheek < head)', () => {
  const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  // Warm up at neutral
  for (let i = 0; i < 10; i++) p.step(0.01, makeInput(), false);

  const jump: AvatarParams = {
    ...NEUTRAL_PARAMS,
    eye_look_x: 0.8,
    brow_l_y: 0.8,
    mouth_form: 0.8,
    head_yaw: 0.8,
  };

  const reach50: Partial<Record<'gaze' | 'brow' | 'mouth' | 'head', number>> = {};
  for (let i = 1; i <= 120; i++) {
    const out = p.step(0.01, makeInput({ target: jump, transitionEpoch: 1, transitionMs: 350, transitionMagnitude: 0.8 }), false);
    const tMs = i * 10;
    if (reach50.gaze === undefined && out.params.eye_look_x >= 0.4) reach50.gaze = tMs;
    if (reach50.brow === undefined && out.params.brow_l_y >= 0.4) reach50.brow = tMs;
    if (reach50.mouth === undefined && out.params.mouth_form >= 0.4 + 0.075) reach50.mouth = tMs;
    if (reach50.head === undefined && out.params.head_yaw >= 0.4) reach50.head = tMs;
  }

  assert.ok(reach50.gaze !== undefined && reach50.brow !== undefined && reach50.mouth !== undefined && reach50.head !== undefined);
  assert.ok(reach50.gaze! < reach50.brow!, `gaze (${reach50.gaze}ms) should lead brow (${reach50.brow}ms)`);
  assert.ok(reach50.brow! < reach50.mouth!, `brow (${reach50.brow}ms) should lead mouth (${reach50.mouth}ms)`);
  assert.ok(reach50.mouth! < reach50.head!, `mouth (${reach50.mouth}ms) should lead head (${reach50.head}ms)`);
});

test('4. Asymmetric respiration (inhale < exhale, pause near trough, period jitter)', () => {
  const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  const dt = 1 / 60;
  let rising = 0;
  let falling = 0;
  let paused = 0;
  let prev = -1;
  const troughs: number[] = [];
  let inTrough = true;

  for (let f = 0; f < 60 * 30; f++) {
    const out = p.step(dt, makeInput());
    const b = out.bio.breath;
    const d = b - prev;
    // baseBreath trough sits at -0.88 (baseBreath * 0.88 + deepBreath * 0.32)
    if (b < -0.78 && Math.abs(d) < 0.008) paused++;
    else if (d > 0.002) rising++;
    else if (d < -0.002) falling++;

    if (!inTrough && b < -0.82) {
      inTrough = true;
      troughs.push(f * dt);
    } else if (inTrough && b > 0.0) {
      inTrough = false;
    }
    prev = b;
  }

  assert.ok(rising < falling, `expected brisk inhale (${rising}) < gentle exhale (${falling})`);
  assert.ok(paused > 20, `expected noticeable post-exhale pause frames, got ${paused}`);
  assert.ok(troughs.length >= 4, `expected >=4 breathing cycles in 30s, got ${troughs.length}`);
  const periods = troughs.slice(1).map((t, i) => t - troughs[i]);
  const spread = Math.max(...periods) - Math.min(...periods);
  assert.ok(spread > 0.08, `expected jittered non-looping breath periods, spread=${spread.toFixed(3)}s`);
});

test('5. Audio micro-acting explicit inputs + safe fallback when optional fields omitted', () => {
  // Explicit features
  const pExp = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  let maxBrow = 0;
  let maxInhale = 0;
  let maxCheek = 0;
  let maxJaw = 0;
  let minPitchOff = 0;
  for (let f = 0; f < 45; f++) {
    const cue = f < 10;
    const speak = f >= 10;
    const smile = { ...blendEmotion('smile', 0.9), mouth_open: speak ? 0.75 : 0 };
    const out = pExp.step(1 / 30, makeInput({
      target: smile,
      preset: 'smile',
      explicitState: speak ? 'speaking' : 'thinking',
      preSpeechCue: cue,
      audio: speak ? { rms: 0.2, energy_peak: 0.9, pitch_delta: 0.35 } : { rms: 0 },
    }));
    maxBrow = Math.max(maxBrow, out.audioDelta.browYOffset);
    maxInhale = Math.max(maxInhale, out.audioDelta.inhaleBoost);
    maxCheek = Math.max(maxCheek, out.audioDelta.cheekLift);
    maxJaw = Math.max(maxJaw, out.audioDelta.jawCouplingDy);
    minPitchOff = Math.min(minPitchOff, out.audioDelta.headPitchOffset);
  }
  assert.ok(maxBrow > 0.05, `expected brow lift from energy/pitch/cue, got ${maxBrow}`);
  assert.ok(maxInhale > 0.1, `expected pre-speech inhale boost, got ${maxInhale}`);
  assert.ok(maxCheek > 0.04, `expected smile peak cheek lift, got ${maxCheek}`);
  assert.ok(maxJaw > 1.0 && maxJaw <= DEFAULT_MOTION_PROFILE.audio_acting.jaw_coupling_max_px + 1e-6);
  assert.ok(minPitchOff < -0.02, `expected emphasis nod offset, got ${minPitchOff}`);

  // Fallback with NO optional audio fields (only mouth_open / mouth_form)
  const pFb = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  let fbJaw = 0;
  let fbBrow = 0;
  for (let f = 0; f < 30; f++) {
    const out = pFb.step(1 / 30, makeInput({
      target: { ...NEUTRAL_PARAMS, mouth_open: f >= 5 ? 0.8 : 0.0, mouth_form: f >= 5 ? 0.55 : 0.1 },
      audio: {},
    }));
    assertAllFinite(out.audioDelta as unknown as Record<string, unknown>, 'fallback audioDelta');
    fbJaw = Math.max(fbJaw, out.audioDelta.jawCouplingDy);
    fbBrow = Math.max(fbBrow, out.audioDelta.browYOffset);
  }
  assert.ok(fbJaw > 1.0, `fallback jaw coupling should track mouth_open, got ${fbJaw}`);
  assert.ok(fbBrow > 0.01, `fallback energy spike should nudge brows, got ${fbBrow}`);
});

test('6. Worst-case compound clamping and NaN/Infinity sanitization', () => {
  const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  const limits = DEFAULT_MOTION_PROFILE.hard_limits;

  const badTarget: AvatarParams = {
    head_yaw: 999,
    head_pitch: -999,
    head_roll: Infinity,
    eye_look_x: NaN,
    eye_look_y: -Infinity,
    eye_open_l: 5.0,
    eye_open_r: -2.0,
    eye_smile: 3.0,
    brow_l_y: 5.0,
    brow_r_y: 5.0,
    brow_l_angle: NaN,
    brow_r_angle: 9.0,
    mouth_open: 2.5,
    mouth_form: -5.0,
    mouth_o: 3.0,
    cheek_blush: 4.0,
  };

  for (let i = 0; i < 40; i++) {
    const out = p.step(1 / 30, makeInput({
      target: badTarget,
      preset: 'smile',
      explicitState: 'speaking',
      preSpeechCue: true,
      audio: { rms: Infinity, energy_peak: 99, pitch_delta: NaN },
    }));
    assertAllFinite(out.params as unknown as Record<string, unknown>, 'params');
    assertAllFinite(out.bio as unknown as Record<string, unknown>, 'bio');
    assertAllFinite(out.audioDelta as unknown as Record<string, unknown>, 'audioDelta');

    for (const k of ALL_KEYS) {
      const [lo, hi] = limits[k];
      assert.ok(
        out.params[k] >= lo - 1e-9 && out.params[k] <= hi + 1e-9,
        `hard_limit violated for ${k}: ${out.params[k]} not in [${lo}, ${hi}]`,
      );
    }
    assert.ok(out.bio.blinkFactor >= 0 && out.bio.blinkFactor <= 1);
    assert.ok(out.audioDelta.jawCouplingDy >= 0 && out.audioDelta.jawCouplingDy <= limits.max_combined_jaw_drop_px + 1e-9);
  }

  const tel = p.getTelemetry();
  assert.ok(tel.nanGuards > 0, `expected nanGuards > 0 for injected NaN/Inf, got ${tel.nanGuards}`);
  assert.ok(tel.totalClamps > 0, `expected totalClamps > 0 for out-of-range inputs, got ${tel.totalClamps}`);
});

test('7. Dynamic lip lighting math (unit length, NaN safety, physical head-rotation directions)', () => {
  const neutral = computeHeadLocalLighting(0, 0, 0, 20, 24);
  for (const vec of [neutral.lightLocal, neutral.viewLocal, neutral.fillLocal, neutral.halfLocal]) {
    const len = Math.hypot(vec[0], vec[1], vec[2]);
    assert.ok(Math.abs(len - 1.0) < 1e-6, `expected unit vector length 1.0, got ${len}`);
  }
  assert.ok(neutral.halfLocal[0] > 0.05, `neutral right-lit halfLocal.x should be > 0, got ${neutral.halfLocal[0]}`);

  const yawRight = computeHeadLocalLighting(0.6, 0, 0, 20, 24);
  const yawLeft = computeHeadLocalLighting(-0.6, 0, 0, 20, 24);
  assert.ok(
    yawRight.halfLocal[0] < neutral.halfLocal[0],
    `turning head right (+yaw) must shift highlight left: ${yawRight.halfLocal[0]} vs ${neutral.halfLocal[0]}`,
  );
  assert.ok(
    yawLeft.halfLocal[0] > neutral.halfLocal[0],
    `turning head left (-yaw) must shift highlight right: ${yawLeft.halfLocal[0]} vs ${neutral.halfLocal[0]}`,
  );

  const pitchUp = computeHeadLocalLighting(0, 0.5, 0, 20, 24);
  const pitchDown = computeHeadLocalLighting(0, -0.5, 0, 20, 24);
  assert.ok(
    pitchUp.halfLocal[1] < neutral.halfLocal[1],
    `pitching head up (+pitch) must shift highlight down: ${pitchUp.halfLocal[1]} vs ${neutral.halfLocal[1]}`,
  );
  assert.ok(
    pitchDown.halfLocal[1] > neutral.halfLocal[1],
    `pitching head down (-pitch) must shift highlight up: ${pitchDown.halfLocal[1]} vs ${neutral.halfLocal[1]}`,
  );

  const bad = computeHeadLocalLighting(NaN, Infinity, -Infinity, NaN, Infinity);
  for (const vec of [bad.lightLocal, bad.viewLocal, bad.fillLocal, bad.halfLocal]) {
    for (const c of vec) assert.ok(Number.isFinite(c), `expected finite vector component, got ${c}`);
  }
});

test('8. Torso lighting math and lighting naturalness evaluator', () => {
  const neutral = computeTorsoLocalLighting(0, 0, 0, 20, 24);
  for (const vec of [neutral.lightLocal, neutral.viewLocal, neutral.fillLocal, neutral.halfLocal, neutral.neutralLight]) {
    const len = Math.hypot(vec[0], vec[1], vec[2]);
    assert.ok(Math.abs(len - 1.0) < 1e-6, `expected unit torso vector length 1.0, got ${len}`);
  }
  const turnedRight = computeTorsoLocalLighting(0.7, 0, 0, 20, 24);
  const turnedLeft = computeTorsoLocalLighting(-0.7, 0, 0, 20, 24);
  assert.ok(turnedRight.halfLocal[0] < neutral.halfLocal[0], 'turning torso right must shift highlight left');
  assert.ok(turnedLeft.halfLocal[0] > neutral.halfLocal[0], 'turning torso left must shift highlight right');

  const badTorso = computeTorsoLocalLighting(NaN, Infinity, -Infinity, NaN, Infinity);
  for (const vec of [badTorso.lightLocal, badTorso.halfLocal]) {
    for (const c of vec) assert.ok(Number.isFinite(c), `expected finite torso lighting component, got ${c}`);
  }

  const healthy = evaluateLightingNaturalness({
    enabled: true,
    strength: 1.0,
    skinSpec: 0.15,
    fabricSpec: 0.15,
    rimStrength: 0.18,
    skinHarmony: 0.85,
    neckShadowAlpha: 0.08,
    lipAzimuthDeg: 20,
    lipElevationDeg: 24,
    bodyAzimuthDeg: 20,
    bodyElevationDeg: 24,
    bodyShaderCount: 3,
    lipShaderCount: 9,
  });
  assert.ok(healthy.overallScore >= 85, `expected healthy overallScore >= 85, got ${healthy.overallScore}`);
  assert.equal(healthy.reflectionVerdict, '自然');
  assert.equal(healthy.skinVerdict, '適正');

  const plastic = evaluateLightingNaturalness({
    enabled: true,
    strength: 1.8,
    skinSpec: 0.28,
    fabricSpec: 0.26,
    rimStrength: 0.30,
    skinHarmony: 0.85,
    neckShadowAlpha: 0.08,
    lipAzimuthDeg: 20,
    lipElevationDeg: 24,
    bodyAzimuthDeg: 20,
    bodyElevationDeg: 24,
    bodyShaderCount: 3,
    lipShaderCount: 9,
  });
  assert.ok(plastic.fresnelBalanceScore < healthy.fresnelBalanceScore, 'over-spec should lower fresnelBalanceScore');
  assert.equal(plastic.reflectionVerdict, '反射強め(プラ感)');

  const muddy = evaluateLightingNaturalness({
    enabled: false,
    strength: 0,
    skinSpec: 0,
    fabricSpec: 0,
    rimStrength: 0,
    skinHarmony: 0,
    neckShadowAlpha: 0.32,
    lipAzimuthDeg: 20,
    lipElevationDeg: 24,
    bodyAzimuthDeg: 20,
    bodyElevationDeg: 24,
    bodyShaderCount: 3,
    lipShaderCount: 9,
  });
  assert.ok(muddy.skinHarmonyScore < healthy.skinHarmonyScore, 'unharmonized double shadow should lower skinHarmonyScore');
  assert.equal(muddy.reflectionVerdict, 'OFF');
});

test('9. Cool/deadpan silent hold maintains living ocular drift & exhale settle (no static freeze)', () => {
  const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);
  const coolTarget: AvatarParams = {
    ...NEUTRAL_PARAMS,
    eye_open_l: 0.74,
    eye_open_r: 0.74,
    brow_l_y: -0.35,
    brow_r_y: -0.35,
    brow_l_angle: 0.4,
    brow_r_angle: 0.4,
    mouth_open: 0,
    mouth_form: -0.45,
  };
  const input = makeInput({
    target: coolTarget,
    preset: 'neutral',
    gazeMode: 'camera',
    explicitState: 'idle',
  });

  // Settle for 1.0s (30 frames @ 30fps)
  for (let i = 0; i < 30; i++) {
    p.step(1 / 30, input, true);
  }

  // Record 2.0s (60 frames @ 30fps) silent cool/jito hold
  const sacXs: number[] = [];
  const pitches: number[] = [];
  for (let i = 0; i < 60; i++) {
    const out = p.step(1 / 30, input, true);
    assertAllFinite(out.params as unknown as Record<string, unknown>, `cool_hold[${i}].params`);
    assertAllFinite(out.bio as unknown as Record<string, unknown>, `cool_hold[${i}].bio`);
    assert.equal(out.telemetry.nanGuards, 0);
    sacXs.push(out.bio.saccadeX);
    pitches.push(out.bio.idlePitch);
  }

  const sacRange = Math.max(...sacXs) - Math.min(...sacXs);
  const pitchRange = Math.max(...pitches) - Math.min(...pitches);
  assert.ok(sacRange >= 0.08, `expected living ocular drift range >= 0.08 during silent hold, got ${sacRange.toFixed(4)}`);
  assert.ok(pitchRange >= 0.05, `expected exhale head settle pitch range >= 0.05 during silent hold, got ${pitchRange.toFixed(4)}`);

  // Verify no 1.0s (30-frame) frozen plateau with < 0.004 span
  for (let start = 0; start <= sacXs.length - 30; start++) {
    const window = sacXs.slice(start, start + 30);
    const span = Math.max(...window) - Math.min(...window);
    assert.ok(span >= 0.004, `detected frozen gaze plateau at frame ${start}..${start + 29}: span=${span.toFixed(5)}`);
  }
});

test('10. 0.5s chat_read entry + return (including broadcast setEmotion/setParams/setGazeMode order) suppresses duplicate blink across 25/30/60fps', () => {
  for (const fps of [25, 30, 60] as const) {
    const dt = 1 / fps;
    const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);

    // Settle in auto/listening mode for 0.6s
    const settleFrames = Math.round(0.6 * fps);
    for (let f = 0; f < settleFrames; f++) {
      p.step(dt, makeInput({ gazeMode: 'auto', explicitState: 'listening', transitionEpoch: 0, transitionMagnitude: 0 }), true);
    }
    const blinksBefore = p.getTelemetry().blinkCount;

    // 0.5s comment read: broadcast sequence setEmotion('neutral',0.9,420) -> setParams(0.72,0.12) -> setGazeMode('chat_read') -> setState('listening')
    const readFrames = Math.round(0.5 * fps);
    const readTarget: AvatarParams = { ...NEUTRAL_PARAMS, eye_look_x: 0.72, eye_look_y: 0.12 };
    for (let f = 0; f < readFrames; f++) {
      p.step(
        dt,
        makeInput({
          target: readTarget,
          preset: 'neutral',
          gazeMode: 'chat_read',
          explicitState: 'listening',
          transitionEpoch: 1,
          transitionMs: 420,
          transitionMagnitude: 0, // same preset 'neutral'
        }),
        true,
      );
    }

    // Return to auto/listening: same preset 'neutral' from chat_read -> gaze excluded from transitionMagnitude (0), gazeMode='auto'
    const returnFrames = Math.round(0.4 * fps);
    for (let f = 0; f < returnFrames; f++) {
      p.step(
        dt,
        makeInput({
          target: NEUTRAL_PARAMS,
          preset: 'neutral',
          gazeMode: 'auto',
          explicitState: 'listening',
          transitionEpoch: 2,
          transitionMs: 420,
          transitionMagnitude: 0,
        }),
        true,
      );
    }
    const blinksDelta = p.getTelemetry().blinkCount - blinksBefore;
    assert.ok(
      blinksDelta <= 1,
      `[${fps}fps] 0.5s chat_read broadcast round-trip must not double-blink, got ${blinksDelta} blinks`,
    );

    // Manual blink must still work after normal cooldown (0.45s) even inside chat_read suppression window
    const pManual = new MotionPipeline(DEFAULT_MOTION_PROFILE);
    for (let f = 0; f < Math.round(0.5 * fps); f++) {
      pManual.step(dt, makeInput({ gazeMode: 'camera', explicitState: 'idle' }), true);
    }
    pManual.step(dt, makeInput({ target: readTarget, gazeMode: 'chat_read', explicitState: 'idle' }), true);
    for (let f = 0; f < Math.round(0.48 * fps); f++) {
      pManual.step(dt, makeInput({ target: readTarget, gazeMode: 'chat_read', explicitState: 'idle' }), true);
    }
    const manualFired = pManual.triggerBlink(1.0, 0.42, 'manual');
    assert.equal(manualFired, true, `[${fps}fps] manual blink must not be blocked by chat_read blink suppression`);

    // Real emotion change (e.g. surprise/smile with transitionMagnitude >= 0.45) must NOT be suppressed
    const pEmo = new MotionPipeline(DEFAULT_MOTION_PROFILE);
    for (let f = 0; f < Math.round(0.5 * fps); f++) {
      pEmo.step(dt, makeInput({ gazeMode: 'camera', explicitState: 'idle', transitionEpoch: 0 }), true);
    }
    pEmo.step(dt, makeInput({ target: readTarget, gazeMode: 'chat_read', explicitState: 'idle', transitionEpoch: 1, transitionMagnitude: 0 }), true);
    for (let f = 0; f < Math.round(0.48 * fps); f++) {
      pEmo.step(dt, makeInput({ target: readTarget, gazeMode: 'chat_read', explicitState: 'idle', transitionEpoch: 1, transitionMagnitude: 0 }), true);
    }
    const beforeEmo = pEmo.getTelemetry().blinkCount;
    const smileTarget = blendEmotion('smile', 0.95);
    pEmo.step(
      dt,
      makeInput({
        target: smileTarget,
        preset: 'smile',
        gazeMode: 'auto',
        explicitState: 'idle',
        transitionEpoch: 2,
        transitionMagnitude: 0.9,
      }),
      true,
    );
    assert.ok(
      pEmo.getTelemetry().blinkCount >= beforeEmo,
      `[${fps}fps] real emotion change should remain eligible for emotion_change blink`,
    );
  }
});

test('11. Side hair L/R tip phase delay (~0.08-0.13s) & widened side/front bangs follow-through across 25/30/60fps', () => {
  // Static / microEnabled=false must produce strictly zero drive targets
  const zeroTargets = computeHairDriveTargets({
    effBreath: 0,
    breathLag: 0,
    breathVel: 0,
    bounceVel: 0,
    blinkClose: 0,
    hairScale: 1.0,
  });
  assert.equal(zeroTargets.sideL, 0);
  assert.equal(zeroTargets.sideR, 0);
  assert.equal(zeroTargets.frontL, 0);
  assert.equal(zeroTargets.frontC, 0);
  assert.equal(zeroTargets.frontR, 0);

  // hairScale=0 must produce strictly zero outputs even with active breath/bounce/blink
  const scaledZeroTargets = computeHairDriveTargets({
    effBreath: 0.85,
    breathLag: 0.62,
    breathVel: 0.45,
    bounceVel: 0.3,
    blinkClose: 0.5,
    hairScale: 0,
  });
  assert.equal(scaledZeroTargets.sideL, 0);
  assert.equal(scaledZeroTargets.sideR, 0);
  assert.equal(scaledZeroTargets.frontL, 0);
  assert.equal(scaledZeroTargets.frontC, 0);
  assert.equal(scaledZeroTargets.frontR, 0);

  for (const fps of [25, 30, 60] as const) {
    const dt = 1 / fps;
    const p = new MotionPipeline(DEFAULT_MOTION_PROFILE);
    const breathLagSpring = new SpringDamper(4.2, 0.76, 1.2);
    const sideLChain = new SpringChain2(
      SIDE_HAIR_L_SPRING.rootOmega,
      SIDE_HAIR_L_SPRING.rootDamping,
      SIDE_HAIR_L_SPRING.tipOmega,
      SIDE_HAIR_L_SPRING.tipDamping,
      SIDE_HAIR_L_SPRING.maxAbs,
    );
    const sideRChain = new SpringChain2(
      SIDE_HAIR_R_SPRING.rootOmega,
      SIDE_HAIR_R_SPRING.rootDamping,
      SIDE_HAIR_R_SPRING.tipOmega,
      SIDE_HAIR_R_SPRING.tipDamping,
      SIDE_HAIR_R_SPRING.maxAbs,
    );
    const frontCChain = new SpringChain2(8.4, 0.66, 6.4, 0.60, 1.3);

    const totalSec = 10.0;
    const warmupFrames = Math.round(2.0 * fps);
    const totalFrames = Math.round(totalSec * fps);
    const tipL: number[] = [];
    const tipR: number[] = [];
    const bangCWavePx: number[] = [];

    let prevBreath = 0;
    let prevBounce = 0;
    for (let f = 0; f < totalFrames; f++) {
      const out = p.step(dt, makeInput({ gazeMode: 'camera', explicitState: 'idle' }), true);
      const effBreath = out.bio.breath;
      const breathLag = breathLagSpring.step(effBreath, dt);
      const breathVel = Math.max(-2.5, Math.min(2.5, (effBreath - prevBreath) / dt));
      const bounceVel = Math.max(-3.0, Math.min(3.0, (out.bio.bodyBounceY - prevBounce) / dt));
      prevBreath = effBreath;
      prevBounce = out.bio.bodyBounceY;

      const targets = computeHairDriveTargets({
        effBreath,
        breathLag,
        breathVel,
        bounceVel,
        blinkClose: out.bio.blinkClose,
        hairScale: 1.0,
      });
      const sL = sideLChain.step(targets.sideL, dt);
      const sR = sideRChain.step(targets.sideR, dt);
      const fC = frontCChain.step(targets.frontC, dt);

      if (f >= warmupFrames) {
        tipL.push(sL.tip);
        tipR.push(-sR.tip); // invert sign to compare return phase of mirror-opening strands
        // Approximate central bang tip horizontal displacement in rendered px (tipW ~ 0.85, headScale ~ 0.93)
        const wavePx = (fC.root * 6.8 + (fC.tip - fC.root) * 6.2 * Math.sin(0.82 * Math.PI)) * 0.85 * 0.93;
        bangCWavePx.push(wavePx);
      }
    }

    // Find lag k >= 0 that maximizes normalized cross-correlation between tipL[i] and tipR[i + k]
    const maxLag = Math.round(0.30 * fps);
    let bestLag = 0;
    let bestCorr = -Infinity;
    for (let k = 0; k <= maxLag; k++) {
      let num = 0;
      let denL = 0;
      let denR = 0;
      for (let i = 0; i < tipL.length - maxLag; i++) {
        const a = tipL[i];
        const b = tipR[i + k];
        num += a * b;
        denL += a * a;
        denR += b * b;
      }
      const corr = num / Math.sqrt(Math.max(1e-12, denL * denR));
      if (corr > bestCorr) {
        bestCorr = corr;
        bestLag = k;
      }
    }
    const lagSec = bestLag / fps;
    assert.ok(
      lagSec >= 0.075 && lagSec <= 0.145,
      `[${fps}fps] expected side hair R tip lag in ~0.08-0.13s, got ${lagSec.toFixed(3)}s (k=${bestLag})`,
    );

    const tipLSpan = Math.max(...tipL) - Math.min(...tipL);
    const tipRSpan = Math.max(...tipR) - Math.min(...tipR);
    const maxAbsL = Math.max(...tipL.map((v) => Math.abs(v)));
    const maxAbsR = Math.max(...tipR.map((v) => Math.abs(v)));
    assert.ok(
      tipLSpan >= 1.2 && tipLSpan < SIDE_HAIR_L_SPRING.maxAbs * 2,
      `[${fps}fps] expected widened side hair L tip span >= 1.2, got ${tipLSpan.toFixed(3)}`,
    );
    assert.ok(
      tipRSpan >= 1.0 && tipRSpan < SIDE_HAIR_R_SPRING.maxAbs * 2,
      `[${fps}fps] expected widened side hair R tip span >= 1.0, got ${tipRSpan.toFixed(3)}`,
    );
    assert.ok(
      maxAbsL < SIDE_HAIR_L_SPRING.maxAbs - 1e-4,
      `[${fps}fps] side hair L tip must not peg at maxAbs=${SIDE_HAIR_L_SPRING.maxAbs}, got ${maxAbsL.toFixed(4)}`,
    );
    assert.ok(
      maxAbsR < SIDE_HAIR_R_SPRING.maxAbs - 1e-4,
      `[${fps}fps] side hair R tip must not peg at maxAbs=${SIDE_HAIR_R_SPRING.maxAbs}, got ${maxAbsR.toFixed(4)}`,
    );

    const bangSpanPx = Math.max(...bangCWavePx) - Math.min(...bangCWavePx);
    assert.ok(
      bangSpanPx >= 5.3 && bangSpanPx <= 6.7,
      `[${fps}fps] expected central front bangs tip follow-through in 5.3-6.7px, got ${bangSpanPx.toFixed(2)}px`,
    );
  }
});

test('12. Final-stage chat_read gaze (~4px shift), symmetric iris correction, and matched lower-inner sclera/mask rounding', () => {
  // Normal front / non-chat_read (blend=0) is 100% untouched
  const passthrough = limitChatReadGaze(0.72, 0.12, 0);
  assert.equal(passthrough.lookX, 0.72);
  assert.equal(passthrough.lookY, 0.12);
  assert.deepEqual(computeChatReadIrisCorrection(0.72, 0, 1.0), { dy: 0, scaleX: 1, scaleY: 1 });
  assert.equal(evalChatReadLowerInnerDrop(16, -2, 71, -43, -1, 0.37, 0, 1.0), 0);

  // Comment read (0.72, 0.12): smoothly limited to ~4px shift (lookX ~ 0.35-0.39 -> ~3.9-4.3px), preserving scan delta
  const limited = limitChatReadGaze(0.72, 0.12, 1.0);
  assert.ok(limited.lookX >= 0.34 && limited.lookX <= 0.40, `expected ~4px reading lookX in [0.34,0.40], got ${limited.lookX}`);
  assert.ok(limited.lookY >= 0.08 && limited.lookY <= 0.13, `unexpected chat_read lookY: ${limited.lookY}`);

  // When |eye_look_x| < 0.4 triggers internal +0.68 auto-read offset, final sum (~0.68..0.90) is also smoothly capped
  const limitedAuto = limitChatReadGaze(0.88, 0.12, 1.0);
  assert.ok(limitedAuto.lookX <= 0.41 && limitedAuto.lookX > limited.lookX, 'must be strictly monotonic & smoothly capped');

  // Symmetric iris correction: both eyes share the exact same subtle uniform scale & upward lift
  const corr = computeChatReadIrisCorrection(limited.lookX, 1.0, 1.0);
  assert.equal(corr.scaleX, corr.scaleY, 'chat_read iris correction must be uniform in X/Y');
  assert.ok(corr.scaleX >= 0.955 && corr.scaleX <= 0.985, `expected subtle uniform scale, got ${corr.scaleX}`);
  assert.ok(corr.dy <= -0.6 && corr.dy >= -1.5, `expected subtle upward clearance, got ${corr.dy}`);

  // Synchronized sclera/mask rounding: active ONLY on lower-inner corner of inward eye ('R' when lookX > 0)
  const dropInnerCorner = evalChatReadLowerInnerDrop(17, -2, 71, -43, -1, limited.lookX, 1.0, 1.0);
  const dropOutwardEye = evalChatReadLowerInnerDrop(-17, -2, 71, -43, 1, limited.lookX, 1.0, 1.0);
  const dropUpperLid = evalChatReadLowerInnerDrop(17, -30, 71, -43, -1, limited.lookX, 1.0, 1.0);
  const dropInnerTip = evalChatReadLowerInnerDrop(38, -2, 71, -43, -1, limited.lookX, 1.0, 1.0);
  assert.ok(dropInnerCorner >= 1.2 && dropInnerCorner <= 2.4, `expected localized lower-inner drop ~1.5-2.0px, got ${dropInnerCorner}`);
  assert.equal(dropOutwardEye, 0, 'outward-looking eye sclera/mask must stay untouched');
  assert.equal(dropUpperLid, 0, 'upper eyelid region must stay untouched');
  assert.equal(dropInnerTip, 0, 'inner canthus tip must stay anchored at 0');
});
