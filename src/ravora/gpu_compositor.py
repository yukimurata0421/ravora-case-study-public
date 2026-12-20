"""Ray v2 の映像レイヤーを NVIDIA OpenCL で合成し、NVENC 用の BT.709 4:2:0 に変換する。"""
from contextlib import ExitStack
import ctypes as ct

import av
from PIL import Image, ImageDraw

from ravora.overlay_theme import (
    AVATAR_X, AVATAR_Y, DESK_X, SIZE,
    BOARD_H,
    BOARD_W,
    BOARD_X,
    BOARD_Y,
    CHAT_H,
    CHAT_W,
    CHAT_X,
    CHAT_Y,
    METER_H,
    METER_W,
    METER_X,
    METER_Y,
    SUBTITLE_H,
)


# 1 work item owns a 2x2 block, including its single pair of chroma samples.
# The browser paints the background. The board, floating comment, subtitle scrim,
# and voice meter have straight-alpha masks.
_KERNEL = r"""
inline float3 rgb(__global const uchar *p, int offset) {
    return convert_float3(vload3(0, p + offset));
}
inline float3 over(float3 c, __global const uchar *layer, int pos, float mul) {
    float4 a = convert_float4(vload4(pos, layer));
    return mix(c, a.xyz, a.w * (1.f/255.f) * mul);
}
// NVDEC delivers semiplanar NV12. Older publishers supply opaque RGBA.
inline float3 sample_pose(__global const uchar *p, int x, int y, int stride, int uv, int flags) {
    if (!stride) return rgb(p,4*(1080*y+x));
    int at=uv+(y>>1)*stride+(x & ~1);
    float luma=p[y*stride+x], u=p[at]-128.f, v=p[at+1]-128.f;
    if (!(flags & 1)) {
        luma=(luma-16.f)*(255.f/219.f);
        u*=255.f/224.f;
        v*=255.f/224.f;
    }
    float3 chroma = (flags & 2)
        ? (float3)(1.5748f*v,-.187324f*u-.468124f*v,1.8556f*u)
        : (float3)(1.402f*v,-.344136f*u-.714136f*v,1.772f*u);
    return clamp(luma+chroma,0.f,255.f);
}
inline float3 pose(__global const uchar *p, int x, int y, float scale, int stride, int uv0, int flags) {
    float2 anchor = (float2)(880.f*.5f, 990.f*.36f);
    float2 uv = ((float2)(x,y) + .5f - anchor)*scale + anchor - .5f;
    uv = clamp(uv, (float2)(0.f), (float2)(879.f,989.f));
    int2 a = convert_int2(uv);
    float2 f = uv - convert_float2(a);
    a.x += 80;
    return mix(mix(sample_pose(p,a.x,a.y,stride,uv0,flags),sample_pose(p,a.x+1,a.y,stride,uv0,flags),f.x),
               mix(sample_pose(p,a.x,a.y+1,stride,uv0,flags),sample_pose(p,a.x+1,a.y+1,stride,uv0,flags),f.x),f.y);
}
__kernel void compose(__global const uchar *base, __global const uchar *avatar,
                      __global const uchar *panel, __global const uchar *meter,
                      __global uchar *out, __global const uchar *card,
                      __global const uchar *chat, int height, int card_h, float scale,
                      int stride, int uv0, int flags, float chat_alpha, int chat_y) {
    int x0 = 2*get_global_id(0), y0 = 2*get_global_id(1);
    float3 sum = (float3)(0.f);
    for (int i=0; i<4; ++i) {
        int x=x0+(i&1), y=y0+(i>>1), pos=y*1920+x;
        float3 c = (x<880 && y>=90) ? pose(avatar,x,y-90,scale,stride,uv0,flags) : rgb(base,pos*3);
        if (card_h && x>=912 && x<1856 && y>=104 && y<104+card_h)
            c=over(c,card,(y-104)*944+x-912,1.f);
        if (chat_alpha>0.001f && x>=1236 && x<1856 && y>=chat_y && y<chat_y+144)
            c=over(c,chat,(y-chat_y)*620+x-1236,chat_alpha);
        int row = y-(1080-height);
        if (height && row>=0 && row<height)
            c=over(c,panel,row*1920+x,1.f);
        if (height && x>=1768 && x<1864 && y>=996 && y<1044)
            c=over(c,meter,(y-996)*96+x-1768,1.f);
        sum += c;
        out[pos] = convert_uchar_sat_rte(16.f+dot(c,(float3)(.182586f,.614231f,.062007f)));
    }
    int chroma = (y0>>1)*960+(x0>>1);
    out[2073600+chroma] = convert_uchar_sat_rte(128.f+dot(sum*.25f,(float3)(-.100644f,-.338572f,.439216f)));
    out[2592000+chroma] = convert_uchar_sat_rte(128.f+dot(sum*.25f,(float3)(.439216f,-.398942f,-.040274f)));
}

// The browser has already painted the room, Ray and the desk. Only words are added here.
__kernel void compose_room(__global const uchar *picture, __global const uchar *words, __global uchar *out,
                           int stride, int uv0, int flags) {
    int x0 = 2*get_global_id(0), y0 = 2*get_global_id(1);
    float3 sum = (float3)(0.f);
    for (int i=0; i<4; ++i) {
        int x=x0+(i&1), y=y0+(i>>1), pos=y*1920+x;
        float3 c = stride ? sample_pose(picture,x,y,stride,uv0,flags) : rgb(picture,4*pos);
        c = over(c,words,pos,1.f);
        sum += c;
        out[pos] = convert_uchar_sat_rte(16.f+dot(c,(float3)(.182586f,.614231f,.062007f)));
    }
    int chroma = (y0>>1)*960+(x0>>1);
    out[2073600+chroma] = convert_uchar_sat_rte(128.f+dot(sum*.25f,(float3)(-.100644f,-.338572f,.439216f)));
    out[2592000+chroma] = convert_uchar_sat_rte(128.f+dot(sum*.25f,(float3)(.439216f,-.398942f,-.040274f)));
}
"""


# OpenCL 1.2 ICD already supplied by the NVIDIA driver. Keep handles pointer-sized.
_P, _I, _U, _Z, _B = ct.c_void_p, ct.c_int, ct.c_uint, ct.c_size_t, ct.c_uint64


def _check(code):
    if code:
        raise RuntimeError(f'OPENCL_ERROR_{code}')


class Compositor:
    def _fn(self, name, result, *args):
        fn = getattr(self.lib, 'cl' + name)
        fn.argtypes, fn.restype = args, result
        return fn

    def _create(self, name, types, *args):
        error = _I()
        obj = self._fn('Create' + name, _P, *types, _P)(*args, ct.byref(error))
        _check(error.value)
        if not obj:
            raise RuntimeError('OPENCL_NULL_' + name)
        release = 'MemObject' if name == 'Buffer' else name.split('With')[0]
        self.stack.callback(self._fn('Release' + release, _I, _P), obj)
        return obj

    def _device(self):
        platforms = (_P * 16)()
        count = _U()
        _check(self._fn('GetPlatformIDs', _I, _U, _P, _P)(16, platforms, ct.byref(count)))
        devices = self._fn('GetDeviceIDs', _I, _P, _B, _U, _P, _P)
        info = self._fn('GetDeviceInfo', _I, _P, _U, _Z, _P, _P)
        for platform in platforms[:count.value]:
            device = _P()
            if devices(platform, 4, 1, ct.byref(device), None):  # CL_DEVICE_TYPE_GPU
                continue
            vendor = _U()
            _check(info(device, 0x1001, ct.sizeof(vendor), ct.byref(vendor), None))
            if vendor.value == 0x10de:
                name = ct.create_string_buffer(256)
                _check(info(device, 0x102b, len(name), name, None))
                self.device = name.value.decode('ascii', 'replace')
                return device
        raise RuntimeError('NVIDIA_OPENCL_GPU_MISSING')

    def __init__(self):
        if (SIZE, AVATAR_X, AVATAR_Y, DESK_X) != ((1920, 1080), -80, 90, 880):
            raise ValueError('UNSUPPORTED_VIDEO_LAYOUT')
        if (BOARD_X, BOARD_Y, BOARD_W, BOARD_H) != (912, 104, 944, 588):
            raise ValueError('UNSUPPORTED_BOARD_LAYOUT')
        if (CHAT_X, CHAT_Y, CHAT_W, CHAT_H) != (1236, 714, 620, 144):
            raise ValueError('UNSUPPORTED_CHAT_LAYOUT')
        if (METER_X, METER_Y, METER_W, METER_H) != (1768, 996, 96, 48):
            raise ValueError('UNSUPPORTED_METER_LAYOUT')
        self.lib = ct.CDLL('libOpenCL.so.1')
        self.stack = ExitStack()
        try:
            dev = self._device()
            ctx = self._create('Context', (_P, _U, _P, _P, _P), None, 1, ct.byref(dev), None, None)
            self.queue = self._create('CommandQueue', (_P, _P, _B), ctx, dev, 0)
            code = ct.c_char_p(_KERNEL.encode('ascii'))
            prog = self._create('ProgramWithSource', (_P, _U, _P, _P), ctx, 1, ct.byref(code), None)
            build = self._fn('BuildProgram', _I, _P, _U, _P, ct.c_char_p, _P, _P)
            _check(build(prog, 1, ct.byref(dev), b'-cl-std=CL1.2', None, None))
            self.kernel = self._create('Kernel', (_P, ct.c_char_p), prog, b'compose')
            self.room_kernel = self._create('Kernel', (_P, ct.c_char_p), prog, b'compose_room')
            self.set_arg = self._fn('SetKernelArg', _I, _P, _U, _Z, _P)
            self.execute = self._fn('EnqueueNDRangeKernel', _I, _P, _P, _U, _P, _P, _P, _U, _P, _P)
            transfer = (_P, _P, _U, _Z, _Z, _P, _U, _P, _P)
            self.upload = self._fn('EnqueueWriteBuffer', _I, *transfer)
            self.download = self._fn('EnqueueReadBuffer', _I, *transfer)
            self.sizes = (
                1920 * 1080 * 3,
                1920 * 1080 * 4,  # V3 supplies the whole picture, V2 a 1080-pixel square.
                1920 * SUBTITLE_H * 4,
                METER_W * METER_H * 4,
                1920 * 1080 * 3 // 2,
                BOARD_W * BOARD_H * 4,
                CHAT_W * CHAT_H * 4,
                1920 * 1080 * 4,
            )
            self.buffers = []
            for i, size in enumerate(self.sizes):
                buf = self._create('Buffer', (_P, _B, _Z, _P), ctx, 2 if i == 4 else 4, size, None)
                self.buffers.append(buf)
                if i < 7:
                    self._arg(i, _P(buf))
            for n, i in enumerate((1, 7, 4)):
                self._arg(n, _P(self.buffers[i]), self.room_kernel)
            self.layers = self.portrait = self.card = self.chat = self.words = None
            self.frames = 0
        except BaseException:
            self.close()
            raise

    def _arg(self, n, value, kernel=None):
        _check(self.set_arg(kernel or self.kernel, n, ct.sizeof(value), ct.byref(value)))

    def _write(self, n, raw):
        if not 0 < len(raw) <= self.sizes[n]:
            raise ValueError('BAD_VIDEO_LAYER')
        _check(self.upload(self.queue, self.buffers[n], 1, 0, len(raw), raw, 0, None, None))

    def _picture(self, portrait, width):
        stride = uv0 = flags = 0
        if isinstance(portrait, av.VideoFrame):
            if portrait.format.name != 'nv12':
                raise ValueError('BAD_VIDEO_POSE_FORMAT')
            y, uv = portrait.planes
            stride = y.line_size
            uv0 = stride * 1080
            if (
                stride < width
                or stride != uv.line_size
                or uv0 * 3 // 2 > self.sizes[1]
                or y.buffer_size < uv0
                or uv.buffer_size < uv0 // 2
            ):
                raise ValueError('BAD_VIDEO_POSE_STRIDE')
            flags = int(portrait.color_range == 2) | (int(portrait.colorspace == 1) << 1)
            if self.portrait is not portrait:
                for offset, length, plane in ((0, uv0, y), (uv0, uv0 // 2, uv)):
                    _check(self.upload(self.queue, self.buffers[1], 1, offset, length, plane.buffer_ptr, 0, None, None))
        elif self.portrait is not portrait:
            rgba = portrait if portrait.mode == 'RGBA' else portrait.convert('RGBA')
            self._write(1, rgba.tobytes())
        self.portrait = portrait
        return stride, uv0, flags

    def _render_room(self, desk, portrait):
        words = desk._layer
        if (portrait.width, portrait.height) != SIZE or words.size != SIZE or words.mode != 'RGBA':
            raise ValueError('BAD_VIDEO_SIZE')
        owner, sent = self.words or (None, {})
        if owner is not desk:
            sent = {}
        for (top, bottom), key in zip(desk.bands, desk._band_keys, strict=True):
            if top not in sent or sent[top] != key:
                raw = words.crop((0, top, 1920, bottom)).tobytes()
                _check(self.upload(self.queue, self.buffers[7], 1, top * 1920 * 4, len(raw), raw, 0, None, None))
                sent[top] = key
        self.words = desk, sent
        for n, value in enumerate(self._picture(portrait, 1920), 3):
            self._arg(n, _I(value), self.room_kernel)
        return self._finish(self.room_kernel)

    def _finish(self, kernel):
        _check(self.execute(self.queue, kernel, 2, None, (_Z * 2)(960, 540), None, 0, None, None))
        frame = av.VideoFrame(1920, 1080, 'yuv420p')
        frame.colorspace = 1
        frame.color_range = 1
        offset = 0
        for plane, width, rows in zip(frame.planes, (1920, 960, 960), (1080, 540, 540), strict=True):
            if plane.line_size != width or plane.buffer_size < width * rows:
                raise ValueError('BAD_VIDEO_STRIDE')
            _check(self.download(self.queue, self.buffers[4], 1, offset, width * rows, plane.buffer_ptr, 0, None, None))
            offset += width * rows
        self.frames += 1
        return frame

    def render(self, desk, stage, portrait, tick, zoom):
        if getattr(desk, 'room', False):
            return self._render_room(desk, portrait)
        if (portrait.width, portrait.height) != (1080, 1080) or desk._base.size != SIZE or desk._base.mode != 'RGB':
            raise ValueError('BAD_VIDEO_SIZE')
        panel = desk._panel
        height = panel.height if panel is not None else 0
        card_h = desk._cards[0][0].height if desk._cards else 0
        chat_alpha = float(getattr(desk, '_chat_alpha', 0.0)) if desk._cards else 0.0
        chat_y = CHAT_Y + int(getattr(desk, '_chat_offset_y', 0)) if desk._cards else CHAT_Y
        layers = (desk._desk_key, desk._caption_key)
        if self.layers != layers:
            if self.layers is None or self.layers[0] != layers[0]:
                if desk._cards:
                    (card, a), (chat, b) = desk._cards
                    if (
                        card.width != BOARD_W
                        or card_h > BOARD_H
                        or card.mode != 'RGBA'
                        or a != (BOARD_X, BOARD_Y)
                        or chat.size != (CHAT_W, CHAT_H)
                        or chat.mode != 'RGBA'
                        or b != (CHAT_X, CHAT_Y)
                    ):
                        raise ValueError('BAD_VIDEO_CARDS')
                    if self.card is not card:
                        self._write(5, card.tobytes())
                        self.card = card
                    if self.chat is not chat:
                        self._write(6, chat.tobytes())
                        self.chat = chat
            self._write(0, desk._base.tobytes())
            if panel is not None:
                if panel.width != 1920 or panel.mode != 'RGBA' or height > SUBTITLE_H:
                    raise ValueError('BAD_VIDEO_CAPTION')
                self._write(2, panel.tobytes())
            self.layers = layers
        stride, uv0, flags = self._picture(portrait, 1080)
        if height:
            meter = Image.new('RGBA', (METER_W, METER_H))
            desk._voice(ImageDraw.Draw(meter), stage, tick, METER_H // 2, left=METER_X)
            self._write(3, meter.tobytes())
        self._arg(7, _I(height))
        self._arg(8, _I(card_h))
        self._arg(9, ct.c_float(1 / zoom))
        self._arg(10, _I(stride))
        self._arg(11, _I(uv0))
        self._arg(12, _I(flags))
        self._arg(13, ct.c_float(chat_alpha))
        self._arg(14, _I(chat_y))
        return self._finish(self.kernel)

    def close(self):
        self.stack.close()
        self.portrait = self.layers = self.card = self.chat = self.words = None
