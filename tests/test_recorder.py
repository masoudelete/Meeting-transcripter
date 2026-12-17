import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from meeting_transcripter import recorder
from meeting_transcripter.common import DEFAULT_CONFIG, hms
from meeting_transcripter.recorder import drop_echo, meeting_name, merge_turns, model_attempts, parse_setting


def test_meeting_name_from_teams_titles():
    assert meeting_name("Weekly sync | Microsoft Teams - Work - Microsoft Edge") == "Weekly sync"
    assert meeting_name("(3) Budget review | Microsoft Teams") == "Budget review"
    assert meeting_name("Chat | Microsoft Teams") is None
    assert meeting_name("Microsoft Teams") is None


def test_meeting_name_ignores_other_apps():
    assert meeting_name("Meet - abc-defg-hij - Google Chrome") is None
    assert meeting_name("Zoom Meeting") is None


def test_meeting_name_ignores_the_new_teams_main_window():
    # The main window names whatever chat is open there, not the meeting.
    assert meeting_name("Chat | Project team | Contoso | jane@contoso.com | Microsoft Teams") is None
    assert meeting_name("Calendar | Weekly sync | Contoso | jane@contoso.com | Microsoft Teams") is None


def test_meeting_name_drops_the_account_parts():
    assert meeting_name("Weekly sync | Contoso | jane@contoso.com | Microsoft Teams") == "Weekly sync"
    assert meeting_name("Contoso | jane@contoso.com | Microsoft Teams") is None
    assert meeting_name("Sync @ 3pm | Microsoft Teams") == "Sync @ 3pm"


def seg(speaker, start, end, text):
    return {"speaker": speaker, "start": start, "end": end, "text": text}


def test_drop_echo_removes_mic_copies_of_call_audio():
    theirs = [seg("Others", 10, 14, "please send the tabletop report by Thursday")]
    echo = seg("Me", 10.5, 14.2, "send the tabletop report by Thursday")
    own = seg("Me", 20, 22, "sure, I will do that today")
    assert drop_echo([echo, own], theirs) == [own]


def test_drop_echo_keeps_short_answers():
    theirs = [seg("Others", 0, 2, "yes okay")]
    mine = [seg("Me", 0.5, 1, "yes okay")]
    assert drop_echo(mine, theirs) == mine


def test_merge_turns_joins_close_segments_of_one_speaker():
    turns = merge_turns([seg("Me", 0, 2, "Hello"), seg("Me", 2.5, 4, "everyone."),
                         seg("Others", 5, 6, "Hi!"), seg("Me", 9, 10, "Let's start.")])
    assert [(t["speaker"], t["text"]) for t in turns] == [
        ("Me", "Hello everyone."), ("Others", "Hi!"), ("Me", "Let's start.")]


def timed(speaker, start, text, step=0.4):
    """A segment with word timestamps: one word every `step` s from `start`."""
    words = [(start + i * step, start + i * step + 0.3, " " + w) for i, w in enumerate(text.split())]
    return {"speaker": speaker, "start": words[0][0], "end": words[-1][1], "text": text, "words": words}


def test_drop_echo_with_word_times_removes_a_copy_of_the_call():
    theirs = [timed("Others", 10.0, "please send the tabletop report by Thursday")]
    echo = timed("Me", 10.5, "please send the tabletop report by Thursday")  # the mic hears the speakers
    own = timed("Me", 20.0, "sure I will do that today")
    assert drop_echo([echo, own], theirs) == [own]


def test_drop_echo_keeps_replies_that_reuse_the_other_sides_words():
    # The other side says the words first and the reply repeats them seconds later: not an echo.
    theirs = [timed("Others", 0.6, "hey how are you my friend"),
              timed("Others", 5.0, "has your task been closed or is it still open")]
    mine = [timed("Me", 3.0, "i am good how are you"), timed("Me", 9.5, "is it closed or still open")]
    assert drop_echo(mine, theirs) == mine


def test_drop_echo_keeps_a_long_segment_of_short_replies():
    # Without word times. Every word of the reply but five was said by the other side during the
    # same 90 s, which once dropped a minute and a half of replies; their word pairs mostly differ.
    theirs = [seg("Others", 0, 90, "hello how are you i am good thanks so was the report sent or is it a draft "
                                   "sent by whom okay did you check it yes i did it is the same file is it final")]
    mine = [seg("Me", 1, 92, "hi I am good how are you sent by Sam I did yes yeah definitely "
                             "it is the same file is it still a draft")]
    assert drop_echo(mine, theirs) == mine


def whisper_segment(avg_logprob, text="", words=None):
    return SimpleNamespace(start=1.0, end=31.0, avg_logprob=avg_logprob, no_speech_prob=0.0, compression_ratio=0.6,
                           text=text, words=words)


def audio_at(rms):
    return np.random.default_rng(0).normal(0, rms, 40 * 16000).astype(np.float32)


def test_confident_text_on_a_silent_microphone_is_dropped():
    # A silent mic track (about -74 dBFS) gave "Thank you." with log-probability -0.56 and no-speech 0.00.
    assert not recorder.is_garbage(whisper_segment(-0.56))
    assert recorder.is_silent(1.0, 31.0, -0.56, audio_at(0.0002))


def test_quiet_speech_is_kept():
    assert not recorder.is_garbage(whisper_segment(-0.2))
    assert not recorder.is_silent(1.0, 31.0, -0.2, audio_at(0.0018))  # about -55 dBFS


def test_unsure_or_repetitive_text_is_garbage():
    assert recorder.is_garbage(whisper_segment(-1.2))
    assert recorder.is_garbage(SimpleNamespace(avg_logprob=-0.2, no_speech_prob=0.0, compression_ratio=2.6))


def word(start, end, text, probability=0.9):
    return SimpleNamespace(start=start, end=end, word=text, probability=probability)


def test_split_on_pauses_gives_each_reply_its_own_time():
    # Whisper returned a minute of short replies, separated by silence, as one segment.
    seg_ = whisper_segment(-0.25, text=" Sent it yesterday. I agree. Yes.", words=[
        word(13.2, 13.6, " Sent"), word(13.7, 14.0, " it"), word(14.1, 14.5, " yesterday."),
        word(25.1, 25.4, " I"), word(25.5, 25.9, " agree."), word(70.0, 70.3, " Yes.")])
    pieces = recorder.split_on_pauses(seg_)
    assert [(p["start"], p["end"], p["text"]) for p in pieces] == [
        (13.2, 14.5, "Sent it yesterday."), (25.1, 25.9, "I agree."), (70.0, 70.3, "Yes.")]
    assert pieces[0]["words"][0] == (13.2, 13.6, " Sent")
    assert pieces[0]["logprob"] == pytest.approx(math.log(0.9))


def test_split_on_pauses_without_word_times_keeps_the_segment():
    pieces = recorder.split_on_pauses(whisper_segment(-0.3, text=" Hello there."))
    assert [(p["start"], p["end"], p["text"], p["logprob"]) for p in pieces] == [(1.0, 31.0, "Hello there.", -0.3)]


TEAMS = {"ms-teams.exe", "msteams_8wekyb3d8bbwe"}


class FakeRecording:
    def __init__(self, cfg, trigger, apps=(), titles=()):
        self.trigger, self.apps, self.titles = trigger, set(apps), list(titles)
        self.folder = Path("fake")
        self.minutes = 5
        self.stopped = False

    def add_titles(self, titles):
        self.titles += [t for t in titles if t not in self.titles]

    def check_devices(self):
        pass

    def stop(self, ended=None):
        self.stopped = True


@pytest.fixture
def calls(monkeypatch, tmp_path):
    """A Monitor driven by fake readings: set state["mic"], ["speaker"] and ["titles"], then tick."""
    state = {"mic": set(), "speaker": set(), "titles": []}

    def sessions(capture=True):
        return set(state["mic" if capture else "speaker"])

    monkeypatch.setattr(recorder, "mic_users", lambda: set(state["mic"]))
    monkeypatch.setattr(recorder, "audio_session_users", sessions)
    monkeypatch.setattr(recorder, "visible_windows", lambda: [(t, "x.exe") for t in state["titles"]])
    monkeypatch.setattr(recorder, "Recording", FakeRecording)
    cfg = dict(DEFAULT_CONFIG, meetings_dir=str(tmp_path), end_after_mic_released_seconds=0)
    return state, recorder.Monitor(cfg)


def test_teams_call_is_recorded_and_queued_for_transcription(calls):
    state, monitor = calls
    state["mic"] = TEAMS
    monitor._tick()
    rec = monitor.rec
    assert rec is not None and rec.apps == TEAMS
    state["mic"] = set()
    monitor._tick()
    assert monitor.rec is None and rec.stopped
    assert monitor.jobs.get_nowait() == ("transcribe", Path("fake"))


def test_muted_call_keeps_recording_while_the_call_audio_plays(calls):
    state, monitor = calls
    state["mic"] = TEAMS
    monitor._tick()
    rec = monitor.rec
    state.update(mic=set(), speaker=TEAMS)  # the app let go of the mic but the call still plays
    monitor._tick()
    monitor._tick()
    assert monitor.rec is rec and not rec.stopped
    state["speaker"] = set()
    monitor._tick()
    assert monitor.rec is None and rec.stopped


def test_browser_audio_does_not_keep_a_browser_call_going(calls):
    state, monitor = calls
    state.update(mic={"msedge.exe"}, titles=["Weekly sync | Microsoft Teams - Work - Microsoft Edge"])
    monitor._tick()
    rec = monitor.rec
    assert rec is not None
    state.update(mic=set(), speaker={"msedge.exe"}, titles=[])
    monitor._tick()
    assert monitor.rec is None and rec.stopped


def test_browser_mic_without_a_meeting_window_is_not_recorded(calls):
    state, monitor = calls
    state.update(mic={"msedge.exe"}, titles=["YouTube - Microsoft Edge"])
    monitor._tick()
    assert monitor.rec is None


def test_hms():
    assert hms(0) == "00:00:00"
    assert hms(3725.9) == "01:02:05"


def test_model_attempts_cpu():
    cfg = dict(DEFAULT_CONFIG, device="cpu")
    assert model_attempts(cfg) == [("cpu", "int8")]


def test_model_attempts_gpu_falls_back_to_cpu():
    cfg = dict(DEFAULT_CONFIG, device="cuda")
    assert model_attempts(cfg) == [("cuda", "float16"), ("cpu", "int8")]


def test_parse_setting():
    assert parse_setting("0") == 0
    assert parse_setting('["en", "fr"]') == ["en", "fr"]
    assert parse_setting("Jane Doe") == "Jane Doe"
    assert parse_setting("claude") == "claude"
