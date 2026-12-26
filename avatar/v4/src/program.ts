// V4 の desk を配信クロックで描く。スタジオの DOM / WebSocket / デモ操作は使わない。
import 'pixi.js/unsafe-eval';
import { Application, Assets } from 'pixi.js';
import { DeskPropsOverlay } from './deskProps';
import { RayAvatarRig } from './rig';
import { computeSceneLighting, DEFAULT_SCENE_LIGHTING } from './sceneLighting';
import type { EmotionPresetName, ExplicitAvatarState, GazeMode } from './types';

type Pose = {
  preset: EmotionPresetName, intensity: number, yaw: number, pitch: number,
  roll: number, look_x: number, look_y: number, phrase: number,
  eye_open?: number, eye_smile?: number, brow_y?: number, brow_angle?: number,
  mouth_form?: number, blush?: number, transition_ms?: number,
  gaze: GazeMode, state: ExplicitAvatarState
};

const W = 1920, H = 1080;
async function plate(name: string) {
  const image = new Image();
  image.src = '/assets/bg/' + name + '.png';
  await image.decode();
  if (image.naturalWidth !== W || image.naturalHeight !== H) throw new Error('RAY_V4_BAD_PLATE');
  return image;
}

// スタジオの右下のプレートも配信の一枚に含める。ローカル収録と配信中を区別する。
function badge(c: CanvasRenderingContext2D, live: boolean, seconds: number) {
  c.save();
  c.translate(1534, 952);
  c.shadowColor = 'rgba(0,0,0,.45)';
  c.shadowBlur = 24;
  c.shadowOffsetY = 8;
  const base = c.createLinearGradient(0, 0, 215, 215);
  base.addColorStop(0, 'rgba(20,17,16,.90)');
  base.addColorStop(1, 'rgba(30,24,21,.86)');
  c.fillStyle = base;
  c.beginPath();
  c.roundRect(.5, .5, 343, 85, 3);
  c.fill();
  c.shadowColor = 'transparent';
  c.strokeStyle = 'rgba(212,173,98,.28)';
  c.stroke();
  c.fillStyle = '#e3bd72';
  c.fillRect(341, 1, 3, 84);
  c.fillStyle = '#fffaf2';
  c.font = '800 27px Inter, sans-serif';
  c.letterSpacing = '2.16px';
  c.fillText('RAY', 19, 37);
  const line = c.createLinearGradient(19, 0, 323, 0);
  line.addColorStop(0, 'rgba(227,189,114,.55)');
  line.addColorStop(1, 'rgba(227,189,114,.08)');
  c.fillStyle = line;
  c.fillRect(19, 45, 304, 1);
  c.font = '600 13.5px Inter, sans-serif';
  c.letterSpacing = '1.35px';
  c.fillStyle = '#dcd0c2';
  c.fillText("RAY'S DESK  //  " + (live ? 'ONLINE' : 'PREVIEW'), 33, 64);
  c.fillStyle = live ? '#ff4d5a' : '#e3bd72';
  const pulse = .5 + .5 * Math.cos(seconds * 2 * Math.PI / 2.4);
  c.globalAlpha = .55 + .45 * pulse;
  c.shadowColor = c.fillStyle;
  c.shadowOffsetY = 0;
  c.shadowBlur = 8;
  c.beginPath();
  c.arc(22.5, 59, 3.5 * (.86 + .14 * pulse), 0, 2 * Math.PI);
  c.fill();
  c.restore();
}

async function programAvatar() {
  const app = new Application();
  await app.init({width: W, height: H, autoStart: false, preference: 'webgl',
    backgroundAlpha: 0, antialias: false, resolution: 1, preserveDrawingBuffer: true});
  const gl = (app.renderer as unknown as {gl: WebGLRenderingContext}).gl;
  Assets.setPreferences({preferWorkers: false});
  const [rig, bg, desk] = await Promise.all([
    RayAvatarRig.create('/assets/parts_meta.json'), plate('room_04_desk_v4'), plate('desk_fg')
  ]);
  const props = new DeskPropsOverlay();
  const light = computeSceneLighting(DEFAULT_SCENE_LIGHTING);
  props.setLighting(light.fairyGlowAlpha, light.warmWashAlpha, light.coolWindowAlpha);
  props.setVisible(true);
  rig.setLipLightAngles(light.recommendedAzimuthDeg, light.recommendedElevationDeg);
  // The studio can continue when an optional texture fails. The broadcast needs the full rig.
  const lighting = {...rig.getLightingAudit(), face: rig.isFaceShaderActive(), hair: rig.getHairShaderActiveCount()};
  if (!lighting.face || lighting.hair !== 4 || lighting.bodyShaderCount !== 3 || lighting.lipShaderCount !== 9)
    throw new Error('RAY_V4_LIGHTING_INCOMPLETE');
  const scale = 1200 / rig.meta.canvas.height;
  rig.root.scale.set(scale);
  rig.root.position.set(37.5 + (1200 - rig.meta.canvas.width * scale) / 2, -32.5);
  app.stage.addChild(rig.root, props.root);

  // CSS の背景・前景・色補正は WebGL canvas 単体には入らない。
  // プレビューと同じ順・フィルターで合成し、WebCodecs と JPEG が同じ画を読む。
  const output = document.createElement('canvas');
  output.width = W;
  output.height = H;
  const c = output.getContext('2d', {alpha: false})!;
  const live = document.documentElement.dataset.live === '1';
  const paint = (seconds: number) => {
    const cam = rig.getCameraPose();
    const depth = Math.max(0, Math.min(1, (cam.scale - 1) / .062));
    props.setCameraDepth(depth, cam.y);
    app.render();
    // 顔や衣装などの描画をすべて完了してから WebGL の透過面を 2D 合成に渡す。
    // ここを起動時の待機だけにすると、静止した姿勢でも一部の層が抜ける。
    gl.finish();
    c.filter = 'none';
    c.fillStyle = '#0d0b0c';
    c.fillRect(0, 0, W, H);
    c.filter = 'blur(' + (1.5 + depth * 1.5).toFixed(2) + 'px) ' + light.bgColorCssFilter;
    c.drawImage(bg, 0, 0);
    c.filter = light.avatarCssFilter;
    c.drawImage(app.canvas, 0, 0);
    c.filter = 'blur(' + (1 + depth * .9).toFixed(2) + 'px) ' + light.fgColorCssFilter;
    c.drawImage(desk, 0, 0);
    c.filter = 'none';
    badge(c, live, seconds);
  };
  for (let n = 0; n < 5; n++) {
    paint(0);
    await new Promise(requestAnimationFrame);
  }

  const info = gl.getExtension('WEBGL_debug_renderer_info');
  const gpu = String(gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
  let encoder: VideoEncoder | null = null;
  // Submit one frame while the program receives and decodes its predecessor.
  // The worker awaits each draw, so at most two encodes can be outstanding.
  const waiting = new Map<number, (data: string | null) => void>();
  let preceding: Promise<{packet: string} | null> | null = null;
  const stopEncoder = () => {
    if (encoder && encoder.state !== 'closed') encoder.close();
    encoder = null;
    for (const finish of waiting.values()) finish(null);
    preceding = null;
  };
  const config: VideoEncoderConfig = {
    codec: 'avc1.64002a', width: W, height: H, bitrate: 14000000,
    framerate: 30, latencyMode: 'realtime', avc: {format: 'annexb'}
  };
  try {
    if (window.VideoEncoder && (await VideoEncoder.isConfigSupported(config)).supported) {
      encoder = new VideoEncoder({error: stopEncoder, output(chunk) {
        const finish = waiting.get(chunk.timestamp);
        if (!finish) return;
        const bytes = new Uint8Array(chunk.byteLength);
        chunk.copyTo(bytes);
        if ('toBase64' in bytes) {
          finish((bytes as Uint8Array & {toBase64(): string}).toBase64());
          return;
        }
        const reader = new FileReader();
        reader.onload = () => finish(String(reader.result).split(',')[1]);
        reader.onerror = stopEncoder;
        reader.readAsDataURL(new Blob([bytes]));
      }});
      encoder.configure(config);
    }
  } catch { stopEncoder(); }

  let last = -1, previous = '', smileUntil = -1;
  const timing = {rig: 0, paint: 0, encode: 0, frames: 0};
  return {
    renderer: 'ray-v4', gpu, timing, lighting, get compressed() { return !!encoder; },
    async draw(frame: number, fps: number, pose: Pose, open: number, form: number, round: number, video = false) {
      if (gl.isContextLost()) throw new Error('RAY_WEBGL_CONTEXT_LOST');
      const began = performance.now();
      const key = JSON.stringify(pose);
      if (key !== previous) {
        const ms = typeof pose.transition_ms === 'number' ? Math.max(120, Math.min(1200, pose.transition_ms)) : 420;
        rig.setEmotion(pose.preset, pose.intensity, ms);
        smileUntil = pose.preset === 'smile' ? frame + Math.round(1.6 * fps) : -1;
        const extra: Record<string, number> = {
          head_yaw: pose.yaw, head_pitch: pose.pitch, head_roll: pose.roll,
          eye_look_x: pose.look_x, eye_look_y: pose.look_y
        };
        if (typeof pose.eye_open === 'number') extra.eye_open_l = extra.eye_open_r = pose.eye_open;
        if (typeof pose.eye_smile === 'number') extra.eye_smile = pose.eye_smile;
        if (typeof pose.brow_y === 'number') extra.brow_l_y = extra.brow_r_y = pose.brow_y;
        if (typeof pose.brow_angle === 'number') extra.brow_l_angle = extra.brow_r_angle = pose.brow_angle;
        if (typeof pose.mouth_form === 'number') extra.mouth_form = pose.mouth_form;
        if (typeof pose.blush === 'number') extra.cheek_blush = pose.blush;
        rig.setParams(extra, ms);
        rig.setGazeMode(pose.gaze);
        rig.setState(pose.state);
        previous = key;
      } else if (smileUntil >= 0 && frame >= smileUntil) {
        // Keep eye contact during a long reply after the initial closed-eye smile.
        rig.setEmotion('soft_smile', pose.intensity, 500);
        smileUntil = -1;
      }
      const mouthForm = open < 0.04 && typeof pose.mouth_form === 'number' ? pose.mouth_form : form;
      rig.setLipsync(open, mouthForm, {mouth_o: round});
      const frames = last < 0 ? 1 : Math.max(1, frame - last);
      // The rig accepts at most 50 ms at once. Catch up in real-time steps.
      for (let i = 0; i < Math.min(4, frames); i++) { rig.update(1 / fps); props.update(1 / fps); }
      last = frame;
      const rigged = performance.now();
      paint(frame / fps);
      const painted = performance.now();
      timing.rig += rigged - began; timing.paint += painted - rigged; timing.frames++;
      if (video && encoder) {
        const timestamp = Math.round(frame * 1e6 / fps);
        const sample = new VideoFrame(output, {timestamp});
        const prior = preceding;
        try {
          preceding = new Promise(resolve => {
            const timer = setTimeout(stopEncoder, 1000);
            waiting.set(timestamp, data => {
              waiting.delete(timestamp);
              clearTimeout(timer);
              resolve(data ? {packet: data} : null);
            });
            try { encoder!.encode(sample, {keyFrame: frame % (2 * fps) === 0}); } catch { stopEncoder(); }
          });
        } finally { sample.close(); }
        // The first call only primes the encoder. A failed encoder always
        // returns a fresh JPEG, never an unpaired predictive packet.
        const result = await prior;
        // Only the time spent submitting this frame and waiting for the prior
        // one is on the draw path. Encoding continues between draw requests.
        timing.encode += performance.now() - painted;
        if (encoder) return result;
      }
      return output.toDataURL('image/jpeg', 0.93).split(',')[1];
    }
  };
}

Object.assign(window, {programAvatar: programAvatar()});
