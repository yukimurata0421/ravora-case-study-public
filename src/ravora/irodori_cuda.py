"""Irodori v5 Small PDD 2step の常駐推論。専用プロセスの単一 CUDA ストリームで使う。"""
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
import gc
from pathlib import Path
from types import SimpleNamespace

import torch

from ravora.irodori_audio import StudioAudio
from ravora.irodori_decode import preview_at, studio_tiles
from ravora.irodori_voice import CAPTIONS, synthesis_options
from ravora.irodori_weights import StudioWeights

REFERENCE = 'models/pre.pt'
MODEL = 'models/voice/model.safetensors'


def options(text, acting):
    return synthesis_options(text, acting, preset='studio', reference_latent=REFERENCE)


def _cuda(tensor):
    if not torch.is_tensor(tensor):
        return tensor
    dtype = torch.float16 if tensor.is_floating_point() else tensor.dtype
    return tensor.to(device='cuda', dtype=dtype)


@torch.inference_mode()
def _pdd(model, conditions, latent_mask, *, initial_noise, use_context_kv_cache=True, **_):
    # PDD の各ステップには専用の出力がある。通常の CFG と重ねない。
    conditions = replace(conditions, **{k: _cuda(v) for k, v in vars(conditions).items()})
    mask = _cuda(latent_mask)
    x = _cuda(initial_noise).float()
    kv = model.project_context(conditions) if use_context_kv_cache else None
    times = torch.tensor([1., 2 ** -.5, 0.], dtype=torch.float32, device=x.device)
    for step in range(2):
        t = times[step].expand(x.shape[0]).half()
        out = model.velocity(x.half(), t, conditions, mask, context_kv=kv)
        velocity = out.reshape(*x.shape[:2], 2, x.shape[2])[:, :, step].float()
        x = x + (times[step + 1] - times[step]) * velocity
    return x.half()


def _runtime(codec):
    from irodori_tts import checkpoint, generation, inference_runtime

    class PDDModel(checkpoint.TextToLatentRFDiT):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            head = self.out_proj
            self.out_proj = torch.nn.Linear(head.in_features, 2 * head.out_features)

    initial = generation.draw_initial_noise

    def draw(seed, shape, *, device, dtype):
        # 試聴時と同じシードからの初期値。推論・復元はすべて CUDA。
        noise, rng, detail = initial(seed, shape, device=torch.device('cpu'), dtype=torch.float32)
        return noise.to(device=device, dtype=dtype), rng, detail

    checkpoint.TextToLatentRFDiT = PDDModel
    generation.draw_initial_noise = draw
    generation.sample_euler_rf_cfg = _pdd
    inference_runtime.DACVAECodec.load = staticmethod(lambda **_: codec)
    key = inference_runtime.RuntimeKey(checkpoint=str(Path(MODEL).resolve()),
                                       model_device='cpu', codec_device='cuda')
    return inference_runtime.InferenceRuntime.from_key(key)


def _cuda_group(modules):
    params = [p for layer in modules for p in layer.parameters()]
    offsets = [0]
    for p in params:
        offsets.append(offsets[-1] + ((p.numel() + 255) // 256) * 256)
    flat = torch.empty(offsets[-1], device='cuda', dtype=torch.float16)
    for p, pos in zip(params, offsets):
        dst = flat[pos:pos+p.numel()].view(p.shape)
        dst.copy_(p.detach().half())
        p.data = dst
    for module in modules:
        module.cuda()
    return flat


@torch.inference_mode()
def _fixed_conditions(rt):
    """変化しない10演技と合成参照を符号化してから、大きい層を手放す。"""
    from irodori_tts.tokenizer import encode_strict
    model = rt.model
    layers = [getattr(model, name) for name in (
        'caption_encoder', 'style_encoder', 'pretrained_caption_backbone',
        'speaker_encoder', 'speaker_norm', 'prefix_encoder', 'prefix_norm')]
    _cuda_group(layers)
    encode = model._encode_tokens
    fixed = {}

    def key(proj, ids, masks):
        return id(proj), tuple(ids[0].tolist()), tuple(masks[0].tolist())

    styles = dict.fromkeys(options('テスト。', a)['style_caption'] for a in CAPTIONS)
    for name, values, proj in [('Voice', [''], model.caption_encoder), ('Style', styles, model.style_encoder)]:
        for text in values:
            ids, mask = encode_strict(rt.caption_tokenizer, [name+': '+text], 256, name)
            if not text:
                mask.zero_()
            value = encode(proj, model.pretrained_caption_backbone, ids.cuda(), mask.cuda())
            if not value.isfinite().all():
                raise ValueError('INVALID_STUDIO_STYLE')
            fixed[key(proj, ids, mask)] = value
    ref = torch.load(REFERENCE, map_location='cpu', weights_only=True).to('cuda', torch.float16)
    if ref.shape[0] != 1 or ref.shape[2] != 32 or not 60 <= ref.shape[1] < 750 or not ref.isfinite().all():
        raise ValueError('INVALID_STUDIO_REFERENCE')
    spec = dict(ref_latent=ref, ref_mask=torch.ones(1, ref.shape[1], device='cuda', dtype=torch.bool))
    speaker = model._encode_speaker(spec, torch.empty(1, 1, model.cfg.text_dim, device='cuda', dtype=torch.float16))
    prefix = model.encode_prefix(torch.zeros(1, 1, model.cfg.latent_dim, device='cuda', dtype=torch.float16),
                                 torch.zeros(1, 1, device='cuda', dtype=torch.bool))
    if not speaker[1].any() or not speaker[0].isfinite().all() or prefix[1].any():
        raise ValueError('INVALID_STUDIO_CONDITIONS')

    def speaker_only(batch, text):
        if (batch.get('speaker_state_override') is not None or batch['voice_mask'].any()
                or not batch['ref_mask'].all() or not torch.equal(batch['ref_latent'], ref)):
            raise ValueError('STUDIO_REFERENCE_MISMATCH')
        return speaker

    def no_prefix(latent, mask):
        if mask.any():
            raise ValueError('STUDIO_PREFIX_UNSUPPORTED')
        return prefix

    def lookup(proj, backbone, ids, masks):
        if backbone is model.pretrained_caption_backbone:
            return fixed[key(proj, ids, masks)]
        return encode(proj, backbone, ids, masks)

    model._encode_speaker = speaker_only
    model.encode_prefix = no_prefix
    model._encode_tokens = lookup
    for layer in layers:
        layer.to('meta')


def _prepare(rt, observations):
    model = rt.model
    rt.model_device = torch.device('cuda')
    rt._model_dtype = torch.float16

    def record(name):
        def note(module, inputs, out):
            value = out[0] if isinstance(out, (tuple, list)) else out
            observations.setdefault(name, []).append(value.device.type)
        return note

    model.pretrained_text_backbone.register_forward_hook(record('text'))
    model.duration_predictor.register_forward_hook(record('duration'))
    model.out_proj.register_forward_hook(record('dit'))
    _fixed_conditions(rt)
    gc.collect()
    torch.cuda.empty_cache()
    work = ['in_proj', 'out_norm', 'out_proj', 'cond_module', 'blocks',
            'text_encoder', 'text_norm', 'caption_norm', 'style_norm']
    weights = StudioWeights(_cuda_group([getattr(model, n) for n in work]), model)
    original = model.encode_conditions
    cache = {}

    def encode(*args, **kwargs):
        # 長さの予測と発声に同じ条件を使う。次の依頼には引き継がない。
        batch = args[0] if args else kwargs
        inputs = {k: v for k, v in batch.items() if torch.is_tensor(v) and not k.endswith('_drop')}
        if inputs.keys() == cache.keys()-{'out'} and all(torch.equal(v, cache[k]) for k, v in inputs.items()):
            return cache['out']
        out = original(*args, **kwargs)
        cache.clear()
        cache.update(inputs, out=out)
        return out
    model.encode_conditions = encode
    return cache, weights


class StudioEngine:
    sample_rate = 48000
    latent_dim = 32
    model = SimpleNamespace(hop_length=1920)

    def __init__(self):
        from ravora.irodori_codec import decoder
        torch.set_num_threads(6)
        torch.set_num_interop_threads(1)
        torch.cuda.set_per_process_memory_fraction(.121)
        torch.backends.cudnn.benchmark = False
        self.observed = {}
        self.core = _runtime(self)
        self.cache, self.weights = _prepare(self.core, self.observed)
        self.codec = decoder()
        self.weights.install_decoder(self.codec)
        original = self.core._decode_candidates

        def preview(plan, latents):
            self.keep = None
            if not self.core.watermarker.ready and len(latents) == 1 and not len(plan.history_latent):
                self.keep = int(self.core._kept_samples(plan, latents[0]))
            return original(plan, latents)

        self.core._decode_candidates = preview
        self.dsp = ThreadPoolExecutor(1, thread_name_prefix='studio')

    def close(self):
        self.dsp.shutdown(wait=True)

    def _produce(self, wav, final):
        pcm, native = self.effect.push(wav, final=final)
        self.emit(pcm, native)

    @torch.inference_mode()
    def decode_latent(self, latent):
        torch.cuda.synchronize()
        self.weights.decode()
        z = latent.transpose(1, 2).contiguous().to('cuda', dtype=torch.float32)
        parts = []
        frames = 0
        for segment in studio_tiles(self.codec, z, frames=9):
            if not segment.is_cuda:
                raise RuntimeError('IRODORI_DECODER_CUDA_REQUIRED')
            self.observed['decoder'] = ['cuda']
            parts.append(segment.cpu())
            frames += segment.numel() // 1920
            if self.keep is not None and preview_at(frames, self.keep):
                prefix = torch.cat(parts, dim=-1).flatten().numpy()
                self.pending.append(self.dsp.submit(self._produce, prefix, False))
            for task in self.pending:
                if task.done():
                    task.result()
        self.weights.text()
        return torch.cat(parts, dim=-1)

    def render(self, text, acting, emit, *, pace=1.):
        from irodori_tts.inference_runtime import SamplingRequest
        self.pending = []
        self.effect = StudioAudio(acting)
        self.emit = emit
        self.weights.text()
        self.observed.clear()
        params = options(text, acting)
        params['duration_scale'] /= pace
        request = SamplingRequest(**params)
        try:
            with torch.inference_mode():
                output = self.core.synthesize(request)
            torch.cuda.synchronize()
            audio = output.audio.flatten().float().cpu().numpy()
            for key, sizes in {'text': (1, 2), 'duration': (1,), 'dit': (2,), 'decoder': (1,)}.items():
                seen = self.observed.get(key, ())
                if len(seen) not in sizes or set(seen) != {'cuda'}:
                    raise RuntimeError('IRODORI_CUDA_REQUIRED')
            if self.keep is not None and len(audio) != self.keep:
                raise RuntimeError('IRODORI_LENGTH')
            self.pending.append(self.dsp.submit(self._produce, audio, True))
        finally:
            wait(self.pending)
            self.emit = self.effect = None
            self.cache.clear()
            self.weights.text()
        for task in self.pending:
            task.result()
