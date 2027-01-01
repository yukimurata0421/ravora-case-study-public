"""映像・音声の符号化条件。送信先、再送、番組進行には関与しない。"""


def add_streams(output, video_encoder, *, fps, sample_rate, size, twitch, publish):
    """入力クロックに合わせて H.264 / H.265 と AAC を設定し、同じ muxer に返す。"""
    video = output.add_stream(video_encoder, rate=fps)
    codec = video.codec_context
    codec.width, codec.height = size
    codec.pix_fmt = 'yuv420p'
    bitrate_kbps = 4500 if twitch else 6000
    codec.bit_rate = bitrate_kbps * 1000
    if video_encoder in ('hevc_nvenc', 'h264_nvenc'):
        codec.gop_size = 2 * fps
        codec.max_b_frames = 0
        codec.color_primaries = codec.color_trc = codec.colorspace = 1  # BT.709
        codec.options = {
            'preset': 'p4',
            'tune': 'll',
            'rc': 'cbr',
            'cbr_padding': '1',
            'maxrate': str(codec.bit_rate),
            'bufsize': str(codec.bit_rate * 2),
            'rc-lookahead': '0',
            'no-scenecut': '1',
            'strict_gop': '1',
            'zerolatency': '1',
            'delay': '0',
        }
        if twitch:
            codec.options = {**codec.options, 'profile': 'high'}
    elif twitch:
        codec.thread_count = 3
        codec.options = {
            'preset': 'veryfast',
            'tune': 'zerolatency',
            'profile': 'high',
            'x264-params': f'keyint={2 * fps}:min-keyint={2 * fps}:scenecut=0:bframes=0:'
            f'vbv-maxrate={bitrate_kbps}:vbv-bufsize={2 * bitrate_kbps}:nal-hrd=cbr:'
            'colorprim=bt709:transfer=bt709:colormatrix=bt709',
        }
    else:
        codec.thread_count = 3
        codec.options = {
            'preset': 'ultrafast',
            'x265-params': 'pools=3:frame-threads=3:rc-lookahead=0:qpmin=22:ctu=64:min-cu-size=32:me=dia:merange=8:rd=1:subme=0:max-merge=1:sao=0:deblock=0:keyint=60:min-keyint=60:scenecut=0:bframes=0:'
            'vbv-maxrate=6000:vbv-bufsize=12000:strict-cbr=1:colorprim=bt709:transfer=bt709:colormatrix=bt709:repeat-headers=1:log-level=error',
        }
    if publish:
        codec.options = {**codec.options, 'forced-idr': '1'}
    audio = output.add_stream('aac', rate=sample_rate)
    audio.codec_context.layout = 'stereo'
    audio.codec_context.bit_rate = 128000
    return video, audio
