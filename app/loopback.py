"""WASAPI capture with a wall-clock origin shared with gdigrab."""

import time
import wave


class Loopback:
    def __init__(self, path):
        import pyaudiowpatch as pa

        self._audio = pa.PyAudio()
        self._wav = None
        self._stream = None
        self.origin = None
        self._frames = 0
        self.error = None
        try:
            device = self._audio.get_default_wasapi_loopback()
            self._rate = int(device["defaultSampleRate"])
            channels = int(device["maxInputChannels"])
            self._stride = channels * 2
            self._wav = wave.open(str(path), "wb")
            self._wav.setparams((channels, 2, self._rate, 0, "NONE", "not compressed"))

            def capture(data, count, _timing, _status):
                # PortAudio WASAPI does not expose the capture packet timestamp.
                start = time.time() - count / self._rate
                if data is None:
                    data = bytes(count * self._stride)
                if self.origin is None:
                    self.origin = start
                position = round((start - self.origin) * self._rate)
                gap = position - self._frames
                try:
                    # Ignore callback jitter, but preserve silence when the endpoint
                    # goes idle and WASAPI stops delivering packets.
                    if gap > self._rate // 20:
                        while gap:
                            block = min(gap, self._rate)
                            self._wav.writeframesraw(bytes(block * self._stride))
                            self._frames += block
                            gap -= block
                    elif gap < -self._rate // 20:
                        skip = min(count, -gap)
                        count -= skip
                        data = data[skip * self._stride:]
                    self._wav.writeframesraw(data)
                    self._frames += count
                except OSError as exc:
                    self.error = exc
                    return None, pa.paAbort
                return None, pa.paContinue

            self._stream = self._audio.open(
                format=pa.paInt16, channels=channels, rate=self._rate, input=True,
                input_device_index=device["index"], stream_callback=capture,
                frames_per_buffer=max(1, self._rate // 100),
            )
        except Exception:
            self.close()
            raise

    def close(self):
        try:
            if self._stream is not None:
                self._stream.close()
        finally:
            try:
                if self._wav is not None:
                    self._wav.close()
            finally:
                self._audio.terminate()
