from __future__ import annotations

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import json
import zipfile

from fastapi.testclient import TestClient

import app.main as main_module


def _licensed_test_voicebank_zip() -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("RomanianBank/character.txt", "name=RomanianBank\n")
        archive.writestr("RomanianBank/dsconfig.yaml", "phonemes: []\n")
        archive.writestr("RomanianBank/dsdur/dsconfig.yaml", "phonemes: []\n")
        archive.writestr("RomanianBank/dsdur/model.onnx", b"test-only-model")
    return output.getvalue()


def test_online_auth_gate_and_secure_session_cookie(monkeypatch):
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "true")
    monkeypatch.setenv("MIDI_MP4_APP_PASSWORD", "long-private-password-123")
    monkeypatch.setenv("MIDI_MP4_SESSION_SECRET", "s" * 64)
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    client = TestClient(main_module.app, base_url="https://testserver")
    session = client.get("/api/auth/session")
    assert session.status_code == 200
    assert session.json() == {
        "authenticated": False,
        "login_required": True,
        "configured": True,
    }

    blocked = client.get("/api/vocals/status")
    assert blocked.status_code == 401
    assert blocked.json()["login_required"] is True

    wrong = client.post("/api/auth/login", json={"password": "wrong-password"})
    assert wrong.status_code == 401

    accepted = client.post(
        "/api/auth/login",
        json={"password": "long-private-password-123"},
    )
    assert accepted.status_code == 200
    cookie = accepted.headers.get("set-cookie", "")
    assert "midi_mp4_session=" in cookie
    assert "httponly" in cookie.casefold()
    assert "secure" in cookie.casefold()
    assert "samesite=strict" in cookie.casefold()
    assert client.get("/api/auth/session").json()["authenticated"] is True

    logout = client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert client.get("/api/auth/session").json()["authenticated"] is False
    assert client.get("/api/vocals/status").status_code == 401


def test_online_login_throttles_repeated_wrong_passwords(monkeypatch):
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "true")
    monkeypatch.setenv("MIDI_MP4_APP_PASSWORD", "long-private-password-123")
    monkeypatch.setenv("MIDI_MP4_SESSION_SECRET", "s" * 64)
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    client = TestClient(main_module.app, base_url="https://testserver")
    for _ in range(5):
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
    blocked = client.post(
        "/api/auth/login",
        json={"password": "long-private-password-123"},
    )
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After")


def test_completed_job_result_can_be_recovered_after_process_restart(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    data_root.mkdir()
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    commits: list[str] = []
    main_module.configure_cloud_volume_commit(lambda: commits.append("commit"))

    job_id = "a" * 32
    score_id = "b" * 32
    export_path = data_root / score_id / "exports" / "SATB.zip"
    export_path.parent.mkdir(parents=True)
    export_path.write_bytes(b"test-export")
    main_module.video_jobs[job_id] = {
        "job_id": job_id,
        "score_id": score_id,
        "status": "completed",
        "progress": 1.0,
        "path": str(export_path),
        "filename": export_path.name,
    }

    main_module._persist_job_result(main_module.video_jobs, job_id)
    main_module.video_jobs.clear()
    recovered = main_module._get_job_result(main_module.video_jobs, job_id)

    assert recovered is not None
    assert recovered["status"] == "completed"
    assert recovered["path"] == str(export_path)
    assert commits == ["commit"]

    main_module.configure_cloud_volume_commit(None)


def test_online_voicebank_upload_is_chunked_validated_and_persistent(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    upload_root = data_root / ".voicebank-upload-sessions"
    xdg_root = tmp_path / "xdg"
    data_root.mkdir()
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    monkeypatch.setattr(main_module, "VOICEBANK_UPLOAD_ROOT", upload_root)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_root))
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    restarts: list[bool] = []
    monkeypatch.setattr(
        main_module.app.state,
        "openutau_restart",
        lambda: restarts.append(True),
        raising=False,
    )
    monkeypatch.setattr(
        main_module,
        "openutau_api_status",
        lambda: {
            "available": True,
            "reachable": True,
            "singers": [{"id": "midi-mp4-123/RomanianBank", "name": "RomanianBank"}],
            "message": "Voicebank detected.",
        },
    )

    payload = _licensed_test_voicebank_zip()
    client = TestClient(main_module.app)
    started = client.post(
        "/api/voicebanks/upload/start",
        json={"filename": "romanian-bank.zip", "size_bytes": len(payload)},
    )
    assert started.status_code == 201
    upload_id = started.json()["upload_id"]
    chunk_size = started.json()["chunk_size"]
    chunk_count = started.json()["chunk_count"]
    assert chunk_count == (len(payload) + chunk_size - 1) // chunk_size

    for index in range(chunk_count):
        chunk = payload[index * chunk_size : (index + 1) * chunk_size]
        response = client.put(
            f"/api/voicebanks/upload/{upload_id}/chunks/{index}",
            content=chunk,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 200

    completed = client.post(f"/api/voicebanks/upload/{upload_id}/complete")
    assert completed.status_code == 201
    assert completed.json()["installed"] is True
    assert completed.json()["voicebank_count"] == 1
    assert completed.json()["available"] is True
    assert len(restarts) == 1

    installed = list((xdg_root / "OpenUtau" / "Singers").glob("midi-mp4-*"))
    assert len(installed) == 1
    assert (installed[0] / "RomanianBank" / "dsconfig.yaml").is_file()
    assert (installed[0] / "RomanianBank" / "dsdur" / "dsconfig.yaml").is_file()


def test_online_voicebank_upload_rejects_zip_path_traversal(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    upload_root = data_root / ".voicebank-upload-sessions"
    data_root.mkdir()
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    monkeypatch.setattr(main_module, "VOICEBANK_UPLOAD_ROOT", upload_root)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)
    monkeypatch.setattr(main_module.app.state, "openutau_restart", lambda: None, raising=False)

    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("../escaped.txt", "unsafe")
    payload = output.getvalue()

    client = TestClient(main_module.app)
    started = client.post(
        "/api/voicebanks/upload/start",
        json={"filename": "unsafe.zip", "size_bytes": len(payload)},
    )
    assert started.status_code == 201
    upload_id = started.json()["upload_id"]
    response = client.put(
        f"/api/voicebanks/upload/{upload_id}/chunks/0",
        content=payload,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 200

    completed = client.post(f"/api/voicebanks/upload/{upload_id}/complete")
    assert completed.status_code == 422
    assert not (tmp_path / "escaped.txt").exists()


def test_concert_setlist_is_stored_in_the_persistent_cloud_data_root(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    data_root.mkdir()
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    client = TestClient(main_module.app)
    empty = client.get("/api/user-settings/concert")
    assert empty.status_code == 200
    assert empty.json()["configured"] is False
    assert empty.json()["setlist"] == []

    payload = {
        "setlist": [{
            "id": "set-cloud-001",
            "scoreId": "c" * 32,
            "title": "Repetiție SATB",
            "sourceName": "cor.musicxml",
            "tempo": 104,
        }],
        "active_setlist_id": "set-cloud-001",
        "auto_advance": True,
    }
    saved = client.put("/api/user-settings/concert", json=payload)
    assert saved.status_code == 200
    assert saved.json()["configured"] is True

    # Read through a fresh test client to simulate a new browser session.
    reloaded = TestClient(main_module.app).get("/api/user-settings/concert")
    assert reloaded.status_code == 200
    assert reloaded.json()["setlist"] == payload["setlist"]
    assert reloaded.json()["active_setlist_id"] == "set-cloud-001"
    assert reloaded.json()["auto_advance"] is True
    assert (data_root / ".concert-settings.json").is_file()


def test_concert_setlist_rejects_invalid_score_ids(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    data_root.mkdir()
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    item = {
        "id": "set-cloud-001",
        "scoreId": "not-a-score-id",
        "title": "Repetiție SATB",
        "tempo": 100,
    }
    response = TestClient(main_module.app).put(
        "/api/user-settings/concert",
        json={"setlist": [item], "active_setlist_id": item["id"], "auto_advance": False},
    )
    assert response.status_code == 422
    assert not (data_root / ".concert-settings.json").exists()


def test_concert_setlist_rejects_duplicate_ids(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    data_root.mkdir()
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    item = {
        "id": "set-cloud-001",
        "scoreId": "c" * 32,
        "title": "Repetiție SATB",
        "tempo": 100,
    }
    response = TestClient(main_module.app).put(
        "/api/user-settings/concert",
        json={
            "setlist": [item, item],
            "active_setlist_id": item["id"],
            "auto_advance": False,
        },
    )
    assert response.status_code == 422
    assert not (data_root / ".concert-settings.json").exists()


def test_deleting_score_prunes_its_cloud_concert_setlist_reference(tmp_path, monkeypatch):
    data_root = tmp_path / "midi-mp4-data"
    score_id = "f" * 32
    remaining_score_id = "e" * 32
    score_dir = data_root / score_id
    score_dir.mkdir(parents=True)
    data_root.mkdir(exist_ok=True)
    settings_path = data_root / ".concert-settings.json"
    settings_path.write_text(json.dumps({
        "setlist": [
            {"id": "set-deleted", "scoreId": score_id, "title": "Ștearsă", "tempo": 100},
            {"id": "set-kept", "scoreId": remaining_score_id, "title": "Rămasă", "tempo": 110},
        ],
        "active_setlist_id": "set-deleted",
        "auto_advance": True,
    }), encoding="utf-8")

    record = SimpleNamespace(directory=score_dir)
    monkeypatch.setattr(main_module, "DATA_ROOT", data_root)
    monkeypatch.setattr(main_module, "get_score", lambda _score_id: record)
    monkeypatch.setattr(main_module, "scores", {score_id: record})
    monkeypatch.setenv("MIDI_MP4_REQUIRE_LOGIN", "false")
    monkeypatch.setattr(main_module.app.state, "cloud_volume_commit", None, raising=False)

    response = TestClient(main_module.app).delete(f"/api/scores/{score_id}")
    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert not score_dir.exists()

    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert [item["id"] for item in settings["setlist"]] == ["set-kept"]
    assert settings["active_setlist_id"] == "set-kept"
    assert settings["auto_advance"] is True
