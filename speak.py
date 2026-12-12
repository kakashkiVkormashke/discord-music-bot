"""Piper runs only after the language model has exited. stdout is Discord PCM."""
import audioop
import json
import sys
from pathlib import Path

import onnxruntime as ort
from piper_tts import PiperConfig, PiperVoice, SynthesisConfig


def synthesize(model, text):
    settings = ort.SessionOptions()
    settings.intra_op_num_threads = 2
    settings.inter_op_num_threads = 1
    settings.enable_cpu_mem_arena = False
    config = PiperConfig.from_dict(json.loads(Path(str(model) + '.json').read_text('utf-8')))
    voice = PiperVoice(
        session=ort.InferenceSession(str(model), sess_options=settings, providers=['CPUExecutionProvider']),
        config=config,
    )
    pcm = bytearray()
    for chunk in voice.synthesize(text, SynthesisConfig(length_scale=0.97, volume=0.78)):
        if pcm:
            pcm.extend(bytes(4800 * 2))
        converted, _ = audioop.ratecv(chunk.audio_int16_bytes, 2, 1, chunk.sample_rate, 48000, None)
        pcm.extend(converted)
        if len(pcm) >= 12 * 96000:
            break
    if not pcm or not audioop.max(pcm, 2):
        raise ValueError('empty speech')
    return audioop.tostereo(bytes(pcm[:12 * 96000]), 2, 1, 1)


if __name__ == '__main__':
    sys.stdout.buffer.write(synthesize(sys.argv[1], sys.stdin.buffer.read(1024).decode('utf-8')))
