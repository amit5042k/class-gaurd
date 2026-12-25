"""Joins recorded pictures into one MP4 file just as the camera coded them: nothing
is lost and it takes little work.

A recorder's files come as MPEG program stream (Hikvision) or DHAV (Dahua, CP Plus),
its playback as single pictures. G.711 sound becomes AAC, as MP4 players expect.
"""
import errno
import io
import logging
from collections import OrderedDict
from fractions import Fraction
from typing import Callable, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

CLOCK = 90000
BREAK_S = 2.0          # pictures further apart: a gap in the recording, closed up in the film
REMEMBER = 60          # keyframes remembered, to notice when a new part repeats the end
AAC_BLOCK = 1024
AAC_RATES = (8000, 16000, 32000, 44100, 48000)


class ConvertError(Exception):
    """These pictures can't be put into an MP4."""


class NewFormat(Exception):
    """The picture size or its coding changed here: this belongs into another file."""


class Mp4Joiner:
    """Moments are in seconds after the start of the period somebody asked for. A film can
    only begin with a keyframe, so it starts with the last one before that moment."""

    def __init__(self, path: str, length: float):
        self.path, self.length = path, length
        self.pictures = 0
        self.first: Optional[float] = None     # moments of the first and the last picture
        self.last: Optional[float] = None
        self.breaks: List[Tuple[float, float]] = []
        self._out = self._video = self._sound = None
        self._codec, self._params, self._format = "", b"", None
        self._shift = 0.0                      # time in the film = moment + this
        self._step = 1 / 25                    # normal distance of two pictures
        self._dts = -1
        self._keys = OrderedDict()             # the last keyframes: (number, moment)
        self._rate, self._sent, self._samples = 0, 0, np.zeros(0, np.int16)
        self.begin_part("h264")

    # -------------------------------------------------------------- parts
    def begin_part(self, codec: str, params: bytes = b"", begins: float = 0.0,
                   ends: float = float("inf")):
        """Another file or connection follows; its pictures from `begins` to `ends` are
        wanted. params: picture settings, for keyframes that come without them."""
        self._codec = codec
        self._params = params if params.startswith(b"\x00\x00") else b""
        self._begins, self._ends = begins, min(ends, self.length)
        self._held = []                        # since the last keyframe before the beginning
        self._started = False
        self._repeats: Optional[int] = None    # pictures it repeats from the part before

    def add_file(self, path: str, kind: Optional[str], begins: float, ends: float,
                 zero: Optional[float] = None, clock: float = 0.0,
                 check: Callable[[], None] = lambda: None) -> bool:
        """Add the pictures of a recorder's file. Its first picture was recorded at `zero`;
        without that, the file has a clock of its own, on which the asked period starts at
        `clock`. check() is called now and then and may raise to stop. Returns False if
        there was no picture for the period in it."""
        import av
        try:
            src = av.open(path, format=kind)
        except (av.FFmpegError, OSError, ValueError) as e:
            raise ConvertError(str(e)) from None
        before = self.pictures
        with src:
            if not src.streams.video:
                raise ConvertError("there are no pictures in it")
            video = src.streams.video[0]
            codec = video.codec_context.name
            if codec not in ("h264", "hevc"):
                raise ConvertError(f"its pictures are coded as {codec}")
            sound = src.streams.audio[0] if src.streams.audio else None
            self.begin_part(codec, bytes(video.codec_context.extradata or b""), begins, ends)
            if self._out is None:
                self._rate = _sound_rate(sound)
            first = None
            try:
                for n, (packet, t) in enumerate(_timed(src, video, sound)):
                    if n % 50 == 0:
                        check()
                    first = t if first is None else first
                    at = t - clock if zero is None else t - first + zero
                    if packet.stream_index != video.index:
                        self._add_sound(packet, at)
                    elif not self.add_picture(bytes(packet), packet.is_keyframe, at,
                                              _delay(packet)):
                        break                  # past the end
            except av.FFmpegError as e:        # (of reading; writing raises other errors)
                logger.info("%s ends damaged: %s", path, e)      # what came before is fine
        return self.pictures > before

    def add_picture(self, data: bytes, key: bool, at: float, delay: float = 0.0) -> bool:
        """One picture recorded at the moment `at`. False: it is past the end."""
        if at >= self._ends:
            return False
        if self._started:
            self._write(data, key, at, delay)
            return True
        if key:
            self._held = []
        elif not self._held:
            return True                        # nothing to build on yet
        self._held.append((data, key, at, delay))
        if at >= self._begins:
            self._started = True
            held, self._held = self._held, []
            for picture in held:
                self._write(*picture)
        return True

    def known(self, data: bytes) -> Optional[float]:
        """The moment of a keyframe that is in the film already."""
        return self._keys.get(self._mark(data), (0, None))[1]

    def _mark(self, data: bytes) -> int:
        """What identifies a keyframe: its picture data. Start codes and settings around it
        differ between a file and the playback of the same recording."""
        units = [u.rstrip(b"\x00") for u in data.split(b"\x00\x00\x01") if u]
        picture = [u for u in units if u and (
            16 <= u[0] >> 1 & 63 <= 21 if self._codec == "hevc" else u[0] & 31 == 5)]
        return hash(tuple(picture or units))

    # ------------------------------------------------------------ writing
    def _write(self, data: bytes, key: bool, at: float, delay: float):
        import av
        joint = self._repeats is None
        if joint:
            number = self._keys.get(self._mark(data), (self.pictures, 0))[0]
            self._repeats = self.pictures - number
            joint = not self._repeats
            if joint:
                self._check_format(data)
        if self._repeats:                      # go on from here, on this part's clock
            self._repeats -= 1
            self._last_at, self._shift = at, self._dts / CLOCK - at
            return
        if self._out is None:
            self._open(data)
        self._advance(at, joint)
        packet = av.Packet(data)
        packet.stream, packet.time_base = self._video, Fraction(1, CLOCK)
        self._dts = max(self._dts + 1, round((at + self._shift) * CLOCK))
        packet.dts, packet.pts = self._dts, self._dts + round(max(0.0, delay) * CLOCK)
        packet.duration, packet.is_keyframe = max(1, round(self._step * CLOCK)), key
        self._mux(packet)
        if key:
            self._keys[self._mark(data)] = self.pictures, at
            if len(self._keys) > REMEMBER:
                self._keys.popitem(last=False)
        self.pictures += 1
        self.first = at if self.first is None else self.first
        self.last = at

    def _advance(self, at: float, joint: bool):
        """Where the film goes on. Its time follows the recording's, so that small errors in
        the recorder's times don't add up. Gaps are closed up, and files that seem to overlap
        (their times are whole seconds) simply follow each other."""
        if not self.pictures:
            self._shift = -at
        else:
            step = at - self._last_at
            if step > BREAK_S:
                self.breaks.append((self._last_at, at))
            if step > BREAK_S or step < -BREAK_S or (joint and step <= 0):
                self._shift = self._dts / CLOCK + self._step - at
            elif 0.001 < step <= 1:
                self._step = step
        self._last_at = at

    def _mux(self, packet):
        import av
        try:
            self._out.mux(packet)
        except av.FFmpegError as e:
            if isinstance(e, ValueError) or e.errno == errno.EINVAL:
                raise ConvertError(str(e)) from None
            raise OSError(e.errno, e.strerror) from None        # e.g. the disk is full

    def _look(self, data: bytes):
        """The stream description FFmpeg reads from a keyframe."""
        import av
        try:
            src = av.open(io.BytesIO(self._params + data), format=self._codec)
            video = src.streams.video[0]
        except (av.FFmpegError, IndexError, ValueError) as e:
            raise ConvertError(str(e)) from None
        if not video.codec_context.width:
            src.close()
            raise ConvertError("its pictures can't be read (is the recording encrypted?)")
        return src, video

    def _check_format(self, data: bytes):
        src, video = self._look(data)
        size = (self._codec, video.codec_context.width, video.codec_context.height)
        src.close()
        if self._format not in (None, size):
            raise NewFormat(f"{self._format} -> {size}")
        self._format = size

    def _open(self, data: bytes):
        import av
        src, video = self._look(data)
        self._out = av.open(self.path, "w", format="mp4")
        self._video = self._out.add_stream_from_template(video) \
            if hasattr(self._out, "add_stream_from_template") else \
            self._out.add_stream(template=video)
        src.close()
        if self._codec == "hevc":
            self._video.codec_tag = "hvc1"     # phones and Windows don't open "hev1"
        if self._rate:
            try:
                self._resampler = av.AudioResampler(format="s16", layout="mono",
                                                    rate=self._rate)
                sound = self._out.add_stream("aac", rate=self._rate)
                sound.layout, sound.bit_rate = "mono", 32000
                self._sound = sound
            except Exception as e:
                logger.warning("The film has no sound: %s", e)

    # -------------------------------------------------------------- sound
    def _add_sound(self, packet, at: float):
        """Without holes: silence fills them. Sound is a bonus: when something is wrong
        with it, the film goes on without."""
        if self._sound is None or not self._started or at >= self._ends or at < -self._shift:
            return
        try:
            new = [f.to_ndarray().reshape(-1) for frame in packet.decode()
                   for f in self._resampler.resample(frame)]
            have = self._sent + len(self._samples)
            missing = round((at + self._shift) * self._rate) - have
            if missing < -self._rate // 2:
                return                         # it was there before
            if missing > self._rate // 5:
                new.insert(0, np.zeros(missing, np.int16))
            self._samples = np.concatenate([self._samples, *new])
            while len(self._samples) >= AAC_BLOCK:
                self._encode(self._samples[:AAC_BLOCK])
                self._samples = self._samples[AAC_BLOCK:]
        except Exception as e:
            logger.warning("The film goes on without sound: %s", e)
            self._sound = None

    def _encode(self, samples):
        import av
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate, frame.time_base = self._rate, Fraction(1, self._rate)
        frame.pts = self._sent
        self._sent += len(samples)
        for packet in self._sound.encode(frame):
            self._out.mux(packet)

    @property
    def sound(self) -> bool:
        return self._sent > 0

    @property
    def end(self) -> float:
        """The moment up to which the last picture is shown."""
        return (self.last or 0.0) + self._step

    # -------------------------------------------------------------- end
    def close(self) -> bool:
        """Finish the file. False if there is none, because no picture came."""
        out, self._out = self._out, None
        if out is None:
            return False
        try:
            if self._sound is not None:
                for packet in self._sound.encode(None):
                    out.mux(packet)
        except Exception as e:                 # the pictures matter more than the last sound
            logger.info("End of the sound: %s", e)
        out.close()
        return self.pictures > 0


def _sound_rate(sound) -> int:
    if sound is None or not sound.codec_context.sample_rate:
        return 0
    rate = sound.codec_context.sample_rate
    return rate if rate in AAC_RATES else 16000


def _delay(packet) -> float:
    """How much later than decoded a picture is shown (0 for nearly all cameras)."""
    if packet.pts is None or packet.dts is None:
        return 0.0
    return float((packet.pts - packet.dts) * packet.time_base)


def _timed(src, video, sound):
    """(packet, seconds) of a file. Pictures that carry no time of their own are spread
    evenly between the ones that do."""
    waiting, last, step = [], None, 1 / 25
    for packet in src.demux([s for s in (video, sound) if s is not None]):
        if not packet.size:
            continue                           # marks the end
        stamp = packet.dts if packet.dts is not None else packet.pts
        t = None if stamp is None else float(stamp * packet.time_base)
        if packet.stream_index != video.index:
            if t is not None:
                yield packet, t
            continue
        if t is None and len(waiting) < 500:
            waiting.append(packet)
            continue
        if t is None:                          # no times at all: count the pictures
            t = (last or 0.0) + (len(waiting) + 1) * step
        elif last is not None and 0 < t - last < BREAK_S * (len(waiting) + 1):
            step = (t - last) / (len(waiting) + 1)
        for i, early in enumerate(waiting):
            yield early, t - (len(waiting) - i) * step
        waiting, last = [], t
        yield packet, t
    for i, late in enumerate(waiting, 1):
        yield late, (last or 0.0) + i * step
