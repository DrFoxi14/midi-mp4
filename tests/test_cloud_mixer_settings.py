from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
import json

from fastapi.testclient import TestClient

import app.main as main_module


def _fake_score_record(directory: Path):
    return SimpleNamespace(
        directory=directory,
        score=SimpleNamespace(
            part_names={"Soprano": "Soprano", "Alto": "Alto"},
        ),
    )


def test_cloud_mixer_profiles_persist_per_score_and_per_kind(tmp_path, monkeypatch):
    record = _fake_score_record(tmp_path)
    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    score_id = "d" * 32
    client = TestClient(main_module.app)

    empty = client.get(f"/api/scores/{score_id}/mixer-settings/video")
    assert empty.status_code == 200
    assert empty.json() == {"configured": False, "values": {}}

    save_base = client.put(
        f"/api/scores/{score_id}/mixer-settings/base",
        json={"values": {"Soprano": 80, "Alto": 65}},
    )
    save_video = client.put(
        f"/api/scores/{score_id}/mixer-settings/video",
        json={"values": {"Soprano": 100, "Alto": 35}},
    )
    assert save_base.status_code == 200
    assert save_video.status_code == 200

    assert client.get(f"/api/scores/{score_id}/mixer-settings/base").json()["values"] == {
        "Soprano": 80, "Alto": 65
    }
    assert client.get(f"/api/scores/{score_id}/mixer-settings/video").json()["values"] == {
        "Soprano": 100, "Alto": 35
    }
    assert client.get(f"/api/scores/{score_id}/mixer-settings/audio").json() == {
        "configured": False, "values": {}
    }

    saved_path = record.directory / ".mixer-settings.json"
    assert saved_path.is_file()
    stored = json.loads(saved_path.read_text(encoding="utf-8"))
    assert stored["base"]["Soprano"] == 80
    assert stored["video"]["Alto"] == 35


def test_parallel_mixer_profile_saves_do_not_drop_other_profiles(tmp_path, monkeypatch):
    record = _fake_score_record(tmp_path)
    score_id = "f" * 32
    settings_path = tmp_path / ".mixer-settings.json"
    settings_path.write_text(
        json.dumps({"base": {"Soprano": 40}}),
        encoding="utf-8",
    )

    # Force overlapping reads when the endpoint does not serialize its
    # read/modify/write cycle. With the production lock, updates naturally
    # pass through this gate one at a time.
    original_read_text = Path.read_text
    concurrent_readers = 0
    readers_lock = Lock()
    all_readers_ready = Event()

    def coordinated_read_text(path, *args, **kwargs):
        nonlocal concurrent_readers
        if path == settings_path:
            with readers_lock:
                concurrent_readers += 1
                if concurrent_readers >= 3:
                    all_readers_ready.set()
            all_readers_ready.wait(timeout=0.15)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", coordinated_read_text)
    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)

    updates = {
        "base": 55,
        "video": 70,
        "audio": 85,
    }

    def save(kind, level):
        return main_module.update_mixer_settings(
            score_id,
            kind,
            main_module.MixerSettingsRequest(values={"Soprano": level}),
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(save, kind, level)
            for kind, level in updates.items()
        ]
        responses = [future.result(timeout=5) for future in futures]

    assert all(response["configured"] for response in responses)
    stored = json.loads(settings_path.read_text(encoding="utf-8"))
    assert {
        kind: stored[kind]["Soprano"] for kind in updates
    } == updates


def test_cloud_mixer_rejects_unknown_voices_and_invalid_levels(tmp_path, monkeypatch):
    record = _fake_score_record(tmp_path)
    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)
    client = TestClient(main_module.app)

    unknown = client.put(
        "/api/scores/" + "e" * 32 + "/mixer-settings/base",
        json={"values": {"Choir": 80}},
    )
    too_high = client.put(
        "/api/scores/" + "e" * 32 + "/mixer-settings/audio",
        json={"values": {"Soprano": 150}},
    )
    negative = client.put(
        "/api/scores/" + "e" * 32 + "/mixer-settings/video",
        json={"values": {"Alto": -5}},
    )
    assert unknown.status_code == 422
    assert too_high.status_code == 422
    assert negative.status_code == 422
