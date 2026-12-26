import type {
  AudioFeatures,
  AvatarState,
  ClampTelemetry,
  ExplicitAvatarState,
  MotionMode,
  MotionProfile,
} from './motion/types';

export type { AudioFeatures, AvatarState, ClampTelemetry, ExplicitAvatarState, MotionMode, MotionProfile };

export interface BBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Point2D {
  cx: number;
  cy: number;
}

export interface Pivot2D {
  px: number;
  py: number;
}

export interface PartMeta {
  file: string;
  z_index: number;
  neutral_visible: boolean;
  bbox: BBox;
  centroid: Point2D;
  pivot: Pivot2D;
  non_transparent_px: number;
  coverage_pct: number;
}

export interface PartsMeta {
  canvas: { width: number; height: number };
  master: string;
  head_pivot: Pivot2D;
  landmarks: {
    eye_L: Point2D;
    eye_R: Point2D;
    mouth: Point2D;
    brow_L: Point2D;
    brow_R: Point2D;
    earring_L: Pivot2D;
  };
  sclera_contours?: {
    L: [number, number][];
    R: [number, number][];
  };
  validation: {
    fg_ssim: number;
    fg_mae: number;
    face_ssim: number;
    face_mae: number;
  };
  parts: Record<string, PartMeta>;
}

export type EmotionPresetName =
  | 'neutral'
  | 'soft_smile'
  | 'smile'
  | 'shy'
  | 'tease'
  | 'troubled'
  | 'surprise'
  | 'allure';

export type GazeMode = 'auto' | 'camera' | 'listen' | 'think' | 'chat_read' | 'peek_shy';

export type ActingPoseName =
  | 'angry'
  | 'quiet_anger'
  | 'disappointed'
  | 'weary'
  | 'listening';

export interface AvatarParams {
  head_yaw: number;       // -1..1
  head_pitch: number;     // -1..1
  head_roll: number;      // -1..1
  eye_look_x: number;     // -1..1
  eye_look_y: number;     // -1..1
  eye_open_l: number;     // 0..1.2
  eye_open_r: number;     // 0..1.2
  eye_smile: number;      // 0..1
  brow_l_y: number;       // -1..1
  brow_r_y: number;       // -1..1
  brow_l_angle: number;   // -1..1
  brow_r_angle: number;   // -1..1
  mouth_open: number;     // 0..1
  mouth_form: number;     // -1..1 (frown..smile)
  mouth_o: number;        // 0..1 (O-shape blend)
  cheek_blush: number;    // 0..1
}

export type ParamKey = keyof AvatarParams;

export interface EmotionMessage {
  type: 'emotion';
  preset: EmotionPresetName;
  intensity?: number;
  transition_ms?: number;
}

export interface ParamsMessage {
  type: 'params';
  transition_ms?: number;
  values: Partial<Record<ParamKey, number>>;
}

export interface LipsyncMessage extends AudioFeatures {
  type: 'lipsync';
  mouth_open: number;
  mouth_form?: number;
}

export interface StateMessage {
  type: 'state';
  state: ExplicitAvatarState;
  pre_speech_cue?: boolean;
}

export interface GazeMessage {
  type: 'gaze';
  mode: GazeMode;
  target_x?: number;
  target_y?: number;
  duration_ms?: number;
}

export interface ActingMessage {
  type: 'acting';
  pose: ActingPoseName;
  transition_ms?: number;
}

export type IncomingWsMessage =
  | EmotionMessage
  | ActingMessage
  | ParamsMessage
  | LipsyncMessage
  | GazeMessage
  | StateMessage;
