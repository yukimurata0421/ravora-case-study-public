import { GlProgram, Shader, UniformGroup, type Texture, type TextureShader } from 'pixi.js';

export {
  computeTorsoLocalLighting,
  evaluateLightingNaturalness,
  type LightingAuditInput,
  type LightingAuditResult,
  type TorsoLocalLighting,
} from './motion/bodyLightingMath';

const BODY_LIGHT_VERT = `#version 300 es
precision highp float;

in vec2 aPosition;
in vec2 aUV;

uniform mat3 uProjectionMatrix;
uniform mat3 uWorldTransformMatrix;
uniform vec4 uWorldColorAlpha;
uniform mat3 uTransformMatrix;
uniform vec4 uColor;
uniform vec4 uUvRect; // x=u0, y=v0, z=uw, w=vh inside full 864x1152 texture

out vec2 vUV;
out vec4 vColor;

void main(void) {
  vUV = uUvRect.xy + aUV * uUvRect.zw;
  mat3 mvp = uProjectionMatrix * uWorldTransformMatrix * uTransformMatrix;
  gl_Position = vec4((mvp * vec3(aPosition, 1.0)).xy, 0.0, 1.0);
  vColor = uColor * uWorldColorAlpha;
}
`;

const BODY_LIGHT_FRAG = `#version 300 es
precision highp float;

in vec2 vUV;
in vec4 vColor;

uniform sampler2D uTexture;
uniform sampler2D uLightMap;

uniform vec3 uLightLocal;
uniform vec3 uViewLocal;
uniform vec3 uFillLocal;
uniform vec3 uNeutralLight;
uniform vec4 uBodyParams; // x=strength, y=skinSpec, z=fabricSpec, w=skinHarmony
uniform vec4 uRimParams;  // x=rimStrength, y=breath, z=0, w=0

out vec4 finalColor;

void main(void) {
  vec4 baseCol = texture(uTexture, vUV);
  if (baseCol.a < 0.004) {
    finalColor = vec4(0.0);
    return;
  }

  // PixiJS uploads textures premultiplied by alpha: unpremultiply before lighting math.
  vec3 rgb = clamp(baseCol.rgb / baseCol.a, 0.0, 1.0);

  vec4 lm = texture(uLightMap, vUV);
  float isSkin = smoothstep(0.55, 0.72, lm.b);
  float isFabric = smoothstep(0.10, 0.22, lm.b) * (1.0 - isSkin);

  if ((isSkin + isFabric) > 0.005) {
    // 1) Shadowed skin-tone harmonization toward face ivory-peach (keeps highlights & ink untouched!)
    if (isSkin > 0.005 && uBodyParams.w > 0.001) {
      float lum = dot(rgb, vec3(0.299, 0.587, 0.114));
      float shadowW = 1.0 - smoothstep(0.62, 0.91, lum);
      rgb = clamp(rgb + vec3(0.022, 0.056, 0.052) * shadowW * isSkin * uBodyParams.w, 0.0, 1.0);
    }

    // 2) Wrapped directional diffuse shift + dual-material Blinn-Phong / Schlick Fresnel specular
    if (uBodyParams.x > 0.001) {
      vec2 nxy = lm.rg * 2.0 - 1.0;
      float nz = sqrt(max(0.08, 1.0 - dot(nxy, nxy)));
      vec3 N = normalize(vec3(nxy, nz));

      vec3 L = normalize(uLightLocal);
      vec3 L0 = normalize(uNeutralLight);
      vec3 V = normalize(uViewLocal);
      vec3 H = normalize(L + V);

      vec3 L2 = normalize(uFillLocal);
      vec3 H2 = normalize(L2 + V);

      float ndl = dot(N, L);
      float ndl0 = dot(N, L0);
      float ndh = max(dot(N, H), 0.0);
      float ndv = max(dot(N, V), 0.0);
      float ndh2 = max(dot(N, H2), 0.0);
      float ndl2 = max(dot(N, L2), 0.0);

      float diffuseMod = clamp(
        1.0 + (ndl - ndl0) * 0.11 * (isSkin * 0.85 + isFabric * 1.15) * uBodyParams.x,
        0.88,
        1.12
      );
      rgb = clamp(rgb * diffuseMod, 0.0, 1.0);

      float fresnel = 0.20 + 0.80 * pow(1.0 - ndv, 3.0);

      // Soft warm-ivory satin skin highlight (capped at 0.18 to avoid oily/plastic sheen)
      if (isSkin > 0.005) {
        float sSpec = pow(ndh, 24.0) * smoothstep(0.02, 0.48, ndl);
        float sFill = pow(ndh2, 18.0) * ndl2 * 0.25;
        float sRim = pow(1.0 - ndv, 3.2) * smoothstep(-0.08, 0.55, ndl) * uRimParams.x;
        float skinK = clamp(
          ((sSpec * fresnel + sFill) * uBodyParams.y + sRim * 0.55) * uBodyParams.x * isSkin,
          0.0,
          0.18
        );
        rgb = mix(rgb, vec3(1.0, 0.968, 0.945), skinK);
      }

      // Cool-silk sheen + directional Fresnel rim on dress & sheer sleeve (capped at 0.22)
      if (isFabric > 0.005) {
        float fSpec = pow(ndh, 14.0) * smoothstep(0.05, 0.50, ndl);
        float fFill = pow(ndh2, 14.0) * ndl2 * 0.22;
        float fRim = pow(1.0 - ndv, 2.8) * smoothstep(-0.12, 0.55, ndl) * uRimParams.x;
        float fabK = clamp(
          ((fSpec * fresnel + fFill) * uBodyParams.z + fRim * 0.72) * uBodyParams.x * isFabric,
          0.0,
          0.22
        );
        rgb = mix(rgb, vec3(0.88, 0.92, 1.0), fabK);
      }
    }
  }

  // Re-premultiply by alpha before applying container tint/alpha.
  finalColor = vec4(rgb * baseCol.a, baseCol.a) * vColor;
}
`;

let cachedProgram: GlProgram | null = null;

export function createBodyLightingProgram(): GlProgram {
  if (!cachedProgram) {
    cachedProgram = GlProgram.from({
      vertex: BODY_LIGHT_VERT,
      fragment: BODY_LIGHT_FRAG,
      name: 'ray-body-lighting-shader',
    });
  }
  return cachedProgram;
}

export function createSharedBodyLightingUniforms(): UniformGroup {
  return new UniformGroup({
    uLightLocal: { value: new Float32Array([0.31, 0.41, 0.86]), type: 'vec3<f32>' },
    uViewLocal: { value: new Float32Array([0.0, 0.0, 1.0]), type: 'vec3<f32>' },
    uFillLocal: { value: new Float32Array([-0.36, 0.28, 0.89]), type: 'vec3<f32>' },
    uNeutralLight: { value: new Float32Array([0.31, 0.41, 0.86]), type: 'vec3<f32>' },
    uBodyParams: { value: new Float32Array([1.0, 0.15, 0.15, 0.85]), type: 'vec4<f32>' },
    uRimParams: { value: new Float32Array([0.18, 0.0, 0.0, 0.0]), type: 'vec4<f32>' },
  });
}

export function createBodyLightingShader(
  baseTex: Texture,
  lightMapTex: Texture,
  sharedUniforms: UniformGroup,
  uvRect: [number, number, number, number],
): TextureShader {
  const glProgram = createBodyLightingProgram();
  const rectUniforms = new UniformGroup({
    uUvRect: { value: new Float32Array(uvRect), type: 'vec4<f32>' },
  });
  const shader = new Shader({
    glProgram,
    resources: {
      uTexture: baseTex.source,
      uLightMap: lightMapTex.source,
      bodyUniforms: sharedUniforms,
      uvRectUniforms: rectUniforms,
    },
  }) as TextureShader;
  shader.texture = baseTex;
  return shader;
}
