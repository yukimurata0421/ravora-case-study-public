"""一つの発話を直列処理する Irodori v5 2ステップ専用の重みの共有。"""


class StudioWeights:
    """生成器の連続領域をテキスト処理とデコーダーにも貸す。

    各層の演算精度は維持する。同じCUDAストリームで、テキスト→生成→復元の
    順に推論する専用ワーカーでだけ使用し、発話を並行実行しないこと。
    """

    def __init__(self, area, model):
        import torch

        if (area.device.type != 'cuda' or area.dtype != torch.float16
                or area.ndim != 1 or not area.is_contiguous() or model.training):
            raise ValueError('INVALID_IRODORI_WORKSPACE')
        self.area = area
        self.stream = torch.cuda.current_stream(area.device)
        self.mode = 'generate'
        self._generation = None
        inputs = (model.pretrained_text_backbone, model.duration_predictor)
        if any(layer is None or layer.training for layer in inputs):
            raise ValueError('INVALID_IRODORI_INPUT_LAYERS')
        self._text = self._bind(torch.nn.ModuleList(inputs).eval(), torch.float16)
        self._decoder = None
        self._save_generation(self._text.numel())
        self._swap('text')
        # 生成器が最初に条件を参照するときだけ重みを入れ替える。
        original = model.project_context

        def context(*args, **kwargs):
            self._swap('generate')
            return original(*args, **kwargs)

        model.project_context = context
        for layer in inputs:
            layer.register_forward_pre_hook(lambda *_: self._require('text'))
        model.blocks[0].register_forward_pre_hook(lambda *_: self._require('generate'))

    def _require(self, mode):
        if self.mode != mode:
            raise RuntimeError('IRODORI_WEIGHT_ORDER')

    def _bind(self, module, dtype):
        import torch

        if module.training:
            raise ValueError('IRODORI_INFERENCE_ONLY')
        params = list(module.parameters())
        offsets = [0]
        for p in params:
            if p.device.type != 'cpu' or not p.is_floating_point():
                raise ValueError('INVALID_IRODORI_WEIGHTS')
            offsets.append(offsets[-1] + (p.numel()+127)//128*128)
        region = self.area.view(dtype)
        if not params or offsets[-1] > region.numel():
            raise ValueError('IRODORI_WORKSPACE_TOO_SMALL')
        cpu = torch.zeros(offsets[-1], dtype=dtype, pin_memory=True)
        for p, start in zip(params, offsets):
            end = start + p.numel()
            cpu[start:end].copy_(p.detach().reshape(-1))
            p.data = region[start:end].view(p.shape)
        module.to(device=self.area.device)
        return cpu.view(self.area.dtype)

    def _save_generation(self, size):
        import torch
        self._generation = torch.empty(size, dtype=self.area.dtype, pin_memory=True)
        self._generation.copy_(self.area[:size])

    def install_decoder(self, codec):
        import torch

        self._require('text')
        if self._decoder is not None:
            raise RuntimeError('IRODORI_DECODER_ALREADY_BOUND')
        self._decoder = self._bind(codec, torch.float32)
        if self._decoder.numel() > self._generation.numel():
            self._swap('generate')
            self._save_generation(self._decoder.numel())
            self._swap('text')
        codec.blocks[0].register_forward_pre_hook(lambda *_: self._require('decode'))

    def _swap(self, requested):
        import torch

        if torch.cuda.current_stream(self.area.device) != self.stream:
            raise RuntimeError('IRODORI_WRONG_STREAM')
        if self.mode == requested:
            return
        weights = {'generate': self._generation, 'text': self._text, 'decode': self._decoder}
        source = weights[requested]
        if source is None:
            raise RuntimeError('IRODORI_UNBOUND_WEIGHTS')
        # どちらも生成器より小さい。片方だけに上書きされた末尾も生成前に復元する。
        self.area[:source.numel()].copy_(source, non_blocking=True)
        self.mode = requested

    def text(self):
        self._swap('text')

    def decode(self):
        self._require('generate')
        self._swap('decode')
