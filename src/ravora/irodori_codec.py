"""試聴版と同じ Semantic DACVAE オリジナル 48 kHz 復元器。"""
import torch
from torch import nn


class Snake(nn.Module):
    def __init__(self, channels):
        super().__init__()
        self.alpha = nn.Parameter(torch.ones(1, channels, 1))

    def forward(self, x):
        return x + (self.alpha + 1e-9).reciprocal() * torch.sin(self.alpha * x).square()


class Residual(nn.Module):
    def __init__(self, channels, dilation):
        super().__init__()
        self.layers = nn.Sequential(
            Snake(channels),
            nn.Conv1d(channels, channels, 7, padding=3 * dilation, dilation=dilation),
            Snake(channels),
            nn.Conv1d(channels, channels, 1),
        )

    def forward(self, x):
        return x + self.layers(x)


class Decoder(nn.Module):
    """(batch, 32, frames) latent -> (batch, 1, frames * hop) waveform."""

    def __init__(self, width=1536):
        super().__init__()
        self.projection = nn.Conv1d(32, 1024, 1)
        self.intro = nn.Conv1d(1024, width, 7, padding=3)
        self.blocks = nn.ModuleList()
        for i, stride in enumerate((12, 10, 8, 2)):
            before, after = width // 2**i, width // 2 ** (i + 1)
            self.blocks.append(
                nn.Sequential(
                    Snake(before),
                    nn.ConvTranspose1d(
                        before, after, 2 * stride, stride=stride, padding=stride // 2
                    ),
                    *(Residual(after, d) for d in (1, 3, 9)),
                )
            )
        last = width // 16
        self.post = nn.Sequential(Snake(last), nn.Conv1d(last, 1, 7, padding=3), nn.Tanh())

    def forward(self, latent):
        x = self.intro(self.projection(latent))
        for block in self.blocks:
            x = block(x)
        return self.post(x)


def decoder():
    weights = torch.load('models/decoder/weights.pth', map_location='cpu', weights_only=True)['state_dict']
    net = Decoder()
    names = {'projection': 'quantizer.out_proj', 'intro': 'decoder.model.0',
             'post': 'decoder.wm_model.encoder_block.pre'}
    for block in range(4):
        for layer, original in enumerate([0, 1, 4, 5, 8]):
            target = f'blocks.{block}.{layer}' + ('.layers' if layer > 1 else '')
            names[target] = f'decoder.model.{block+1}.block.{original}' + ('.block' if layer > 1 else '')
    out = {}
    for key in net.state_dict():
        prefix, = [name for name in names if key.startswith(name+'.')]
        name = key.replace(prefix, names[prefix])
        if name.endswith('.weight') and name not in weights:
            out[key] = torch._weight_norm(weights[name+'_v'], weights[name+'_g'], 0)
        else:
            out[key] = weights[name]
    net.load_state_dict(out)
    return net.eval().requires_grad_(False)
