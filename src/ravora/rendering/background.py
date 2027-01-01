"""Draw the public studio backdrop without external artwork."""

import numpy as np
from PIL import Image

SIZE = (1920, 1080)


def backdrop():
    # Smooth gradients at a reduced resolution keep startup allocations modest.
    y, x = np.ogrid[:720:180j, :1280:320j]
    t = (x + .325*y) / 1514
    rgb = np.stack([np.interp(t, [0, .34, .68, 1], channel)
                    for channel in ((16,20,24,26), (23,24,22,21), (38,36,25,19))], axis=-1)
    for cx, cy, radius, light in ((265, 285, 142, (33, 52, 80)), (975, 209, 197, (13, 7, 2))):
        rgb += np.exp(-((x-cx)**2 + (y-cy)**2) / (2*radius**2))[:, :, None] * light
    return Image.fromarray(rgb.astype('uint8')).resize(SIZE, Image.Resampling.BICUBIC)
