import { GlProgram, Shader, UniformGroup, type Texture, type TextureShader } from 'pixi.js';

export { computeHeadLocalLighting, type HeadLocalLighting } from './motion/lipLighting';

const LIP_GLOSS_VERT = `#version 300 es
precision highp float;

in vec2 aPosition;
in vec2 aUV;

uniform mat3 uProjectionMatrix;
uniform mat3 uWorldTransformMatrix;
uniform vec4 uWorldColorAlpha;
uniform mat3 uTransformMatrix;
uniform vec4 uColor;

out vec2 vUV;
out vec4 vColor;

void main(void) {
  vUV = aUV;
  mat3 mvp = uProjectionMatrix * uWorldTransformMatrix * uTransformMatrix;
  gl_Position = vec4((mvp * vec3(aPosition, 1.0)).xy, 0.0, 1.0);
  vColor = uColor * uWorldColorAlpha;
}
`;

const LIP_GLOSS_FRAG = `#version 300 es
precision highp float;

in vec2 vUV;
in vec4 vColor;

uniform sampler2D uTexture;
uniform sampler2D uLipMap;

uniform vec3 uLightLocal;
uniform vec3 uViewLocal;
uniform vec3 uFillLocal;
uniform vec4 uGlossParams; // x=strength, y=fillStrength, z=shininessBroad, w=shininessSharp
uniform float uMouthOpen;
uniform vec4 uMouthShape;  // x=mouthOpen, y=mouthForm, z=mouthO, w=0

out vec4 finalColor;

void main(void) {
  vec4 baseCol = texture(uTexture, vUV);
  if (baseCol.a < 0.004) {
    finalColor = vec4(0.0);
    return;
  }

  // PixiJS uploads textures premultiplied by alpha: unpremultiply before lighting math.
  vec3 rgb = clamp(baseCol.rgb / baseCol.a, 0.0, 1.0);

  if (uGlossParams.x > 0.001) {
    vec4 lm = texture(uLipMap, vUV);
    float mask = lm.b;
    if (mask > 0.005) {
      vec2 nxy = lm.rg * 2.0 - 1.0;
      // Dynamic lip-surface normal roll driven by actual mouth articulation:
      // - Lower lip rolls outward/downward as mouth opens; upper lip tilts slightly up
      // - Smiling (mouthForm > 0) stretches horizontal curvature; O-shape puckers lip inward
      float mOpen = max(uMouthOpen, uMouthShape.x);
      float mForm = uMouthShape.y;
      float mO = uMouthShape.z;
      float lowerLipW = smoothstep(0.42, 0.62, vUV.y);
      float upperLipW = 1.0 - lowerLipW;
      float ux = (vUV.x - 0.5) * 2.0;

      nxy.y += (-0.38 * lowerLipW + 0.16 * upperLipW) * mOpen * mask;
      nxy.y += (0.14 * mO - 0.08 * max(0.0, mForm)) * lowerLipW * mask;
      nxy.x += ux * (-0.16 * max(0.0, mForm) + 0.24 * mO) * mask;
      nxy = clamp(nxy, vec2(-0.92), vec2(0.92));
      float nz = sqrt(max(0.05, 1.0 - dot(nxy, nxy)));
      vec3 N = normalize(vec3(nxy, nz));

      vec3 L = normalize(uLightLocal);
      vec3 V = normalize(uViewLocal);
      vec3 H = normalize(L + V);

      vec3 L2 = normalize(uFillLocal);
      vec3 H2 = normalize(L2 + V);

      float ndh = max(dot(N, H), 0.0);
      float ndl = max(dot(N, L), 0.0);
      float ndv = max(dot(N, V), 0.0);

      float fresnel = 0.30 + 0.70 * pow(1.0 - ndv, 2.6);

      float broadSpec = pow(ndh, uGlossParams.z) * smoothstep(0.03, 0.38, ndl);
      float sharpSpec = pow(ndh, uGlossParams.w) * smoothstep(0.06, 0.44, ndl);
      float fillSpec = pow(max(dot(N, H2), 0.0), 20.0) * max(dot(N, L2), 0.0) * uGlossParams.y;
      // Wet clear-coat edge sheen along lower-lip curve
      float rimGlint = pow(1.0 - ndv, 3.2) * smoothstep(0.0, 0.55, ndl) * 0.22;

      float broadK = clamp((broadSpec * 0.62 * fresnel + fillSpec * 0.38 + rimGlint) * mask * uGlossParams.x, 0.0, 0.54);
      float sharpK = clamp(sharpSpec * 1.12 * (0.48 + 0.52 * fresnel) * mask * uGlossParams.x, 0.0, 0.74);

      vec3 broadCol = vec3(1.0, 0.915, 0.935); // translucent rose-gloss bounce
      vec3 sharpCol = vec3(1.0, 0.990, 0.995); // crisp wet glass highlight

      rgb = mix(rgb, broadCol, broadK);
      rgb = mix(rgb, sharpCol, sharpK);
    }
  }

  // Re-premultiply by alpha before applying container tint/alpha.
  finalColor = vec4(rgb * baseCol.a, baseCol.a) * vColor;
}
`;

let cachedProgram: GlProgram | null = null;

export function createLipGlossProgram(): GlProgram {
  if (!cachedProgram) {
    cachedProgram = GlProgram.from({
      vertex: LIP_GLOSS_VERT,
      fragment: LIP_GLOSS_FRAG,
      name: 'ray-lip-gloss-shader',
    });
  }
  return cachedProgram;
}

export function createSharedLipGlossUniforms(): UniformGroup {
  return new UniformGroup({
    uLightLocal: { value: new Float32Array([0.31, 0.41, 0.86]), type: 'vec3<f32>' },
    uViewLocal: { value: new Float32Array([0.0, 0.0, 1.0]), type: 'vec3<f32>' },
    uFillLocal: { value: new Float32Array([-0.36, 0.28, 0.89]), type: 'vec3<f32>' },
    uGlossParams: { value: new Float32Array([1.0, 0.28, 22.0, 105.0]), type: 'vec4<f32>' },
    uMouthOpen: { value: 0.0, type: 'f32' },
    uMouthShape: { value: new Float32Array([0.0, 0.0, 0.0, 0.0]), type: 'vec4<f32>' },
  });
}

export function createMouthLipGlossShader(
  baseTex: Texture,
  lipMapTex: Texture,
  sharedUniforms: UniformGroup,
): TextureShader {
  const glProgram = createLipGlossProgram();
  const shader = new Shader({
    glProgram,
    resources: {
      uTexture: baseTex.source,
      uLipMap: lipMapTex.source,
      glossUniforms: sharedUniforms,
    },
  }) as TextureShader;
  shader.texture = baseTex;
  return shader;
}
