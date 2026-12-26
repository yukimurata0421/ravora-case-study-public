import { GlProgram, Shader, UniformGroup, type Texture, type TextureShader } from 'pixi.js';

const HAIR_LIGHT_VERT = `#version 300 es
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

const HAIR_LIGHT_FRAG = `#version 300 es
precision highp float;

in vec2 vUV;
in vec4 vColor;

uniform sampler2D uTexture;
uniform sampler2D uHairMap;

uniform vec3 uLightLocal;
uniform vec3 uViewLocal;
uniform vec3 uFillLocal;
uniform vec4 uHairParams; // x=strength, y=primarySpec, z=secondarySpec, w=rimStrength

out vec4 finalColor;

void main(void) {
  vec4 baseCol = texture(uTexture, vUV);
  if (baseCol.a < 0.004) {
    finalColor = vec4(0.0);
    return;
  }

  // PixiJS uploads textures premultiplied by alpha: unpremultiply before lighting math.
  vec3 rgb = clamp(baseCol.rgb / baseCol.a, 0.0, 1.0);

  if (uHairParams.x > 0.001) {
    vec4 hm = texture(uHairMap, vUV);
    float strand = hm.b;
    if (strand > 0.005) {
      vec2 nxy = hm.rg * 2.0 - 1.0;
      float nz = sqrt(max(0.08, 1.0 - dot(nxy, nxy)));
      vec3 N = normalize(vec3(nxy, nz));

      // Anisotropic hair strand tangent along vertical drape orthogonalized to head curvature N
      vec3 drapeDir = vec3(nxy.x * 0.18, -1.0, 0.0);
      vec3 T = normalize(drapeDir - N * dot(drapeDir, N));

      vec3 L = normalize(uLightLocal);
      vec3 V = normalize(uViewLocal);
      vec3 H = normalize(L + V);

      vec3 L2 = normalize(uFillLocal);
      vec3 H2 = normalize(L2 + V);

      float ndl = dot(N, L);
      float ndv = max(dot(N, V), 0.0);

      // Kajiya-Kay dual-lobe anisotropic specular (shifted along N by real hair strand ridges!)
      float shift = (strand - 0.5) * 0.34;
      vec3 T1 = normalize(T + N * (shift - 0.08));
      vec3 T2 = normalize(T + N * (shift + 0.14));

      float th1 = clamp(dot(T1, H), -1.0, 1.0);
      float sinTH1 = sqrt(max(0.0, 1.0 - th1 * th1));
      float th2 = clamp(dot(T2, H), -1.0, 1.0);
      float sinTH2 = sqrt(max(0.0, 1.0 - th2 * th2));

      float thFill = clamp(dot(T2, H2), -1.0, 1.0);
      float sinTHFill = sqrt(max(0.0, 1.0 - thFill * thFill));

      float litGate = smoothstep(0.02, 0.48, ndl);
      float ridgeCrisp = smoothstep(0.32, 0.78, strand);

      // Primary lobe: sharp, focused champagne-ivory angel-ring highlight band (keeps dark hair deep!)
      float spec1 = pow(sinTH1, 118.0) * litGate * ridgeCrisp * uHairParams.y;
      // Secondary lobe: restrained warm-mocha sheen closely hugging the primary band
      float spec2 = pow(sinTH2, 46.0) * smoothstep(-0.04, 0.42, ndl) * (0.25 + 0.75 * strand) * uHairParams.z;
      // Subtle fill specular from opposite side
      float specFill = pow(sinTHFill, 36.0) * smoothstep(0.05, 0.55, dot(N, L2)) * 0.08 * strand;

      // Directional Fresnel rim light along hair silhouette
      float rim = pow(1.0 - ndv, 3.2) * smoothstep(-0.08, 0.58, ndl) * uHairParams.w * (0.40 + 0.60 * strand);

      // Subtle directional diffuse shading modulation
      float diffMod = clamp(1.0 + (ndl - 0.36) * 0.07 * uHairParams.x, 0.93, 1.07);
      rgb = clamp(rgb * diffMod, 0.0, 1.0);

      vec3 primaryCol = vec3(1.00, 0.96, 0.93);   // crisp warm champagne-ivory angel-ring
      vec3 secondaryCol = vec3(0.68, 0.57, 0.53); // restrained warm-espresso colored sheen
      vec3 rimCol = vec3(1.00, 0.90, 0.80);       // warm room-lamp rim glow

      float k2 = clamp((spec2 + specFill) * uHairParams.x, 0.0, 0.22);
      float k1 = clamp(spec1 * uHairParams.x, 0.0, 0.46);
      float kRim = clamp(rim * uHairParams.x, 0.0, 0.24);

      rgb = mix(rgb, secondaryCol, k2);
      rgb = mix(rgb, primaryCol, k1);
      rgb = mix(rgb, rimCol, kRim);
    }
  }

  // Re-premultiply by alpha before applying container tint/alpha.
  finalColor = vec4(rgb * baseCol.a, baseCol.a) * vColor;
}
`;

let cachedProgram: GlProgram | null = null;

export function createHairLightingProgram(): GlProgram {
  if (!cachedProgram) {
    cachedProgram = GlProgram.from({
      vertex: HAIR_LIGHT_VERT,
      fragment: HAIR_LIGHT_FRAG,
      name: 'ray-hair-lighting-shader',
    });
  }
  return cachedProgram;
}

export function createSharedHairLightingUniforms(): UniformGroup {
  return new UniformGroup({
    uLightLocal: { value: new Float32Array([0.31, 0.41, 0.86]), type: 'vec3<f32>' },
    uViewLocal: { value: new Float32Array([0.0, 0.0, 1.0]), type: 'vec3<f32>' },
    uFillLocal: { value: new Float32Array([-0.36, 0.28, 0.89]), type: 'vec3<f32>' },
    uHairParams: { value: new Float32Array([1.0, 0.62, 0.44, 0.22]), type: 'vec4<f32>' },
  });
}

export function createHairLightingShader(
  baseTex: Texture,
  hairMapTex: Texture,
  sharedUniforms: UniformGroup,
  uvRect: [number, number, number, number],
): TextureShader {
  const glProgram = createHairLightingProgram();
  const rectUniforms = new UniformGroup({
    uUvRect: { value: new Float32Array(uvRect), type: 'vec4<f32>' },
  });
  const shader = new Shader({
    glProgram,
    resources: {
      uTexture: baseTex.source,
      uHairMap: hairMapTex.source,
      hairUniforms: sharedUniforms,
      uvRectUniforms: rectUniforms,
    },
  }) as TextureShader;
  shader.texture = baseTex;
  return shader;
}
