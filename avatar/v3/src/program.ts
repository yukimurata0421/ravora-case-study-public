// Ray V3 in the night room. The browser paints the whole 1920x1080 picture
// (wall, Ray, desk, light) so a camera move never separates her from the set.
// The program owns the clock; words are added later by room_overlay.py.
import 'pixi.js/unsafe-eval';
import { Application, Assets, Container, GlProgram, Mesh, MeshGeometry, RenderTexture, Shader, Sprite, Texture, UniformGroup } from 'pixi.js';
import { RayAvatarRig } from './rig';
import type { EmotionPresetName, ExplicitAvatarState, GazeMode } from './types';

type Pose = {
  preset: EmotionPresetName, intensity: number, yaw: number, pitch: number,
  roll: number, look_x: number, look_y: number, phrase: number,
  eye_open?: number, eye_smile?: number, brow_y?: number, brow_angle?: number,
  mouth_form?: number, blush?: number, transition_ms?: number,
  gaze: GazeMode, state: ExplicitAvatarState
};
type Shot = {board: 'note' | 'tier' | 'judge', letter: boolean};
// Corresponds to the pixels, even when the next camera command is already queued.
type Room = {tier: number, judge: number, letter: number, zoom: number, x: number, y: number};

const W = 1920, H = 1080, PORTRAIT = 1200;
// The close plates were rendered at 1.25x around this point of the wide view.
const ZOOM = 1.25, ORIGIN_X = 30, ORIGIN_Y = 50;
const CAMERA_FRAMES = 22, DISSOLVE_FRAMES = 12;
const RAY = {x: 60, y: 24, size: 960};

const VERT = `#version 300 es
precision highp float;
in vec2 aPosition; in vec2 aUV;
uniform mat3 uProjectionMatrix; uniform mat3 uWorldTransformMatrix; uniform mat3 uTransformMatrix;
out vec2 vUV;
void main(void) {
  vUV = aUV;
  gl_Position = vec4((uProjectionMatrix * uWorldTransformMatrix * uTransformMatrix * vec3(aPosition, 1.)).xy, 0., 1.);
}`;
// Lamp light wraps onto the edges that face it. Blurs read the portrait's mipmaps.
const LIGHT = `#version 300 es
precision highp float;
in vec2 vUV; uniform sampler2D uTexture; uniform float uShade; out vec4 finalColor;
const vec2 RING[6] = vec2[6](vec2(1.,0.),vec2(.5,.866),vec2(-.5,.866),vec2(-1.,0.),vec2(-.5,-.866),vec2(.5,-.866));
float edge(vec2 shift, float radius, float lod) {
  float total = 0.;
  for (int i = 0; i < 6; i++) {
    vec2 at = vUV + RING[i] * radius;
    total += max(0., textureLod(uTexture, at, lod).a - textureLod(uTexture, at + shift, lod).a);
  }
  return total / 6.;
}
void main(void) {
  vec4 ray = texture(uTexture, vUV);
  if (ray.a < .004) { finalColor = vec4(0.); return; }
  vec3 c = ray.rgb / ray.a;
  float light = edge(vec2(9., -2.) / 1200., 3. / 1200., 1.) * .42 + edge(vec2(32., -7.) / 1200., 13. / 1200., 3.5) * .20;
  c = 1. - (1. - c) * (1. - vec3(1., .70, .46) * light * ray.a);
  c *= (1. - uShade * smoothstep(.66, 1., vUV.y)) * vec3(1., .965, .965);
  finalColor = vec4(c * ray.a, ray.a);
}`;
const SHADOW = `#version 300 es
precision highp float;
in vec2 vUV; uniform sampler2D uTexture; uniform float uShade; out vec4 finalColor;
void main(void) {
  float a = textureLod(uTexture, vUV, 5.).a * .2;
  for (int i = 0; i < 8; i++) {
    float t = float(i) * .785398;
    a += textureLod(uTexture, vUV + vec2(cos(t), sin(t)) * .024, 5.).a * .1;
  }
  finalColor = vec4(0., 0., 0., a * .36);
}`;

async function programAvatar() {
  const app = new Application();
  await app.init({width: W, height: H, autoStart: false, preference: 'webgl',
    backgroundAlpha: 1, antialias: false, resolution: 1, preserveDrawingBuffer: true});
  const gl = (app.renderer as unknown as {gl: WebGLRenderingContext}).gl;
  // Keep the host console's same-origin worker policy.
  Assets.setPreferences({preferWorkers: false});
  const rig = await RayAvatarRig.create('/assets/parts_meta.json');
  const {width, height} = rig.meta.canvas;
  const scale = Math.min(PORTRAIT / width, PORTRAIT / height);
  rig.root.scale.set(scale);
  rig.root.position.set((PORTRAIT - width * scale) / 2, PORTRAIT - height * scale);
  const studio = new Container();
  studio.addChild(rig.root);
  const portrait = RenderTexture.create({width: PORTRAIT, height: PORTRAIT, antialias: true, autoGenerateMipmaps: true});

  const load = (name: string) => Assets.load<Texture>('/assets/room/' + name + '.png');
  const camera = new Container();
  app.stage.addChild(camera);
  const sprite = async (name: string, close = false, glow = false) => {
    const s = new Sprite(await load(name));
    if (close) { s.position.set(ORIGIN_X, ORIGIN_Y); s.scale.set(1 / ZOOM); }
    if (glow) s.blendMode = 'screen';
    return s;
  };
  // The two note images are different resolutions of the same wall.
  const walls: Record<string, Sprite> = {
    note: await sprite('bg_note'), close: await sprite('bg_close', true),
    tier: await sprite('bg_tier'), judge: await sprite('bg_judge')
  };
  camera.addChild(...Object.values(walls));

  const geometry = new MeshGeometry({
    positions: new Float32Array([0, 0, RAY.size, 0, RAY.size, RAY.size, 0, RAY.size]),
    uvs: new Float32Array([0, 0, 1, 0, 1, 1, 0, 1]), indices: new Uint32Array([0, 1, 2, 0, 2, 3])
  });
  const shades = new UniformGroup({uShade: {value: .2, type: 'f32'}});
  const layer = (fragment: string, name: string) => {
    const shader = new Shader({glProgram: GlProgram.from({vertex: VERT, fragment, name}),
      resources: {uTexture: portrait.source, uSampler: portrait.source.style, shades}});
    return new Mesh({geometry, shader: shader as any, texture: portrait});
  };
  const shadow = layer(SHADOW, 'ray-room-shadow'), ray = layer(LIGHT, 'ray-room-light');
  shadow.position.set(RAY.x - 14, RAY.y + 12);
  ray.position.set(RAY.x, RAY.y);
  camera.addChild(shadow, ray);

  // Foregrounds are transparent. Mix them additively off screen, otherwise the
  // desk would turn translucent halfway through a dissolve.
  const desks: Record<string, {plate: Sprite, glow: Sprite}> = {};
  for (const name of ['news', 'close', 'tier', 'comment']) {
    const close = name === 'close';
    desks[name] = {plate: await sprite('fg_' + name, close), glow: await sprite('fg_' + name + '_glow', close, true)};
  }
  const mixer = new Container(), mixed = RenderTexture.create({width: W, height: H});
  const desk = new Container(), mixedDesk = new Sprite(mixed), glows = new Container();
  camera.addChild(desk, glows);
  app.stage.addChild(mixedDesk);
  app.stage.setChildIndex(mixedDesk, 1);

  const weights: Record<string, number> = {note: 1, tier: 0, judge: 0};
  let settled = true;
  let cam = 1, deskNow = 'news', deskBefore = 'news', deskMix = 1, opened = false;
  const step = (value: number, target: number, amount: number) =>
    value < target ? Math.min(target, value + amount) : Math.max(target, value - amount);
  const ease = (t: number) => t * t * (3 - 2 * t);

  const arrange = (shot: Shot, frames: number) => {
    const close = shot.board === 'note' && !shot.letter;
    // The native close-up is a crop of the news set. Its lower edge is inside
    // the viewport throughout a zoom. Only swap in that sharper plate at rest.
    const wanted = shot.letter ? 'comment' : shot.board === 'tier' ? 'tier' : 'news';
    if (!opened) frames = 1e6;
    opened = true;
    cam = step(cam, close ? 1 : 0, frames / CAMERA_FRAMES);
    for (const name of Object.keys(weights)) {
      weights[name] = step(weights[name], name === shot.board ? 1 : 0, frames / DISSOLVE_FRAMES);
    }
    if (wanted !== deskNow) { deskBefore = deskNow; deskNow = wanted; deskMix = 0; }
    deskMix = Math.min(1, deskMix + frames / DISSOLVE_FRAMES);

    settled = deskMix === 1 && (cam === 0 || cam === 1) && Object.values(weights).every(v => v === 0 || v === 1);

    const c = ease(cam), zoom = 1 + (ZOOM - 1) * c;
    camera.scale.set(zoom);
    camera.position.set(-ORIGIN_X * ZOOM * c, -ORIGIN_Y * ZOOM * c);
    // Convert weights to source-over alpha in painting order. The lowest
    // participating wall is opaque, including during a reversed dissolve.
    let coverage = 0;
    walls[cam === 1 ? 'note' : 'close'].visible = false;
    for (const [name, value] of Object.entries(weights)) {
      const wall = walls[name === 'note' && cam === 1 ? 'close' : name];
      wall.visible = value > 0;
      if (!wall.visible) continue;
      const weight = ease(value);
      coverage += weight;
      wall.alpha = weight / coverage;
    }
    shades.uniforms.uShade = .20 - .10 * c;

    const blend = ease(deskMix), moving = deskMix < 1 && deskBefore !== deskNow;
    desk.removeChildren(); glows.removeChildren(); mixer.removeChildren();
    const parts: [string, number][] = moving ? [[deskBefore, 1 - blend], [deskNow, blend]] : [[deskNow, 1]];
    mixedDesk.visible = moving;
    for (const [name, alpha] of parts) {
      const {plate, glow} = desks[name === 'news' && cam === 1 ? 'close' : name];
      plate.alpha = glow.alpha = alpha;
      plate.blendMode = moving ? 'add' : 'normal';
      (moving ? mixer : desk).addChild(plate);
      glows.addChild(glow);
    }
    if (moving) {
      mixer.scale.copyFrom(camera.scale);
      mixer.position.copyFrom(camera.position);
      app.renderer.render({container: mixer, target: mixed, clear: true, clearColor: [0, 0, 0, 0]});
    }
    return {
      tier: ease(weights.tier) / coverage, judge: ease(weights.judge) / coverage,
      letter: parts.find(([name]) => name === 'comment')?.[1] ?? 0,
      zoom, x: camera.x, y: camera.y
    };
  };
  // The off-screen desk must sit below the glow, so the glow follows the camera on the stage.
  camera.removeChild(glows);
  app.stage.addChild(glows);

  const paint = (shot: Shot, frames: number) => {
    app.renderer.render({container: studio, target: portrait, clear: true, clearColor: [0, 0, 0, 0]});
    portrait.source.updateMipmaps();
    const room = arrange(shot, frames);
    glows.scale.copyFrom(camera.scale);
    glows.position.copyFrom(camera.position);
    app.render();
    gl.finish();
    return room;
  };
  for (const board of ['tier', 'judge', 'note'] as const) {
    for (const letter of [true, false]) {
      opened = false;  // Upload every plate before the first visible frame.
      paint({board, letter}, 1);
      await new Promise(requestAnimationFrame);
    }
  }
  opened = false;

  const info = gl.getExtension('WEBGL_debug_renderer_info');
  const gpu = String(gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
  // Software WebGL can block the event loop across two frame submissions.
  const encodeTimeout = /swiftshader|llvmpipe|software|softpipe/i.test(gpu) ? 10000 : 1000;
  let encoder: VideoEncoder | null = null;
  // Submit one frame while the program receives and decodes its predecessor.
  // The worker awaits each draw, so at most two encodes can be outstanding.
  const waiting = new Map<number, (data: string | null) => void>();
  let preceding: Promise<{packet: string, room: Room} | null> | null = null;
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

  let last = -1, previous = '', smileUntil = -1, moved = false;
  const timing = {rig: 0, paint: 0, encode: 0, frames: 0};
  return {
    renderer: 'ray-v3', gpu, timing, get compressed() { return !!encoder; },
    async draw(frame: number, fps: number, pose: Pose, open: number, form: number, round: number, shot: Shot, video = false) {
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
      for (let i = 0; i < Math.min(4, frames); i++) rig.update(1 / fps);
      last = frame;
      const rigged = performance.now();
      const room = paint(shot, frames);
      const painted = performance.now();
      timing.rig += rigged - began; timing.paint += painted - rigged; timing.frames++;
      if (video && encoder) {
        const timestamp = Math.round(frame * 1e6 / fps);
        const sample = new VideoFrame(app.canvas, {timestamp});
        const prior = preceding;
        try {
          preceding = new Promise(resolve => {
            const timer = setTimeout(stopEncoder, encodeTimeout);
            waiting.set(timestamp, data => {
              waiting.delete(timestamp);
              clearTimeout(timer);
              resolve(data ? {packet: data, room} : null);
            });
            // The realtime encoder may leave specks of the previous set in still areas.
            try { encoder!.encode(sample, {keyFrame: moved && settled}); } catch { stopEncoder(); }
            moved = !settled;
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
      return {jpeg: app.canvas.toDataURL('image/jpeg', 0.93).split(',')[1], room};
    }
  };
}

Object.assign(window, {programAvatar: programAvatar()});
