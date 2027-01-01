"""The local speech service (scripts/stt-server): silence is not sent to the
model, voice activity is checked on the way, and the language is chosen among
those spoken here."""
import importlib.util
import logging
import os
import sys
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
SERVER = Path(__file__).resolve().parents[2] / "scripts" / "stt-server" / "server.py"


@pytest.fixture(scope="module")
def server():
    if not SERVER.exists():
        pytest.skip("scripts/ is not part of this checkout")
    spec = importlib.util.spec_from_file_location("stt_server_under_test", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _noise(level: float, seconds: float = 3) -> "np.ndarray":
    return np.random.default_rng(1).normal(0, level, int(16000 * seconds))


def test_silence_and_steady_noise_are_nobody_speaking(server):
    assert server.nobody_speaks(np.zeros(48000))
    assert server.nobody_speaks(_noise(0.02))
    assert server.nobody_speaks(np.zeros(100))


def _tone(level: float, n: int) -> "np.ndarray":
    t = np.arange(n) / 16000
    return level * np.sin(2 * np.pi * 440 * t)


def _speech_like(seconds: float) -> "np.ndarray":
    """Loud and quiet tone turns, roughly as syllables do."""
    n = int(16000 * seconds)
    out = np.zeros(n)
    pos = 0
    while pos < n:
        loud = min(4000, n - pos)  # 0.25 s loud
        out[pos : pos + loud] = _tone(0.2, loud)
        pos += loud
        quiet = min(1600, n - pos)  # 0.10 s quiet
        out[pos : pos + quiet] = _tone(0.001, quiet)
        pos += quiet
    return out


def test_bursts_over_noise_are_somebody_speaking(server):
    sound = _noise(0.002)
    for start in range(4000, 44000, 8000):
        sound[start : start + 4000] += _noise(0.05, 0.25)
    assert not server.nobody_speaks(sound)


@pytest.mark.parametrize("at", ["start", "middle", "end"])
def test_a_short_sentence_anywhere_in_a_long_silence_is_somebody_speaking(server, at):
    sound = np.zeros(16000 * 45)
    speech = _speech_like(2.4)
    start = {"start": 0, "middle": len(sound) // 2, "end": len(sound) - len(speech)}[at]
    sound[start : start + len(speech)] = speech
    assert not server.nobody_speaks(sound)


def test_two_seconds_of_speech_in_ten_minutes_is_somebody_speaking(server):
    sound = np.zeros(16000 * 600)
    speech = _speech_like(2.0)
    start = len(sound) // 2
    sound[start : start + len(speech)] = speech
    assert not server.nobody_speaks(sound)


def test_a_single_click_or_a_few_loud_frames_is_nobody_speaking(server):
    one_click = np.zeros(16000)
    one_click[8000:8000 + 1440] = _tone(0.8, 1440)  # a few frames
    assert server.nobody_speaks(one_click)
    in_noise = _noise(0.002, 3)
    in_noise[16000:16000 + 960] = _tone(0.8, 960)  # 2 frames
    assert server.nobody_speaks(in_noise)


def test_one_short_word_is_somebody_speaking(server):
    sound = _noise(0.001, 20)
    sound[128000 : 128000 + 2400] += _tone(0.02, 2400)  # 0.15 s, quiet: "Stop."
    assert not server.nobody_speaks(sound)


def test_a_steady_fan_and_low_noise_are_nobody_speaking(server):
    assert server.nobody_speaks(_noise(0.005, 10))
    assert server.nobody_speaks(_noise(0.02, 10))


def test_speech_like_turns_over_a_fan_are_somebody_speaking(server):
    sound = _noise(0.02, 10)
    speech = _speech_like(2.4)
    sound[40000 : 40000 + len(speech)] += speech
    assert not server.nobody_speaks(sound)


def test_the_language_is_one_of_those_spoken_here(server):
    seen = {"ru": 0.8, "de": 0.05, "en": 0.07}
    assert server.choose_language(seen, ["de", "en"]) == "de"  # close: the first one
    assert server.choose_language({"ru": 0.8, "de": 0.004, "en": 0.19}, ["de", "en"]) == "en"
    assert server.choose_language(seen, []) is None  # not limited: the model guesses
    assert server.choose_language(seen, ["xx"]) is None


def test_a_short_word_at_the_very_end_is_somebody_speaking(server):
    sound = _noise(0.002)
    sound[-3200:] += _tone(0.2, 3200)  # 0.2 s word at the very end
    assert not server.nobody_speaks(sound)


class _StandInVad:
    def __init__(self, probabilities):
        if isinstance(probabilities, (int, float)):
            self._seq = None
            self._value = float(probabilities)
        else:
            self._seq = list(probabilities)
            self._i = 0
            self._value = None

    def run(self, outputs, feed):
        if self._seq is None:
            p = self._value
        else:
            p = self._seq[self._i]
            self._i += 1
        return np.array([[p]], dtype=np.float32), feed["state"]


def _frames_probs(total_frames, *runs):
    probs = [0.1] * total_frames
    for start, end in runs:
        for i in range(start, end):
            probs[i] = 0.9
    return probs


def test_several_clicks_in_a_row_are_decided_by_the_detector(server, monkeypatch):
    sound = _noise(0.002)
    for i in range(4):
        start = 24000 + i * 720
        sound[start : start + 320] += _noise(0.1, 320 / 16000)
    assert not server.nobody_speaks(sound)  # the loudness rule lets the clicks through
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.1))
    assert not server.speech_present(sound)
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.9))
    assert server.speech_present(sound)


def test_vad_stand_in_decides_speech_or_not(server):
    samples = np.zeros(20 * server.VAD_FRAME_SAMPLES)
    before = samples.copy()
    assert server.has_speech(samples, session=_StandInVad(0.9))
    assert not server.has_speech(samples, session=_StandInVad(0.1))
    assert np.array_equal(samples, before)


def test_vad_needs_more_than_a_single_frame(server):
    samples = np.zeros(20 * server.VAD_FRAME_SAMPLES)
    probs = [0.1] * 20
    probs[10] = 0.9  # one knock frame
    assert not server.has_speech(samples, session=_StandInVad(probs))


def test_vad_accepts_a_short_word_of_about_200ms(server):
    samples = np.zeros(20 * server.VAD_FRAME_SAMPLES)
    probs = [0.1] * 20
    probs[5:11] = [0.9] * 6  # 6 * 32 ms = 192 ms
    assert server.has_speech(samples, session=_StandInVad(probs))


def test_loudness_maybe_asks_the_detector_and_no_speech_is_empty(server, monkeypatch):
    sound = _noise(0.002)
    for start in range(4000, 44000, 8000):
        sound[start : start + 4000] += _noise(0.05, 0.25)
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.1))
    assert not server.speech_present(sound)
    assert server.speech_audio(sound) is None
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.9))
    assert server.speech_present(sound)
    assert server.speech_audio(sound) is not None


def test_silence_never_asks_the_detector(server, monkeypatch):
    def fail():
        raise AssertionError("detector asked")

    monkeypatch.setattr(server, "_load_vad", fail)
    assert not server.speech_present(np.zeros(48000))
    assert server.speech_audio(np.zeros(48000)) is None


def test_missing_vad_file_works_as_before_and_logs_once(server, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(server, "VAD_PATH", tmp_path / "missing.onnx")
    monkeypatch.setattr(server, "_vad_loaded", False)
    monkeypatch.setattr(server, "_vad_session", None)
    monkeypatch.setattr(server, "_vad_logged", False)
    sound = _speech_like(2.4)
    with caplog.at_level(logging.INFO, logger="mc.stt-server"):
        assert np.array_equal(server.speech_audio(sound), sound)
        assert np.array_equal(server.speech_audio(sound), sound)
    notices = [r for r in caplog.records if "vad" in r.message.lower()]
    assert len(notices) == 1


def _fake_onnxruntime(session=None, load_error=None):
    fake = types.ModuleType("onnxruntime")
    disabled = []

    class Options:
        pass

    fake.disable_telemetry_events = lambda: disabled.append(True)
    fake.SessionOptions = Options
    if load_error is not None:
        def fail(*args, **kwargs):
            raise load_error
        fake.InferenceSession = fail
    else:
        fake.InferenceSession = lambda *args, **kwargs: session
    return fake, disabled


def test_vad_turns_onnxruntime_telemetry_off(server, monkeypatch, tmp_path):
    model = tmp_path / "silero_vad.onnx"
    model.write_bytes(b"stand-in")
    session = object()
    fake, disabled = _fake_onnxruntime(session=session)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setenv("ORT_DISABLE_TELEMETRY", "0")
    monkeypatch.setattr(server, "VAD_PATH", model)
    monkeypatch.setattr(server, "_vad_loaded", False)
    monkeypatch.setattr(server, "_vad_session", None)
    assert server._load_vad() is session
    assert disabled == [True]
    assert os.environ["ORT_DISABLE_TELEMETRY"] == "1"


def test_broken_vad_file_falls_back_and_logs_once(server, monkeypatch, tmp_path, caplog):
    model = tmp_path / "silero_vad.onnx"
    model.write_bytes(b"not a model")
    fake, _ = _fake_onnxruntime(load_error=RuntimeError("broken model"))
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(server, "VAD_PATH", model)
    monkeypatch.setattr(server, "_vad_loaded", False)
    monkeypatch.setattr(server, "_vad_session", None)
    monkeypatch.setattr(server, "_vad_logged", False)
    sound = _speech_like(2.4)
    with caplog.at_level(logging.INFO, logger="mc.stt-server"):
        assert np.array_equal(server.speech_audio(sound), sound)
        assert np.array_equal(server.speech_audio(sound), sound)
    notices = [r for r in caplog.records if "vad" in r.message.lower()]
    assert len(notices) == 1


def test_vad_run_failure_falls_back_and_logs_once(server, monkeypatch, caplog):
    class BrokenVad:
        def run(self, outputs, feed):
            raise RuntimeError("bad run")

    monkeypatch.setattr(server, "_load_vad", lambda: BrokenVad())
    monkeypatch.setattr(server, "_vad_loaded", False)
    monkeypatch.setattr(server, "_vad_session", None)
    monkeypatch.setattr(server, "_vad_logged", False)
    sound = _speech_like(2.4)
    with caplog.at_level(logging.INFO, logger="mc.stt-server"):
        assert np.array_equal(server.speech_audio(sound), sound)
        assert np.array_equal(server.speech_audio(sound), sound)
        assert server.speech_present(sound)
    notices = [r for r in caplog.records if "vad" in r.message.lower()]
    assert len(notices) == 1


def test_trims_leading_and_trailing_quiet_to_half_a_second(server):
    sound = _speech_like(9.6)
    probs = _frames_probs(300, (100, 200))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound[43200:110400])


def test_speech_at_the_very_start_keeps_the_start(server):
    sound = _speech_like(3.2)
    probs = _frames_probs(100, (0, 50))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound[:33600])


def test_speech_at_the_very_end_keeps_the_end(server):
    sound = _speech_like(3.2)
    probs = _frames_probs(100, (50, 100))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound[17600:])


def test_a_long_middle_pause_becomes_one_second(server):
    sound = _speech_like(6.4)
    probs = _frames_probs(200, (0, 20), (150, 170))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    expected = np.concatenate([sound[:18240], sound[68800:95040]])
    assert np.array_equal(out, expected)
    assert 76800 - 10240 > server.VAD_MAX_PAUSE_SAMPLES
    # 0.5 s after the first speech and 0.5 s before the second: 1 s in between
    assert len(out) == len(sound[:18240]) + len(sound[68800:95040])


def test_a_short_middle_pause_is_kept(server):
    sound = _speech_like(3.2)
    probs = _frames_probs(100, (0, 30), (90, 100))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound)


def test_nothing_but_speech_is_kept_whole(server):
    sound = _speech_like(3.2)
    probs = _frames_probs(100, (0, 100))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound)


def _voiced(seconds: float) -> "np.ndarray":
    """Crude formant synthesis: a signal Silero recognises as speech."""
    n = int(16000 * seconds)
    t = np.arange(n) / 16000
    phase = 2 * np.pi * (120 * t + 3 * np.sin(2 * np.pi * 2 * t))
    source = sum(np.sin(k * phase) / k for k in range(1, 25))
    spectrum = np.fft.rfft(source)
    freqs = np.fft.rfftfreq(n, 1 / 16000)
    gain = sum(
        np.exp(-0.5 * ((freqs - formant) / 120) ** 2) for formant in (700, 1220, 2600)
    )
    out = np.fft.irfft(spectrum * gain, n)
    out = out / np.max(np.abs(out)) * 0.3
    return out * (0.3 + 0.7 * (0.5 + 0.5 * np.sin(2 * np.pi * 3.5 * t)))


def test_real_vad_file_says_speech_or_not(server, monkeypatch):
    if not server.VAD_PATH.is_file():
        pytest.skip("Silero VAD model not downloaded (run setup.sh)")
    if importlib.util.find_spec("onnxruntime") is None:
        pytest.skip("onnxruntime not installed")
    monkeypatch.setattr(server, "_vad_loaded", False)
    monkeypatch.setattr(server, "_vad_session", None)
    monkeypatch.setattr(server, "_vad_logged", False)
    session = server._load_vad()
    assert session is not None
    silence = np.zeros(32000)
    assert not server.has_speech(silence, session=session)
    voiced = np.zeros(48000)
    speech = _voiced(1.0)
    start = len(voiced) // 2 - len(speech) // 2
    voiced[start : start + len(speech)] = speech
    assert server.has_speech(voiced, session=session)
