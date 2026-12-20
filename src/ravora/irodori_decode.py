"""Semantic DACVAE 48 kHz の一区切りを、同じ発声データのまま先頭から復元する。"""

SAMPLES_PER_FRAME = 1920
FIRST_FRAMES = 18


def studio_tiles(codec, z, frames=FIRST_FRAMES):
    """v5の元デコーダー用。推論モードで (1, 32, frames) を渡す。"""
    if (len(z.shape) != 3 or tuple(z.shape[:2]) != (1, 32) or z.shape[-1] < 1
            or len(codec.blocks) != 4 or frames <= 0):
        raise ValueError('INVALID_IRODORI_CODEC')
    # 最初の12倍の層までは共通。残る10×8×2倍の畳み込みは前後に
    # 6点を足して処理し、パディングの影響を受ける両端だけ捨てる。
    h = codec.blocks[0](codec.intro(codec.projection(z)))
    length = h.shape[-1]
    if length != z.shape[-1] * 12:
        raise ValueError('INVALID_IRODORI_HOP')
    step = frames * 12
    for start in range(0, length, step):
        end = min(length, start+step)
        left, right = max(start-6, 0), min(end+6, length)
        y = h[..., left:right]
        for layer in (1, 2, 3):
            y = codec.blocks[layer](y)
        y = codec.post(y)
        if tuple(y.shape) != (1, 1, (right-left)*160):
            raise ValueError('INVALID_IRODORI_RATE')
        yield y[..., (start-left)*160:(end-left)*160]


def preview_at(frames, total_samples):
    """先頭と中間だけ先行処理。短い末尾は最終出力にまとめる。"""
    return (frames in (FIRST_FRAMES, 3*FIRST_FRAMES)
            and frames*SAMPLES_PER_FRAME + 4800 < total_samples)
