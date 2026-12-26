import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { RayAvatarRig } from '../../rig';
import { FrontActingController, zeroFrontActingOutput } from '../../frontActing';
import type { FrontActingInput } from '../../frontActing';

const neutral: FrontActingInput = {
  state: 'idle', microEnabled: true, gazeMode: 'camera', activeGazeMode: 'camera',
  browY: 0, browAngle: 0, preSpeechCue: false, mouthOpen: 0, mouthForm: 0.15, eyeSmile: 0,
  eyeOpenL: 1, eyeOpenR: 1, extLookX: 0, extLookY: 0,
};

test('正面で聞く動作は視線が先、同じ状態を送り続けても一度だけ反応する', () => {
  for (const fps of [25, 30, 60]) {
    const acting = new FrontActingController(127);
    const samples = Array.from({length: fps * 2}, () =>
      acting.step(1 / fps, {...neutral, state: 'listening'}));
    const first = samples.slice(0, Math.floor(fps * 0.08));
    assert.ok(first.some(f => Math.hypot(f.lookX, f.lookY) > 0));
    assert.ok(first.every(f => !f.browYOffset && !f.eyeOpenOffset));
    const peak = Math.max(...samples.map(f => f.browYOffset));
    assert.ok(peak * 6.05 > 2 && peak * 6.05 <= 3.1);
    const wide = samples.findIndex(f => f.eyeOpenOffset > .06);
    const warm = samples.findIndex(f => f.eyeOpenOffset < -.06 && f.mouthCornerLift > .35);
    assert.ok(wide > 0 && warm > wide && warm / fps < 1);
    const minEyeOpen = Math.min(...samples.map(f => f.eyeOpenOffset));
    const peakEyeSmile = Math.max(...samples.map(f => f.eyeSmileOffset));
    const peakMouthCorner = Math.max(...samples.map(f => f.mouthCornerLift));
    const peakMouthForm = Math.max(...samples.map(f => f.mouthFormOffset));
    assert.ok(minEyeOpen <= -.06 && minEyeOpen >= -.095);
    assert.ok(peakEyeSmile >= .14 && peakEyeSmile <= .21);
    assert.ok(peakMouthCorner >= .36 && peakMouthCorner <= .52);
    assert.ok(peakMouthForm >= .03 && peakMouthForm <= .05);
    assert.ok(samples.slice(-fps / 2).every(f => f.mouthCornerLift < .13));
    assert.ok(samples.slice(-fps / 2).every(f => f.browYOffset < peak * .75));
  }
});

test('予備動作と発話開始が重なっても、吸気は一度だけで語尾の呼気に続く', () => {
  for (const fps of [25, 30, 60]) {
    const acting = new FrontActingController(127);
    const states = Array.from({length: fps * 3}, (_, i) => {
      const t = i / fps;
      return t < 0.16 ? 'listening' : t < 1.84 ? 'speaking' : t < 2.34 ? 'cooldown' : 'idle';
    });
    const values = states.map((state, i) => acting.step(1 / fps, {
      ...neutral, state, preSpeechCue: i / fps < 0.20,
    }));
    const positive = values.map(f => f.breathBoost > .1);
    assert.equal(positive.filter((x, i) => x && !positive[i - 1]).length, 1);
    const inhaleIdx = values.findIndex(f => f.breathBoost > .1);
    assert.ok(inhaleIdx >= 0 && inhaleIdx / fps < 0.16);
    const speakStart = states.indexOf('speaking');
    const speakEnd = states.indexOf('cooldown');
    assert.ok(values.slice(speakStart, speakEnd).every(f => f.mouthCornerLift === 0));
    const endWindow = values.slice(speakEnd);
    const exhaleIdx = endWindow.findIndex(f => f.breathBoost < -.1);
    const endSmileIdx = endWindow.findIndex(f => f.eyeOpenOffset < -.035 && f.mouthCornerLift > .25);
    assert.ok(exhaleIdx >= 0 && exhaleIdx / fps < 0.20);
    assert.ok(endSmileIdx > exhaleIdx && endSmileIdx / fps >= 0.25 && endSmileIdx / fps < 0.60);
    assert.ok(endWindow.some(f => f.breathBoost < -.1 && f.mouthCornerLift > .25));
    const endMinEyeOpen = Math.min(...endWindow.map(f => f.eyeOpenOffset));
    const endPeakEyeSmile = Math.max(...endWindow.map(f => f.eyeSmileOffset));
    const endPeakMouthCorner = Math.max(...endWindow.map(f => f.mouthCornerLift));
    const endPeakMouthForm = Math.max(...endWindow.map(f => f.mouthFormOffset));
    assert.ok(endMinEyeOpen <= -.04 && endMinEyeOpen >= -.065);
    assert.ok(endPeakEyeSmile >= .11 && endPeakEyeSmile <= .16);
    assert.ok(endPeakMouthCorner >= .28 && endPeakMouthCorner <= .42);
    assert.ok(endPeakMouthForm >= .03 && endPeakMouthForm <= .05);
    assert.ok(Math.abs(values.at(-1)!.breathBoost) < .01);
    assert.ok(values.at(-1)!.mouthCornerLift < .01);
  }
});

test('ウインク、悲しみ、笑顔には聞き始めの微笑みを重ねない', () => {
  for (const expression of [{eyeOpenL: 0}, {mouthForm: -.8}, {browAngle: -.6}, {eyeSmile: .8}]) {
    const acting = new FrontActingController(127);
    for (let i = 0; i < 45; i++) {
      const result = acting.step(1 / 30, {...neutral, ...expression, state: 'listening'});
      assert.equal(result.mouthCornerLift, 0);
      assert.equal(result.eyeSmileOffset, 0);
    }
  }
});

test('外部視線・閉眼・笑顔・口パクに重ねない。微動オフと静止時はゼロ', () => {
  const acting = new FrontActingController(127);
  for (let i = 0; i < 60; i++) {
    const v = acting.step(1 / 30, {
      ...neutral, state: 'listening', extLookX: .8, eyeSmile: 1,
      eyeOpenL: 0, eyeOpenR: 0, mouthOpen: .75, mouthForm: .88,
    });
    for (const x of [v.lookX, v.lookY, v.eyeOpenOffset, v.eyeSmileOffset, v.mouthFormOffset, v.mouthCornerLift]) {
      assert.equal(Math.abs(x), 0);
    }
  }
  assert.deepEqual(acting.step(0, neutral), zeroFrontActingOutput());
  assert.deepEqual(acting.step(.04, {...neutral, microEnabled: false}), zeroFrontActingOutput());
});

test('正面の動きは同じseedと入力列なら再現し、割り込みと長い聞き取りでも有限値を保つ', () => {
  const acting = new FrontActingController(127);
  function play() {
    acting.reset(127);
    return Array.from({length: 390}, (_, i) => {
      const state = i < 200 ? 'listening' : i < 280 ? 'speaking' : i < 300 ? 'interrupted' : 'idle';
      const v = acting.step(1 / 30, {
        ...neutral, state, mouthOpen: state === 'speaking' ? Math.max(0, .7*Math.sin(i * .7)) : 0,
      });
      assert.ok(Object.values(v).every(Number.isFinite));
      return v;
    });
  }
  assert.deepEqual(play(), play());
});

test('向きの指示を受けても、入力値だけを保持し横向きや余計なまばたきを出さない', () => {
  // Pixi の描画は verify_v4_front.py に任せ、ここでは実物のリグの更新経路を通す。
  const meta = JSON.parse(readFileSync('../../src/ravora/web/live/ray-v4/assets/parts_meta.json', 'utf8'));
  const rig = Reflect.construct(RayAvatarRig, [meta]) as RayAvatarRig;
  for (const mode of ['pipeline', 'legacy'] as const) {
    rig.setMotionMode(mode);
    rig.setCameraMotionEnabled(false);
    function play(turn: boolean) {
      rig.resetSimulation(127);
      rig.setGazeMode('camera');
      rig.setState('listening');
      return Array.from({length: 100}, (_, i) => {
        if (turn && i % 20 === 0) {
          const side = i % 40 === 0 ? 1 : -1;
          rig.setParams({head_yaw: side, head_pitch: -side, head_roll: side}, 0);
          assert.equal(rig.getTargetParams().head_yaw, side);
        }
        if (i === 0) rig.snapToTargets();
        rig.update(.04);
        const p = rig.getCurrentParams();
        assert.deepEqual([p.head_yaw, p.head_pitch, p.head_roll], [0, 0, 0]);
        const t = rig.getMotionTelemetry();
        assert.equal(t.nanGuards, 0);
        assert.notEqual(t.lastBlinkReason, 'head_turn');
        assert.deepEqual(rig.getCameraPose(), {scale: 1, y: 0});
        return [p, t.blinkCount, rig.getLipGlossDebugState().lightLocal];
      });
    }
    assert.deepEqual(play(true), play(false));
  }
});

test('発話口パク中の0.5秒コメント往復で同一プリセット再送時にemotion_change二重まばたきを起こさない', () => {
  const meta = JSON.parse(readFileSync('../../src/ravora/web/live/ray-v4/assets/parts_meta.json', 'utf8'));
  const rig = Reflect.construct(RayAvatarRig, [meta]) as RayAvatarRig;
  rig.setMotionProfile(JSON.parse(readFileSync('../../src/ravora/web/live/ray-v4/assets/motion_profile.json', 'utf8')));
  rig.setMicroEnabled(true);
  rig.setCameraMotionEnabled(false);
  rig.resetSimulation(20261219);

  let prevBlinks = 0;
  const eventsFrom60: Array<[number, string]> = [];
  for (let f = 0; f <= 82; f++) {
    if (f === 0 || f === 60 || f === 75) {
      const chat = f === 60;
      rig.setEmotion('neutral', 0.9, 420);
      rig.setParams({ eye_look_x: chat ? 0.72 : 0, eye_look_y: chat ? 0.12 : 0 }, 420);
      rig.setGazeMode(chat ? 'chat_read' : 'auto');
      rig.setState('speaking');
    }
    rig.setLipsync(0.72, 0.2364, { mouth_o: 0 });
    rig.update(1 / 30);

    const t = rig.getMotionTelemetry();
    assert.equal(t.nanGuards, 0);
    if (t.blinkCount !== prevBlinks) {
      if (f >= 60) eventsFrom60.push([f, t.lastBlinkReason]);
      prevBlinks = t.blinkCount;
    }
  }

  assert.equal(
    eventsFrom60.length,
    1,
    `expected exactly 1 blink from frame 60 onward, got ${JSON.stringify(eventsFrom60)}`,
  );
  assert.ok(
    eventsFrom60.every(([, reason]) => reason !== 'emotion_change'),
    `unexpected emotion_change blink during same-preset speaking chat_read: ${JSON.stringify(eventsFrom60)}`,
  );
  assert.ok(rig.getCurrentParams().mouth_open > 0.5, 'mouth_open must remain open during speaking lipsync');
});
