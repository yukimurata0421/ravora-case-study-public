import { SpringDamper } from '../physics';
import { NEUTRAL_PARAMS } from '../presets';
import type { AvatarParams, ParamKey } from '../types';
import type { ChannelConfig, MotionProfile, ResolvedTargets, SolvedChannels } from './types';

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

interface DelaySample {
  t: number;
  v: number;
}

/**
 * Deterministic time-indexed ring/history delay line driven strictly by accumulated simTime.
 * Linearly interpolates at (simTime - delaySec). Zero wall-clock dependency.
 */
class DelayLine {
  private buf: DelaySample[] = [];

  reset(initialTime: number, initialValue: number): void {
    this.buf = [{ t: initialTime, v: initialValue }];
  }

  pushAndSample(simTime: number, value: number, delaySec: number): number {
    if (this.buf.length === 0) {
      this.buf.push({ t: simTime, v: value });
      return value;
    }
    const last = this.buf[this.buf.length - 1];
    if (simTime > last.t) {
      this.buf.push({ t: simTime, v: value });
    } else {
      last.v = value;
    }

    const queryT = simTime - Math.max(0, delaySec);
    // Prune samples older than queryT while keeping 1 sample before queryT for interpolation
    while (this.buf.length > 2 && this.buf[1].t <= queryT) {
      this.buf.shift();
    }

    if (queryT <= this.buf[0].t) return this.buf[0].v;
    for (let i = 0; i < this.buf.length - 1; i++) {
      const a = this.buf[i];
      const b = this.buf[i + 1];
      if (queryT >= a.t && queryT <= b.t) {
        const span = b.t - a.t;
        if (span <= 1e-6) return b.v;
        const u = (queryT - a.t) / span;
        return a.v + (b.v - a.v) * u;
      }
    }
    return this.buf[this.buf.length - 1].v;
  }
}

type ChannelGroup = 'gaze' | 'brow_lid' | 'mouth_cheek' | 'lipsync' | 'head';

const PARAM_GROUP: Record<ParamKey, ChannelGroup> = {
  eye_look_x: 'gaze',
  eye_look_y: 'gaze',
  brow_l_y: 'brow_lid',
  brow_r_y: 'brow_lid',
  brow_l_angle: 'brow_lid',
  brow_r_angle: 'brow_lid',
  eye_open_l: 'brow_lid',
  eye_open_r: 'brow_lid',
  eye_smile: 'brow_lid',
  mouth_form: 'mouth_cheek',
  mouth_o: 'mouth_cheek',
  cheek_blush: 'mouth_cheek',
  mouth_open: 'lipsync',
  head_yaw: 'head',
  head_pitch: 'head',
  head_roll: 'head',
};

const ALL_KEYS = Object.keys(NEUTRAL_PARAMS) as ParamKey[];

/**
 * Layer 2 — Per-Channel Temporal Solver.
 * Async per-group delay lines + critically/lightly-underdamped 2nd-order springs:
 *   gaze (0..60ms) -> brow_lid (50..110ms) -> mouth_cheek (80..140ms) -> head (150..280ms)
 *   lipsync (mouth_open): 0ms immediate channel for tight audio sync.
 * Includes phase cohesion scaling per transitionEpoch to avoid split-timing artifacts.
 */
export class TemporalSolver {
  private simTime = 0;
  private delays = {} as Record<ParamKey, DelayLine>;
  private springs = {} as Record<ParamKey, SpringDamper>;
  private lastEpoch = -1;
  private cohesionScale = 1.0;
  private prevLookX = 0;
  private prevLookY = 0;
  private prevYaw = 0;
  private lastProfileSignature = '';

  constructor(profile: MotionProfile) {
    for (const k of ALL_KEYS) {
      this.delays[k] = new DelayLine();
    }
    this.rebuildSprings(profile, NEUTRAL_PARAMS);
    this.reset(NEUTRAL_PARAMS);
  }

  private profileSignature(profile: MotionProfile): string {
    const c = profile.channels;
    return [
      c.gaze.omega, c.gaze.damping,
      c.brow_lid.omega, c.brow_lid.damping,
      c.mouth_cheek.omega, c.mouth_cheek.damping,
      c.lipsync.omega, c.lipsync.damping,
      c.head.omega, c.head.damping,
    ].join('|');
  }

  private rebuildSprings(profile: MotionProfile, seedValues: AvatarParams): void {
    const maxAbsFor = (k: ParamKey): number => (k === 'eye_open_l' || k === 'eye_open_r' ? 1.35 : 1.25);
    for (const k of ALL_KEYS) {
      const cfg: ChannelConfig = profile.channels[PARAM_GROUP[k]];
      const prevVal = this.springs[k]?.value ?? seedValues[k];
      const sp = new SpringDamper(
        Math.max(1.0, cfg.omega),
        clamp(cfg.damping, 0.35, 1.5),
        maxAbsFor(k),
      );
      sp.reset(prevVal);
      this.springs[k] = sp;
    }
    this.lastProfileSignature = this.profileSignature(profile);
  }

  reset(initial: AvatarParams = NEUTRAL_PARAMS): void {
    this.simTime = 0;
    this.lastEpoch = -1;
    this.cohesionScale = 1.0;
    this.prevLookX = initial.eye_look_x;
    this.prevLookY = initial.eye_look_y;
    this.prevYaw = initial.head_yaw;
    for (const k of ALL_KEYS) {
      this.delays[k].reset(0, initial[k]);
      this.springs[k].reset(initial[k]);
    }
  }

  snap(values: AvatarParams): void {
    this.prevLookX = values.eye_look_x;
    this.prevLookY = values.eye_look_y;
    this.prevYaw = values.head_yaw;
    for (const k of ALL_KEYS) {
      this.delays[k].reset(this.simTime, values[k]);
      this.springs[k].reset(values[k]);
    }
  }

  step(dt: number, resolved: ResolvedTargets, profile: MotionProfile): SolvedChannels {
    const h = clamp(dt, 1e-4, 0.05);
    this.simTime += h;

    if (this.profileSignature(profile) !== this.lastProfileSignature) {
      this.rebuildSprings(profile, resolved.targets);
    }

    // Update transition phase cohesion scaling on each new emotion transition epoch
    if (resolved.transitionEpoch !== this.lastEpoch) {
      this.lastEpoch = resolved.transitionEpoch;
      this.cohesionScale = clamp(resolved.transitionMs / 350, 0.35, 1.35);
    }

    const maxSpreadSec = clamp(profile.channels.phase_cohesion_max_spread_ms / 1000, 0.05, 0.40);
    const baseDelaySec = (g: ChannelGroup): number => {
      if (g === 'lipsync') return 0;
      const raw = (profile.channels[g].delay_ms / 1000) * this.cohesionScale;
      return clamp(raw, 0, maxSpreadSec);
    };

    const groupDelays: Record<ChannelGroup, number> = {
      gaze: clamp(baseDelaySec('gaze'), 0, 0.06),
      brow_lid: clamp(baseDelaySec('brow_lid'), 0, maxSpreadSec),
      mouth_cheek: clamp(baseDelaySec('mouth_cheek'), 0, maxSpreadSec),
      lipsync: 0,
      head: clamp(baseDelaySec('head'), 0, Math.min(0.28, maxSpreadSec + 0.08)),
    };

    const out = { ...NEUTRAL_PARAMS };
    for (const k of ALL_KEYS) {
      const grp = PARAM_GROUP[k];
      const delayedTarget = this.delays[k].pushAndSample(this.simTime, resolved.targets[k], groupDelays[grp]);
      out[k] = this.springs[k].step(delayedTarget, h);
    }

    const gazeJump = Math.hypot(resolved.targets.eye_look_x - this.prevLookX, resolved.targets.eye_look_y - this.prevLookY);
    const headTurnDelta = Math.abs(resolved.targets.head_yaw - this.prevYaw);
    this.prevLookX = resolved.targets.eye_look_x;
    this.prevLookY = resolved.targets.eye_look_y;
    this.prevYaw = resolved.targets.head_yaw;

    return { params: out, gazeJump, headTurnDelta };
  }
}
