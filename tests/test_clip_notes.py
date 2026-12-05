"""Reading and rewriting MIDI notes through the remote script (fake Live objects, no Live needed)."""
from types import SimpleNamespace as NS

from MARA.commands import CommandError, Commands


class Clip:
    """Enough of Live's Clip: notes in clip beats, start_marker shifts clip time against the arrangement."""

    def __init__(self, start, end, notes, start_marker=0.0, midi=True):
        self.start_time, self.end_time, self.start_marker = start, end, start_marker
        self.end_marker = start_marker + (end - start)
        self.is_midi_clip, self.name, self.looping, self.length = midi, "Harmony", False, end - start
        self.notes = [NS(pitch=p, start_time=t, duration=d, velocity=v, mute=False) for p, t, d, v in notes]

    def get_notes_extended(self, from_pitch, pitch_span, from_time, time_span):
        return [n for n in self.notes if from_pitch <= n.pitch < from_pitch + pitch_span
                and from_time <= n.start_time < from_time + time_span]

    def remove_notes_extended(self, from_pitch, pitch_span, from_time, time_span):
        gone = self.get_notes_extended(from_pitch, pitch_span, from_time, time_span)
        self.notes = [n for n in self.notes if n not in gone]

    def add_new_notes(self, specs):
        self.notes += list(specs)


def _song(clips, slots=()):
    undo = []
    track = NS(name="8-Harmony to MIDI", has_midi_input=True, arrangement_clips=clips, clip_slots=list(slots),
               devices=[], mixer_device=None)
    song = NS(tracks=[track], return_tracks=[], master_track=NS(name="Main"),
              begin_undo_step=lambda: undo.append("begin"), end_undo_step=lambda: undo.append("end"))
    return Commands(song), track, undo


def test_clip_notes_in_song_beats_with_start_marker():
    clip = Clip(16.0, 32.0, [(60, 4.0, 1.0, 90), (64, 4.0, 1.0, 80), (67, 30.0, 1.0, 70)], start_marker=4.0)
    cmd, _, _ = _song([clip])
    res = cmd.run({"cmd": "clip_notes", "track": "t0"})
    assert res["clips"][0]["start"] == 16.0 and res["clips"][0]["end"] == 32.0
    assert res["clips"][0]["notes"] == [[60, 16.0, 1.0, 90, False], [64, 16.0, 1.0, 80, False]]  # 30 lies past end
    assert cmd.run({"cmd": "clip_notes", "track": "t0", "start": 20, "end": 24})["clips"][0]["notes"] == []


def test_set_clip_notes_replaces_only_the_range_and_reports_outside_notes():
    a = Clip(0.0, 16.0, [(60, 0.0, 1.0, 90), (61, 8.0, 1.0, 90)])
    b = Clip(16.0, 32.0, [(62, 0.0, 1.0, 90), (63, 8.0, 1.0, 90)])
    cmd, _, undo = _song([a, b])
    res = cmd.run({"cmd": "set_clip_notes", "track": "t0", "start": 8.0, "end": 20.0,
                   "notes": [[55, 8.0, 4.0, 100], [57, 16.0, 4.0], [59, 40.0, 1.0, 90]]})
    assert res["removed"] == 2 and res["added"] == 2 and res["outside_clips"] == [[59, 40.0, 1.0, 90]]
    assert sorted((n.pitch, n.start_time) for n in a.notes) == [(55, 8.0), (60, 0.0)]
    assert sorted((n.pitch, n.start_time, n.velocity) for n in b.notes) == [(57, 0.0, 100.0), (63, 8.0, 90)]
    assert undo == ["begin", "end"]
    kept = cmd.run({"cmd": "set_clip_notes", "track": "t0", "start": 0, "end": 4, "keep": True,
                    "notes": [[72, 0.0, 1.0, 64]]})
    assert kept["removed"] == 0 and len(a.notes) == 3


def test_session_slot_uses_clip_beats_and_errors_are_clear():
    clip = Clip(0.0, 8.0, [(60, 2.0, 1.0, 90)])
    cmd, track, _ = _song([], slots=[NS(has_clip=False), NS(has_clip=True, clip=clip)])
    assert cmd.run({"cmd": "clip_notes", "track": "t0", "slot": 1})["clips"][0]["notes"][0][1] == 2.0
    cmd.run({"cmd": "set_clip_notes", "track": "t0", "slot": 1, "start": 0, "end": 8, "notes": [[48, 0.0, 8.0, 80]]})
    assert [(n.pitch, n.start_time) for n in clip.notes] == [(48, 0.0)]
    for req in ({"cmd": "clip_notes", "track": "t0", "slot": 0},
                {"cmd": "set_clip_notes", "track": "t0", "start": 0, "end": 4, "notes": []}):
        try:
            cmd.run(req)
            raise AssertionError("expected CommandError")
        except CommandError:
            pass
