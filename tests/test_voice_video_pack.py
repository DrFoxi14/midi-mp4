from __future__ import annotations

import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

import app.main as main_module
from app.core import NoteEvent, ScoreData, TempoEvent
from app.main import ScoreRecord


def _record(tmp_path: Path) -> ScoreRecord:
    voices = ["Soprano", "Alto", "Tenor", "Bass"]
    musicxml = tmp_path / "choir.musicxml"
    musicxml.write_text("<score-partwise/>", encoding="utf-8")
    notes = [
        NoteEvent(voice, voice, pitch, 0.0, 4.0)
        for voice, pitch in zip(voices, [72, 67, 60, 48])
    ]
    score = ScoreData(
        "Choir song",
        {voice: voice for voice in voices},
        notes,
        [TempoEvent(0.0, 100.0)],
        4.0,
        str(musicxml),
        voices,
    )
    return ScoreRecord(score, tmp_path, "choir.musicxml")


def test_voice_video_pack_renders_one_isolated_video_per_voice(tmp_path, monkeypatch):
    record = _record(tmp_path)
    score_id = "voice-video-pack-test"
    monkeypatch.setitem(main_module.scores, score_id, record)
    calls = []

    def fake_render(score, musicxml_path, output_path, **options):
        calls.append(options)
        output_path.write_bytes(b"fake video for " + options["voice"].encode("utf-8"))
        return {
            "bytes": output_path.stat().st_size,
            "duration_seconds": 2.5,
            "renderer": "test-double",
        }

    monkeypatch.setattr(main_module, "render_score_video", fake_render)
    client = TestClient(main_module.app)
    response = client.post(
        f"/api/scores/{score_id}/voice-video-pack",
        json={
            "reference_bpm": 100,
            "resolution": "1080p",
            "format": "mp4",
            "accept_reflowed_engraving": True,
        },
    )

    assert response.status_code == 202
    job_id = response.json()["job_id"]
    status = client.get(f"/api/voice-video-jobs/{job_id}")
    assert status.status_code == 200
    assert status.json()["status"] == "completed"
    assert status.json()["progress"] == 1.0
    response = client.get(status.json()["download_url"])
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/zip")
    # Completed packs remain available in the local exports folder after a download.
    second_download = client.get(status.json()["download_url"])
    assert second_download.status_code == 200
    assert second_download.content == response.content
    assert len(calls) == 4
    assert [call["voice"] for call in calls] == ["Soprano", "Alto", "Tenor", "Bass"]
    assert all(call["audio_mode"] == "isolated" for call in calls)

    archive_path = tmp_path / "voice-videos.zip"
    archive_path.write_bytes(response.content)
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        assert names == {
            "video/01-soprano.mp4",
            "video/02-alto.mp4",
            "video/03-tenor.mp4",
            "video/04-bass.mp4",
            "manifest.json",
            "README.txt",
        }
        manifest = json.loads(archive.read("manifest.json"))
        assert [item["voice"] for item in manifest["videos"]] == [
            "Soprano", "Alto", "Tenor", "Bass"
        ]
        assert all(
            item["audio_source"] == "instrumental_synth_fallback"
            for item in manifest["videos"]
        )




def _valid_wav_bytes() -> bytes:
    from io import BytesIO
    import wave

    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)
        wav.writeframes(b"\x00\x00" * 22050)
    return output.getvalue()

def test_voice_video_pack_marks_imported_singing_wav_per_voice(tmp_path, monkeypatch):
    record = _record(tmp_path)
    score_id = "voice-video-human-stem-test"
    monkeypatch.setitem(main_module.scores, score_id, record)
    client = TestClient(main_module.app)
    uploaded = client.post(
        f"/api/scores/{score_id}/vocal-stems/Soprano?reference_bpm=100",
        files={"file": ("OpenUtau-Soprano.wav", _valid_wav_bytes(), "audio/wav")},
    )
    assert uploaded.status_code == 200, uploaded.text

    def fake_render(score, musicxml_path, output_path, **options):
        output_path.write_bytes(b"fake video")
        return {"bytes": 10, "duration_seconds": 2.5, "renderer": "test-double"}

    monkeypatch.setattr(main_module, "render_score_video", fake_render)
    client = TestClient(main_module.app)
    response = client.post(
        f"/api/scores/{score_id}/voice-video-pack",
        json={"accept_reflowed_engraving": True},
    )

    assert response.status_code == 202
    job_id = response.json()["job_id"]
    status = client.get(f"/api/voice-video-jobs/{job_id}")
    assert status.json()["status"] == "completed"
    response = client.get(status.json()["download_url"])
    assert response.status_code == 200
    archive_path = tmp_path / "voice-videos-with-stem.zip"
    archive_path.write_bytes(response.content)
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    sources = {item["voice"]: item["audio_source"] for item in manifest["videos"]}
    assert sources["Soprano"] == "imported_singing_wav"
    assert sources["Alto"] == "instrumental_synth_fallback"
    assert sources["Tenor"] == "instrumental_synth_fallback"
    assert sources["Bass"] == "instrumental_synth_fallback"


def test_voice_video_pack_manifest_discloses_cloud_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("MIDI_MP4_DEPLOYMENT_MODE", "online")
    record = _record(tmp_path)

    def fake_render(score, musicxml_path, output_path, **options):
        output_path.write_bytes(b"fake video")
        return {"bytes": 10, "duration_seconds": 2.5, "renderer": "test-double"}

    monkeypatch.setattr(main_module, "render_score_video", fake_render)
    archive_path = tmp_path / "voice-videos-cloud.zip"
    main_module._build_voice_video_pack(
        record, archive_path, 100, "1080p", "mp4", {}
    )

    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        readme = archive.read("README.txt").decode("utf-8")

    assert manifest["storage_mode"] == "cloud"
    assert "private cloud workspace" in manifest["privacy"]
    assert "cloud" in readme.casefold()


def test_voice_video_pack_requires_explicit_engraving_consent(tmp_path, monkeypatch):
    record = _record(tmp_path)
    score_id = "voice-video-consent-test"
    monkeypatch.setitem(main_module.scores, score_id, record)

    def should_not_render(*args, **kwargs):
        raise AssertionError("Rendering must not start without explicit consent")

    monkeypatch.setattr(main_module, "render_score_video", should_not_render)
    response = TestClient(main_module.app).post(
        f"/api/scores/{score_id}/voice-video-pack",
        json={"accept_reflowed_engraving": False},
    )
    assert response.status_code == 422
    assert "Confirmă explicit" in response.json()["detail"]



def test_midi_extensions_are_accepted_by_score_preparation(tmp_path):
    from app.core import _prepare_musicxml

    for suffix in (".mid", ".midi"):
        source = tmp_path / ("source" + suffix)
        source.write_bytes(b"MThd" + b"\x00" * 10)
        assert _prepare_musicxml(source, tmp_path / "work") == source


def _multitrack_midi_bytes() -> bytes:
    from io import BytesIO
    import mido

    midi = mido.MidiFile(type=1, ticks_per_beat=480)
    for index, (voice, pitch) in enumerate(zip(
        ("Soprano", "Alto", "Tenor", "Bass"),
        (72, 67, 60, 48),
    )):
        track = mido.MidiTrack()
        midi.tracks.append(track)
        track.append(mido.MetaMessage("track_name", name=voice, time=0))
        if index == 0:
            track.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(96), time=0))
        track.append(mido.Message("program_change", channel=index, program=0, time=0))
        track.append(mido.Message(
            "note_on", channel=index, note=pitch, velocity=82, time=0
        ))
        track.append(mido.Message(
            "note_off", channel=index, note=pitch, velocity=0, time=480
        ))
        track.append(mido.MetaMessage("end_of_track", time=0))

    output = BytesIO()
    midi.save(file=output)
    return output.getvalue()


def test_upload_parses_multitrack_midi_into_four_satb_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "DATA_ROOT", tmp_path)
    response = TestClient(main_module.app).post(
        "/api/scores",
        files={"file": ("four-voices.mid", _multitrack_midi_bytes(), "audio/midi")},
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["source_name"] == "four-voices.mid"
    assert result["voice_order"] == ["Soprano", "Alto", "Tenor", "Bass"]
    assert set(result["part_names"]) == {"Soprano", "Alto", "Tenor", "Bass"}
    assert result["note_count"] == 4
    assert {note["pitch"] for note in result["notes"] if not note["is_rest"]} == {
        72, 67, 60, 48
    }

    score_id = result["score_id"]
    musicxml = TestClient(main_module.app).get(
        f"/api/scores/{score_id}/musicxml"
    )
    assert musicxml.status_code == 200
    assert b"score-partwise" in musicxml.content or b"score-timewise" in musicxml.content
