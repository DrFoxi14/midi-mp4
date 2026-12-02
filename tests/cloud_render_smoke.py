#!/usr/bin/env python3
"""Real cloud-container smoke test: import SATB MusicXML and render four MP4s.

This exercises the actual FastAPI import/export path and the real Verovio,
Chromium, FFmpeg and instrumental fallback toolchain. It does not claim to
validate human DiffSinger voices; that requires a separately licensed bank.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
# Running a script by path sets sys.path[0] to tests/, not the repository root.
# Add the application root explicitly so `from app.main import app` works in Docker.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SOURCE = ROOT / "web" / "browser" / "demo-satb.musicxml"
if not SOURCE.is_file() or SOURCE.stat().st_size < 100:
    raise SystemExit("SATB smoke-test MusicXML fixture is missing or empty.")

with tempfile.TemporaryDirectory(prefix="midi-mp4-cloud-smoke-") as temp_dir:
    os.environ["MIDI_MP4_DATA_DIR"] = temp_dir
    from app.main import app

    client = TestClient(app)
    with SOURCE.open("rb") as source:
        imported = client.post(
            "/api/scores",
            files={"file": (SOURCE.name, source, "application/vnd.recordare.musicxml+xml")},
        )
    if imported.status_code != 200:
        raise SystemExit(f"MusicXML import failed ({imported.status_code}): {imported.text[:1200]}")
    score = imported.json()
    expected_voices = ["Soprano", "Alto", "Tenor", "Bass"]
    if score.get("voice_order") != expected_voices:
        raise SystemExit(f"Unexpected SATB voice order: {score.get('voice_order')!r}")

    started = client.post(
        f"/api/scores/{score['score_id']}/voice-video-pack",
        json={
            "reference_bpm": 100,
            "resolution": "1080p",
            "format": "mp4",
            "accept_reflowed_engraving": True,
        },
    )
    if started.status_code != 202:
        raise SystemExit(f"Voice video job failed to start ({started.status_code}): {started.text[:1200]}")
    job_id = started.json()["job_id"]
    status = client.get(f"/api/voice-video-jobs/{job_id}")
    if status.status_code != 200 or status.json().get("status") != "completed":
        raise SystemExit(f"Voice video job did not complete: {status.status_code} {status.text[:1200]}")
    download = client.get(status.json()["download_url"])
    if download.status_code != 200 or len(download.content) < 1000:
        raise SystemExit(f"Video ZIP download failed: {download.status_code}, {len(download.content)} bytes")

    archive_path = Path(temp_dir) / "smoke-output.zip"
    archive_path.write_bytes(download.content)
    artifact_dir = Path(os.environ.get("MIDI_MP4_SMOKE_ARTIFACT_DIR", "/tmp/midi-mp4-smoke-artifacts"))
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "midi-mp4-satb-smoke.zip").write_bytes(download.content)
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        videos = [item for item in manifest["videos"]]
        if [item["voice"] for item in videos] != expected_voices:
            raise SystemExit(f"Manifest does not contain four ordered SATB videos: {videos!r}")
        for item in videos:
            name = item["file"]
            data = archive.read(name)
            if len(data) < 1000:
                raise SystemExit(f"{name} is unexpectedly small ({len(data)} bytes)")
            video_path = Path(temp_dir) / Path(name).name
            video_path.write_bytes(data)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
                check=True, capture_output=True, text=True, timeout=30,
            )
            duration = float(probe.stdout.strip())
            if not duration > 0:
                raise SystemExit(f"{name} has no playable duration.")
            print(f"PASS {name}: {len(data)} bytes, {duration:.2f}s")
        sources = {item["audio_source"] for item in videos}
        if sources != {"instrumental_synth_fallback"}:
            raise SystemExit(f"Smoke test expected instrumental fallback without voicebanks, got {sources!r}")

print("CLOUD RENDER SMOKE TEST PASSED: MusicXML import, SATB parsing, four real MP4 renders, ZIP export and FFprobe validation.")
