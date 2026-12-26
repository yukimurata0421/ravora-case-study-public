/**
 * Deterministic seeded PRNG (Mulberry32).
 * Zero Math.random() / Date.now() / performance.now() usage.
 */
export class SeededPrng {
  private initialSeed: number;
  private state: number;

  constructor(seed = 20261219) {
    this.initialSeed = (seed >>> 0) || 1;
    this.state = this.initialSeed;
  }

  reset(seed?: number): void {
    if (typeof seed === 'number' && Number.isFinite(seed)) {
      this.initialSeed = (seed >>> 0) || 1;
    }
    this.state = this.initialSeed;
  }

  getSeed(): number {
    return this.initialSeed;
  }

  getState(): number {
    return this.state >>> 0;
  }

  /** Uniform float in [0, 1). */
  next(): number {
    let t = (this.state += 0x6d2b79f5);
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  }

  /** Uniform float in [min, max). */
  range(min: number, max: number): number {
    return min + (max - min) * this.next();
  }

  /** Bernoulli trial with probability prob in [0, 1]. */
  chance(prob: number): boolean {
    if (prob <= 0) return false;
    if (prob >= 1) return true;
    return this.next() < prob;
  }

  /** Random sign: -1 or +1. */
  sign(): -1 | 1 {
    return this.next() < 0.5 ? -1 : 1;
  }
}
