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
      nxy.y -= uMouthOpen * 0.14 * mask;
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

      float fresnel = 0.25 + 0.75 * pow(1.0 - ndv, 3.0);

      float broadSpec = pow(ndh, uGlossParams.z) * smoothstep(0.04, 0.42, ndl);
      float sharpSpec = pow(ndh, uGlossParams.w) * smoothstep(0.08, 0.48, ndl);
      float fillSpec = pow(max(dot(N, H2), 0.0), 18.0) * max(dot(N, L2), 0.0) * uGlossParams.y;

      float broadK = clamp((broadSpec * 0.56 * fresnel + fillSpec * 0.34) * mask * uGlossParams.x, 0.0, 0.48);
      float sharpK = clamp(sharpSpec * 0.92 * (0.45 + 0.55 * fresnel) * mask * uGlossParams.x, 0.0, 0.62);

      vec3 broadCol = vec3(1.0, 0.925, 0.941); // #ffecf0
      vec3 sharpCol = vec3(1.0, 0.980, 0.988); // #fffafc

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
