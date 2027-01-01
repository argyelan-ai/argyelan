"""The local speech service (scripts/stt-server): silence is not sent to the
model, and the language is chosen among those spoken here."""
import importlib.util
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
