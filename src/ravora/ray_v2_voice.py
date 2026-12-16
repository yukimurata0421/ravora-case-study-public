"""Ray v2 の日本語音声。長さを先に補正し、GPU 合成後に帯域制限して音程を下げる。"""
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
import io
import json
import zipfile

RATE = 44100
# Japanese Kanon defaults for prepared news, chat and host replies.
SEMITONES = -0.8
PITCH_RATIO = (275, 288)
INTONATION = .95
REPLIES = 'ed42151509577e77bcd8fe60c3a9451d368ef1e5c6c2d3e88b01ba9209fcb8cc'


@lru_cache(maxsize=35)
def recorded(text):
    """Keep emergency speech independent of both live TTS and the shared 24 kHz cache."""
    data = files('ravora').joinpath('readings',REPLIES+'.zip').read_bytes()
    if sha256(data).hexdigest() != REPLIES:
        raise ValueError('INVALID_RAY_V2_REPLIES')
    name = sha256(text.encode()).hexdigest()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(name+'.wav'), json.loads(archive.read(name+'.json'))


def configure(query, pace):
    query.update(outputSamplingRate=RATE, outputStereo=False, pitchScale=0.,
                 speedScale=round(pace * 2**(-SEMITONES/12),5), intonationScale=INTONATION,
                 prePhonemeLength=.04, postPhonemeLength=.06)


def _smooth(n):
    while True:
        factor = n
        for p in (2,3,5):
            while factor % p == 0:
                factor //= p
        if factor == 1:
            return n
        n += 1


def pitch_down(pcm, *, gpu=False, ratio=PITCH_RATIO):
    # 12 log2(275/288) = -0.79965 st. Rounding *both* transform sizes
    # independently changes pitch from one sentence to the next.
    if not len(pcm):
        return pcm
    import numpy as np
    low, high = ratio
    multiple = _smooth((len(pcm) + low - 1) // low)
    n, m = low*multiple, high*multiple
    if gpu:
        from ravora.ray_cuda import stretch
        stretched = stretch(pcm, n, m)
        scale = 1/n
    else:
        spectrum = np.fft.rfft(pcm.astype(np.float32),n=n)
        if not n % 2:
            spectrum[-1] *= .5
        stretched = np.fft.irfft(spectrum,n=m)[:round(len(pcm)*m/n)]
        scale = m/n
    # Interpolation can overshoot even when every input sample fits in 16 bits.
    # Keep the gain constant within the sentence and leave a little headroom.
    peak = np.max(np.abs(stretched), initial=0.)
    gain = min(scale, 31650/max(1.,float(peak)))
    return np.rint(stretched*gain).astype('<i2')


def mouth_plan(query, pcm):
    """Use timings where available. For zero-duration moras, fit the voiced envelope."""
    import numpy as np
    duration = len(pcm)/RATE
    units = []
    for phrase in query.get('accent_phrases', ()):
        for mora in phrase['moras']:
            units.append((mora['vowel'].lower(),float(mora.get('consonant_length') or 0),
                          float(mora.get('vowel_length') or 0)))
        if pause := phrase.get('pause_mora'):
            units.append(('pau',0.,float(pause.get('vowel_length') or 0)))
    if not units or duration <= .02:
        return []
    if sum(v for name,_,v in units if name != 'pau') > .08:
        speed = query['speedScale']
        start = query['prePhonemeLength'] * speed
        end = start + sum(c+v for _,c,v in units) + query['postPhonemeLength'] * speed
        scale = duration/end
        start *= scale
    else:
        hop = RATE//100
        audio = pcm[:len(pcm)//hop*hop].reshape(-1,hop).astype(np.float32)
        active = np.flatnonzero(np.mean(audio*audio,axis=1) > (.012*32768)**2)
        if not active.size:
            return []
        start = max(0,int(active[0])-1)/100
        end = min(duration,(int(active[-1])+2)/100)
        weights = dict(a=1.05,e=1.05,o=1.05,i=.90,u=.90,n=.80,cl=.45,pau=1.85)
        units = [(name,0.,weights.get(name,1.)) for name,_,_ in units]
        scale = (end-start)/sum(v for _,_,v in units)
    plan = []
    for name,consonant,length in units:
        start += consonant*scale
        stop = min(duration,start+length*scale)
        if stop > start:
            shape = name.upper() if name in ('a','i','u','e','o') else 'closed'
            plan.append(dict(start=start,end=stop,shape=shape))
        start = stop
    return plan


def join_plans(parts):
    plan = []
    offset = 0.
    for part in parts:
        plan.extend(dict(key,start=key['start']+offset,end=key['end']+offset)
                    for key in part.get('mouth_plan',()))
        offset += part['duration']
    return plan
