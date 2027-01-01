"""端末内の日本語認識。指定した重みだけを読み、モデルの自動取得は行わない。"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Lock

import numpy as np

from ravora.adapters.errors import EdgeError


# istupakov/cohere-transcribe-2.0-nano-onnx、FP32。
REVISION = 'f9ea5867af8688f80787dc1eac46125de7d4d30b'
DIRECTORY = Path.cwd() / 'assets/stt/cohere-transcribe-2.0-nano-onnx'
SHA256 = {
    'encoder-model.onnx': 'c5c8644384680184c95f6b070c8a342a2cd1b0d74072205ec9460734d3eba405',
    'decoder-model.onnx': '79f3d4dfdb7bee910ac23603ad4304fc54556f6f38a24d2167d39e1c30b8103a',
    'config.json': 'eb91ef4310ed2d7d7e3ec712c4c36c8cd5ac4abe832db1d67e0c8b2f3529402e',
    'vocab.txt': '21ab6cd6f8e45f78021764f2e904e66434ff3a82508463a7f0a218eada320899',
}
CUDA = 'CUDAExecutionProvider'
# 公式 processor_config と日本語参照例の verbatim 用 decoder_prompt_ids。
PROMPT = (13764, 7, 4, 5, 221, 98)
EOS = 3
# decoder_hidden_states は 1 位置あたり 8 層 × 512 × float32。
# 可変長の復号中、延べ約 4 MiB の出力ごとに未使用領域の回収を依頼する。
_RECLAIM_ROWS = 256


def _fixed_width():
    """開発試験で確認した長さだけを許す。未設定なら従来の可変長。"""
    width = os.environ.get('RAVORA_NANO_FIXED_FRAMES', '0')
    if width not in ('0', '601', '801'):
        raise ValueError('NANO_INVALID_FIXED_FRAMES')
    return int(width)


def _input_features(features, rolling, width):
    # 音響特徴の正規化後に右端だけをゼロで埋める。length は実音声の値のまま。
    # 幅を超えた発話は元の長さで処理し、途中で切ったり分割したりしない。
    minimum = width or (121 if rolling else 0)
    extra = minimum - features.shape[-1]
    if extra <= 0:
        return features
    return np.pad(features, ((0, 0), (0, 0), (0, extra)))


def verify(directory):
    for name, expected in SHA256.items():
        with (directory / name).open('rb') as file:
            if hashlib.file_digest(file, 'sha256').hexdigest() != expected:
                raise ValueError('NANO_MODEL_MISMATCH')


def _tokens(directory):
    tokens = []
    for line in (directory / 'vocab.txt').read_text(encoding='utf-8').splitlines():
        text, index = line.rsplit(' ', 1)
        if len(tokens) != int(index):
            raise ValueError('NANO_TOKEN_ORDER')
        if text.startswith('<|') or text in ('<unk>', '<pad>'):
            tokens.append(b'')
        elif text.startswith('<0x') and len(text) == 6:
            tokens.append(bytes.fromhex(text[3:5]))
        else:
            tokens.append(text.replace('▁', ' ').encode())
    return tokens


def _gpu_ops(path):
    # 形状計算はCPUでよい。行列演算などがCPUに落ちた状態で起動しない。
    counts = Counter()
    for event in json.loads(Path(path).read_bytes()):
        args = event.get('args', {})
        op, provider = args.get('op_name'), args.get('provider')
        if op and provider == CUDA:
            counts[op] += 1
        elif provider and op in {'MatMul', 'Gemm', 'Conv', 'Attention', 'MultiHeadAttention', 'FusedMatMul'}:
            raise EdgeError('NANO_CUDA_FALLBACK')
    if not (counts['MatMul'] or counts['Gemm']):
        raise EdgeError('NANO_CUDA_UNAVAILABLE')
    return dict(counts)


def _prefill_model(directory, tmp):
    """直前の区間の候補を、今回の音声で1語ずつ照合できる出力にする。

    検証した ONNX で最後の1位置を抜き出す Slice だけを外す。
    重み・因果マスク・言語設定や元ファイルは変えない。
    """
    try:
        import onnx
    except ModuleNotFoundError as exc:
        if exc.name != 'onnx':
            raise
        return None
    model = onnx.load(str(directory / 'decoder-model.onnx'), load_external_data=False)
    graph = model.graph
    select = [op for op in graph.node if tuple(op.output) == ('slice_22',)]
    if (len(select) != 1 or select[0].op_type != 'Slice'
            or tuple(select[0].input) != ('add_45', 'val_70', 'val_111', 'val_871', 'val_871')
            or graph.output[0].name != 'logits' or graph.input[0].name != 'input_ids'):
        raise EdgeError('NANO_DECODER_LAYOUT')
    select[0].op_type = 'Identity'
    del select[0].input[1:]
    # 中間テンソルの「長さ1」の付記を含め、実行側で形状を再推定する。
    del graph.value_info[:]
    graph.output[0].type.tensor_type.shape.dim[1].CopyFrom(graph.input[0].type.tensor_type.shape.dim[1])
    path = Path(tmp) / 'all-positions.onnx'
    onnx.save(model, path)
    return path


class Segment:
    """同一発話・同じ開始位置の候補だけ。前回の音響特徴や確定文字列は流用しない。"""
    def __init__(self):
        self.suggestion = ()
        self.proposed = self.verified = 0
        self.beginning = ()
        self.owner_window = False
        self.owner_snapshot = False
        self.recheck_proposed = self.recheck_verified = 0

    def shifted(self, count, token):
        """途中の仮説で一語多かった可能性があれば、残りを照合候補として返す。"""
        if (self.owner_snapshot and self.owner_window and count >= 2 and token != EOS
                and len(self.suggestion) - count >= 10 and self.suggestion[count + 1] == token):
            return self.suggestion[count + 2:]
        return ()

    def recheck(self, tokens, tail, prediction):
        """今の音声で先頭から一致した位置まで。全一致のときだけ状態も使える。"""
        if len(prediction) != len(tokens) + len(tail) + 1:
            raise EdgeError('NANO_DECODER_LAYOUT')
        self.recheck_proposed = len(tail)
        self.recheck_verified = 0
        if prediction[:len(tokens)] != tokens:
            return False
        for expected in tail:
            if prediction[len(tokens)] != expected:
                return False
            tokens.append(expected)
            self.recheck_verified += 1
        return True

    def check(self, prediction):
        # 最初の相違点で打ち切る。次の語は現在の音声の予測だけで選ぶ。
        candidates = self.suggestion
        if len(prediction) != len(candidates) + 1:
            raise EdgeError('NANO_DECODER_LAYOUT')
        self.proposed += len(candidates)
        matched = 0
        for old, actual in zip(candidates, prediction):
            if old != actual:
                break
            matched += 1
        self.verified += matched
        return matched

    def remember(self, tokens):
        # 語尾と短い候補は除外し、転送・一時メモリも抑える。
        self.suggestion = tuple(tokens[:-4][:64]) if len(tokens) >= 16 else ()


def _session(ort, directory, name, tmp, model=None):
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    options.log_severity_level = 3
    options.enable_profiling = True
    options.profile_file_prefix = str(Path(tmp) / name)
    encoder = name == 'encoder'
    config = dict(device_id=0, gpu_mem_limit=(2750 if encoder else 660) << 20,
                  arena_extend_strategy='kSameAsRequested',
                  cudnn_conv_algo_search='HEURISTIC', cudnn_conv_use_max_workspace='0', use_tf32='0')
    session = ort.InferenceSession(str(model or directory / (name + '-model.onnx')), options,
                                   providers=[(CUDA, config)])
    session.disable_fallback()
    if session.get_providers()[0] != CUDA:
        raise EdgeError('NANO_CUDA_UNAVAILABLE')
    return session


class NanoCUDA:
    abort_superseded = True
    backend = CUDA
    prefix_window = True

    def __init__(self, directory=DIRECTORY):
        import onnxruntime as ort
        from onnx_asr.preprocessors.numpy_preprocessor import NemoPreprocessorNumpy
        if CUDA not in ort.get_available_providers():
            raise EdgeError('NANO_CUDA_UNAVAILABLE')
        directory = Path(directory)
        verify(directory)
        self.fixed_frames = _fixed_width()
        self._lock = Lock()
        # 可変長の全文処理で余った領域を返す。高頻度の固定長窓は再利用する。
        self._shrink = ort.RunOptions()
        self._shrink.add_run_config_entry('memory.enable_memory_arena_shrinkage', 'gpu:0')
        self._tokens = _tokens(directory)
        # 重複から読めた接頭辞の照合用。未知語・特殊トークンは空のため含めない。
        self._vocab = {piece: index for index, piece in enumerate(self._tokens) if piece}
        self._pre = NemoPreprocessorNumpy('nemo128')
        with tempfile.TemporaryDirectory(prefix='nano-warmup-') as tmp:
            self.encoder = _session(ort, directory, 'encoder', tmp)
            prefill = _prefill_model(directory, tmp)
            self.verified_prefix = prefill is not None
            self.decoder = _session(ort, directory, 'decoder', tmp, prefill)
            self.decode(bytes(1200 * 32), rolling=True)
            self.cuda_ops = {part: _gpu_ops(getattr(self, part).end_profiling())
                             for part in ('encoder', 'decoder')}

    def extend_hint(self, segment, stable):
        """前回の予測を壊さず、短窓で2度読めた部分だけを一括照合用に提案する。

        分割も仮のもの。各トークンは今回の音声からの予測と一致した分しか使えない。
        GPUの一時領域と照合上限は既存の64個を維持する。
        """
        old = segment.suggestion
        raw = stable.encode('utf-8')
        used = b''.join(self._tokens[i] for i in old).lstrip()
        if len(old) >= 64 or not raw.startswith(used):
            return 0
        pos = len(used)
        more = []
        while pos < len(raw) and len(old) + len(more) < 64:
            for end in range(min(pos + 12, len(raw)), pos, -1):
                token = self._vocab.get(raw[pos:end])
                if token is not None:
                    more.append(token)
                    pos = end
                    break
            else:
                break
        if len(more) < 6:
            return 0
        segment.suggestion = old + tuple(more)
        return len(more)

    def decode(self, pcm, *, rolling=False, segment=None, superseded=None):
        # asyncio のキャンセルだけでは実行中の CUDA 演算は止まらない。
        # 次の発話・相づちとの重複を防ぎ、入力ごとに空のデコーダ状態から始める。
        if len(pcm) % 2 or not 40 * 32 <= len(pcm) <= 35000 * 32:
            raise EdgeError('INVALID_STREAMING_PCM')
        with self._lock:
            return self._decode(pcm, rolling, segment if self.verified_prefix else None, superseded)

    def _decode(self, pcm, rolling, segment, superseded=None):
        import onnxruntime as ort
        wave = np.frombuffer(pcm, '<i2').astype(np.float32) / 32768
        features, length = self._pre(wave[None], np.array([len(wave)], dtype=np.int64))
        features = _input_features(features, rolling, self.fixed_frames)
        io = self.encoder.io_binding()
        io.bind_cpu_input('audio_signal', np.ascontiguousarray(features))
        io.bind_cpu_input('length', length)
        io.bind_output('encoder_embeddings', 'cuda', 0)
        io.bind_output('encoder_mask', 'cuda', 0)
        # 末尾をゼロで埋めた801フレームではエンコーダの作業領域も同一形状。
        # 固定幅を超えた実入力では従来どおり未使用領域を回収する。
        fixed = self.fixed_frames == 801 and features.shape[-1] == self.fixed_frames
        self.encoder.run_with_iobinding(io, self._shrink if not fixed and len(pcm) > 1200 * 32 else None)
        io.synchronize_outputs()
        hidden, mask = io.get_outputs()
        if rolling and segment is not None:
            # 始点が区間先頭の短窓だけ。表示用に空白を除く前のIDを仮説とする。
            # 音響状態・過去の確定文字列は流用しない。全文の予測との一致が必要。
            draft = Segment()
            if len(pcm) > 1200 * 32 and self.prefix_window:
                # 本人用の長い途中窓。毎回この波形で候補を照合し直す。
                draft.suggestion = max(segment.beginning, segment.suggestion, key=len)
                draft.owner_window = True
            text = self._generate(ort, hidden, mask, draft, trim=False, window=True, superseded=superseded)
            segment.beginning = draft.beginning
            segment.owner_window = self.prefix_window
            return text
        return self._generate(ort, hidden, mask, segment, trim=not rolling, superseded=superseded)

    def _generate(self, ort, hidden, mask, segment, *, trim=False, window=False, superseded=None):
        def predict(tokens, state, release=False):
            step = self.decoder.io_binding()
            step.bind_cpu_input('input_ids', np.array([tokens], dtype=np.int64))
            step.bind_ortvalue_input('encoder_embeddings', hidden)
            step.bind_ortvalue_input('encoder_mask', mask)
            step.bind_ortvalue_input('decoder_mems', state)
            step.bind_output('logits', 'cpu')
            step.bind_output('decoder_hidden_states', 'cuda', 0)
            # 実行中の状態は保持し、使用済みの領域だけを回収する。
            self.decoder.run_with_iobinding(step, self._shrink if release else None)
            logits, updated = step.get_outputs()
            scores = logits.numpy()[0]
            if not np.all(np.isfinite(scores)):
                raise EdgeError('NANO_INVALID_LOGITS')
            return scores, updated

        # 初回は今回の波形をエンコードした直後、空のメモリから照合。
        # 候補と違った位置より後の状態は一切使わない。
        empty = ort.OrtValue.ortvalue_from_numpy(np.empty((8, 1, 0, 512), np.float32))
        prior = segment.suggestion if segment else ()
        scores, past = predict(PROMPT + prior, empty, trim)
        tokens = []
        if prior:
            current = scores[len(PROMPT)-1:].argmax(axis=-1).tolist()
            count = segment.check(current)
            tokens = current[:count]
            if count < len(prior):
                del past
                # 本人用の先頭窓だけ。因果マスクにより不一致位置の予測は
                # 今の音声と一致部分だけから得られる。以降の状態は使わない。
                reuse = self.prefix_window and segment.owner_window
                if reuse and current[count] == EOS:
                    scores = scores[:len(PROMPT) + count]
                else:
                    if reuse:
                        tokens.append(current[count])
                    tail = segment.shifted(count, current[count]) if reuse and trim and not window else ()
                    scores, past = predict(PROMPT + tuple(tokens) + tail, empty, trim)
                    if tail:
                        # 空の状態から一度だけ再照合。相違後の状態は破棄する。
                        fresh = scores[len(PROMPT)-1:].argmax(axis=-1).tolist()
                        if not segment.recheck(tokens, tail, fresh):
                            del past
                            scores, past = predict(PROMPT + tuple(tokens), empty, trim)
        rows = 0
        while len(tokens) < 512 - len(PROMPT):
            # 後続音があるだけなら異常に長くなった旧窓だけ止める。
            # 置き換え可能な全文を受け取った時だけ、旧候補の復号を先に切り上げる。
            if superseded is not None and superseded.is_set():
                ready = getattr(superseded, 'replacement', None)
                if len(tokens) >= 64 or (ready is not None and ready.is_set()):
                    raise EdgeError('NANO_SUPERSEDED')
            token = int(scores[-1].argmax())
            if token == EOS:
                if segment:
                    segment.remember(tokens)
                    if window:
                        segment.beginning = tuple(tokens[:-1][:64])
                return b''.join(self._tokens[i] for i in tokens).decode('utf-8', errors='replace').strip()
            tokens.append(token)
            if len(tokens) < 512 - len(PROMPT):
                # 1語ずつの追加でも、状態の出力長は毎回伸びる。長い区間は
                # 候補の照合後も回収する。通常の短窓は従来どおり再利用。
                rows += len(PROMPT) + len(tokens)
                release = rows >= _RECLAIM_ROWS
                scores, past = predict((token,), past, release)
                if release:
                    rows = 0
        raise EdgeError('NANO_TOKEN_LIMIT')
