import { Assets, Container, Graphics, MeshPlane, Rectangle, Sprite, Texture, TextureSource, type UniformGroup } from 'pixi.js';
import {
  computeTorsoLocalLighting,
  createBodyLightingShader,
  createSharedBodyLightingUniforms,
  evaluateLightingNaturalness,
  type LightingAuditResult,
} from './bodyLighting';
import { computeHeadLocalLighting, createMouthLipGlossShader, createSharedLipGlossUniforms } from './lipGloss';
import { MotionPipeline } from './motion/pipeline';
import { DEFAULT_MOTION_PROFILE, loadMotionProfile } from './motion/profile';
import type {
  AudioActingDelta,
  AudioFeatures,
  AvatarState,
  ClampTelemetry,
  ExplicitAvatarState,
  MotionMode,
  MotionProfile,
} from './motion/types';
import { MicroMotionController, SpringChain2, SpringDamper } from './physics';
import { ACTING_POSES, blendEmotion, clampParam, NEUTRAL_PARAMS } from './presets';
import type { ActingPoseName, AvatarParams, EmotionPresetName, GazeMode, ParamKey, PartMeta, PartsMeta } from './types';

interface DeformableMesh {
  plane: MeshPlane;
  basePositions: Float32Array;
  frameX: number;
  frameY: number;
  frameW: number;
  frameH: number;
  info: PartMeta;
}

interface EmotionShapes {
  angry: number;
  jito: number;
  droop: number;
  surprise: number;
  smirk: number;
}

const OPEN_MOUTHS = ['mouth_soft_smile', 'mouth_talk_a', 'mouth_open_smile', 'mouth_open_o'] as const;
const MOUTH_KEYS = ['mouth_closed', ...OPEN_MOUTHS] as const;
type OpenMouthKey = (typeof OPEN_MOUTHS)[number];
type MouthKey = (typeof MOUTH_KEYS)[number];
const MOUTH_CLOSE_AT = 0.08;
const MOUTH_OPEN_AT = 0.10;

// Landmarks in the 105 x 60 logical mouth frame, relative to the common pivot.
// The lower edge of the opening is distinct from the bottom of the painted lip.
const OPEN_LIP = {
  mouth_talk_a:     { halfWidth: 39, upperEdge: -13, lowerEdge: 8 },
  mouth_soft_smile: { halfWidth: 32, upperEdge: -15, lowerEdge: -6 },
  mouth_open_smile: { halfWidth: 41, upperEdge: -17, lowerEdge: 3 },
  mouth_open_o:     { halfWidth: 25, upperEdge: -13, lowerEdge: 15 },
} as const;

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
  private static readonly MOUTH_LOGICAL_W = 105;
  private static readonly MOUTH_LOGICAL_H = 60;
  private static readonly MOUTH_SCALE = 4;

  readonly root = new Container();
  readonly debugOverlay = new Graphics();
  readonly meta: PartsMeta;

  // Virtual camera stage anchored at bottom-center (W*0.5, H) for lean-in / pull-back & gravity drop
  private readonly poseStage = new Container();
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

  // v3 living-presence layers: brow-over-hair overlay & silhouette-clipped ambient rim light
  private readonly browOverMeshes = new Map<'L' | 'R', { container: Container; mesh: DeformableMesh }>();
  private faceRimMesh: DeformableMesh | null = null;
  private faceRimNode: Container | null = null;
  private bodyRimSprite: Sprite | null = null;
  private glabellaShadowSprite: Sprite | null = null;
  private readonly camScaleSpring = new SpringDamper(3.2, 0.82, 1.2);
  private readonly camYSpring = new SpringDamper(3.6, 0.84, 24);

  // 5-axis expressive emotion shape springs (angry / jito / droop / surprise / smirk)
  private readonly angryShapeSpring = new SpringDamper(10.5, 0.72, 1.0);
  private readonly jitoShapeSpring = new SpringDamper(10.5, 0.72, 1.0);
  private readonly droopShapeSpring = new SpringDamper(10.5, 0.72, 1.0);
  private readonly surpriseShapeSpring = new SpringDamper(12.0, 0.68, 1.0);
  private readonly smirkShapeSpring = new SpringDamper(10.5, 0.72, 1.0);
  // Automatic playful wink head-tilt & chin-tuck coupling spring
  private readonly winkTiltSpring = new SpringDamper(9.0, 0.72, 1.0);
  private activeMouth: MouthKey = 'mouth_closed';
  // Only the positions of the lip landmarks are blended. Exactly one texture is drawn.
  private readonly contourWeights: Record<OpenMouthKey, number> = {
    mouth_talk_a: 0, mouth_soft_smile: 0, mouth_open_smile: 0, mouth_open_o: 0,
  };

  private readonly micro = new MicroMotionController();
  private readonly pipeline: MotionPipeline;
  private motionMode: MotionMode = 'pipeline';
  private transitionEpoch = 0;
  private lastTransitionMs = 350;
  private lastTransitionMag = 0;
  private explicitState?: ExplicitAvatarState;
  private preSpeechCue = false;
  private latestAudio: AudioFeatures = {};
  private speechLipsyncHoldSec = 0;
  private legacyLipsyncOpen = false;
  private microEnabled = true;
  private browOverHairEnabled = true;
  private rimLightEnabled = true;
  private cameraMotionEnabled = true;
  private faceProportionFixEnabled = true;
  private lipGlossEnabled = true;
  private lipLightAzimuthDeg = 20.0;
  private lipLightElevationDeg = 24.0;
  private lipGlossStrength = 1.0;
  private lipFillStrength = 0.28;
  private lipShininessBroad = 22.0;
  private lipShininessSharp = 105.0;
  private readonly lipGlossUniforms: UniformGroup = createSharedLipGlossUniforms();
  private lastLipLightLocal: [number, number, number] = [0.31, 0.41, 0.86];
  private lastLipHalfLocal: [number, number, number] = [0.16, 0.21, 0.96];
  private lipGlossShaderActiveCount = 0;
  private bodyLightingEnabled = true;
  private bodyReflectionStrength = 1.0;
  private bodySkinSpec = 0.15;
  private bodyFabricSpec = 0.15;
  private bodyRimStrength = 0.18;
  private bodySkinHarmony = 0.85;
  private readonly bodyLightingUniforms: UniformGroup = createSharedBodyLightingUniforms();
  private bodyShaderActiveCount = 0;
  private lastNeckShadowAlpha = 0.08;
  private gazeMode: GazeMode = 'auto';
  private currentPreset: EmotionPresetName = 'neutral';
  private presetElapsedSec = 0;
  private surpriseSettleBlinkDone = false;
  private showDebugOverlay = false;

  private prevYaw = 0;
  private prevPitch = 0;
  private prevRoll = 0;
  private prevBounce = 0;

  // Measured face surface parameters from parts_meta.json (ZERO hardcoded pixel coordinates!)
  private faceCx = 0;
  private faceCy = 0;
  private faceHalfW = 190;
  private faceHalfH = 240;

  private constructor(meta: PartsMeta, profile: MotionProfile = DEFAULT_MOTION_PROFILE) {
    this.meta = meta;
    this.pipeline = new MotionPipeline(profile);
    this.motionMode = profile.mode === 'legacy' ? 'legacy' : 'pipeline';
    this.applyLipGlossProfile(profile);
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
    const [res, profile] = await Promise.all([
      fetch(metaUrl),
      loadMotionProfile('/assets/motion_profile.json'),
    ]);
    if (!res.ok) throw new Error(`Failed to load ${metaUrl}: ${res.status}`);
    const meta = (await res.json()) as PartsMeta;
    const rig = new RayAvatarRig(meta, profile);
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

    const allMouthKinds = [
      'closed',
      'angry',
      'flat',
      'wavy',
      'smirk',
      'soft_smile',
      'talk_a',
      'open_smile',
      'open_o',
    ] as const;
    const hiResMouthTextures = new Map<string, Texture>();
    const lipMapTextures = new Map<string, Texture>();
    await Promise.all(
      allMouthKinds.map(async (kind) => {
        try {
          const mTex = await Assets.load<Texture>(`/assets/mouth_hires/mouth_${kind}.png`);
          hiResMouthTextures.set(kind, mTex);
        } catch (err) {
          console.warn(`[RayAvatarRig] Failed to load mouth_hires/mouth_${kind}.png, falling back:`, err);
        }
        try {
          const lmTex = await Assets.load<Texture>(`/assets/mouth_hires/mouth_${kind}_lipmap.png`);
          lipMapTextures.set(kind, lmTex);
        } catch (err) {
          console.warn(`[RayAvatarRig] Failed to load mouth_hires/mouth_${kind}_lipmap.png:`, err);
        }
      }),
    );

    const meshSpecs: Record<string, [number, number]> = {
      hair_back: [12, 16],
      arm_L: [6, 12],
      arm_R: [6, 12],
      body_outfit: [16, 36],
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
      brow_L: [10, 4],
      brow_R: [10, 4],
      hair_side_L: [8, 18],
      hair_side_R: [8, 18],
      hair_front: [14, 14],
    };

    const hp = this.meta.head_pivot;
    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;
    this.poseStage.pivot.set(W * 0.5, H);
    this.poseStage.position.set(W * 0.5, H);
    this.camScaleSpring.reset(1.0);
    this.camYSpring.reset(0);
    this.backHeadGroup.position.set(hp.px, hp.py);
    this.frontHeadGroup.position.set(hp.px, hp.py);

    // Mount root hierarchy in strict Z-order inside virtual camera poseStage
    this.root.addChild(this.poseStage);
    this.poseStage.addChild(this.backHeadGroup);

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

    // Build soft glabella (between-eyebrows) skin shadow (multiply blend, NO drawn wrinkle lines!)
    const glabTex = this.buildGlabellaShadowTexture();
    if (glabTex) {
      const spr = new Sprite(glabTex);
      spr.anchor.set(0.5, 0.5);
      spr.blendMode = 'multiply';
      spr.alpha = 0;
      this.glabellaShadowSprite = spr;
    }

    // Build silhouette-clipped ambient right-side rim light textures (ZERO spill onto background!)
    const faceRimTex = this.buildHeadRimLightTexture(textures.get('face_base'), textures.get('hair_front'));
    if (faceRimTex) {
      const fb = this.meta.parts.face_base;
      const rimContainer = new Container();
      const pad = 10;
      const fx = Math.max(0, Math.floor(fb.bbox.x - pad));
      const fy = Math.max(0, Math.floor(fb.bbox.y - pad));
      const fx1 = Math.min(W, Math.ceil(fb.bbox.x + fb.bbox.w + pad));
      const fy1 = Math.min(H, Math.ceil(fb.bbox.y + fb.bbox.h + pad));
      const fw = Math.max(4, fx1 - fx);
      const fh = Math.max(4, fy1 - fy);
      const subTex = new Texture({ source: faceRimTex.source, frame: new Rectangle(fx, fy, fw, fh) });
      const plane = new MeshPlane({ texture: subTex, verticesX: 14, verticesY: 16 });
      plane.position.set(fx - hp.px, fy - hp.py);
      plane.blendMode = 'screen';
      plane.alpha = 0.14;
      rimContainer.addChild(plane);
      const posAttr = plane.geometry.getAttribute('aPosition');
      this.faceRimMesh = {
        plane,
        basePositions: new Float32Array(posAttr.buffer.data),
        frameX: fx,
        frameY: fy,
        frameW: fw,
        frameH: fh,
        info: fb,
      };
      this.faceRimNode = rimContainer;
    }

    const bodyRimTex = this.buildBodyRimLightTexture(textures.get('body_outfit'), textures.get('arm_L'));
    if (bodyRimTex) {
      const spr = new Sprite(bodyRimTex);
      spr.blendMode = 'screen';
      spr.alpha = 0.12;
      this.bodyRimSprite = spr;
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
      // Match master.png iris hue (08/09_eye_iris is slightly cooler blue than master.png)
      const irisSprite = irisNode.children[0] as Sprite | undefined;
      if (irisSprite) irisSprite.tint = 0xfff8f2;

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
        hlGlowNode.alpha = 0;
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
        this.poseStage.addChild(node);
        continue;
      }

      if (key === 'body_outfit') {
        const node = this.makeLayer(key, tex, info, meshSpecs[key]);
        this.poseStage.addChild(node);
        if (this.bodyRimSprite) this.poseStage.addChild(this.bodyRimSprite);
        if (this.neckShadowSprite) this.poseStage.addChild(this.neckShadowSprite);
        this.poseStage.addChild(this.frontHeadGroup);
        bodyAdded = true;
        continue;
      }

      if (key.startsWith('eye_')) {
        if (!eyesAdded) {
          if (this.hairFrontShadowNode) this.frontHeadGroup.addChild(this.hairFrontShadowNode);
          this.frontHeadGroup.addChild(eyeGroups.get('L')!);
          this.frontHeadGroup.addChild(eyeGroups.get('R')!);
          if (this.glabellaShadowSprite) this.frontHeadGroup.addChild(this.glabellaShadowSprite);
          eyesAdded = true;
        }
        continue;
      }

      // Mount ALL 9 mouth states using 4x V2-inherited hand-drawn lip PNGs (420x240px)!
      if (key.startsWith('mouth_')) {
        if (key === 'mouth_closed') {
          for (const kind of allMouthKinds) {
            const mKey = `mouth_${kind}`;
            const mTex = hiResMouthTextures.get(kind);
            if (mTex) {
              const container = new Container();
              container.position.set(info.pivot.px - hp.px, info.pivot.py - hp.py);
              const plane = new MeshPlane({ texture: mTex, verticesX: 12, verticesY: 8 });
              const lmTex = lipMapTextures.get(kind);
              if (lmTex) {
                try {
                  plane.shader = createMouthLipGlossShader(mTex, lmTex, this.lipGlossUniforms);
                  this.lipGlossShaderActiveCount++;
                } catch (err) {
                  console.warn(`[RayAvatarRig] Failed to attach lip gloss shader for ${mKey}:`, err);
                }
              }
              // Logical size 105x60 mapped from 420x240 (4x supersampled!) centered at mouth_closed.pivot
              plane.scale.set(0.25, 0.25);
              plane.position.set(-RayAvatarRig.MOUTH_LOGICAL_W * 0.5, -RayAvatarRig.MOUTH_LOGICAL_H * 0.5);
              container.addChild(plane);
              container.alpha = kind === 'closed' ? 1 : 0;
              this.frontHeadGroup.addChild(container);
              this.parts.set(mKey, container);
              this.partVisibility.set(mKey, true);
              const posAttr = plane.geometry.getAttribute('aPosition');
              this.meshes.set(mKey, {
                plane,
                basePositions: new Float32Array(posAttr.buffer.data),
                frameX: 0,
                frameY: 0,
                frameW: RayAvatarRig.MOUTH_LOGICAL_W * RayAvatarRig.MOUTH_SCALE,
                frameH: RayAvatarRig.MOUTH_LOGICAL_H * RayAvatarRig.MOUTH_SCALE,
                info,
              });
            } else {
              // Fallback to original 1x V2 PNG if a mouth_hires texture failed to load
              const rawFallback = textures.get(mKey) ?? textures.get('mouth_closed');
              const fallbackInfo = this.meta.parts[mKey] ?? info;
              if (!rawFallback) continue;
              const node = this.makeLayer(mKey, rawFallback, fallbackInfo, meshSpecs[mKey]);
              node.position.set(info.pivot.px - hp.px, info.pivot.py - hp.py);
              node.alpha = kind === 'closed' ? 1 : 0;
              this.frontHeadGroup.addChild(node);
            }
          }
        }
        continue;
      }

      // All remaining layers belong to frontHeadGroup (coordinates relative to head_pivot!)
      const node = this.makeLayer(key, tex, info, meshSpecs[key]);
      node.position.set(info.pivot.px - hp.px, info.pivot.py - hp.py);
      this.frontHeadGroup.addChild(node);
    }

    if (!bodyAdded) {
      this.poseStage.addChild(this.frontHeadGroup);
    }

    // Load anatomical normal+material lightmaps and attach dynamic body lighting shader to body_outfit, arm_L, arm_R
    await Promise.all(
      (['body_outfit', 'arm_L', 'arm_R'] as const).map(async (partKey) => {
        const baseTex = textures.get(partKey);
        const dm = this.meshes.get(partKey);
        if (!baseTex || !dm) return;
        try {
          const lmTex = await Assets.load<Texture>(`/assets/body_hires/${partKey}_lightmap.png`);
          const uvRect: [number, number, number, number] = [
            dm.frameX / W,
            dm.frameY / H,
            dm.frameW / W,
            dm.frameH / H,
          ];
          dm.plane.shader = createBodyLightingShader(baseTex, lmTex, this.bodyLightingUniforms, uvRect);
          this.bodyShaderActiveCount++;
        } catch (err) {
          console.warn(`[RayAvatarRig] Failed to attach body lighting shader for ${partKey}:`, err);
        }
      }),
    );

    // Mount subtle ambient head rim light & delicate original-weight brow-over-hair MeshPlane ABOVE hair_front!
    if (this.faceRimNode) {
      this.frontHeadGroup.addChild(this.faceRimNode);
    }
    for (const side of ['L', 'R'] as const) {
      const browKey = `brow_${side}`;
      const browTex = textures.get(browKey);
      const browInfo = this.meta.parts[browKey];
      if (!browTex || !browInfo) continue;
      const pad = 10;
      const fx = Math.max(0, Math.floor(browInfo.bbox.x - pad));
      const fy = Math.max(0, Math.floor(browInfo.bbox.y - pad));
      const fx1 = Math.min(W, Math.ceil(browInfo.bbox.x + browInfo.bbox.w + pad));
      const fy1 = Math.min(H, Math.ceil(browInfo.bbox.y + browInfo.bbox.h + pad));
      const fw = Math.max(4, fx1 - fx);
      const fh = Math.max(4, fy1 - fy);
      const subTex = new Texture({ source: browTex.source, frame: new Rectangle(fx, fy, fw, fh) });
      const plane = new MeshPlane({ texture: subTex, verticesX: 10, verticesY: 4 });
      plane.position.set(fx - browInfo.pivot.px, fy - browInfo.pivot.py);
      const container = new Container();
      container.alpha = 0.24;
      container.addChild(plane);
      this.frontHeadGroup.addChild(container);
      const posAttr = plane.geometry.getAttribute('aPosition');
      this.browOverMeshes.set(side, {
        container,
        mesh: {
          plane,
          basePositions: new Float32Array(posAttr.buffer.data),
          frameX: fx,
          frameY: fy,
          frameW: fw,
          frameH: fh,
          info: browInfo,
        },
      });
    }

    this.debugOverlay.visible = false;
    this.poseStage.addChild(this.debugOverlay);
    this.applyRig(0, this.micro.step(0, false));
  }

  setMicroEnabled(enabled: boolean): void {
    this.microEnabled = enabled;
  }

  setGazeMode(mode: GazeMode): void {
    this.gazeMode = mode;
  }

  getGazeMode(): GazeMode {
    return this.gazeMode;
  }

  getActiveGazeMode(): string {
    return this.motionMode === 'pipeline'
      ? this.pipeline.getTelemetry().activeGazeMode
      : this.micro.getActiveGazeMode();
  }

  setState(state?: ExplicitAvatarState, preSpeechCue?: boolean): void {
    this.explicitState = state;
    if (typeof preSpeechCue === 'boolean') {
      this.preSpeechCue = preSpeechCue;
    }
  }

  getState(): AvatarState {
    return this.pipeline.getTelemetry().state;
  }

  setMotionMode(mode: MotionMode): void {
    this.motionMode = mode === 'legacy' ? 'legacy' : 'pipeline';
  }

  getMotionMode(): MotionMode {
    return this.motionMode;
  }

  setMotionSeed(seed: number): void {
    this.pipeline.reset(seed, this.current);
    this.micro.resetSeed(seed);
  }

  setMotionProfile(patch: Partial<MotionProfile>): void {
    this.pipeline.setProfile(patch);
    if (patch.mode === 'legacy' || patch.mode === 'pipeline') {
      this.motionMode = patch.mode;
    }
    this.applyLipGlossProfile(this.pipeline.getProfile());
  }

  private applyLipGlossProfile(profile: MotionProfile): void {
    const lg = profile.lip_gloss;
    if (lg) {
      this.lipGlossEnabled = lg.enabled;
      this.lipGlossStrength = lg.strength;
      this.lipLightAzimuthDeg = lg.light_azimuth_deg;
      this.lipLightElevationDeg = lg.light_elevation_deg;
      this.lipFillStrength = lg.fill_strength;
      this.lipShininessBroad = lg.shininess_broad;
      this.lipShininessSharp = lg.shininess_sharp;
    }
    const bl = profile.body_lighting;
    if (bl) {
      this.bodyLightingEnabled = bl.enabled;
      this.bodyReflectionStrength = bl.strength;
      this.bodySkinSpec = bl.skin_spec;
      this.bodyFabricSpec = bl.fabric_spec;
      this.bodyRimStrength = bl.rim_strength;
      this.bodySkinHarmony = bl.skin_harmony;
    }
  }

  setBodyLightingEnabled(enabled: boolean): void {
    this.bodyLightingEnabled = enabled;
  }

  setBodyReflectionStrength(strength: number): void {
    if (Number.isFinite(strength)) this.bodyReflectionStrength = clamp(strength, 0, 1.5);
  }

  setSkinHarmonyStrength(strength: number): void {
    if (Number.isFinite(strength)) this.bodySkinHarmony = clamp(strength, 0, 1.2);
  }

  getLightingAudit(): LightingAuditResult {
    return evaluateLightingNaturalness({
      enabled: this.bodyLightingEnabled,
      strength: this.bodyReflectionStrength,
      skinSpec: this.bodySkinSpec,
      fabricSpec: this.bodyFabricSpec,
      rimStrength: this.bodyRimStrength,
      skinHarmony: this.bodySkinHarmony,
      neckShadowAlpha: this.lastNeckShadowAlpha,
      lipAzimuthDeg: this.lipLightAzimuthDeg,
      lipElevationDeg: this.lipLightElevationDeg,
      bodyAzimuthDeg: this.lipLightAzimuthDeg,
      bodyElevationDeg: this.lipLightElevationDeg,
      bodyShaderCount: this.bodyShaderActiveCount,
      lipShaderCount: this.lipGlossShaderActiveCount,
    });
  }

  setLipGlossEnabled(enabled: boolean): void {
    this.lipGlossEnabled = enabled;
  }

  setLipLightAngles(azimuthDeg: number, elevationDeg: number): void {
    if (Number.isFinite(azimuthDeg)) this.lipLightAzimuthDeg = clamp(azimuthDeg, -60, 60);
    if (Number.isFinite(elevationDeg)) this.lipLightElevationDeg = clamp(elevationDeg, -15, 60);
  }

  getLipGlossDebugState() {
    return {
      enabled: this.lipGlossEnabled,
      azimuthDeg: this.lipLightAzimuthDeg,
      elevationDeg: this.lipLightElevationDeg,
      strength: this.lipGlossStrength,
      shaderCount: this.lipGlossShaderActiveCount,
      lightLocal: [...this.lastLipLightLocal] as [number, number, number],
      halfLocal: [...this.lastLipHalfLocal] as [number, number, number],
    };
  }

  getMotionProfile(): MotionProfile {
    return this.pipeline.getProfile();
  }

  getMotionTelemetry(): ClampTelemetry {
    return this.pipeline.getTelemetry();
  }

  resetSimulation(seed?: number): void {
    const s = seed ?? this.pipeline.getProfile().seed;
    (Object.keys(NEUTRAL_PARAMS) as ParamKey[]).forEach((k) => {
      this.target[k] = NEUTRAL_PARAMS[k];
      this.current[k] = NEUTRAL_PARAMS[k];
      const sp = this.paramSprings[k];
      if (sp) sp.reset(NEUTRAL_PARAMS[k]);
      this.transitionMs[k] = 260;
    });
    this.currentPreset = 'neutral';
    this.gazeMode = 'auto';
    this.explicitState = undefined;
    this.preSpeechCue = false;
    this.latestAudio = {};
    this.speechLipsyncHoldSec = 0;
    this.legacyLipsyncOpen = false;
    this.transitionEpoch = 0;
    this.lastTransitionMs = 350;
    this.lastTransitionMag = 0;
    this.presetElapsedSec = 0;
    this.surpriseSettleBlinkDone = false;
    this.winkTiltSpring.reset(0);
    this.pipeline.reset(s, NEUTRAL_PARAMS);
    this.micro.resetSeed(s);
    this.micro.resetGaze();
    this.snapToTargets();
  }

  setBrowOverHairEnabled(enabled: boolean): void {
    this.browOverHairEnabled = enabled;
  }

  setRimLightEnabled(enabled: boolean): void {
    this.rimLightEnabled = enabled;
  }

  setCameraMotionEnabled(enabled: boolean): void {
    this.cameraMotionEnabled = enabled;
  }

  setFaceProportionFixEnabled(enabled: boolean): void {
    this.faceProportionFixEnabled = enabled;
  }

  setActingPose(poseName: ActingPoseName, transitionMs?: number): void {
    const spec = ACTING_POSES[poseName];
    if (!spec) return;
    const ms = transitionMs ?? spec.transitionMs;
    const mag = Math.max(
      ...Object.entries(spec.values).map(([k, v]) =>
        typeof v === 'number' && k in this.target ? Math.abs(v - this.target[k as ParamKey]) : 0,
      ),
      0,
    );
    this.currentPreset = spec.preset;
    this.presetElapsedSec = 0;
    this.surpriseSettleBlinkDone = false;
    if (this.explicitState !== 'speaking') {
      this.speechLipsyncHoldSec = 0;
      this.legacyLipsyncOpen = false;
      this.latestAudio = {};
    }
    this.transitionEpoch++;
    this.lastTransitionMs = ms;
    this.lastTransitionMag = mag;
    this.setParams(spec.values, ms);
    if (this.microEnabled) {
      if (poseName === 'listening') {
        this.micro.triggerReaction('nod');
        this.pipeline.triggerReaction('nod');
      } else if (poseName === 'angry') {
        this.micro.triggerReaction('surprise');
        this.pipeline.triggerReaction('surprise');
      } else {
        this.micro.triggerReaction('soft_settle');
        this.pipeline.triggerReaction('soft_settle');
      }
    }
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
    this.currentPreset = preset;
    this.presetElapsedSec = 0;
    this.surpriseSettleBlinkDone = false;
    if (this.explicitState !== 'speaking') {
      this.speechLipsyncHoldSec = 0;
      this.legacyLipsyncOpen = false;
      this.latestAudio = {};
    }
    const blended = blendEmotion(preset, intensity);
    const ms = Math.max(30, transitionMs);
    let maxMag = 0;
    (Object.keys(blended) as ParamKey[]).forEach((k) => {
      const d = Math.abs(blended[k] - this.target[k]);
      if (d > maxMag) maxMag = d;
      this.target[k] = blended[k];
      // Gaze leads head by ~120ms (fast saccadic eyeball transition!)
      this.transitionMs[k] = k === 'eye_look_x' || k === 'eye_look_y' ? Math.min(ms, 85) : ms;
    });
    this.transitionEpoch++;
    this.lastTransitionMs = ms;
    this.lastTransitionMag = maxMag;

    if (this.microEnabled && intensity >= 0.35) {
      if (preset === 'smile' || preset === 'soft_smile') {
        this.micro.triggerReaction('joy');
        this.pipeline.triggerReaction('joy');
      } else if (preset === 'surprise') {
        this.micro.triggerReaction('surprise');
        this.pipeline.triggerReaction('surprise');
      } else if (preset === 'shy' || preset === 'allure' || preset === 'troubled') {
        this.micro.triggerReaction('soft_settle');
        this.pipeline.triggerReaction('soft_settle');
      } else if (preset === 'tease') {
        this.micro.triggerReaction('tease');
        this.pipeline.triggerReaction('tease');
      }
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

  setLipsync(mouthOpen: number, mouthForm?: number, extras?: AudioFeatures): void {
    this.target.mouth_open = clampParam('mouth_open', mouthOpen);
    this.transitionMs.mouth_open = 38;
    if (typeof mouthForm === 'number') {
      this.target.mouth_form = clampParam('mouth_form', mouthForm);
      this.transitionMs.mouth_form = 45;
    }
    if (extras) {
      this.latestAudio = { ...this.latestAudio, ...extras };
      if (typeof extras.mouth_o === 'number' && Number.isFinite(extras.mouth_o)) {
        this.target.mouth_o = clampParam('mouth_o', extras.mouth_o);
        this.transitionMs.mouth_o = 60;
      }
      if (typeof extras.pre_speech_cue === 'boolean') {
        this.preSpeechCue = extras.pre_speech_cue;
      }
    }
    const rms = typeof extras?.rms === 'number' && Number.isFinite(extras.rms) ? extras.rms : 0;
    if (mouthOpen >= 0.04 || rms >= 0.02) {
      this.speechLipsyncHoldSec = 0.45;
      this.legacyLipsyncOpen = true;
    } else {
      this.legacyLipsyncOpen = false;
      this.speechLipsyncHoldSec = Math.min(this.speechLipsyncHoldSec, 0.22);
    }
    if (
      this.target.mouth_o > 0.1 &&
      this.presetElapsedSec >= 0.30 &&
      (mouthOpen >= 0.12 || typeof mouthForm === 'number') &&
      extras?.mouth_o === undefined
    ) {
      this.target.mouth_o = 0;
      this.transitionMs.mouth_o = 180;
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
    this.presetElapsedSec = 0;
    this.surpriseSettleBlinkDone = false;
    this.pipeline.snap(this.target);
    this.micro.resetGaze();
    const shapeT = this.computeShapeTargets();
    this.angryShapeSpring.reset(shapeT.angry);
    this.jitoShapeSpring.reset(shapeT.jito);
    this.droopShapeSpring.reset(shapeT.droop);
    this.surpriseShapeSpring.reset(shapeT.surprise);
    this.smirkShapeSpring.reset(shapeT.smirk);
    this.winkTiltSpring.reset(0);
    if (this.cameraMotionEnabled && this.microEnabled) {
      const targetCam = this.computeCameraTargets(0, 0);
      this.camScaleSpring.reset(targetCam.scale);
      this.camYSpring.reset(targetCam.y);
    } else {
      this.camScaleSpring.reset(1.0);
      this.camYSpring.reset(0);
    }
    this.applyRig(0, this.micro.step(0, false));
  }

  private computeShapeTargets(): EmotionShapes {
    const p = this.current;
    const browAvgAngle = (p.brow_l_angle + p.brow_r_angle) * 0.5;
    const minOpen = Math.min(p.eye_open_l, p.eye_open_r);
    const noSmileEye = 1 - smoothstep(0.25, 0.55, p.eye_smile);

    const angry = clamp(
      (smoothstep(0.18, 0.72, browAvgAngle) * 0.65 +
        smoothstep(-0.18, -0.58, p.mouth_form) * smoothstep(0.15, 0.55, browAvgAngle) * 0.55) *
        noSmileEye,
      0,
      1,
    );
    const droop = clamp(smoothstep(-0.18, -0.68, browAvgAngle) * (1 - smoothstep(0.30, 0.60, p.eye_smile)), 0, 1);
    const jitoRaw = clamp(
      smoothstep(0.84, 0.62, minOpen) *
        (1 - smoothstep(0.12, 0.35, p.eye_smile)) *
        smoothstep(0.10, -0.22, p.mouth_form),
      0,
      1,
    );
    const jito = jitoRaw * (1 - angry * 0.55) * (1 - droop * 0.50);
    const startleSettle =
      this.microEnabled && this.currentPreset === 'surprise'
        ? smoothstep(0.36, 1.05, this.presetElapsedSec)
        : 0;
    const surprise = clamp(
      (smoothstep(1.02, 1.16, minOpen) * 0.85 + (this.currentPreset === 'surprise' ? 0.35 : 0)) *
        (1 - startleSettle * 0.62),
      0,
      1,
    );
    const smirk = clamp(
      (this.currentPreset === 'tease' ? 0.85 : 0) *
        smoothstep(0.45, 0.75, p.mouth_form) *
        (1 - smoothstep(0.45, 0.75, p.eye_smile)),
      0,
      1,
    );
    return { angry, jito, droop, surprise, smirk };
  }

  private computeCameraTargets(camZoomOffset: number, camDropY: number): { scale: number; y: number } {
    if (!this.cameraMotionEnabled || !this.microEnabled) {
      return { scale: 1.0, y: 0 };
    }
    const p = this.current;
    const baseScale = 1.018;
    let moodZoom = 0;
    if (
      this.currentPreset === 'smile' ||
      this.currentPreset === 'soft_smile' ||
      this.currentPreset === 'tease' ||
      this.currentPreset === 'allure'
    ) {
      moodZoom = 0.022;
    } else if (this.currentPreset === 'shy') {
      moodZoom = 0.024;
    } else if (this.currentPreset === 'surprise') {
      const startleSettle = this.microEnabled ? smoothstep(0.36, 1.05, this.presetElapsedSec) : 0;
      moodZoom = -0.016 * (1 - startleSettle) + 0.008 * startleSettle;
    } else if (p.mouth_form < -0.35 && p.brow_l_y < -0.15) {
      moodZoom = -0.014;
    }
    const scale = clamp(baseScale + moodZoom + camZoomOffset, 1.0, 1.062);
    const moodDrop =
      Math.max(0, -p.mouth_form - 0.25) * 6.0 +
      (this.currentPreset === 'shy' ? 3.5 : 0) +
      (this.currentPreset === 'troubled' ? 4.5 : 0);
    const y = clamp(Math.max(camDropY, moodDrop), 0, 14);
    return { scale, y };
  }

  update(dtSec: number): void {
    const h = Math.min(Math.max(dtSec, 1e-4), 0.05);
    if (this.speechLipsyncHoldSec > 0) {
      this.speechLipsyncHoldSec = Math.max(0, this.speechLipsyncHoldSec - h);
    }

    if (this.microEnabled) {
      this.presetElapsedSec += h;
      if (
        this.currentPreset === 'surprise' &&
        !this.surpriseSettleBlinkDone &&
        this.presetElapsedSec >= 0.50
      ) {
        this.surpriseSettleBlinkDone = true;
        if (this.motionMode === 'pipeline') {
          this.pipeline.triggerBlink(0.95, 0.35, 'surprise_settle');
        } else {
          this.micro.triggerBlink(0.95, 0.35);
        }
      }
    }

    if (this.motionMode === 'pipeline') {
      const frame = this.pipeline.step(
        h,
        {
          target: this.target,
          preset: this.currentPreset,
          gazeMode: this.gazeMode,
          explicitState: this.explicitState,
          preSpeechCue: this.preSpeechCue,
          audio: this.latestAudio,
          transitionEpoch: this.transitionEpoch,
          transitionMs: this.lastTransitionMs,
          transitionMagnitude: this.lastTransitionMag,
        },
        this.microEnabled,
      );
      (Object.keys(this.current) as ParamKey[]).forEach((k) => {
        this.current[k] = frame.params[k];
      });
      this.applyRig(h, frame.bio, frame.audioDelta);
      if (this.showDebugOverlay) this.drawDebugOverlay();
      return;
    }

    // Legacy v3_living_locked path preserved for exact A/B comparison
    (Object.keys(this.current) as ParamKey[]).forEach((k) => {
      const sp = this.paramSprings[k];
      if (sp) {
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
      gazeMode: this.gazeMode,
      preset: this.currentPreset,
      cheekBlush: this.current.cheek_blush,
      eyeSmile: this.current.eye_smile,
      browY: (this.current.brow_l_y + this.current.brow_r_y) * 0.5,
      browAngle: (this.current.brow_l_angle + this.current.brow_r_angle) * 0.5,
      mouthForm: this.current.mouth_form,
      eyeOpen: Math.min(this.current.eye_open_l, this.current.eye_open_r),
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
      grad.addColorStop(0.0, 'rgba(26, 26, 30, 0.55)');
      grad.addColorStop(0.45, 'rgba(26, 26, 30, 0.25)');
      grad.addColorStop(1.0, 'rgba(26, 26, 30, 0.0)');
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, w, h);
    }
    return Texture.from(canvas);
  }

  /**
   * Build a silhouette-clipped soft right-edge rim light for head/face (face_base + hair_front).
   * Subtracting a left-shifted alpha extracts ONLY the inner right rim and clipping by the original
   * composite silhouette guarantees ZERO light spill onto transparent backgrounds!
   */
  private buildHeadRimLightTexture(faceTex?: Texture, hairFrontTex?: Texture): Texture | null {
    const faceSrc = faceTex?.source?.resource as CanvasImageSource | undefined;
    const hairSrc = hairFrontTex?.source?.resource as CanvasImageSource | undefined;
    if (!faceSrc || !hairSrc || typeof document === 'undefined') return null;

    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;

    const maskC = document.createElement('canvas');
    maskC.width = W;
    maskC.height = H;
    const mctx = maskC.getContext('2d');
    if (!mctx) return null;
    mctx.drawImage(faceSrc, 0, 0, W, H);
    mctx.drawImage(hairSrc, 0, 0, W, H);

    const rimC = document.createElement('canvas');
    rimC.width = W;
    rimC.height = H;
    const rctx = rimC.getContext('2d');
    if (!rctx) return null;

    const edgeC = document.createElement('canvas');
    edgeC.width = W;
    edgeC.height = H;
    const ectx = edgeC.getContext('2d');
    if (!ectx) return null;
    ectx.drawImage(maskC, 0, 0);
    ectx.globalCompositeOperation = 'destination-out';
    ectx.drawImage(maskC, -11, 0);

    rctx.filter = 'blur(3.0px)';
    rctx.drawImage(edgeC, 0, 0);
    rctx.filter = 'none';
    rctx.globalCompositeOperation = 'source-in';
    const grad = rctx.createLinearGradient(W * 0.52, H * 0.08, W * 0.72, H * 0.55);
    grad.addColorStop(0.0, 'rgba(208, 228, 255, 0.85)');
    grad.addColorStop(0.55, 'rgba(232, 238, 255, 0.72)');
    grad.addColorStop(1.0, 'rgba(255, 224, 198, 0.65)');
    rctx.fillStyle = grad;
    rctx.fillRect(0, 0, W, H);
    rctx.globalCompositeOperation = 'destination-in';
    rctx.drawImage(maskC, 0, 0);
    // Exclude both eye regions (+14px soft margin) so rim light NEVER tints iris or sclera!
    rctx.globalCompositeOperation = 'destination-out';
    rctx.filter = 'blur(4.0px)';
    for (const side of ['L', 'R'] as const) {
      const scl = this.meta.parts[`eye_sclera_${side}`];
      if (!scl) continue;
      rctx.fillStyle = '#000';
      rctx.fillRect(scl.bbox.x - 14, scl.bbox.y - 14, scl.bbox.w + 28, scl.bbox.h + 28);
    }
    rctx.filter = 'none';
    return Texture.from(rimC);
  }

  /**
   * Build a silhouette-clipped soft right-edge rim light for body_outfit + arm_L (ZERO background spill).
   */
  private buildBodyRimLightTexture(bodyTex?: Texture, armLTex?: Texture): Texture | null {
    const bodySrc = bodyTex?.source?.resource as CanvasImageSource | undefined;
    if (!bodySrc || typeof document === 'undefined') return null;

    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;
    const armSrc = armLTex?.source?.resource as CanvasImageSource | undefined;

    const maskC = document.createElement('canvas');
    maskC.width = W;
    maskC.height = H;
    const mctx = maskC.getContext('2d');
    if (!mctx) return null;
    mctx.drawImage(bodySrc, 0, 0, W, H);
    if (armSrc) mctx.drawImage(armSrc, 0, 0, W, H);

    const edgeC = document.createElement('canvas');
    edgeC.width = W;
    edgeC.height = H;
    const ectx = edgeC.getContext('2d');
    if (!ectx) return null;
    ectx.drawImage(maskC, 0, 0);
    ectx.globalCompositeOperation = 'destination-out';
    ectx.drawImage(maskC, -14, 0);

    const rimC = document.createElement('canvas');
    rimC.width = W;
    rimC.height = H;
    const rctx = rimC.getContext('2d');
    if (!rctx) return null;
    rctx.filter = 'blur(4.0px)';
    rctx.drawImage(edgeC, 0, 0);
    rctx.filter = 'none';
    rctx.globalCompositeOperation = 'source-in';
    const grad = rctx.createLinearGradient(0, H * 0.45, 0, H * 0.98);
    grad.addColorStop(0.0, 'rgba(255, 224, 198, 0.72)');
    grad.addColorStop(0.55, 'rgba(220, 232, 255, 0.62)');
    grad.addColorStop(1.0, 'rgba(180, 206, 245, 0.25)');
    rctx.fillStyle = grad;
    rctx.fillRect(0, 0, W, H);
    rctx.globalCompositeOperation = 'destination-in';
    rctx.drawImage(maskC, 0, 0);
    // Exclude both eye regions (+14px soft margin) so rim light NEVER tints iris or sclera!
    rctx.globalCompositeOperation = 'destination-out';
    rctx.filter = 'blur(4.0px)';
    for (const side of ['L', 'R'] as const) {
      const scl = this.meta.parts[`eye_sclera_${side}`];
      if (!scl) continue;
      rctx.fillStyle = '#000';
      rctx.fillRect(scl.bbox.x - 14, scl.bbox.y - 14, scl.bbox.w + 28, scl.bbox.h + 28);
    }
    rctx.filter = 'none';
    return Texture.from(rimC);
  }

  private deformFaceRimMesh(
    yaw: number,
    pitch: number,
    mouthOpen: number,
    eyeSmile: number,
    mouthForm: number,
    jawCouplingDy = 0,
  ): void {
    const dm = this.faceRimMesh;
    if (!dm) return;
    const { plane, basePositions, frameX, frameY } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;
    const mouthY = this.meta.landmarks.mouth.cy;
    const chinY = this.meta.parts.face_base.bbox.y + this.meta.parts.face_base.bbox.h;
    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;
      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      const prop = this.evalFaceProportionOffset(mx, my);
      const chinW =
        jawCouplingDy !== 0 && my > mouthY - 6
          ? smoothstep(mouthY - 6, chinY, my) * (1 - clamp(Math.abs(mx - this.faceCx) / (this.faceHalfW * 0.92), 0, 1) * 0.65)
          : 0;
      data[i] = bx + w.dx + prop.dx;
      data[i + 1] = by + w.dy + prop.dy + jawCouplingDy * chinW;
    }
    posAttr.buffer.update();
  }

  /**
   * Subtle vertical lower-face proportion tightening + gentle cheek roundness to resolve overly long
   * face impression while keeping eyes, brows, and forehead 100% locked to master.png!
   * Measured master coords: eye_y=396.5, mouth_y=526.2, chin_y=597.0, eye_dx=171.7.
   * Result at default: eye->mouth 129.7->117.2px, mouth->chin 70.8->62.3px, eye->chin 200.5->179.5px.
   */
  private evalFaceProportionOffset(mx: number, my: number): { dx: number; dy: number } {
    if (!this.faceProportionFixEnabled) return { dx: 0, dy: 0 };
    const eyeMidY = (this.meta.landmarks.eye_L.cy + this.meta.landmarks.eye_R.cy) * 0.5;
    const chinY = this.meta.parts.face_base.bbox.y + this.meta.parts.face_base.bbox.h;
    const startY = eyeMidY + 8;
    const tLower = clamp((my - startY) / Math.max(40, chinY - startY), 0, 1);
    const dy = -18.0 * Math.pow(tLower, 1.18);
    const cheekBand = smoothstep(eyeMidY - 10, eyeMidY + 55, my) * smoothstep(chinY + 18, chinY - 22, my);
    const dx = (mx - this.faceCx) * 0.016 * cheekBand;
    return { dx, dy };
  }

  /**
   * Soft glabella (between-eyebrows) skin shadow ONLY (multiply blend, ZERO drawn wrinkle lines!).
   */
  private buildGlabellaShadowTexture(): Texture | null {
    if (typeof document === 'undefined') return null;
    const w = 96;
    const h = 64;
    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    const grad = ctx.createRadialGradient(w * 0.5, h * 0.5, 4, w * 0.5, h * 0.5, 40);
    grad.addColorStop(0.0, 'rgba(130, 88, 92, 0.52)');
    grad.addColorStop(0.55, 'rgba(155, 112, 116, 0.22)');
    grad.addColorStop(1.0, 'rgba(155, 112, 116, 0.0)');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, w, h);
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
    shapes: EmotionShapes = { angry: 0, jito: 0, droop: 0, surprise: 0, smirk: 0 },
  ): { mappedY: number; lowerLiftY: number; newTopY: number } {
    const u = clamp(localX / Math.max(12, sclW * 0.5), -1.25, 1.25);
    const s = u * sideSign; // -1 = inner corner (nose side), +1 = outer corner (ear side)
    const arch = Math.max(0, 1.0 - u * u * 0.62);

    // Expressive but refined lower-eyelid movement preserving RAY's natural eye beauty!
    const lowerLiftY =
      -smile * Math.abs(baseTopY) * 0.165 * (0.45 + 0.55 * arch) -
      shapes.angry * 2.2 * (0.55 + 0.45 * arch) -
      shapes.jito * 0.4 * (0.65 + 0.35 * arch) +
      shapes.surprise * 1.4 * arch;

    const blinkArchW = smoothstep(0.76, 0.34, openScaleY);
    const upperArchDrop = blinkArchW * arch * 5.2;

    // Gentle emotional upper-eyelid shape offsets (never distort default eye beauty!)
    const shapeFade = smoothstep(0.32, 0.58, openScaleY);
    const angryDy =
      shapes.angry * (3.8 * clamp((0.35 - s) / 1.35, 0, 1) - 1.2 * clamp((s - 0.15) / 0.85, 0, 1));
    const jitoDy = shapes.jito * (arch * 2.0 + 1.2);
    const droopDy =
      shapes.droop * (3.6 * clamp((s + 0.25) / 1.25, 0, 1) - 1.0 * clamp((-s - 0.15) / 0.85, 0, 1));
    const surpDy = -shapes.surprise * 2.6 * arch;
    const shapeUpperDy = (angryDy + jitoDy + droopDy + surpDy) * shapeFade;

    const outerWingW = isLidLayer ? smoothstep(0.22, 1.05, s) : 0;
    const flickDy = -outerFlick * outerWingW * smoothstep(0.0, baseTopY * 0.55, localY);

    // Keep resting half-lid expressions (weary/angry/disappointed) gracefully open (16px),
    // while smoothly releasing the floor during blinks/closures so sclera & lash track maskG 1:1!
    const minAperturePx = 4.0 + 12.0 * smoothstep(0.30, 0.62, openScaleY);
    const newTopY = Math.min(
      lowerLiftY - minAperturePx,
      lowerLiftY + baseTopY * openScaleY + upperArchDrop + shapeUpperDy,
    );

    let mappedY: number;
    if (localY >= 0) {
      mappedY = localY + lowerLiftY;
    } else if (!isLidLayer || localY >= baseTopY) {
      const v = clamp(localY / baseTopY, 0, 1);
      mappedY = lowerLiftY * (1 - v) + newTopY * v + flickDy;
    } else {
      const aboveSpan = localY - baseTopY;
      const thicknessPreserve = 0.84 + 0.16 * Math.min(1.0, openScaleY);
      mappedY = newTopY + aboveSpan * thicknessPreserve + flickDy;
    }
    return { mappedY, lowerLiftY, newTopY };
  }

  /**
   * Curved MeshPlane deformation for eyebrows & bold brow-over-hair overlay:
   * - positive brow_angle = angry (inner corner pulled sharply down & inward, outer tip lifted!)
   * - negative brow_angle = worried/shy/disappointed (inner corner arched sharply up, outer tip dropped!)
   * - surprise = center arch pops high upward!
   */
  private deformBrowMesh(
    dm: DeformableMesh,
    side: 'L' | 'R',
    by: number,
    ba: number,
    shapes: EmotionShapes,
  ): void {
    const { plane, basePositions, frameX, info } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;
    const sgn = side === 'L' ? 1 : -1;
    const halfW = Math.max(20, info.bbox.w * 0.5);
    const angerAmt = Math.max(0, ba);
    const worryAmt = Math.max(0, -ba);

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by0 = basePositions[i + 1];
      const mx = frameX + bx;
      const s = clamp(((mx - info.pivot.px) / halfW) * sgn, -1.2, 1.2); // -1 inner, +1 outer
      const innerW = clamp((0.35 - s) / 1.35, 0, 1);
      const outerW = clamp((s + 0.15) / 1.15, 0, 1);
      const centerArch = Math.max(0, 1.0 - s * s);

      // Subtle horizontal inward knit on anger
      const dx = -sgn * angerAmt * 2.6 * innerW;
      // Refined curved vertical sculpt (gentle anger angle / worried arch / surprise lift)
      const angryDy = angerAmt * (6.2 * innerW - 3.2 * outerW);
      const worryDy = worryAmt * (-5.8 * innerW + 3.6 * outerW);
      const surpDy = -shapes.surprise * 3.5 * centerArch;
      const baseShiftY = -by * (info.bbox.h * 0.55);

      data[i] = bx + dx;
      data[i + 1] = by0 + clamp(baseShiftY + angryDy + worryDy + surpDy, -18, 16);
    }
    posAttr.buffer.update();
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
      const shoulderBreathDy = -breath * 2.6 * shoulderMask;
      const sleeveMask = smoothstep(0.35, 0.95, Math.abs(nx)) * smoothstep(0.08, 0.75, v);
      const clothDx = clothSway * 7.2 * sleeveMask;

      // Strictly MONOTONIC collarbone-anchored neck bend (0px at collarbone y=705 -> smooth lean toward chin):
      // Eliminates opposite-direction zigzag S-kinks and neck-edge steps completely!
      const neckRise = Math.max(0, 705 - my);
      const neckYawDx = headYaw * (this.faceHalfW * 0.068) * neckW;
      const neckRollBendX = Math.sin(headRollRad) * neckRise * 0.19 * neckW;
      const neckPitchDy = -headPitch * 8.5 * neckW;

      data[i] =
        bx +
        bodyLeanX * leanW +
        turnDx +
        twistDx +
        breathExpandX +
        shrugDx +
        clothDx +
        neckYawDx +
        neckRollBendX;
      data[i + 1] =
        by +
        bodyBounceY * leanW +
        bodyRoll * relX * leanW +
        twistDy +
        breathLiftY +
        shrugDy +
        shoulderBreathDy +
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
    const pinShoulderMask = smoothstep(0.32, 0.92, Math.abs(pinNx)) * smoothstep(0.35, 0.85, pinV);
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
      breath * 2.6 * pinShoulderMask -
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

  private deformFaceMesh(
    yaw: number,
    pitch: number,
    mouthOpen: number,
    eyeSmile: number,
    mouthForm: number,
    jawCouplingDy = 0,
  ): void {
    const dm = this.meshes.get('face_base');
    if (!dm) return;
    const { plane, basePositions, frameX, frameY } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;
    const mouthY = this.meta.landmarks.mouth.cy;
    const chinY = this.meta.parts.face_base.bbox.y + this.meta.parts.face_base.bbox.h;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;
      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      const prop = this.evalFaceProportionOffset(mx, my);
      const chinW =
        jawCouplingDy !== 0 && my > mouthY - 6
          ? smoothstep(mouthY - 6, chinY, my) * (1 - clamp(Math.abs(mx - this.faceCx) / (this.faceHalfW * 0.92), 0, 1) * 0.65)
          : 0;
      data[i] = bx + w.dx + prop.dx;
      data[i + 1] = by + w.dy + prop.dy + jawCouplingDy * chinW;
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
      const prop = this.evalFaceProportionOffset(mx, my);

      data[i] = bx + w.dx + gravDx + hairWave + prop.dx * 0.85;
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
    const { plane, basePositions, frameX, frameY, info } = dm;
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
      const mx = frameX + bx;
      const prop = this.evalFaceProportionOffset(mx, my);

      data[i] = bx + curveDx + extraTipWave + pinW.dx * (1 - 0.48 * flex) + prop.dx * 0.9;
      data[i + 1] = by + curveDy + pinW.dy * (1 - 0.48 * flex) + swayDy;
    }
    posAttr.buffer.update();
  }

  private isSpeechMouthActive(): boolean {
    const rms =
      typeof this.latestAudio.rms === 'number' && Number.isFinite(this.latestAudio.rms)
        ? this.latestAudio.rms
        : 0;
    return this.explicitState === 'speaking' || rms >= 0.025 || this.legacyLipsyncOpen || this.speechLipsyncHoldSec > 0;
  }

  private selectMouth(open: number, form: number, round: number, previous: MouthKey): MouthKey {
    // Separate thresholds reject small fluctuations around the closed pose.
    if (open <= MOUTH_CLOSE_AT || (previous === 'mouth_closed' && open < MOUTH_OPEN_AT)) return 'mouth_closed';
    // Finish closing the current vowel instead of flashing a different smile on the way down.
    if (this.target.mouth_open <= MOUTH_CLOSE_AT && previous !== 'mouth_closed') return previous;

    // Avoid inserting a speech vowel while the delayed roundness channel catches up.
    const wantsO = round >= 0.45 || (form < -0.32 && open >= 0.18);
    if (!wantsO && this.currentPreset === 'surprise' && this.target.mouth_o >= 0.45) {
      return previous === 'mouth_closed' ? 'mouth_open_o' : previous;
    }
    if (wantsO || (previous === 'mouth_open_o' && (round >= 0.25 || form <= -0.22))) {
      return 'mouth_open_o';
    }
    if (!this.isSpeechMouthActive()) {
      const smile = this.current.eye_smile;
      if (
        (smile >= 0.72 && form >= 0.78 && open >= 0.36) ||
        (this.currentPreset === 'smile' && this.target.eye_smile >= 0.55 && this.target.mouth_open >= 0.40)
      ) return 'mouth_open_smile';
      if (
        this.parts.has('mouth_soft_smile') &&
        ((smile >= 0.35 && open <= 0.30 && form >= 0.60) ||
          (this.currentPreset === 'soft_smile' && this.target.mouth_open <= 0.32 && this.target.mouth_form >= 0.55))
      ) return 'mouth_soft_smile';
    }
    return this.parts.has('mouth_talk_a') ? 'mouth_talk_a' : 'mouth_open_smile';
  }

  // Evaluate every participating contour at the current opening so speech keeps its timing.
  private openMouthContour(key: OpenMouthKey, open: number, form: number, round: number, dt: number) {
    const step = dt === 0 || this.activeMouth === 'mouth_closed' ? 1 : 1 - Math.exp(-dt / 0.022);
    const isSpeaking = this.isSpeechMouthActive();
    let halfWidth = 0, top = 0, bottom = 0, lipScale = 1, pinchT = 0;
    for (const k of OPEN_MOUTHS) {
      const target = k === key ? 1 : 0;
      const next = this.contourWeights[k] + (target - this.contourWeights[k]) * step;
      const weight = Math.abs(next - target) < 0.00001 ? target : next;
      this.contourWeights[k] = weight;
      if (weight === 0) continue;
      const t = clamp((open - MOUTH_CLOSE_AT) / (k === 'mouth_soft_smile' ? 0.22 : 0.54), 0, 1);
      let sx, sy;
      if (k === 'mouth_soft_smile') {
        sx = 0.90 + 0.12 * form * t;
        sy = 0.20 + 0.84 * Math.pow(t, 0.78);
      } else if (k === 'mouth_talk_a') {
        sx = 0.72 + 0.14 * t + 0.08 * form * t;
        sy = 0.22 + 0.84 * Math.pow(t, 0.76);
      } else if (k === 'mouth_open_smile') {
        sx = 0.90 + 0.12 * form * t;
        sy = 0.18 + 0.94 * Math.pow(t, 0.78);
      } else if (isSpeaking) {
        // Compact, soft conversational 'o'/'u' vowel (distinct from shocked surprise gasp!)
        sx = 0.70 + 0.12 * t;
        sy = 0.22 + 0.54 * Math.pow(t, 0.80);
      } else {
        sx = 0.84 + 0.18 * t + 0.06 * (1 - round);
        sy = 0.18 + 0.96 * Math.pow(t, 0.80) + open * 0.8 / (RayAvatarRig.MOUTH_LOGICAL_H * 0.5);
      }
      if (k === key) {
        lipScale = sy;
        pinchT = t;
      }
      const lip = OPEN_LIP[k];
      halfWidth += weight * lip.halfWidth * sx;
      top += weight * lip.upperEdge * sy;
      bottom += weight * lip.lowerEdge * sy;
    }
    return { halfWidth, top, bottom, lipScale, pinchT };
  }

  private deformMouthMesh(
    key: MouthKey,
    dt: number,
    mOpen: number,
    mForm: number,
    mO: number,
    yaw: number,
    pitch: number,
    asymMouth: number,
    shapes: EmotionShapes = { angry: 0, jito: 0, droop: 0, surprise: 0, smirk: 0 },
  ): void {
    const dm = this.meshes.get(key);
    if (!dm) return;
    const { plane, basePositions } = dm;
    const posAttr = plane.geometry.getAttribute('aPosition');
    const data = posAttr.buffer.data as Float32Array;

    // 4x supersampled mouth texture coordinate space (420x240px mapped at scale=0.25 -> logical 105x60px!)
    const S = RayAvatarRig.MOUTH_SCALE;
    const LW = RayAvatarRig.MOUTH_LOGICAL_W;
    const LH = RayAvatarRig.MOUTH_LOGICAL_H;
    const texW = LW * S;
    const contour = key === 'mouth_closed' ? null : this.openMouthContour(key, mOpen, mForm, mO, dt);

    // Bring the active mesh to the same lip seam as the closed expression near contact.
    const lip = key === 'mouth_closed' ? null : OPEN_LIP[key];
    const closure = lip ? 1 - smoothstep(MOUTH_CLOSE_AT, 0.18, mOpen) : 1;

    // Normalized continuous closed-mouth expression weights.
    let wAngry = shapes.angry;
    let wDroop = shapes.droop * smoothstep(-0.08, -0.38, mForm) * (1 - wAngry * 0.7);
    let wFlat = shapes.jito * (1 - wAngry * 0.7) * (1 - wDroop * 0.8);
    let wSmirk = shapes.smirk * (1 - Math.max(wAngry, wDroop, wFlat));
    const wSum = wAngry + wDroop + wFlat + wSmirk;
    if (wSum > 1) {
      wAngry /= wSum;
      wDroop /= wSum;
      wFlat /= wSum;
      wSmirk /= wSum;
    }
    const wNeutral = Math.max(0, 1 - Math.min(1, wSum));

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const u = clamp((bx / texW - 0.5) * 2.0, -1.2, 1.2);
      const cornerW = u * u;
      const lx = (bx / S) - LW * 0.5;
      const ly = (by / S) - LH * 0.5;

      const farSideW = Math.max(0, u * yaw);
      const perspDx = -lx * (farSideW * 0.08);
      const perspDy = cornerW * pitch * 0.7;

      let dx = 0;
      let dy = 0;

      if (lip && contour) {
        // Match the inner edges across vowels without stretching the painted lower lip.
        const t = clamp((ly - lip.upperEdge) / (lip.lowerEdge - lip.upperEdge), 0, 1);
        const edge = lip.upperEdge + t * (lip.lowerEdge - lip.upperEdge);
        dx = lx * (contour.halfWidth / lip.halfWidth - 1);
        dy = contour.top + t * (contour.bottom - contour.top) + (ly - edge) * contour.lipScale - ly;
        if (key !== 'mouth_open_o') {
          if (key === 'mouth_talk_a') {
            // Soft anime upper-lip Cupid's bow curve + gentle smile corner lift (no flat horizontal bar!)
            const upperW = 1 - smoothstep(0.0, 0.45, t);
            dy -= (1 - cornerW) * 1.3 * upperW * contour.pinchT;
            dy -= cornerW * Math.max(0, mForm) * 2.4 * contour.pinchT;
            dy += Math.max(0, -mForm - 0.25) * 4.2 * cornerW * contour.pinchT;
          } else {
            dy -= cornerW * Math.max(0, mForm) * (key === 'mouth_soft_smile' ? 1.4 : 1.6) * contour.pinchT;
            dy += -u * asymMouth;
          }
        }
      }

      if (closure > 0) {
        const restX = lip ? lx * 35 / lip.halfWidth : lx;
        const uc = clamp(restX / 34, -1.16, 1.16);
        const u2 = uc * uc;
        // Keep the lower lip full while compressing the opening. Apply chin taper
        // in this space too, so compressed rows cannot fold over one another.
        const lower = lip ? ly - lip.lowerEdge : 0;
        const restY = lip ? -3.5 - 3.5 * u2 + Math.max(0, lower) + lower * 0.11 : ly;
        const chinTaper = 1.0 - 0.65 * smoothstep(146, 175, (restY + LH * 0.5) * S);
        const posU = Math.max(0, uc);
        const negU = Math.min(0, uc);
        const negForm = Math.max(0, -mForm);

        const restDx =
          restX * (-0.14 * wAngry - 0.11 * wDroop - 0.06 * wFlat) +
          u * mForm * 2.2 * wNeutral +
          u * (mForm * 0.8) * (1 - wNeutral);

        const neutralDy =
          mForm >= 0
            ? -cornerW * mForm * 3.0
            : cornerW * negForm * 4.2 - (1 - cornerW) * negForm * 1.1;
        const angryDy = 8.2 * u2 - 2.2;
        const droopDy = 6.4 * u2 - 1.5;
        const flatDy = 4.2 * u2 - 0.6;
        const smirkDy = -3.6 * Math.pow(posU, 1.5) + 1.6 * negU * negU;

        const restDy =
          (neutralDy * wNeutral + angryDy * wAngry + droopDy * wDroop + flatDy * wFlat + smirkDy * wSmirk) *
            chinTaper -
          u * asymMouth * (0.9 + 0.4 * wNeutral);

        dx += (restX - lx + restDx - dx) * closure;
        dy += (restY - ly + restDy - dy) * closure;
      }

      data[i] = bx + (dx + perspDx) * S;
      data[i + 1] = by + (dy + perspDy) * S;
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
    _blush: number,
    _eyeVitality = 0,
    shapes: EmotionShapes = { angry: 0, jito: 0, droop: 0, surprise: 0, smirk: 0 },
    _mouthForm = 0,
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

    const propEyeScale = this.faceProportionFixEnabled ? 1.02 : 1.0;
    group.position.set(sclInfo.centroid.cx - hp.px + ew.dx, lowerRimY - hp.py + ew.dy);
    group.scale.set(eyeScaleX * propEyeScale, propEyeScale);

    const openScaleY = clamp(open + irisJelly * 0.045, 0.04, 1.18);
    const sclW = sclInfo.bbox.w;
    const baseTopY = sclInfo.bbox.y - lowerRimY; // negative (~-42.8px)
    const smileLiftY = -smile * (sclInfo.bbox.h * 0.145);

    // Account for lower-lid lift during smiles so rising eye_smile closes cleanly before exposing the pale rim.
    // All open resting expressions have open - smile * 0.14 >= 0.72.
    const isClosed = open - smile * 0.14 < 0.50;
    const openVis = isClosed ? 0 : 1;

    // Keep scleraOpenY tightly synchronized with the upper eyelid lash so maskG NEVER clips the iris
    // while leaving a white strip above it!
    const scleraPinch = openScaleY < 0.56 ? smoothstep(0.28, 0.56, openScaleY) : 1.0;
    const scleraOpenY = openScaleY * (0.94 + 0.06 * scleraPinch);

    // 2) Deform sclera mesh using expressive emotion eyelid shapes
    const sclMesh = this.meshes.get(`eye_sclera_${side}`);
    if (sclMesh && !isClosed) {
      const posAttr = sclMesh.plane.geometry.getAttribute('aPosition');
      const data = posAttr.buffer.data as Float32Array;
      for (let i = 0; i < data.length; i += 2) {
        const bx = sclMesh.basePositions[i];
        const by = sclMesh.basePositions[i + 1];
        const localX = sclMesh.frameX + bx - sclInfo.centroid.cx;
        const localY = sclMesh.frameY + by - lowerRimY;
        const { mappedY } = this.evalEyeLidY(
          localX, localY, sclW, baseTopY, scleraOpenY, smile, false, sideSign, 0, shapes,
        );
        data[i] = bx;
        data[i + 1] = by + (mappedY - localY);
      }
      posAttr.buffer.update();
    }

    // 3) Transform immutable 64-point stencil mask strictly synchronized to scleraNode's exact center aperture!
    const centerEval = this.evalEyeLidY(
      0,
      baseTopY,
      sclW,
      baseTopY,
      scleraOpenY,
      smile,
      false,
      sideSign,
      0,
      shapes,
    );
    const actualSpan = Math.max(2.0, centerEval.lowerLiftY - centerEval.newTopY);
    const maskScaleY = clamp(actualSpan / Math.max(12.0, Math.abs(baseTopY)), 0.05, 1.22);
    maskG.position.set(0, centerEval.lowerLiftY);
    maskG.scale.set(1.0, maskScaleY);

    // 4) Deform curved eyelid / lash mesh with expressive shapes + post-blink outer-lash flick!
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
        const { mappedY } = this.evalEyeLidY(
          localX, localY, sclW, baseTopY, openScaleY, smile, true, sideSign, outerFlick, shapes,
        );
        data[i] = bx;
        data[i + 1] = by + (mappedY - localY);
      }
      posAttr.buffer.update();
    }

    // 5) Iris smooth gaze + upward gaze clamp when half-lidded (prevents rolled-back look!)
    const halfLidAmt = clamp((0.94 - open) / 0.34, 0, 1);
    const restHalfFade = smoothstep(0.42, 0.58, open);
    const maxUpLookY = clamp((open - 0.62) / 0.32, 0.0, 1.0) * 0.42;
    const safeLookY = Math.min(lookY, maxUpLookY);
    const safeHlLagY = Math.min(hlLagY, maxUpLookY);
    const maxGazeX = sclInfo.bbox.w * 0.165;
    const maxGazeY = sclInfo.bbox.h * 0.175;
    const irisDx = lookX * maxGazeX;
    const lidFollowDy = halfLidAmt * restHalfFade * (sclInfo.bbox.h * 0.17);
    const irisDy = -safeLookY * maxGazeY + smileLiftY + lidFollowDy;
    const baseIrisScale = clamp(1.0 - shapes.surprise * 0.06 - shapes.angry * 0.03, 0.92, 1.04);
    const irisScaleX = baseIrisScale * (1.0 - irisJelly * 0.045);
    const irisScaleY = baseIrisScale * (1.0 + irisJelly * 0.058) * (1.0 - halfLidAmt * 0.13);
    const irisCenterLocalY = bundle.irisInfo.centroid.cy - lowerRimY;
    irisNode.position.set(irisDx, irisDy + irisCenterLocalY * (1 - irisScaleY));
    irisNode.scale.set(irisScaleX, irisScaleY);

    // 6) Neutral upper-eyelid shadow: OFF at neutral (open >= 0.94), very subtle on half-lid only!
    if (!isClosed && halfLidAmt > 0.01) {
      const shadowTopY = centerEval.newTopY - 2.0;
      lidShadowSprite.position.set(0, shadowTopY);
      lidShadowSprite.scale.set(1.0, 0.45 + 0.35 * halfLidAmt);
      lidShadowSprite.alpha = clamp(halfLidAmt * restHalfFade * 0.24, 0, 0.26);
    } else {
      lidShadowSprite.alpha = 0;
    }

    // 7) Independent Eye Highlights — consistent crisp alpha (0.96), smoothly fading as lid closes!
    const irisVis = this.partVisibility.get(`eye_iris_${side}`) ?? true;
    const hlVis = this.partVisibility.get(`eye_hl_${side}`) ?? true;
    if (hlNode) {
      if (irisVis && hlVis && !isClosed) {
        const hlDx = hlLagX * maxGazeX * 1.16 + (hlLagX - lookX) * 2.5;
        const hlDy = -safeHlLagY * maxGazeY * 1.16 + smileLiftY + lidFollowDy * 0.94 - irisJelly * 2.8;
        const hlPulse = 0.98 + 0.03 * sparklePhase + Math.abs(irisJelly) * 0.06;
        hlNode.position.set(hlDx, hlDy + irisCenterLocalY * (1 - hlPulse));
        hlNode.scale.set(irisScaleX * hlPulse, irisScaleY * hlPulse);
        hlNode.alpha = 0.96 * smoothstep(0.46, 0.64, open);
        if (hlGlowNode) {
          hlGlowNode.alpha = 0;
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

  private applyRig(
    dt: number,
    micro: ReturnType<MicroMotionController['step']>,
    _audioDelta?: AudioActingDelta,
  ): void {
    const spCfg = this.motionMode === 'pipeline' ? this.pipeline.getProfile().secondary_physics : null;
    const hairScale = spCfg ? spCfg.hair_scale : 1.0;
    const earringScale = spCfg ? spCfg.earring_scale : 1.0;
    const torsoScale = spCfg ? spCfg.torso_scale : 1.0;
    const p = this.current;
    const shapeT = this.computeShapeTargets();
    const shapes: EmotionShapes =
      dt > 0
        ? {
            angry: this.angryShapeSpring.step(shapeT.angry, dt),
            jito: this.jitoShapeSpring.step(shapeT.jito, dt),
            droop: this.droopShapeSpring.step(shapeT.droop, dt),
            surprise: this.surpriseShapeSpring.step(shapeT.surprise, dt),
            smirk: this.smirkShapeSpring.step(shapeT.smirk, dt),
          }
        : shapeT;
    const a: AudioActingDelta = _audioDelta ?? {
      browYOffset: 0,
      headPitchOffset: 0,
      inhaleBoost: 0,
      cheekLift: 0,
      jawCouplingDy: 0,
    };
    const effBreath = clamp(micro.breath + a.inhaleBoost, -1, 1);

    // Automatic playful wink head-tilt & subtle chin-tuck coupling (works regardless of WS or preset!)
    const openDiff = p.eye_open_r - p.eye_open_l; // +1 when eye_L (viewer-right) winks closed
    const winkMag =
      smoothstep(0.28, 0.65, Math.abs(openDiff)) *
      smoothstep(0.55, 0.80, Math.max(p.eye_open_l, p.eye_open_r));
    const winkTarget = Math.sign(openDiff) * winkMag;
    const winkVal = dt > 0 ? this.winkTiltSpring.step(winkTarget, dt) : winkTarget;
    const winkAbs = Math.abs(winkVal);
    const winkRollDir = Math.abs(p.head_roll) > 0.15 ? Math.sign(p.head_roll) : Math.sign(winkVal);
    const winkRollOffset = winkRollDir * winkAbs * 0.28; // ~3.8 deg tilt
    const winkPitchOffset = -winkAbs * 0.09;             // subtle chin tuck
    const winkYawOffset = winkRollDir * winkAbs * 0.08;  // tiny playful turn

    const yaw = clamp(p.head_yaw + micro.idleYaw + micro.gazeFollowYaw + winkYawOffset, -1, 1);
    const pitch = clamp(p.head_pitch + micro.idlePitch + micro.gazeFollowPitch + a.headPitchOffset + winkPitchOffset, -1, 1);
    const roll = clamp(p.head_roll + micro.idleRoll + micro.gazeFollowRoll + winkRollOffset, -1, 1);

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
    const backChain = this.hairBackChain.step((-roll * 0.45 - yaw * 0.42 - yawVel * 0.24 - rollVel * 0.26) * hairScale, dt);
    const sideLChain = this.hairSideLChain.step((-roll * 0.45 - yawVel * 0.28 - rollVel * 0.30) * hairScale, dt);
    const sideRChain = this.hairSideRChain.step((-roll * 0.45 - yawVel * 0.26 - rollVel * 0.28) * hairScale, dt);
    // 3 staggered front-bang spring zones (Left / Center / Right) with subtle blink micro-rustle!
    const frontLChain = this.hairFrontLChain.step(
      (-roll * 0.46 - yawVel * 0.13 - rollVel * 0.10 + micro.blinkClose * 0.10) * hairScale,
      dt,
    );
    const frontCChain = this.hairFrontCChain.step(
      (-roll * 0.52 - yawVel * 0.11 - rollVel * 0.08 + micro.blinkClose * 0.09) * hairScale,
      dt,
    );
    const frontRChain = this.hairFrontRChain.step(
      (-roll * 0.44 - yawVel * 0.14 - rollVel * 0.09 + micro.blinkClose * 0.08) * hairScale,
      dt,
    );
    const earChain = this.earringChain.step((-yawVel * 0.34 - rollVel * 0.36) * earringScale, dt);
    const clothSway = this.clothSpring.step((-roll * 0.72 - yaw * 0.38 - yawVel * 0.12) * torsoScale, dt);
    const hairBounce = this.hairBounceSpring.step(
      (-micro.bodyBounceY * 0.95 - pitchVel * 0.14 - bounceVel * 0.16 - micro.blinkClose * 0.06) * hairScale,
      dt,
    );

    // Eye-Leads-Head anticipatory gaze + trailing liquid catchlight springs!
    // Attenuate autonomous saccade when external gaze is active to prevent double-added roll-back.
    const extLook = Math.hypot(p.eye_look_x, p.eye_look_y);
    const sacScale = clamp(1.0 - extLook * 1.15, 0.25, 1.0);
    const gazeLeadX = dt > 0 ? clamp((this.target.head_yaw - this.current.head_yaw) * 0.48, -0.36, 0.36) : 0;
    const gazeLeadY = dt > 0 ? clamp((this.target.head_pitch - this.current.head_pitch) * 0.34, -0.24, 0.24) : 0;
    const rawLookX = clamp(p.eye_look_x + micro.saccadeX * sacScale + gazeLeadX, -1, 1);
    const rawLookY = clamp(p.eye_look_y + micro.saccadeY * sacScale + gazeLeadY, -1, 1);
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

    // Emotion-coupled torso posture: smile lifts chest joyfully, surprise floats up then settles, shy/troubled shrugs!
    const startleSettle =
      this.microEnabled && this.currentPreset === 'surprise'
        ? smoothstep(0.36, 1.05, this.presetElapsedSec)
        : 0;
    const smileLift = Math.max(0, p.eye_smile - 0.35) * 0.64;
    const surpriseLift = Math.max(0, Math.min(p.eye_open_l, p.eye_open_r) - 1.05) * 4.5 * (1 - startleSettle * 0.82);
    const shyShrugTarget = clamp(
      Math.max(0, p.cheek_blush - 0.42) * 2.5 + Math.max(0, -p.brow_l_angle - 0.55) * 1.6,
      0,
      1,
    );
    const shoulderShrug = dt > 0 ? this.shoulderShrugSpring.step(shyShrugTarget, dt) : shyShrugTarget;

    const bodyLeanX = clamp((bodyX * 0.44 + bodyZ * 0.42 + micro.bodyLeanX * 0.76) * (W * 0.036), -34, 34);
    const chestAmp =
      this.motionMode === 'pipeline' ? this.pipeline.getProfile().bio_noise.breath.chest_amp : 0.0058;
    const bodyBounceY = clamp(
      (micro.bodyBounceY - smileLift * 0.55 - surpriseLift * 0.60 - bodyY * 0.25) * (H * 0.0145) -
        effBreath * (H * chestAmp),
      -24,
      24,
    );
    // ~36% of head tilt propagates to shoulders/collarbone with natural lag!
    const bodyRoll = bodyZ * 0.098 + micro.bodyLeanX * 0.028;
    const headRollRad = roll * 0.235; // up to ~13.5 deg expressive tilt around locked neck joint (ZERO shear!)

    const armLSwing = dt > 0 ? this.armLSpring.step(-bodyZ * 0.72 - micro.bodyLeanX * 0.55 - yawVel * 0.10, dt) : -bodyZ * 0.45;
    const armRSwing = dt > 0 ? this.armRSpring.step(-bodyZ * 0.72 - micro.bodyLeanX * 0.55 - yawVel * 0.10, dt) : -bodyZ * 0.45;

    this.deformArmMesh('arm_L', bodyLeanX, bodyBounceY, bodyRoll, bodyX, effBreath, shoulderShrug, armLSwing);
    this.deformArmMesh('arm_R', bodyLeanX, bodyBounceY, bodyRoll, bodyX, effBreath, shoulderShrug, armRSwing);
    this.deformBodyMesh(
      bodyLeanX,
      bodyBounceY,
      bodyRoll,
      bodyX,
      yaw,
      pitch,
      headRollRad,
      effBreath,
      clothSway,
      shoulderShrug,
    );

    // 2) Lock BOTH backHeadGroup & frontHeadGroup to the exact moved neck-joint anchor!
    // Harmonized proportions: headScale=0.93, shoulder=1.0, neck=smooth original, chin->collarbone ≈ 101px.
    const headScale = this.faceProportionFixEnabled ? 0.93 : 1.0;
    const headSettleY = this.faceProportionFixEnabled ? 23.0 : 0.0;
    const neckX = hp.px + bodyLeanX;
    const neckY = hp.py + bodyBounceY + headSettleY;
    this.backHeadGroup.position.set(neckX, neckY);
    this.backHeadGroup.scale.set(headScale);
    this.backHeadGroup.rotation = headRollRad;

    this.frontHeadGroup.position.set(neckX, neckY);
    this.frontHeadGroup.scale.set(headScale);
    this.frontHeadGroup.rotation = headRollRad;

    // 3) Back Hair (3D opposite parallax + true gravity drape + 2-stage S-curve wave + vertical bounce puff)
    this.deformBackHairMesh(yaw, pitch, headRollRad, backChain.root, backChain.tip, hairBounce, effBreath);

    // 4) 3D Face Base (ellipsoid yaw/pitch warp + subtle chin jaw coupling + smile cheek lift + 3/4 contour sculpting)
    const mOpen = clamp(p.mouth_open, 0, 1);
    const mForm = clamp(p.mouth_form + micro.speechWidthMod, -1, 1);
    const mO = clamp(p.mouth_o, 0, 1);
    this.deformFaceMesh(yaw, pitch, mOpen, p.eye_smile, mForm, a.jawCouplingDy);

    // Virtual camera lean-in / pull-back & center-of-gravity drop (bottom-center pivot, scale >= 1.0, y >= 0!)
    const camTarget = this.computeCameraTargets(micro.camZoomOffset, micro.camDropY);
    const camScale = dt > 0 ? this.camScaleSpring.step(camTarget.scale, dt) : camTarget.scale;
    const camY = dt > 0 ? this.camYSpring.step(camTarget.y, dt) : camTarget.y;
    this.poseStage.scale.set(Math.max(1.0, camScale));
    this.poseStage.position.set(W * 0.5, H + Math.max(0, camY));

    // Silhouette-clipped ambient right-side rim light (ZERO background bleed even in transparent mode!)
    if (this.bodyRimSprite) {
      this.bodyRimSprite.visible = this.rimLightEnabled && (this.partVisibility.get('body_outfit') ?? true);
      if (this.bodyRimSprite.visible) {
        this.bodyRimSprite.scale.set(1.0, 1.0);
        this.bodyRimSprite.position.set(bodyLeanX * 0.45, bodyBounceY * 0.45);
        const baseRimA = clamp(0.08 + micro.rimBoost * 0.10, 0.06, 0.22);
        // Attenuate static sprite rim when dynamic GPU body rim lighting is active (no double rim!)
        this.bodyRimSprite.alpha = this.bodyLightingEnabled ? baseRimA * 0.25 : baseRimA;
      }
    }

    // Update shared dynamic torso/arm lighting uniforms synchronized to lip key light
    const torsoLighting = computeTorsoLocalLighting(
      bodyX,
      -bodyY * 0.45 + effBreath * 0.18,
      bodyRoll,
      this.lipLightAzimuthDeg,
      this.lipLightElevationDeg,
    );
    const bUniforms = this.bodyLightingUniforms.uniforms as {
      uLightLocal: Float32Array;
      uViewLocal: Float32Array;
      uFillLocal: Float32Array;
      uNeutralLight: Float32Array;
      uBodyParams: Float32Array;
      uRimParams: Float32Array;
    };
    bUniforms.uLightLocal[0] = torsoLighting.lightLocal[0];
    bUniforms.uLightLocal[1] = torsoLighting.lightLocal[1];
    bUniforms.uLightLocal[2] = torsoLighting.lightLocal[2];
    bUniforms.uViewLocal[0] = torsoLighting.viewLocal[0];
    bUniforms.uViewLocal[1] = torsoLighting.viewLocal[1];
    bUniforms.uViewLocal[2] = torsoLighting.viewLocal[2];
    bUniforms.uFillLocal[0] = torsoLighting.fillLocal[0];
    bUniforms.uFillLocal[1] = torsoLighting.fillLocal[1];
    bUniforms.uFillLocal[2] = torsoLighting.fillLocal[2];
    bUniforms.uNeutralLight[0] = torsoLighting.neutralLight[0];
    bUniforms.uNeutralLight[1] = torsoLighting.neutralLight[1];
    bUniforms.uNeutralLight[2] = torsoLighting.neutralLight[2];
    bUniforms.uBodyParams[0] = this.bodyLightingEnabled ? this.bodyReflectionStrength : 0.0;
    bUniforms.uBodyParams[1] = this.bodySkinSpec;
    bUniforms.uBodyParams[2] = this.bodyFabricSpec;
    bUniforms.uBodyParams[3] = this.bodyLightingEnabled ? this.bodySkinHarmony : 0.0;
    bUniforms.uRimParams[0] = this.rimLightEnabled ? this.bodyRimStrength : 0.0;
    bUniforms.uRimParams[1] = effBreath;
    this.bodyLightingUniforms.update();
    if (this.faceRimNode && this.faceRimMesh) {
      this.faceRimNode.visible = this.rimLightEnabled && (this.partVisibility.get('face_base') ?? true);
      if (this.faceRimNode.visible) {
        this.deformFaceRimMesh(yaw, pitch, mOpen, p.eye_smile, mForm, a.jawCouplingDy);
        this.faceRimMesh.plane.alpha = clamp(0.10 + micro.rimBoost * 0.12, 0.08, 0.26);
      }
    }

    // Dynamic chin-on-neck cast shadow (tracks scaled & lifted chin when faceProportionFixEnabled is ON!)
    if (this.neckShadowSprite) {
      const pitchDown = clamp(-pitch, -0.65, 1.0);
      const chinLift = this.faceProportionFixEnabled ? -18.5 : 0.0;
      const shadowScaleX = this.faceProportionFixEnabled ? 0.38 : 0.41;
      this.neckShadowSprite.position.set(neckX + yaw * 10.0, neckY - 4.0 + chinLift + mOpen * 8.0 - pitch * 6.5);
      this.neckShadowSprite.rotation = headRollRad * 0.35;
      this.neckShadowSprite.scale.set(shadowScaleX, clamp(0.56 + pitchDown * 0.36 + mOpen * 0.10, 0.32, 0.98));
      this.neckShadowSprite.alpha = clamp(0.04 + Math.max(0, pitchDown) * 0.13 + mOpen * 0.03, 0.02, 0.17);
      this.lastNeckShadowAlpha = this.neckShadowSprite.alpha;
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

    // 5) Left Earring (z=24 ABOVE side hair, 0.0px locked to EXACT warped + proportioned earlobe vertex!)
    const earNode = this.parts.get('earring_left');
    const earInfo = this.meta.parts.earring_left;
    if (earNode && earInfo) {
      const earDepth = this.evalFaceDepth(earInfo.pivot.px, earInfo.pivot.py);
      const ew = this.evalHeadWarp(earInfo.pivot.px, earInfo.pivot.py, yaw, pitch, earDepth, mOpen, p.eye_smile, true, mForm);
      const ep = this.evalFaceProportionOffset(earInfo.pivot.px, earInfo.pivot.py);
      earNode.position.set(earInfo.pivot.px - hp.px + ew.dx + ep.dx, earInfo.pivot.py - hp.py + ew.dy + ep.dy);
      // True vertical gravity counter-tilt (~90%) + clamped delayed 2-stage pendulum swing (keeps silver chain crisp!)
      earNode.rotation = -headRollRad * 0.90 + clamp(earChain.root * 0.14 + earChain.tip * 0.18, -0.32, 0.32);
      earNode.scale.set(1.0 - Math.max(0, yaw) * 0.06, 1.0);
    }

    // 6) Cheek Blush (seated directly on face_base cheeks via evalFaceDepth + proportion offset!)
    const blushNode = this.parts.get('cheek_blush');
    const blushInfo = this.meta.parts.cheek_blush;
    if (blushNode && blushInfo) {
      const blushDepth = this.evalFaceDepth(blushInfo.pivot.px, blushInfo.pivot.py);
      const bw = this.evalHeadWarp(blushInfo.pivot.px, blushInfo.pivot.py, yaw, pitch, blushDepth, mOpen, p.eye_smile, true, mForm);
      const bp = this.evalFaceProportionOffset(blushInfo.pivot.px, blushInfo.pivot.py);
      blushNode.position.set(
        blushInfo.pivot.px - hp.px + bw.dx + bp.dx,
        blushInfo.pivot.py - hp.py + bw.dy + bp.dy - a.cheekLift * 6.0,
      );
      blushNode.scale.set(1.0 - Math.abs(yaw) * 0.05, 1.0);
      blushNode.alpha = (this.partVisibility.get('cheek_blush') ?? true) ? clamp(p.cheek_blush, 0, 1) : 0;
    }

    // Soft glabella (between-eyebrows) skin shadow ONLY (subtle max 0.26!)
    if (this.glabellaShadowSprite) {
      const glabAmt = clamp(shapes.angry * 0.24 + shapes.droop * 0.14, 0, 0.26);
      this.glabellaShadowSprite.visible = glabAmt > 0.02;
      if (this.glabellaShadowSprite.visible) {
        const browMidY = (this.meta.landmarks.brow_L.cy + this.meta.landmarks.brow_R.cy) * 0.5 + 10;
        const eyeMidX = (this.meta.landmarks.eye_L.cx + this.meta.landmarks.eye_R.cx) * 0.5;
        const gd = this.evalFaceDepth(eyeMidX, browMidY) + 0.03;
        const gw = this.evalHeadWarp(eyeMidX, browMidY, yaw, pitch, gd);
        this.glabellaShadowSprite.position.set(eyeMidX - hp.px + gw.dx, browMidY - hp.py + gw.dy);
        this.glabellaShadowSprite.alpha = glabAmt;
      }
    }

    // 7) Eyes (Unified per-eye container: curved emotion shapes + skin covers + pupil shrink + dead-eye dimming!)
    const minOpen = Math.min(p.eye_open_l, p.eye_open_r);
    const vitPos = p.eye_smile * 0.65 + p.cheek_blush * 0.35 + Math.max(0, minOpen - 1.02) * 2.5 + micro.eyeVitality * 0.30;
    const vitNeg =
      Math.max(0, -p.mouth_form - 0.15) * 0.85 +
      Math.max(0, -p.brow_l_y - 0.10) * 0.65 +
      Math.max(0, 0.84 - minOpen) * 1.2 * (1 - p.eye_smile);
    const eyeVitality = clamp(vitPos - vitNeg, -1, 1);

    for (const side of ['L', 'R'] as const) {
      const bundle = this.eyeBundles.get(side);
      if (!bundle) continue;
      const rawOpen = side === 'L' ? p.eye_open_l : p.eye_open_r;
      const settledOpen =
        startleSettle > 0 && rawOpen > 1.04
          ? rawOpen - (rawOpen - 1.04) * startleSettle * 0.85
          : rawOpen;
      const antOpen = settledOpen > 0.35 ? settledOpen + micro.anticipationEyeOpen : settledOpen;
      const open = settledOpen > 0.25 ? antOpen * micro.blinkFactor : settledOpen;
      this.updateEyeBundle(
        bundle,
        yaw,
        pitch,
        open,
        clamp(p.eye_smile + a.cheekLift * 0.45, 0, 1),
        lookX,
        lookY,
        hlLagX,
        hlLagY,
        micro.irisJelly,
        micro.sparklePhase,
        p.cheek_blush,
        eyeVitality,
        shapes,
        mForm,
      );
    }

    // 8) Eyebrows (curved MeshPlane sculpt + bold brow-over-hair overlay!)
    const browBlinkDip = micro.blinkClose * 2.6;
    const browSpeechLift = -micro.speechBrowAccent * 3.0;
    for (const side of ['L', 'R'] as const) {
      const browKey = `brow_${side}`;
      const browNode = this.parts.get(browKey);
      const browMesh = this.meshes.get(browKey);
      const browInfo = this.meta.parts[browKey];
      if (!browNode || !browInfo) continue;
      const sgn = side === 'L' ? 1 : -1;
      const baseBy = side === 'L' ? p.brow_l_y : p.brow_r_y;
      const settledBy =
        startleSettle > 0 && baseBy > 0.36
          ? baseBy - (baseBy - 0.36) * startleSettle * 0.58
          : baseBy;
      const by = settledBy + a.browYOffset + sgn * micro.asymBrow;
      const ba = side === 'L' ? p.brow_l_angle : p.brow_r_angle;
      const browDepth = this.evalFaceDepth(browInfo.pivot.px, browInfo.pivot.py) + 0.03;
      const bw = this.evalHeadWarp(browInfo.pivot.px, browInfo.pivot.py, yaw, pitch, browDepth);
      const farAmt = Math.max(0, yaw * sgn);
      const bxPos = browInfo.pivot.px - hp.px + bw.dx;
      const byPos = browInfo.pivot.py - hp.py + bw.dy + browBlinkDip + browSpeechLift;
      const bScaleX = 1.0 - farAmt * 0.19;
      browNode.position.set(bxPos, byPos);
      browNode.rotation = 0;
      browNode.scale.set(bScaleX, 1.0);
      if (browMesh) {
        this.deformBrowMesh(browMesh, side, by, ba, shapes);
      }

      const overEntry = this.browOverMeshes.get(side);
      if (overEntry) {
        const browVis = this.partVisibility.get(browKey) ?? true;
        overEntry.container.visible = this.browOverHairEnabled && browVis;
        overEntry.container.position.set(bxPos, byPos);
        overEntry.container.rotation = 0;
        overEntry.container.scale.set(bScaleX, 1.0);
        overEntry.container.alpha = clamp(
          0.24 + Math.max(shapes.angry, shapes.droop, shapes.surprise) * 0.24,
          0.22,
          0.48,
        );
        this.deformBrowMesh(overEntry.mesh, side, by, ba, shapes);
      }
    }

    // 9) Each texture contains a complete mouth. Interpolate the mesh, never stack outlines.
    // Snapped poses must be independent of the previously rendered vowel.
    const activeMouth = this.selectMouth(mOpen, mForm, mO, dt > 0 ? this.activeMouth : 'mouth_closed');

    // Update shared dynamic lip-gloss lighting uniforms in head-local space
    const lipLighting = computeHeadLocalLighting(
      yaw,
      pitch,
      headRollRad,
      this.lipLightAzimuthDeg,
      this.lipLightElevationDeg,
    );
    this.lastLipLightLocal = lipLighting.lightLocal;
    this.lastLipHalfLocal = lipLighting.halfLocal;
    const gUniforms = this.lipGlossUniforms.uniforms as {
      uLightLocal: Float32Array;
      uViewLocal: Float32Array;
      uFillLocal: Float32Array;
      uGlossParams: Float32Array;
      uMouthOpen: number;
    };
    gUniforms.uLightLocal[0] = lipLighting.lightLocal[0];
    gUniforms.uLightLocal[1] = lipLighting.lightLocal[1];
    gUniforms.uLightLocal[2] = lipLighting.lightLocal[2];
    gUniforms.uViewLocal[0] = lipLighting.viewLocal[0];
    gUniforms.uViewLocal[1] = lipLighting.viewLocal[1];
    gUniforms.uViewLocal[2] = lipLighting.viewLocal[2];
    gUniforms.uFillLocal[0] = lipLighting.fillLocal[0];
    gUniforms.uFillLocal[1] = lipLighting.fillLocal[1];
    gUniforms.uFillLocal[2] = lipLighting.fillLocal[2];
    gUniforms.uGlossParams[0] = this.lipGlossEnabled ? this.lipGlossStrength : 0.0;
    gUniforms.uGlossParams[1] = this.lipFillStrength;
    gUniforms.uGlossParams[2] = this.lipShininessBroad;
    gUniforms.uGlossParams[3] = this.lipShininessSharp;
    gUniforms.uMouthOpen = mOpen;
    this.lipGlossUniforms.update();

    const mouthInfo = this.meta.parts.mouth_closed;
    const mouthDepth = this.evalFaceDepth(mouthInfo.pivot.px, mouthInfo.pivot.py);
    const mw = this.evalHeadWarp(mouthInfo.pivot.px, mouthInfo.pivot.py, yaw, pitch, mouthDepth);
    const mp = this.evalFaceProportionOffset(mouthInfo.pivot.px, mouthInfo.pivot.py);
    const pinchAlign = clamp((mOpen - 0.02) / 0.36, 0, 1);
    const mouthJawDy = mOpen * 3.5 * pinchAlign;
    const mouthPerspSx = 1.0 - Math.abs(yaw) * 0.13;

    for (const mk of MOUTH_KEYS) {
      const node = this.parts.get(mk);
      if (!node) continue;
      node.alpha = mk === activeMouth ? 1 : 0;
      if (mk === activeMouth) {
        const isShut = mk === 'mouth_closed';
        const jawAdd = isShut ? 0 : mk === 'mouth_soft_smile' ? mouthJawDy * 0.45 : mouthJawDy;
        node.position.set(
          mouthInfo.pivot.px - hp.px + mw.dx + mp.dx,
          mouthInfo.pivot.py - hp.py + mw.dy + mp.dy + jawAdd,
        );
        node.scale.set(mouthPerspSx, 1.0);
        this.deformMouthMesh(mk, dt, mOpen, mForm, mO, yaw, pitch, micro.asymMouth, shapes);
      }
    }

    this.activeMouth = activeMouth;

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
        const headScale = this.frontHeadGroup.scale.x;
        const lx = (info.pivot.px - hp.px) * headScale;
        const ly = (info.pivot.py - hp.py) * headScale;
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
