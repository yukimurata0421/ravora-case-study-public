import { Assets, Container, Graphics, MeshPlane, Rectangle, Sprite, Texture, TextureSource, type UniformGroup } from 'pixi.js';
import {
  computeTorsoLocalLighting,
  createBodyLightingShader,
  createSharedBodyLightingUniforms,
  evaluateLightingNaturalness,
  type LightingAuditResult,
} from './bodyLighting';
import { createFaceLightingShader, createSharedFaceLightingUniforms } from './faceLighting';
import { FrontActingController } from './frontActing';
import {
  computeChatReadIrisCorrection,
  computeHairDriveTargets,
  evalChatReadLowerInnerDrop,
  limitChatReadGaze,
  SIDE_HAIR_L_SPRING,
  SIDE_HAIR_R_SPRING,
} from './frontMotion';
import { createHairLightingShader, createSharedHairLightingUniforms } from './hairLighting';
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
import { MicroMotionController, SpringChain2, SpringChain3, SpringDamper } from './physics';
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
  causticNode: Container | null;
  lidShadowSprite: Sprite;
  hlNode: Container | null;
  hlGlowNode: Sprite | null;
  lidNode: Container;
  smileEyeNode: Container | null;
  maskG: Graphics;
  maskBasePts: number[] | null;
  maskWasChatDeformed: boolean;
  smileArcG: Graphics;
  closedArcG: Graphics;
  blinkArcG: Graphics;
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
  private static readonly JAW_DROP_MAX_PX = 8.1;
  private static readonly JAW_DROP_EXPONENT = 1.05;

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
  private readonly hairSideLChain = new SpringChain2(
    SIDE_HAIR_L_SPRING.rootOmega,
    SIDE_HAIR_L_SPRING.rootDamping,
    SIDE_HAIR_L_SPRING.tipOmega,
    SIDE_HAIR_L_SPRING.tipDamping,
    SIDE_HAIR_L_SPRING.maxAbs,
  );
  private readonly hairSideRChain = new SpringChain2(
    SIDE_HAIR_R_SPRING.rootOmega,
    SIDE_HAIR_R_SPRING.rootDamping,
    SIDE_HAIR_R_SPRING.tipOmega,
    SIDE_HAIR_R_SPRING.tipDamping,
    SIDE_HAIR_R_SPRING.maxAbs,
  );
  // 3 independent staggered spring chains for Left / Center / Right front bangs (zero extra textures or seams!)
  private readonly hairFrontLChain = new SpringChain2(7.2, 0.64, 5.4, 0.58, 1.3);
  private readonly hairFrontCChain = new SpringChain2(8.4, 0.66, 6.4, 0.60, 1.3);
  private readonly hairFrontRChain = new SpringChain2(9.5, 0.68, 7.2, 0.62, 1.3);
  private readonly earringChain = new SpringChain3(8.6, 0.52, 6.6, 0.46, 5.2, 0.42, 1.45);
  private earringJoints: { j1: Container; j2: Container; j3: Container } | null = null;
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

  // Delayed torso posture & breathing lag springs
  private readonly shoulderShrugSpring = new SpringDamper(6.5, 0.68, 1.0);
  // Independent delayed upper-arm pendulum springs (~120-140ms lag behind breathing!)
  private readonly armLSpring = new SpringDamper(4.6, 0.64, 1.2);
  private readonly armRSpring = new SpringDamper(4.4, 0.64, 1.2);
  private readonly breathLagSpring = new SpringDamper(4.2, 0.76, 1.2);

  // Dynamic realtime cast-shadow layers (built ONCE at init — zero per-frame Graphics.clear()!)
  private hairFrontShadowMesh: DeformableMesh | null = null;
  private hairFrontShadowNode: Container | null = null;
  private readonly hairSideShadowMeshes = new Map<'hair_side_L' | 'hair_side_R', { container: Container; mesh: DeformableMesh }>();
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
  private activeMouth: MouthKey = 'mouth_closed';
  // Only the positions of the lip landmarks are blended. Exactly one texture is drawn.
  private readonly contourWeights: Record<OpenMouthKey, number> = {
    mouth_talk_a: 0, mouth_soft_smile: 0, mouth_open_smile: 0, mouth_open_o: 0,
  };

  private micro = new MicroMotionController();
  private readonly frontActing = new FrontActingController();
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
  private cameraMotionEnabled = false;
  private faceProportionFixEnabled = true;
  private lipGlossEnabled = true;
  private lipLightAzimuthDeg = -48.0;
  private lipLightElevationDeg = 26.0;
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
  private bodySkinGloss = 1.0;
  private bodySkinSpec = 0.15;
  private bodyFabricSpec = 0.15;
  private bodyRimStrength = 0.18;
  private bodySkinHarmony = 0.85;
  private readonly bodyLightingUniforms: UniformGroup = createSharedBodyLightingUniforms();
  private bodyShaderActiveCount = 0;
  private hairLightingEnabled = false;
  private hairReflectionStrength = 1.0;
  private readonly hairLightingUniforms: UniformGroup = createSharedHairLightingUniforms();
  private hairShaderActiveCount = 0;
  private faceLightingEnabled = true;
  private faceSculptStrength = 0.85;
  private readonly faceLightingUniforms: UniformGroup = createSharedFaceLightingUniforms();
  private faceShaderActive = false;
  private lastNeckShadowAlpha = 0.08;
  private gazeMode: GazeMode = 'auto';
  private currentPreset: EmotionPresetName = 'neutral';
  private presetElapsedSec = 0;
  private surpriseSettleBlinkDone = false;
  private showDebugOverlay = false;

  private prevBounce = 0;
  private prevBreath = 0;
  private chatReadBlend = 0;
  private previewRollRad = 0;
  // Root-position-following inertia springs for manual preview head roll
  // Ordered by length & mass: hair_side_L (shortest) < hair_side_R < hair_back (longest/heaviest)
  private readonly previewSideLMidX = new SpringDamper(15.0, 0.66, 120);
  private readonly previewSideLTipX = new SpringDamper(9.5, 0.58, 120);
  private readonly previewSideLTipY = new SpringDamper(10.5, 0.62, 120);
  private readonly previewSideRMidX = new SpringDamper(13.0, 0.66, 120);
  private readonly previewSideRTipX = new SpringDamper(7.8, 0.57, 120);
  private readonly previewSideRTipY = new SpringDamper(9.0, 0.62, 120);
  private readonly previewBackMidX = new SpringDamper(10.8, 0.68, 120);
  private readonly previewBackTipX = new SpringDamper(6.4, 0.58, 120);
  private readonly previewBackTipY = new SpringDamper(7.6, 0.64, 120);

  // Measured face surface parameters from parts_meta.json (ZERO hardcoded pixel coordinates!)
  private faceCx = 0;
  private faceCy = 0;
  private faceHalfW = 190;
  private faceHalfH = 240;

  private constructor(meta: PartsMeta, profile: MotionProfile = DEFAULT_MOTION_PROFILE) {
    this.meta = meta;
    this.pipeline = new MotionPipeline(profile);
    this.frontActing.reset(profile.seed);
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

    const eyeCausticTextures = new Map<'L' | 'R', Texture>();
    await Promise.all(
      (['L', 'R'] as const).map(async (side) => {
        try {
          const cTex = await Assets.load<Texture>(`/assets/eye_hires/eye_caustic_${side}.png`);
          eyeCausticTextures.set(side, cTex);
        } catch (err) {
          console.warn(`[RayAvatarRig] Failed to load eye_hires/eye_caustic_${side}.png:`, err);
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
      plane.alpha = 0.36;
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
      // Preserve true midnight-blue -> ice-blue -> pale-aqua iris color without warm yellow tint
      const irisSprite = irisNode.children[0] as Sprite | undefined;
      if (irisSprite) irisSprite.tint = 0xffffff;

      // 0) Dynamic lower-iris pale-aqua transmitted caustic layer (shimmers 1-2px with head tilt & blink!)
      const causticTex = eyeCausticTextures.get(side);
      let causticNode: Container | null = null;
      if (causticTex) {
        const cSpr = new Sprite(causticTex);
        cSpr.position.set(-sclInfo.centroid.cx, -lowerRimY);
        cSpr.blendMode = 'screen';
        causticNode = new Container();
        causticNode.addChild(cSpr);
        causticNode.position.set(0, 0);
      }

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
      let maskBasePts: number[] | null = null;
      if (rawContour.length >= 6) {
        maskBasePts = rawContour.flatMap(([px, py]) => [px - sclInfo.centroid.cx, py - lowerRimY]);
        maskG.poly(maskBasePts, true).fill(0xffffff);
      } else {
        maskG
          .ellipse(0, sclInfo.centroid.cy - lowerRimY, sclInfo.bbox.w * 0.49, sclInfo.bbox.h * 0.49)
          .fill(0xffffff);
      }

      const clipGroup = new Container();
      clipGroup.addChild(irisNode);
      if (causticNode) clipGroup.addChild(causticNode);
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

      const blinkArcG = this.buildNaturalBlinkArc(side, arcW);
      blinkArcG.position.set(0, -9.5);
      blinkArcG.alpha = 0;

      group.addChild(scleraNode);
      group.addChild(clipGroup);
      group.addChild(maskG);
      group.addChild(lidNode);
      if (smileEyeNode) group.addChild(smileEyeNode);
      group.addChild(smileArcG);
      group.addChild(closedArcG);
      group.addChild(blinkArcG);

      this.eyeBundles.set(side, {
        side,
        group,
        scleraNode,
        irisNode,
        causticNode,
        lidShadowSprite,
        hlNode,
        hlGlowNode,
        lidNode,
        smileEyeNode,
        maskG,
        maskBasePts,
        maskWasChatDeformed: false,
        smileArcG,
        closedArcG,
        blinkArcG,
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

      // Mount dynamic side-hair cast shadow (over cheeks/neck/collarbone/shoulder/chest/dress, strictly below side hair!)
      if (key === 'hair_side_L' || key === 'hair_side_R') {
        const shTex = this.buildSideHairShadowTexture(
          tex,
          textures.get('body_outfit'),
          textures.get('face_base'),
          textures.get('arm_L'),
          textures.get('arm_R'),
        );
        if (shTex) {
          const spec = meshSpecs[key];
          const pad = 12;
          const fx = Math.max(0, Math.floor(info.bbox.x - pad));
          const fy = Math.max(0, Math.floor(info.bbox.y - pad));
          const fw = Math.min(this.meta.canvas.width - fx, Math.ceil(info.bbox.w + pad * 2));
          const fh = Math.min(this.meta.canvas.height - fy, Math.ceil(info.bbox.h + pad * 2));
          const subTex = new Texture({ source: shTex.source, frame: new Rectangle(fx, fy, fw, fh) });
          const shContainer = new Container();
          shContainer.position.set(info.pivot.px - hp.px, info.pivot.py - hp.py);
          const shPlane = new MeshPlane({
            texture: subTex,
            verticesX: spec ? spec[0] : 8,
            verticesY: spec ? spec[1] : 18,
          });
          shPlane.position.set(fx - info.pivot.px, fy - info.pivot.py);
          shPlane.blendMode = 'multiply';
          shPlane.alpha = 0.48;
          shContainer.addChild(shPlane);
          this.frontHeadGroup.addChild(shContainer);
          const posAttr = shPlane.geometry.getAttribute('aPosition');
          this.hairSideShadowMeshes.set(key, {
            container: shContainer,
            mesh: {
              plane: shPlane,
              basePositions: new Float32Array(posAttr.buffer.data),
              frameX: fx,
              frameY: fy,
              frameW: fw,
              frameH: fh,
              info,
            },
          });
        }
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

    // Load opaque anisotropic Kajiya-Kay hair lightmaps and attach dynamic hair lighting shader to all 4 hair meshes
    await Promise.all(
      (['hair_front', 'hair_side_L', 'hair_side_R', 'hair_back'] as const).map(async (partKey) => {
        const baseTex = textures.get(partKey);
        const dm = this.meshes.get(partKey);
        if (!baseTex || !dm) return;
        try {
          const hmTex = await Assets.load<Texture>(`/assets/hair_hires/${partKey}_hairmap.png`);
          const uvRect: [number, number, number, number] = [
            dm.frameX / W,
            dm.frameY / H,
            dm.frameW / W,
            dm.frameH / H,
          ];
          dm.plane.shader = createHairLightingShader(baseTex, hmTex, this.hairLightingUniforms, uvRect);
          this.hairShaderActiveCount++;
        } catch (err) {
          console.warn(`[RayAvatarRig] Failed to attach hair lighting shader for ${partKey}:`, err);
        }
      }),
    );

    // Load anatomical 3D face normal+mask lightmap and attach realtime 3D face sculpting & SSS shader to face_base
    {
      const baseTex = textures.get('face_base');
      const dm = this.meshes.get('face_base');
      if (baseTex && dm) {
        try {
          const fmTex = await Assets.load<Texture>('/assets/face_hires/face_base_facemap.png');
          const uvRect: [number, number, number, number] = [
            dm.frameX / W,
            dm.frameY / H,
            dm.frameW / W,
            dm.frameH / H,
          ];
          dm.plane.shader = createFaceLightingShader(baseTex, fmTex, this.faceLightingUniforms, uvRect);
          this.faceShaderActive = true;
        } catch (err) {
          console.warn('[RayAvatarRig] Failed to attach 3D face lighting shader:', err);
        }
      }
    }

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

    // Upgrade earring_left into a 3-joint articulated FK chain (stud -> joint1 -> joint2 -> joint3)
    const earContainer = this.parts.get('earring_left');
    const earMetaInfo = this.meta.parts.earring_left;
    if (earContainer && earMetaInfo) {
      try {
        const jRes = await fetch('/assets/earring_hires/earring_joints.json');
        if (jRes.ok) {
          const jData = (await jRes.json()) as {
            joints: {
              stud_pivot: { x: number; y: number };
              joint1: { x: number; y: number };
              joint2: { x: number; y: number };
              joint3: { x: number; y: number };
            };
            parts: Record<string, { file: string; x: number; y: number; w: number; h: number }>;
          };
          const [tStud, t1, t2, t3] = await Promise.all([
            Assets.load<Texture>(`/${jData.parts.earring_stud.file}`),
            Assets.load<Texture>(`/${jData.parts.earring_link1.file}`),
            Assets.load<Texture>(`/${jData.parts.earring_link2.file}`),
            Assets.load<Texture>(`/${jData.parts.earring_link3.file}`),
          ]);
          const px = earMetaInfo.pivot.px;
          const py = earMetaInfo.pivot.py;
          const j1 = jData.joints.joint1;
          const j2 = jData.joints.joint2;
          const j3 = jData.joints.joint3;

          earContainer.removeChildren();

          const studSpr = new Sprite(tStud);
          studSpr.position.set(jData.parts.earring_stud.x - px, jData.parts.earring_stud.y - py);
          earContainer.addChild(studSpr);

          const c1 = new Container();
          c1.position.set(j1.x - px, j1.y - py);
          const spr1 = new Sprite(t1);
          spr1.position.set(jData.parts.earring_link1.x - j1.x, jData.parts.earring_link1.y - j1.y);
          c1.addChild(spr1);
          earContainer.addChild(c1);

          const c2 = new Container();
          c2.position.set(j2.x - j1.x, j2.y - j1.y);
          const spr2 = new Sprite(t2);
          spr2.position.set(jData.parts.earring_link2.x - j2.x, jData.parts.earring_link2.y - j2.y);
          c2.addChild(spr2);
          c1.addChild(c2);

          const c3 = new Container();
          c3.position.set(j3.x - j2.x, j3.y - j2.y);
          const spr3 = new Sprite(t3);
          spr3.position.set(jData.parts.earring_link3.x - j3.x, jData.parts.earring_link3.y - j3.y);
          c3.addChild(spr3);
          c2.addChild(c3);

          this.earringJoints = { j1: c1, j2: c2, j3: c3 };
        }
      } catch (err) {
        console.warn('[RayAvatarRig] Articulated 3-joint earring not loaded, falling back to rigid sprite:', err);
      }
    }

    this.debugOverlay.visible = false;
    this.poseStage.addChild(this.debugOverlay);
    this.applyRig(0, this.micro.step(0, false));
  }

  setMicroEnabled(enabled: boolean): void {
    if (this.microEnabled && !enabled) this.frontActing.snap();
    this.microEnabled = enabled;
  }

  setGazeMode(mode: GazeMode): void {
    this.gazeMode = mode;
  }

  getGazeMode(): GazeMode {
    return this.gazeMode;
  }

  getActiveGazeMode(): Exclude<GazeMode, 'auto'> {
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
    this.frontActing.reset(seed);
  }

  setMotionProfile(patch: Partial<MotionProfile>): void {
    const previousSeed = this.pipeline.getProfile().seed;
    this.pipeline.setProfile(patch);
    const profile = this.pipeline.getProfile();
    if (profile.seed !== previousSeed) this.frontActing.reset(profile.seed);
    if (patch.mode === 'legacy' || patch.mode === 'pipeline') {
      this.motionMode = patch.mode;
    }
    this.applyLipGlossProfile(profile);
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

  setBodySkinGloss(strength: number): void {
    if (Number.isFinite(strength)) this.bodySkinGloss = clamp(strength, 0, 2.0);
  }

  setHairLightingEnabled(enabled: boolean): void {
    this.hairLightingEnabled = enabled;
  }

  setHairReflectionStrength(strength: number): void {
    if (Number.isFinite(strength)) this.hairReflectionStrength = clamp(strength, 0, 1.8);
  }

  getHairShaderActiveCount(): number {
    return this.hairShaderActiveCount;
  }

  setFaceLightingEnabled(enabled: boolean): void {
    this.faceLightingEnabled = enabled;
  }

  setFaceSculptStrength(strength: number): void {
    if (Number.isFinite(strength)) this.faceSculptStrength = clamp(strength, 0, 1.5);
  }

  isFaceShaderActive(): boolean {
    return this.faceShaderActive;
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

  setPreviewGesture(rollDeg: number): void {
    const safeRollDeg =
      typeof rollDeg === 'number' && Number.isFinite(rollDeg) ? clamp(rollDeg, -9, 9) : 0;
    this.previewRollRad = (safeRollDeg * Math.PI) / 180;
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
    this.chatReadBlend = 0;
    this.previewRollRad = 0;
    this.pipeline.reset(s, NEUTRAL_PARAMS);
    // The legacy seed setter alone leaves the previous breath phase and blink timers running.
    this.micro = new MicroMotionController();
    this.micro.resetSeed(s);
    this.frontActing.reset(s);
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

  getCameraPose(): { scale: number; y: number } {
    return {
      scale: this.poseStage.scale.x,
      y: this.poseStage.position.y - this.meta.canvas.height,
    };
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
    const isSpeakingNow = this.explicitState === 'speaking';
    const valuesToApply = isSpeakingNow
      ? Object.fromEntries(
          Object.entries(spec.values).filter(([k]) => k !== 'mouth_open' && k !== 'mouth_o'),
        )
      : spec.values;
    this.setParams(valuesToApply, ms);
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
    const samePreset = preset === this.currentPreset;
    const samePresetFromChatRead =
      samePreset && (this.gazeMode === 'chat_read' || this.getActiveGazeMode() === 'chat_read');
    const samePresetWhileSpeaking = samePreset && this.explicitState === 'speaking';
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
    const isSpeakingNow = this.explicitState === 'speaking';
    (Object.keys(blended) as ParamKey[]).forEach((k) => {
      const d = Math.abs(blended[k] - this.target[k]);
      const skipGazeDiff = samePresetFromChatRead && (k === 'eye_look_x' || k === 'eye_look_y');
      const skipLipsyncDiff =
        samePresetWhileSpeaking && (k === 'mouth_open' || k === 'mouth_form' || k === 'mouth_o');
      if (!skipGazeDiff && !skipLipsyncDiff) {
        if (d > maxMag) maxMag = d;
      }
      // While actively speaking, preserve live lipsync mouth_open/mouth_o across mid-speech emotion switches!
      if (isSpeakingNow && (k === 'mouth_open' || k === 'mouth_o')) return;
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

  // Preserve the requested values for inspectors. Both motion paths must ignore
  // orientation before the head-turn detector can turn a discarded pose into a blink.
  private frontTargets(): AvatarParams {
    const p = this.target;
    if (p.head_yaw === 0 && p.head_pitch === 0 && p.head_roll === 0) return p;
    return { ...p, head_yaw: 0, head_pitch: 0, head_roll: 0 };
  }

  /** Instant snap (deterministic for headless verification snapshots). */
  snapToTargets(): void {
    const target = this.frontTargets();
    (Object.keys(target) as ParamKey[]).forEach((k) => {
      this.current[k] = target[k];
      const sp = this.paramSprings[k];
      if (sp) sp.reset(target[k]);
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
    this.shoulderShrugSpring.reset(0);
    this.armLSpring.reset(0);
    this.armRSpring.reset(0);
    this.breathLagSpring.reset(0);
    const snapChatRead = this.gazeMode === 'chat_read' || this.getActiveGazeMode() === 'chat_read' ? 1 : 0;
    this.chatReadBlend = snapChatRead;
    const snapLook = limitChatReadGaze(this.current.eye_look_x, this.current.eye_look_y, snapChatRead);
    this.irisSpringX.reset(snapLook.lookX);
    this.irisSpringY.reset(snapLook.lookY);
    this.highlightLagX.reset(snapLook.lookX);
    this.highlightLagY.reset(snapLook.lookY);
    this.prevBounce = 0;
    this.prevBreath = 0;
    this.resetPreviewHairSprings();
    this.presetElapsedSec = 0;
    this.surpriseSettleBlinkDone = false;
    this.pipeline.snap(target);
    this.micro.resetGaze();
    this.frontActing.snap();
    const shapeT = this.computeShapeTargets();
    this.angryShapeSpring.reset(shapeT.angry);
    this.jitoShapeSpring.reset(shapeT.jito);
    this.droopShapeSpring.reset(shapeT.droop);
    this.surpriseShapeSpring.reset(shapeT.surprise);
    this.smirkShapeSpring.reset(shapeT.smirk);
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
        (1 - startleSettle * 0.18),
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

    const target = this.frontTargets();
    if (this.motionMode === 'pipeline') {
      const frame = this.pipeline.step(
        h,
        {
          target,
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
      this.applyRig(h, frame.bio, frame.audioDelta, frame.state);
      if (this.showDebugOverlay) this.drawDebugOverlay();
      return;
    }

    // Keep legacy easing and gaze inputs with the same front-facing pose.
    (Object.keys(this.current) as ParamKey[]).forEach((k) => {
      const sp = this.paramSprings[k];
      if (sp) {
        this.current[k] = clampParam(k, sp.step(target[k], h));
      } else {
        const tau = Math.max(0.014, this.transitionMs[k] / 1000 / 3.0);
        const alpha = 1 - Math.exp(-h / tau);
        this.current[k] += (target[k] - this.current[k]) * alpha;
      }
    });

    const micro = this.micro.step(h, this.microEnabled, {
      mouthOpen: this.current.mouth_open,
      targetYaw: target.head_yaw,
      targetLookX: target.eye_look_x,
      targetLookY: target.eye_look_y,
      gazeMode: this.gazeMode,
      preset: this.currentPreset,
      cheekBlush: this.current.cheek_blush,
      eyeSmile: this.current.eye_smile,
      browY: (this.current.brow_l_y + this.current.brow_r_y) * 0.5,
      browAngle: (this.current.brow_l_angle + this.current.brow_r_angle) * 0.5,
      mouthForm: this.current.mouth_form,
      eyeOpen: Math.min(this.current.eye_open_l, this.current.eye_open_r),
    });
    const legacyState: AvatarState =
      this.explicitState ??
      (this.isSpeechMouthActive() ? 'speaking' : this.gazeMode === 'think' ? 'thinking' : this.gazeMode === 'listen' ? 'listening' : 'idle');
    this.applyRig(h, micro, undefined, legacyState);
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
    sctx.fillStyle = '#4a2c3d';
    sctx.fillRect(0, 0, W, H);
    sctx.globalCompositeOperation = 'destination-in';
    sctx.drawImage(clipCanvas, 0, 0);

    return Texture.from(shCanvas);
  }

  /**
   * Build a soft warm plum-rose cast-shadow texture for side hair strands (hair_side_L / hair_side_R),
   * strictly clipped inside the combined face + settled body silhouette so ZERO shadow leaks onto the background!
   */
  private buildSideHairShadowTexture(
    hairSideTex?: Texture,
    bodyTex?: Texture,
    faceBaseTex?: Texture,
    armLTex?: Texture,
    armRTex?: Texture,
  ): Texture | null {
    const hairSrc = hairSideTex?.source?.resource as CanvasImageSource | undefined;
    const bodySrc = bodyTex?.source?.resource as CanvasImageSource | undefined;
    const faceSrc = faceBaseTex?.source?.resource as CanvasImageSource | undefined;
    const armLSrc = armLTex?.source?.resource as CanvasImageSource | undefined;
    const armRSrc = armRTex?.source?.resource as CanvasImageSource | undefined;
    if (!hairSrc || !bodySrc || !faceSrc || typeof document === 'undefined') return null;

    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;
    const hp = this.meta.head_pivot;
    // Map body_outfit + arms (poseStage space) into frontHeadGroup local space (headScale=0.93, headSettleY=37)
    const invScale = 1.0 / 0.93;
    const drawTorsoInHeadSpace = (ctx: CanvasRenderingContext2D, ox: number, oy: number) => {
      ctx.save();
      ctx.translate(hp.px + ox, hp.py + oy);
      ctx.scale(invScale, invScale);
      ctx.translate(-hp.px, -(hp.py + 37.0));
      ctx.drawImage(bodySrc, 0, 0, W, H);
      if (armLSrc) ctx.drawImage(armLSrc, 0, 0, W, H);
      if (armRSrc) ctx.drawImage(armRSrc, 0, 0, W, H);
      ctx.restore();
    };

    // 1) Combined silhouette of face_base + body_outfit + arms (eroded inward ~8px so light shift never spills!)
    const unionCanvas = document.createElement('canvas');
    unionCanvas.width = W;
    unionCanvas.height = H;
    const uctx = unionCanvas.getContext('2d');
    if (!uctx) return null;
    uctx.drawImage(faceSrc, 0, 0, W, H);
    drawTorsoInHeadSpace(uctx, 0, 0);

    const clipCanvas = document.createElement('canvas');
    clipCanvas.width = W;
    clipCanvas.height = H;
    const cctx = clipCanvas.getContext('2d');
    if (!cctx) return null;
    cctx.drawImage(unionCanvas, 0, 0, W, H);
    cctx.globalCompositeOperation = 'destination-in';
    for (const [ox, oy] of [
      [-8, 0],
      [8, 0],
      [0, -8],
      [0, 8],
      [-6, -6],
      [6, 6],
    ]) {
      cctx.drawImage(unionCanvas, ox, oy, W, H);
    }

    // 2) Softly blurred side hair shadow: warm plum on upper skin, deeper charcoal-plum on chest/sheer/dress!
    const shCanvas = document.createElement('canvas');
    shCanvas.width = W;
    shCanvas.height = H;
    const sctx = shCanvas.getContext('2d');
    if (!sctx) return null;
    sctx.filter = 'blur(5.0px)';
    sctx.drawImage(hairSrc, 0, 0, W, H);
    sctx.filter = 'none';
    sctx.globalCompositeOperation = 'source-in';
    const grad = sctx.createLinearGradient(0, 560, 0, 900);
    grad.addColorStop(0.0, '#462838');
    grad.addColorStop(0.55, '#351d2b');
    grad.addColorStop(1.0, '#100a12');
    sctx.fillStyle = grad;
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
    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;
      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      const prop = this.evalFaceProportionOffset(mx, my);
      const jawW = jawCouplingDy !== 0 ? this.evalJawWeight(mx, my) : 0;
      data[i] = bx + w.dx + prop.dx;
      data[i + 1] = by + w.dy + prop.dy + jawCouplingDy * jawW;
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
    // Crisp, sharp V-line lower face (gentle -11.5px lift + slender -1.8% lower-jaw taper, never puffy!)
    const dy = -11.5 * Math.pow(tLower, 1.18);
    const jawTaper = smoothstep(eyeMidY + 28, eyeMidY + 95, my) * smoothstep(chinY + 8, chinY - 14, my);
    const dx = -(mx - this.faceCx) * 0.018 * jawTaper;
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
   * Wide jaw + lower-cheek coupling weight so speech moves the lower cheeks cohesively with the jaw
   * instead of stretching only the chin tip. Shared by face_base, faceRimMesh, and earring_left.
   */
  private evalJawWeight(mx: number, my: number): number {
    const nx = clamp((mx - this.faceCx) / this.faceHalfW, -1.45, 1.45);
    const ny = clamp((my - this.faceCy) / this.faceHalfH, -1.45, 1.45);
    return smoothstep(0.36, 0.88, ny) * smoothstep(1.06, 0.42, Math.abs(nx));
  }

  /**
   * Compact jaw drop curve: smooth monotonic rise from small mouths, ~6px rendered at mouthOpen=0.8
   * (~7-8px at full open with 0.93 headScale), slightly damped on wide smiles.
   */
  private evalJawDropPx(mouthOpen: number, eyeSmile: number, mouthForm: number): number {
    const m = clamp(mouthOpen, 0, 1);
    if (m <= 1e-5) return 0;
    const smileDamp = 1 - 0.18 * clamp(eyeSmile * Math.max(0, mouthForm), 0, 1);
    return RayAvatarRig.JAW_DROP_MAX_PX * Math.pow(m, RayAvatarRig.JAW_DROP_EXPONENT) * smileDamp;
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
      // 1) Cohesive jaw + lower-cheek drop coupled to mouth_open (~6px rendered at 0.8, ~7-8px at 1.0)
      const jawDrop = this.evalJawDropPx(mouthOpen, eyeSmile, mouthForm);
      if (jawDrop > 0) {
        const jawW = this.evalJawWeight(mx, my);
        const taperW = smoothstep(0.48, 0.92, ny) * smoothstep(1.02, 0.36, Math.abs(nx));
        dy += jawDrop * jawW;
        dx += -nx * (jawDrop / RayAvatarRig.JAW_DROP_MAX_PX) * 2.4 * taperW;
      }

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
    breathLag = breath,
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
      const shoulderBreathDy = -breathLag * 3.8 * shoulderMask;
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
    breathLag = breath,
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
      breathLag * 3.8 * pinShoulderMask -
      shoulderShrug * 7.5 * pinTwistMask;

    // Gentle delayed arm pendulum rotation (~+-2.1 deg) + 3D perspective width twist on yaw!
    const swingAngle = clamp(bodyRoll * 0.55 + armSwing * 0.036 + sideSign * breathLag * 0.016, -0.055, 0.055);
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

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;
      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      const prop = this.evalFaceProportionOffset(mx, my);
      const jawW = jawCouplingDy !== 0 ? this.evalJawWeight(mx, my) : 0;
      data[i] = bx + w.dx + prop.dx;
      data[i + 1] = by + w.dy + prop.dy + jawCouplingDy * jawW;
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
    const azRad = (this.lipLightAzimuthDeg * Math.PI) / 180;
    const elRad = (this.lipLightElevationDeg * Math.PI) / 180;
    const lightOffX = -Math.sin(azRad) * 14.0 + yaw * 11.0 + Math.sin(headRollRad) * 9.0;
    const lightOffY = 5.0 + Math.sin(elRad) * 15.0 + pitch * 5.5;

    for (let i = 0; i < data.length; i += 2) {
      const bx = basePositions[i];
      const by = basePositions[i + 1];
      const mx = frameX + bx;
      const my = frameY + by;

      const localDepth = this.evalFaceDepth(mx, my);
      const w = this.evalHeadWarp(mx, my, yaw, pitch, localDepth, mouthOpen, eyeSmile, true, mouthForm);
      const t = clamp((my - topY) / spanY, 0, 1);
      const shadowTipW = smoothstep(browY - 120, browY + 95, my);

      const nx = clamp((mx - this.faceCx) / Math.max(80, this.faceHalfW), -1.2, 1.2);
      const swayTipW =
        smoothstep(browY - 110, browY + 75, my) *
        smoothstep(1.05, 0.25, Math.abs(nx));

      const wR = smoothstep(0.10, 0.65, nx);
      const wL = smoothstep(-0.10, -0.65, nx);
      const wC = Math.max(0, 1 - wL - wR);
      const rootMix = swayL.root * wL + swayC.root * wC + swayR.root * wR;
      const tipMix = swayL.tip * wL + swayC.tip * wC + swayR.tip * wR;

      const hairWave = (rootMix * 6.5 + (tipMix - rootMix) * 6.0 * Math.sin(t * Math.PI)) * swayTipW;
      const hairFloatY = Math.min(bounceVal * 4.6 * swayTipW, 2.2 * swayTipW);

      data[i] = bx + w.dx + lightOffX * shadowTipW + hairWave;
      data[i + 1] = by + w.dy + lightOffY * (0.45 + 0.55 * shadowTipW) + hairFloatY;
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
      const hairWave = (rootMix * 6.8 + (tipMix - rootMix) * 6.2 * Math.sin(t * Math.PI)) * tipW;
      const hairFloatY = Math.min(bounceVal * 4.6 * tipW, 2.2 * tipW);
      const prop = this.evalFaceProportionOffset(mx, my);

      data[i] = bx + w.dx + gravDx + hairWave + prop.dx * 0.85;
      data[i + 1] = by + w.dy + hairFloatY;
    }
    posAttr.buffer.update();
  }

  private computePreviewRootOffset(pinX: number, pinY: number, headScale: number): { dx: number; dy: number } {
    if (this.previewRollRad === 0) return { dx: 0, dy: 0 };
    const hp = this.meta.head_pivot;
    const lx = (pinX - hp.px) * headScale;
    const ly = (pinY - hp.py) * headScale;
    const cosR = Math.cos(this.previewRollRad);
    const sinR = Math.sin(this.previewRollRad);
    return {
      dx: lx * cosR - ly * sinR - lx,
      dy: lx * sinR + ly * cosR - ly,
    };
  }

  private getPreviewHairRoots(): {
    sideL: { x: number; y: number };
    sideR: { x: number; y: number };
    back: { x: number; y: number };
  } {
    const hp = this.meta.head_pivot;
    const sideLInfo = this.meta.parts.hair_side_L;
    const sideRInfo = this.meta.parts.hair_side_R;
    const backInfo = this.meta.parts.hair_back;
    return {
      sideL: sideLInfo ? { x: sideLInfo.pivot.px, y: sideLInfo.pivot.py } : { x: hp.px, y: hp.py },
      sideR: sideRInfo ? { x: sideRInfo.pivot.px, y: sideRInfo.pivot.py } : { x: hp.px, y: hp.py },
      back: backInfo
        ? { x: this.faceCx, y: backInfo.bbox.y + Math.max(1, backInfo.bbox.h) * 0.24 }
        : { x: this.faceCx, y: hp.py },
    };
  }

  private stepPreviewSpring(spring: SpringDamper, target: number, dt: number): number {
    if (dt <= 0) return target;
    if (dt <= 0.02) return spring.step(target, dt);
    const half = dt * 0.5;
    spring.step(target, half);
    return spring.step(target, half);
  }

  private resetPreviewHairSprings(): void {
    const headScale = this.faceProportionFixEnabled ? 0.93 : 1.0;
    const roots = this.getPreviewHairRoots();
    const offL = this.computePreviewRootOffset(roots.sideL.x, roots.sideL.y, headScale);
    const offR = this.computePreviewRootOffset(roots.sideR.x, roots.sideR.y, headScale);
    const offB = this.computePreviewRootOffset(roots.back.x, roots.back.y, headScale);
    this.previewSideLMidX.reset(offL.dx);
    this.previewSideLTipX.reset(offL.dx);
    this.previewSideLTipY.reset(offL.dy);
    this.previewSideRMidX.reset(offR.dx);
    this.previewSideRTipX.reset(offR.dx);
    this.previewSideRTipY.reset(offR.dy);
    this.previewBackMidX.reset(offB.dx);
    this.previewBackTipX.reset(offB.dx);
    this.previewBackTipY.reset(offB.dy);
  }

  private deformBackHairMesh(
    yaw: number,
    pitch: number,
    headRollRad: number,
    swayRoot: number,
    swayTip: number,
    bounceVal: number,
    breath: number,
    previewLag = { midX: 0, tipX: 0, tipY: 0 },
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
    const backEffLen = Math.max(200, spanY * 0.76);
    const backTipDiff = previewLag.tipX - previewLag.midX;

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

      // Progressive gravity drape: lock top crown (t <= 0.20), broadly align lower half toward gravity
      const gravW = smoothstep(0.20, 0.60, t) * 0.96;
      const lagMidW = smoothstep(0.22, 0.62, t);
      const lagTipW = Math.pow(smoothstep(0.42, 1.0, t), 1.35);
      const lagAngle = clamp(
        -(previewLag.midX * lagMidW + backTipDiff * lagTipW) / backEffLen,
        -0.18,
        0.18,
      );
      const gravAngle = -headRollRad * gravW + lagAngle;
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
      const verticalLagDy = clamp(previewLag.tipY * 0.55, -9.0, 9.0) * Math.pow(smoothstep(0.24, 1.0, t), 1.4);
      const floatDy = bounceVal * 10.0 * flex + Math.sin(breath * Math.PI) * 1.8 * t + verticalLagDy;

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
    previewLag = { midX: 0, tipX: 0, tipY: 0 },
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
    // Short root stays locked to the temple; mid-to-lower strand cancels head roll to hang nearly vertical
    // + root-position-lagged follow-through (eliminates rigid straight-rod rotation!).
    const STEPS = 24;
    const ds = spanY / STEPS;
    const spineDx = new Float32Array(STEPS + 1);
    const spineDy = new Float32Array(STEPS + 1);
    const tipLag = swayTip - swayRoot;
    const midLagGain = 1.33;
    const tipLagGain = 2.85;
    const lagTipDiff = previewLag.tipX - previewLag.midX;
    for (let k = 1; k <= STEPS; k++) {
      const u = (k - 0.5) / STEPS;
      // Short temple root locked to head; mid-to-lower strand cancels head roll to hang nearly vertical
      const bendCurve =
        smoothstep(0.015, 0.145, u) +
        0.16 * smoothstep(0.08, 0.26, u) * (1 - smoothstep(0.46, 0.68, u));
      const midLagW = smoothstep(0.06, 0.50, u);
      const tipLagW = Math.pow(smoothstep(0.25, 1.0, u), 1.3);
      const lagTheta = clamp(
        (previewLag.midX * midLagGain * midLagW + lagTipDiff * tipLagGain * tipLagW) / spanY,
        -0.22,
        0.22,
      );
      const tipWhip = Math.pow(u, 2.25);
      // Physically grounded shoulder-resting hair (~38% lateral sway, minimal tip whip due to chest/shoulder friction)
      const theta = clamp(
        headRollRad * bendCurve +
          lagTheta * 0.55 +
          swayRoot * 0.09 * Math.pow(u, 1.35) +
          tipLag * 0.16 * tipWhip -
          yaw * 0.04 * Math.pow(u, 1.85),
        -0.58,
        0.58,
      );
      spineDx[k] = spineDx[k - 1] + Math.sin(theta) * ds;
      spineDy[k] = spineDy[k - 1] + (Math.cos(theta) - 1.0) * ds;
    }

    const verticalLagMaxDy = clamp(previewLag.tipY * 0.55, -8.0, 8.0);
    const shEntry = this.hairSideShadowMeshes.get(key);
    const shVis = (this.partVisibility.get(key) ?? true) && (this.partVisibility.get('body_outfit') ?? true);
    if (shEntry) shEntry.container.visible = shVis;
    const shAttr = shEntry && shVis ? shEntry.mesh.plane.geometry.getAttribute('aPosition') : null;
    const shData = shAttr ? (shAttr.buffer.data as Float32Array) : null;
    const azRad = (this.lipLightAzimuthDeg * Math.PI) / 180;
    const elRad = (this.lipLightElevationDeg * Math.PI) / 180;
    const baseShOffX = -Math.sin(azRad) * 16.0;
    const baseShOffY = 3.5 + Math.sin(elRad) * 12.0;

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

      // Subtle chest-resting silk drape shift (no floating/underwater whip!)
      const extraTipWave = tipLag * (W * 0.005) * Math.pow(t, 2.4);
      const swayDy = bounceVal * 4.5 * flex + Math.abs(swayTip) * 0.9 * flex + verticalLagMaxDy * 0.45 * flex;
      const mx = frameX + bx;
      const prop = this.evalFaceProportionOffset(mx, my);

      const dx = curveDx + extraTipWave + pinW.dx * (1 - 0.48 * flex) + prop.dx * 0.9;
      const dy = curveDy + pinW.dy * (1 - 0.48 * flex) + swayDy;
      data[i] = bx + dx;
      data[i + 1] = by + dy;

      if (shData && shEntry) {
        const sbx = shEntry.mesh.basePositions[i];
        const sby = shEntry.mesh.basePositions[i + 1];
        const shDepthW = 0.30 + 0.70 * t;
        shData[i] = sbx + dx + baseShOffX * shDepthW;
        shData[i + 1] = sby + dy + baseShOffY * shDepthW;
      }
    }
    posAttr.buffer.update();
    if (shAttr) shAttr.buffer.update();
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
        // Compensate mouth_soft_smile's narrower asset width (32 vs closed 35 -> 1.094x base) so corners never shrink!
        sx = 1.10 + 0.08 * form * t;
        sy = 0.22 + 0.92 * Math.pow(t, 0.78);
      } else if (k === 'mouth_talk_a') {
        // Minimal horizontal corner drift (+5-8%) with clear vertical articulation
        sx = 0.84 + 0.06 * t + 0.06 * form * t;
        sy = 0.23 + 0.94 * Math.pow(t, 0.76);
      } else if (k === 'mouth_open_smile') {
        sx = 0.92 + 0.08 * form * t;
        sy = 0.19 + 0.98 * Math.pow(t, 0.78);
      } else if (isSpeaking) {
        // Natural lip-rounded conversational 'o'/'u' vowel
        sx = 0.76 + 0.08 * t;
        sy = 0.23 + 0.60 * Math.pow(t, 0.80);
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
    closedCornerLift = 0,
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
    const cornerLiftAmt =
      key === 'mouth_closed' && closedCornerLift > 0
        ? clamp(closedCornerLift, 0, 1) * (1 - smoothstep(0.02, MOUTH_OPEN_AT, mOpen))
        : 0;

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
        // Dedicated continuous closed-mouth corner lift (0 at lip center, smooth ramp to left/right ends, 0 when open)
        const cornerLiftW = cornerLiftAmt > 0 ? smoothstep(0.25, 0.95, Math.abs(uc)) * cornerLiftAmt * wNeutral : 0;

        const restDx =
          restX * (-0.14 * wAngry - 0.11 * wDroop - 0.06 * wFlat) +
          u * mForm * 2.2 * wNeutral +
          u * (mForm * 0.8) * (1 - wNeutral) +
          Math.sign(uc) * cornerLiftW * 1.1;

        const neutralDy =
          mForm >= 0
            ? -cornerW * mForm * 3.0
            : cornerW * negForm * 4.2 - (1 - cornerW) * negForm * 1.1;
        const angryDy = 8.2 * u2 - 2.2;
        const droopDy = 6.4 * u2 - 1.5;
        const flatDy = 4.2 * u2 - 0.6;
        const smirkDy = -3.6 * Math.pow(posU, 1.5) + 1.6 * negU * negU;

        const restDy =
          (neutralDy * wNeutral +
            angryDy * wAngry +
            droopDy * wDroop +
            flatDy * wFlat +
            smirkDy * wSmirk -
            cornerLiftW * 3.0) *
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
    chatReadBlend = 0,
    isAutoBlink = false,
  ): void {
    const {
      side,
      group,
      scleraNode,
      irisNode,
      causticNode,
      lidShadowSprite,
      hlNode,
      hlGlowNode,
      lidNode,
      smileEyeNode,
      maskG,
      maskBasePts,
      smileArcG,
      closedArcG,
      blinkArcG,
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

    // 2) Deform sclera mesh using expressive emotion eyelid shapes (+ synchronized chat_read inner-corner rounding)
    const sclMesh = this.meshes.get(`eye_sclera_${side}`);
    const hasChatInnerRound = chatReadBlend > 1e-4 && -lookX * sideSign > 1e-4 && !isClosed;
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
        const chatDrop = hasChatInnerRound
          ? evalChatReadLowerInnerDrop(localX, localY, sclW, baseTopY, sideSign, lookX, chatReadBlend, open)
          : 0;
        data[i] = bx;
        data[i + 1] = by + (mappedY + chatDrop - localY);
      }
      posAttr.buffer.update();
    }

    // 3) Transform 64-point stencil mask strictly synchronized to scleraNode (and exact same chat_read rounding!)
    if (maskBasePts) {
      if (hasChatInnerRound) {
        const deformedPts = new Array<number>(maskBasePts.length);
        for (let i = 0; i < maskBasePts.length; i += 2) {
          const lx = maskBasePts[i];
          const ly = maskBasePts[i + 1];
          const chatDrop = evalChatReadLowerInnerDrop(lx, ly, sclW, baseTopY, sideSign, lookX, chatReadBlend, open);
          deformedPts[i] = lx;
          deformedPts[i + 1] = ly + chatDrop;
        }
        maskG.clear().poly(deformedPts, true).fill(0xffffff);
        bundle.maskWasChatDeformed = true;
      } else if (bundle.maskWasChatDeformed) {
        maskG.clear().poly(maskBasePts, true).fill(0xffffff);
        bundle.maskWasChatDeformed = false;
      }
    }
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
    const chatCorr = computeChatReadIrisCorrection(lookX, chatReadBlend, open);
    const irisDx = lookX * maxGazeX;
    const lidFollowDy = halfLidAmt * restHalfFade * (sclInfo.bbox.h * 0.17);
    const irisDy = -safeLookY * maxGazeY + smileLiftY + lidFollowDy + chatCorr.dy;
    const baseIrisScale = clamp(1.0 - shapes.surprise * 0.06 - shapes.angry * 0.03, 0.92, 1.04);
    const irisScaleX = baseIrisScale * (1.0 - irisJelly * 0.045) * chatCorr.scaleX;
    const irisScaleY = baseIrisScale * (1.0 + irisJelly * 0.058) * (1.0 - halfLidAmt * 0.13) * chatCorr.scaleY;
    const irisCenterLocalY = bundle.irisInfo.centroid.cy - lowerRimY;
    irisNode.position.set(irisDx, irisDy + irisCenterLocalY * (1 - irisScaleY));
    irisNode.scale.set(irisScaleX, irisScaleY);

    // 5b) Dynamic lower-iris pale-aqua transmitted light shimmer (1-2px parallax with head angle & blink!)
    const irisVis = this.partVisibility.get(`eye_iris_${side}`) ?? true;
    if (causticNode) {
      if (irisVis && !isClosed) {
        const causticParallaxX = clamp(-yaw * 1.45 + (hlLagX - lookX) * 1.8, -2.0, 2.0);
        const causticParallaxY = clamp(pitch * 1.15 - irisJelly * 1.6 + (hlLagY - lookY) * 1.2, -2.0, 2.0);
        const causticPulse = 0.78 + 0.16 * sparklePhase + Math.min(0.14, Math.abs(irisJelly) * 0.25 + Math.abs(yaw) * 0.12);
        causticNode.position.set(
          irisDx + causticParallaxX,
          irisDy + irisCenterLocalY * (1 - irisScaleY) + causticParallaxY,
        );
        causticNode.scale.set(irisScaleX, irisScaleY);
        causticNode.alpha = clamp(causticPulse * smoothstep(0.46, 0.68, open), 0, 1);
      } else {
        causticNode.alpha = 0;
      }
    }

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
    const hlVis = this.partVisibility.get(`eye_hl_${side}`) ?? true;
    if (hlNode) {
      if (irisVis && hlVis && !isClosed) {
        const hlDx = hlLagX * maxGazeX * 1.16 + (hlLagX - lookX) * 2.5;
        const hlDy = -safeHlLagY * maxGazeY * 1.16 + smileLiftY + lidFollowDy * 0.94 + chatCorr.dy - irisJelly * 2.8;
        const hlPulse = 0.98 + 0.03 * sparklePhase + Math.abs(irisJelly) * 0.06;
        hlNode.position.set(hlDx, hlDy + irisCenterLocalY * (1 - chatCorr.scaleY * hlPulse));
        hlNode.scale.set(irisScaleX * hlPulse, irisScaleY * hlPulse);
        hlNode.alpha = 1.0 * smoothstep(0.46, 0.64, open);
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
    const showClosed = isClosed && lidOn && !useSmileEye;
    closedArcG.alpha = showClosed && !isAutoBlink ? 1 : 0;
    blinkArcG.alpha = showClosed && isAutoBlink ? 1 : 0;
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

  private buildNaturalBlinkArc(side: 'L' | 'R', width: number): Graphics {
    const g = new Graphics();
    const sgn = side === 'L' ? 1 : -1;
    const halfW = width * 0.46;
    const N = 28;

    // Natural closed blink lash matching Ray's sharp open upper-eyelash weight, gentle arc, and upturned outer wing.
    const x0 = -sgn * halfW * 0.96;
    const y0 = 1.6;
    const cx = sgn * halfW * 0.08;
    const cy = width * 0.145;
    const x2 = sgn * halfW * 1.10;
    const y2 = -2.6;
    const maxThick = 7.4;

    const evalCenter = (t: number) => {
      const om = 1 - t;
      return {
        x: om * om * x0 + 2 * om * t * cx + t * t * x2,
        y: om * om * y0 + 2 * om * t * cy + t * t * y2,
      };
    };

    // 1) Soft warm-plum upper lash shadow fringe (blends smoothly into Ray's upper lash shading)
    const shadeUpper: number[] = [];
    const shadeLower: number[] = [];
    for (let i = 0; i <= N; i++) {
      const t = i / N;
      const pt = evalCenter(t);
      const env = Math.sin(t * Math.PI) ** 0.78 * (0.65 + 0.45 * smoothstep(0.20, 0.80, t));
      const topOff = maxThick * 0.52 * env + 1.8 * env;
      const botOff = maxThick * 0.15 * env;
      shadeUpper.push(pt.x, pt.y - topOff);
      shadeLower.unshift(pt.x, pt.y + botOff);
    }
    g.poly([...shadeUpper, ...shadeLower], true).fill({ color: 0x3b242c, alpha: 0.30 });

    // 2) Main tapered anime closed eyelash crescent (fuller mid-to-outer arch, clean outer wing taper)
    const upperPts: number[] = [];
    const lowerPts: number[] = [];
    for (let i = 0; i <= N; i++) {
      const t = i / N;
      const pt = evalCenter(t);
      const bodyTaper = Math.sin(t * Math.PI) ** 0.60 * (0.68 + 0.46 * smoothstep(0.18, 0.78, t));
      const wingKeep = 0.24 * smoothstep(0.76, 1.0, t) * (1 - 0.55 * smoothstep(0.92, 1.0, t));
      const halfT = Math.max(0.45, maxThick * 0.5 * (bodyTaper + wingKeep));
      upperPts.push(pt.x, pt.y - halfT * 1.05);
      lowerPts.unshift(pt.x, pt.y + halfT * 0.78);
    }
    g.poly([...upperPts, ...lowerPts], true).fill({ color: 0x26181c, alpha: 0.96 });

    // 3) Crisp outer eye corner wing flick (目尻) connecting smoothly to Ray's open outer lash silhouette
    const pWingStart = evalCenter(0.84);
    const pWingMid = evalCenter(0.96);
    const wingTipX = sgn * halfW * 1.22;
    const wingTipY = -4.2;
    g.poly(
      [
        pWingStart.x, pWingStart.y - 2.4,
        pWingMid.x + sgn * 1.6, pWingMid.y - 2.1,
        wingTipX, wingTipY,
        pWingMid.x + sgn * 0.8, pWingMid.y + 0.4,
        pWingStart.x, pWingStart.y + 1.2,
      ],
      true,
    ).fill({ color: 0x26181c, alpha: 0.92 });

    // 4) Delicate, shorter non-parallel upper eyelid crease (softer & flatter than the lash, never 2 parallel lines)
    const creasePts: number[] = [];
    const cStart = 4;
    const cEnd = N - 6;
    for (let i = cStart; i <= cEnd; i++) {
      const t = i / N;
      const om = 1 - t;
      const x = om * om * (x0 * 0.94) + 2 * om * t * (cx * 0.95) + t * t * (x2 * 0.92);
      const y = om * om * -5.4 + 2 * om * t * (width * 0.035 - 7.6) + t * t * -8.0;
      creasePts.push(x, y);
    }
    if (creasePts.length >= 4) {
      g.moveTo(creasePts[0], creasePts[1]);
      for (let i = 2; i < creasePts.length; i += 2) {
        g.lineTo(creasePts[i], creasePts[i + 1]);
      }
      g.stroke({ color: 0x8c635d, width: 1.15, alpha: 0.30, cap: 'round' });
    }
    return g;
  }

  private applyRig(
    dt: number,
    micro: ReturnType<MicroMotionController['step']>,
    _audioDelta?: AudioActingDelta,
    resolvedState: AvatarState = 'idle',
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

    // Front-only conversational micro-acting (zero time-variation when microEnabled === false)
    const fa = this.frontActing.step(dt, {
      state: resolvedState,
      microEnabled: this.microEnabled,
      gazeMode: this.gazeMode,
      activeGazeMode: this.getActiveGazeMode(),
      preSpeechCue: this.preSpeechCue || Boolean(this.latestAudio.pre_speech_cue),
      mouthOpen: p.mouth_open,
      mouthForm: p.mouth_form,
      eyeSmile: p.eye_smile,
      eyeOpenL: p.eye_open_l,
      eyeOpenR: p.eye_open_r,
      browY: (p.brow_l_y + p.brow_r_y) * 0.5,
      browAngle: (p.brow_l_angle + p.brow_r_angle) * 0.5,
      extLookX: p.eye_look_x,
      extLookY: p.eye_look_y,
      audio: this.latestAudio,
    });

    const effBreath = clamp(micro.breath + a.inhaleBoost + fa.breathBoost, -1, 1);
    const breathLag = dt > 0 ? this.breathLagSpring.step(effBreath, dt) : effBreath;
    const breathVel = dt > 0 ? clamp((effBreath - this.prevBreath) / dt, -2.5, 2.5) : 0;
    this.prevBreath = effBreath;

    // Front-only V4: lock yaw/pitch to 0 deg; allow manual preview head roll via previewRollRad
    const yaw = 0;
    const pitch = 0;
    const headRollRad = this.previewRollRad;
    const headScale = this.faceProportionFixEnabled ? 0.93 : 1.0;
    const previewRoots = this.getPreviewHairRoots();
    const offL = this.computePreviewRootOffset(previewRoots.sideL.x, previewRoots.sideL.y, headScale);
    const offR = this.computePreviewRootOffset(previewRoots.sideR.x, previewRoots.sideR.y, headScale);
    const offB = this.computePreviewRootOffset(previewRoots.back.x, previewRoots.back.y, headScale);
    const previewLagL = {
      midX: (this.stepPreviewSpring(this.previewSideLMidX, offL.dx, dt) - offL.dx) * hairScale,
      tipX: (this.stepPreviewSpring(this.previewSideLTipX, offL.dx, dt) - offL.dx) * hairScale,
      tipY: (this.stepPreviewSpring(this.previewSideLTipY, offL.dy, dt) - offL.dy) * hairScale,
    };
    const previewLagR = {
      midX: (this.stepPreviewSpring(this.previewSideRMidX, offR.dx, dt) - offR.dx) * hairScale,
      tipX: (this.stepPreviewSpring(this.previewSideRTipX, offR.dx, dt) - offR.dx) * hairScale,
      tipY: (this.stepPreviewSpring(this.previewSideRTipY, offR.dy, dt) - offR.dy) * hairScale,
    };
    const previewLagB = {
      midX: (this.stepPreviewSpring(this.previewBackMidX, offB.dx, dt) - offB.dx) * hairScale,
      tipX: (this.stepPreviewSpring(this.previewBackTipX, offB.dx, dt) - offB.dx) * hairScale,
      tipY: (this.stepPreviewSpring(this.previewBackTipY, offB.dy, dt) - offB.dy) * hairScale,
    };

    const rawBounceVel = dt > 0 ? (micro.bodyBounceY - this.prevBounce) / dt : 0;
    const bounceVel = clamp(rawBounceVel, -3.0, 3.0);
    this.prevBounce = micro.bodyBounceY;

    // Delayed breath-coupled secondary follow-through on hair tips, earring, and fabric (strictly 0 when still!)
    const breathDiff = effBreath - breathLag;
    const backChain = this.hairBackChain.step((breathVel * 0.11 + breathDiff * 0.18) * hairScale, dt);
    const hairTargets = computeHairDriveTargets({
      effBreath,
      breathLag,
      breathVel,
      bounceVel,
      blinkClose: micro.blinkClose,
      hairScale,
    });
    const sideLChain = this.hairSideLChain.step(hairTargets.sideL, dt);
    const sideRChain = this.hairSideRChain.step(hairTargets.sideR, dt);
    const frontLChain = this.hairFrontLChain.step(hairTargets.frontL, dt);
    const frontCChain = this.hairFrontCChain.step(hairTargets.frontC, dt);
    const frontRChain = this.hairFrontRChain.step(hairTargets.frontR, dt);
    const earChain = this.earringChain.step(
      (-breathVel * 0.24 - bounceVel * 0.20 - breathDiff * 0.18) * earringScale,
      dt,
    );
    const clothSway = this.clothSpring.step((breathVel * 0.14 + breathDiff * 0.22) * torsoScale, dt);
    const hairBounce = this.hairBounceSpring.step(
      (-micro.bodyBounceY * 0.95 - bounceVel * 0.16 - effBreath * 0.36 - breathVel * 0.14 - micro.blinkClose * 0.06) *
        hairScale,
      dt,
    );

    // Calm front-only gaze with external-gaze priority, final-stage chat_read limiter & trailing liquid catchlight springs
    const isChatRead = this.gazeMode === 'chat_read' || this.getActiveGazeMode() === 'chat_read';
    const chatReadTarget = isChatRead ? 1 : 0;
    this.chatReadBlend =
      dt > 0
        ? this.chatReadBlend + (chatReadTarget - this.chatReadBlend) * (1 - Math.exp(-dt / 0.045))
        : chatReadTarget;
    const extLook = Math.hypot(p.eye_look_x, p.eye_look_y);
    const sacScale = clamp(1.0 - extLook * 1.15, 0.25, 1.0) * fa.saccadeScale;
    const rawLookX = clamp(p.eye_look_x + micro.saccadeX * sacScale + fa.lookX, -1, 1);
    const rawLookY = clamp(p.eye_look_y + micro.saccadeY * sacScale + fa.lookY, -1, 1);
    const limitedRaw = limitChatReadGaze(rawLookX, rawLookY, isChatRead ? 1 : 0);
    const lookX = dt > 0 ? this.irisSpringX.step(limitedRaw.lookX, dt) : limitedRaw.lookX;
    const lookY = dt > 0 ? this.irisSpringY.step(limitedRaw.lookY, dt) : limitedRaw.lookY;
    const hlLagX = dt > 0 ? this.highlightLagX.step(limitedRaw.lookX, dt) : limitedRaw.lookX;
    const hlLagY = dt > 0 ? this.highlightLagY.step(limitedRaw.lookY, dt) : limitedRaw.lookY;

    const W = this.meta.canvas.width;
    const H = this.meta.canvas.height;
    const hp = this.meta.head_pivot;

    // 1) Front-only torso: ZERO lateral lean/tilt substitution, pure vertical breath & subtle shoulder lag
    const bodyX = 0;
    const bodyY = 0;

    const startleSettle =
      this.microEnabled && this.currentPreset === 'surprise'
        ? smoothstep(0.36, 1.05, this.presetElapsedSec)
        : 0;
    const smileLift = Math.max(0, p.eye_smile - 0.35) * 0.64;
    const surpriseLift = Math.max(0, Math.min(p.eye_open_l, p.eye_open_r) - 1.05) * 4.5 * (1 - startleSettle * 0.25);
    const shyShrugTarget = clamp(
      Math.max(0, p.cheek_blush - 0.42) * 2.5 + Math.max(0, -p.brow_l_angle - 0.55) * 1.6,
      0,
      1,
    );
    const shoulderShrug = dt > 0 ? this.shoulderShrugSpring.step(shyShrugTarget, dt) : shyShrugTarget;

    const bodyLeanX = 0;
    const chestAmp =
      this.motionMode === 'pipeline' ? this.pipeline.getProfile().bio_noise.breath.chest_amp : 0.0058;
    const bodyBounceY = clamp(
      (micro.bodyBounceY - smileLift * 0.55 - surpriseLift * 0.60) * (H * 0.0145) -
        effBreath * (H * chestAmp),
      -24,
      24,
    );
    const bodyRoll = 0;

    const armLSwing = dt > 0 ? this.armLSpring.step((breathLag * 0.32 + breathVel * 0.14) * torsoScale, dt) : 0;
    const armRSwing = dt > 0 ? this.armRSpring.step((-breathLag * 0.32 - breathVel * 0.14) * torsoScale, dt) : 0;

    this.deformArmMesh('arm_L', bodyLeanX, bodyBounceY, bodyRoll, bodyX, effBreath, shoulderShrug, armLSwing, breathLag);
    this.deformArmMesh('arm_R', bodyLeanX, bodyBounceY, bodyRoll, bodyX, effBreath, shoulderShrug, armRSwing, breathLag);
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
      breathLag,
    );

    // 2) Lock BOTH backHeadGroup & frontHeadGroup to the exact moved neck-joint anchor!
    // Natural sleek neck balance harmonized with sharp -11.5px chin contour
    const headSettleY = this.faceProportionFixEnabled ? 31.0 : 0.0;
    const neckX = hp.px + bodyLeanX;
    const neckY = hp.py + bodyBounceY + headSettleY;
    this.backHeadGroup.position.set(neckX, neckY);
    this.backHeadGroup.scale.set(headScale);
    this.backHeadGroup.rotation = headRollRad;

    this.frontHeadGroup.position.set(neckX, neckY);
    this.frontHeadGroup.scale.set(headScale);
    this.frontHeadGroup.rotation = headRollRad;

    // 3) Back Hair (breath-delayed tip sway, gravity drape & preview head-roll follow-through)
    this.deformBackHairMesh(yaw, pitch, headRollRad, backChain.root, backChain.tip, hairBounce, effBreath, previewLagB);

    // 4) Face Base + cohesive jaw/lower-cheek drop (subtract steady audioActing jaw target to prevent double addition!)
    const mOpen = clamp(p.mouth_open, 0, 1);
    const relaxedForm = mOpen <= MOUTH_CLOSE_AT && resolvedState !== 'speaking' ? fa.mouthFormOffset : 0;
    const mForm = clamp(p.mouth_form + micro.speechWidthMod + relaxedForm, -1, 1);
    const mO = clamp(p.mouth_o, 0, 1);
    const cfgJawMax =
      this.motionMode === 'pipeline'
        ? Math.min(
            this.pipeline.getProfile().audio_acting.jaw_coupling_max_px,
            Math.max(0, this.pipeline.getProfile().hard_limits.max_combined_jaw_drop_px),
          )
        : 0;
    const steadyJawCoupling = Math.pow(mOpen, 0.85) * cfgJawMax;
    const jawTransientDy = this.microEnabled && _audioDelta
      ? clamp(a.jawCouplingDy - steadyJawCoupling, -2.5, 2.5)
      : 0;
    const jawDropPx = this.evalJawDropPx(mOpen, p.eye_smile, mForm);
    this.deformFaceMesh(yaw, pitch, mOpen, p.eye_smile, mForm, jawTransientDy);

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
    bUniforms.uBodyParams[1] = this.bodySkinSpec * this.bodySkinGloss;
    bUniforms.uBodyParams[2] = this.bodyFabricSpec;
    bUniforms.uBodyParams[3] = this.bodyLightingEnabled ? this.bodySkinHarmony : 0.0;
    bUniforms.uRimParams[0] = this.rimLightEnabled ? this.bodyRimStrength : 0.0;
    bUniforms.uRimParams[1] = effBreath;
    this.bodyLightingUniforms.update();
    if (this.faceRimNode && this.faceRimMesh) {
      this.faceRimNode.visible = this.rimLightEnabled && (this.partVisibility.get('face_base') ?? true);
      if (this.faceRimNode.visible) {
        this.deformFaceRimMesh(yaw, pitch, mOpen, p.eye_smile, mForm, jawTransientDy);
        this.faceRimMesh.plane.alpha = clamp(0.10 + micro.rimBoost * 0.12, 0.08, 0.26);
      }
    }

    // Dynamic chin-on-neck cast shadow synchronized to jaw drop + transient (exact neutral match at mOpen=0!)
    if (this.neckShadowSprite) {
      const chinLift = this.faceProportionFixEnabled ? -18.5 : 0.0;
      const shadowScaleX = this.faceProportionFixEnabled ? 0.38 : 0.41;
      const chinDropWorld = Math.max(0, (jawDropPx + jawTransientDy) * headScale);
      this.neckShadowSprite.position.set(neckX, neckY - 4.0 + chinLift + chinDropWorld);
      this.neckShadowSprite.rotation = 0;
      this.neckShadowSprite.scale.set(shadowScaleX, clamp(0.56 + (chinDropWorld / 12.0) * 0.12, 0.32, 0.98));
      this.neckShadowSprite.alpha = clamp(0.04 + (chinDropWorld / 12.0) * 0.035, 0.02, 0.17);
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

    // 5) Left Earring (z=24 ABOVE side hair, 0.0px locked to earlobe + 3-joint propagated pendulum chain!)
    const earNode = this.parts.get('earring_left');
    const earInfo = this.meta.parts.earring_left;
    if (earNode && earInfo) {
      const earDepth = this.evalFaceDepth(earInfo.pivot.px, earInfo.pivot.py);
      const ew = this.evalHeadWarp(earInfo.pivot.px, earInfo.pivot.py, yaw, pitch, earDepth, mOpen, p.eye_smile, true, mForm);
      const ep = this.evalFaceProportionOffset(earInfo.pivot.px, earInfo.pivot.py);
      const earJawDy = jawTransientDy !== 0 ? jawTransientDy * this.evalJawWeight(earInfo.pivot.px, earInfo.pivot.py) : 0;
      earNode.position.set(earInfo.pivot.px - hp.px + ew.dx + ep.dx, earInfo.pivot.py - hp.py + ew.dy + ep.dy + earJawDy);
      earNode.scale.set(1.0, 1.0);

      if (this.earringJoints) {
        // Stud stays rigidly fixed on earlobe; breath & bounce propagate Joint 1 -> Joint 2 -> Joint 3!
        earNode.rotation = 0;
        this.earringJoints.j1.rotation = clamp(-headRollRad + earChain.j1 * 0.21, -0.42, 0.42);
        this.earringJoints.j2.rotation = clamp(earChain.bend2 * 0.34, -0.28, 0.28);
        this.earringJoints.j3.rotation = clamp(earChain.bend3 * 0.44, -0.34, 0.34);
      } else {
        earNode.rotation = clamp(-headRollRad + earChain.j1 * 0.14 + earChain.j2 * 0.18, -0.42, 0.42);
      }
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
      blushNode.scale.set(1.0, 1.0);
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
    const vitPos =
      p.eye_smile * 0.65 +
      p.cheek_blush * 0.35 +
      Math.max(0, minOpen - 1.02) * 2.5 +
      micro.eyeVitality * 0.30 +
      fa.eyeVitalityBoost;
    const vitNeg =
      Math.max(0, -p.mouth_form - 0.15) * 0.85 +
      Math.max(0, -p.brow_l_y - 0.10) * 0.65 +
      Math.max(0, 0.84 - minOpen) * 1.2 * (1 - p.eye_smile);
    const eyeVitality = clamp(vitPos - vitNeg, -1, 1);

    const isAutoBlink =
      this.microEnabled &&
      micro.blinkClose > 0.35 &&
      Math.min(p.eye_open_l, p.eye_open_r) >= 0.55 &&
      Math.abs(p.eye_open_l - p.eye_open_r) < 0.15;

    for (const side of ['L', 'R'] as const) {
      const bundle = this.eyeBundles.get(side);
      if (!bundle) continue;
      const rawOpen = side === 'L' ? p.eye_open_l : p.eye_open_r;
      const settledOpen =
        startleSettle > 0 && rawOpen > 1.04
          ? rawOpen - (rawOpen - 1.04) * startleSettle * 0.22
          : rawOpen;
      const perEyeActingOpen = fa.eyeOpenOffset * smoothstep(0.45, 0.78, settledOpen);
      const antOpen = settledOpen > 0.35 ? settledOpen + micro.anticipationEyeOpen + perEyeActingOpen : settledOpen;
      const open = settledOpen > 0.25 ? antOpen * micro.blinkFactor : settledOpen;
      this.updateEyeBundle(
        bundle,
        yaw,
        pitch,
        open,
        clamp(p.eye_smile + a.cheekLift * 0.45 + fa.eyeSmileOffset, 0, 1),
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
        this.chatReadBlend,
        isAutoBlink,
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
      const by = clamp(settledBy + a.browYOffset + fa.browYOffset + sgn * micro.asymBrow, -0.85, 0.96);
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
      uMouthShape: Float32Array;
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
    gUniforms.uMouthShape[0] = mOpen;
    gUniforms.uMouthShape[1] = mForm;
    gUniforms.uMouthShape[2] = mO;
    this.lipGlossUniforms.update();

    // Synchronize Kajiya-Kay anisotropic hair lighting uniforms to the exact same head-local key light!
    const hUniforms = this.hairLightingUniforms.uniforms as {
      uLightLocal: Float32Array;
      uViewLocal: Float32Array;
      uFillLocal: Float32Array;
      uHairParams: Float32Array;
    };
    hUniforms.uLightLocal[0] = lipLighting.lightLocal[0];
    hUniforms.uLightLocal[1] = lipLighting.lightLocal[1];
    hUniforms.uLightLocal[2] = lipLighting.lightLocal[2];
    hUniforms.uViewLocal[0] = lipLighting.viewLocal[0];
    hUniforms.uViewLocal[1] = lipLighting.viewLocal[1];
    hUniforms.uViewLocal[2] = lipLighting.viewLocal[2];
    hUniforms.uFillLocal[0] = lipLighting.fillLocal[0];
    hUniforms.uFillLocal[1] = lipLighting.fillLocal[1];
    hUniforms.uFillLocal[2] = lipLighting.fillLocal[2];
    hUniforms.uHairParams[0] = this.hairLightingEnabled ? this.hairReflectionStrength : 0.0;
    hUniforms.uHairParams[1] = 0.58;
    hUniforms.uHairParams[2] = 0.24;
    hUniforms.uHairParams[3] = this.rimLightEnabled ? 0.22 : 0.0;
    this.hairLightingUniforms.update();

    // Synchronize 3D face sculpting & SSS uniforms to the exact same head-local key light!
    const fUniforms = this.faceLightingUniforms.uniforms as {
      uLightLocal: Float32Array;
      uViewLocal: Float32Array;
      uFillLocal: Float32Array;
      uFaceParams: Float32Array;
    };
    fUniforms.uLightLocal[0] = lipLighting.lightLocal[0];
    fUniforms.uLightLocal[1] = lipLighting.lightLocal[1];
    fUniforms.uLightLocal[2] = lipLighting.lightLocal[2];
    fUniforms.uViewLocal[0] = lipLighting.viewLocal[0];
    fUniforms.uViewLocal[1] = lipLighting.viewLocal[1];
    fUniforms.uViewLocal[2] = lipLighting.viewLocal[2];
    fUniforms.uFillLocal[0] = lipLighting.fillLocal[0];
    fUniforms.uFillLocal[1] = lipLighting.fillLocal[1];
    fUniforms.uFillLocal[2] = lipLighting.fillLocal[2];
    fUniforms.uFaceParams[0] = this.faceLightingEnabled ? this.faceSculptStrength : 0.0;
    fUniforms.uFaceParams[1] = 1.0;
    fUniforms.uFaceParams[2] = 1.0;
    fUniforms.uFaceParams[3] = this.rimLightEnabled ? 0.85 : 0.0;
    this.faceLightingUniforms.update();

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
        // Compensate mouth_soft_smile's -5.68px asset Y-offset so it seats seamlessly at neutral lip height
        const softSmileAlignY = mk === 'mouth_soft_smile' ? 5.5 : 0;
        node.position.set(
          mouthInfo.pivot.px - hp.px + mw.dx + mp.dx,
          mouthInfo.pivot.py - hp.py + mw.dy + mp.dy + jawAdd + softSmileAlignY,
        );
        node.scale.set(mouthPerspSx, 1.0);
        const cornerLift = resolvedState === 'speaking' ? 0 : fa.mouthCornerLift;
        this.deformMouthMesh(mk, dt, mOpen, mForm, mO, yaw, pitch, micro.asymMouth, shapes, cornerLift);
      }
    }

    this.activeMouth = activeMouth;

    // 10) Side Hair Locks (pinned to warped temples + true gravity vertical drape + 2-stage S-curve wave)
    this.deformSideHairMesh('hair_side_L', yaw, pitch, headRollRad, sideLChain.root, sideLChain.tip, hairBounce, previewLagL);
    this.deformSideHairMesh('hair_side_R', yaw, pitch, headRollRad, sideRChain.root, sideRChain.tip, hairBounce, previewLagR);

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
