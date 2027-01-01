"""一文合成とストリーミング合成。入力が来るまで合成要求は出さない。"""

from contextlib import aclosing

from ravora.adapters.audio import EdgeError, wave_pcm
from ravora.settings import default_wavenet_voice, streaming_voice
from ravora.stream_pitch import pitch_shift_pcm


async def synthesize(client, text, *, chirp=False, language=None):
    language = language or client.language
    t = client.tts_types
    voice = streaming_voice(client.voice, language) if chirp else default_wavenet_voice(language)
    config = {'audio_encoding': t.AudioEncoding.LINEAR16, 'sample_rate_hertz': 24000, 'speaking_rate': 0.96}
    if not chirp:
        config['pitch'] = 2
    result = await client.tts.synthesize_speech(
        request=t.SynthesizeSpeechRequest(
            input=t.SynthesisInput(text=text),
            voice=t.VoiceSelectionParams(language_code=language, name=voice),
            audio_config=t.AudioConfig(**config),
        ),
        retry=None,
        timeout=20,
        metadata=(('x-goog-api-key', client.credential['tts_key']),),
    )
    return wave_pcm(result.audio_content)


async def synthesize_stream(client, texts, *, language=None):
    t = client.tts_types
    language = language or client.language
    voice = streaming_voice(client.voice, language)
    # Open the TTS stream with the first reply text, not before it: the service aborts an idle
    # stream (gRPC ABORTED, seen as PROVIDER_HTTP_409) after ~6 s without input, and the LLM's
    # first text took 5.5 s and more in later turns. Synthesis cannot start earlier anyway.
    texts = texts.__aiter__()
    try:
        first = await texts.__anext__()
    except StopAsyncIteration:
        return

    async def requests():
        yield t.StreamingSynthesizeRequest(
            streaming_config=t.StreamingSynthesizeConfig(
                voice=t.VoiceSelectionParams(language_code=language, name=voice),
                streaming_audio_config=t.StreamingAudioConfig(
                    audio_encoding=t.AudioEncoding.PCM,
                    sample_rate_hertz=24000,
                    speaking_rate=client.speaking_rate,
                ),
            )
        )
        yield t.StreamingSynthesizeRequest(input=t.StreamingSynthesisInput(text=first))
        async for text in texts:
            yield t.StreamingSynthesizeRequest(input=t.StreamingSynthesisInput(text=text))

    stream = await client.tts.streaming_synthesize(
        requests=requests(),
        retry=None,
        timeout=30,
        metadata=(('x-goog-api-key', client.credential['tts_key']),),
    )

    async def packets():
        async for response in stream:
            data = bytes(response.audio_content)
            if data:
                if len(data) % 2:
                    raise EdgeError('ODD_PCM_BYTES')
                yield data

    try:
        async with aclosing(pitch_shift_pcm(packets(), client.stream_pitch)) as converted:
            async for data in converted:
                yield data
    finally:
        stream.cancel()
