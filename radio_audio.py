"""Continuous PCM crossfade for automatic tracks only (48 kHz, stereo, s16le)."""
import audioop
import time

import discord


class RadioMixer(discord.AudioSource):
    def __init__(self, source, info, *, claim_next, on_transition, loop, fade_seconds=3):
        self.source = source
        self.info = info
        self.claim_next = claim_next
        self.on_transition = on_transition
        self.loop = loop
        self.fade_frames = max(1, int(fade_seconds * 50))
        self.frames = 0
        self.last_frame = None
        self.next_item = None
        self.fade_index = 0
        self.closed = False
        self.ended = False
        self.error = None
        self.future = None

    def set_future(self, future):
        self.future = future
        if self.ended:
            self.loop.call_soon(self._finish, self.error)

    def _finish(self, error):
        if self.future is not None and not self.future.done():
            self.future.set_result(error)

    def audio_finished(self, error):
        self.ended = True
        self.error = error
        self.loop.call_soon_threadsafe(self._finish, error)

    def _transition(self, item):
        self.on_transition(item)
        self._finish(None)

    def _promote(self):
        old = self.source
        item = self.next_item
        self.source = item['source']
        self.info = item['info']
        self.frames = self.fade_index
        self.next_item = None
        self.fade_index = 0
        old.cleanup()
        self.loop.call_soon_threadsafe(self._transition, item)

    def read(self):
        if self.closed:
            return b''
        duration_frames = int((self.info.get('duration') or 0) * 50)
        if self.next_item is None and (not duration_frames or self.frames >= duration_frames - self.fade_frames):
            self.next_item = self.claim_next()
            self.fade_index = 0
        frame = self.source.read()
        old_ended = not frame
        self.frames += bool(frame)
        if self.next_item is not None:
            incoming = self.next_item['source'].read()
            if not incoming:
                self.next_item['source'].cleanup()
                self.next_item = None
            else:
                self.fade_index += 1
                if frame:
                    weight = (self.fade_index - 1) / max(1, self.fade_frames - 1)
                    frame = audioop.add(audioop.mul(frame, 2, 1-weight), audioop.mul(incoming, 2, weight), 2)
                else:
                    frame = incoming
                if self.fade_index >= self.fade_frames or old_ended:
                    self._promote()
        if frame:
            self.last_frame = time.monotonic()
        return frame

    def is_opus(self):
        return False

    def cleanup(self):
        if self.closed:
            return
        self.closed = True
        self.source.cleanup()
        if self.next_item:
            self.next_item['source'].cleanup()
            self.next_item = None
