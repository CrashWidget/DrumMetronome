from PyQt5.QtCore import QObject, QTimer, pyqtSignal, Qt, QElapsedTimer, pyqtSlot


class MetronomeEngine(QObject):
    """Holds tempo/meter state and relays step events to the UI and routines.

    Timing normally comes from the audio stream (sample-accurate, clocked by
    the sound card — see ClickStreamDevice in audio.py), which is immune to
    OS timer jitter at high BPM. A QTimer path remains as a visual-only
    fallback when no audio output is available.
    """

    tick = pyqtSignal(int, int, bool, bool)  # step_index, beat_index, is_beat, is_accent
    click = pyqtSignal(bool)  # is_accent (fallback mode only; the stream renders its own clicks)
    barAdvanced = pyqtSignal(int)  # bar_index
    bpmChanged = pyqtSignal(int)
    runningChanged = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._bpm = 100
        self._beats_per_bar = 4
        self._subdivision = 1  # per beat
        self._accent_on_one = True

        self._mute_bars_on = 2
        self._mute_bars_off = 0

        # Audio stream master clock (attached via attach_audio)
        self._audio = None
        self._stream_mode = False

        # Timer is created in initialize() to ensure thread affinity
        self._timer = None
        self._running = False

        self._step_index = 0
        self._beat_index = 0
        self._bar_index = 0

        # High-resolution scheduling (fallback mode)
        self._clock = QElapsedTimer()
        self._step_ns = 0
        self._next_due_ns = 0

        self._recompute_interval()

    def attach_audio(self, audio):
        """Wire the sample-accurate audio stream as the master clock.

        Call before moveToThread; engine and audio must share thread affinity.
        """
        self._audio = audio
        audio.stream.stepGenerated.connect(self._on_stream_step)
        audio.stream.barGenerated.connect(self._on_stream_bar)

    @pyqtSlot()
    def initialize(self):
        """Create fallback timer in the worker thread."""
        if self._timer is not None:
            return
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timeout)

    # Properties
    @property
    def bpm(self) -> int:
        return self._bpm

    @pyqtSlot(int)
    def set_bpm(self, bpm: int):
        bpm = max(20, min(400, int(bpm)))
        if bpm != self._bpm:
            self._bpm = bpm
            self._recompute_interval()
            self._push_timing()
            self.bpmChanged.emit(self._bpm)

    @property
    def beats_per_bar(self) -> int:
        return self._beats_per_bar

    @pyqtSlot(int)
    def set_beats_per_bar(self, beats: int):
        beats = max(1, min(12, int(beats)))
        if beats != self._beats_per_bar:
            self._beats_per_bar = beats
            self._reset_counters()
            if self._audio is not None:
                self._audio.stream.set_meter(beats)

    @property
    def subdivision(self) -> int:
        return self._subdivision

    @pyqtSlot(int)
    def set_subdivision(self, subdiv: int):
        subdiv = max(1, min(12, int(subdiv)))
        if subdiv != self._subdivision:
            self._subdivision = subdiv
            self._recompute_interval()
            self._reset_counters()
            self._push_timing()
            if self._audio is not None:
                self._audio.stream.reset_counters()

    @property
    def accent_on_one(self) -> bool:
        return self._accent_on_one

    @pyqtSlot(bool)
    def set_accent_on_one(self, on: bool):
        self._accent_on_one = bool(on)
        if self._audio is not None:
            self._audio.stream.set_accent(self._accent_on_one)

    @property
    def mute_bars_on(self) -> int:
        return self._mute_bars_on

    @pyqtSlot(int)
    def set_mute_bars_on(self, bars: int):
        self._mute_bars_on = max(1, int(bars))
        self._push_mute()

    @property
    def mute_bars_off(self) -> int:
        return self._mute_bars_off

    @pyqtSlot(int)
    def set_mute_bars_off(self, bars: int):
        self._mute_bars_off = max(0, int(bars))
        self._push_mute()

    def is_running(self) -> bool:
        return self._running

    def _push_timing(self):
        if self._audio is not None:
            self._audio.stream.set_timing(self._bpm, self._subdivision)

    def _push_mute(self):
        if self._audio is not None:
            self._audio.stream.set_mute(self._mute_bars_on, self._mute_bars_off)

    def _push_all_params(self):
        stream = self._audio.stream
        stream.set_timing(self._bpm, self._subdivision)
        stream.set_meter(self._beats_per_bar)
        stream.set_accent(self._accent_on_one)
        stream.set_mute(self._mute_bars_on, self._mute_bars_off)

    @pyqtSlot()
    def start(self):
        if self._running:
            return
        if self._audio is not None and self._audio.stream_ready():
            # Audio-clock mode: the stream schedules clicks sample-accurately
            self._stream_mode = True
            self._push_all_params()
            self._audio.ensure_output_running()
            self._audio.stream.transport_start()
        else:
            # Visual-only fallback: no audio device available
            self._stream_mode = False
            if self._timer is None:
                self.initialize()
            self._clock.start()
            now_ns = self._clock.nsecsElapsed()
            self._next_due_ns = now_ns + self._step_ns
            self._schedule_next(now_ns)
        self._running = True
        self.runningChanged.emit(True)

    @pyqtSlot()
    def stop(self):
        if self._running:
            if self._stream_mode and self._audio is not None:
                self._audio.stream.transport_stop()
            if self._timer is not None:
                self._timer.stop()
            self._running = False
            self.runningChanged.emit(False)

    # -- Stream-driven events (audio clock is master) --
    def _on_stream_step(self, step_idx: int, beat_idx: int, is_beat: bool, is_accent: bool):
        if self._running and self._stream_mode:
            self.tick.emit(step_idx, beat_idx, is_beat, is_accent)

    def _on_stream_bar(self, bar_idx: int):
        if self._running and self._stream_mode:
            self.barAdvanced.emit(bar_idx)

    def _reset_counters(self):
        self._step_index = 0
        self._beat_index = 0
        self._bar_index = 0

    def _recompute_interval(self):
        # Interval per subdivision step in ms
        # One beat duration (quarter) = 60000 / bpm
        # Subdivide beat by _subdivision
        subdiv = max(1, self._subdivision)

        # High-resolution nanoseconds for precise scheduling
        self._step_ns = int((60_000_000_000) / (self._bpm * subdiv))

        # If running, we do NOT reset next_due_ns here.
        # We allow the existing timer/loop to pick up the new step size naturally.
        # This prevents phase jumps and double-scheduling when set_bpm is called inside a tick.

    def _on_timeout(self):
        try:
            if not self._running:
                return
            steps_per_bar = self._beats_per_bar * self._subdivision
            is_beat = (self._step_index % self._subdivision) == 0
            # Accent decision based on current beat BEFORE incrementing
            current_beat = self._beat_index
            is_first_beat = is_beat and current_beat == 0
            is_accent = self._accent_on_one and is_first_beat

            self.tick.emit(self._step_index, current_beat, is_beat, is_accent)

            # Emit click signal for audio handling (decoupled from UI)
            if is_beat or self._subdivision > 1:
                # Check for mute training (Gap Click)
                is_muted = False
                if self._mute_bars_off > 0:
                    cycle = self._mute_bars_on + self._mute_bars_off
                    if (self._bar_index % cycle) >= self._mute_bars_on:
                        is_muted = True

                if not is_muted:
                    self.click.emit(is_accent)

            # Advance counters AFTER emitting
            if is_beat:
                self._beat_index = (self._beat_index + 1) % self._beats_per_bar
            self._step_index += 1
            if self._step_index >= steps_per_bar:
                self._step_index = 0
                self._beat_index = 0
                self._bar_index += 1
                self.barAdvanced.emit(self._bar_index)

            # Compute and schedule next precise timeout with drift compensation
            now_ns = self._clock.nsecsElapsed()
            # Advance next_due by exactly one step duration from previous target
            self._next_due_ns += self._step_ns
            # If we fell behind by more than one step, jump ahead but do not spam multiple ticks
            if self._next_due_ns <= now_ns:
                # place it at now + small lead to catch the next grid cleanly
                missed = (now_ns - self._next_due_ns) // max(1, self._step_ns) + 1
                self._next_due_ns += missed * self._step_ns
            self._schedule_next(now_ns)
        except Exception as e:
            print(f"Error in metronome engine: {e}")
            import traceback
            traceback.print_exc()

    def _schedule_next(self, now_ns: int):
        delay_ns = max(0, self._next_due_ns - now_ns)
        # Convert to milliseconds for QTimer, but keep sub-ms by rounding down to 0 when very small
        delay_ms = int(delay_ns / 1_000_000)
        # Use 0 to schedule ASAP if under 1ms
        self._timer.start(max(0, delay_ms))


class TempoLadderRoutine(QObject):
    stateChanged = pyqtSignal(bool)
    routineFinished = pyqtSignal()

    def __init__(self, engine: MetronomeEngine, parent=None):
        super().__init__(parent)
        self._engine = engine
        self._running = False

        self._start_bpm = 100
        self._end_bpm = 120
        self._step_bpm = 5
        self._bars_per_step = 4

        self._bar_counter = 0

    @pyqtSlot(int, int, int, int)
    def configure(self, start_bpm: int, end_bpm: int, step_bpm: int, bars_per_step: int):
        self._start_bpm = start_bpm
        self._end_bpm = end_bpm
        self._step_bpm = step_bpm
        self._bars_per_step = bars_per_step

    @pyqtSlot()
    def start(self):
        if self._running:
            return

        self._running = True
        self._bar_counter = 0

        # Set initial BPM
        self._engine.set_bpm(self._start_bpm)

        # Connect to bar signal
        # Avoid duplicate connection if safe, but disconnect/connect is safer
        try:
            self._engine.barAdvanced.disconnect(self._on_bar_advanced)
        except TypeError:
            pass  # wasn't connected

        self._engine.barAdvanced.connect(self._on_bar_advanced)

        self.stateChanged.emit(True)

    @pyqtSlot()
    def stop(self):
        if not self._running:
            return

        self._running = False
        try:
            self._engine.barAdvanced.disconnect(self._on_bar_advanced)
        except TypeError:
            pass

        self.stateChanged.emit(False)

    def is_running(self) -> bool:
        return self._running

    @pyqtSlot(int)
    def _on_bar_advanced(self, bar_idx: int):
        if not self._running:
            return

        self._bar_counter += 1
        if self._bar_counter < self._bars_per_step:
            return

        self._bar_counter = 0
        current_bpm = self._engine.bpm

        # Check if we just finished the final segment
        if current_bpm == self._end_bpm:
            self.stop()
            self.routineFinished.emit()
            return

        # Calculate next
        if self._start_bpm <= self._end_bpm:
            # Going up
            next_bpm = current_bpm + self._step_bpm
            if next_bpm >= self._end_bpm:
                next_bpm = self._end_bpm
        else:
            # Going down
            next_bpm = current_bpm - self._step_bpm
            if next_bpm <= self._end_bpm:
                next_bpm = self._end_bpm

        self._engine.set_bpm(next_bpm)
