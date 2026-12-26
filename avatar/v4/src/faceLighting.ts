import { GlProgram, Shader, UniformGroup, type Texture, type TextureShader } from 'pixi.js';

const FACE_LIGHT_VERT = `#version 300 es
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

const FACE_LIGHT_FRAG = `#version 300 es
precision highp float;

in vec2 vUV;
in vec4 vColor;

uniform sampler2D uTexture;
uniform sampler2D uFaceMap;

uniform vec3 uLightLocal;
uniform vec3 uViewLocal;
uniform vec3 uFillLocal;
uniform vec4 uFaceParams; // x=strength (0..1.5), y=sssStrength, z=specStrength, w=rimStrength

out vec4 finalColor;

void main(void) {
  vec4 baseCol = texture(uTexture, vUV);
  if (baseCol.a < 0.004) {
    finalColor = vec4(0.0);
    return;
  }

  // PixiJS uploads textures premultiplied by alpha: unpremultiply before lighting math.
  vec3 rgb = clamp(baseCol.rgb / baseCol.a, 0.0, 1.0);

  if (uFaceParams.x > 0.001) {
    vec4 fm = texture(uFaceMap, vUV);
    float skinMask = fm.b;
    if (skinMask > 0.005) {
      vec2 nxy = fm.rg * 2.0 - 1.0;
      float nz = sqrt(max(0.08, 1.0 - dot(nxy, nxy)));
      vec3 N = normalize(vec3(nxy, nz));

      vec3 L = normalize(uLightLocal);
      vec3 V = normalize(uViewLocal);
      vec3 H = normalize(L + V);

      vec3 L2 = normalize(uFillLocal);
      vec3 H2 = normalize(L2 + V);

      float ndl = dot(N, L);
      float ndh = max(dot(N, H), 0.0);
      float ndv = max(dot(N, V), 0.0);
      float ndh2 = max(dot(N, H2), 0.0);

      float str = uFaceParams.x * skinMask;

      // 1) 3-Point Composite Sculptural Shading:
      //    (a) Angled Key Light (Rembrandt sculptural depth along cheeks, temples & jawline)
      float wrapNdl = clamp((ndl + 0.42) / 1.42, 0.0, 1.0);
      float shadowAmt = pow(1.0 - wrapNdl, 1.42);
      vec3 shadowTint = vec3(0.860, 0.768, 0.792);
      rgb = mix(rgb, rgb * shadowTint, clamp(shadowAmt * 0.64 * str, 0.0, 0.56));

      //    (b) Soft Front-Opposite Fill Bounce (prevents shaded cheek from going muddy even at -50..-60 deg!)
      vec3 Lfill = normalize(vec3(-L.x * 0.42, 0.16, 0.94));
      float ndlFill = max(dot(N, Lfill), 0.0);
      float fillLift = ndlFill * shadowAmt * 0.14 * str;
      rgb = clamp(rgb + vec3(0.98, 0.90, 0.88) * fillLift, 0.0, 1.0);

      // 2) Subsurface Scattering (SSS) warm peach-coral terminator glow
      float sssBand = exp(-pow((ndl - 0.16) / 0.34, 2.0)) * smoothstep(-0.25, 0.18, ndl);
      vec3 sssCol = vec3(1.00, 0.73, 0.69);
      rgb = mix(rgb, sssCol, clamp(sssBand * 0.14 * uFaceParams.y * str, 0.0, 0.18));

      // 3) Realtime light-coupled nose cast shadow (shifts smoothly to the side opposite uLightLocal!)
      //    Measured nose tip in 864x1152 UV space: (431.5/864, 466/1152) = (0.4994, 0.4045)
      vec2 pxPos = vUV * vec2(864.0, 1152.0);
      vec2 noseTip = vec2(431.5, 466.0);
      // Light +X is right, +Y is UP (image -Y), so cast shadow shifts toward (-L.x, +L.y)
      vec2 shCenter = noseTip + vec2(-L.x * 11.5, L.y * 7.5 + 3.0);
      vec2 dSh = (pxPos - shCenter) / vec2(12.5, 11.0);
      float noseCast = exp(-dot(dSh, dSh) * 1.35) * smoothstep(0.05, 0.45, length(L.xy));
      rgb = mix(rgb, rgb * vec3(0.86, 0.74, 0.74), clamp(noseCast * 0.42 * str, 0.0, 0.36));

      // 4) Soft satin cheek/forehead/chin specular + crisp plump nose-tip highlight dot!
      float fresnel = 0.28 + 0.72 * pow(1.0 - ndv, 2.8);
      float satinSpec = pow(ndh, 24.0) * smoothstep(0.04, 0.48, ndl) * fresnel;
      float fillSpec = pow(ndh2, 18.0) * max(dot(N, L2), 0.0) * 0.22;

      // Plump specular catchlight on nose tip shifting slightly toward the key light
      vec2 hlCenter = noseTip + vec2(L.x * 4.5, -L.y * 4.0 - 2.0);
      vec2 dHl = (pxPos - hlCenter) / vec2(7.0, 6.0);
      float noseDot = exp(-dot(dHl, dHl) * 1.65) * smoothstep(0.05, 0.45, ndl);

      float specK = clamp(
        (satinSpec * 0.26 + fillSpec * 0.14 + noseDot * 0.42) * uFaceParams.z * str,
        0.0,
        0.44
      );
      vec3 specCol = vec3(1.00, 0.975, 0.955);
      rgb = mix(rgb, specCol, specK);

      // 5) Dual-Color 3-Point Rim Lights:
      //    (a) Warm key-side Fresnel rim
      float rimWarm = pow(1.0 - ndv, 3.0) * smoothstep(-0.18, 0.55, ndl) * uFaceParams.w;
      float rimWarmK = clamp(rimWarm * 0.26 * str, 0.0, 0.22);
      rgb = mix(rgb, vec3(1.00, 0.94, 0.89), rimWarmK);

      //    (b) Opposite-side Cool City-Night Rim (carves out the shadow-side cheek/jawline!)
      vec3 Lcool = normalize(vec3(-L.x * 1.15, 0.32, 0.18));
      float ndlCool = max(dot(N, Lcool), 0.0);
      float rimCool = pow(1.0 - ndv, 2.6) * smoothstep(0.05, 0.65, ndlCool) * uFaceParams.w;
      float rimCoolK = clamp(rimCool * 0.32 * str, 0.0, 0.24);
      rgb = mix(rgb, vec3(0.84, 0.92, 1.00), rimCoolK);
    }
  }

  // Re-premultiply by alpha before applying container tint/alpha.
  finalColor = vec4(rgb * baseCol.a, baseCol.a) * vColor;
}
`;

let cachedProgram: GlProgram | null = null;

export function createFaceLightingProgram(): GlProgram {
  if (!cachedProgram) {
    cachedProgram = GlProgram.from({
      vertex: FACE_LIGHT_VERT,
      fragment: FACE_LIGHT_FRAG,
      name: 'ray-face-lighting-shader',
    });
  }
  return cachedProgram;
}

export function createSharedFaceLightingUniforms(): UniformGroup {
  return new UniformGroup({
    uLightLocal: { value: new Float32Array([0.31, 0.41, 0.86]), type: 'vec3<f32>' },
    uViewLocal: { value: new Float32Array([0.0, 0.0, 1.0]), type: 'vec3<f32>' },
    uFillLocal: { value: new Float32Array([-0.36, 0.28, 0.89]), type: 'vec3<f32>' },
    uFaceParams: { value: new Float32Array([0.85, 1.0, 1.0, 0.85]), type: 'vec4<f32>' },
  });
}

export function createFaceLightingShader(
  baseTex: Texture,
  faceMapTex: Texture,
  sharedUniforms: UniformGroup,
  uvRect: [number, number, number, number],
): TextureShader {
  const glProgram = createFaceLightingProgram();
  const rectUniforms = new UniformGroup({
    uUvRect: { value: new Float32Array(uvRect), type: 'vec4<f32>' },
  });
  const shader = new Shader({
    glProgram,
    resources: {
      uTexture: baseTex.source,
      uFaceMap: faceMapTex.source,
      faceUniforms: sharedUniforms,
      uvRectUniforms: rectUniforms,
    },
  }) as TextureShader;
  shader.texture = baseTex;
  return shader;
}
