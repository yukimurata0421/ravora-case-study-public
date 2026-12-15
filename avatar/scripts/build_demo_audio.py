#!/usr/bin/env python3
"""Create an offline mouth timeline from tones or an explicitly selected local voice."""
import argparse
from contextlib import closing
import http.client
import io
import json
import math
from pathlib import Path
import socket
import urllib.parse
import wave

import numpy as np

from jev_lipsync_bridge import EXAMPLES, example_pose

KANON_STYLE = 1325133120
FPS = 30
SR = 44100
VOICE_PITCH_SEMITONES = -0.80
VOICE_INTONATION = 0.95


class UnixConn(http.client.HTTPConnection):
    def __init__(self, sp: str, timeout: float = 45.0):
        super().__init__("localhost", timeout=timeout)
        self.sp = sp

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.sp)


def next_5smooth(n: int) -> int:
    if n < 1:
        raise ValueError("Expected a positive sample count")
    while True:
        m = n
        for p in (2, 3, 5):
            while m % p == 0:
                m //= p
        if m == 1:
            return n
        n += 1


def fft_sinc_resample(pcm_i16: np.ndarray, ratio: float) -> np.ndarray:
    """Resample a complete mono signal by spectral padding or truncation."""
    if not math.isfinite(ratio) or not 0.5 <= ratio <= 2:
        raise ValueError("Pitch ratio must be between 0.5 and 2")
    n_in_raw = len(pcm_i16)
    if n_in_raw == 0 or abs(ratio - 1.0) < 1e-5:
        return pcm_i16
    n_in = next_5smooth(n_in_raw)
    n_out_raw = max(1, round(n_in_raw / ratio))
    n_out = max(n_out_raw, round(n_in / ratio))
    x = np.zeros(n_in, dtype=np.float32)
    x[:n_in_raw] = pcm_i16
    X = np.fft.rfft(x)
    Y = np.zeros(n_out // 2 + 1, dtype=np.complex64)
    k = min(len(X), len(Y))
    Y[:k] = X[:k]
    # Preserve energy at the Nyquist bin when it changes multiplicity.
    if n_in % 2 == 0 and n_in < n_out:
        Y[k - 1] *= 0.5
    elif n_out % 2 == 0 and n_out < n_in:
        Y[k - 1] = 2 * Y[k - 1].real
    y = np.fft.irfft(Y, n=n_out)[:n_out_raw] * (n_out / float(n_in))
    return np.clip(np.round(y), -32768, 32767).astype(np.int16)


def aivis_synth(text, socket_path, style=KANON_STYLE):
    """Use a local AivisSpeech socket. Compensate the pitch shift with synthesis speed."""
    def request(endpoint, params, body=b""):
        with closing(UnixConn(str(socket_path))) as connection:
            connection.request("POST", endpoint + "?" + urllib.parse.urlencode(params),
                               body=body, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"{endpoint} HTTP {response.status}")
            return response.read()

    ratio = 2 ** (VOICE_PITCH_SEMITONES / 12)
    query = json.loads(request("/audio_query", {"speaker": style, "text": text}))
    query.update(pitchScale=0.0, speedScale=round(1 / ratio, 5),
                 intonationScale=VOICE_INTONATION, outputSamplingRate=SR,
                 outputStereo=False, prePhonemeLength=0.04, postPhonemeLength=0.06)
    data = request("/synthesis", {"speaker": style}, json.dumps(query).encode())
    with wave.open(io.BytesIO(data), "rb") as wf:
        if (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) != (SR, 1, 2):
            raise ValueError("Expected 44.1 kHz mono signed 16-bit PCM")
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
    if not len(pcm):
        raise ValueError("No audio returned")
    return fft_sinc_resample(pcm, ratio), query


def extract_vowel_spans(query: dict, pcm: np.ndarray, sr: int = SR):
    """Scale timed moras or estimate their boundaries inside the voiced interval."""
    actual_dur = len(pcm) / sr
    if actual_dur <= 0.02:
        return []

    # 1) Check if engine provided real durations (VOICEVOX) or 0.0 (AivisSpeech)
    raw_items = []
    sum_dur = 0.0
    speed = max(0.2, float(query.get("speedScale", 1.0)))
    for phrase in query.get("accent_phrases", []):
        for mora in phrase.get("moras", []):
            cl = float(mora.get("consonant_length") or 0.0) / speed
            vl = float(mora.get("vowel_length") or 0.0) / speed
            v = str(mora.get("vowel") or "pau").lower()
            raw_items.append((v, cl, vl))
            sum_dur += cl + vl
        pm = phrase.get("pause_mora")
        if pm:
            pl = float(pm.get("vowel_length") or 0.0) / speed
            raw_items.append(("pau", 0.0, pl))
            sum_dur += pl

    if not raw_items:
        return []

    # Case A: Real durations exist (VOICEVOX-compatible)
    if sum_dur > 0 and any(v != "pau" and vl > 0 for v, _, vl in raw_items):
        spans = []
        t = float(query.get("prePhonemeLength", 0.04))
        for v, cl, vl in raw_items:
            t += cl
            if vl > 0.005:
                spans.append((t, t + vl, v))
            t += vl
        t += float(query.get("postPhonemeLength", 0.06))
        scale = actual_dur / max(0.05, t)
        return [(a * scale, b * scale, v) for (a, b, v) in spans]

    # Case B: AivisSpeech (vowel_length == 0.0) -> estimate boundaries from PCM energy.
    vf = pcm.astype(np.float32) / 32768.0
    hop = int(sr * 0.010)  # 10ms frames
    n_hops = max(1, len(vf) // hop)
    rms = np.array([
        float(np.sqrt(np.mean(vf[i * hop : min(len(vf), (i + 1) * hop)] ** 2)))
        for i in range(n_hops)
    ], dtype=np.float32)
    voiced = np.where(rms > 0.012)[0]
    if len(voiced) >= 2:
        t_start = max(0.0, (int(voiced[0]) - 1) * 0.010)
        t_end = min(actual_dur, (int(voiced[-1]) + 2) * 0.010)
    else:
        return []

    # Give each mora a relative duration, including pauses.
    def mora_weight(v: str) -> float:
        if v in ("a", "e", "o"):
            return 1.05
        if v in ("i", "u"):
            return 0.90
        if v == "n":
            return 0.80
        if v == "cl":
            return 0.45
        return 1.85  # pau / comma pause

    # Strip leading/trailing pau so first/last voiced moras match t_start..t_end tightly
    while raw_items and raw_items[0][0] == "pau":
        raw_items.pop(0)
    while raw_items and raw_items[-1][0] == "pau":
        raw_items.pop()
    if not raw_items:
        return []

    weights = [mora_weight(v) for (v, _, _) in raw_items]
    total_w = max(1e-6, sum(weights))
    span_len = t_end - t_start

    spans = []
    cur_t = t_start
    for (v, _, _), w in zip(raw_items, weights):
        dt_m = span_len * (w / total_w)
        if v != "pau":
            spans.append((cur_t, cur_t + dt_m, v))
        cur_t += dt_m
    return spans


def mouth_frames(full_voice, vowel_timeline):
    total_frames = math.ceil(len(full_voice) * FPS / SR)
    vf = full_voice.astype(np.float32) / 32768.0
    spf = SR / FPS
    rms_arr = np.zeros(total_frames, dtype=np.float32)
    for f in range(total_frames):
        i0 = int(f * spf)
        i1 = min(len(vf), int((f + 1) * spf) + int(spf * 0.25))
        if i1 > i0:
            rms_arr[f] = float(np.sqrt(np.mean(vf[i0:i1] ** 2)))

    # Normalize to the 95th percentile of active frames.
    active_rms = rms_arr[rms_arr > 0.012]
    ref_rms = float(np.percentile(active_rms, 95)) if len(active_rms) > 10 else 0.12
    norm_open = np.clip((rms_arr - 0.010) / max(0.03, ref_rms - 0.010), 0.0, 1.0)
    norm_open = np.power(norm_open, 0.72)

    # Map Aivis vowels per frame
    v_idx = 0
    n_v = len(vowel_timeline)
    frames_open = []
    frames_form = []
    frames_o = []
    frames_vowel = []
    sm_open = 0.0
    sm_form = 0.15
    sm_o = 0.0

    for f in range(total_frames):
        t_mid = (f + 0.5) / FPS
        while v_idx < n_v and vowel_timeline[v_idx][1] < t_mid:
            v_idx += 1
        vowel = "pau"
        if v_idx < n_v and vowel_timeline[v_idx][0] <= t_mid <= vowel_timeline[v_idx][1]:
            vowel = vowel_timeline[v_idx][2]

        raw_o = float(norm_open[f])
        if raw_o < 0.05:
            raw_o = 0.0

        # Use the rounded mouth for o and u.
        if vowel == "a":
            t_form, t_mo, amp_mul = 0.24, 0.00, 1.04
        elif vowel == "e":
            t_form, t_mo, amp_mul = 0.40, 0.00, 0.88
        elif vowel == "i":
            t_form, t_mo, amp_mul = 0.54, 0.00, 0.62
        elif vowel == "o":
            t_form, t_mo, amp_mul = -0.56, 0.85, 0.92
        elif vowel == "u":
            t_form, t_mo, amp_mul = -0.40, 0.62, 0.62
        elif vowel in ("n", "cl"):
            t_form, t_mo, amp_mul = 0.10, 0.00, 0.18
        else:
            t_form, t_mo, amp_mul = 0.16, 0.00, 0.72

        target_open = min(0.92, raw_o * amp_mul)
        # Fast attack (0.68), snappy release (0.46) + responsive vowel tracking (0.62) for clear AIUEO articulation
        k_o = 0.68 if target_open > sm_open else 0.46
        sm_open = sm_open + (target_open - sm_open) * k_o
        sm_form = sm_form + (t_form - sm_form) * 0.62
        sm_o = sm_o + (t_mo - sm_o) * 0.62

        v_label = "CLOSED" if sm_open < 0.08 else (vowel.upper() if vowel in ("a", "i", "u", "e", "o") else ("N" if vowel == "n" else "A"))
        frames_open.append(round(sm_open, 3))
        frames_form.append(round(sm_form, 3))
        frames_o.append(round(sm_o, 3))
        frames_vowel.append(v_label)

    return dict(mouth_open=frames_open, mouth_form=frames_form, mouth_o=frames_o,
                vowels=frames_vowel, total_frames=total_frames)


def tones(index):
    """Five short notes for checking mouth shapes without a voice model."""
    duration = SR // 10
    t = np.arange(duration) / SR
    notes = [np.sin(2 * np.pi * (230 + 17 * index + 40 * i) * t) * np.hanning(duration)
             for i in range(5)]
    samples = np.rint(np.concatenate(notes) * 7500).astype(np.int16)
    query = {"accent_phrases": [{"moras": [{"vowel": v, "vowel_length": 0.0} for v in "aiueo"]}]}
    return samples, query


def build(output, lines=None, socket_path=None, style=KANON_STYLE):
    if bool(lines) != bool(socket_path):
        raise ValueError("Supply both speech text and a local socket, or neither")
    output.mkdir(parents=True, exist_ok=False)
    clips, vowels, events = [], [], []
    offset = 0
    for i, text in enumerate(lines or [None] * len(EXAMPLES)):
        pcm, query = aivis_synth(text, socket_path, style) if text else tones(i)
        events.append({"frame": offset * FPS // SR, **example_pose(i)})
        vowels.extend((start + offset / SR, end + offset / SR, v)
                      for start, end, v in extract_vowel_spans(query, pcm))
        silence = np.zeros(SR // 5, dtype=np.int16)
        clips.extend((pcm, silence))
        offset += len(pcm) + len(silence)
    samples = np.concatenate(clips)
    samples = np.pad(samples, (0, -len(samples) % (SR // FPS)))
    timeline = dict(fps=FPS, events=events, **mouth_frames(samples, vowels))
    with wave.open(str(output / "demo_audio.wav"), "wb") as wav:
        wav.setparams((1, 2, SR, 0, "NONE", "not compressed"))
        wav.writeframes(samples.astype("<i2").tobytes())
    (output / "timeline.json").write_text(json.dumps(timeline, allow_nan=False) + "\n", encoding="utf-8")
    return timeline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New output directory")
    parser.add_argument("--socket", type=Path, help="Local AivisSpeech Unix socket")
    parser.add_argument("--style", type=int, default=KANON_STYLE)
    parser.add_argument("--text", action="append", help="One phrase per option, in order")
    args = parser.parse_args()
    if bool(args.socket) != bool(args.text) or any(not x.strip() for x in args.text or []):
        parser.error("Use --socket and nonempty --text together")
    timeline = build(args.output, args.text, args.socket, args.style)
    print(f"{timeline['total_frames']} frames at {FPS} fps")


if __name__ == "__main__":
    main()
