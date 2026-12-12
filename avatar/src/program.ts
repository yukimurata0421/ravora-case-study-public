// The existing program WebSocket owns the clock. Do not run a second ticker
// or connect the studio demo driver to a live broadcast.
import 'pixi.js/unsafe-eval';
import { Application, Assets, Sprite, Texture } from 'pixi.js';
import { RayAvatarRig } from './rig';
import type { EmotionPresetName } from './types';

type Pose = {
  preset: EmotionPresetName, intensity: number, yaw: number, pitch: number,
  roll: number, look_x: number, look_y: number, phrase: number
};

async function programAvatar() {
  const size = 1080;
  const app = new Application();
  await app.init({width: size, height: size, autoStart: false, preference: 'webgl',
    backgroundAlpha: 0, antialias: true, resolution: 1, preserveDrawingBuffer: true});
  const gl = (app.renderer as unknown as {gl: WebGLRenderingContext}).gl;
  // Keep the host console's same-origin worker policy. Decode these fixed
  // startup textures locally, without a blob URL worker.
  Assets.setPreferences({preferWorkers: false});
  const rig = await RayAvatarRig.create('/assets/parts_meta.json');
  const {width, height} = rig.meta.canvas;
  const scale = Math.min(size / width, size / height);
  rig.root.scale.set(scale);
  rig.root.position.set((size - width * scale) / 2, size - height * scale);
  app.stage.addChild(rig.root);
  const background = new Image();
  background.src = '/avatar-background.jpg';
  await background.decode();
  app.stage.addChildAt(new Sprite(Texture.from(background)), 0);
  for (let i = 0; i < 5; i++) {
    app.render();
    await new Promise(requestAnimationFrame);
  }
  gl.finish();
  const info = gl.getExtension('WEBGL_debug_renderer_info');
  const gpu = String(gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
  // Send just the changed pixels over the program connection. There is at most
  // one request outstanding. JPEG remains independent of video references.
  let encoder: VideoEncoder | null = null;
  let finish: ((packet: string | null) => void) | null = null;
  const stopEncoder = () => {
    if (encoder && encoder.state !== 'closed') encoder.close();
    encoder = null;
    finish?.(null);
  };
  const config: VideoEncoderConfig = {
    codec: 'avc1.64002a', width: size, height: size, bitrate: 24000000,
    framerate: 30, latencyMode: 'realtime', avc: {format: 'annexb'}
  };
  try {
    if (window.VideoEncoder && (await VideoEncoder.isConfigSupported(config)).supported) {
      encoder = new VideoEncoder({error: stopEncoder, output(chunk) {
        const bytes = new Uint8Array(chunk.byteLength);
        chunk.copyTo(bytes);
        const reader = new FileReader();
        reader.onload = () => finish?.(String(reader.result).split(',')[1]);
        reader.onerror = stopEncoder;
        reader.readAsDataURL(new Blob([bytes]));
      }});
      encoder.configure(config);
    }
  } catch { stopEncoder(); }
  let last = -1, previous = '', smileUntil = -1;
  return {
    renderer: 'ray-v2', gpu, get compressed() { return !!encoder; },
    async draw(frame: number, fps: number, pose: Pose, open: number, form: number, round: number, video=false) {
      if (gl.isContextLost()) throw new Error('RAY_WEBGL_CONTEXT_LOST');
      const key = JSON.stringify(pose);
      if (key !== previous) {
        rig.setEmotion(pose.preset, pose.intensity, 420);
        smileUntil = pose.preset === 'smile' ? frame + Math.round(1.6 * fps) : -1;
        rig.setParams({head_yaw: pose.yaw, head_pitch: pose.pitch, head_roll: pose.roll,
          eye_look_x: pose.look_x, eye_look_y: pose.look_y}, 420);
        previous = key;
      } else if (smileUntil >= 0 && frame >= smileUntil) {
        // Keep eye contact during a long reply after the initial closed-eye smile.
        rig.setEmotion('soft_smile', pose.intensity, 500);
        smileUntil = -1;
      }
      rig.setParams({mouth_open: open, mouth_form: form, mouth_o: round}, 32);
      rig.update(Math.min(0.1, Math.max(1, frame - last) / fps));
      last = frame;
      app.render();
      gl.finish();
      if (video && encoder) {
        const sample = new VideoFrame(app.canvas, {timestamp: Math.round(frame * 1e6 / fps)});
        try {
          const packet = await new Promise<string|null>(resolve => {
            const timer = setTimeout(stopEncoder,1000);
            finish = data => { clearTimeout(timer); finish = null; resolve(data); };
            try { encoder!.encode(sample); } catch { stopEncoder(); }
          });
          if (packet) return {packet};
        } finally { sample.close(); }
      }
      return app.canvas.toDataURL('image/jpeg', 0.91).split(',')[1];
    }
  };
}

Object.assign(window, {programAvatar: programAvatar()});
