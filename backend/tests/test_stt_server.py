"""The local speech service (scripts/stt-server): silence is not sent to the
model, voice activity is checked on the way, and the language is chosen among
those spoken here."""
import asyncio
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


def _placed_speech(seconds: float, *runs):
    """Silence everywhere except the given frame ranges, which sound like speech."""
    sound = np.zeros(int(16000 * seconds))
    for start, end in runs:
        a, b = start * 512, end * 512
        sound[a:b] = _speech_like((b - a) / 16000)
    return sound


def _reset_vad(server, monkeypatch):
    monkeypatch.setattr(server, "_vad_session", None)
    monkeypatch.setattr(server, "_vad_loaded", False)
    monkeypatch.setattr(server, "_vad_retry_at", 0.0)
    monkeypatch.setattr(server, "_vad_failure", None)
    monkeypatch.setattr(server, "_vad_logged", False)


def test_several_clicks_in_a_row_pass_the_loudness_rule(server):
    sound = _noise(0.002)
    for i in range(4):
        start = 24000 + i * 720
        sound[start : start + 320] += _noise(0.1, 320 / 16000)
    assert not server.nobody_speaks(sound)  # the loudness rule lets the clicks through


def test_vad_stand_in_decides_speech_or_not(server):
    samples = np.zeros(20 * server.VAD_FRAME_SAMPLES)
    before = samples.copy()
    assert server.has_speech(samples, session=_StandInVad(0.9))
    assert not server.has_speech(samples, session=_StandInVad(0.1))
    assert np.array_equal(samples, before)


def test_vad_needs_at_least_four_frames(server):
    samples = np.zeros(20 * server.VAD_FRAME_SAMPLES)
    short = [0.1] * 20
    short[10:13] = [0.9] * 3
    assert not server.has_speech(samples, session=_StandInVad(short))
    enough = [0.1] * 20
    enough[10:14] = [0.9] * 4
    assert server.has_speech(samples, session=_StandInVad(enough))


def test_vad_accepts_a_short_word_of_about_200ms(server):
    samples = np.zeros(20 * server.VAD_FRAME_SAMPLES)
    probs = [0.1] * 20
    probs[5:11] = [0.9] * 6  # 6 * 32 ms = 192 ms
    assert server.has_speech(samples, session=_StandInVad(probs))


def test_vad_carries_state_and_context_between_frames(server):
    calls = []

    class StatefulVad:
        def run(self, outputs, feed):
            calls.append((feed["input"].copy(), feed["state"].copy()))
            state = np.full(feed["state"].shape, len(calls), dtype=np.float32)
            return np.array([[0.1]], dtype=np.float32), state

    samples = np.arange(3 * server.VAD_FRAME_SAMPLES, dtype=np.float32)
    probs = server._vad_probabilities(samples, StatefulVad())
    assert len(probs) == 3
    assert np.all(calls[0][0][0, :64] == 0)
    assert np.all(calls[0][1] == 0)
    assert np.array_equal(calls[1][0][0, :64], samples[512 - 64 : 512])
    assert np.all(calls[1][1] == 1)
    assert np.array_equal(calls[2][0][0, :64], samples[2 * 512 - 64 : 2 * 512])
    assert np.all(calls[2][1] == 2)


def test_quiet_word_loudness_misses_is_kept_by_detector(server, monkeypatch):
    sound = np.zeros(32000, dtype=np.float32)  # loudness says nobody
    assert server.nobody_speaks(sound)
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.9))
    assert server.speech_present(sound)
    assert server.speech_audio(sound) is not None


def test_noise_the_loudness_rule_hears_is_empty_when_the_detector_finds_no_speech(server, monkeypatch):
    sound = _noise(0.002)
    for start in range(4000, 44000, 8000):
        sound[start : start + 4000] += _noise(0.05, 0.25)
    assert not server.nobody_speaks(sound)
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.1))
    assert not server.speech_present(sound)
    assert server.speech_audio(sound) is None


def test_pure_silence_and_steady_fan_are_empty_with_detector(server, monkeypatch):
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.1))
    assert not server.speech_present(np.zeros(48000))
    assert server.speech_audio(np.zeros(48000)) is None
    assert not server.speech_present(_noise(0.02, 3))
    assert server.speech_audio(_noise(0.02, 3)) is None


def test_without_detector_loudness_decides_and_nothing_is_cut(server, monkeypatch):
    monkeypatch.setattr(server, "_load_vad", lambda: None)
    assert not server.speech_present(np.zeros(48000))
    assert server.speech_audio(np.zeros(48000)) is None
    sound = _speech_like(2.4)
    assert server.speech_present(sound)
    assert np.array_equal(server.speech_audio(sound), sound)


def _patch_mlx(server, monkeypatch, signal):
    calls = []

    class FakeModel:
        pass

    monkeypatch.setattr(server, "_load_model", lambda: FakeModel())

    def load_audio(path):
        return signal

    mlx = types.ModuleType("mlx")
    core = types.ModuleType("mlx.core")
    mw = types.ModuleType("mlx_whisper")
    wa = types.ModuleType("mlx_whisper.audio")
    tok = types.ModuleType("mlx_whisper.tokenizer")
    tok.LANGUAGES = {"en": "english", "de": "german"}
    wa.load_audio = load_audio
    mw.audio = wa
    mw.transcribe = lambda samples, **kw: (calls.append(samples), {"text": " hello "})[1]
    mlx.core = core
    for name, module in {
        "mlx": mlx,
        "mlx.core": core,
        "mlx_whisper": mw,
        "mlx_whisper.audio": wa,
        "mlx_whisper.tokenizer": tok,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    return calls


def test_whisper_asks_the_detector_even_when_loudness_says_nobody(server, monkeypatch):
    calls = _patch_mlx(server, monkeypatch, np.zeros(32000, dtype=np.float32))
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(0.9))
    assert server._whisper(Path("clip.wav"), "en").strip() == "hello"
    assert len(calls) == 1


def test_whisper_gets_the_sound_without_the_long_quiet(server, monkeypatch):
    signal = _placed_speech(6.4, (0, 40))
    probs = _frames_probs(200, (0, 40))
    calls = _patch_mlx(server, monkeypatch, signal)
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(probs))
    assert server._whisper(Path("clip.wav"), "en").strip() == "hello"
    assert [len(c) for c in calls] == [40 * 512 + server.VAD_KEEP_SAMPLES]


def test_whisper_without_detector_uses_loudness_and_cuts_nothing(server, monkeypatch):
    signal = _speech_like(2.4)
    calls = _patch_mlx(server, monkeypatch, signal)
    monkeypatch.setattr(server, "_load_vad", lambda: None)
    assert server._whisper(Path("clip.wav"), "en").strip() == "hello"
    assert len(calls) == 1 and len(calls[0]) == len(signal)
    silence = _patch_mlx(server, monkeypatch, np.zeros(32000, dtype=np.float32))
    assert server._whisper(Path("clip.wav"), "en") == ""
    assert silence == []


def test_missing_vad_file_works_as_before_and_logs_once(server, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(server, "VAD_PATH", tmp_path / "missing.onnx")
    _reset_vad(server, monkeypatch)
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
    _reset_vad(server, monkeypatch)
    assert server._load_vad() is session
    assert disabled == [True]
    assert os.environ["ORT_DISABLE_TELEMETRY"] == "1"


def test_broken_vad_file_falls_back_and_logs_once(server, monkeypatch, tmp_path, caplog):
    model = tmp_path / "silero_vad.onnx"
    model.write_bytes(b"not a model")
    fake, _ = _fake_onnxruntime(load_error=RuntimeError("broken model"))
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(server, "VAD_PATH", model)
    _reset_vad(server, monkeypatch)
    sound = _speech_like(2.4)
    with caplog.at_level(logging.INFO, logger="mc.stt-server"):
        assert np.array_equal(server.speech_audio(sound), sound)
        assert np.array_equal(server.speech_audio(sound), sound)
    notices = [r for r in caplog.records if "vad" in r.message.lower()]
    assert len(notices) == 1


def test_a_detector_that_answers_no_number_counts_as_failed(server, monkeypatch):
    sound = _noise(0.002)
    for start in range(4000, 44000, 8000):
        sound[start : start + 4000] += _noise(0.05, 0.25)
    monkeypatch.setattr(server, "_load_vad", lambda: _StandInVad(float("nan")))
    assert np.array_equal(server.speech_audio(sound), sound)  # not an empty text


def test_vad_run_failure_falls_back_and_logs_once(server, monkeypatch, caplog):
    class BrokenVad:
        def run(self, outputs, feed):
            raise RuntimeError("bad run")

    monkeypatch.setattr(server, "_load_vad", lambda: BrokenVad())
    _reset_vad(server, monkeypatch)
    sound = _speech_like(2.4)
    with caplog.at_level(logging.INFO, logger="mc.stt-server"):
        assert np.array_equal(server.speech_audio(sound), sound)
        assert np.array_equal(server.speech_audio(sound), sound)
        assert server.speech_present(sound)
    notices = [r for r in caplog.records if "vad" in r.message.lower()]
    assert len(notices) == 1


def _health(server):
    return asyncio.run(server.health())


def test_health_reports_detector_on(server, monkeypatch, tmp_path):
    model = tmp_path / "silero_vad.onnx"
    model.write_bytes(b"stand-in")
    fake, _ = _fake_onnxruntime(session=object())
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(server, "VAD_PATH", model)
    _reset_vad(server, monkeypatch)
    result = _health(server)
    assert result["detector"] == "on"
    assert result["ok"] is True and result["model"] == server.MODEL_ID and "loaded" in result


def test_health_reports_detector_missing(server, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "VAD_PATH", tmp_path / "missing.onnx")
    _reset_vad(server, monkeypatch)
    assert _health(server)["detector"] == "missing"


def test_health_reports_detector_off(server, monkeypatch, tmp_path):
    model = tmp_path / "silero_vad.onnx"
    model.write_bytes(b"broken")
    fake, _ = _fake_onnxruntime(load_error=RuntimeError("broken model"))
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(server, "VAD_PATH", model)
    _reset_vad(server, monkeypatch)
    assert _health(server)["detector"] == "off"


def test_detector_retries_after_five_minutes(server, monkeypatch, tmp_path):
    clock = [1000.0]
    monkeypatch.setattr(server, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    model = tmp_path / "silero_vad.onnx"
    model.write_bytes(b"stand-in")
    session = object()
    fake, _ = _fake_onnxruntime(session=session)
    attempts = []

    def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("broken model")
        return session

    fake.InferenceSession = flaky
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(server, "VAD_PATH", model)
    _reset_vad(server, monkeypatch)
    assert _health(server)["detector"] == "off"
    clock[0] += server.VAD_RETRY_SECONDS + 1
    assert _health(server)["detector"] == "on"
    assert len(attempts) == 2


def test_trims_leading_and_trailing_quiet_to_half_a_second(server):
    sound = _placed_speech(9.6, (100, 200))
    probs = _frames_probs(300, (100, 200))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound[43200:110400])


def test_speech_at_the_very_start_keeps_the_start(server):
    sound = _placed_speech(3.2, (0, 50))
    probs = _frames_probs(100, (0, 50))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound[:33600])


def test_speech_at_the_very_end_keeps_the_end(server):
    sound = _placed_speech(3.2, (50, 100))
    probs = _frames_probs(100, (50, 100))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound[17600:])


def test_a_long_middle_pause_becomes_one_second(server):
    sound = _placed_speech(6.4, (0, 20), (150, 170))
    probs = _frames_probs(200, (0, 20), (150, 170))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    expected = np.concatenate([sound[:18240], sound[68800:95040]])
    assert np.array_equal(out, expected)
    assert 76800 - 10240 > server.VAD_MAX_PAUSE_SAMPLES


def test_a_short_middle_pause_is_kept(server):
    sound = _placed_speech(3.2, (0, 30), (90, 100))
    probs = _frames_probs(100, (0, 30), (90, 100))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound)


def test_pause_boundary_around_three_seconds(server):
    # 3.2 s pause (100 frames) is shortened to 1 s
    sound = _placed_speech(120 * 512 / 16000, (0, 10), (110, 120))
    probs = _frames_probs(120, (0, 10), (110, 120))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    expected = np.concatenate([sound[:13120], sound[48320:]])
    assert np.array_equal(out, expected)

    # 2.8 s pause (87 frames) stays
    sound = _placed_speech(107 * 512 / 16000, (0, 10), (97, 107))
    probs = _frames_probs(107, (0, 10), (97, 107))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound)


def test_nothing_but_speech_is_kept_whole(server):
    sound = _speech_like(3.2)
    probs = _frames_probs(100, (0, 100))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound)


def test_typing_after_a_sentence_is_kept(server):
    sound = _placed_speech(3.2, (0, 40))
    tail_start = 40 * 512 + server.VAD_KEEP_SAMPLES
    sound[tail_start:] = _speech_like((len(sound) - tail_start) / 16000)
    assert not server.nobody_speaks(sound[tail_start:])
    probs = _frames_probs(100, (0, 40))
    out = server.speech_audio(sound, session=_StandInVad(probs))
    assert np.array_equal(out, sound)


def test_a_soft_word_before_the_sentence_is_kept(server):
    sound = _placed_speech(3.2, (60, 100))
    lead_end = 60 * 512 - server.VAD_KEEP_SAMPLES
    sound[:lead_end] = _speech_like(lead_end / 16000)[:lead_end]
    assert not server.nobody_speaks(sound[:lead_end])
    out = server.speech_audio(sound, session=_StandInVad(_frames_probs(100, (60, 100))))
    assert np.array_equal(out, sound)


def test_a_long_pause_with_noise_is_not_shortened(server):
    sound = _placed_speech(6.4, (0, 20), (150, 200))
    cut_start, cut_end = 20 * 512 + server.VAD_KEEP_SAMPLES, 150 * 512 - server.VAD_KEEP_SAMPLES
    sound[cut_start:cut_end] = _speech_like((cut_end - cut_start) / 16000)
    assert not server.nobody_speaks(sound[cut_start:cut_end])
    probs = _frames_probs(200, (0, 20), (150, 200))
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
    _reset_vad(server, monkeypatch)
    session = server._load_vad()
    assert session is not None
    silence = np.zeros(32000)
    assert not server.has_speech(silence, session=session)
    voiced = np.zeros(48000)
    speech = _voiced(1.0)
    start = len(voiced) // 2 - len(speech) // 2
    voiced[start : start + len(speech)] = speech
    assert server.has_speech(voiced, session=session)
