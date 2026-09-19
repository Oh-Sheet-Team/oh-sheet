"""Phase 8 tests — AMT-APC cover-mode pipeline + dispatcher routing.

Covers:

* ``transcribe_amt_apc.run_amt_apc`` invokes AMT-APC's documented CLI and
  raises a clear error when its source checkout is not provisioned.
* ``should_route_to_amt_apc`` honors the gating rules: kill switch,
  pop_cover variant override, "cover" user_hint, and the
  ``amt_apc_enabled`` flag.
* ``_run_basic_pitch_sync`` invokes AMT-APC first when cover mode is
  requested and propagates any failure instead of silently falling back.
* ``_cover_score_from_transcription`` (in jobs/runner.py) splits notes
  onto staves at middle C and converts seconds → beats correctly.

Real AMT-APC inference is gated behind an optional dep + weight
download, so we monkeypatch the model interface and exercise the
wrapping / routing logic only.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.config import Settings, settings
from backend.contracts import (
    HarmonicAnalysis,
    InstrumentRole,
    MidiTrack,
    Note,
    PipelineConfig,
    QualitySignal,
    TempoMapEntry,
    TranscriptionResult,
)
from backend.services import transcribe_amt_apc as amt_mod
from backend.services import transcribe_pipeline_amt_apc as amt_pipeline
from backend.services.stem_separation import SeparatedStems

# ---------------------------------------------------------------------------
# AmtApcStats wiring
# ---------------------------------------------------------------------------


def test_amt_apc_stats_emits_zero_notes_warning():
    stats = amt_mod.AmtApcStats(model_id="amt_apc", note_count=0)
    out = stats.as_warnings()
    assert any("zero notes" in w for w in out)


# ---------------------------------------------------------------------------
# AMT-APC wrapper: provisioned upstream CLI
# ---------------------------------------------------------------------------


def test_run_amt_apc_raises_import_error_when_source_is_not_provisioned(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(settings, "amt_apc_root", None)
    audio = tmp_path / "fake.wav"
    audio.write_bytes(b"\x00" * 100)
    with pytest.raises(ImportError, match="not provisioned"):
        amt_mod.run_amt_apc(audio)


def test_run_amt_apc_uses_upstream_cli_and_reads_generated_midi(monkeypatch, tmp_path):
    import subprocess

    import pretty_midi

    root = tmp_path / "amt-apc"
    (root / "infer").mkdir(parents=True)
    (root / "infer" / "__main__.py").write_text("# fixture")
    checkpoint = root / "models" / "params" / "apc.pth"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_bytes(b"checkpoint")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")

    monkeypatch.setattr(settings, "amt_apc_root", root)
    monkeypatch.setattr(settings, "amt_apc_checkpoint_path", None)
    monkeypatch.setattr(settings, "amt_apc_style", "level2")
    monkeypatch.setattr(settings, "amt_apc_device", "mps")
    monkeypatch.setattr(amt_mod, "_audio_duration_sec", lambda _: 12.5)
    seen: dict[str, object] = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        output = Path(command[command.index("--output") + 1])
        midi = pretty_midi.PrettyMIDI()
        piano = pretty_midi.Instrument(program=0)
        piano.notes.append(pretty_midi.Note(velocity=100, pitch=60, start=0, end=1))
        midi.instruments.append(piano)
        midi.write(str(output))
        return subprocess.CompletedProcess(command, 0, "done", "")

    monkeypatch.setattr(amt_mod.subprocess, "run", fake_run)
    events, midi, stats = amt_mod.run_amt_apc(audio)

    command = seen["command"]
    assert command[1:3] == ["-m", "infer"]
    assert command[command.index("--style") + 1] == "level2"
    assert command[command.index("--device") + 1] == "mps"
    assert command[command.index("--path_model") + 1] == str(checkpoint)
    assert seen["kwargs"]["cwd"] == root
    assert len(midi.instruments) == 1
    assert events == [(0.0, 1.0, 60, pytest.approx(100 / 127), [])]
    assert stats.note_count == 1
    assert stats.audio_duration_sec == 12.5


def test_amt_apc_default_timeout_leaves_time_for_transcribe_postprocessing():
    cli_timeout = Settings.model_fields["amt_apc_timeout_sec"].default
    stage_timeout = PipelineConfig.model_fields["stage_timeout_sec"].default
    assert stage_timeout - cli_timeout >= 60


def test_amt_apc_cli_timeout_has_a_distinct_error_category(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.setattr(settings, "amt_apc_timeout_sec", 540)

    def fake_run(command, **kwargs):
        assert kwargs["timeout"] == 540
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(amt_mod.subprocess, "run", fake_run)
    with pytest.raises(TimeoutError, match="timed out after 540s"):
        amt_mod._run_amt_apc_cli(
            root=tmp_path,
            checkpoint=tmp_path / "apc.pth",
            audio_path=tmp_path / "audio.wav",
            output_path=tmp_path / "cover.mid",
            device="cpu",
        )


# ---------------------------------------------------------------------------
# Routing heuristic (should_route_to_amt_apc)
# ---------------------------------------------------------------------------


def test_should_route_to_amt_apc_disabled_by_kill_switch(monkeypatch):
    monkeypatch.setattr(settings, "amt_apc_enabled", False)
    assert amt_pipeline.should_route_to_amt_apc(variant="pop_cover") is False
    assert amt_pipeline.should_route_to_amt_apc(user_hint="cover") is False
    assert amt_pipeline.is_amt_apc_requested(variant="pop_cover") is True
    assert amt_pipeline.is_amt_apc_requested(user_hint="cover") is True


def test_should_route_to_amt_apc_pop_cover_variant_triggers(monkeypatch):
    monkeypatch.setattr(settings, "amt_apc_enabled", True)
    assert amt_pipeline.should_route_to_amt_apc(variant="pop_cover") is True


def test_should_route_to_amt_apc_user_hint_triggers(monkeypatch):
    monkeypatch.setattr(settings, "amt_apc_enabled", True)
    assert amt_pipeline.should_route_to_amt_apc(user_hint="cover") is True


def test_should_route_to_amt_apc_unrelated_variants_skip(monkeypatch):
    monkeypatch.setattr(settings, "amt_apc_enabled", True)
    assert amt_pipeline.should_route_to_amt_apc(variant="audio_upload") is False
    assert amt_pipeline.should_route_to_amt_apc(variant="midi_upload") is False
    assert amt_pipeline.should_route_to_amt_apc(user_hint="piano") is False


# ---------------------------------------------------------------------------
# Dispatcher tail: AMT-APC path returns 3-tuple in transcribe sync
# ---------------------------------------------------------------------------


def _stems_with_files(tmp_path: Path) -> SeparatedStems:
    bass = tmp_path / "b.wav"
    other = tmp_path / "o.wav"
    bass.write_bytes(b"\x00" * 64)
    other.write_bytes(b"\x00" * 64)
    return SeparatedStems(
        vocals=None, bass=bass, other=other, drums=None, _tempdir=tmp_path,
    )


def test_run_basic_pitch_sync_amt_apc_path_runs_for_pop_cover(monkeypatch, tmp_path):
    """When variant=='pop_cover', the dispatcher invokes AMT-APC first
    and returns its result. Stems are passed through but Kong is never
    consulted."""
    from backend.services import transcribe as transcribe_mod

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"\x00" * 100)
    stems = _stems_with_files(tmp_path)

    fake_result = TranscriptionResult(
        midi_tracks=[
            MidiTrack(
                instrument=InstrumentRole.PIANO,
                program=0,
                confidence=0.8,
                notes=[Note(pitch=60, onset_sec=0.0, offset_sec=1.0, velocity=80)],
            ),
        ],
        analysis=HarmonicAnalysis(
            key="C:major",
            time_signature=(4, 4),
            tempo_map=[TempoMapEntry(time_sec=0.0, beat=0.0, bpm=120.0)],
        ),
        quality=QualitySignal(overall_confidence=0.8, warnings=[]),
    )

    monkeypatch.setattr(settings, "amt_apc_enabled", True)
    monkeypatch.setattr(
        amt_pipeline, "_run_with_amt_apc",
        lambda audio_path, stems, stem_stats: (fake_result, b"MThd_amt"),
    )

    result, midi_bytes, pedals = transcribe_mod._run_basic_pitch_sync(
        audio, pre_separated=stems, variant="pop_cover",
    )
    assert result is fake_result
    assert midi_bytes == b"MThd_amt"
    assert pedals == []


@pytest.mark.parametrize(
    ("cause", "public_type", "public_message"),
    [
        (ImportError("private detail"), ImportError, "unavailable"),
        (TimeoutError("private detail"), TimeoutError, "timed out"),
        (RuntimeError("private detail"), RuntimeError, "inference failed"),
    ],
)
def test_run_basic_pitch_sync_amt_apc_failure_fails_cover_job(
    monkeypatch, tmp_path, cause, public_type, public_message,
):
    """A cover failure is actionable without exposing its raw cause or falling back."""
    from backend.services import transcribe as transcribe_mod
    from backend.services import transcribe_pipeline_kong as kong_pipeline
    from backend.services import transcribe_pipeline_stems as stems_mod

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"\x00" * 100)
    stems = _stems_with_files(tmp_path)

    monkeypatch.setattr(settings, "amt_apc_enabled", True)

    def _amt_boom(audio_path, stems, stem_stats):
        raise cause

    monkeypatch.setattr(amt_pipeline, "_run_with_amt_apc", _amt_boom)
    monkeypatch.setattr(
        kong_pipeline, "should_route_to_kong",
        lambda stems, user_hint=None: pytest.fail("Kong fallback must not run"),
    )
    monkeypatch.setattr(
        stems_mod, "_run_with_stems",
        lambda audio_path, stems, stem_stats: pytest.fail("BP fallback must not run"),
    )

    with pytest.raises(public_type, match=public_message) as raised:
        transcribe_mod._run_basic_pitch_sync(
            audio, pre_separated=stems, variant="pop_cover",
        )
    assert "private detail" not in str(raised.value)
    assert raised.value.__cause__ is cause


def test_run_basic_pitch_sync_skips_amt_apc_when_not_cover_mode(
    monkeypatch, tmp_path,
):
    """Non-cover variants don't invoke AMT-APC, even with the kill switch on."""
    from backend.services import transcribe as transcribe_mod
    from backend.services import transcribe_pipeline_kong as kong_pipeline
    from backend.services import transcribe_pipeline_stems as stems_mod

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"\x00" * 100)
    stems = _stems_with_files(tmp_path)

    monkeypatch.setattr(settings, "amt_apc_enabled", True)

    amt_called = {"flag": False}

    def _amt_should_not_run(audio_path, stems, stem_stats):
        amt_called["flag"] = True
        raise AssertionError("AMT-APC should not run on faithful path")

    monkeypatch.setattr(amt_pipeline, "_run_with_amt_apc", _amt_should_not_run)
    monkeypatch.setattr(
        kong_pipeline, "should_route_to_kong",
        lambda stems, user_hint=None: False,
    )

    fake_bp = TranscriptionResult(
        midi_tracks=[
            MidiTrack(
                instrument=InstrumentRole.MELODY,
                program=0,
                confidence=0.7,
                notes=[Note(pitch=60, onset_sec=0.0, offset_sec=1.0, velocity=80)],
            ),
        ],
        analysis=HarmonicAnalysis(
            key="C:major",
            time_signature=(4, 4),
            tempo_map=[TempoMapEntry(time_sec=0.0, beat=0.0, bpm=120.0)],
        ),
        quality=QualitySignal(overall_confidence=0.7, warnings=[]),
    )
    monkeypatch.setattr(
        stems_mod, "_run_with_stems",
        lambda audio_path, stems, stem_stats: (fake_bp, b"MThd_bp"),
    )

    transcribe_mod._run_basic_pitch_sync(
        audio, pre_separated=stems, variant="audio_upload",
    )
    assert amt_called["flag"] is False


# ---------------------------------------------------------------------------
# _cover_score_from_transcription — runner-side conversion helper
# ---------------------------------------------------------------------------


def test_cover_score_splits_notes_at_middle_c():
    """Pitches < 60 land on the left hand; pitches >= 60 land on the right.
    The cover model emits arrangement-ready notes, so the split is just
    a staff cut at middle C — no overlap resolution / voice assignment."""
    from backend.jobs.runner import _cover_score_from_transcription

    txr = TranscriptionResult(
        midi_tracks=[
            MidiTrack(
                instrument=InstrumentRole.PIANO,
                program=0,
                confidence=0.8,
                notes=[
                    Note(pitch=48, onset_sec=0.0, offset_sec=1.0, velocity=70),  # LH
                    Note(pitch=60, onset_sec=0.0, offset_sec=1.0, velocity=80),  # RH (boundary)
                    Note(pitch=72, onset_sec=1.0, offset_sec=2.0, velocity=90),  # RH
                    Note(pitch=36, onset_sec=1.0, offset_sec=2.0, velocity=65),  # LH
                ],
            ),
        ],
        analysis=HarmonicAnalysis(
            key="C:major",
            time_signature=(4, 4),
            tempo_map=[TempoMapEntry(time_sec=0.0, beat=0.0, bpm=60.0)],  # 1 bps
        ),
        quality=QualitySignal(overall_confidence=0.8, warnings=[]),
    )
    score = _cover_score_from_transcription(txr)
    rh_pitches = sorted(n.pitch for n in score.right_hand)
    lh_pitches = sorted(n.pitch for n in score.left_hand)
    assert rh_pitches == [60, 72]
    assert lh_pitches == [36, 48]


def test_cover_score_converts_seconds_to_beats():
    """Onsets/offsets are converted via the analysis tempo_map. At 60 BPM,
    1 sec == 1 beat — verifies sec_to_beat plumbing is correct."""
    from backend.jobs.runner import _cover_score_from_transcription

    txr = TranscriptionResult(
        midi_tracks=[
            MidiTrack(
                instrument=InstrumentRole.PIANO,
                program=0,
                confidence=0.8,
                notes=[
                    Note(pitch=72, onset_sec=2.0, offset_sec=4.5, velocity=80),
                ],
            ),
        ],
        analysis=HarmonicAnalysis(
            key="C:major",
            time_signature=(4, 4),
            tempo_map=[TempoMapEntry(time_sec=0.0, beat=0.0, bpm=60.0)],
        ),
        quality=QualitySignal(overall_confidence=0.8, warnings=[]),
    )
    score = _cover_score_from_transcription(txr)
    assert len(score.right_hand) == 1
    note = score.right_hand[0]
    assert note.onset_beat == 2.0
    assert note.duration_beat == 2.5


def test_cover_score_carries_analysis_metadata():
    """Key, time signature, downbeats, and chord_symbols flow from
    HarmonicAnalysis into ScoreMetadata so the engraver still gets
    the audio-side analysis even though arrange is skipped."""
    from backend.contracts import RealtimeChordEvent
    from backend.jobs.runner import _cover_score_from_transcription

    txr = TranscriptionResult(
        midi_tracks=[
            MidiTrack(
                instrument=InstrumentRole.PIANO,
                program=0,
                confidence=0.8,
                notes=[Note(pitch=60, onset_sec=0.0, offset_sec=1.0, velocity=80)],
            ),
        ],
        analysis=HarmonicAnalysis(
            key="A:minor",
            time_signature=(3, 4),
            tempo_map=[TempoMapEntry(time_sec=0.0, beat=0.0, bpm=90.0)],
            downbeats=[0.0, 2.0, 4.0],
            chords=[
                RealtimeChordEvent(
                    time_sec=0.0, duration_sec=2.0,
                    label="A:min", root=9, confidence=0.9,
                ),
            ],
        ),
        quality=QualitySignal(overall_confidence=0.8, warnings=[]),
    )
    score = _cover_score_from_transcription(txr)
    assert score.metadata.key == "A:minor"
    assert score.metadata.time_signature == (3, 4)
    assert score.metadata.downbeats == [0.0, 2.0, 4.0]
    assert len(score.metadata.chord_symbols) == 1
    assert score.metadata.chord_symbols[0].label == "A:min"
    # AMT-APC does not emit pedal — pedal_events stay empty.
    assert score.metadata.pedal_events == []


def test_cover_score_handles_empty_tracks():
    """Edge case — zero notes produces an empty score, not a crash."""
    from backend.jobs.runner import _cover_score_from_transcription

    txr = TranscriptionResult(
        midi_tracks=[],
        analysis=HarmonicAnalysis(
            key="C:major",
            time_signature=(4, 4),
            tempo_map=[TempoMapEntry(time_sec=0.0, beat=0.0, bpm=120.0)],
        ),
        quality=QualitySignal(overall_confidence=0.1, warnings=[]),
    )
    score = _cover_score_from_transcription(txr)
    assert score.right_hand == []
    assert score.left_hand == []
