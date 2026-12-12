import asyncio
import struct
import time
from collections import deque

import pytest
from radio_audio import RadioMixer


class PCM:
    def __init__(self, value, frames):
        self.value, self.remaining = value, frames
        self.frames = 0
        self.last_frame = None
        self.cleaned = 0

    def read(self):
        if self.remaining <= 0:
            return b''
        self.remaining -= 1
        self.frames += 1
        self.last_frame = time.monotonic()
        return struct.pack('<h',self.value)*1920

    def cleanup(self):
        self.cleaned += 1


async def test_real_crossfade_has_no_empty_frames_between_two_tracks():
    first,second = PCM(1000,300),PCM(3000,300)
    ready = {'source':second,'info':{'duration':6}}
    incoming = deque([ready])
    transitions = []
    mixer = RadioMixer(first,{'duration':6},claim_next=lambda: incoming.popleft() if incoming else None,
                       on_transition=transitions.append,loop=asyncio.get_running_loop())
    done = asyncio.get_running_loop().create_future()
    mixer.set_future(done)
    def read_all():
        frames = []
        while frame := mixer.read():
            frames.append(frame)
        return frames
    frames = await asyncio.to_thread(read_all)
    await asyncio.sleep(0)
    assert len(frames) == 450  # 6 + 6 - 3 seconds, one continuous stream.
    assert all(len(frame)==3840 for frame in frames)
    values = [struct.unpack('<h',frame[:2])[0] for frame in frames]
    assert values[0] == 1000 and values[-1] == 3000
    assert 1900 < values[225] < 2100
    assert transitions == [ready]
    assert done.done()
    assert first.cleaned == 1
    mixer.cleanup()
    mixer.cleanup()
    assert second.cleaned == 1


async def test_no_prepared_track_keeps_original_audio_and_duration():
    source = PCM(-2000,300)
    mixer = RadioMixer(source,{'duration':6},claim_next=lambda:None,
                       on_transition=lambda _:None,loop=asyncio.get_running_loop())
    frames = []
    while frame := mixer.read():
        frames.append(frame)
    assert len(frames)==300
    assert all(struct.unpack('<h',frame[:2])[0]==-2000 for frame in frames)
    mixer.cleanup()


async def test_terminal_result_is_delivered_if_next_future_is_registered_late():
    mixer = RadioMixer(PCM(1000,1),{'duration':1},claim_next=lambda:None,
                       on_transition=lambda _:None,loop=asyncio.get_running_loop())
    mixer.audio_finished(None)
    done = asyncio.get_running_loop().create_future()
    mixer.set_future(done)
    assert await asyncio.wait_for(done,1) is None
    mixer.cleanup()
