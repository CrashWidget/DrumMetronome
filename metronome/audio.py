from PyQt5.QtCore import QObject, QIODevice, pyqtSlot, pyqtSignal
from PyQt5.QtMultimedia import QAudioFormat, QAudioOutput, QAudioDeviceInfo, QAudio
import math
import struct


class ClickStreamDevice(QIODevice):
    """Continuous pull-mode PCM stream with sample-accurate click placement.

    The sound card's own clock drives timing: QAudioOutput pulls PCM from this
    device and clicks are written at exact frame offsets computed from the BPM,
    so click timing is immune to OS timer jitter at any tempo.
    """

    stepGenerated = pyqtSignal(int, int, bool, bool)  # step_index, beat_index, is_beat, is_accent
    barGenerated = pyqtSignal(int)  # bar_index

    def __init__(self, parent=None):
        super().__init__(parent)
        # Format-derived constants (set via configure_format)
        self._sample_rate = 44100
        self._bytes_per_frame = 2
        self._silence_frame = b"\x00\x00"
        self._normal_data = b""
        self._accent_data = b""

        # Sequencing parameters
        self._bpm = 100
        self._subdivision = 1
        self._beats_per_bar = 4
        self._accent_on_one = True
        self._mute_bars_on = 2
        self._mute_bars_off = 0
        self._frames_per_step = 44100 * 60.0 / 100.0

        # Transport state
        self._transport = False
        self._abs_pos = 0          # frames generated since stream opened
        self._next_step_pos = 0.0  # absolute frame position of the next click
        self._step_index = 0
        self._beat_index = 0
        self._bar_index = 0

        self._active = None   # (click bytes, byte offset) spilling into the next chunk
        self._injected = []   # one-shot clicks queued by play() (accent flags)

    # -- Configuration --
    def configure_format(self, sample_rate: int, bytes_per_frame: int, silence_frame: bytes):
        self._sample_rate = int(sample_rate)
        self._bytes_per_frame = int(bytes_per_frame)
        self._silence_frame = silence_frame
        self._active = None
        self._recompute_step()

    def set_clicks(self, normal_data: bytes, accent_data: bytes):
        self._normal_data = normal_data
        self._accent_data = accent_data
        self._active = None

    def set_timing(self, bpm: int, subdivision: int):
        self._bpm = max(1, int(bpm))
        self._subdivision = max(1, int(subdivision))
        self._recompute_step()
        # _next_step_pos is left alone so tempo changes never cause a phase
        # jump: the already-scheduled click stays put, later steps use the
        # new interval.

    def set_meter(self, beats_per_bar: int):
        self._beats_per_bar = max(1, int(beats_per_bar))
        self.reset_counters()

    def set_accent(self, on: bool):
        self._accent_on_one = bool(on)

    def set_mute(self, bars_on: int, bars_off: int):
        self._mute_bars_on = max(1, int(bars_on))
        self._mute_bars_off = max(0, int(bars_off))

    def reset_counters(self):
        self._step_index = 0
        self._beat_index = 0
        self._bar_index = 0

    def _recompute_step(self):
        self._frames_per_step = self._sample_rate * 60.0 / (self._bpm * self._subdivision)

    # -- Transport --
    def transport_start(self):
        self.reset_counters()
        self._next_step_pos = float(self._abs_pos)
        self._transport = True

    def transport_stop(self):
        self._transport = False

    def is_transport_running(self) -> bool:
        return self._transport

    def inject_click(self, accent: bool = False):
        self._injected.append(bool(accent))

    # -- QIODevice interface --
    def isSequential(self):
        return True

    def bytesAvailable(self):
        # Always report a healthy amount so the output never sees an underrun.
        return self._sample_rate * self._bytes_per_frame + super().bytesAvailable()

    def writeData(self, data):
        return 0

    def readData(self, maxlen):
        bpf = self._bytes_per_frame
        n_frames = int(maxlen) // bpf
        if n_frames <= 0:
            return bytes()
        out = bytearray(self._silence_frame * n_frames)

        # Finish a click that spilled over from the previous chunk
        if self._active is not None:
            data, off = self._active
            self._active = None
            self._place(out, 0, data, off)

        # One-shot test clicks
        while self._injected:
            accent = self._injected.pop(0)
            self._active = None
            self._place(out, 0, self._accent_data if accent else self._normal_data, 0)

        if self._transport and self._frames_per_step > 0:
            end_pos = self._abs_pos + n_frames
            if self._next_step_pos < self._abs_pos:
                self._next_step_pos = float(self._abs_pos)
            while self._next_step_pos < end_pos:
                frame_off = int(self._next_step_pos) - self._abs_pos
                is_accent, is_muted = self._advance_step()
                if not is_muted:
                    self._active = None  # a new click cuts off the previous one
                    self._place(out, frame_off * bpf,
                                self._accent_data if is_accent else self._normal_data, 0)
                self._next_step_pos += self._frames_per_step

        self._abs_pos += n_frames
        return bytes(out)

    def _place(self, out: bytearray, dst: int, data: bytes, off: int):
        n = min(len(out) - dst, len(data) - off)
        if n <= 0:
            return
        out[dst:dst + n] = data[off:off + n]
        if off + n < len(data):
            self._active = (data, off + n)

    def _advance_step(self):
        """Emit signals for the current step and advance counters.

        Returns (is_accent, is_muted) for the step just emitted.
        """
        is_beat = (self._step_index % self._subdivision) == 0
        current_beat = self._beat_index
        is_accent = self._accent_on_one and is_beat and current_beat == 0

        # Mute training (Gap Click): silence whole bars on a cycle
        is_muted = False
        if self._mute_bars_off > 0:
            cycle = self._mute_bars_on + self._mute_bars_off
            if (self._bar_index % cycle) >= self._mute_bars_on:
                is_muted = True

        self.stepGenerated.emit(self._step_index, current_beat, is_beat, is_accent)
        if is_beat:
            self._beat_index = (self._beat_index + 1) % self._beats_per_bar
        self._step_index += 1
        if self._step_index >= self._beats_per_bar * self._subdivision:
            self._step_index = 0
            self._beat_index = 0
            self._bar_index += 1
            self.barGenerated.emit(self._bar_index)
        return is_accent, is_muted


class ClickAudio(QObject):
    """Owns the audio device and the sample-accurate click stream.

    The stream (ClickStreamDevice) persists across device switches so the
    transport keeps running when the user changes output device.
    """
    deviceChanged = pyqtSignal(str, str)  # name, format_summary

    def __init__(self, parent=None):
        super().__init__(parent)
        self._device_info = QAudioDeviceInfo.defaultOutputDevice()
        self.format = None
        self.output = None
        self.stream = ClickStreamDevice(self)
        self._normal_sound = "Sine (High)"
        self._accent_sound = "Sine (High)"
        # Defer initialization to initialize() slot to ensure it runs in the worker thread

    @pyqtSlot(str, str)
    def set_sounds(self, normal: str, accent: str):
        """Updates the sound types used for normal and accent clicks."""
        self._normal_sound = normal
        self._accent_sound = accent
        if self.format:
            self._rebuild_clicks()

    def get_available_sounds(self):
        return ["Sine (High)", "Sine (Low)", "Triangle", "Woodblock"]

    def _get_sound_params(self, name: str, is_accent: bool):
        # Base parameters
        params = {"freq": 2200.0, "ms": 12, "vol": 0.6, "wave": "sine"}
        if is_accent:
            params["freq"] = 2800.0
            params["ms"] = 16
            params["vol"] = 0.9

        if name == "Sine (Low)":
            params["freq"] = 880.0 if not is_accent else 1100.0
            params["ms"] = 20
        elif name == "Triangle":
            params["freq"] = 1200.0 if not is_accent else 1600.0
            params["wave"] = "triangle"
            params["ms"] = 15
        elif name == "Woodblock":
            params["freq"] = 500.0 if not is_accent else 750.0
            params["ms"] = 40
            params["vol"] = 0.8 if not is_accent else 1.0

        return params

    def _rebuild_clicks(self):
        p_norm = self._get_sound_params(self._normal_sound, False)
        p_acc = self._get_sound_params(self._accent_sound, True)

        normal = self._make_click(
            freq=p_norm["freq"], ms=p_norm["ms"], volume=p_norm["vol"], waveform=p_norm["wave"]
        )
        accent = self._make_click(
            freq=p_acc["freq"], ms=p_acc["ms"], volume=p_acc["vol"], waveform=p_acc["wave"]
        )
        self.stream.set_clicks(normal, accent)

    @pyqtSlot()
    def initialize(self):
        """Initializes the audio output in the correct thread."""
        self._init_output(self._device_info)
        # Report initial state
        self.deviceChanged.emit(self.current_device_name(), self.negotiated_format_summary())

    # Public API: device management
    def list_output_devices(self):
        return QAudioDeviceInfo.availableDevices(QAudio.AudioOutput)

    def current_device_name(self) -> str:
        try:
            return self._device_info.deviceName()
        except Exception:
            return "(unknown)"

    @pyqtSlot(str)
    def set_output_device_by_name(self, name: str) -> bool:
        for info in self.list_output_devices():
            if info.deviceName() == name:
                self._init_output(info)
                self.deviceChanged.emit(self.current_device_name(), self.negotiated_format_summary())
                return True
        return False

    def negotiated_format_summary(self) -> str:
        if not self.format:
            return ""
        st_map = {
            QAudioFormat.Unknown: "Unknown",
            QAudioFormat.SignedInt: "SInt",
            QAudioFormat.UnSignedInt: "UInt",
            QAudioFormat.Float: "Float",
        }
        return f"{self.format.sampleRate()} Hz, {self.format.channelCount()} ch, {self.format.sampleSize()}‑bit {st_map.get(self.format.sampleType(), '')}"

    # Internal: (re)initialize output with device
    def _init_output(self, device_info: QAudioDeviceInfo):
        # Stop and delete previous output if present
        try:
            if self.output is not None:
                self.output.stop()
                self.output.deleteLater()
        except Exception:
            pass
        self.output = None
        self._device_info = device_info

        # Desired baseline format
        desired = QAudioFormat()
        desired.setSampleRate(44100)
        desired.setChannelCount(1)
        desired.setSampleSize(16)
        desired.setCodec("audio/pcm")
        desired.setByteOrder(QAudioFormat.LittleEndian)
        desired.setSampleType(QAudioFormat.SignedInt)

        if not device_info.isFormatSupported(desired):
            self.format = device_info.nearestFormat(desired)
        else:
            self.format = desired

        # Push format constants and click waveforms to the stream generator
        channels = int(self.format.channelCount())
        bytes_per_frame = channels * self._bytes_per_sample()
        silence_frame = self._pack_sample(0.0) * channels
        self.stream.configure_format(self.format.sampleRate(), bytes_per_frame, silence_frame)
        self._rebuild_clicks()

        if not self.stream.isOpen():
            self.stream.open(QIODevice.ReadOnly)

        self.output = QAudioOutput(device_info, self.format, self)
        try:
            # ~80 ms of buffered audio: enough headroom against pull jitter,
            # low enough that clicks stay responsive.
            self.output.setBufferSize(int(self.format.sampleRate() * bytes_per_frame * 0.08))
        except Exception:
            pass

        # Pull mode: the device clock drains the stream continuously
        self.output.start(self.stream)

    # -- Sample encoding for the negotiated format --
    def _bytes_per_sample(self) -> int:
        size = int(self.format.sampleSize())
        if self.format.sampleType() == QAudioFormat.Float and size == 32:
            return 4
        if size in (8, 16, 32):
            return size // 8
        return 2

    def _pack_sample(self, vf: float) -> bytes:
        """Encode one sample value (-1..1) as bytes in the negotiated format."""
        vf = max(-1.0, min(1.0, vf))
        size = int(self.format.sampleSize())
        stype = self.format.sampleType()
        little = self.format.byteOrder() == QAudioFormat.LittleEndian
        if stype == QAudioFormat.Float and size == 32:
            return struct.pack('<f' if little else '>f', float(vf))
        if size == 8:
            # 8-bit PCM in Qt is typically UnsignedInt
            if stype == QAudioFormat.UnSignedInt:
                ival = int((vf * 0.5 + 0.5) * 255)  # map -1..1 to 0..255
            else:
                ival = int(vf * 127)
            return bytes([ival & 0xFF])
        if size == 32:
            if stype == QAudioFormat.UnSignedInt:
                ival = int((vf * 0.5 + 0.5) * 0xFFFFFFFF)
            else:
                ival = int(vf * 0x7FFFFFFF)
            return struct.pack('<I' if little else '>I', ival & 0xFFFFFFFF)
        # 16-bit and fallback
        if stype == QAudioFormat.UnSignedInt:
            ival = int((vf * 0.5 + 0.5) * 65535)
        else:
            ival = int(vf * 32767)
        return struct.pack('<H' if little else '>H', ival & 0xFFFF)

    def _make_click(self, freq: float, ms: int, volume: float, waveform: str = 'sine') -> bytes:
        sr = int(self.format.sampleRate())
        channels = int(self.format.channelCount())
        n_samples = int(sr * (ms / 1000.0))
        tau = max(1.0, n_samples / 6.0)

        frames = bytearray()
        for i in range(n_samples):
            t = i / float(sr)
            env = math.exp(-i / tau)

            phase = 2 * math.pi * freq * t
            if waveform == 'sine':
                sample = math.sin(phase)
            elif waveform == 'triangle':
                # Triangle: (2/pi) * arcsin(sin(2*pi*f*t))
                # Clamp sin output to avoid domain errors in asin due to float precision
                s_val = math.sin(phase)
                if s_val > 1.0: s_val = 1.0
                elif s_val < -1.0: s_val = -1.0
                sample = (2.0 / math.pi) * math.asin(s_val)
            elif waveform == 'square':
                sample = 1.0 if math.sin(phase) > 0 else -1.0
            else:
                sample = math.sin(phase)

            sample *= env * volume
            frames += self._pack_sample(sample) * channels

        return bytes(frames)

    # -- Engine hooks --
    def stream_ready(self) -> bool:
        return self.output is not None and self.stream.isOpen()

    def ensure_output_running(self):
        """Restart the output if a device hiccup stopped it."""
        if self.output is not None and self.output.state() == QAudio.StoppedState:
            self.output.start(self.stream)

    @pyqtSlot(bool)
    def play(self, accent: bool = False):
        """Queue an immediate one-shot click (used by the Test button)."""
        if not self.stream_ready():
            return
        self.ensure_output_running()
        self.stream.inject_click(accent)
