from __future__ import annotations

from io import BytesIO
from pathlib import Path
import wave

from fastapi.testclient import TestClient

import app.main as main_module
from app.core import ScoreData


def _wav_bytes(sample_rate: int = 44100) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(sample_rate)
        target.writeframes(b"\x00\x00" * sample_rate)
    return output.getvalue()


def _record(path: Path) -> main_module.ScoreRecord:
    score = ScoreData(
        title="SATB test",
        part_names={
            "Soprano": "Soprano",
            "Alto": "Alto",
            "Tenor": "Tenor",
            "Bass": "Bass",
        },
        notes=[],
        tempos=[],
        total_quarters=8.0,
        musicxml_path="",
        voice_order=["Soprano", "Alto", "Tenor", "Bass"],
    )
    return main_module.ScoreRecord(score, path, "satb.musicxml")


def test_automatic_job_renders_all_tracks_and_imports_them_atomically(tmp_path, monkeypatch):
    record = _record(tmp_path)
    rendered_parts: list[int] = []

    class FakeOpenUtauAPI:
        def status(self):
            return {
                "available": True,
                "singers": [
                    {"id": "female-ro", "name": "Romanian Female"},
                    {"id": "male-ro", "name": "Romanian Male"},
                ],
            }

        def render_part(self, project_path, part_index, sample_rate=44100):
            assert project_path.is_file()
            assert project_path.suffix == ".ustx"
            assert sample_rate == 44100
            rendered_parts.append(part_index)
            return _wav_bytes(sample_rate)

    def fake_build(score, output_path, reference_bpm, male_singer_id, female_singer_id):
        assert reference_bpm == 100
        assert male_singer_id == "male-ro"
        assert female_singer_id == "female-ro"
        output_path.write_text("test ustx", encoding="utf-8")
        return {
            "voices": ["Soprano", "Alto", "Tenor", "Bass"],
            "lyric_alignment": {
                "events": [{"voice": "Soprano", "kind": "syllable"}],
                "syllable_count": 1,
                "melisma_count": 0,
                "pause_count": 0,
            },
        }

    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setattr(main_module, "OpenUtauAPIClient", FakeOpenUtauAPI)
    monkeypatch.setattr(main_module, "build_romanian_ustx", fake_build)
    monkeypatch.setitem(
        main_module.romanian_vocal_jobs,
        "test-vocal-job",
        {"job_id": "test-vocal-job", "score_id": "test-score", "status": "queued"},
    )

    main_module._run_romanian_vocal_job(
        "test-vocal-job",
        "test-score",
        {
            "reference_bpm": 100,
            "male_singer_id": "male-ro",
            "female_singer_id": "female-ro",
        },
    )

    job = main_module.romanian_vocal_jobs["test-vocal-job"]
    assert job["status"] == "completed"
    assert job["rendered_voices"] == ["Soprano", "Alto", "Tenor", "Bass"]
    assert rendered_parts == [0, 1, 2, 3]
    assert job["stems"]["usable_count"] == 4
    for voice in ("Soprano", "Alto", "Tenor", "Bass"):
        assert main_module.vocal_stem_path(tmp_path / "vocal-stems", voice).is_file()


def test_automatic_job_preserves_matching_stems_and_renders_only_missing_voices(tmp_path, monkeypatch):
    record = _record(tmp_path)
    main_module._commit_generated_vocal_stems(
        record,
        {"Soprano": _wav_bytes()},
        100.0,
        {"Soprano": "female-ro"},
    )
    existing_soprano = main_module.vocal_stem_path(tmp_path / "vocal-stems", "Soprano").read_bytes()
    rendered_parts: list[int] = []

    class FakeOpenUtauAPI:
        def status(self):
            return {
                "available": True,
                "singers": [
                    {"id": "female-ro", "name": "Romanian Female"},
                    {"id": "male-ro", "name": "Romanian Male"},
                ],
            }

        def render_part(self, project_path, part_index, sample_rate=44100):
            rendered_parts.append(part_index)
            return _wav_bytes(sample_rate)

    def fake_build(score, output_path, reference_bpm, male_singer_id, female_singer_id):
        output_path.write_text("test ustx", encoding="utf-8")
        return {
            "voices": ["Soprano", "Alto", "Tenor", "Bass"],
            "lyric_alignment": {"events": [], "syllable_count": 0, "melisma_count": 0, "pause_count": 0},
        }

    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setattr(main_module, "OpenUtauAPIClient", FakeOpenUtauAPI)
    monkeypatch.setattr(main_module, "build_romanian_ustx", fake_build)
    monkeypatch.setitem(
        main_module.romanian_vocal_jobs,
        "test-preserve-job",
        {"job_id": "test-preserve-job", "score_id": "test-score", "status": "queued"},
    )

    main_module._run_romanian_vocal_job(
        "test-preserve-job",
        "test-score",
        {
            "reference_bpm": 100,
            "male_singer_id": "male-ro",
            "female_singer_id": "female-ro",
        },
    )

    job = main_module.romanian_vocal_jobs["test-preserve-job"]
    assert job["status"] == "completed"
    assert rendered_parts == [1, 2, 3]
    assert job["preserved_voices"] == ["Soprano"]
    assert job["stems"]["usable_count"] == 4
    assert main_module.vocal_stem_path(tmp_path / "vocal-stems", "Soprano").read_bytes() == existing_soprano


def test_note_correction_is_blocked_while_vocal_render_is_running(tmp_path, monkeypatch):
    record = _record(tmp_path)
    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setitem(
        main_module.romanian_vocal_jobs,
        "busy-vocal-job",
        {"job_id": "busy-vocal-job", "score_id": "test-score", "status": "running"},
    )
    response = TestClient(main_module.app).put(
        "/api/scores/test-score/notes/0",
        json={"pitch": 64},
    )
    assert response.status_code == 409
    assert "randare audio/video" in response.json()["detail"]


def test_vocal_stem_mutations_are_blocked_while_video_render_is_running(tmp_path, monkeypatch):
    record = _record(tmp_path)
    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setitem(
        main_module.voice_video_jobs,
        "busy-video-job",
        {"job_id": "busy-video-job", "score_id": "test-score", "status": "running"},
    )
    client = TestClient(main_module.app)

    single_upload = client.post(
        "/api/scores/test-score/vocal-stems/Soprano?reference_bpm=100",
        files={"file": ("soprano.wav", _wav_bytes(), "audio/wav")},
    )
    pack_upload = client.post(
        "/api/scores/test-score/vocal-stems-pack?reference_bpm=100",
        files={"file": ("stems.zip", b"not read because render is active", "application/zip")},
    )
    delete_stem = client.delete("/api/scores/test-score/vocal-stems/Soprano")

    assert single_upload.status_code == 409
    assert pack_upload.status_code == 409
    assert delete_stem.status_code == 409
