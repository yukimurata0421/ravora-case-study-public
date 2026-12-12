import { Assets, Container, Graphics, MeshPlane, Rectangle, Sprite, Texture, TextureSource } from 'pixi.js';
import { MicroMotionController, SpringChain2, SpringDamper } from './physics';
import { blendEmotion, clampParam, NEUTRAL_PARAMS } from './presets';
import type { AvatarParams, EmotionPresetName, ParamKey, PartMeta, PartsMeta } from './types';

interface DeformableMesh {
  plane: MeshPlane;
  basePositions: Float32Array;
  frameX: number;
  frameY: number;
  frameW: number;
  frameH: number;
  info: PartMeta;
}

interface EyeRigBundle {
  side: 'L' | 'R';
  group: Container;
  scleraNode: Container;
  irisNode: Container;
  lidShadowSprite: Sprite;
  hlNode: Container | null;
  hlGlowNode: Sprite | null;
  lidNode: Container;
  smileEyeNode: Container | null;
  maskG: Graphics;
  smileArcG: Graphics;
  closedArcG: Graphics;
  sclInfo: PartMeta;
  lidInfo: PartMeta;
  irisInfo: PartMeta;
  lowerRimY: number;
}

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(e0: number, e1: number, x: number): number {
  const d = e1 - e0;
  if (Math.abs(d) < 1e-6) return x >= e1 ? 1 : 0;
  const t = clamp((x - e0) / d, 0, 1);
  return t * t * (3 - 2 * t);
}

export class RayAvatarRig {
  readonly root = new Container();
  readonly debugOverlay = new Graphics();
  readonly meta: PartsMeta;

  // Live2D-style cohesive hierarchy anchored at the exact neck-jaw joint:
  // Z-order: backHeadGroup (01_hair_back) -> body_outfit (02) -> frontHeadGroup (03..19)
  private readonly backHeadGroup = new Container();
  private readonly frontHeadGroup = new Container();

  private readonly parts = new Map<string, Container>();
  private readonly partVisibility = new Map<string, boolean>();
  private readonly meshes = new Map<string, DeformableMesh>();
  private readonly eyeBundles = new Map<'L' | 'R', EyeRigBundle>();

  // Target vs smoothed runtime parameters
  private readonly current: AvatarParams = { ...NEUTRAL_PARAMS };
  private readonly target: AvatarParams = { ...NEUTRAL_PARAMS };
  private readonly transitionMs: Record<ParamKey, number> = {} as Record<ParamKey, number>;

  // Lively 2-stage spring chains with distinct follow-through lag (~0.18-0.25s settle AFTER head stops!)
  private readonly hairBackChain = new SpringChain2(5.2, 0.60, 3.6, 0.52, 1.45);
  private readonly hairSideLChain = new SpringChain2(6.2, 0.54, 3.8, 0.44, 1.55);
  private readonly hairSideRChain = new SpringChain2(6.0, 0.54, 3.6, 0.44, 1.55);
  // 3 independent staggered spring chains for Left / Center / Right front bangs (zero extra textures or seams!)
  private readonly hairFrontLChain = new SpringChain2(7.2, 0.64, 5.4, 0.58, 1.3);
  private readonly hairFrontCChain = new SpringChain2(8.4, 0.66, 6.4, 0.60, 1.3);
  private readonly hairFrontRChain = new SpringChain2(9.5, 0.68, 7.2, 0.62, 1.3);
  private readonly earringChain = new SpringChain2(8.0, 0.46, 5.8, 0.42, 1.55);
  private readonly clothSpring = new SpringDamper(5.4, 0.66, 1.35);
  private readonly hairBounceSpring = new SpringDamper(7.2, 0.52, 1.45);
  private readonly irisSpringX = new SpringDamper(18.0, 0.62, 1.0);
  private readonly irisSpringY = new SpringDamper(18.0, 0.62, 1.0);
  private readonly highlightLagX = new SpringDamper(10.5, 0.48, 1.0);
  private readonly highlightLagY = new SpringDamper(10.5, 0.48, 1.0);

  // Underdamped spring-overshoot parameter channels (~7-10% organic EaseOutBack overshoot & settle!)
  private readonly paramSprings: Partial<Record<ParamKey, SpringDamper>> = {
    head_yaw: new SpringDamper(7.2, 0.58, 1.15),
    head_pitch: new SpringDamper(7.4, 0.58, 1.15),
    head_roll: new SpringDamper(6.8, 0.56, 1.15),
    brow_l_y: new SpringDamper(9.6, 0.62, 1.15),
    brow_r_y: new SpringDamper(9.6, 0.62, 1.15),
    brow_l_angle: new SpringDamper(9.2, 0.62, 1.15),
    brow_r_angle: new SpringDamper(9.2, 0.62, 1.15),
    eye_smile: new SpringDamper(9.0, 0.66, 1.1),
  };

  // Delayed torso BodyAngle X/Y/Z springs (~80-110ms natural inertia lag behind head!)
  private readonly bodyAngleXSpring = new SpringDamper(5.8, 0.62, 1.3);
  private readonly bodyAngleYSpring = new SpringDamper(6.2, 0.58, 1.3);
  private readonly bodyAngleZSpring = new SpringDamper(5.5, 0.60, 1.3);
  private readonly shoulderShrugSpring = new SpringDamper(6.5, 0.68, 1.0);
  // Independent delayed upper-arm pendulum springs (~120-140ms lag behind breathing & torso lean!)
  private readonly armLSpring = new SpringDamper(4.6, 0.64, 1.2);
  private readonly armRSpring = new SpringDamper(4.4, 0.64, 1.2);

  // Dynamic realtime cast-shadow layers (built ONCE at init — zero per-frame Graphics.clear()!)
  private hairFrontShadowMesh: DeformableMesh | null = null;
  private hairFrontShadowNode: Container | null = null;
  private neckShadowSprite: Sprite | null = null;

  private readonly micro = new MicroMotionController();
  private microEnabled = true;
  private showDebugOverlay = false;

  private prevYaw = 0;
  private prevPitch = 0;
  private prevRoll = 0;
  private prevBounce = 0;
  private activeOpenMouth: 'smile' | 'o' = 'smile';

  // Measured face surface parameters from parts_meta.json (ZERO hardcoded pixel coordinates!)
  private faceCx = 0;
  private faceCy = 0;
  private faceHalfW = 190;
  private faceHalfH = 240;

  private constructor(meta: PartsMeta) {
    this.meta = meta;
    const fb = meta.parts.face_base.bbox;
    // Exact facial symmetry midline from measured eye & mouth landmarks (immune to exposed right ear offset!)
    const eyeMidX = (meta.landmarks.eye_L.cx + meta.landmarks.eye_R.cx) * 0.5;
    this.faceCx = eyeMidX * 0.5 + meta.landmarks.mouth.cx * 0.5;
    this.faceCy = fb.y + fb.h * 0.52;
    this.faceHalfW = Math.max(40, fb.w * 0.5);
    this.faceHalfH = Math.max(40, fb.h * 0.5);

    (Object.keys(NEUTRAL_PARAMS) as ParamKey[]).forEach((k) => {
      this.transitionMs[k] = 260;
    });
  }

  static async create(metaUrl = '/assets/parts_meta.json'): Promise<RayAvatarRig> {
    const res = await fetch(metaUrl);
    if (!res.ok) throw new Error(`Failed to load ${metaUrl}: ${res.status}`);
    const meta = (await res.json()) as PartsMeta;
    const rig = new RayAvatarRig(meta);
    await rig.buildScene();
    return rig;
  }

  /**
   * Create a part layer; when meshGrid is provided, slice a tight padded sub-Texture around the part's
   * measured bbox so the GPU MeshPlane concentrates all vertices right over the drawn pixels!
   */
  private makeLayer(
    key: string,
    texture: Texture,
    info: PartMeta,
    meshGrid?: [number, number],
    anchorX?: number,
    anchorY?: number,
  ): Container {
    const container = new Container();
    const px = anchorX ?? info.pivot.px;
    const py = anchorY ?? info.pivot.py;
    container.position.set(px, py);

    if (meshGrid) {
      const [verticesX, verticesY] = meshGrid;
      const pad = 10;
      const W = this.meta.canvas.width;
      const H = this.meta.canvas.height;
      const fx = Math.max(0, Math.floor(info.bbox.x - pad));
      const fy = Math.max(0, Math.floor(info.bbox.y - pad));
      const fx1 = Math.min(W, Math.ceil(info.bbox.x + info.bbox.w + pad));
      const fy1 = Math.min(H, Math.ceil(info.bbox.y + info.bbox.h + pad));
      const fw = Math.max(4, fx1 - fx);
      const fh = Math.max(4, fy1 - fy);

      const subTex = new Texture({
        source: texture.source,
        frame: new Rectangle(fx, fy, fw, fh),
      });
      const plane = new MeshPlane({ texture: subTex, verticesX, verticesY });
      plane.position.set(fx - px, fy - py);
      container.addChild(plane);

      const posAttr = plane.geometry.getAttribute('aPosition');
      const basePositions = new Float32Array(posAttr.buffer.data);
      this.meshes.set(key, {
        plane,
        basePositions,
        frameX: fx,
        frameY: fy,
        frameW: fw,
        frameH: fh,
        info,
      });
    } else {
      const sprite = new Sprite(texture);
      sprite.position.set(-px, -py);
      container.addChild(sprite);
    }

    container.visible = true;
    this.parts.set(key, container);
    this.partVisibility.set(key, true);
    return container;
  }

  private async buildScene(): Promise<void> {
    const entries = Object.entries(this.meta.parts).sort((a, b) => a[1].z_index - b[1].z_index);

    TextureSource.defaultOptions.scaleMode = 'linear';
    TextureSource.defaultOptions.autoGenerateMipmaps = true;
    TextureSource.defaultOptions.maxAnisotropy = 4;

    const textures = new Map<string, Texture>();
    await Promise.all(
      entries.map(async ([key, info]) => {
        const tex = await Assets.load<Texture>('/' + info.file);
        textures.set(key, tex);
      }),
    );

    const meshSpecs: Record<string, [number, number]> = {
      hair_back: [12, 16],
      arm_L: [6, 12],
      arm_R: [6, 12],
      body_outfit: [14, 24],
      face_base: [14, 16],
      eye_sclera_L: [12, 6],
      eye_sclera_R: [12, 6],
      eye_lid_L: [14, 8],
      eye_lid_R: [14, 8],
      mouth_closed: [10, 6],
      mouth_soft_smile: [10, 6],
      mouth_talk_a: [10, 6],
      mouth_open_smile: [10, 6],
      mouth_open_o: [10, 6],
      hair_side_L: [8, 18],
      hair_side_R: [8, 18],
      hair_front: [14, 14],
    };

    const hp = this.meta.head_pivot;
    this.backHeadGroup.position.set(hp.px, hp.py);
    this.frontHeadGroup.position.set(hp.px, hp.py);

    // Mount root hierarchy in strict Z-order
    this.root.addChild(this.backHeadGroup);

    // Build realtime bangs cast shadow texture (softly blurred 19_hair_front intersected with eroded 04_face_base!)
    const bangsShadowTex = this.buildBangsShadowTexture(textures.get('hair_front'), textures.get('face_base'));
    if (bangsShadowTex) {
      const fb = this.meta.parts.face_base;
      const shContainer = new Container();
      shContainer.position.set(0, 0);
      const pad = 4;
      const fx = Math.max(0, Math.floor(fb.bbox.x - pad));
      const fy = Math.max(0, Math.floor(fb.bbox.y - pad));
      const fw = Math.min(this.meta.canvas.width - fx, Math.ceil(fb.bbox.w + pad * 2));
      const fh = Math.min(this.meta.canvas.height - fy, Math.ceil(fb.bbox.h + pad * 2));
      const subTex = new Texture({ source: bangsShadowTex.source, frame: new Rectangle(fx, fy, fw, fh) });
      const plane = new MeshPlane({ texture: subTex, verticesX: 14, verticesY: 14 });
      plane.position.set(fx - hp.px, fy - hp.py);
      plane.blendMode = 'multiply';
      plane.alpha = 0.28;
      shContainer.addChild(plane);
      const posAttr = plane.geometry.getAttribute('aPosition');
      this.hairFrontShadowMesh = {
        plane,
        basePositions: new Float32Array(posAttr.buffer.data),
        frameX: fx,
        frameY: fy,
        frameW: fw,
        frameH: fh,
        info: this.meta.parts.hair_front,
      };
      this.hairFrontShadowNode = shContainer;
    }

    // Build soft radial chin-on-neck dynamic cast shadow sprite (mounted directly over body_outfit neck!)
    const neckTex = this.buildNeckShadowTexture();
    if (neckTex) {
      const spr = new Sprite(neckTex);
      spr.anchor.set(0.5, 0.14);
      spr.blendMode = 'multiply';
      spr.alpha = 0.26;
      this.neckShadowSprite = spr;
    }

    // Pre-create unified per-eye containers so sclera, iris, independent catchlight, gradient shadow, mask,
    // eyelid, and smile arc NEVER split apart under any yaw/pitch/roll/scale!
    const eyeGroups = new Map<'L' | 'R', Container>();
    const eyeMaskClipGroups = new Map<'L' | 'R', Container>();

    for (const side of ['L', 'R'] as const) {
      const sclInfo = this.meta.parts[`eye_sclera_${side}`];
      const lidInfo = this.meta.parts[`eye_lid_${side}`];
      const irisInfo = this.meta.parts[`eye_iris_${side}`];
      const lowerRimY = sclInfo.bbox.y + sclInfo.bbox.h * 0.95;

      const group = new Container();
      group.position.set(sclInfo.centroid.cx - hp.px, lowerRimY - hp.py);
      eyeGroups.set(side, group);

      const scleraNode = this.makeLayer(
        `eye_sclera_${side}`,
        textures.get(`eye_sclera_${side}`)!,
        sclInfo,
        meshSpecs[`eye_sclera_${side}`],
        sclInfo.centroid.cx,
        lowerRimY,
      );
      scleraNode.position.set(0, 0);

      const irisNode = this.makeLayer(
        `eye_iris_${side}`,
        textures.get(`eye_iris_${side}`)!,
        irisInfo,
        undefined,
        sclInfo.centroid.cx,
        lowerRimY,
      );
      irisNode.position.set(0, 0);

      // 1) Silky vertical-gradient cool-indigo upper-eyelid cast shadow (casts across BOTH sclera & upper iris!)
      const sw = sclInfo.bbox.w;
      const sh = sclInfo.bbox.h;
      const lidShadowTex = this.buildLidShadowTexture(Math.ceil(sw * 1.45), Math.ceil(sh * 0.92));
      const lidShadowSprite = new Sprite(lidShadowTex);
      lidShadowSprite.anchor.set(0.5, 0.0);
      lidShadowSprite.blendMode = 'multiply';
      lidShadowSprite.alpha = 0;

      // 2) Independent Eye Highlight layer (24/25_eye_hl) + subtle additive crystal glow twin!
      const hlKey = `eye_hl_${side}`;
      const hlInfo = this.meta.parts[hlKey];
      const hlTex = textures.get(hlKey);
      let hlNode: Container | null = null;
      let hlGlowNode: Sprite | null = null;
      if (hlInfo && hlTex) {
        hlNode = this.makeLayer(hlKey, hlTex, hlInfo, undefined, sclInfo.centroid.cx, lowerRimY);
        hlNode.position.set(0, 0);
        hlGlowNode = new Sprite(hlTex);
        hlGlowNode.position.set(-sclInfo.centroid.cx, -lowerRimY);
        hlGlowNode.blendMode = 'add';
        hlGlowNode.alpha = 0.28;
        hlNode.addChild(hlGlowNode);
      }

      const rawContour = this.meta.sclera_contours?.[side] ?? [];
      const maskG = new Graphics();
      if (rawContour.length >= 6) {
        const localPts = rawContour.flatMap(([px, py]) => [px - sclInfo.centroid.cx, py - lowerRimY]);
        maskG.poly(localPts, true).fill(0xffffff);
      } else {
        maskG
          .ellipse(0, sclInfo.centroid.cy - lowerRimY, sclInfo.bbox.w * 0.49, sclInfo.bbox.h * 0.49)
          .fill(0xffffff);
      }

      const clipGroup = new Container();
      clipGroup.addChild(irisNode);
      clipGroup.addChild(lidShadowSprite);
      if (hlNode) clipGroup.addChild(hlNode);
      clipGroup.mask = maskG;
      eyeMaskClipGroups.set(side, clipGroup);

      const lidNode = this.makeLayer(
        `eye_lid_${side}`,
        textures.get(`eye_lid_${side}`)!,
        lidInfo,
        meshSpecs[`eye_lid_${side}`],
        sclInfo.centroid.cx,
        lowerRimY,
      );
      lidNode.position.set(0, 0);

      // Hand-drawn Panel B smiling eyes (20_eye_smile_L / 21_eye_smile_R) anchored seamlessly inside eyeRigGroup!
      const smileKey = `eye_smile_${side}`;
      const smileInfo = this.meta.parts[smileKey];
      const smileTex = textures.get(smileKey);
      let smileEyeNode: Container | null = null;
      if (smileInfo && smileTex) {
        smileEyeNode = this.makeLayer(smileKey, smileTex, smileInfo, undefined, sclInfo.centroid.cx, lowerRimY);
        // Align 20/21_eye_smile vertically to exact Reference Panel B arch height (+3px -> y=396)
        smileEyeNode.position.set(0, 3.0);
        smileEyeNode.alpha = 0;
      }

      // Static hand-drawn tapered anime eyelashes aligned to the EXACT Y where eye_lid finishes closing!
      const arcW = lidInfo.bbox.w * 0.80;
      const smileArcG = this.buildStaticEyeArc(side, arcW, true);
      smileArcG.position.set(0, -10.5);
      smileArcG.alpha = 0;

      const closedArcG = this.buildStaticEyeArc(side, arcW, false);
      closedArcG.position.set(0, -8.0);
      closedArcG.alpha = 0;

      group.addChild(scleraNode);
      group.addChild(clipGroup);
      group.addChild(maskG);
      group.addChild(lidNode);
      if (smileEyeNode) group.addChild(smileEyeNode);
      group.addChild(smileArcG);
      group.addChild(closedArcG);

      this.eyeBundles.set(side, {
        side,
        group,
        scleraNode,
        irisNode,
        lidShadowSprite,
        hlNode,
        hlGlowNode,
        lidNode,
        smileEyeNode,
        maskG,
        smileArcG,
        closedArcG,
        sclInfo,
        lidInfo,
        irisInfo,
        lowerRimY,
      });
    }

    let bodyAdded = false;
    let eyesAdded = false;

    for (const [key, info] of entries) {
      const tex = textures.get(key)!;

      if (key === 'hair_back') {
        const node = this.makeLayer(key, tex, info, meshSpecs[key], hp.px, hp.py);
        node.position.set(0, 0);
        this.backHeadGroup.addChild(node);
        continue;
      }

      if (key === 'arm_L' || key === 'arm_R') {
        const node = this.makeLayer(key, tex, info, meshSpecs[key]);
        this.root.addChild(node);
        continue;
      }

      if (key === 'body_outfit') {
        const node = this.makeLayer(key, tex, info, meshSpecs[key]);
        this.root.addChild(node);
        if (this.neckShadowSprite) this.root.addChild(this.neckShadowSprite);
        this.root.addChild(this.frontHeadGroup);
        bodyAdded = true;
        continue;
      }

      if (key.startsWith('eye_')) {
        if (!eyesAdded) {
          if (this.hairFrontShadowNode) this.frontHeadGroup.addChild(this.hairFrontShadowNode);
          this.frontHeadGroup.addChild(eyeGroups.get('L')!);
          this.frontHeadGroup.addChild(eyeGroups.get('R')!);
          eyesAdded = true;
        }
        continue;
      }

      // All remaining layers belong to frontHeadGroup (coordinates relative to head_pivot!)
      const node = this.makeLayer(key, tex, info, meshSpecs[key]);
      node.position.set(info.pivot.px - hp.px, info.pivot.py - hp.py);
      this.frontHeadGroup.addChild(node);
    }

    if (!bodyAdded) {
      this.root.addChild(this.frontHeadGroup);
    }

    this.debugOverlay.visible = false;
    this.root.addChild(this.debugOverlay);
    this.applyRig(0, this.micro.step(0, false));
  }

  setMicroEnabled(enabled: boolean): void {
    this.microEnabled = enabled;
  }

  setShowDebugOverlay(show: boolean): void {
    this.showDebugOverlay = show;
    this.debugOverlay.visible = show;
    if (show) this.drawDebugOverlay();
  }

  setPartVisible(key: string, visible: boolean): void {
    this.partVisibility.set(key, visible);
    const node = this.parts.get(key);
    if (node) node.visible = visible;
  }

  getPartKeys(): string[] {
    return Object.entries(this.meta.parts)
      .sort((a, b) => a[1].z_index - b[1].z_index)
      .map(([k]) => k);
  }

  getCurrentParams(): AvatarParams {
    return { ...this.current };
  }

  getTargetParams(): AvatarParams {
    return { ...this.target };
  }

  setEmotion(preset: EmotionPresetName, intensity = 1.0, transitionMs = 350): void {
    const blended = blendEmotion(preset, intensity);
    const ms = Math.max(30, transitionMs);
    (Object.keys(blended) as ParamKey[]).forEach((k) => {
      this.target[k] = blended[k];
      // Gaze leads head by ~120ms (fast saccadic eyeball transition!)
      this.transitionMs[k] = k === 'eye_look_x' || k === 'eye_look_y' ? Math.min(ms, 85) : ms;
    });

    if (this.microEnabled && intensity >= 0.35) {
      if (preset === 'smile' || preset === 'soft_smile') this.micro.triggerReaction('joy');
      else if (preset === 'surprise') this.micro.triggerReaction('surprise');
      else if (preset === 'shy' || preset === 'allure' || preset === 'troubled') this.micro.triggerReaction('soft_settle');
      else if (preset === 'tease') this.micro.triggerReaction('tease');
    }
  }

  setParams(values: Partial<Record<ParamKey, number>>, transitionMs = 250): void {
    const ms = Math.max(25, transitionMs);
    for (const [rawKey, rawVal] of Object.entries(values)) {
      const k = rawKey as ParamKey;
      if (k in this.target && typeof rawVal === 'number') {
        this.target[k] = clampParam(k, rawVal);
        this.transitionMs[k] = k === 'eye_look_x' || k === 'eye_look_y' ? Math.min(ms, 85) : ms;
      }
    }
  }

  setLipsync(mouthOpen: number, mouthForm?: number): void {
    this.target.mouth_open = clampParam('mouth_open', mouthOpen);
    this.transitionMs.mouth_open = 38;
    if (typeof mouthForm === 'number') {
      this.target.mouth_form = clampParam('mouth_form', mouthForm);
      this.transitionMs.mouth_form = 45;
    }
  }

  /** Instant snap (deterministic for headless verification snapshots). */
  snapToTargets(): void {
    (Object.keys(this.target) as ParamKey[]).forEach((k) => {
      this.current[k] = this.target[k];
      const sp = this.paramSprings[k];
      if (sp) sp.reset(this.target[k]);
    });
    this.hairBackChain.reset(0);
    this.hairSideLChain.reset(0);
    this.hairSideRChain.reset(0);
    this.hairFrontLChain.reset(0);
    this.hairFrontCChain.reset(0);
    this.hairFrontRChain.reset(0);
    this.earringChain.reset(0);
    this.clothSpring.reset(0);
    this.hairBounceSpring.reset(0);
    this.bodyAngleXSpring.reset(this.current.head_yaw);
    this.bodyAngleYSpring.reset(this.current.head_pitch);
    this.bodyAngleZSpring.reset(this.current.head_roll);
    this.shoulderShrugSpring.reset(0);
    this.armLSpring.reset(0);
    this.armRSpring.reset(0);
    this.irisSpringX.reset(this.current.eye_look_x);
    this.irisSpringY.reset(this.current.eye_look_y);
    this.highlightLagX.reset(this.current.eye_look_x);
    this.highlightLagY.reset(this.current.eye_look_y);
    this.prevYaw = this.current.head_yaw;
    this.prevPitch = this.current.head_pitch;
    this.prevRoll = this.current.head_roll;
    this.prevBounce = 0;
    this.activeOpenMouth = this.current.mouth_o >= 0.45 ? 'o' : 'smile';
    this.applyRig(0, this.micro.step(0, false));
  }

  update(dtSec: number): void {
    const h = Math.min(Math.max(dtSec, 1e-4), 0.05);
    (Object.keys(this.current) as ParamKey[]).forEach((k) => {
      const sp = this.paramSprings[k];
      if (sp) {
        // Underdamped spring-damper curve (organic 6-10% overshoot & graceful settle!)
        this.current[k] = clampParam(k, sp.step(this.target[k], h));
      } else {
        const tau = Math.max(0.014, this.transitionMs[k] / 1000 / 3.0);
        const alpha = 1 - Math.exp(-h / tau);
        this.current[k] += (this.target[k] - this.current[k]) * alpha;
      }
    });

    const micro = this.micro.step(h, this.microEnabled, {
      mouthOpen: this.current.mouth_open,
      targetYaw: this.target.head_yaw,
      targetLookX: this.target.eye_look_x,
      targetLookY: this.target.eye_look_y,
    });
    this.applyRig(h, micro);
    if (this.showDebugOverlay) this.drawDebugOverlay();
  }

  /**
   * Build an immutable, softly-blurred bangs cast-shadow Texture clipped strictly inside an eroded face_base
   * silhouette so the shadow NEVER leaks onto ears or background and costs zero WebGL stencil masks!
   */
  private buildBangsShadowTexture(hairFrontTex?: Texture, faceBaseTex?: Texture): Texture | null {
    const hairSrc = hairFrontTex?.source?.resource as CanvasImageSource | undefined;
    const faceSrc = faceBaseTex?.source?.resource as CanvasImageSource | undefined;
    if (!hairSrc || !faceSrc || typeof document === 'undefined') return null;

    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;

    // 1) Eroded face clip mask (~7px inward erosion keeps bangs shadow strictly on forehead/temple skin!)
    const clipCanvas = document.createElement('canvas');
    clipCanvas.width = W;
    clipCanvas.height = H;
    const cctx = clipCanvas.getContext('2d');
    if (!cctx) return null;
    cctx.drawImage(faceSrc, 0, 0, W, H);
    cctx.globalCompositeOperation = 'destination-in';
    for (const [ox, oy] of [
      [-6, 0],
      [6, 0],
      [0, -6],
      [0, 6],
      [-4, -4],
      [4, 4],
    ]) {
      cctx.drawImage(faceSrc, ox, oy, W, H);
    }

    // 2) Softly blurred bangs alpha tinted deep cool indigo-plum & masked strictly by eroded forehead skin
    const shCanvas = document.createElement('canvas');
    shCanvas.width = W;
    shCanvas.height = H;
    const sctx = shCanvas.getContext('2d');
    if (!sctx) return null;
    sctx.filter = 'blur(3.5px)';
    sctx.drawImage(hairSrc, 0, 0, W, H);
    sctx.filter = 'none';
    sctx.globalCompositeOperation = 'source-in';
    sctx.fillStyle = '#332248';
    sctx.fillRect(0, 0, W, H);
    sctx.globalCompositeOperation = 'destination-in';
    sctx.drawImage(clipCanvas, 0, 0);

    return Texture.from(shCanvas);
  }

  /**
   * Build a soft radial chin-on-neck cast shadow texture (warm plum shadow fading smoothly to transparent).
   */
  private buildNeckShadowTexture(): Texture | null {
    if (typeof document === 'undefined') return null;
    const w = 220;
    const h = 150;
    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    ctx.save();
    ctx.translate(w * 0.5, h * 0.28);
    ctx.scale(1.0, 0.72);
    const grad = ctx.createRadialGradient(0, 0, 12, 0, 18, 96);
    grad.addColorStop(0.0, 'rgba(54, 28, 46, 0.92)');
    grad.addColorStop(0.45, 'rgba(68, 36, 56, 0.54)');
    grad.addColorStop(0.78, 'rgba(78, 44, 64, 0.16)');
    grad.addColorStop(1.0, 'rgba(78, 44, 64, 0.0)');
    ctx.fillStyle = grad;
    ctx.fillRect(-w, -h, w * 2, h * 2);
    ctx.restore();
    return Texture.from(canvas);
  }

  /**
   * Build a silky top-to-bottom cool-indigo upper-eyelid cast shadow texture for glassy half-lidded eyes.
   */
  private buildLidShadowTexture(width: number, height: number): Texture {
    const w = Math.max(16, width);
    const h = Math.max(16, height);
    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      const grad = ctx.createLinearGradient(0, 0, 0, h);
      grad.addColorStop(0.0, 'rgba(14, 20, 42, 0.76)');
      grad.addColorStop(0.36, 'rgba(20, 28, 56, 0.46)');
      grad.addColorStop(0.72, 'rgba(24, 34, 66, 0.14)');
      grad.addColorStop(1.0, 'rgba(24, 34, 66, 0.0)');
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, w, h);
    }
    return Texture.from(canvas);
  }

  /**
   * Shared 3D facial depth relief map across face_base (used identically by deformFaceMesh and earring_left
   * so the earring stud stays 0.0px locked onto the earlobe across every yaw/pitch/roll/smile pose!).
   */
  private evalFaceDepth(mx: number, my: number): number {
    const eyeMidY = (this.meta.landmarks.eye_L.cy + this.meta.landmarks.eye_R.cy) * 0.5;
    const noseY = eyeMidY * 0.52 + this.meta.landmarks.mouth.cy * 0.48;
    const noseNy = (noseY - this.faceCy) / this.faceHalfH;
    const nx = clamp((mx - this.faceCx) / this.faceHalfW, -1.45, 1.45);
    const ny = clamp((my - this.faceCy) / this.faceHalfH, -1.45, 1.45);
    const dnyCenter = ny - noseNy;
    // Taper horizontal contour reference width along the V-jaw (ny=0.22..0.96) so the cheek-to-jaw
    // outer contour stays smoothly convex under negative/positive yaw (ZERO indent or bulge below the eye!)
    // while nx=0 (nose, mouth, chin tip) stays 100% full midline depth!
    const jawScale = 1.0 - 0.50 * smoothstep(0.22, 0.96, ny);
    const nxJaw = clamp(nx / jawScale, -1.45, 1.45);
    const ySpread = dnyCenter < 0 ? 0.92 : 2.30;
    const nx2 = nxJaw * nxJaw;
    const centerFace = Math.exp(-(nx2 * nx2) / 0.44 - (dnyCenter * dnyCenter) / ySpread);
    const nosePeak = Math.exp(-(nx * nx) / 0.10 - (dnyCenter * dnyCenter) / 0.14);
    return 0.62 + 0.56 * centerFace + 0.07 * nosePeak;
  }

  /**
   * Unified smooth 3D head-surface warp (strictly diffeomorphic — Jacobian > 0.72, zero fold-over or pinching
   * at all yaw/pitch in [-1, 1]!). Shared by face_base, eyes, brows, mouth, blush, earring, and hair_front.
   */
  private evalHeadWarp(
    mx: number,
    my: number,
    yaw: number,
    pitch: number,
    depth: number,
    mouthOpen = 0,
    eyeSmile = 0,
    includeJawAndCheek = false,
    mouthForm = 0,
  ): { dx: number; dy: number } {
    const nx = clamp((mx - this.faceCx) / this.faceHalfW, -1.45, 1.45);
    const ny = clamp((my - this.faceCy) / this.faceHalfH, -1.45, 1.45);

    // Smooth ellipsoidal head surface factor (front center protrudes forward, sides wrap smoothly back)
    const r2 = Math.min(1.5, 0.52 * nx * nx + 0.22 * ny * ny);
    const surfZ = Math.max(0.18, 1.0 - r2 * 0.55);

    // Proven clean Live2D 3D Yaw & Pitch proportions (zero center-face collapse at yaw=+-0.9!)
    const yawLateral = yaw * (this.faceHalfW * 0.225) * depth * surfZ;
    const yawForeshorten = -yaw * (nx * nx) * (this.faceHalfW * 0.082);
    const yawPerspY = -yaw * nx * 4.6;

    const pitchVert = -pitch * (this.faceHalfH * 0.118) * depth * surfZ;
    const pitchForeshortenY = pitch * (ny * ny) * 7.6;
    const pitchArcX = -pitch * nx * ny * 4.2;

    let dx = yawLateral + yawForeshorten + pitchArcX;
    let dy = pitchVert + pitchForeshortenY + yawPerspY;

    if (includeJawAndCheek) {
      // 1) Gentle mandible-only jaw drop coupled to mouth_open (zero double-chin or contour kink)
      const jawW = smoothstep(0.54, 0.94, ny) * smoothstep(0.92, 0.16, Math.abs(nx));
      dy += mouthOpen * 7.5 * jawW;
      dx += -nx * mouthOpen * 2.2 * jawW;

      // 2) Subtle vertical apple-of-cheek smile lift (no outward cheek-contour bloating or pinching!)
      const smileAmt = clamp(eyeSmile * 0.78 + Math.max(0, mouthForm - 0.15) * 0.42, 0, 1.0);
      const cxDist = Math.abs(nx) - 0.46;
      const cyDist = ny - 0.18;
      const cheekW = Math.exp(-(cxDist * cxDist) / 0.15 - (cyDist * cyDist) / 0.13);
      dy += -smileAmt * 3.6 * cheekW;
    }

    return { dx, dy };
  }

  /**
   * Shared curved eyelid vertical mapping synchronized with maskG so the upper eyelash
   * tracks the eye opening smoothly down to closure with graceful arch & outer-lash inertial flick!
   */
  private evalEyeLidY(
    localX: number,
    localY: number,
    sclW: number,
    baseTopY: number,
    openScaleY: number,
    smile: number,
    isLidLayer: boolean,
    sideSign = 1,
    outerFlick = 0,
  ): number {
    const u = clamp(localX / Math.max(12, sclW * 0.5), -1.25, 1.25);
    const arch = Math.max(0, 1.0 - u * u * 0.62);
    // Warm lower-eyelid push upward when smiling (pushes lower rim into gentle aegyo-sal!)
    const lowerLiftY = -smile * Math.abs(baseTopY) * 0.165 * (0.45 + 0.55 * arch);
    // Graceful feminine downward-curved lash arch strictly during active blink zone (open < 0.76)
    // so poised half-lidded allure/tease (0.82-0.88) keep a sleek Reference C lash line without drooping!
    const blinkArchW = smoothstep(0.76, 0.34, openScaleY);
    const upperArchDrop = blinkArchW * arch * 5.2;

    // Post-blink inertial flick on outer corner eyelashes when eye springs open!
    const outerWingW = isLidLayer ? smoothstep(0.22, 1.05, u * sideSign) : 0;
    const flickDy = -outerFlick * outerWingW * smoothstep(0.0, baseTopY * 0.55, localY);

    // Where the upper rim (baseTopY) lands after openScaleY + lowerLift + arch curve
    const newTopY = lowerLiftY + baseTopY * openScaleY + upperArchDrop;

    if (localY >= 0) {
      // Lower lash & below: follow gentle smile lift smoothly
      return localY + lowerLiftY;
    }

    if (!isLidLayer || localY >= baseTopY) {
      // Between lowerRimY (0) and upper rim (baseTopY): smooth interpolation
      const v = clamp(localY / baseTopY, 0, 1);
      return lowerLiftY * (1 - v) + newTopY * v + flickDy;
    }

    // Strictly ABOVE baseTopY on eye_lid (upper eyelashes + eyeshadow + double-eyelid crease):
    // Ride downward WITH newTopY while preserving natural lash thickness so lashes NEVER pancake!
    const aboveSpan = localY - baseTopY; // negative
    const thicknessPreserve = 0.84 + 0.16 * Math.min(1.0, openScaleY);
    return newTopY + aboveSpan * thicknessPreserve + flickDy;
  }

  private deformBodyMesh(
    bodyLeanX: number,
    bodyBounceY: number,
    bodyRoll: number,
    bodyYaw: number,
    headYaw: number,
    headPitch: number,
    headRollRad: number,
    breath: number,
    clothSway: number,
    shoulderShrug: number,
  ): void {
    const dm = this.meshes.get('body_outfit');
    if (!dm) return;
    const { plane, basePositions, frameX, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const topY = info.bbox.y;
    const bottomY = info.bbox.y + info.bbox.h;
    const spanY = Math.max(1, bottomY - topY);
    const halfBodyW = Math.max(80, info.bbox.w * 0.5);

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;

      // v = 0 at bottom edge (100% pinned to bottom frame!), v = 1 at top of neck
      const v = clamp((bottomY - my) / spanY, 0, 1);
      const leanW = v * v * (3 - 2 * v);
      const relX = mx - this.faceCx;
      const nx = clamp(relX / halfBodyW, -1.2, 1.2);

      // Horizontally UNIFORM neck bend mask across the ENTIRE neck + trapezius width (|relX| <= 115)
      // so the left & right neck contour lines (|relX| ~ 67) NEVER shear, notch, or split!
      const neckW = smoothstep(705, 535, my) * smoothstep(205, 115, Math.abs(relX));

      // Torso turn + 3D shoulder twist (near shoulder expands slightly forward, far shoulder tucks back!)
      const turnDx = -bodyYaw * (1.0 - Math.min(1, Math.abs(nx))) * 8.5 * leanW * (1 - neckW);
      const shoulderTwistMask = smoothstep(0.28, 0.96, Math.abs(nx)) * smoothstep(0.18, 0.82, v) * (1 - neckW);
      const twistDx = -bodyYaw * (nx * nx) * 9.5 * shoulderTwistMask;
      const twistDy = bodyYaw * nx * 5.2 * shoulderTwistMask;

      const chestMask = smoothstep(0.14, 0.56, v) * smoothstep(0.92, 0.66, v) * (1 - neckW);
      const breathExpandX = nx * breath * 5.2 * chestMask;
      const breathLiftY = -breath * 4.4 * chestMask;

      // Shy/troubled shoulder shrug lifts & draws outer shoulders subtly inward while keeping center neck locked
      const shoulderMask = smoothstep(0.32, 0.92, Math.abs(nx)) * smoothstep(0.35, 0.85, v) * (1 - neckW);
      const shrugDx = -nx * shoulderShrug * 6.0 * shoulderMask;
      const shrugDy = -shoulderShrug * 7.5 * shoulderMask;
      const sleeveMask = smoothstep(0.35, 0.95, Math.abs(nx)) * smoothstep(0.08, 0.75, v);
      const clothDx = clothSway * 7.2 * sleeveMask;

      // Strictly MONOTONIC collarbone-anchored neck bend (0px at collarbone y=705 -> smooth lean toward chin):
      // Eliminates opposite-direction zigzag S-kinks and neck-edge steps completely!
      const neckRise = Math.max(0, 705 - my);
      const neckYawDx = headYaw * (this.faceHalfW * 0.068) * neckW;
      const neckRollBendX = Math.sin(headRollRad) * neckRise * 0.19 * neckW;
      const neckPitchDy = -headPitch * 8.5 * neckW;

      data[i] =
        bx + bodyLeanX * leanW + turnDx + twistDx + breathExpandX + shrugDx + clothDx + neckYawDx + neckRollBendX;
      data[i + 1] =
        by +
        bodyBounceY * leanW +
        bodyRoll * relX * leanW +
        twistDy +
        breathLiftY +
        shrugDy +
        neckPitchDy;
    }
    posAttr.buffer.update();
  }

  /**
   * Independent delayed arm swing + 3D shoulder twist anchored tightly to the moving torso shoulder joint
   * (zero seam or gap against body_outfit during breathing, leaning, shrugging, and yaw twists!).
   */
  private deformArmMesh(
    key: 'arm_L' | 'arm_R',
    bodyLeanX: number,
    bodyBounceY: number,
    bodyRoll: number,
    bodyYaw: number,
    breath: number,
    shoulderShrug: number,
    armSwing: number,
  ): void {
    const dm = this.meshes.get(key);
    const bodyInfo = this.meta.parts.body_outfit;
    if (!dm || !bodyInfo) return;
    const { plane, basePositions, frameX, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const sideSign = key === 'arm_L' ? 1 : -1; // arm_L = viewer-right (+), arm_R = viewer-left (-)
    const topY = bodyInfo.bbox.y;
    const bottomY = bodyInfo.bbox.y + bodyInfo.bbox.h;
    const spanY = Math.max(1, bottomY - topY);
    const halfBodyW = Math.max(80, bodyInfo.bbox.w * 0.5);

    // Shoulder joint anchor point in master coordinates
    const pinX = info.pivot.px;
    const pinY = info.pivot.py;
    const pinV = clamp((bottomY - pinY) / spanY, 0, 1);
    const pinLeanW = pinV * pinV * (3 - 2 * pinV);
    const pinRelX = pinX - this.faceCx;
    const pinNx = clamp(pinRelX / halfBodyW, -1.2, 1.2);

    // Compute exact shoulder anchor displacement matching deformBodyMesh at (pinX, pinY)
    const pinTwistMask = smoothstep(0.28, 0.96, Math.abs(pinNx)) * smoothstep(0.18, 0.82, pinV);
    const pinDx =
      bodyLeanX * pinLeanW -
      bodyYaw * (pinNx * pinNx) * 9.5 * pinTwistMask +
      pinNx * breath * 4.5 * smoothstep(0.14, 0.56, pinV) -
      pinNx * shoulderShrug * 6.0 * pinTwistMask;
    const pinDy =
      bodyBounceY * pinLeanW +
      bodyRoll * pinRelX * pinLeanW +
      bodyYaw * pinNx * 5.2 * pinTwistMask -
      breath * 3.8 * smoothstep(0.14, 0.56, pinV) -
      shoulderShrug * 7.5 * pinTwistMask;

    // Gentle delayed arm pendulum rotation (~+-2.1 deg) + 3D perspective width twist on yaw!
    const swingAngle = clamp(bodyRoll * 0.55 + armSwing * 0.036 + sideSign * breath * 0.012, -0.055, 0.055);
    const cosA = Math.cos(swingAngle);
    const sinA = Math.sin(swingAngle);
    const farAmt = Math.max(0, bodyYaw * sideSign);
    const nearAmt = Math.max(0, -bodyYaw * sideSign);
    const twistScaleX = 1.0 - farAmt * 0.065 + nearAmt * 0.035;
    const twistInwardX = -sideSign * farAmt * 6.5;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;

      // Pin bottom edge (my == bottomY) smoothly to the frame bottom just like body_outfit (ZERO bottom-frame lift gap!)
      // while upper arm / cuff seam tracks the shoulder joint & rotates freely!
      const v = clamp((bottomY - my) / spanY, 0, 1);
      const localLeanW = v * v * (3 - 2 * v);
      const anchorScale = pinLeanW > 1e-4 ? clamp(localLeanW / pinLeanW, 0, 1.15) : 1.0;
      const bottomPinY = smoothstep(bottomY, bottomY - 95, my);

      const rx = (mx - pinX) * twistScaleX;
      const ry = my - pinY;
      const rotDx = rx * cosA - ry * sinA - (mx - pinX);
      const rotDy = (rx * sinA + ry * cosA - ry) * bottomPinY;

      data[i] = bx + pinDx * (0.35 + 0.65 * anchorScale) + rotDx + twistInwardX;
      data[i + 1] = by + pinDy * bottomPinY * Math.min(1, anchorScale * 1.15) + rotDy;
    }
    posAttr.buffer.update();
  }

  private deformFaceMesh(yaw: number, pitch: number, mouthOpen: number, eyeSmile: number, mouthForm: number): void {
    const dm = this.meshes.get('face_base');
    if (!dm) return;
    const { plane, basePositions, frameX, frameY } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;
      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      data[i] = bx + w.dx;
      data[i + 1] = by + w.dy;
    }
    posAttr.buffer.update();
  }

  /**
   * Deform realtime bangs cast shadow right on the forehead skin surface, offsetting dynamically with
   * light direction (yaw/pitch/roll) + synchronized 3-zone bang sway!
   */
  private deformFrontHairShadowMesh(
    yaw: number,
    pitch: number,
    headRollRad: number,
    swayL: { root: number; tip: number },
    swayC: { root: number; tip: number },
    swayR: { root: number; tip: number },
    bounceVal: number,
    mouthOpen: number,
    eyeSmile: number,
    mouthForm: number,
  ): void {
    const dm = this.hairFrontShadowMesh;
    if (!dm) return;
    const { plane, basePositions, frameX, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const topY = info.bbox.y;
    const spanY = Math.max(1, info.bbox.h);
    const browY = (this.meta.landmarks.brow_L.cy + this.meta.landmarks.brow_R.cy) * 0.5;
    const lightOffX = yaw * 11.0 + Math.sin(headRollRad) * 9.0 + 1.5;
    const lightOffY = 10.0 + pitch * 5.5;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;

      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      const t = clamp((my - topY) / spanY, 0, 1);
      const tipW = smoothstep(browY - 120, browY + 95, my);

      const nx = clamp((mx - this.faceCx) / Math.max(80, this.faceHalfW), -1.2, 1.2);
      const wR = smoothstep(0.10, 0.65, nx);
      const wL = smoothstep(-0.10, -0.65, nx);
      const wC = Math.max(0, 1 - wL - wR);
      const rootMix = swayL.root * wL + swayC.root * wC + swayR.root * wR;
      const tipMix = swayL.tip * wL + swayC.tip * wC + swayR.tip * wR;

      const hairWave = (rootMix * 5.0 + (tipMix - rootMix) * 4.6 * Math.sin(t * Math.PI)) * tipW;
      const hairFloatY = bounceVal * 4.6 * tipW;

      data[i] = bx + w.dx + lightOffX * tipW + hairWave;
      data[i + 1] = by + w.dy + lightOffY * (0.45 + 0.55 * tipW) + hairFloatY;
    }
    posAttr.buffer.update();
  }

  /**
   * Cohesive foreground hair depth (matches v3_stage7_locked's lush 1.44 foreground overhang with ZERO
   * horizontal rubber-stretching, tapering softly only at the top crown apex y=85..220 so the crown cap
   * locks cleanly onto hair_back without ever splitting into two peaks!).
   */
  private evalHairDomeDepth(_mx: number, my: number): number {
    return 0.98 + 0.46 * smoothstep(85, 250, my);
  }

  private deformFrontHairMesh(
    yaw: number,
    pitch: number,
    headRollRad: number,
    swayL: { root: number; tip: number },
    swayC: { root: number; tip: number },
    swayR: { root: number; tip: number },
    bounceVal: number,
  ): void {
    const dm = this.meshes.get('hair_front');
    if (!dm) return;
    const { plane, basePositions, frameX, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const topY = info.bbox.y;
    const spanY = Math.max(1, info.bbox.h);
    const browY = (this.meta.landmarks.brow_L.cy + this.meta.landmarks.brow_R.cy) * 0.5;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;

      const nx = clamp((mx - this.faceCx) / Math.max(80, this.faceHalfW), -1.35, 1.35);
      const localDepth = this.evalHairDomeDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth);

      const t = clamp((my - topY) / spanY, 0, 1);
      // Gentle bang-tip sway tapered smoothly away from crown edge & outer side silhouette
      const tipW =
        smoothstep(browY - 110, browY + 75, my) *
        smoothstep(1.05, 0.25, Math.abs(nx));

      // Smoothly blend 3 independent staggered spring zones across Left / Center / Right bangs!
      const wR = smoothstep(0.10, 0.65, nx);
      const wL = smoothstep(-0.10, -0.65, nx);
      const wC = Math.max(0, 1 - wL - wR);
      const rootMix = swayL.root * wL + swayC.root * wC + swayR.root * wR;
      const tipMix = swayL.tip * wL + swayC.tip * wC + swayR.tip * wR;

      const gravDx = Math.sin(headRollRad) * (my - topY) * 0.14 * tipW;
      const hairWave = (rootMix * 5.2 + (tipMix - rootMix) * 4.8 * Math.sin(t * Math.PI)) * tipW;
      const hairFloatY = bounceVal * 4.6 * tipW;

      data[i] = bx + w.dx + gravDx + hairWave;
      data[i + 1] = by + w.dy + hairFloatY;
    }
    posAttr.buffer.update();
  }

  private deformBackHairMesh(
    yaw: number,
    pitch: number,
    headRollRad: number,
    swayRoot: number,
    swayTip: number,
    bounceVal: number,
    breath: number,
  ): void {
    const dm = this.meshes.get('hair_back');
    if (!dm) return;
    const { plane, basePositions, frameX, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const topY = info.bbox.y;
    const spanY = Math.max(1, info.bbox.h);
    const W = this.meta.canvas.width;
    const crownX = this.faceCx;
    const crownY = topY + spanY * 0.24;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;

      const t = clamp((my - topY) / spanY, 0, 1);
      const nx = clamp((mx - this.faceCx) / (W * 0.45), -1.2, 1.2);

      // 1) Top crown apex (my <= 140): locked 1:1 to hair_front crown cap (ZERO double-crown split!)
      // 2) Wide silky smooth transition (my = 140..520) into full opposite-direction 3D back-hair parallax:
      //    strictly convex smooth head silhouette (ZERO y=220 side bump!) with lush 3D volume behind face & shoulders!
      const lowerBackW = smoothstep(140, 520, my);
      const crownWarp = this.evalHeadWarp(mx, my, yaw, pitch, this.evalHairDomeDepth(mx, my));
      const flex = t * t;

      // Progressive gravity drape starts cleanly below upper crown so silhouette curves like silky long hair
      const gravW = Math.pow(smoothstep(0.18, 1.0, t), 1.42) * 0.92;
      const gravAngle = -headRollRad * gravW;
      const rx = mx - crownX;
      const ry = my - crownY;
      const cosG = Math.cos(gravAngle);
      const sinG = Math.sin(gravAngle);
      const gravDx = rx * cosG - ry * sinG - rx;
      const gravDy = rx * sinG + ry * cosG - ry;

      // Strong opposite-direction 3D depth parallax behind the head + S-curve wave + volume puff
      const backDepthDx = -yaw * (W * 0.046) * (1 - 0.22 * t);
      const backDepthDy = pitch * (W * 0.022) * (1 - 0.36 * t);
      const depthDx = crownWarp.dx * (1 - lowerBackW) + backDepthDx * lowerBackW;
      const depthDy = crownWarp.dy * (1 - lowerBackW) + backDepthDy * lowerBackW;

      const waveDx =
        swayRoot * (W * 0.024) * flex +
        (swayTip - swayRoot) * (W * 0.030) * Math.pow(t, 2.0);
      const puffDx = nx * bounceVal * 8.5 * Math.sin(t * Math.PI) * lowerBackW;
      const floatDy = bounceVal * 10.0 * flex + Math.sin(breath * Math.PI) * 1.8 * t;

      data[i] = bx + gravDx + depthDx + waveDx + puffDx;
      data[i + 1] = by + gravDy + depthDy + floatDy;
    }
    posAttr.buffer.update();
  }

  private deformSideHairMesh(
    key: 'hair_side_L' | 'hair_side_R',
    yaw: number,
    pitch: number,
    headRollRad: number,
    swayRoot: number,
    swayTip: number,
    bounceVal: number,
  ): void {
    const dm = this.meshes.get(key);
    if (!dm) return;
    const { plane, basePositions, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const topY = info.bbox.y;
    const spanY = Math.max(1, info.bbox.h);
    const W = this.meta.canvas.width;
    const pinX = info.pivot.px;
    const pinY = info.pivot.py;
    // Lock side hair root to EXACT evalFaceDepth at the ear/temple (~0.62) so right hair NEVER separates from the ear!
    const pinDepth = this.evalFaceDepth(pinX, pinY);
    const pinW = this.evalHeadWarp(pinX, pinY, yaw, pitch, pinDepth);

    // Integrate an arc-length-preserving 24-segment curved spine from temple root (u=0) to collarbone tip (u=1)!
    // Upper ~20% follows the head tilt naturally; mid-to-lower strand curves softly like silk under gravity
    // + delayed 2-stage S-curve tip whip (eliminates rigid straight-rod rotation!).
    const STEPS = 24;
    const ds = spanY / STEPS;
    const spineDx = new Float32Array(STEPS + 1);
    const spineDy = new Float32Array(STEPS + 1);
    const tipLag = swayTip - swayRoot;
    for (let k = 1; k <= STEPS; k++) {
      const u = (k - 0.5) / STEPS;
      // Progressive silk curvature: stiff at temple root (u<0.15), accelerating bend across lower half!
      const bendCurve = Math.pow(smoothstep(0.12, 1.0, u), 1.50);
      const tipWhip = Math.pow(u, 2.25);
      const theta = clamp(
        headRollRad * (1.14 * bendCurve) +
          swayRoot * 0.24 * Math.pow(u, 1.35) +
          tipLag * 0.48 * tipWhip -
          yaw * 0.05 * Math.pow(u, 1.85),
        -0.68,
        0.68,
      );
      spineDx[k] = spineDx[k - 1] + Math.sin(theta) * ds;
      spineDy[k] = spineDy[k - 1] + (Math.cos(theta) - 1.0) * ds;
    }

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const my = frameY + by;
      const t = clamp((my - topY) / spanY, 0, 1);
      const flex = t * t;

      // Linearly interpolate pre-integrated curved spine displacement at normalized height t
      const fIdx = t * STEPS;
      const idx0 = Math.min(STEPS - 1, Math.floor(fIdx));
      const frac = fIdx - idx0;
      const curveDx = spineDx[idx0] + (spineDx[idx0 + 1] - spineDx[idx0]) * frac;
      const curveDy = spineDy[idx0] + (spineDy[idx0 + 1] - spineDy[idx0]) * frac;

      // Subtle trailing horizontal silk ripple at the tip + vertical bounce
      const extraTipWave = tipLag * (W * 0.016) * Math.pow(t, 2.4);
      const swayDy = bounceVal * 9.5 * flex + Math.abs(swayTip) * 2.6 * flex;

      data[i] = bx + curveDx + extraTipWave + pinW.dx * (1 - 0.48 * flex);
      data[i + 1] = by + curveDy + pinW.dy * (1 - 0.48 * flex) + swayDy;
    }
    posAttr.buffer.update();
  }

  private deformMouthMesh(
    key: 'mouth_closed' | 'mouth_soft_smile' | 'mouth_talk_a' | 'mouth_open_smile' | 'mouth_open_o',
    mOpen: number,
    mForm: number,
    mO: number,
    yaw: number,
    pitch: number,
    asymMouth: number,
  ): void {
    const dm = this.meshes.get(key);
    if (!dm) return;
    const { plane, basePositions, frameX, frameY, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    const cx = info.centroid.cx;
    const cy = info.centroid.cy;
    const halfW = Math.max(12, info.bbox.w * 0.5);
    const halfH = Math.max(8, info.bbox.h * 0.5);

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;
      const u = clamp((mx - cx) / halfW, -1.2, 1.2);
      const v = clamp((my - cy) / halfH, -1.2, 1.2);
      const cornerW = u * u;

      // Gentle far-half horizontal foreshortening only (zero lip skew/twist on tease/smile!)
      const farSideW = Math.max(0, u * yaw);
      const perspDx = -(mx - cx) * (farSideW * 0.08);
      const perspDy = cornerW * pitch * 0.7;

      let dx = 0;
      let dy = 0;

      if (key === 'mouth_closed') {
        // Organic lip-corner lift for smiles + subtle human corner asymmetry
        dx = u * mForm * 2.8;
        dy = -cornerW * mForm * 4.2 + Math.max(0, -mForm) * 1.2 - u * asymMouth * 2.0;
      } else if (key === 'mouth_soft_smile') {
        // Panel D delicate slight-teeth smile (resting soft_smile)
        const pinchT = clamp((mOpen - 0.08) / 0.22, 0, 1);
        const heightFactor = 0.42 + 0.64 * Math.pow(pinchT, 0.72);
        const widthFactor = 0.90 + 0.14 * mForm * pinchT;
        dx = (mx - cx) * (widthFactor - 1);
        dy = (my - cy) * (heightFactor - 1) - cornerW * Math.max(0, mForm) * 1.6 * pinchT - u * asymMouth * 1.3;
      } else if (key === 'mouth_talk_a') {
        // Natural coral-pink anime talking mouth
        const pinchT = clamp((mOpen - 0.08) / 0.52, 0, 1);
        const heightFactor = 0.24 + 0.88 * Math.pow(pinchT, 0.76);
        const widthFactor = 0.86 + 0.16 * mForm * pinchT;
        dx = (mx - cx) * (widthFactor - 1);
        dy = (my - cy) * (heightFactor - 1) - cornerW * Math.max(0, mForm) * 2.0 * pinchT;
      } else if (key === 'mouth_open_smile') {
        // Panel B radiant white-teeth full grin
        const pinchT = clamp((mOpen - 0.10) / 0.50, 0, 1);
        const heightFactor = 0.30 + 0.82 * Math.pow(pinchT, 0.75);
        const widthFactor = 0.88 + 0.14 * mForm * pinchT;
        dx = (mx - cx) * (widthFactor - 1);
        dy = (my - cy) * (heightFactor - 1) - cornerW * Math.max(0, mForm) * 2.0 * pinchT - u * asymMouth * 1.2;
      } else {
        // O / U vowel shape
        const pinchT = clamp((mOpen - 0.10) / 0.50, 0, 1);
        const heightFactor = 0.22 + 0.92 * Math.pow(pinchT, 0.78);
        const widthFactor = 0.82 + 0.20 * pinchT + 0.08 * (1 - mO);
        dx = (mx - cx) * (widthFactor - 1);
        dy = (my - cy) * (heightFactor - 1) + v * mOpen * 1.0;
      }

      data[i] = bx + dx + perspDx;
      data[i + 1] = by + dy + perspDy;
    }
    posAttr.buffer.update();
  }

  private updateEyeBundle(
    bundle: EyeRigBundle,
    yaw: number,
    pitch: number,
    open: number,
    smile: number,
    lookX: number,
    lookY: number,
    hlLagX: number,
    hlLagY: number,
    irisJelly: number,
    sparklePhase: number,
    blush: number,
  ): void {
    const {
      side,
      group,
      scleraNode,
      irisNode,
      lidShadowSprite,
      hlNode,
      hlGlowNode,
      lidNode,
      smileEyeNode,
      maskG,
      smileArcG,
      closedArcG,
      sclInfo,
      lowerRimY,
    } = bundle;
    const hp = this.meta.head_pivot;
    const sideSign = side === 'L' ? 1 : -1;

    // 1) Cohesive 3D head-surface placement seated directly in face_base's eye socket (ZERO floating!)
    const eyeDepth = this.evalFaceDepth(sclInfo.centroid.cx, sclInfo.centroid.cy);
    const ew = this.evalHeadWarp(sclInfo.centroid.cx, sclInfo.centroid.cy, yaw, pitch, eyeDepth);
    const farAmt = Math.max(0, yaw * sideSign);
    const nearAmt = Math.max(0, -yaw * sideSign);
    const eyeScaleX = 1.0 - farAmt * 0.21 + nearAmt * 0.05;

    group.position.set(sclInfo.centroid.cx - hp.px + ew.dx, lowerRimY - hp.py + ew.dy);
    group.scale.set(eyeScaleX, 1.0);

    const openScaleY = clamp(open + irisJelly * 0.045, 0.04, 1.18);
    const sclW = sclInfo.bbox.w;
    const baseTopY = sclInfo.bbox.y - lowerRimY; // negative (~-42.8px)
    const smileLiftY = -smile * (sclInfo.bbox.h * 0.145);

    // Strictly mutually exclusive open vs closed eye rendering at open = 0.33:
    // ZERO 50/50 overlap AND ZERO thin white horizontal sliver during mid-blink (0:16.6)!
    const isClosed = open < 0.33;
    const openVis = isClosed ? 0 : 1;

    // Right before closure (openScaleY < 0.46), gently pinch sclera & mask slightly ahead of the curved lash
    // so the graceful arched lash cleanly covers the white eye with ZERO flat white slit!
    const scleraPinch = openScaleY < 0.46 ? smoothstep(0.30, 0.46, openScaleY) : 1.0;
    const scleraOpenY = openScaleY * (0.42 + 0.58 * scleraPinch);

    // 2) Deform sclera mesh using smooth curved eyelid math
    const sclMesh = this.meshes.get(`eye_sclera_${side}`);
    if (sclMesh && !isClosed) {
      const posAttr = sclMesh.plane.geometry.getAttribute('aPosition');
      const data = posAttr.buffer.data as Float32Array;
      for (let i = 0; i < data.length; i += 2) {
        const bx = sclMesh.basePositions[i];
        const by = sclMesh.basePositions[i + 1];
        const localX = sclMesh.frameX + bx - sclInfo.centroid.cx;
        const localY = sclMesh.frameY + by - lowerRimY;
        const mappedY = this.evalEyeLidY(localX, localY, sclW, baseTopY, scleraOpenY, smile, false, sideSign, 0);
        data[i] = bx;
        data[i + 1] = by + (mappedY - localY);
      }
      posAttr.buffer.update();
    }

    // 3) Transform immutable 64-point stencil mask (synchronized tightly to scleraOpenY!)
    maskG.position.set(0, smileLiftY);
    maskG.scale.set(1.0, clamp(scleraOpenY, 0.02, 1.18));

    // 4) Deform curved eyelid / lash mesh with thickness preservation + post-blink outer-lash flick!
    const lidMesh = this.meshes.get(`eye_lid_${side}`);
    if (lidMesh && !isClosed) {
      const posAttr = lidMesh.plane.geometry.getAttribute('aPosition');
      const data = posAttr.buffer.data as Float32Array;
      const outerFlick = irisJelly * 3.0;
      for (let i = 0; i < data.length; i += 2) {
        const bx = lidMesh.basePositions[i];
        const by = lidMesh.basePositions[i + 1];
        const localX = lidMesh.frameX + bx - sclInfo.centroid.cx;
        const localY = lidMesh.frameY + by - lowerRimY;
        const mappedY = this.evalEyeLidY(localX, localY, sclW, baseTopY, openScaleY, smile, true, sideSign, outerFlick);
        data[i] = bx;
        data[i + 1] = by + (mappedY - localY);
      }
      posAttr.buffer.update();
    }

    // 5) Base Iris smooth gaze + half-lidded optical depth tracking!
    const halfLidAmt = clamp((0.96 - open) / 0.34, 0, 1);
    const maxGazeX = sclInfo.bbox.w * 0.165;
    const maxGazeY = sclInfo.bbox.h * 0.175;
    const irisDx = lookX * maxGazeX;
    const lidFollowDy = halfLidAmt * (sclInfo.bbox.h * 0.11);
    const irisDy = -lookY * maxGazeY + smileLiftY + lidFollowDy;
    const baseIrisScale = 1.0 + Math.max(0, open - 1.0) * 0.14;
    const irisScaleX = baseIrisScale * (1.0 - irisJelly * 0.045);
    const irisScaleY = baseIrisScale * (1.0 + irisJelly * 0.058) * (1.0 - halfLidAmt * 0.07);
    const irisCenterLocalY = bundle.irisInfo.centroid.cy - lowerRimY;
    irisNode.position.set(irisDx, irisDy + irisCenterLocalY * (1 - irisScaleY));
    irisNode.scale.set(irisScaleX, irisScaleY);

    // 6) Silky vertical-gradient cool-indigo upper-eyelid cast shadow (casts across sclera + top iris!)
    if (!isClosed) {
      const shadowTopY = smileLiftY + baseTopY * openScaleY - 2.0;
      lidShadowSprite.position.set(0, shadowTopY);
      lidShadowSprite.scale.set(1.0, 0.55 + 0.55 * halfLidAmt);
      lidShadowSprite.alpha = 0.24 + halfLidAmt * 0.62;
    } else {
      lidShadowSprite.alpha = 0;
    }

    // 7) Independent Eye Highlights (24/25_eye_hl) + subtle additive crystal glow!
    // Floats with independent spring lag (spherical eyeball depth illusion!) & jiggles on blinks/saccades!
    const irisVis = this.partVisibility.get(`eye_iris_${side}`) ?? true;
    const hlVis = this.partVisibility.get(`eye_hl_${side}`) ?? true;
    if (hlNode) {
      if (irisVis && hlVis && !isClosed) {
        // Slightly greater spherical parallax on highlight + independent spring lag + jelly wobble!
        const hlDx = hlLagX * maxGazeX * 1.16 + (hlLagX - lookX) * 2.5;
        const hlDy = -hlLagY * maxGazeY * 1.16 + smileLiftY + lidFollowDy * 0.94 - irisJelly * 2.8;
        const hlPulse = 0.97 + 0.06 * sparklePhase + Math.abs(irisJelly) * 0.08;
        hlNode.position.set(hlDx, hlDy + irisCenterLocalY * (1 - hlPulse));
        hlNode.scale.set(irisScaleX * hlPulse, irisScaleY * hlPulse);
        hlNode.alpha = 0.96;
        if (hlGlowNode) {
          hlGlowNode.alpha = 0.20 + 0.16 * sparklePhase + 0.18 * Math.max(smile, blush) + Math.abs(irisJelly) * 0.18;
        }
      } else {
        hlNode.alpha = 0;
      }
    }

    // 8) Mutually exclusive swap to Panel B hand-drawn smiling eyes OR calm closed blink lash!
    scleraNode.alpha = openVis;
    irisNode.alpha = openVis;
    lidNode.alpha = openVis;

    const lidOn = this.partVisibility.get(`eye_lid_${side}`) ?? true;
    const smilePartOn = this.partVisibility.get(`eye_smile_${side}`) ?? true;
    const useSmileEye = smile >= 0.42;
    if (smileEyeNode) {
      smileEyeNode.alpha = isClosed && lidOn && smilePartOn && useSmileEye ? 1 : 0;
      smileArcG.alpha = 0;
    } else {
      smileArcG.alpha = isClosed && lidOn && useSmileEye ? 1 : 0;
    }
    closedArcG.alpha = isClosed && lidOn && !useSmileEye ? 1 : 0;
  }

  private buildStaticEyeArc(side: 'L' | 'R', width: number, isSmile: boolean): Graphics {
    const g = new Graphics();
    const sgn = side === 'L' ? 1 : -1;
    const halfW = width * 0.46;
    const archY = isSmile ? -width * 0.145 : width * 0.095;
    const maxThick = isSmile ? 5.4 : 5.0;

    // 1) Tapered filled anime eyelash crescent (24 smooth segments)
    const N = 24;
    const upperPts: number[] = [];
    const lowerPts: number[] = [];
    for (let i = 0; i <= N; i++) {
      const t = i / N;
      const u = (t * 2 - 1) * sgn;
      const x = u * halfW;
      const oneMinus = 1 - t;
      const yEndInner = 2.0;
      const yEndOuter = isSmile ? 0.0 : 1.5;
      const yMid = oneMinus * oneMinus * yEndInner + 2 * oneMinus * t * archY + t * t * yEndOuter;
      const taper = Math.sin(t * Math.PI) ** 0.72 * (0.78 + 0.35 * t);
      const halfT = Math.max(0.35, maxThick * 0.5 * taper);
      upperPts.push(x, yMid - halfT);
      lowerPts.unshift(x, yMid + halfT * 0.82);
    }
    g.poly([...upperPts, ...lowerPts], true).fill({ color: 0x26181c, alpha: 0.96 });

    // 2) Subtle warm-brown double-eyelid crease arc cleanly above the lash
    const creasePts: number[] = [];
    for (let i = 2; i <= N - 2; i++) {
      const t = i / N;
      const u = (t * 2 - 1) * sgn;
      const x = u * halfW * 0.92;
      const oneMinus = 1 - t;
      const yMid = oneMinus * oneMinus * 1.5 + 2 * oneMinus * t * archY + t * t * 0.5;
      creasePts.push(x, yMid - (isSmile ? 5.6 : 6.8));
    }
    if (creasePts.length >= 4) {
      g.moveTo(creasePts[0], creasePts[1]);
      for (let i = 2; i < creasePts.length; i += 2) {
        g.lineTo(creasePts[i], creasePts[i + 1]);
      }
      g.stroke({ color: 0x7b5652, width: 1.4, alpha: 0.65, cap: 'round' });
    }
    return g;
  }

  private applyRig(dt: number, micro: ReturnType<MicroMotionController['step']>): void {
    const p = this.current;
    const yaw = clamp(p.head_yaw + micro.idleYaw, -1, 1);
    const pitch = clamp(p.head_pitch + micro.idlePitch, -1, 1);
    const roll = clamp(p.head_roll + micro.idleRoll, -1, 1);

    const rawYawVel = dt > 0 ? (yaw - this.prevYaw) / dt : 0;
    const rawPitchVel = dt > 0 ? (pitch - this.prevPitch) / dt : 0;
    const rawRollVel = dt > 0 ? (roll - this.prevRoll) / dt : 0;
    const rawBounceVel = dt > 0 ? (micro.bodyBounceY - this.prevBounce) / dt : 0;

    // Strictly clamp angular/linear velocities so WebSocket jumps NEVER whip hair or earring
    const yawVel = clamp(rawYawVel, -2.6, 2.6);
    const pitchVel = clamp(rawPitchVel, -2.6, 2.6);
    const rollVel = clamp(rawRollVel, -2.6, 2.6);
    const bounceVel = clamp(rawBounceVel, -3.0, 3.0);
    this.prevYaw = yaw;
    this.prevPitch = pitch;
    this.prevRoll = roll;
    this.prevBounce = micro.bodyBounceY;

    // Expressive 2-stage spring chains with pronounced mass follow-through (~0.2s settle after head stops!)
    const backChain = this.hairBackChain.step(-roll * 0.45 - yaw * 0.42 - yawVel * 0.24 - rollVel * 0.26, dt);
    const sideLChain = this.hairSideLChain.step(-roll * 0.45 - yawVel * 0.28 - rollVel * 0.30, dt);
    const sideRChain = this.hairSideRChain.step(-roll * 0.45 - yawVel * 0.26 - rollVel * 0.28, dt);
    // 3 staggered front-bang spring zones (Left / Center / Right) with subtle blink micro-rustle!
    const frontLChain = this.hairFrontLChain.step(
      -roll * 0.46 - yawVel * 0.13 - rollVel * 0.10 + micro.blinkClose * 0.10,
      dt,
    );
    const frontCChain = this.hairFrontCChain.step(
      -roll * 0.52 - yawVel * 0.11 - rollVel * 0.08 + micro.blinkClose * 0.09,
      dt,
    );
    const frontRChain = this.hairFrontRChain.step(
      -roll * 0.44 - yawVel * 0.14 - rollVel * 0.09 + micro.blinkClose * 0.08,
      dt,
    );
    const earChain = this.earringChain.step(-yawVel * 0.34 - rollVel * 0.36, dt);
    const clothSway = this.clothSpring.step(-roll * 0.72 - yaw * 0.38 - yawVel * 0.12, dt);
    const hairBounce = this.hairBounceSpring.step(
      -micro.bodyBounceY * 0.95 - pitchVel * 0.14 - bounceVel * 0.16 - micro.blinkClose * 0.06,
      dt,
    );

    // Eye-Leads-Head anticipatory gaze + trailing liquid catchlight springs!
    const gazeLeadX = dt > 0 ? clamp((this.target.head_yaw - this.current.head_yaw) * 0.48, -0.36, 0.36) : 0;
    const gazeLeadY = dt > 0 ? clamp((this.target.head_pitch - this.current.head_pitch) * 0.34, -0.24, 0.24) : 0;
    const rawLookX = clamp(p.eye_look_x + micro.saccadeX + gazeLeadX, -1, 1);
    const rawLookY = clamp(p.eye_look_y + micro.saccadeY + gazeLeadY, -1, 1);
    const lookX = dt > 0 ? this.irisSpringX.step(rawLookX, dt) : rawLookX;
    const lookY = dt > 0 ? this.irisSpringY.step(rawLookY, dt) : rawLookY;
    const hlLagX = dt > 0 ? this.highlightLagX.step(rawLookX, dt) : rawLookX;
    const hlLagY = dt > 0 ? this.highlightLagY.step(rawLookY, dt) : rawLookY;

    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;
    const hp = this.meta.head_pivot;

    // 1) Delayed Torso BodyAngle X/Y/Z (~80-110ms inertia lag behind head!) + Emotion Posture!
    const bodyX = dt > 0 ? this.bodyAngleXSpring.step(yaw, dt) : yaw;
    const bodyY = dt > 0 ? this.bodyAngleYSpring.step(pitch, dt) : pitch;
    const bodyZ = dt > 0 ? this.bodyAngleZSpring.step(roll, dt) : roll;

    // Emotion-coupled torso posture: smile lifts chest joyfully, surprise floats up, shy/troubled shrugs shoulders subtly!
    const smileLift = Math.max(0, p.eye_smile - 0.35) * 0.55;
    const surpriseLift = Math.max(0, Math.min(p.eye_open_l, p.eye_open_r) - 1.05) * 4.0;
    const shyShrugTarget = clamp(
      Math.max(0, p.cheek_blush - 0.65) * 2.2 + Math.max(0, -p.brow_l_angle - 0.55) * 1.4,
      0,
      1,
    );
    const shoulderShrug = dt > 0 ? this.shoulderShrugSpring.step(shyShrugTarget, dt) : shyShrugTarget;

    const bodyLeanX = clamp((bodyX * 0.42 + bodyZ * 0.40 + micro.bodyLeanX * 0.72) * (W * 0.032), -28, 28);
    const bodyBounceY = clamp(
      (micro.bodyBounceY - smileLift * 0.55 - surpriseLift * 0.60 - bodyY * 0.25) * (H * 0.0135) -
        micro.breath * (H * 0.0052),
      -22,
      22,
    );
    // ~34% of head tilt propagates to shoulders/collarbone with natural lag!
    const bodyRoll = bodyZ * 0.082 + micro.bodyLeanX * 0.026;
    const headRollRad = roll * 0.235; // up to ~13.5 deg expressive tilt around locked neck joint (ZERO shear!)

    const armLSwing = dt > 0 ? this.armLSpring.step(-bodyZ * 0.72 - micro.bodyLeanX * 0.55 - yawVel * 0.10, dt) : -bodyZ * 0.45;
    const armRSwing = dt > 0 ? this.armRSpring.step(-bodyZ * 0.72 - micro.bodyLeanX * 0.55 - yawVel * 0.10, dt) : -bodyZ * 0.45;

    this.deformArmMesh('arm_L', bodyLeanX, bodyBounceY, bodyRoll, bodyX, micro.breath, shoulderShrug, armLSwing);
    this.deformArmMesh('arm_R', bodyLeanX, bodyBounceY, bodyRoll, bodyX, micro.breath, shoulderShrug, armRSwing);
    this.deformBodyMesh(
      bodyLeanX,
      bodyBounceY,
      bodyRoll,
      bodyX,
      yaw,
      pitch,
      headRollRad,
      micro.breath,
      clothSway,
      shoulderShrug,
    );

    // 2) Lock BOTH backHeadGroup & frontHeadGroup to the exact moved neck-joint anchor!
    const neckX = hp.px + bodyLeanX;
    const neckY = hp.py + bodyBounceY;
    this.backHeadGroup.position.set(neckX, neckY);
    this.backHeadGroup.rotation = headRollRad;

    this.frontHeadGroup.position.set(neckX, neckY);
    this.frontHeadGroup.rotation = headRollRad;

    // 3) Back Hair (3D opposite parallax + true gravity drape + 2-stage S-curve wave + vertical bounce puff)
    this.deformBackHairMesh(yaw, pitch, headRollRad, backChain.root, backChain.tip, hairBounce, micro.breath);

    // 4) 3D Face Base (ellipsoid yaw/pitch warp + anatomical jaw drop + smile cheek lift + 3/4 contour sculpting)
    const mOpen = clamp(p.mouth_open, 0, 1);
    const mForm = clamp(p.mouth_form + micro.speechWidthMod, -1, 1);
    const mO = clamp(p.mouth_o, 0, 1);
    this.deformFaceMesh(yaw, pitch, mOpen, p.eye_smile, mForm);

    // Dynamic chin-on-neck cast shadow (kept strictly narrower than neck column so zero edge spill!)
    if (this.neckShadowSprite) {
      const pitchDown = clamp(-pitch, -0.65, 1.0);
      this.neckShadowSprite.position.set(neckX + yaw * 10.0, neckY - 4.0 + mOpen * 8.0 - pitch * 6.5);
      this.neckShadowSprite.rotation = headRollRad * 0.35;
      this.neckShadowSprite.scale.set(0.41, clamp(0.56 + pitchDown * 0.36 + mOpen * 0.10, 0.32, 0.98));
      this.neckShadowSprite.alpha = clamp(0.18 + pitchDown * 0.18 + mOpen * 0.05, 0.05, 0.38);
    }

    // Dynamic front-bangs cast shadow over forehead skin (strictly clipped inside face_base!)
    if (this.hairFrontShadowNode) {
      const frontVis = this.partVisibility.get('hair_front') ?? true;
      const faceVis = this.partVisibility.get('face_base') ?? true;
      this.hairFrontShadowNode.visible = frontVis && faceVis;
      if (this.hairFrontShadowNode.visible) {
        this.deformFrontHairShadowMesh(
          yaw,
          pitch,
          headRollRad,
          frontLChain,
          frontCChain,
          frontRChain,
          hairBounce,
          mOpen,
          p.eye_smile,
          mForm,
        );
      }
    }

    // 5) Left Earring (z=24 ABOVE side hair, 0.0px locked to EXACT warped earlobe vertex via evalFaceDepth!)
    const earNode = this.parts.get('earring_left');
    const earInfo = this.meta.parts.earring_left;
    if (earNode && earInfo) {
      const earDepth = this.evalFaceDepth(earInfo.pivot.px, earInfo.pivot.py);
      const ew = this.evalHeadWarp(earInfo.pivot.px, earInfo.pivot.py, yaw, pitch, earDepth, mOpen, p.eye_smile, true, mForm);
      earNode.position.set(earInfo.pivot.px - hp.px + ew.dx, earInfo.pivot.py - hp.py + ew.dy);
      // True vertical gravity counter-tilt (~90%) + clamped delayed 2-stage pendulum swing (keeps silver chain crisp!)
      earNode.rotation = -headRollRad * 0.90 + clamp(earChain.root * 0.14 + earChain.tip * 0.18, -0.32, 0.32);
      earNode.scale.set(1.0 - Math.max(0, yaw) * 0.06, 1.0);
    }

    // 6) Cheek Blush (seated directly on face_base cheeks via evalFaceDepth!)
    const blushNode = this.parts.get('cheek_blush');
    const blushInfo = this.meta.parts.cheek_blush;
    if (blushNode && blushInfo) {
      const blushDepth = this.evalFaceDepth(blushInfo.pivot.px, blushInfo.pivot.py);
      const bw = this.evalHeadWarp(blushInfo.pivot.px, blushInfo.pivot.py, yaw, pitch, blushDepth, mOpen, p.eye_smile, true, mForm);
      blushNode.position.set(blushInfo.pivot.px - hp.px + bw.dx, blushInfo.pivot.py - hp.py + bw.dy);
      blushNode.scale.set(1.0 - Math.abs(yaw) * 0.05, 1.0);
      blushNode.alpha = (this.partVisibility.get('cheek_blush') ?? true) ? clamp(p.cheek_blush, 0, 1) : 0;
    }

    // 7) Eyes (Unified per-eye container: curved sclera/mask/eyelid + independent glowing highlights + anticipation widen!)
    for (const side of ['L', 'R'] as const) {
      const bundle = this.eyeBundles.get(side);
      if (!bundle) continue;
      const rawOpen = side === 'L' ? p.eye_open_l : p.eye_open_r;
      const antOpen = rawOpen > 0.35 ? rawOpen + micro.anticipationEyeOpen : rawOpen;
      const open = rawOpen > 0.25 ? antOpen * micro.blinkFactor : rawOpen;
      this.updateEyeBundle(
        bundle,
        yaw,
        pitch,
        open,
        p.eye_smile,
        lookX,
        lookY,
        hlLagX,
        hlLagY,
        micro.irisJelly,
        micro.sparklePhase,
        p.cheek_blush,
      );
    }

    // 8) Eyebrows (3D head-surface locked + blink-coupled dip + speech RMS peak accent + subtle organic asymmetry!)
    const browBlinkDip = micro.blinkClose * 2.6;
    const browSpeechLift = -micro.speechBrowAccent * 3.0;
    for (const side of ['L', 'R'] as const) {
      const browKey = `brow_${side}`;
      const browNode = this.parts.get(browKey);
      const browInfo = this.meta.parts[browKey];
      if (!browNode || !browInfo) continue;
      const sgn = side === 'L' ? 1 : -1;
      const by = (side === 'L' ? p.brow_l_y : p.brow_r_y) + sgn * micro.asymBrow;
      const ba = side === 'L' ? p.brow_l_angle : p.brow_r_angle;
      const browDepth = this.evalFaceDepth(browInfo.pivot.px, browInfo.pivot.py) + 0.03;
      const bw = this.evalHeadWarp(browInfo.pivot.px, browInfo.pivot.py, yaw, pitch, browDepth);
      const farAmt = Math.max(0, yaw * sgn);
      browNode.position.set(
        browInfo.pivot.px - hp.px + bw.dx,
        browInfo.pivot.py - hp.py + bw.dy - by * (browInfo.bbox.h * 0.98) + browBlinkDip + browSpeechLift,
      );
      browNode.rotation = ba * 0.16 * sgn;
      browNode.scale.set(1.0 - farAmt * 0.19, 1.0);
    }

    // 9) 5-State Morphable Mouth (closed / D soft_smile / natural talk_a / B big_smile / O open_o)
    // STRICTLY ONE active mouth sprite per frame!
    // Normal speech uses natural coral mouth_talk_a + rounded mouth_open_o (never over-showing teeth!);
    // Panel B white-teeth grin is reserved for big happy smiles (eye_smile >= 0.72 & high mForm)!
    const isMouthOpen = mOpen >= 0.08;
    const wantsO = mO >= 0.45 || (mForm < -0.32 && mOpen >= 0.18);
    const closingToShut = this.target.mouth_open < 0.05 && mOpen > 0.06;
    if (!isMouthOpen) {
      this.activeOpenMouth = wantsO ? 'o' : 'smile';
    } else if (!closingToShut) {
      if (wantsO) this.activeOpenMouth = 'o';
      else if (mO < 0.25 && mForm > -0.22) this.activeOpenMouth = 'smile';
    }

    const hasSoftSmile = Boolean(this.parts.get('mouth_soft_smile'));
    const hasTalkA = Boolean(this.parts.get('mouth_talk_a'));
    // Pick strictly ONE open mouth mode:
    // - 'o': rounded O/U vowel or surprise
    // - 'big_smile': Panel B radiant white-teeth grin ONLY when genuinely smiling wide (eye_smile >= 0.72 & mForm >= 0.82)
    // - 'soft_smile': Panel D gentle slight-teeth smile ONLY for soft resting smile (eye_smile >= 0.35 & mOpen <= 0.30 & mForm >= 0.62)
    // - 'talk_a': natural anime coral talking mouth (default for all normal speech!)
    let activeMouthKey: 'mouth_closed' | 'mouth_soft_smile' | 'mouth_talk_a' | 'mouth_open_smile' | 'mouth_open_o' =
      'mouth_closed';
    if (isMouthOpen) {
      if (this.activeOpenMouth === 'o') {
        activeMouthKey = 'mouth_open_o';
      } else if (p.eye_smile >= 0.72 && mForm >= 0.82 && mOpen >= 0.42) {
        activeMouthKey = 'mouth_open_smile';
      } else if (hasSoftSmile && p.eye_smile >= 0.35 && mOpen <= 0.30 && mForm >= 0.62) {
        activeMouthKey = 'mouth_soft_smile';
      } else {
        activeMouthKey = hasTalkA ? 'mouth_talk_a' : 'mouth_open_smile';
      }
    }

    const mouthInfo = this.meta.parts.mouth_closed;
    // Match EXACT face_base sagittal depth at the mouth so lips stay 100% locked onto the face/chin midline!
    const mouthDepth = this.evalFaceDepth(mouthInfo.pivot.px, mouthInfo.pivot.py);
    const mw = this.evalHeadWarp(mouthInfo.pivot.px, mouthInfo.pivot.py, yaw, pitch, mouthDepth);
    const pinchAlign = clamp((mOpen - 0.08) / 0.32, 0, 1);
    const mouthJawDy = mOpen * 3.5 * pinchAlign;
    const mouthPerspSx = 1.0 - Math.abs(yaw) * 0.13;

    const mouthKeys = [
      'mouth_closed',
      'mouth_soft_smile',
      'mouth_talk_a',
      'mouth_open_smile',
      'mouth_open_o',
    ] as const;

    for (const mk of mouthKeys) {
      const node = this.parts.get(mk);
      const mInfo = this.meta.parts[mk];
      if (!node || !mInfo) continue;
      const active = mk === activeMouthKey;
      const alpha = active && (this.partVisibility.get(mk) ?? true) ? 1 : 0;
      node.alpha = alpha;
      if (alpha > 0) {
        const alignT = mk === 'mouth_closed' ? 0 : mk === 'mouth_soft_smile' ? Math.min(1, pinchAlign * 1.4) : pinchAlign;
        const my = mouthInfo.pivot.py + (mInfo.pivot.py - mouthInfo.pivot.py) * alignT;
        const jawAdd = mk === 'mouth_closed' ? 0 : mk === 'mouth_soft_smile' ? mouthJawDy * 0.45 : mouthJawDy;
        node.position.set(mInfo.pivot.px - hp.px + mw.dx, my - hp.py + mw.dy + jawAdd);
        node.scale.set(mouthPerspSx, 1.0);
        this.deformMouthMesh(mk, mOpen, mForm, mO, yaw, pitch, micro.asymMouth);
      }
    }

    // 10) Side Hair Locks (pinned to warped temples + true gravity vertical drape + 2-stage S-curve wave)
    this.deformSideHairMesh('hair_side_L', yaw, pitch, headRollRad, sideLChain.root, sideLChain.tip, hairBounce);
    this.deformSideHairMesh('hair_side_R', yaw, pitch, headRollRad, sideRChain.root, sideRChain.tip, hairBounce);

    // 11) Front Bangs & Crown (3D foreground parallax + 3 staggered L/C/R bang spring zones!)
    this.deformFrontHairMesh(yaw, pitch, headRollRad, frontLChain, frontCChain, frontRChain, hairBounce);
  }

  private drawDebugOverlay(): void {
    const g = this.debugOverlay;
    g.clear();
    const hp = this.meta.head_pivot;
    const neckX = this.frontHeadGroup.position.x;
    const neckY = this.frontHeadGroup.position.y;
    const cosR = Math.cos(this.frontHeadGroup.rotation);
    const sinR = Math.sin(this.frontHeadGroup.rotation);

    for (const [key, info] of Object.entries(this.meta.parts)) {
      const node = this.parts.get(key);
      if (!node || !node.visible || node.alpha < 0.05) continue;

      let px = info.pivot.px;
      let py = info.pivot.py;
      if (key !== 'body_outfit' && key !== 'arm_L' && key !== 'arm_R') {
        const lx = info.pivot.px - hp.px;
        const ly = info.pivot.py - hp.py;
        px = neckX + lx * cosR - ly * sinR;
        py = neckY + lx * sinR + ly * cosR;
      }

      const bx = px + (info.bbox.x - info.pivot.px);
      const by = py + (info.bbox.y - info.pivot.py);
      g.rect(bx, by, info.bbox.w, info.bbox.h).stroke({ color: 0x38bdf8, width: 1.1, alpha: 0.45 });

      g.circle(px, py, 3.8).fill({ color: 0xf97316, alpha: 0.92 });
      g.moveTo(px - 6, py).lineTo(px + 6, py).stroke({ color: 0xfef08a, width: 1.1, alpha: 0.85 });
      g.moveTo(px, py - 6).lineTo(px, py + 6).stroke({ color: 0xfef08a, width: 1.1, alpha: 0.85 });
    }
  }
}
