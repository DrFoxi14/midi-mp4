from io import BytesIO
from pathlib import Path
import json
import math
import struct
import wave

import pytest

from app.core import NoteEvent, ScoreData, TempoEvent
import app.vocals as vocals


def _score():
    voices = ["Soprano", "Alto", "Tenor", "Bass"]
    notes = [
        NoteEvent("Soprano", "Soprano", 72, 0.0, 4.0),
        NoteEvent("Alto", "Alto", 67, 0.0, 4.0),
        NoteEvent("Tenor", "Tenor", 60, 0.0, 4.0),
        NoteEvent("Bass", "Bass", 48, 0.0, 4.0),
    ]
    return ScoreData(
        "Focused mix test",
        {voice: voice for voice in voices},
        notes,
        [TempoEvent(0, 100)],
        4.0,
        "",
        voices,
    )


def _bass_wav() -> bytes:
    output = BytesIO()
    rate = 22050
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(rate)
        samples = b"".join(
            struct.pack("<h", int(10000 * math.sin(2 * math.pi * 110 * i / rate)))
            for i in range(int(0.4 * rate))
        )
        wav_file.writeframes(samples)
    return output.getvalue()


def test_focused_mix_keeps_50_percent_accompaniment_after_imported_lead(tmp_path, monkeypatch):
    stems = tmp_path / "vocal-stems"
    stems.mkdir()
    vocals.vocal_stem_path(stems, "Bass").write_bytes(_bass_wav())
    vocals.vocal_stem_metadata_path(stems, "Bass").write_text(
        json.dumps({"voice": "Bass", "reference_bpm": 100, "duration_seconds": 0.4}),
        encoding="utf-8",
    )

    monkeypatch.setattr(vocals.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(vocals, "render_preview_wav", lambda *args, **kwargs: b"fake synth WAV")
    captured = {}

    def fake_ffmpeg(args, **kwargs):
        filter_text = args[args.index("-filter_complex") + 1]
        captured["filter"] = filter_text
        Path(args[-1]).write_bytes(b"RIFF" + b"\x00" * 96)
        return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(vocals.subprocess, "run", fake_ffmpeg)
    levels = {"Soprano": 50, "Alto": 50, "Tenor": 50, "Bass": 100}
    result = vocals.mix_vocal_audio(
        _score(), stems, ["Soprano", "Alto", "Tenor", "Bass"], 100,
        focus_voice="Bass",
        volume_by_voice=levels,
        normalize_duration=True,
    )

    assert result and len(result) > 44
    assert "loudnorm=I=-20:TP=-2:LRA=11" in captured["filter"]
    assert captured["filter"].count("volume=0.2750") == 3
    assert "volume=1.0000" in captured["filter"]
    assert "amix=inputs=4" in captured["filter"]



def test_stale_vocal_stem_is_reported_and_never_reused(tmp_path):
    stems = tmp_path / "vocal-stems"
    stems.mkdir()
    vocals.vocal_stem_path(stems, "Bass").write_bytes(_bass_wav())
    vocals.vocal_stem_metadata_path(stems, "Bass").write_text(
        json.dumps({"voice": "Bass", "reference_bpm": 100, "duration_seconds": 0.4}),
        encoding="utf-8",
    )

    marked = vocals.mark_vocal_stem_stale(stems, "Bass", {
        "measure": "2", "start_q": 4.0, "old_pitch": 48, "new_pitch": 49,
    })
    assert marked is True
    listed = vocals.list_vocal_stems(stems, ["Soprano", "Bass"])
    bass = next(item for item in listed["voices"] if item["voice"] == "Bass")
    assert bass["uploaded"] is True
    assert bass["stale"] is True
    assert bass["usable"] is False
    assert listed["usable_count"] == 0
    assert "ignorate" in listed["message"]

    # If the only imported stem is stale, the mixer returns None so callers use
    # the corrected score's local synthesizer instead of stale recorded audio.
    assert vocals.mix_vocal_audio(_score(), stems, ["Bass"], 100) is None


def test_vocal_engine_status_discovers_the_standard_macos_openutau_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    singers = home / "Library" / "OpenUtau" / "Singers"
    bank = singers / "NeoDIVA"
    bank.mkdir(parents=True)
    (bank / "character.txt").write_text("name=NeoDIVA", encoding="utf-8")

    monkeypatch.setattr(vocals.Path, "home", staticmethod(lambda: home))
    monkeypatch.delenv("MIDI_MP4_OPENUTAU_SINGERS", raising=False)
    monkeypatch.delenv("MIDI_MP4_OPENUTAU", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(vocals.shutil, "which", lambda _command: None)

    status = vocals.vocal_engine_status()
    assert status["singer_bank_count"] == 1
    assert status["singer_bank_directory"] == str(singers)


def test_vocal_engine_status_includes_additional_singer_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    data_dir = home / "Library" / "OpenUtau"
    data_dir.mkdir(parents=True)
    extra = tmp_path / "extra-singers"
    bank = extra / "nested" / "RomanianBank"
    bank.mkdir(parents=True)
    (bank / "character.yaml").write_text("name: Romanian Bank", encoding="utf-8")
    (data_dir / "prefs.json").write_text(
        json.dumps({"AdditionalSingerPath": str(extra)}),
        encoding="utf-8",
    )

    monkeypatch.setattr(vocals.Path, "home", staticmethod(lambda: home))
    monkeypatch.delenv("MIDI_MP4_OPENUTAU_SINGERS", raising=False)
    monkeypatch.delenv("MIDI_MP4_OPENUTAU", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(vocals.shutil, "which", lambda _command: None)

    status = vocals.vocal_engine_status()
    assert status["singer_bank_count"] == 1
    assert status["singer_bank_directory"] == str(extra)


def test_vocal_engine_status_handles_no_installed_singer_roots(tmp_path, monkeypatch):
    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setattr(vocals.Path, "home", staticmethod(lambda: home))
    monkeypatch.delenv("MIDI_MP4_OPENUTAU_SINGERS", raising=False)
    monkeypatch.delenv("MIDI_MP4_OPENUTAU", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(vocals.shutil, "which", lambda _command: None)

    status = vocals.vocal_engine_status()
    assert status["singer_bank_count"] == 0
    assert status["singer_bank_directory"] is None


def test_vocal_stem_inventory_requires_an_existing_valid_pcm_wav(tmp_path):
    stems = tmp_path / "vocal-stems"
    stems.mkdir()
    wav_path = vocals.vocal_stem_path(stems, "Soprano")
    meta_path = vocals.vocal_stem_metadata_path(stems, "Soprano")
    metadata = {"voice": "Soprano", "reference_bpm": 100, "duration_seconds": 0.4}

    meta_path.write_text(json.dumps(metadata), encoding="utf-8")
    missing = vocals.list_vocal_stems(stems, ["Soprano"])["voices"][0]
    assert missing["uploaded"] is False
    assert missing["missing_file"] is True
    assert missing["usable"] is False

    wav_path.write_bytes(b"not a wav")
    invalid = vocals.list_vocal_stems(stems, ["Soprano"])["voices"][0]
    assert invalid["uploaded"] is True
    assert invalid["invalid_file"] is True
    assert invalid["usable"] is False
    assert vocals.mix_vocal_audio(_score(), stems, ["Soprano"], 100) is None

    wav_path.write_bytes(_bass_wav())
    valid = vocals.list_vocal_stems(stems, ["Soprano"])["voices"][0]
    assert valid["uploaded"] is True
    assert valid["invalid_file"] is False
    assert valid["usable"] is True

    meta_path.unlink()
    orphan = vocals.list_vocal_stems(stems, ["Soprano"])["voices"][0]
    assert orphan["uploaded"] is False
    assert orphan["orphan_file"] is True
    assert orphan["usable"] is False
    assert vocals.mix_vocal_audio(_score(), stems, ["Soprano"], 100) is None
