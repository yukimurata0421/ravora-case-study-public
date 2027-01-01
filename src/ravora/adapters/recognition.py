"""短い追認識とストリーミング認識。選択した認識器以外への再送はしない。"""

import time

from ravora.adapters.errors import EdgeError
from ravora.voice.capture import StreamingTranscript


async def recognize_tail(client, audio, model, billing):
    """短い録音専用の単発認識。ストリーミングAPIに蓄積音声を一括投入しない。"""
    from ravora.voice_tail import MAX_TAIL_SECONDS

    if not audio or len(audio) % 2 or len(audio) > MAX_TAIL_SECONDS * 32000:
        raise EdgeError('INVALID_TAIL_PCM')
    s = client.speech_types
    cfg = s.RecognitionConfig(
        explicit_decoding_config=s.ExplicitDecodingConfig(
            encoding=s.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
            sample_rate_hertz=16000,
            audio_channel_count=1,
        ),
        model=model,
        language_codes=['ja-JP'],
        features=s.RecognitionFeatures(enable_automatic_punctuation=True),
    )
    request = s.RecognizeRequest(
        recognizer=f'projects/{client.project}/locations/{client.stt_region}/recognizers/_',
        config=cfg,
        content=audio,
    )
    reply = await client.stt.recognize(
        request=request,
        retry=None,
        timeout=3,
        metadata=(
            ('authorization', 'Bearer ' + client.credential['access_token']),
            ('x-goog-user-project', client.project),
        ),
    )
    if 'total_billed_duration' in reply.metadata:
        billing['provider_billed_seconds'] = reply.metadata.total_billed_duration.total_seconds()
    return ' '.join(r.alternatives[0].transcript.strip() for r in reply.results if r.alternatives).strip()


async def transcribe_frames(
    client,
    frames,
    emit,
    *,
    model='chirp_2',
    timeout=45,
    language=None,
    billing_usage=None,
    max_seconds=30,
    speech_endpoint=None,
):
    if type(max_seconds) is not int or not 1 <= max_seconds <= 60:
        raise EdgeError('INVALID_STREAMING_STT_LIMIT')
    if client.recognizer is not None:
        if (
            (language or client.language) != 'ja-JP'
            or model != client.recognizer.model
            or billing_usage is None
        ):
            raise EdgeError('INVALID_STT_BINDING')
        options = {}
        if speech_endpoint is not None:
            if not client.recognizer.local or not (
                getattr(client.recognizer, 'pause_snapshots', False) is True
                or getattr(client.recognizer, 'tail_preview', False) is True
            ):
                raise EdgeError('INVALID_STT_BINDING')
            options['speech_endpoint'] = speech_endpoint
        return await client.recognizer.transcribe(
            frames, emit, timeout=timeout, billing_usage=billing_usage, max_seconds=max_seconds, **options
        )
    s = client.speech_types
    begin = time.monotonic()
    transcript = StreamingTranscript()
    events = []
    sent = 0
    language = language or client.language
    if language not in ('en-US', 'ja-JP'):
        raise EdgeError('INVALID_INPUT_LANGUAGE')
    config = s.StreamingRecognitionConfig(
        config=s.RecognitionConfig(
            explicit_decoding_config=s.ExplicitDecodingConfig(
                encoding=s.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
                audio_channel_count=1,
            ),
            model=model,
            language_codes=[language],
            features=s.RecognitionFeatures(enable_automatic_punctuation=True),
        ),
        streaming_features=s.StreamingRecognitionFeatures(
            interim_results=True, enable_voice_activity_events=True
        ),
    )

    async def requests():
        nonlocal sent
        yield s.StreamingRecognizeRequest(
            recognizer=f'projects/{client.project}/locations/{client.stt_region}/recognizers/_',
            streaming_config=config,
        )
        async for data in frames:
            sent += len(data)
            if not data or len(data) % 2 or len(data) > 25000 or sent > max_seconds * 32000:
                raise EdgeError('INVALID_STREAMING_PCM')
            yield s.StreamingRecognizeRequest(audio=data)
        await emit(
            {
                'kind': 'input_complete',
                'input_seconds': sent / 32000,
                'input_send_ms': (time.monotonic() - begin) * 1000,
            }
        )

    stream = await client.stt.streaming_recognize(
        requests=requests(),
        retry=None,
        timeout=timeout,
        metadata=(
            ('authorization', 'Bearer ' + client.credential['access_token']),
            ('x-goog-user-project', client.project),
        ),
    )
    async for response in stream:
        # Google reports a per-request total, including on some streams without text.
        if billing_usage is not None and 'total_billed_duration' in response.metadata:
            billing_usage['provider_billed_seconds'] = (
                response.metadata.total_billed_duration.total_seconds()
            )
        if response.speech_event_type:
            event = {
                'type': response.speech_event_type.name,
                'offset_ms': response.speech_event_offset.total_seconds() * 1000,
            }
            events.append(event)
            if event['type'] in ('SPEECH_ACTIVITY_BEGIN', 'SPEECH_ACTIVITY_END'):
                await emit({'kind': 'stt_activity', **event})
        snapshot = transcript.update(response.results)
        if snapshot and len(snapshot['text']) > 1000:
            stream.cancel()
            raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
        if snapshot:
            for result in response.results:
                offset = getattr(result, 'result_end_offset', None)
                if result.is_final and result.alternatives and offset:
                    snapshot['fixed_until_ms'] = int(offset.total_seconds() * 1000)
            await emit(snapshot)
    text = transcript.final
    if not text:
        raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
    return text, {
        'events': events,
        'final_segments': len(transcript.segments),
        'model': model,
        'endpoint': client.endpoints['stt'],
    }
