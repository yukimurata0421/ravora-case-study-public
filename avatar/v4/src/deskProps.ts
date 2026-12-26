import { BlurFilter, Container, Graphics, Sprite, Texture } from 'pixi.js';

export type PendulumStyle = 'double' | 'cradle';

/**
 * Realtime animated props for RAY V4's Ray's Desk broadcast screen (1920x1080 virtual coords):
 *   1. The Swinging Sticks Kinetic Sculpture (lower-right cabinet top, x=1736, baseY=884):
 *      - 'double': Authentic "The Swinging Sticks" double-rod kinetic sculpture with curved
 *        brushed-aluminum A-frame stand, sleek matte-black base, and two off-center balanced
 *        anodized-silver rods driven by RK4 rigid-rod double-pendulum physics with gentle
 *        magnetic-pulse energy regulation for hypnotic perpetual motion.
 *      - 'cradle': Concept-art-inspired 3-ball brass pendulum stand.
 *   2. Warm Mug Steam (lower-left cup, x=338, baseY=994):
 *      - Soft translucent rising vapor wisps with layered sine-curl drift.
 */
export class DeskPropsOverlay {
  readonly root = new Container();
  private readonly ambientLayer = new Container();
  private readonly fairySprites: Array<{ spr: Sprite; phase: number }> = [];
  private readonly warmWashTop: Sprite | null;
  private readonly coolWindowGlow: Sprite | null;
  private readonly bgParallaxLayer = new Container();
  private readonly fgParallaxLayer = new Container();
  private readonly pendulumG = new Graphics();
  private readonly pendulumBlur = new BlurFilter({ strength: 1.6, quality: 3 });
  private readonly steamLayer = new Container();
  private readonly steamPuffs: Array<{
    spr: Sprite;
    phase: number;
    speed: number;
    ox: number;
    driftAmp: number;
    driftFreq: number;
    maxHeight: number;
    baseScale: number;
    peakAlpha: number;
  }> = [];

  private style: PendulumStyle = 'double';
  private enabled = true;
  private timeSec = 0;

  // Dynamic room lighting intensities driven by SceneLightingModel
  private fairyGlowAlpha = 0.42;
  private warmWashAlpha = 0.09;
  private coolWindowAlpha = 0.07;

  // "The Swinging Sticks" authentic electromagnetic-coil driven double-rod pendulum (RK4)
  private th1 = 2.35;
  private w1 = 1.45;
  private th2 = -1.15;
  private w2 = -2.10;
  private readonly L1 = 86;
  private readonly L2 = 64;
  private readonly m1 = 1.25;
  private readonly m2 = 0.78;
  // Balanced off-center rods have low effective gravity -> slow, floating, hypnotic rotation!
  private readonly g = 145;
  private coilDir = 1;

  constructor() {
    // Build truly smooth radial-gradient textures ONCE (zero hard ellipse edges!)
    const bulbTex = DeskPropsOverlay.makeRadialGlowTexture(160, [
      [0.0, 'rgba(255, 248, 224, 0.85)'],
      [0.25, 'rgba(255, 224, 166, 0.42)'],
      [0.60, 'rgba(255, 196, 120, 0.12)'],
      [1.0, 'rgba(255, 185, 100, 0.0)'],
    ]);
    const warmTex = DeskPropsOverlay.makeRadialGlowTexture(256, [
      [0.0, 'rgba(255, 194, 128, 0.55)'],
      [0.45, 'rgba(255, 182, 114, 0.22)'],
      [1.0, 'rgba(255, 172, 104, 0.0)'],
    ]);
    const coolTex = DeskPropsOverlay.makeRadialGlowTexture(256, [
      [0.0, 'rgba(116, 160, 240, 0.50)'],
      [0.45, 'rgba(88, 128, 214, 0.20)'],
      [1.0, 'rgba(72, 110, 196, 0.0)'],
    ]);

    if (warmTex) {
      const s = new Sprite(warmTex);
      s.anchor.set(0.5);
      s.position.set(960, 60);
      s.scale.set(10.5, 3.6);
      s.blendMode = 'screen';
      this.ambientLayer.addChild(s);
      this.warmWashTop = s;
    } else {
      this.warmWashTop = null;
    }

    if (coolTex) {
      const s = new Sprite(coolTex);
      s.anchor.set(0.5);
      s.position.set(840, 380);
      s.scale.set(4.6, 3.4);
      s.blendMode = 'screen';
      this.ambientLayer.addChild(s);
      this.coolWindowGlow = s;
    } else {
      this.coolWindowGlow = null;
    }

    if (bulbTex) {
      const bulbs: Array<[number, number, number]> = [
        [108, 34, 0.0],
        [285, 36, 0.9],
        [462, 24, 1.7],
        [635, 22, 2.5],
        [812, 20, 3.3],
        [988, 20, 4.1],
        [1164, 24, 4.9],
        [1336, 36, 5.7],
        [1515, 38, 0.5],
        [1690, 32, 1.4],
        [1862, 26, 2.2],
      ];
      for (const [bx, by, ph] of bulbs) {
        const spr = new Sprite(bulbTex);
        spr.anchor.set(0.5);
        spr.position.set(bx, by);
        spr.blendMode = 'screen';
        this.ambientLayer.addChild(spr);
        this.fairySprites.push({ spr, phase: ph });
      }
    }

    // Apply subtle background-plane Depth-of-Field blur to the pendulum so it sits naturally
    // behind RAY (and dynamically deepens when RAY leans closer to the camera!)
    this.pendulumG.filters = [this.pendulumBlur];
    this.pendulumG.alpha = 0.84;

    // Build ultra-soft warm vapor puff sprites for natural, blended coffee steam (zero hard strokes!)
    const steamTex = DeskPropsOverlay.makeRadialGlowTexture(96, [
      [0.0, 'rgba(250, 238, 226, 0.44)'],
      [0.38, 'rgba(246, 232, 220, 0.20)'],
      [0.72, 'rgba(242, 226, 214, 0.06)'],
      [1.0, 'rgba(240, 224, 212, 0.0)'],
    ]);
    if (steamTex) {
      const puffCount = 16;
      for (let i = 0; i < puffCount; i++) {
        const spr = new Sprite(steamTex);
        spr.anchor.set(0.5);
        spr.blendMode = 'screen';
        this.steamLayer.addChild(spr);
        this.steamPuffs.push({
          spr,
          phase: i / puffCount,
          speed: 0.18 + (i % 5) * 0.022,
          ox: ((i % 7) - 3) * 8.5,
          driftAmp: 12 + (i % 4) * 5.5,
          driftFreq: 1.6 + (i % 3) * 0.45,
          maxHeight: 135 + (i % 4) * 24,
          baseScale: 0.48 + (i % 3) * 0.14,
          peakAlpha: 0.22 + (i % 3) * 0.04,
        });
      }
    }

    // Pivot parallax layers at 1920x1080 screen center so they stay 0.0px locked to deskBgImg & deskFgImg!
    this.bgParallaxLayer.pivot.set(960, 540);
    this.bgParallaxLayer.position.set(960, 540);
    this.bgParallaxLayer.addChild(this.ambientLayer);
    this.bgParallaxLayer.addChild(this.pendulumG);

    this.fgParallaxLayer.pivot.set(960, 540);
    this.fgParallaxLayer.position.set(960, 540);
    this.fgParallaxLayer.addChild(this.steamLayer);

    this.root.addChild(this.bgParallaxLayer);
    this.root.addChild(this.fgParallaxLayer);
    this.drawFrame();
  }

  private steamOffsetY = 0;

  setSteamOffsetY(dy: number): void {
    this.steamOffsetY = dy;
    this.fgParallaxLayer.position.set(960, 540 + dy);
  }

  /**
   * Synchronize background pendulum DoF focus blur with RAY's virtual camera zoom
   * while keeping all prop positions & frame bounds 100% locked.
   */
  setCameraDepth(zoomT: number, _camY: number): void {
    const z = zoomT < 0 ? 0 : zoomT > 1 ? 1 : zoomT;
    this.bgParallaxLayer.scale.set(1.0);
    this.bgParallaxLayer.position.set(960, 540);
    this.fgParallaxLayer.scale.set(1.0);
    this.fgParallaxLayer.position.set(960, 540 + this.steamOffsetY);
    this.pendulumBlur.strength = 1.55 + z * 1.55;
    this.pendulumG.alpha = 0.84 - z * 0.09;
  }

  private static makeRadialGlowTexture(size: number, stops: Array<[number, string]>): Texture | null {
    if (typeof document === 'undefined') return null;
    const canvas = document.createElement('canvas');
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    const half = size * 0.5;
    const grad = ctx.createRadialGradient(half, half, 0, half, half, half);
    for (const [offset, color] of stops) {
      grad.addColorStop(offset, color);
    }
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, size, size);
    return Texture.from(canvas);
  }

  setLighting(fairyGlowAlpha: number, warmWashAlpha: number, coolWindowAlpha: number): void {
    this.fairyGlowAlpha = fairyGlowAlpha;
    this.warmWashAlpha = warmWashAlpha;
    this.coolWindowAlpha = coolWindowAlpha;
    this.drawAmbientLights();
  }

  setStyle(style: PendulumStyle): void {
    this.style = style;
    this.drawFrame();
  }

  getStyle(): PendulumStyle {
    return this.style;
  }

  setVisible(visible: boolean): void {
    this.enabled = visible;
    this.root.visible = visible;
  }

  update(dtSec: number): void {
    if (!this.enabled) return;
    const dt = Math.min(Math.max(dtSec, 0), 0.05);
    this.timeSec += dt;

    if (this.style === 'double') {
      // Sub-step RK4 for rock-solid physical stability
      const subSteps = 4;
      const h = dt / subSteps;
      for (let i = 0; i < subSteps; i++) {
        this.stepDoublePendulumRK4(h);
      }

      // Compute true physical normalized energy (1.0 = rod1 inverted at top)
      const gOverL1 = this.g / this.L1;
      const gOverL2 = this.g / this.L2;
      const ke = 0.5 * (this.w1 * this.w1 / gOverL1) + 0.35 * (this.w2 * this.w2 / gOverL2);
      const pe = (1 - Math.cos(this.th1)) + 0.45 * (1 - Math.cos(this.th2));
      const normEnergy = ke + pe;

      // Authentic electromagnetic coil pulse inside the base:
      // fires smoothly when either end of Rod 1 passes near the bottom coil (|cos(th1)| > 0.88)
      const nearCoil = Math.max(0, Math.abs(Math.cos(this.th1)) - 0.86) / 0.14;
      if (nearCoil > 0 && normEnergy < 2.65) {
        const dir = Math.abs(this.w1) > 0.18 ? Math.sign(this.w1) : (this.coilDir = -this.coilDir);
        const deficit = Math.max(0, 2.55 - normEnergy);
        const pulse = dir * nearCoil * (1.2 + deficit * 1.45) * dt;
        this.w1 += pulse;
        this.w2 -= pulse * 0.25;
      }

      // Gentle magnetic eddy-current ceiling so it glides continuously without frantic spinning
      if (normEnergy > 3.15) {
        const damp = Math.exp(-0.55 * (normEnergy - 3.15) * dt);
        this.w1 *= damp;
        this.w2 *= damp;
      } else {
        // Tiny realistic bearing friction (offset by the base coil)
        const drag = Math.exp(-0.025 * dt);
        this.w1 *= drag;
        this.w2 *= drag;
      }

      // Hard safety cap on angular velocity
      this.w1 = Math.max(-3.8, Math.min(3.8, this.w1));
      this.w2 = Math.max(-5.5, Math.min(5.5, this.w2));
    }

    this.drawFrame();
  }

  private deriv(th1: number, w1: number, th2: number, w2: number): [number, number, number, number] {
    const { m1, m2, L1, L2, g } = this;
    const d = th1 - th2;
    const sinD = Math.sin(d);
    const cosD = Math.cos(d);
    const denom = 2 * m1 + m2 - m2 * Math.cos(2 * d);

    const a1 =
      (-g * (2 * m1 + m2) * Math.sin(th1) -
        m2 * g * Math.sin(th1 - 2 * th2) -
        2 * sinD * m2 * (w2 * w2 * L2 + w1 * w1 * L1 * cosD)) /
      (L1 * denom);

    const a2 =
      (2 *
        sinD *
        (w1 * w1 * L1 * (m1 + m2) +
          g * (m1 + m2) * Math.cos(th1) +
          w2 * w2 * L2 * m2 * cosD)) /
      (L2 * denom);

    return [w1, a1, w2, a2];
  }

  private stepDoublePendulumRK4(h: number): void {
    const { th1, w1, th2, w2 } = this;
    const k1 = this.deriv(th1, w1, th2, w2);
    const k2 = this.deriv(th1 + 0.5 * h * k1[0], w1 + 0.5 * h * k1[1], th2 + 0.5 * h * k1[2], w2 + 0.5 * h * k1[3]);
    const k3 = this.deriv(th1 + 0.5 * h * k2[0], w1 + 0.5 * h * k2[1], th2 + 0.5 * h * k2[2], w2 + 0.5 * h * k2[3]);
    const k4 = this.deriv(th1 + h * k3[0], w1 + h * k3[1], th2 + h * k3[2], w2 + h * k3[3]);

    this.th1 += (h / 6) * (k1[0] + 2 * k2[0] + 2 * k3[0] + k4[0]);
    this.w1 += (h / 6) * (k1[1] + 2 * k2[1] + 2 * k3[1] + k4[1]);
    this.th2 += (h / 6) * (k1[2] + 2 * k2[2] + 2 * k3[2] + k4[2]);
    this.w2 += (h / 6) * (k1[3] + 2 * k2[3] + 2 * k3[3] + k4[3]);
  }

  private drawBrassSphere(g: Graphics, x: number, y: number, r: number): void {
    // Base bronze-gold
    g.circle(x, y, r).fill({ color: 0xb68b44, alpha: 0.98 });
    // Warm mid-brass highlight
    g.circle(x - r * 0.16, y - r * 0.16, r * 0.72).fill({ color: 0xd9b263, alpha: 0.92 });
    // Crisp specular dot
    g.circle(x - r * 0.32, y - r * 0.32, r * 0.28).fill({ color: 0xfff0c4, alpha: 0.92 });
    // Subtle dark rim
    g.circle(x, y, r).stroke({ width: 1.5, color: 0x5c411c, alpha: 0.85 });
  }

  private drawAluminumStick(
    g: Graphics,
    ax: number,
    ay: number,
    bx: number,
    by: number,
    thickness: number,
  ): void {
    const dx = bx - ax;
    const dy = by - ay;
    const len = Math.hypot(dx, dy) || 1;
    // Perpendicular unit vector & dynamic room-light catch angle
    const nx = -dy / len;
    const ny = dx / len;
    // Light comes from upper-left/ceiling (0.35, -0.94): metallic sheen brightens as rod aligns to catch light
    const lightCatch = Math.abs(nx * 0.35 + ny * -0.94);
    const sheenAlpha = 0.40 + 0.42 * lightCatch;

    // Soft cast shadow behind stick for depth against the warm wall
    g.moveTo(ax + 3, ay + 4)
      .lineTo(bx + 3, by + 4)
      .stroke({ width: thickness + 2.5, color: 0x241612, alpha: 0.16, cap: 'round' });
    // Soft painted anime contour line (warm espresso-charcoal, never harsh pure black)
    g.moveTo(ax, ay)
      .lineTo(bx, by)
      .stroke({ width: thickness + 2.0, color: 0x3b2c25, alpha: 0.68, cap: 'round' });
    // Warm anodized champagne-aluminum core harmonized with the cozy room lights
    g.moveTo(ax, ay)
      .lineTo(bx, by)
      .stroke({ width: thickness, color: 0xb2a498, alpha: 0.96, cap: 'round' });
    // Angle-reactive brushed-metal highlight along the lit bevel
    const off = thickness * 0.20;
    g.moveTo(ax + nx * off, ay + ny * off)
      .lineTo(bx + nx * off, by + ny * off)
      .stroke({ width: Math.max(1.3, thickness * 0.36), color: 0xf6e8d8, alpha: sheenAlpha, cap: 'round' });
  }

  private drawPendulum(): void {
    const g = this.pendulumG;
    g.clear();

    // Positioned cleanly on the painted right side-cabinet top (x=1736, baseY=884 in 1920x1080 space)
    const cx = 1736;
    const baseY = 884;

    if (this.style === 'double') {
      // === Authentic "The Swinging Sticks" Desktop Kinetic Sculpture ===
      const pivotY = 744;

      // Layered soft contact shadow grounded on the wooden cabinet top
      g.ellipse(cx + 2, baseY + 5, 108, 12).fill({ color: 0x1a0e0a, alpha: 0.28 });
      g.ellipse(cx + 1, baseY + 3, 94, 7).fill({ color: 0x140a07, alpha: 0.44 });

      // Sleek 3D-beveled matte dark-espresso/black weighted base harmonized to the cabinet
      g.roundRect(cx - 94, baseY - 12, 188, 15, 3).fill({ color: 0x27201e, alpha: 0.98 });
      // Slightly lighter top face for subtle cabinet perspective
      g.roundRect(cx - 92, baseY - 15, 184, 5, 2).fill({ color: 0x3a302d, alpha: 0.96 });
      g.roundRect(cx - 94, baseY - 15, 188, 18, 3).stroke({ width: 1.3, color: 0x1a1311, alpha: 0.78 });
      // Warm room-lamp specular rim along top front edge
      g.moveTo(cx - 88, baseY - 11).lineTo(cx + 88, baseY - 11).stroke({ width: 1.2, color: 0x8b7768, alpha: 0.55 });

      // Gracefully curved brushed-aluminum A-frame legs with subtle front/back depth
      const drawCurvedLeg = (
        x0: number,
        y0: number,
        cpx: number,
        cpy: number,
        x1: number,
        y1: number,
        isBack: boolean,
      ) => {
        const w = isBack ? 3.8 : 4.4;
        const bodyCol = isBack ? 0x998b80 : 0xb5a699;
        g.moveTo(x0, y0).quadraticCurveTo(cpx, cpy, x1, y1).stroke({ width: w + 2.0, color: 0x3b2c25, alpha: 0.60, cap: 'round' });
        g.moveTo(x0, y0).quadraticCurveTo(cpx, cpy, x1, y1).stroke({ width: w, color: bodyCol, alpha: 0.96, cap: 'round' });
        g.moveTo(x0 - 0.7, y0).quadraticCurveTo(cpx - 0.7, cpy, x1 - 0.7, y1).stroke({ width: 1.3, color: 0xf4e4d2, alpha: isBack ? 0.45 : 0.72, cap: 'round' });
      };
      // Right leg slightly recessed, left leg slightly forward for natural 3D desk perspective
      drawCurvedLeg(cx + 62, baseY - 14, cx + 38, baseY - 82, cx + 2, pivotY, true);
      drawCurvedLeg(cx - 64, baseY - 13, cx - 38, baseY - 82, cx - 2, pivotY, false);

      // Rod 1 (Primary Long Stick): off-center pivot (short counterweight tail 50px, long arm 94px)
      const u1x = Math.sin(this.th1);
      const u1y = Math.cos(this.th1);
      const r1TailX = cx - u1x * 50;
      const r1TailY = pivotY - u1y * 50;
      const r1TipX = cx + u1x * 94;
      const r1TipY = pivotY + u1y * 94;

      // Joint 2 sits near the long tip of Rod 1 (86px from central pivot)
      const j2x = cx + u1x * this.L1;
      const j2y = pivotY + u1y * this.L1;

      // Rod 2 (Secondary Stick): off-center pivot at Joint 2 (short tail 28px, long arm 74px)
      const u2x = Math.sin(this.th2);
      const u2y = Math.cos(this.th2);
      const r2TailX = j2x - u2x * 28;
      const r2TailY = j2y - u2y * 28;
      const r2TipX = j2x + u2x * 74;
      const r2TipY = j2y + u2y * 74;

      // Draw Rod 1 + central bearing pin
      this.drawAluminumStick(g, r1TailX, r1TailY, r1TipX, r1TipY, 6.8);
      g.circle(cx, pivotY, 4.0).fill({ color: 0x5c4f47, alpha: 0.95 });
      g.circle(cx - 0.7, pivotY - 0.7, 1.6).fill({ color: 0xf7e9d8, alpha: 0.85 });

      // Draw Rod 2 + secondary bearing pin
      this.drawAluminumStick(g, r2TailX, r2TailY, r2TipX, r2TipY, 5.4);
      g.circle(j2x, j2y, 3.2).fill({ color: 0x564942, alpha: 0.95 });
      g.circle(j2x - 0.5, j2y - 0.5, 1.3).fill({ color: 0xf7e9d8, alpha: 0.85 });
    } else {
      // Concept-art 3-ball brass pendulum stand (smooth alternating Newton's cradle / harmonic swing)
      const topY = 684;
      g.ellipse(cx, baseY + 6, 86, 12).fill({ color: 0x160d09, alpha: 0.42 });
      g.roundRect(cx - 78, baseY - 12, 156, 18, 4).fill({ color: 0x261c18, alpha: 0.98 });
      g.roundRect(cx - 72, baseY - 16, 144, 6, 2).fill({ color: 0x423127, alpha: 0.98 });
      g.moveTo(cx - 72, baseY - 16).lineTo(cx + 72, baseY - 16).stroke({ width: 1.5, color: 0xd4ad62, alpha: 0.65 });

      g.moveTo(cx - 56, baseY - 16).lineTo(cx - 12, topY).stroke({ width: 5, color: 0x8c6831, alpha: 0.95 });
      g.moveTo(cx + 56, baseY - 16).lineTo(cx + 12, topY).stroke({ width: 5, color: 0x8c6831, alpha: 0.95 });
      g.moveTo(cx - 54, baseY - 16).lineTo(cx - 10, topY).stroke({ width: 2.2, color: 0xe2be74, alpha: 0.85 });
      g.moveTo(cx + 54, baseY - 16).lineTo(cx + 10, topY).stroke({ width: 2.2, color: 0xe2be74, alpha: 0.85 });

      g.moveTo(cx - 64, topY).lineTo(cx + 64, topY).stroke({ width: 6, color: 0xb99149, alpha: 0.98 });
      g.moveTo(cx - 62, topY - 1).lineTo(cx + 62, topY - 1).stroke({ width: 2, color: 0xfae09e, alpha: 0.85 });
      this.drawBrassSphere(g, cx - 64, topY, 5.5);
      this.drawBrassSphere(g, cx + 64, topY, 5.5);

      const swing = Math.sin(this.timeSec * 2.15);
      const angL = swing < 0 ? swing * 0.42 : swing * 0.04;
      const angC = swing * 0.03;
      const angR = swing > 0 ? swing * 0.42 : swing * 0.04;
      const len = 136;

      const bobs: Array<[number, number]> = [
        [cx - 32, angL],
        [cx, angC],
        [cx + 32, angR],
      ];
      for (const [ax, ang] of bobs) {
        const bx = ax + Math.sin(ang) * len;
        const by = topY + Math.cos(ang) * len;
        g.moveTo(ax, topY + 2).lineTo(bx, by).stroke({ width: 2.2, color: 0xd6b065, alpha: 0.92 });
        this.drawBrassSphere(g, bx, by, 14.5);
      }
    }
  }

  private drawSteam(): void {
    // Lower-left mug opening in 1920x1080 space: x≈338, y≈994
    const baseX = 338;
    const baseY = 994;
    const t = this.timeSec;

    for (const p of this.steamPuffs) {
      // Normalized lifecycle u in [0, 1): rises, expands softly, curls, and vanishes gently
      const u = (p.phase + t * p.speed) % 1.0;
      const fadeIn = Math.min(1, u / 0.18);
      const fadeOut = Math.pow(Math.max(0, 1 - u), 1.45);
      const a = p.peakAlpha * fadeIn * fadeOut;

      const x = baseX + p.ox * (0.65 + u * 0.75) + Math.sin(u * 5.2 + t * p.driftFreq + p.phase * 6.28) * p.driftAmp * (0.25 + u);
      const y = baseY - u * p.maxHeight;
      const sx = p.baseScale * (0.65 + u * 1.45);
      const sy = p.baseScale * (0.85 + u * 1.65);

      p.spr.position.set(x, y);
      p.spr.scale.set(sx, sy);
      p.spr.alpha = a;
      p.spr.visible = a > 0.004;
    }
  }

  private drawAmbientLights(): void {
    const t = this.timeSec;
    for (const item of this.fairySprites) {
      const flicker = 0.92 + 0.08 * Math.sin(t * 1.45 + item.phase);
      item.spr.alpha = this.fairyGlowAlpha * flicker;
      item.spr.visible = item.spr.alpha > 0.004;
    }
    if (this.warmWashTop) {
      this.warmWashTop.alpha = this.warmWashAlpha;
      this.warmWashTop.visible = this.warmWashAlpha > 0.004;
    }
    if (this.coolWindowGlow) {
      this.coolWindowGlow.alpha = this.coolWindowAlpha * 0.72;
      this.coolWindowGlow.visible = this.coolWindowAlpha > 0.004;
    }
  }

  private drawFrame(): void {
    this.drawAmbientLights();
    this.drawPendulum();
    this.drawSteam();
  }
}
