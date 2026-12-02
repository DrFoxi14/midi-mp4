"""Cloud-capable FastAPI application for the MIDI-MP4 SATB workstation."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import hmac
import html
import json, os, re, shutil, stat, subprocess, tempfile, threading, time, uuid, zipfile
from pathlib import Path, PurePosixPath
from fastapi import BackgroundTasks, Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from typing import Any, Callable, Literal
from datetime import datetime, timezone
from music21 import chord as m21chord, converter as m21converter, note as m21note, pitch as m21pitch
from app.core import ScoreData, make_midi_bytes, parse_score, render_preview_wav, find_musescore, piano_backend_info, set_runtime_soundfont
from app.video import VideoExportError, render_score_video, video_dependencies
from app.conductor import analyze_score, measure_ranges, validate_annotations
from app.omr import omr_status, run_omr_to_musicxml
from app.intonation import IntonationError, MAX_RECORDING_BYTES, analyze_voice_recording
from app.vocals import (
    MAX_VOCAL_STEM_BYTES, VocalSynthesisError, list_vocal_stems, mark_vocal_stem_stale,
    mix_vocal_audio, validate_vocal_wav, vocal_engine_status,
    vocal_stem_metadata_path, vocal_stem_path, voice_slug,
)
from app.romanian_singing import build_romanian_ustx, romanian_singing_status
from app.openutau import launch_project as launch_openutau_project, openutau_status
from app.openutau_api import OpenUtauAPIClient, OpenUtauAPIError, openutau_api_status

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
DATA_ROOT = Path(os.environ.get("MIDI_MP4_DATA_DIR", str(Path.home() / ".local" / "share" / "midi-mp4"))).expanduser()
DATA_ROOT.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_SOUNDFONT_BYTES = 512 * 1024 * 1024
MAX_VOICEBANK_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_VOICEBANK_UNPACKED_BYTES = 4 * 1024 * 1024 * 1024
MAX_VOICEBANK_FILES = 50000
VOICEBANK_CHUNK_BYTES = 8 * 1024 * 1024
VOICEBANK_UPLOAD_ROOT = DATA_ROOT / ".voicebank-upload-sessions"
DIRECT_EXTENSIONS = {".musicxml", ".xml", ".mxl", ".mscz", ".mid", ".midi"}
OMR_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
ALLOWED_EXTENSIONS = DIRECT_EXTENSIONS | OMR_EXTENSIONS

@dataclass
class ScoreRecord:
    score: ScoreData
    directory: Path
    original_name: str

scores: dict[str, ScoreRecord] = {}
video_jobs: dict[str, dict] = {}
voice_video_jobs: dict[str, dict] = {}
romanian_vocal_jobs: dict[str, dict] = {}


def _score_has_active_render(score_id: str) -> bool:
    """Return whether a background audio/video job is currently reading this score."""
    return any(
        job.get("score_id") == score_id and job.get("status") in {"queued", "running"}
        for collection in (video_jobs, voice_video_jobs, romanian_vocal_jobs)
        for job in collection.values()
    )


def _ensure_score_idle(score_id: str) -> None:
    if _score_has_active_render(score_id):
        raise HTTPException(
            status_code=409,
            detail="Partitura este folosită de o randare audio/video. Așteaptă finalizarea înainte de modificare.",
        )


app = FastAPI(title="MIDI-MP4 Online", version="0.2.0",
              description="Cloud-hosted SATB score analysis, DiffSinger rendering and video export.",
              docs_url="/api/docs", redoc_url=None)

ONLINE_SESSION_COOKIE = "midi_mp4_session"
ONLINE_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
ONLINE_AUTH_EXEMPT_PATHS = {"/api/auth/session", "/api/auth/login", "/api/auth/logout"}
_login_lock = threading.Lock()
_login_attempts: dict[str, dict[str, float | int]] = {}
_volume_commit_lock = threading.Lock()
_mixer_settings_lock = threading.Lock()


def _online_login_required() -> bool:
    return os.environ.get("MIDI_MP4_REQUIRE_LOGIN", "").strip().casefold() in {"1", "true", "yes", "on"}


def _online_auth_secrets() -> tuple[str, str]:
    return (
        os.environ.get("MIDI_MP4_APP_PASSWORD", ""),
        os.environ.get("MIDI_MP4_SESSION_SECRET", ""),
    )


def _session_signature(timestamp: int, password: str, secret: str) -> str:
    payload = f"midi-mp4-online:v1:{timestamp}:{password}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _make_online_session_token() -> str:
    password, secret = _online_auth_secrets()
    if not password or not secret:
        raise RuntimeError("Online login is enabled but its password/signing secret is missing.")
    timestamp = int(time.time())
    return f"{timestamp}.{_session_signature(timestamp, password, secret)}"


def _valid_online_session(request: Request) -> bool:
    if not _online_login_required():
        return True
    password, secret = _online_auth_secrets()
    if not password or not secret:
        return False
    try:
        timestamp_text, supplied_signature = request.cookies.get(ONLINE_SESSION_COOKIE, "").split(".", 1)
        timestamp = int(timestamp_text)
    except (ValueError, AttributeError):
        return False
    age = int(time.time()) - timestamp
    return -60 <= age <= ONLINE_SESSION_TTL_SECONDS and hmac.compare_digest(
        supplied_signature, _session_signature(timestamp, password, secret)
    )


def _login_allowed(client_ip: str) -> tuple[bool, int]:
    now = time.time()
    with _login_lock:
        entry = _login_attempts.get(client_ip)
        if not entry or now - float(entry.get("window_start", now)) > 900:
            _login_attempts[client_ip] = {"window_start": now, "failures": 0, "locked_until": 0.0}
            return True, 0
        locked_until = float(entry.get("locked_until", 0.0))
        return (False, max(1, int(locked_until - now))) if locked_until > now else (True, 0)


def _record_login_failure(client_ip: str) -> None:
    now = time.time()
    with _login_lock:
        entry = _login_attempts.setdefault(
            client_ip, {"window_start": now, "failures": 0, "locked_until": 0.0}
        )
        if now - float(entry.get("window_start", now)) > 900:
            entry.update({"window_start": now, "failures": 0, "locked_until": 0.0})
        entry["failures"] = int(entry.get("failures", 0)) + 1
        if int(entry["failures"]) >= 5:
            entry["locked_until"] = now + 900


def configure_cloud_volume_commit(callback: Callable[[], None] | None) -> None:
    """Attach the durable-volume commit callback when running in Modal."""
    app.state.cloud_volume_commit = callback


def _commit_cloud_volume() -> None:
    callback = getattr(app.state, "cloud_volume_commit", None)
    if callback is not None:
        with _volume_commit_lock:
            callback()


def _job_result_path(job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(status_code=404, detail="ID de job invalid.")
    root = (DATA_ROOT / ".job-results").resolve()
    path = (root / (job_id + ".json")).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="ID de job invalid.") from exc
    return path


def _persist_job_result(collection: dict[str, dict], job_id: str) -> None:
    job = collection.get(job_id)
    if not job or job.get("status") not in {"completed", "failed"}:
        return
    path = _job_result_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    _commit_cloud_volume()


def _get_job_result(collection: dict[str, dict], job_id: str) -> dict | None:
    job = collection.get(job_id)
    if job is not None:
        return job
    path = _job_result_path(job_id)
    if not path.is_file():
        return None
    try:
        recovered = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(recovered, dict) or recovered.get("job_id") != job_id:
        return None
    if recovered.get("status") not in {"completed", "failed"}:
        return None
    output = recovered.get("path")
    if recovered.get("status") == "completed" and output:
        try:
            resolved = Path(output).resolve()
            resolved.relative_to(DATA_ROOT.resolve())
        except (OSError, ValueError):
            return None
        if not resolved.is_file():
            return None
    collection[job_id] = recovered
    return recovered


@app.middleware("http")
async def enforce_online_session_and_persist(request: Request, call_next):
    path = request.url.path
    if (
        _online_login_required()
        and path.startswith("/api/")
        and path not in ONLINE_AUTH_EXEMPT_PATHS
        and not _valid_online_session(request)
    ):
        return JSONResponse(
            status_code=401,
            content={"detail": "Autentifică-te pentru a folosi MIDI-MP4 Online.", "login_required": True},
            headers={"Cache-Control": "no-store"},
        )
    response = await call_next(request)
    if path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    if (
        path.startswith("/api/")
        and "/chunks/" not in path
        and request.method in {"POST", "PUT", "PATCH", "DELETE"}
        and not path.startswith("/api/auth/")
    ):
        try:
            await run_in_threadpool(_commit_cloud_volume)
        except Exception as exc:
            print(f"[midi-mp4] Cloud volume commit failed: {exc}", flush=True)
    return response


class OnlineLoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=512)




class MixerSettingsRequest(BaseModel):
    values: dict[str, int] = Field(default_factory=dict, max_length=16)


@app.get("/api/scores/{score_id}/mixer-settings/{kind}")
def get_mixer_settings(score_id: str, kind: str) -> dict:
    if kind not in {"base", "video", "audio"}:
        raise HTTPException(status_code=404, detail="Profil de mixer necunoscut.")
    record = get_score(score_id)
    settings_path = record.directory / ".mixer-settings.json"
    if not settings_path.is_file():
        return {"configured": False, "values": {}}
    try:
        stored = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=500, detail="Nu am putut citi setările mixerului din cloud.")
    if not isinstance(stored, dict):
        raise HTTPException(status_code=500, detail="Setările mixerului sunt invalide.")
    return {
        "configured": isinstance(stored.get(kind), dict),
        "values": _validate_voice_volumes(stored.get(kind, {}), set(record.score.part_names)),
    }


@app.put("/api/scores/{score_id}/mixer-settings/{kind}")
def update_mixer_settings(score_id: str, kind: str, payload: MixerSettingsRequest) -> dict:
    if kind not in {"base", "video", "audio"}:
        raise HTTPException(status_code=404, detail="Profil de mixer necunoscut.")
    record = get_score(score_id)
    values = _validate_voice_volumes(payload.values, set(record.score.part_names))
    settings_path = record.directory / ".mixer-settings.json"
    # All mixer kinds share one JSON file. Serialize the read/modify/write cycle
    # so simultaneous base/video/audio saves cannot erase each other's profiles.
    with _mixer_settings_lock:
        stored: dict[str, Any] = {}
        if settings_path.is_file():
            try:
                loaded = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    stored = loaded
            except (OSError, json.JSONDecodeError):
                stored = {}
        stored[kind] = values
        temporary_path = settings_path.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary_path.replace(settings_path)
    return {"configured": True, "values": values}


class ConcertSettingsRequest(BaseModel):
    setlist: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    active_setlist_id: str | None = Field(default=None, max_length=100)
    auto_advance: bool = False


@app.get("/api/user-settings/concert")
def get_concert_settings() -> dict:
    settings_path = DATA_ROOT / ".concert-settings.json"
    if not settings_path.is_file():
        return {
            "configured": False,
            "setlist": [],
            "active_setlist_id": None,
            "auto_advance": False,
        }
    try:
        stored = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=500, detail="Nu am putut citi setările repertoriului din cloud.")
    if not isinstance(stored, dict):
        raise HTTPException(status_code=500, detail="Setările repertoriului sunt invalide.")
    return {
        "configured": True,
        "setlist": stored.get("setlist", []),
        "active_setlist_id": stored.get("active_setlist_id"),
        "auto_advance": bool(stored.get("auto_advance", False)),
    }


@app.put("/api/user-settings/concert")
def update_concert_settings(payload: ConcertSettingsRequest) -> dict:
    sanitized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in payload.setlist:
        if not isinstance(item, dict):
            raise HTTPException(status_code=422, detail="Fiecare element din repertoriu trebuie să fie un obiect.")
        item_id = item.get("id")
        score_id = item.get("scoreId")
        title = item.get("title")
        if not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 100:
            raise HTTPException(status_code=422, detail="Un element din repertoriu are un ID invalid.")
        if item_id in seen_ids:
            raise HTTPException(status_code=422, detail="Repertoriul conține ID-uri duplicate.")
        seen_ids.add(item_id)
        if not isinstance(score_id, str) or not re.fullmatch(r"[a-f0-9]{32}", score_id):
            raise HTTPException(status_code=422, detail="Un element din repertoriu referă o partitură invalidă.")
        if not isinstance(title, str) or not title.strip() or len(title) > 240:
            raise HTTPException(status_code=422, detail="Un element din repertoriu are un titlu invalid.")
        tempo_value = item.get("tempo", 100)
        if isinstance(tempo_value, bool) or not isinstance(tempo_value, (int, float)) or not 30 <= float(tempo_value) <= 240:
            raise HTTPException(status_code=422, detail="Tempo-ul unei piese din repertoriu trebuie să fie între 30 și 240 BPM.")
        source_name = item.get("sourceName", "")
        if not isinstance(source_name, str) or len(source_name) > 240:
            raise HTTPException(status_code=422, detail="Numele sursei din repertoriu este invalid.")
        sanitized.append({
            "id": item_id,
            "scoreId": score_id,
            "title": title.strip(),
            "sourceName": source_name,
            "tempo": float(tempo_value),
        })

    active_id = payload.active_setlist_id
    if active_id not in seen_ids:
        active_id = sanitized[0]["id"] if sanitized else None
    document = {
        "setlist": sanitized,
        "active_setlist_id": active_id,
        "auto_advance": bool(payload.auto_advance),
    }
    encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Setlist-ul depășește limita de 1 MB.")

    settings_path = DATA_ROOT / ".concert-settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = settings_path.with_suffix(".tmp")
    temporary_path.write_text(encoded, encoding="utf-8")
    temporary_path.replace(settings_path)
    return {"configured": True, **document}


@app.get("/api/auth/session")
def online_auth_session(request: Request) -> dict:
    required = _online_login_required()
    password, secret = _online_auth_secrets()
    return {
        "authenticated": _valid_online_session(request),
        "login_required": required,
        "configured": (not required) or bool(password and secret),
    }


@app.post("/api/auth/login")
def online_auth_login(payload: OnlineLoginRequest, request: Request):
    if not _online_login_required():
        return {"authenticated": True, "login_required": False}
    expected, secret = _online_auth_secrets()
    if not expected or not secret:
        raise HTTPException(status_code=503, detail="Autentificarea cloud nu este configurată complet.")
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = _login_allowed(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Prea multe încercări de autentificare. Încearcă din nou peste 15 minute.",
            headers={"Retry-After": str(retry_after)},
        )
    if not hmac.compare_digest(payload.password, expected):
        _record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="Parola nu este corectă.")
    with _login_lock:
        _login_attempts.pop(client_ip, None)
    response = JSONResponse({"authenticated": True, "login_required": True})
    response.set_cookie(
        ONLINE_SESSION_COOKIE,
        _make_online_session_token(),
        max_age=ONLINE_SESSION_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/auth/logout")
def online_auth_logout():
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(
        ONLINE_SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict"
    )
    response.headers["Cache-Control"] = "no-store"
    return response

def _save_score_record(score_id: str, record: ScoreRecord) -> None:
    """Persist only local relative paths and score metadata so setlists survive restarts."""
    folder = record.directory.resolve()
    try:
        musicxml_relative = Path(record.score.musicxml_path).resolve().relative_to(folder).as_posix()
    except ValueError as exc:
        raise ValueError("Calea MusicXML trebuie să rămână în directorul local al partiturii.") from exc
    source = next((p for p in folder.glob("source.*") if p.is_file()), None)
    source_relative = source.relative_to(folder).as_posix() if source else None
    payload = {
        "score_id": score_id,
        "title": record.score.title,
        "source_name": record.original_name,
        "musicxml_path": musicxml_relative,
        "source_path": source_relative,
    }
    path = folder / "score-record.json"
    temporary = folder / ("score-record-" + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def get_score(score_id: str) -> ScoreRecord:
    record = scores.get(score_id)
    if record:
        return record
    # Score IDs are generated as 32-character UUID hex strings. Validate before
    # using the ID as a path component to prevent traversal outside DATA_ROOT.
    if not re.fullmatch(r"[a-f0-9]{32}", score_id):
        raise HTTPException(status_code=404, detail="ID de partitură invalid.")
    folder = (DATA_ROOT / score_id).resolve()
    try:
        folder.relative_to(DATA_ROOT.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Partitură inexistentă.") from exc
    metadata_path = folder / "score-record.json"
    if not metadata_path.is_file():
        raise HTTPException(status_code=404, detail="Partitura nu mai este disponibilă în biblioteca cloud. Încarc-o din nou.")
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        relative = metadata.get("musicxml_path")
        if not isinstance(relative, str):
            raise ValueError("Lipsește calea MusicXML din metadate.")
        musicxml_path = (folder / relative).resolve()
        musicxml_path.relative_to(folder)
        if not musicxml_path.is_file():
            raise ValueError("Fișierul MusicXML salvat nu mai există.")
        score = parse_score(musicxml_path, folder)
        # The saved MusicXML is already normalized; keep using it instead of
        # creating another "-display" copy every time the score is restored.
        score.musicxml_path = str(musicxml_path)
        score.title = str(metadata.get("title") or score.title)
        original_name = str(metadata.get("source_name") or musicxml_path.name)
        record = ScoreRecord(score, folder, original_name)
        scores[score_id] = record
        return record
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(
            status_code=410,
            detail="Nu am putut restaura partitura salvată. Reimportă originalul. " + str(exc),
        ) from exc


def _validate_voice_volumes(value: object, available_voices: set[str]) -> dict[str, int]:
    """Validate the optional conductor mix before launching a render."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="Mixerul trebuie să fie un obiect cu volum pentru fiecare voce.")
    result: dict[str, int] = {}
    for voice_name, level in value.items():
        if not isinstance(voice_name, str) or voice_name not in available_voices:
            raise HTTPException(status_code=422, detail="Voce necunoscută în mixer: " + str(voice_name))
        if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100:
            raise HTTPException(
                status_code=422,
                detail=f"Volumul pentru {voice_name} trebuie să fie un număr întreg între 0 și 100.",
            )
        result[voice_name] = level
    return result

def _storage_disclosure() -> dict[str, str]:
    """Describe where the app processes and stores exports in this deployment."""
    if os.environ.get("MIDI_MP4_DEPLOYMENT_MODE", "").strip().casefold() == "online":
        return {
            "mode": "cloud",
            "privacy": (
                "Uploaded to and processed/stored in the private cloud workspace configured "
                "for this MIDI-MP4 deployment. Files are kept on its persistent volume; "
                "the workspace operator controls access and deletion."
            ),
            "generated_label": "Generat și stocat în spațiul cloud privat al instanței MIDI-MP4.",
        }
    return {
        "mode": "instance",
        "privacy": (
            "Generated on the MIDI-MP4 instance running the app; MIDI-MP4 does not send "
            "source scores or vocal WAVs to a third-party cloud service."
        ),
        "generated_label": "Generat pe instanța care rulează MIDI-MP4.",
    }


def _build_rehearsal_pack(record: ScoreRecord, reference_bpm: float, resolution: str,
                          include_videos: bool, volume_by_voice: dict[str, int]) -> Path:
    """Build an offline ZIP with per-voice audio, MIDI, score, annotations and QA report."""
    if not 30 <= float(reference_bpm) <= 240:
        raise ValueError("Tempo-ul trebuie să fie între 30 și 240 BPM.")
    if resolution not in {"1080p", "4k"}:
        raise ValueError("Rezoluție invalidă.")
    score = record.score
    voices = list(score.voice_order or score.part_names.keys())
    if not voices or set(voices) - set(score.part_names):
        raise ValueError("Maparea vocilor din partitură este inconsistentă.")
    score_path = Path(score.musicxml_path)
    if not score_path.is_file():
        raise ValueError("MusicXML-ul normalizat nu mai există. Reimportă partitura.")
    exports_dir = record.directory / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    safe_title = "".join(ch for ch in score.title if ch.isalnum() or ch in " -_").strip()[:60] or "partitura"
    package_path = exports_dir / f"{safe_title}-rehearsal-pack.zip"
    build_dir = record.directory / ("pack-work-" + uuid.uuid4().hex)
    build_dir.mkdir(parents=False, exist_ok=False)
    storage_notice = _storage_disclosure()
    manifest = {
        "title": score.title, "source_name": record.original_name,
        "reference_bpm": float(reference_bpm), "voices": voices,
        "include_videos": include_videos, "files": [],
        "storage_mode": storage_notice["mode"],
        "privacy": storage_notice["privacy"],
    }
    try:
        analysis = analyze_score(score)
        stem_inventory = list_vocal_stems(record.directory / "vocal-stems", voices)
        imported_vocal_stems = [
            item["voice"] for item in stem_inventory.get("voices", [])
            if item.get("uploaded")
        ]
        manifest["imported_vocal_stems"] = imported_vocal_stems
        annotations_path = record.directory / "annotations.json"
        corrections_path = record.directory / "manual-corrections.json"
        try:
            annotations = json.loads(annotations_path.read_text(encoding="utf-8")) if annotations_path.is_file() else []
            if not isinstance(annotations, list): annotations = []
        except (OSError, json.JSONDecodeError):
            annotations = []
        try:
            corrections = json.loads(corrections_path.read_text(encoding="utf-8")) if corrections_path.is_file() else []
            if not isinstance(corrections, list): corrections = []
        except (OSError, json.JSONDecodeError):
            corrections = []
        analysis["manual_corrections"] = corrections
        analysis["omr_report_stale"] = bool(corrections)
        with zipfile.ZipFile(package_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.write(score_path, "score.musicxml")
            manifest["files"].append("score.musicxml")
            for voice in ["all", *voices]:
                key = "SATB" if voice == "all" else "".join(ch for ch in voice if ch.isalnum() or ch in "-_") or "part"
                midi_name = f"midi/{key}.mid"
                archive.writestr(midi_name, make_midi_bytes(score, reference_bpm, voice))
                manifest["files"].append(midi_name)
                selected = voices if voice == "all" else [voice]
                wav_name = f"audio/{key}.wav"
                vocal_audio = mix_vocal_audio(
                    score, record.directory / "vocal-stems", selected, reference_bpm,
                    focus_voice=(voice if voice != "all" else None),
                    volume_by_voice=volume_by_voice,
                    normalize_duration=True,
                )
                if vocal_audio is None:
                    render_kwargs = {"volume_by_voice": volume_by_voice} if volume_by_voice else {}
                    vocal_audio = render_preview_wav(score, reference_bpm, selected, **render_kwargs)
                archive.writestr(wav_name, vocal_audio)
                manifest["files"].append(wav_name)
            for voice in voices:
                slug = "".join(ch for ch in voice.lower().replace(" ", "-") if ch.isalnum() or ch in "-_") or "part"
                key = "".join(ch for ch in voice if ch.isalnum() or ch in "-_") or "part"
                title_text = html.escape(score.title)
                voice_text = html.escape(voice)
                voice_annotations = [
                    annotation for annotation in annotations
                    if annotation.get("voice", "all") in {"all", voice}
                ]
                status_labels = {"needs_work": "De lucrat", "practiced": "Repetată", "ready": "Pregătită"}
                annotation_rows = "".join(
                    "<li><b>M. " + html.escape(str(annotation.get("measure", "—"))) + "</b> · "
                    + html.escape(str(annotation.get("category", "general"))) + " · "
                    + html.escape(status_labels.get(str(annotation.get("status", "needs_work")), "De lucrat"))
                    + "<p>" + html.escape(str(annotation.get("text", ""))) + "</p></li>"
                    for annotation in sorted(voice_annotations, key=lambda item: (str(item.get("measure", "")), str(item.get("category", ""))))
                )
                annotation_html = (
                    "<ul>" + annotation_rows + "</ul>"
                    if annotation_rows else "<p>Nu există încă adnotări pentru această voce.</p>"
                )
                page = f"""<!doctype html>
<html lang="ro"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title_text} — {voice_text}</title>
<style>body{{font:16px system-ui;max-width:760px;margin:36px auto;padding:0 16px;background:#11141a;color:#f2f4f7}}a{{color:#88e0b0}}audio{{width:100%}}.card{{padding:18px;border:1px solid #363b47;border-radius:12px;margin:16px 0}}small{{color:#adb4c2}}</style>
<h1>{title_text}</h1><p>Material de repetiție · <strong>{voice_text}</strong></p>
<section class="card"><h2>Ascultă vocea</h2><audio controls preload="metadata" src="../audio/{key}.wav"></audio>
<p><a href="../audio/{key}.wav">Descarcă audio WAV</a></p></section>
<section class="card"><h2>Partitură și fișiere</h2><p><a href="../score.musicxml">Deschide partitura MusicXML</a></p>
<p><a href="../midi/{key}.mid">Descarcă MIDI {voice_text}</a></p>
<small>Tempo: {float(reference_bpm):.0f} BPM. Deschide indexul offline după dezarhivare.</small></section>
<section class="card"><h2>Puncte de lucru</h2>{annotation_html}</section></html>"""
                page_name = f"choir/{slug}.html"
                archive.writestr(page_name, page)
                manifest["files"].append(page_name)
            archive.writestr("analysis/preflight.json", json.dumps(analysis, ensure_ascii=False, indent=2))
            archive.writestr("notes/annotations.json", json.dumps(annotations, ensure_ascii=False, indent=2))
            archive.writestr("notes/manual-corrections.json", json.dumps(corrections, ensure_ascii=False, indent=2))
            manifest["files"].extend(["analysis/preflight.json", "notes/annotations.json", "notes/manual-corrections.json"])
            omr_report_dir = record.directory / "omr-work" / "omr-analysis"
            if corrections:
                archive.writestr(
                    "analysis/omr-report-status.txt",
                    "Raportul OMR original este anterior corecturilor manuale; nu este inclus ca analiză actuală. "
                    "Reexecută OMR-SATB dacă ai nevoie de un raport armonic actualizat. Consultă notes/manual-corrections.json."
                )
                manifest["files"].append("analysis/omr-report-status.txt")
            else:
                for name in ("analiza.json", "analiza.html", "analiza.txt"):
                    report_path = omr_report_dir / name
                    if report_path.is_file():
                        archive.write(report_path, "analysis/omr-" + name)
                        manifest["files"].append("analysis/omr-" + name)
            if include_videos:
                for voice in ["all", *voices]:
                    key = "SATB" if voice == "all" else "".join(ch.lower() for ch in voice if ch.isalnum() or ch in "-_") or "part"
                    video_path = build_dir / f"{key}.mp4"
                    render_score_video(
                        score, score_path, video_path, reference_bpm=reference_bpm,
                        resolution=resolution, voice=voice, audio_mode="accompaniment",
                        volume_by_voice=volume_by_voice,
                        vocal_stems_dir=record.directory / "vocal-stems",
                    )
                    archive.write(video_path, f"video/{key}.mp4")
                    manifest["files"].append(f"video/{key}.mp4")
            guide = [
                f"PAKET DE REPETIȚIE: {score.title}",
                f"Tempo de referință: {reference_bpm:g} BPM", "",
                "Conținut: MusicXML, MIDI și WAV SATB/pe voci, pagini HTML offline pentru cântăreți,",
                "raport preflight și adnotări. MP4-urile sunt incluse numai dacă au fost cerute.",
                "Stem-uri vocale WAV importate: " + (", ".join(imported_vocal_stems) or "niciunul") + ".",
                "Vocile cu stem importat folosesc înregistrarea WAV; partidele fără stem folosesc sintetizatorul local.",
                "Verifică analysis/preflight.json; alertele sunt orientative și nu modifică partitura.",
                storage_notice["generated_label"],
            ]
            archive.writestr("README.txt", "\n".join(guide))
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        return package_path
    except Exception:
        package_path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


def _build_voice_video_pack(
    record: ScoreRecord,
    archive_path: Path,
    reference_bpm: float,
    resolution: str,
    video_format: str,
    volume_by_voice: dict[str, int],
    progress: Callable[[float, str], None] | None = None,
) -> Path:
    """Render one isolated-voice score video per detected part and bundle them."""
    if not 30 <= float(reference_bpm) <= 240:
        raise ValueError("Tempo-ul trebuie să fie între 30 și 240 BPM.")
    if resolution not in {"1080p", "4k"}:
        raise ValueError("Rezoluție video invalidă.")
    if video_format not in {"mp4", "mov"}:
        raise ValueError("Format video invalid.")

    score = record.score
    voices = [
        voice for voice in (score.voice_order or list(score.part_names))
        if voice in score.part_names
    ]
    if not voices:
        raise ValueError("Partitura nu conține voci care pot fi exportate.")
    score_path = Path(score.musicxml_path)
    if not score_path.is_file() or score_path.stat().st_size == 0:
        raise ValueError("MusicXML-ul normalizat nu mai există. Reimportă partitura.")

    stems_dir = record.directory / "vocal-stems"
    stem_inventory = list_vocal_stems(stems_dir, voices)
    stem_by_voice = {
        item["voice"]: item for item in stem_inventory.get("voices", [])
    }
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = archive_path.parent / (".voice-videos-" + uuid.uuid4().hex)
    work_dir.mkdir(parents=False, exist_ok=False)

    storage_notice = _storage_disclosure()
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "title": score.title,
        "source_name": record.original_name,
        "reference_bpm": float(reference_bpm),
        "resolution": resolution,
        "format": video_format,
        "videos": [],
        "audio_source_legend": {
            "imported_singing_wav": "Voce cântată importată din OpenUtau/DiffSinger sau alt renderer vocal.",
            "instrumental_synth_fallback": "Nu există un WAV cântat valid pentru această voce; audio-ul folosește synth-ul instrumental local.",
        },
        "storage_mode": storage_notice["mode"],
        "privacy": storage_notice["privacy"],
    }

    try:
        with zipfile.ZipFile(
            archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as archive:
            for index, voice in enumerate(voices, start=1):
                key = f"{index:02d}-{voice_slug(voice)}"
                output_path = work_dir / f"{key}.{video_format}"
                stem = stem_by_voice.get(voice, {})
                audio_source = (
                    "imported_singing_wav"
                    if stem.get("usable")
                    else "instrumental_synth_fallback"
                )

                def update_voice_progress(value: float, message: str) -> None:
                    if progress:
                        overall = ((index - 1) + max(0.0, min(1.0, float(value)))) / len(voices)
                        progress(overall, f"{voice}: {message}")

                if progress:
                    progress((index - 1) / len(voices), f"Pregătesc video pentru {voice}.")
                result = render_score_video(
                    score,
                    score_path,
                    output_path,
                    reference_bpm=reference_bpm,
                    resolution=resolution,
                    voice=voice,
                    audio_mode="isolated",
                    progress=update_voice_progress if progress else None,
                    volume_by_voice=volume_by_voice,
                    vocal_stems_dir=stems_dir,
                )
                member_name = f"video/{key}.{video_format}"
                archive.write(output_path, member_name)
                manifest["videos"].append({
                    "voice": voice,
                    "file": member_name,
                    "audio_source": audio_source,
                    "audio_source_filename": stem.get("filename") if audio_source == "imported_singing_wav" else None,
                    "duration_seconds": result.get("duration_seconds"),
                    "bytes": result.get("bytes"),
                    "renderer": result.get("renderer"),
                })
                if progress:
                    progress(index / len(voices), f"Video pentru {voice} gata.")

            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
            archive.writestr(
                "README.txt",
                "\n".join([
                    f"VIDEO-URI SEPARATE PE VOCI — {score.title}",
                    f"Tempo: {float(reference_bpm):g} BPM",
                    f"Rezoluție: {resolution}",
                    "",
                    "Fiecare clip arată partitura unei singure voci și redă numai acea voce.",
                    "Dacă există un WAV cântat importat și valid, acesta este folosit.",
                    "Dacă nu există un WAV cântat pentru voce, audio-ul este synth instrumental, nu voce umană.",
                    "Verifică manifest.json pentru sursa audio folosită de fiecare videoclip.",
                    storage_notice["generated_label"],
                ]),
            )
        return archive_path
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)



def _run_voice_video_pack_job(job_id: str, score_id: str, options: dict[str, Any]) -> None:
    job = voice_video_jobs.get(job_id)
    if not job:
        return
    job.update({
        "status": "running",
        "progress": 0.01,
        "message": "Pregătesc exportul separat pe voci.",
    })
    try:
        record = get_score(score_id)
        exports_dir = record.directory / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        safe_title = "".join(
            ch for ch in record.score.title if ch.isalnum() or ch in " -_"
        ).strip().replace(" ", "_")[:80] or "partitura"
        filename = f"{safe_title}-voice-videos-{job_id[:8]}.zip"
        output_path = exports_dir / filename

        def update_progress(value: float, message: str) -> None:
            job["progress"] = max(0.0, min(1.0, float(value)))
            job["message"] = message

        _build_voice_video_pack(
            record,
            output_path,
            options["reference_bpm"],
            options["resolution"],
            options["format"],
            options["volume_by_voice"],
            progress=update_progress,
        )
        job.update({
            "status": "completed",
            "progress": 1.0,
            "message": "Toate videoclipurile pe voci sunt gata.",
            "path": str(output_path),
            "filename": filename,
        })
    except (VideoExportError, ValueError) as exc:
        job.update({
            "status": "failed",
            "progress": 1.0,
            "message": str(exc),
            "error": str(exc),
        })
    except Exception as exc:
        message = "Generarea videoclipurilor pe voci a eșuat din cauza unei erori interne."
        job.update({
            "status": "failed",
            "progress": 1.0,
            "message": message,
            "error": str(exc)[:1000],
        })



    try:
        _persist_job_result(voice_video_jobs, job_id)
    except Exception as exc:
        print(f"[midi-mp4] Could not persist voice-video export job: {exc}", flush=True)

def _commit_generated_vocal_stems(
    record: ScoreRecord,
    rendered_audio: dict[str, bytes],
    reference_bpm: float,
    singer_by_voice: dict[str, str],
) -> dict[str, Any]:
    """Validate all rendered WAVs, then atomically replace the score's vocal stems."""
    if not rendered_audio:
        raise ValueError("Motorul vocal nu a produs nicio pistă WAV.")
    voices = list(record.score.voice_order or record.score.part_names.keys())
    unknown = sorted(set(rendered_audio) - set(voices))
    if unknown:
        raise ValueError("Motorul vocal a returnat voci care nu există în partitură: " + ", ".join(unknown))

    staging_root = Path(tempfile.mkdtemp(prefix=".openutau-api-stems-", dir=record.directory))
    stems_dir = record.directory / "vocal-stems"
    staged: dict[str, dict[str, Any]] = {}
    targets: list[dict[str, Any]] = []
    try:
        for voice, data in rendered_audio.items():
            if not isinstance(data, bytes) or len(data) > MAX_VOCAL_STEM_BYTES:
                raise ValueError(f"WAV-ul randat pentru {voice} depășește limita locală sau nu este binar.")
            staged_wav = staging_root / (voice_slug(voice) + ".wav")
            staged_wav.write_bytes(data)
            info = validate_vocal_wav(staged_wav)
            metadata_path = staging_root / (voice_slug(voice) + ".json")
            metadata_path.write_text(
                json.dumps({
                    "voice": voice,
                    "source_filename": "OpenUtau-Core-DiffSinger-" + voice_slug(voice) + ".wav",
                    "engine": "OpenUtau Core API / DiffSinger",
                    "singer_id": singer_by_voice.get(voice),
                    "reference_bpm": float(reference_bpm),
                    **info,
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            staged[voice] = {
                "wav": staged_wav,
                "metadata": metadata_path,
                "wav_target": vocal_stem_path(stems_dir, voice),
                "metadata_target": vocal_stem_metadata_path(stems_dir, voice),
            }

        stems_dir.mkdir(parents=True, exist_ok=True)
        backup_dir = staging_root / "backup"
        backup_dir.mkdir()
        for voice, item in staged.items():
            for kind, target in (("wav", item["wav_target"]), ("metadata", item["metadata_target"])):
                backup = backup_dir / (voice_slug(voice) + "." + kind)
                existed = target.is_file()
                if existed:
                    shutil.copy2(target, backup)
                targets.append({
                    "target": target,
                    "backup": backup,
                    "existed": existed,
                    "voice": voice,
                })

        try:
            for item in staged.values():
                os.replace(item["wav"], item["wav_target"])
                os.replace(item["metadata"], item["metadata_target"])
        except OSError as exc:
            for target_info in reversed(targets):
                try:
                    if target_info["existed"] and target_info["backup"].exists():
                        os.replace(target_info["backup"], target_info["target"])
                    elif not target_info["existed"]:
                        target_info["target"].unlink(missing_ok=True)
                except OSError:
                    pass
            raise ValueError("Nu am putut salva atomic toate vocile randate; modificările au fost anulate.") from exc

        return list_vocal_stems(stems_dir, voices)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def _run_romanian_vocal_job(job_id: str, score_id: str, options: dict[str, Any]) -> None:
    """Create one Romanian USTX, render each DiffSinger part via OpenUtau Core, and import the WAVs."""
    job = romanian_vocal_jobs.get(job_id)
    if not job:
        return
    job.update({
        "status": "running",
        "progress": 0.02,
        "message": "Verific OpenUtau Core și pregătesc proiectul vocal românesc.",
    })
    project_dir: Path | None = None
    try:
        record = get_score(score_id)
        client = OpenUtauAPIClient()
        api_status = client.status()
        if not api_status.get("available"):
            raise OpenUtauAPIError(api_status.get("message") or "OpenUtau Core API nu este pregătit pentru randare.")
        available_ids = {item["id"] for item in api_status.get("singers", [])}
        required_ids = {options["male_singer_id"], options["female_singer_id"]}
        missing_ids = sorted(required_ids - available_ids)
        if missing_ids:
            raise OpenUtauAPIError(
                "Voicebank-urile selectate nu sunt încărcate de OpenUtau Core API: " + ", ".join(missing_ids)
                + ". Verifică dacă serviciul folosește același folder de voicebank-uri ca MIDI-MP4."
            )

        projects_dir = record.directory / "vocal-projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        project_id = uuid.uuid4().hex
        project_dir = projects_dir / project_id
        project_dir.mkdir(parents=False, exist_ok=False)
        project_path = project_dir / f"{project_id}.ustx"
        report_path = project_dir / "alignment.json"

        job.update({
            "project_id": project_id,
            "download_url": f"/api/scores/{score_id}/vocal-projects/{project_id}.ustx",
            "report_url": f"/api/scores/{score_id}/vocal-projects/{project_id}.json",
            "progress": 0.08,
            "message": "Construiesc pistele USTX cu versuri și foneme aliniate.",
        })
        report = build_romanian_ustx(
            record.score,
            project_path,
            options["reference_bpm"],
            male_singer_id=options["male_singer_id"],
            female_singer_id=options["female_singer_id"],
        )
        public_report = {key: value for key, value in report.items() if key != "path"}
        public_report["reference_bpm"] = float(options["reference_bpm"])
        report_path.write_text(
            json.dumps(public_report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        voices = list(report.get("voices") or [])
        if not voices:
            raise ValueError("Proiectul USTX nu conține partide vocale randabile.")

        # Keep valid user-imported or previously generated stems. Re-render only
        # voices that are missing, stale after score edits, or at another tempo.
        existing_inventory = list_vocal_stems(
            record.directory / "vocal-stems",
            list(record.score.voice_order or record.score.part_names.keys()),
        )
        existing_by_voice = {
            item["voice"]: item for item in existing_inventory.get("voices", [])
        }
        target_bpm = float(options["reference_bpm"])
        voices_to_render = [
            (index, voice)
            for index, voice in enumerate(voices)
            if not (
                existing_by_voice.get(voice, {}).get("usable")
                and abs(float(existing_by_voice[voice].get("reference_bpm") or 0) - target_bpm) <= 0.01
            )
        ]
        singer_by_voice = {
            voice: (
                options["female_singer_id"]
                if voice in {"Soprano", "Alto"}
                else options["male_singer_id"]
            )
            for _index, voice in voices_to_render
        }
        rendered: dict[str, bytes] = {}
        total_to_render = max(1, len(voices_to_render))
        for order, (part_index, voice) in enumerate(voices_to_render):
            job["progress"] = 0.12 + 0.78 * (order / total_to_render)
            job["message"] = f"OpenUtau Core randează {voice} ({order + 1}/{len(voices_to_render)})."
            rendered[voice] = client.render_part(project_path, part_index, sample_rate=44100)
            job["progress"] = 0.12 + 0.78 * ((order + 1) / total_to_render)
            job["message"] = f"Vocea {voice} a fost randată; verific WAV-ul."

        if rendered:
            job["message"] = "Validez pistele noi WAV și le salvez local fără să înlocuiesc stem-urile deja bune."
            _commit_generated_vocal_stems(
                record,
                rendered,
                options["reference_bpm"],
                singer_by_voice,
            )
        stem_status = list_vocal_stems(
            record.directory / "vocal-stems",
            list(record.score.voice_order or record.score.part_names.keys()),
        )
        if not stem_status.get("all_usable"):
            raise ValueError(
                "Randarea s-a terminat, dar unele voci încă nu au un WAV utilizabil. "
                "Verifică partitura și mesajele motorului vocal."
            )
        alignment = public_report.get("lyric_alignment") or {}
        job.update({
            "status": "completed",
            "progress": 1.0,
            "message": (
                "Gata: toate vocile au WAV-uri valide la tempo-ul ales. "
                + (f"OpenUtau Core a randat {len(rendered)} voci noi." if rendered
                   else "Stem-urile existente au fost păstrate.")
            ),
            "rendered_voices": list(rendered),
            "preserved_voices": [voice for voice in voices if voice not in rendered],
            "stems": stem_status,
            "alignment_summary": {
                "syllables": int(alignment.get("syllable_count", 0)),
                "melismas": int(alignment.get("melisma_count", 0)),
                "pauses": int(alignment.get("pause_count", 0)),
                "notes": len(alignment.get("events", [])),
            },
        })
    except (OpenUtauAPIError, ValueError, OSError) as exc:
        job.update({
            "status": "failed",
            "progress": 1.0,
            "message": str(exc),
            "error": str(exc)[:1000],
        })
        if project_dir and (project_dir / f"{job.get('project_id', '')}.ustx").is_file():
            job["message"] += " Proiectul USTX a fost păstrat pentru randare manuală."
    except Exception as exc:
        message = "Randarea vocală automată a eșuat din cauza unei erori interne."
        job.update({
            "status": "failed",
            "progress": 1.0,
            "message": message,
            "error": str(exc)[:1000],
        })
        if project_dir and (project_dir / f"{job.get('project_id', '')}.ustx").is_file():
            job["message"] += " Proiectul USTX a fost păstrat pentru randare manuală."




    try:
        _persist_job_result(romanian_vocal_jobs, job_id)
    except Exception as exc:
        print(f"[midi-mp4] Could not persist DiffSinger job: {exc}", flush=True)

@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")

@app.get("/vendor/osmd.js", include_in_schema=False)
def osmd_vendor() -> FileResponse:
    candidates = [
        ROOT / "node_modules" / "opensheetmusicdisplay" / "build" / "opensheetmusicdisplay.min.js",
        ROOT / "node_modules" / "opensheetmusicdisplay" / "build" / "opensheetmusicdisplay.js",
    ]
    found = next((p for p in candidates if p.exists()), None)
    if not found:
        raise HTTPException(status_code=503, detail="Lipsește pachetul local OSMD. Rulează npm install în folderul proiectului și reîncarcă pagina.")
    return FileResponse(found, media_type="text/javascript")


@app.get("/api/voicebanks")
def list_cloud_voicebanks() -> dict:
    status = openutau_api_status()
    return {
        "available": bool(status.get("available")),
        "reachable": bool(status.get("reachable")),
        "singers": status.get("singers", []),
        "message": status.get("message", "Motorul DiffSinger cloud nu este disponibil."),
    }


class VoicebankUploadStartRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=180)
    size_bytes: int = Field(gt=0, le=MAX_VOICEBANK_ARCHIVE_BYTES)


def _voicebank_upload_session(upload_id: str) -> Path:
    try:
        normalized = uuid.UUID(upload_id).hex
    except (ValueError, AttributeError) as exc:
        raise HTTPException(status_code=404, detail="ID de upload invalid.") from exc
    if normalized != upload_id.casefold():
        raise HTTPException(status_code=404, detail="ID de upload invalid.")
    root = (VOICEBANK_UPLOAD_ROOT / normalized).resolve()
    try:
        root.relative_to(VOICEBANK_UPLOAD_ROOT.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Sesiune de upload invalidă.") from exc
    return root


@app.post("/api/voicebanks/upload/start", status_code=201)
def start_cloud_voicebank_upload(payload: VoicebankUploadStartRequest) -> dict:
    if Path(payload.filename).suffix.casefold() != ".zip":
        raise HTTPException(status_code=415, detail="Voicebank-ul trebuie încărcat ca arhivă .zip.")
    if not callable(getattr(app.state, "openutau_restart", None)):
        raise HTTPException(status_code=503, detail="Serviciul de voicebank cloud nu este configurat.")
    VOICEBANK_UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
    stale_before = time.time() - 24 * 60 * 60
    for folder in VOICEBANK_UPLOAD_ROOT.iterdir():
        try:
            if folder.is_dir() and folder.stat().st_mtime < stale_before:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue
    upload_id = uuid.uuid4().hex
    session_root = _voicebank_upload_session(upload_id)
    session_root.mkdir(parents=True, exist_ok=False)
    chunk_count = (payload.size_bytes + VOICEBANK_CHUNK_BYTES - 1) // VOICEBANK_CHUNK_BYTES
    (session_root / "manifest.json").write_text(json.dumps({
        "filename": Path(payload.filename).name,
        "size_bytes": int(payload.size_bytes),
        "chunk_size": VOICEBANK_CHUNK_BYTES,
        "chunk_count": chunk_count,
        "created_at": int(time.time()),
    }, ensure_ascii=False), encoding="utf-8")
    return {"upload_id": upload_id, "chunk_size": VOICEBANK_CHUNK_BYTES, "chunk_count": chunk_count}


@app.put("/api/voicebanks/upload/{upload_id}/chunks/{chunk_index}")
async def upload_cloud_voicebank_chunk(upload_id: str, chunk_index: int, request: Request) -> dict:
    session_root = _voicebank_upload_session(upload_id)
    manifest_path = session_root / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Sesiunea de upload nu există sau a expirat.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=410, detail="Sesiunea de upload este coruptă.") from exc
    count = int(manifest["chunk_count"])
    if chunk_index < 0 or chunk_index >= count:
        raise HTTPException(status_code=416, detail="Indice de fragment în afara intervalului.")
    expected = min(
        int(manifest["chunk_size"]),
        int(manifest["size_bytes"]) - chunk_index * int(manifest["chunk_size"]),
    )
    temporary = session_root / f".chunk-{chunk_index:06d}.tmp"
    destination = session_root / f"chunk-{chunk_index:06d}.bin"
    actual = 0
    try:
        with temporary.open("wb") as output:
            async for data in request.stream():
                if not data:
                    continue
                actual += len(data)
                if actual > expected:
                    raise HTTPException(status_code=413, detail="Fragmentul depășește dimensiunea așteptată.")
                output.write(data)
        if actual != expected:
            raise HTTPException(status_code=422, detail="Fragment incomplet. Reîncarcă acest fragment.")
        temporary.replace(destination)
        return {"uploaded": True, "chunk_index": chunk_index, "bytes": actual}
    finally:
        temporary.unlink(missing_ok=True)


async def _install_cloud_voicebank_archive(archive_path: Path, staging_root: Path) -> dict:
    restart = getattr(app.state, "openutau_restart", None)
    if not callable(restart):
        raise HTTPException(status_code=503, detail="Serviciul de voicebank cloud nu este configurat.")
    xdg_root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))).expanduser()
    singers_root = xdg_root / "OpenUtau" / "Singers"
    extract_root = staging_root / "extracted"
    extract_root.mkdir(parents=True, exist_ok=False)
    seen_paths: set[str] = set()
    total_unpacked = 0
    actual_unpacked_total = 0
    try:
        archive = zipfile.ZipFile(archive_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise HTTPException(status_code=422, detail="Fișierul nu este un ZIP valid.") from exc
    with archive:
        members = archive.infolist()
        if len(members) > MAX_VOICEBANK_FILES:
            raise HTTPException(status_code=413, detail="Arhiva conține prea multe fișiere.")
        for member in members:
            relative = PurePosixPath(member.filename.replace("\\", "/"))
            if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
                raise HTTPException(status_code=422, detail="Arhiva conține o cale de fișier nesigură.")
            if any(":" in part for part in relative.parts):
                raise HTTPException(status_code=422, detail="Arhiva conține o cale de fișier invalidă.")
            normalized = relative.as_posix().casefold()
            if normalized in seen_paths:
                raise HTTPException(status_code=422, detail="Arhiva conține căi duplicate.")
            seen_paths.add(normalized)
            mode = (member.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise HTTPException(status_code=422, detail="Arhiva nu poate conține linkuri simbolice.")
            if member.is_dir():
                (extract_root / Path(*relative.parts)).mkdir(parents=True, exist_ok=True)
                continue
            total_unpacked += max(0, int(member.file_size))
            if member.file_size > 1024**3 or total_unpacked > MAX_VOICEBANK_UNPACKED_BYTES:
                raise HTTPException(status_code=413, detail="Fișierele extrase depășesc limita de 4 GB.")
            target = extract_root.joinpath(*relative.parts)
            target.resolve().relative_to(extract_root.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            actual_size = 0
            with archive.open(member, "r") as source, target.open("wb") as destination:
                while True:
                    data = source.read(1024 * 1024)
                    if not data:
                        break
                    actual_size += len(data)
                    actual_unpacked_total += len(data)
                    if actual_size > 1024**3 or actual_unpacked_total > MAX_VOICEBANK_UNPACKED_BYTES:
                        raise HTTPException(status_code=413, detail="Fișierele extrase depășesc limita de 4 GB.")
                    destination.write(data)
            if actual_size != member.file_size:
                raise HTTPException(status_code=422, detail="Arhiva ZIP este incompletă sau coruptă.")

    bank_dirs = set()
    for pattern in ("character.txt", "character.yaml"):
        for character_file in extract_root.rglob(pattern):
            bank_dir = character_file.parent
            if (bank_dir / "dsconfig.yaml").is_file() and (bank_dir / "dsdur" / "dsconfig.yaml").is_file():
                bank_dirs.add(bank_dir)
    if not bank_dirs:
        raise HTTPException(
            status_code=422,
            detail="Nu am găsit un voicebank DiffSinger valid: sunt necesare character.txt/.yaml, dsconfig.yaml și dsdur/dsconfig.yaml.",
        )
    singers_root.mkdir(parents=True, exist_ok=True)
    installed_root = singers_root / ("midi-mp4-" + uuid.uuid4().hex[:12])
    os.replace(extract_root, installed_root)
    await run_in_threadpool(restart)
    status = await run_in_threadpool(openutau_api_status)
    return {
        "installed": True,
        "voicebank_count": len(bank_dirs),
        "singers": status.get("singers", []),
        "available": bool(status.get("available")),
        "message": (
            f"Au fost instalate {len(bank_dirs)} voicebank-uri DiffSinger în cloud."
            if status.get("available")
            else "Arhiva a fost instalată, dar motorul nu a confirmat încă voicebank-urile. Verifică logurile serviciului cloud."
        ),
    }


@app.post("/api/voicebanks/upload/{upload_id}/complete", status_code=201)
async def complete_cloud_voicebank_upload(upload_id: str) -> dict:
    session_root = _voicebank_upload_session(upload_id)
    manifest_path = session_root / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Sesiunea de upload nu există sau a expirat.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=410, detail="Sesiunea de upload este coruptă.") from exc
    archive_path = session_root / "complete.zip"
    expected_size = int(manifest["size_bytes"])
    try:
        total = 0
        with archive_path.open("wb") as output:
            for index in range(int(manifest["chunk_count"])):
                source_path = session_root / f"chunk-{index:06d}.bin"
                if not source_path.is_file():
                    raise HTTPException(status_code=409, detail=f"Lipsește fragmentul {index + 1}.")
                with source_path.open("rb") as source:
                    while True:
                        data = source.read(1024 * 1024)
                        if not data:
                            break
                        total += len(data)
                        if total > expected_size:
                            raise HTTPException(status_code=422, detail="Fragmentele depășesc dimensiunea declarată.")
                        output.write(data)
        if total != expected_size:
            raise HTTPException(status_code=422, detail="Dimensiunea arhivei reconstruite nu corespunde uploadului.")
        return await _install_cloud_voicebank_archive(archive_path, session_root)
    finally:
        shutil.rmtree(session_root, ignore_errors=True)


@app.post("/api/voicebanks/upload", status_code=201)
async def upload_cloud_voicebank(file: UploadFile = File(...)) -> dict:
    """Compatibility endpoint for smaller direct ZIP uploads."""
    filename = Path(file.filename or "voicebank.zip").name
    if Path(filename).suffix.casefold() != ".zip":
        await file.close()
        raise HTTPException(status_code=415, detail="Voicebank-ul trebuie încărcat ca arhivă .zip.")
    staging_root = Path(tempfile.mkdtemp(prefix=".voicebank-upload-", dir=DATA_ROOT))
    archive_path = staging_root / "upload.zip"
    try:
        total = 0
        with archive_path.open("wb") as output:
            while True:
                data = await file.read(1024 * 1024)
                if not data:
                    break
                total += len(data)
                if total > MAX_VOICEBANK_ARCHIVE_BYTES:
                    raise HTTPException(status_code=413, detail="Arhiva depășește limita de 2 GB.")
                output.write(data)
        if total == 0:
            raise HTTPException(status_code=422, detail="Arhiva încărcată este goală.")
        return await _install_cloud_voicebank_archive(archive_path, staging_root)
    except HTTPException:
        raise
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        raise HTTPException(status_code=422, detail="Nu am putut instala arhiva voicebank: " + str(exc)[:400]) from exc
    finally:
        await file.close()
        shutil.rmtree(staging_root, ignore_errors=True)


@app.get("/api/health")
def health() -> dict:
    dependencies = video_dependencies()
    return {
        "status": "ok",
        "mode": "online" if os.environ.get("MIDI_MP4_DEPLOYMENT_MODE") == "online" else "local-only",
        "login_required": _online_login_required(),
        "musescore_cli": find_musescore() is not None,
        "omr": omr_status(ROOT),
        "scan_import_available": bool(omr_status(ROOT).get("available")),
        "piano_backend": piano_backend_info(),
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "osmd_installed": any((ROOT / "node_modules" / "opensheetmusicdisplay" / "build" / f).exists()
                              for f in ("opensheetmusicdisplay.min.js", "opensheetmusicdisplay.js")),
        "video_dependencies": dependencies,
        "video_export_available": all(dependencies.values()),
        "video_export": "available" if all(dependencies.values()) else "missing-local-dependencies",
        "vocal_synthesis": vocal_engine_status(),
        "romanian_singing": romanian_singing_status(),
        "openutau": openutau_status(),
        "openutau_api": openutau_api_status(),
    }


@app.post("/api/settings/soundfont")
async def upload_soundfont(file: UploadFile = File(...)) -> dict:
    """Save a sampled instrument file to this machine; no external service is involved."""
    original_name = Path(file.filename or "piano.sf2").name
    suffix = Path(original_name).suffix.lower()
    if suffix not in {".sf2", ".sf3"}:
        raise HTTPException(status_code=415, detail="Alege un SoundFont .sf2 sau .sf3.")
    settings_dir = DATA_ROOT / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    temp_path = settings_dir / ("upload-" + uuid.uuid4().hex + suffix)
    size = 0
    try:
        with temp_path.open("wb") as destination:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_SOUNDFONT_BYTES:
                    raise HTTPException(status_code=413, detail="SoundFont-ul depășește limita de 512 MB.")
                destination.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Fișierul SoundFont este gol.")
        final_path = settings_dir / ("active-piano" + suffix)
        temp_path.replace(final_path)
        # Keep only the currently selected, uploaded SoundFont. Never delete any
        # SoundFont supplied by the user through MIDI_MP4_SOUNDFONT outside this folder.
        for old_path in settings_dir.glob("active-piano.sf?"):
            if old_path != final_path:
                old_path.unlink(missing_ok=True)
        set_runtime_soundfont(str(final_path))
        status = piano_backend_info()
        return {"saved": True, "filename": original_name, "bytes": size, "piano": status}
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Nu am putut salva SoundFont-ul local: " + str(exc)) from exc
    finally:
        await file.close()
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


@app.delete("/api/settings/soundfont")
def clear_uploaded_soundfont() -> dict:
    settings_dir = DATA_ROOT / "settings"
    removed = False
    for path in settings_dir.glob("active-piano.sf?"):
        try:
            path.unlink(missing_ok=True)
            removed = True
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Nu am putut elimina SoundFont-ul selectat: " + str(exc)) from exc
    set_runtime_soundfont(None)
    return {"removed": removed, "piano": piano_backend_info() }


class VideoExportRequest(BaseModel):
    reference_bpm: float = Field(default=100, ge=30, le=240)
    resolution: Literal["1080p", "4k"] = "1080p"
    voice: str = "all"
    audio_mode: Literal["isolated", "accompaniment"] = "isolated"
    offset_ms: int = Field(default=0, ge=-5000, le=5000)
    format: Literal["mp4", "mov"] = "mp4"
    accept_reflowed_engraving: bool = False
    volume_by_voice: dict[str, int] = Field(default_factory=dict)


def _run_video_job(job_id: str, score_id: str, options: dict) -> None:
    job = video_jobs.get(job_id)
    if not job:
        return
    job["status"] = "running"
    job["progress"] = 0.01
    job["message"] = "Pornesc exportul video în cloud."
    work_dir: Path | None = None
    try:
        record = get_score(score_id)
        exports_dir = record.directory / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        safe_title = "".join(ch for ch in record.score.title if ch.isalnum() or ch in "-_ ").strip()[:60] or "score"
        voice_slug = "satb" if options["voice"] == "all" else "".join(
            ch for ch in options["voice"].lower() if ch.isalnum() or ch in "-_"
        )
        filename = f"{safe_title}-{voice_slug}-{job_id[:8]}.{options['format']}"
        # Frames and the temporary WAV live in a job-unique directory. Two valid
        # concurrent exports must never delete or overwrite one another's files.
        work_dir = exports_dir / (".work-" + job_id)
        work_dir.mkdir(parents=False, exist_ok=False)
        output_path = work_dir / filename
        final_path = exports_dir / filename

        def update_progress(progress: float, message: str) -> None:
            job["progress"] = max(0.0, min(1.0, float(progress)))
            job["message"] = message

        result = render_score_video(
            record.score,
            Path(record.score.musicxml_path),
            output_path,
            reference_bpm=options["reference_bpm"],
            resolution=options["resolution"],
            voice=options["voice"],
            audio_mode=options["audio_mode"],
            offset_ms=options["offset_ms"],
            progress=update_progress,
            volume_by_voice=options.get("volume_by_voice"),
            vocal_stems_dir=record.directory / "vocal-stems",
        )
        output_path.replace(final_path)
        job.update({
            "status": "completed", "progress": 1.0, "message": "Export video gata.",
            "path": str(final_path), "filename": final_path.name,
            "bytes": result["bytes"], "duration_seconds": result["duration_seconds"],
            "frames": result["frames"], "resolution": result["resolution"],
            "format": result["format"], "renderer": result["renderer"],
        })
    except (VideoExportError, ValueError) as exc:
        job.update({"status": "failed", "progress": 1.0, "message": str(exc), "error": str(exc)})
    except Exception as exc:
        job.update({
            "status": "failed", "progress": 1.0,
            "message": "Exportul video a eșuat din cauza unei erori interne.",
            "error": str(exc)[:1000],
        })
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)



    try:
        _persist_job_result(video_jobs, job_id)
    except Exception as exc:
        print(f"[midi-mp4] Could not persist video export job: {exc}", flush=True)

@app.post("/api/scores/{score_id}/video-jobs", status_code=202)
def start_video_job(score_id: str, request: VideoExportRequest, background_tasks: BackgroundTasks) -> dict:
    record = get_score(score_id)
    if not request.accept_reflowed_engraving:
        raise HTTPException(
            status_code=422,
            detail="Exportul folosește gravură Verovio, care poate modifica aspectul față de MuseScore. "
                   "Confirmă explicit în interfață că accepți o versiune rearanjată."
        )
    if request.voice != "all" and request.voice not in record.score.part_names:
        raise HTTPException(status_code=422, detail="Voce necunoscută: " + request.voice)
    validated_volumes = _validate_voice_volumes(
        request.volume_by_voice, set(record.score.part_names)
    )
    active_jobs = sum(
        1 for collection in (video_jobs, voice_video_jobs, romanian_vocal_jobs)
        for job in collection.values()
        if job.get("status") in {"queued", "running"}
    )
    if active_jobs >= 2:
        raise HTTPException(status_code=429, detail="Sunt deja două exporturi video în lucru. Așteaptă să se termine unul.")
    job_id = uuid.uuid4().hex
    options = request.model_dump()
    options["volume_by_voice"] = validated_volumes
    if options["voice"] == "all":
        options["audio_mode"] = "accompaniment"
    video_jobs[job_id] = {
        "job_id": job_id, "score_id": score_id, "status": "queued",
        "progress": 0.0, "message": "În coada de export.", "filename": None,
    }
    background_tasks.add_task(_run_video_job, job_id, score_id, options)
    return {"job_id": job_id, "status": "queued", "status_url": f"/api/video-jobs/{job_id}"}


@app.get("/api/video-jobs/{job_id}")
def video_job_status(job_id: str) -> dict:
    job = _get_job_result(video_jobs, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job video inexistent în sesiunea curentă.")
    result = {key: value for key, value in job.items() if key not in {"path", "error"}}
    if job.get("status") == "completed":
        result["download_url"] = f"/api/video-jobs/{job_id}/download"
    if job.get("status") == "failed":
        result["error"] = job.get("error", job.get("message", "Export eșuat."))
    return result


@app.get("/api/video-jobs/{job_id}/download")
def download_video_job(job_id: str) -> FileResponse:
    job = _get_job_result(video_jobs, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job video inexistent în sesiunea curentă.")
    if job.get("status") != "completed" or not job.get("path"):
        raise HTTPException(status_code=409, detail="Exportul video nu este gata.")
    path = Path(job["path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="Fișierul video temporar nu mai există.")
    return FileResponse(path, filename=job.get("filename", path.name),
                        media_type="video/mp4" if path.suffix.lower() == ".mp4" else "video/quicktime")

@app.post("/api/scores")
async def upload_score(file: UploadFile = File(...)) -> dict:
    original_name = Path(file.filename or "score.musicxml").name
    ext = Path(original_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Format nesuportat. Folosește MSCZ, MusicXML, MXL, MIDI (.mid/.midi) sau PDF/imagine dacă OMR-SATB este configurat local.")
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Fișierul încărcat este gol.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Fișierul depășește limita de 50 MB.")
    score_id = uuid.uuid4().hex
    folder = DATA_ROOT / score_id
    folder.mkdir(parents=True, exist_ok=False)
    source_path = folder / ("source" + ext)
    source_path.write_bytes(data)
    try:
        score_source = source_path
        if ext in OMR_EXTENSIONS:
            omr_capability = omr_status(ROOT)
            if not omr_capability.get("available"):
                raise HTTPException(
                    status_code=503,
                    detail=omr_capability.get("message", "OMR-SATB nu este configurat pentru import de scanuri."),
                )
            omr_result = await run_in_threadpool(
                run_omr_to_musicxml, source_path, folder / "omr-work", ROOT, 100.0
            )
            score_source = Path(omr_result["musicxml_path"])
            (folder / "omr-import.json").write_text(
                json.dumps({
                    "original_name": original_name,
                    "pages": omr_result["pages"],
                    "analysis_json": omr_result.get("analysis_json"),
                    "omr_directory": omr_result.get("omr_directory"),
                }, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        score = await run_in_threadpool(parse_score, score_source, folder)
        if ext in OMR_EXTENSIONS or score.title.strip().lower() in {"source", "score"}:
            score.title = Path(original_name).stem
    except HTTPException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    except ValueError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(status_code=422, detail="Partitura nu a putut fi procesată: " + str(exc)) from exc
    record = ScoreRecord(score, folder, original_name)
    scores[score_id] = record
    try:
        _save_score_record(score_id, record)
    except OSError:
        # Processing should remain usable even on a read-only storage location;
        # the UI can still use this session, though the saved setlist won't restore it.
        pass
    return {"score_id": score_id, "source_name": original_name,
            "score_url": f"/api/scores/{score_id}/musicxml", **score.public_dict()}

@app.get("/api/library/scores")
def list_saved_scores() -> dict:
    """List score records persisted under the local data directory without loading every score."""
    root = DATA_ROOT.expanduser().resolve()
    if not root.is_dir():
        return {"count": 0, "scores": []}

    items: list[dict[str, Any]] = []
    try:
        candidates = list(root.iterdir())
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Nu pot citi biblioteca locală: " + str(exc)) from exc

    for candidate in candidates:
        # Do not follow symlinked score folders, even when they point back into the data root.
        if candidate.is_symlink() or not candidate.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", candidate.name):
            continue
        try:
            folder = candidate.resolve()
            folder.relative_to(root)
            metadata_path = folder / "score-record.json"
            if not metadata_path.is_file():
                continue
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):
                continue

            relative = metadata.get("musicxml_path")
            restorable = False
            if isinstance(relative, str) and relative:
                try:
                    musicxml = (folder / relative).resolve()
                    musicxml.relative_to(folder)
                    restorable = musicxml.is_file() and musicxml.stat().st_size > 0
                except (OSError, ValueError):
                    restorable = False

            modified = datetime.fromtimestamp(metadata_path.stat().st_mtime, timezone.utc).isoformat()
            items.append({
                "score_id": candidate.name,
                "title": str(metadata.get("title") or "Partitură fără titlu"),
                "source_name": str(metadata.get("source_name") or ""),
                "updated_at": modified,
                "restorable": restorable,
            })
        except (OSError, json.JSONDecodeError, ValueError):
            # Preserve visibility of a damaged record so the user can remove it.
            try:
                modified = datetime.fromtimestamp((candidate / "score-record.json").stat().st_mtime, timezone.utc).isoformat()
            except OSError:
                modified = None
            items.append({
                "score_id": candidate.name,
                "title": "Partitură inaccesibilă",
                "source_name": "",
                "updated_at": modified,
                "restorable": False,
            })

    items.sort(key=lambda item: (str(item.get("updated_at") or ""), str(item["title"]).casefold()), reverse=True)
    return {"count": len(items), "scores": items}


@app.delete("/api/library/scores/{score_id}")
def delete_saved_library_score(score_id: str) -> dict:
    """Remove a saved local score, including a damaged record that cannot be parsed."""
    if not re.fullmatch(r"[a-f0-9]{32}", score_id):
        raise HTTPException(status_code=404, detail="ID de partitură invalid.")
    root = DATA_ROOT.expanduser().resolve()
    candidate = root / score_id
    if candidate.is_symlink():
        raise HTTPException(status_code=404, detail="Partitură inexistentă.")
    folder = candidate.resolve()
    try:
        folder.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Partitură inexistentă.") from exc
    metadata_path = folder / "score-record.json"
    if not folder.is_dir() or not metadata_path.is_file():
        raise HTTPException(status_code=404, detail="Partitura nu există în biblioteca locală.")
    if any(
        job.get("score_id") == score_id and job.get("status") in {"queued", "running"}
        for collection in (video_jobs, voice_video_jobs, romanian_vocal_jobs)
        for job in collection.values()
    ):
        raise HTTPException(status_code=409, detail="Partitura are o randare audio/video în curs. Așteaptă să se termine.")
    scores.pop(score_id, None)
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Nu am putut șterge fișierele locale: " + str(exc)) from exc
    return {"deleted": True, "score_id": score_id}


@app.get("/api/scores/{score_id}")
def score_info(score_id: str) -> dict:
    record = get_score(score_id)
    return {
        "score_id": score_id,
        "source_name": record.original_name,
        "score_url": f"/api/scores/{score_id}/musicxml",
        **record.score.public_dict(),
    }

class NoteCorrectionRequest(BaseModel):
    pitch: int = Field(ge=0, le=127)


@app.put("/api/scores/{score_id}/notes/{note_index}")
def correct_score_note(score_id: str, note_index: int, request: NoteCorrectionRequest) -> dict:
    """Apply a manual pitch correction to a note and persist the updated MusicXML."""
    record = get_score(score_id)
    _ensure_score_idle(score_id)
    if note_index < 0 or note_index >= len(record.score.notes):
        raise HTTPException(status_code=404, detail="Indicele notei nu există în partitura curentă.")
    target_event = record.score.notes[note_index]
    if target_event.is_rest or target_event.pitch is None:
        raise HTTPException(status_code=422, detail="Poți corecta doar o notă cu înălțime definită, nu o pauză.")
    old_pitch = int(target_event.pitch)
    new_pitch = int(request.pitch)
    if old_pitch == new_pitch:
        return {"saved": False, "unchanged": True, "score_id": score_id, **record.score.public_dict()}

    xml_path = Path(record.score.musicxml_path)
    if not xml_path.is_file():
        raise HTTPException(status_code=410, detail="MusicXML-ul editabil nu mai există. Reimportă partitura.")
    voice_order = list(record.score.voice_order or record.score.part_names.keys())
    try:
        part_index = voice_order.index(target_event.voice)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Nu pot mapa vocea notei la portativul original.") from exc

    candidate_path = record.directory / ("manual-correction-" + uuid.uuid4().hex + ".musicxml")
    history_temp: Path | None = None
    invalidated_stems: list[str] = []
    try:
        parsed = m21converter.parse(str(xml_path), forceSource=True)
        if part_index >= len(parsed.parts):
            raise ValueError("Partitura importată are mai puține portative decât maparea vocilor.")
        part = parsed.parts[part_index]
        candidates = list(part.flatten().notesAndRests)
        changed = False
        for obj in candidates:
            try:
                start_q = max(0.0, float(obj.offset))
                duration_q = max(0.0, float(obj.duration.quarterLength))
                measure = getattr(obj, "measureNumber", None)
            except Exception:
                continue
            if abs(start_q - float(target_event.start_q)) > 1e-4:
                continue
            if abs(duration_q - float(target_event.duration_q)) > 1e-4:
                continue
            if target_event.measure is not None and str(measure) != str(target_event.measure):
                continue
            if isinstance(obj, m21note.Note):
                try:
                    current_pitch = int(obj.pitch.midi)
                except Exception:
                    continue
                if current_pitch != old_pitch:
                    continue
                obj.pitch = m21pitch.Pitch(midi=new_pitch)
                changed = True
                break
            if isinstance(obj, m21chord.Chord):
                pitches = list(obj.pitches)
                matching = next((i for i, pitch_obj in enumerate(pitches)
                                 if int(pitch_obj.midi) == old_pitch), None)
                if matching is None:
                    continue
                pitches[matching] = m21pitch.Pitch(midi=new_pitch)
                obj.pitches = pitches
                changed = True
                break
        if not changed:
            raise ValueError(
                "Nota nu a putut fi găsită fără ambiguitate în MusicXML. "
                "Reimportă fișierul sau corectează partitura în MuseScore."
            )
        parsed.write("musicxml", fp=str(candidate_path))
        # Re-parse before touching the active file. A bad export must not corrupt
        # the current score or its already-generated rehearsal assets.
        corrected_score = parse_score(candidate_path, record.directory)
        corrected_score.musicxml_path = str(xml_path)
        corrected_score.title = record.score.title
        history_path = record.directory / "manual-corrections.json"
        try:
            history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.is_file() else []
            if not isinstance(history, list):
                history = []
        except (OSError, json.JSONDecodeError):
            history = []
        correction = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "voice": target_event.voice,
            "measure": str(target_event.measure) if target_event.measure is not None else None,
            "start_q": round(float(target_event.start_q), 4),
            "duration_q": round(float(target_event.duration_q), 4),
            "old_pitch": old_pitch,
            "old_note": f"{m21pitch.Pitch(midi=old_pitch).nameWithOctave}",
            "new_pitch": new_pitch,
            "new_note": f"{m21pitch.Pitch(midi=new_pitch).nameWithOctave}",
        }
        if len(history) >= 1000:
            history = history[-999:]
        history.append(correction)
        history_temp = record.directory / ("manual-corrections-" + uuid.uuid4().hex + ".tmp")
        history_temp.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

        # A manually corrected pitch means any previously rendered voice WAV for
        # that part no longer matches the score. Mark it stale atomically and
        # fall back to the local synth until a fresh WAV is imported.
        if mark_vocal_stem_stale(record.directory / "vocal-stems", target_event.voice, correction):
            invalidated_stems.append(target_event.voice)

        candidate_path.replace(xml_path)
        history_temp.replace(history_path)
        history_temp = None
        record.score = corrected_score
        try:
            _save_score_record(score_id, record)
        except OSError:
            # The active session is corrected; the MusicXML itself is saved locally.
            pass
    except HTTPException:
        raise
    except (ValueError, OSError, m21converter.ConverterException) as exc:
        raise HTTPException(status_code=422, detail="Nu am putut salva corectura: " + str(exc)[:500]) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Corectarea notei a eșuat: " + str(exc)[:500]) from exc
    finally:
        candidate_path.unlink(missing_ok=True)
        if history_temp is not None:
            history_temp.unlink(missing_ok=True)

    # A pitch edit invalidates the import-time OMR report. The current-score
    # preflight remains authoritative until the OMR is run again.
    return {
        "saved": True,
        "correction": correction,
        "score_id": score_id,
        "invalidated_vocal_stems": invalidated_stems,
        **record.score.public_dict(),
    }


@app.get("/api/scores/{score_id}/analysis")
def score_analysis(score_id: str) -> dict:
    """Run non-destructive score preflight checks and merge optional OMR confidence findings."""
    record = get_score(score_id)
    analysis = analyze_score(record.score)
    corrections_path = record.directory / "manual-corrections.json"
    try:
        corrections = json.loads(corrections_path.read_text(encoding="utf-8")) if corrections_path.is_file() else []
        if not isinstance(corrections, list):
            corrections = []
    except (OSError, json.JSONDecodeError):
        corrections = []
    analysis["manual_corrections"] = corrections[-100:]
    omr_json = record.directory / "omr-work" / "omr-analysis" / "analiza.json"
    analysis["omr_report_stale"] = bool(corrections and omr_json.is_file())
    if omr_json.is_file() and not corrections:
        try:
            raw = json.loads(omr_json.read_text(encoding="utf-8"))
            analysis["omr_music_intelligence"] = {
                "key": raw.get("key"),
                "keys": raw.get("keys", []),
                "meters": raw.get("meters", []),
                "measures": raw.get("measures"),
                "voices": raw.get("voices", []),
                "chord_functions": raw.get("chord_functions", []),
                "cadences": raw.get("cadences", []),
                "form": raw.get("form", []),
                "structure": raw.get("structure", {}),
                "texture": raw.get("texture", {}),
                "notes_total": raw.get("notes_total", 0),
            }
            for item in raw.get("doubtful", [])[:500]:
                level = str(item.get("level", "")).lower()
                measure = item.get("m")
                analysis["issues"].append({
                    "severity": "warning" if level == "rosu" else "info",
                    "code": "omr-low-confidence",
                    "message": "OMR-SATB marchează nota " + str(item.get("note", "?")) +
                        " ca " + ("nesigură" if level == "rosu" else "de verificat") +
                        " la timpul " + str(item.get("beat", "?")) + ".",
                    "recommendation": "Compară nota cu fotografia/scanul original înainte de distribuirea materialelor.",
                    "voice": item.get("voice"),
                    "measure": str(measure) if measure is not None else None,
                    "start_q": None,
                })
            for item in raw.get("suspicions", [])[:500]:
                measure = item.get("m")
                analysis["issues"].append({
                    "severity": "warning" if float(item.get("weight", 0) or 0) >= 3 else "info",
                    "code": "omr-musical-suspicion",
                    "message": "Citire de verificat: " + str(item.get("note", "?")) + " — " + str(item.get("why", "")),
                    "recommendation": "Verifică această notă în scan și corectează OMR/MusicXML dacă este necesar.",
                    "voice": item.get("voice"),
                    "measure": str(measure) if measure is not None else None,
                    "start_q": None,
                })
            for level in ("error", "warning", "info"):
                analysis["summary"][level] = sum(1 for issue in analysis["issues"] if issue["severity"] == level)
            analysis["omr_source"] = True
            analysis["disclaimer"] += " Sunt incluse și suspiciunile Music Intelligence din OMR-SATB."
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            analysis["omr_source"] = False
    return analysis


@app.post("/api/scores/{score_id}/intonation-check")
async def check_voice_intonation(
    score_id: str,
    file: UploadFile = File(...),
    voice: str = Query(...),
    reference_bpm: float = Query(100.0, ge=30, le=240),
    offset_ms: int = Query(0, ge=-10000, le=10000),
    tolerance_cents: float = Query(40.0, ge=10, le=100),
) -> dict:
    """Compare a single isolated singer's PCM WAV recording to one score part."""
    record = get_score(score_id)
    if voice not in record.score.part_names:
        raise HTTPException(status_code=422, detail="Vocea selectată nu există în partitură.")
    filename = Path(file.filename or "").name
    if Path(filename).suffix.lower() != ".wav":
        await file.close()
        raise HTTPException(status_code=415, detail="Folosește o înregistrare WAV PCM necomprimată.")
    try:
        audio_bytes = await file.read(MAX_RECORDING_BYTES + 1)
    finally:
        await file.close()
    if len(audio_bytes) > MAX_RECORDING_BYTES:
        raise HTTPException(status_code=413, detail="Înregistrarea depășește limita de 32 MB.")
    try:
        return await run_in_threadpool(
            analyze_voice_recording, audio_bytes, record.score, voice,
            reference_bpm, offset_ms, tolerance_cents,
        )
    except IntonationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/scores/{score_id}/omr-report")
def get_omr_report(score_id: str) -> FileResponse:
    record = get_score(score_id)
    corrections_path = record.directory / "manual-corrections.json"
    if corrections_path.is_file():
        try:
            corrections = json.loads(corrections_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            corrections = []
        if isinstance(corrections, list) and corrections:
            raise HTTPException(
                status_code=409,
                detail="Raportul OMR este dinaintea corecturilor manuale. Rulează din nou analiza OMR pentru un raport actualizat.",
            )
    report = record.directory / "omr-work" / "omr-analysis" / "analiza.html"
    if not report.is_file():
        raise HTTPException(status_code=404, detail="Raportul Music Intelligence nu există pentru această partitură.")
    return FileResponse(report, media_type="text/html; charset=utf-8", filename="analiza-omr.html")


@app.get("/api/scores/{score_id}/annotations")
def get_score_annotations(score_id: str) -> dict:
    record = get_score(score_id)
    path = record.directory / "annotations.json"
    if not path.is_file():
        return {"annotations": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return {"annotations": payload if isinstance(payload, list) else []}
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Nu am putut citi adnotările locale.") from exc


@app.put("/api/scores/{score_id}/annotations")
def save_score_annotations(score_id: str, payload: list[dict[str, Any]] = Body(...)) -> dict:
    record = get_score(score_id)
    try:
        annotations = validate_annotations(payload, record.score)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    path = record.directory / "annotations.json"
    temporary = record.directory / ("annotations-" + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(annotations, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Nu am putut salva adnotările pe acest dispozitiv.") from exc
    return {"saved": True, "count": len(annotations), "annotations": annotations}


class RehearsalPackRequest(BaseModel):
    reference_bpm: float = Field(default=100, ge=30, le=240)
    resolution: Literal["1080p", "4k"] = "1080p"
    include_videos: bool = False
    volume_by_voice: dict[str, int] = Field(default_factory=dict)


@app.post("/api/scores/{score_id}/rehearsal-pack")
async def create_rehearsal_pack(score_id: str, request: RehearsalPackRequest) -> FileResponse:
    record = get_score(score_id)
    volumes = _validate_voice_volumes(request.volume_by_voice, set(record.score.part_names))
    try:
        output = await run_in_threadpool(
            _build_rehearsal_pack, record, request.reference_bpm,
            request.resolution, request.include_videos, volumes,
        )
    except (ValueError, VideoExportError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="Pachetul de repetiție nu a putut fi generat: " + str(exc)[:500],
        ) from exc
    return FileResponse(output, media_type="application/zip", filename=output.name)



class VoiceVideoPackRequest(BaseModel):
    reference_bpm: float = Field(default=100, ge=30, le=240)
    resolution: Literal["1080p", "4k"] = "1080p"
    format: Literal["mp4", "mov"] = "mp4"
    accept_reflowed_engraving: bool = False
    volume_by_voice: dict[str, int] = Field(default_factory=dict)


@app.post("/api/scores/{score_id}/voice-video-pack", status_code=202)
def create_voice_video_pack(
    score_id: str,
    request: VoiceVideoPackRequest,
    background_tasks: BackgroundTasks,
) -> dict:
    record = get_score(score_id)
    if not request.accept_reflowed_engraving:
        raise HTTPException(
            status_code=422,
            detail="Confirmă explicit rearanjarea gravurii partiturii înainte de exportul video.",
        )
    volumes = _validate_voice_volumes(
        request.volume_by_voice, set(record.score.part_names)
    )
    active_jobs = sum(
        1 for collection in (video_jobs, voice_video_jobs, romanian_vocal_jobs)
        for job in collection.values()
        if job.get("status") in {"queued", "running"}
    )
    if active_jobs >= 2:
        raise HTTPException(
            status_code=429,
            detail="Sunt deja două randări video în lucru. Așteaptă să se termine una.",
        )
    job_id = uuid.uuid4().hex
    options = request.model_dump()
    options["volume_by_voice"] = volumes
    voice_video_jobs[job_id] = {
        "job_id": job_id,
        "score_id": score_id,
        "status": "queued",
        "progress": 0.0,
        "message": "În coada de randare.",
        "filename": None,
    }
    background_tasks.add_task(_run_voice_video_pack_job, job_id, score_id, options)
    return {
        "job_id": job_id,
        "status": "queued",
        "status_url": f"/api/voice-video-jobs/{job_id}",
    }


@app.get("/api/voice-video-jobs/{job_id}")
def voice_video_job_status(job_id: str) -> dict:
    job = _get_job_result(voice_video_jobs, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Jobul video pe voci nu există în sesiunea curentă.")
    result = {
        key: value for key, value in job.items()
        if key not in {"path", "error"}
    }
    if job.get("status") == "completed":
        result["download_url"] = f"/api/voice-video-jobs/{job_id}/download"
    if job.get("status") == "failed":
        result["error"] = job.get("error", job.get("message", "Exportul video pe voci a eșuat."))
    return result


@app.get("/api/voice-video-jobs/{job_id}/download")
def download_voice_video_job(job_id: str) -> FileResponse:
    job = _get_job_result(voice_video_jobs, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Jobul video pe voci nu există în sesiunea curentă.")
    if job.get("status") != "completed" or not job.get("path"):
        raise HTTPException(status_code=409, detail="Pachetul video pe voci nu este gata.")
    path = Path(job["path"])
    if not path.is_file():
        raise HTTPException(status_code=410, detail="Pachetul video nu mai există în biblioteca locală.")
    return FileResponse(
        path,
        filename=job.get("filename", path.name),
        media_type="application/zip",
    )

class AudioExportError(RuntimeError):
    """A user-correctable local audio-export error."""


def _encode_mp3(wav_data: bytes) -> bytes:
    """Encode generated WAV bytes to MP3 with the machine's local FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioExportError(
            "Exportul MP3 necesită FFmpeg instalat local. Pentru audio fără această "
            "dependință suplimentară, alege WAV."
        )

    with tempfile.TemporaryDirectory(prefix="midi-mp4-audio-") as temporary:
        directory = Path(temporary)
        wav_path = directory / "source.wav"
        mp3_path = directory / "export.mp3"
        try:
            wav_path.write_bytes(wav_data)
            result = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(wav_path), "-vn",
                    "-codec:a", "libmp3lame", "-b:a", "192k",
                    str(mp3_path),
                ],
                capture_output=True, text=True, check=False, timeout=1800,
            )
        except subprocess.TimeoutExpired as exc:
            raise AudioExportError("Codarea MP3 a depășit 30 de minute și a fost oprită.") from exc
        except OSError as exc:
            raise AudioExportError("Nu am putut porni FFmpeg pentru exportul MP3: " + str(exc)) from exc

        if result.returncode != 0 or not mp3_path.exists() or mp3_path.stat().st_size == 0:
            detail = (result.stderr or result.stdout or "FFmpeg nu a produs un fișier MP3.").strip()[-900:]
            raise AudioExportError("Exportul MP3 a eșuat: " + detail)
        try:
            return mp3_path.read_bytes()
        except OSError as exc:
            raise AudioExportError("Nu am putut citi MP3-ul generat: " + str(exc)) from exc


def _write_audio_pack_zip(
    score: ScoreData,
    archive_path: Path,
    reference_bpm: float,
    audio_format: str,
    safe_title: str,
    stems_dir: Path,
    volume_by_voice: dict[str, int] | None = None,
) -> None:
    """Render ZIP members off the event loop, one audio file at a time."""
    voices = [
        part for part in (score.voice_order or list(score.part_names))
        if part in score.part_names
    ]
    manifest = [
        "MIDI-MP4 — Pachet de repetiție",
        f"Partitură: {score.title}",
        f"Tempo de referință: {float(reference_bpm):g} BPM",
        f"Format audio: {audio_format.upper()}",
        "",
        "SATB-fullmix conține toate vocile simultan.",
        "Fiecare fișier cu numele unei voci conține numai acea voce.",
        "Stem-urile vocale WAV importate sunt folosite unde există; partidele lipsă sunt sintetizate local.",
    ]
    with zipfile.ZipFile(
        archive_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
    ) as archive:
        mix_wav = mix_vocal_audio(
            score, stems_dir, voices, reference_bpm,
            volume_by_voice=volume_by_voice, normalize_duration=True,
        )
        if mix_wav is None:
            render_kwargs = {"volume_by_voice": volume_by_voice} if volume_by_voice else {}
            mix_wav = render_preview_wav(score, reference_bpm, voices, 0, **render_kwargs)
        mix_data = mix_wav if audio_format == "wav" else _encode_mp3(mix_wav)
        archive.writestr(f"{safe_title}-SATB-fullmix.{audio_format}", mix_data)
        del mix_wav, mix_data

        for voice_name in voices:
            voice_wav = mix_vocal_audio(
                score, stems_dir, [voice_name], reference_bpm,
                volume_by_voice=volume_by_voice, normalize_duration=True,
            )
            if voice_wav is None:
                render_kwargs = {"volume_by_voice": volume_by_voice} if volume_by_voice else {}
                voice_wav = render_preview_wav(score, reference_bpm, [voice_name], 0, **render_kwargs)
            voice_data = voice_wav if audio_format == "wav" else _encode_mp3(voice_wav)
            voice_slug = "".join(
                ch for ch in voice_name.lower()
                if ch.isascii() and (ch.isalnum() or ch in "-_")
            ) or "part"
            archive.writestr(f"{safe_title}-{voice_slug}.{audio_format}", voice_data)
            manifest.append(f"{voice_name}: {safe_title}-{voice_slug}.{audio_format}")
            del voice_wav, voice_data

        archive.writestr("README.txt", "\n".join(manifest) + "\n")


def _write_openutau_project_zip(
    record: ScoreRecord,
    archive_path: Path,
    reference_bpm: float,
    male_singer_id: str,
    female_singer_id: str,
) -> None:
    """Package a Romanian, syllable-aligned DiffSinger USTX project and source assets."""
    xml_path = Path(record.score.musicxml_path)
    if not xml_path.is_file() or xml_path.stat().st_size == 0:
        raise ValueError("MusicXML-ul normalizat nu mai există. Reimportă partitura.")

    voices = [
        voice for voice in (record.score.voice_order or list(record.score.part_names))
        if voice in record.score.part_names
    ]
    safe_title = "".join(
        ch for ch in record.score.title if ch.isascii() and (ch.isalnum() or ch in " -_")
    ).strip().replace(" ", "_")[:80] or "score"

    # Preserve the pre-existing MIDI/MusicXML handoff for API clients that have
    # not selected singers yet. The browser's Romanian USTX path supplies both IDs.
    if not male_singer_id and not female_singer_id:
        legacy_readme = f"""# Proiect MIDI-MP4 pentru OpenUtau

Partitură: {record.score.title}
Tempo de referință: {float(reference_bpm):g} BPM

Această arhivă conține MusicXML și MIDI multitrack / per-voce pentru editare manuală în OpenUtau.

1. Deschide MusicXML sau MIDI în OpenUtau.
2. Alege manual un voicebank/singer compatibil pentru fiecare partidă.
3. Completează sau verifică versurile și fonemele, apoi exportă pistele WAV la {float(reference_bpm):g} BPM.
4. Importă WAV-urile în MIDI-MP4 pentru mixaj și export video.

Pentru generarea automată a unui proiect vocal românesc USTX, selectează în interfața MIDI-MP4 atât voicebank-ul feminin, cât și pe cel masculin. Această arhivă de compatibilitate nu conține USTX românesc deoarece nu au fost selectate voicebank-uri.
"""
        manifest = {
            "title": record.score.title,
            "reference_bpm": float(reference_bpm),
            "source_musicxml": f"{safe_title}.musicxml",
            "voices": voices,
            "midi_files": {voice: f"MIDI/{voice_slug(voice)}.mid" for voice in voices},
            "ustx_project": None,
            "notes": "Legacy MusicXML/MIDI handoff. Set both male_singer_id and female_singer_id to generate a Romanian USTX project.",
        }
        with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            archive.write(xml_path, f"{safe_title}.musicxml")
            archive.writestr("MIDI/SATB.mid", make_midi_bytes(record.score, reference_bpm, "all"))
            for voice in voices:
                archive.writestr(
                    f"MIDI/{voice_slug(voice)}.mid",
                    make_midi_bytes(record.score, reference_bpm, voice),
                )
            archive.writestr("README-OpenUtau.md", legacy_readme)
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        return

    if not male_singer_id or not female_singer_id:
        raise ValueError("Selectează atât voicebank-ul feminin, cât și voicebank-ul masculin pentru proiectul vocal românesc.")

    project_path = archive_path.parent / f"{safe_title}-Romanian-SATB.ustx"
    report = build_romanian_ustx(
        record.score,
        project_path,
        reference_bpm,
        male_singer_id=male_singer_id,
        female_singer_id=female_singer_id,
    )
    readme = f"""# Proiect coral românesc — MIDI-MP4 / OpenUtau / DiffSinger

Partitură: {record.score.title}
Tempo de referință: {float(reference_bpm):g} BPM

## Conținutul arhivei

- `{safe_title}-Romanian-SATB.ustx`: proiect OpenUtau cu toate vocile, versurile păstrate pe note și indicații fonetice românești.
- `{safe_title}.musicxml`: sursa MusicXML normalizată.
- `MIDI/SATB.mid`: toate partidele într-un fișier MIDI multitrack.
- `MIDI/<voce>.mid`: MIDI separat pentru fiecare partidă.
- `romanian-singing-report.json`: vocile selectate, notele mapate și aproximările fonetice detectate.

## Configurația vocală

Soprano și Alto folosesc voicebank-ul feminin selectat.
Tenor și Bass folosesc voicebank-ul masculin selectat.

- Voicebank feminin: {report["banks"].get("Soprano", report["banks"].get("Alto", "—"))}
- Mod feminin: {report["bank_modes"].get("Soprano", report["bank_modes"].get("Alto", "—"))}
- Voicebank masculin: {report["banks"].get("Tenor", report["banks"].get("Bass", "—"))}
- Mod masculin: {report["bank_modes"].get("Tenor", report["bank_modes"].get("Bass", "—"))}

## Alinierea versurilor cu notele

Fiecare eveniment din partitură este exportat cu poziția și durata sa muzicală exactă în tick-uri USTX (480 tick-uri pe pătrime). O silabă este pornită la atacul notei care poartă versul. Notele următoare fără text sunt marcate `+~` numai când continuă fără pauză, astfel încât DiffSinger să prelungească vocala prin melismă; o pauză sau un gol temporal rupe extensia. Raportul `romanian-singing-report.json` include pentru fiecare notă poziția, durata, silaba, fonemele și tipul evenimentului (`syllable`, `melisma`, `pause`).

O notă întreagă păstrează durata de patru pătrimi în proiectul vocal. Modelul de durată DiffSinger distribuie timpul între consoanele și vocalele fonemelor; vocala/diftongul poate fi susținut pe durata notei, în timp ce consoanele rămân atacuri articulate. Nu se lungește mecanic ultima literă scrisă.

## Randare locală

1. Instalează OpenUtau și asigură-te că voicebank-urile DiffSinger selectate și vocoderul compatibil sunt disponibile în instalarea ta locală.
2. Deschide fișierul `{safe_title}-Romanian-SATB.ustx` în OpenUtau.
3. Verifică fonemele afișate pentru fiecare voce, apoi randează fiecare track separat în WAV.
4. Importă WAV-urile în MIDI-MP4 din secțiunea „Voci realiste”. Exporturile MP3/WAV și MP4/MOV vor folosi aceste piste cântate.

MIDI-MP4 rulează local. Nici proiectul, nici fișierele WAV nu sunt trimise către un serviciu cloud de randare.

## Limitări importante

Conversia ortografică în foneme este deterministă și rulează local. Dacă voicebank-ul este detectat ca NeoDIVA Multi-Dict cu inventarul RO, proiectul folosește tokenuri românești native `ro/a`, `ro/ax`, `ro/ux`, `ro/sh`, `ro/ts`, `ro/ch`, `ro/dg`, `ro/ea`, `ro/eo` și `ro/oa`; nu face fallback la foneme englezești. Pentru alte voicebank-uri, sunt folosite mapări cross-language și raportul marchează aproximările. Ascultă și verifică toate cele patru piste înainte de exportul final.

MIDI-MP4 pregătește proiectul și gestionează ulterior mixajul și videoclipul. Randarea neurală WAV are loc în OpenUtau; aplicația nu include modelele acustice sau vocoderul NeoDIVA. Pentru cântare românească realistă, instalează voicebank-uri Multi-Dict care includ limba RO și vocoderul corespunzător.
"""
    manifest = {
        "title": record.score.title,
        "reference_bpm": float(reference_bpm),
        "source_musicxml": f"{safe_title}.musicxml",
        "ustx_project": f"{safe_title}-Romanian-SATB.ustx",
        "voices": voices,
        "male_singer_id": male_singer_id,
        "female_singer_id": female_singer_id,
        "midi_files": {voice: f"MIDI/{voice_slug(voice)}.mid" for voice in voices},
        "romanian_singing": {
            "banks": report["banks"],
            "bank_modes": report["bank_modes"],
            "approximations": report["approximations"],
            "note_count": report["note_count"],
            "lyric_note_count": report["lyric_note_count"],
            "lyric_alignment": report["lyric_alignment"],
        },
    }
    with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        archive.write(xml_path, f"{safe_title}.musicxml")
        archive.write(project_path, f"{safe_title}-Romanian-SATB.ustx")
        archive.writestr("MIDI/SATB.mid", make_midi_bytes(record.score, reference_bpm, "all"))
        for voice in voices:
            archive.writestr(
                f"MIDI/{voice_slug(voice)}.mid",
                make_midi_bytes(record.score, reference_bpm, voice),
            )
        archive.writestr("README-Romanian-Singing.md", readme)
        archive.writestr("romanian-singing-report.json", json.dumps(manifest["romanian_singing"], ensure_ascii=False, indent=2))
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    project_path.unlink(missing_ok=True)


@app.get("/api/scores/{score_id}/audio")
async def download_audio(
    score_id: str,
    audio_format: Literal["wav", "mp3"] = Query(default="wav", alias="format"),
    reference_bpm: float = Query(100.0, ge=30, le=240),
    voice: str = Query("all"),
    mode: Literal["isolated", "accompaniment"] = Query("isolated"),
    volumes: str = Query("{}"),
) -> Response:
    """Download a local WAV/MP3 render of the score, a solo part, or a lead-plus-accompaniment mix."""
    record = get_score(score_id)
    available = [
        part for part in (record.score.voice_order or list(record.score.part_names))
        if part in record.score.part_names
    ]
    if voice != "all" and voice not in record.score.part_names:
        raise HTTPException(status_code=422, detail="Voce necunoscută: " + voice)

    if voice == "all":
        selected_voices = available
        focus_voice = None
        voice_slug = "SATB"
    elif mode == "isolated":
        selected_voices = [voice]
        focus_voice = None
        voice_slug = "".join(ch for ch in voice.lower() if ch.isascii() and (ch.isalnum() or ch in "-_"))
    else:
        selected_voices = available
        focus_voice = voice
        voice_slug = "".join(ch for ch in voice.lower() if ch.isascii() and (ch.isalnum() or ch in "-_")) + "-accompaniment"

    if not selected_voices:
        raise HTTPException(status_code=422, detail="Partitura nu conține voci exportabile.")
    try:
        volume_payload = json.loads(volumes)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Setările mixerului nu sunt JSON valid.") from exc
    validated_volumes = _validate_voice_volumes(volume_payload, set(available))

    try:
        vocal_wav = await run_in_threadpool(
            mix_vocal_audio, record.score, record.directory / "vocal-stems",
            selected_voices, reference_bpm, focus_voice,
            volume_by_voice=validated_volumes,
        )
        if vocal_wav is not None:
            wav_data = vocal_wav
        else:
            render_kwargs = {"volume_by_voice": validated_volumes} if validated_volumes else {}
            wav_data = await run_in_threadpool(
                render_preview_wav, record.score, reference_bpm, selected_voices, 0, focus_voice,
                **render_kwargs,
            )
        audio_data = (
            wav_data if audio_format == "wav"
            else await run_in_threadpool(_encode_mp3, wav_data)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AudioExportError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    safe_title = "".join(
        ch for ch in record.score.title if ch.isascii() and (ch.isalnum() or ch in " -_")
    ).strip().replace(" ", "_")[:80] or "score"
    filename = f"{safe_title}-{voice_slug}.{audio_format}"
    return Response(
        content=audio_data,
        media_type="audio/wav" if audio_format == "wav" else "audio/mpeg",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )



@app.get("/api/vocals/status")
def vocals_status() -> dict:
    return vocal_engine_status()


@app.get("/api/scores/{score_id}/vocal-stems")
def get_vocal_stems(score_id: str) -> dict:
    record = get_score(score_id)
    voices = list(record.score.voice_order or record.score.part_names.keys())
    result = list_vocal_stems(record.directory / "vocal-stems", voices)
    result["engine"] = vocal_engine_status()
    return result


@app.post("/api/scores/{score_id}/vocal-stems-pack")
async def upload_vocal_stem_pack(
    score_id: str,
    file: UploadFile = File(...),
    reference_bpm: float = Query(100.0, ge=30, le=240),
) -> dict:
    """Validate and import several named WAV stems as one all-or-nothing update."""
    record = get_score(score_id)
    try:
        _ensure_score_idle(score_id)
    except HTTPException:
        await file.close()
        raise
    original_name = Path(file.filename or "vocal-stems.zip").name
    if Path(original_name).suffix.lower() != ".zip":
        await file.close()
        raise HTTPException(status_code=415, detail="Alege un ZIP cu piste WAV separate pentru Soprano/Alto/Tenor/Bass.")

    voices = list(record.score.voice_order or record.score.part_names.keys())
    voice_by_slug = {}
    for voice in voices:
        key = re.sub(r"[^a-z0-9]+", "-", voice.casefold()).strip("-")
        voice_by_slug[key] = voice
    max_archive_bytes = min(MAX_VOCAL_STEM_BYTES * max(1, len(voices)), 1024 * 1024 * 1024) + 2 * 1024 * 1024
    max_uncompressed_bytes = min(MAX_VOCAL_STEM_BYTES * max(1, len(voices)), 1024 * 1024 * 1024)

    staging_root = Path(tempfile.mkdtemp(prefix=".vocal-stem-pack-", dir=record.directory))
    archive_path = staging_root / "upload.zip"
    staged: dict[str, dict[str, Any]] = {}
    skipped_files: list[str] = []
    try:
        uploaded_bytes = 0
        with archive_path.open("wb") as output:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                uploaded_bytes += len(chunk)
                if uploaded_bytes > max_archive_bytes:
                    raise HTTPException(status_code=413, detail="ZIP-ul vocal depășește limita locală de import.")
                output.write(chunk)

        try:
            archive = zipfile.ZipFile(archive_path, "r")
        except (zipfile.BadZipFile, OSError) as exc:
            raise HTTPException(status_code=422, detail="Fișierul încărcat nu este un ZIP valid.") from exc

        with archive:
            members = archive.infolist()
            if len(members) > 512:
                raise HTTPException(status_code=413, detail="ZIP-ul conține prea multe fișiere.")
            total_uncompressed = 0
            for member in members:
                member_name = member.filename.replace("\\", "/").rsplit("/", 1)[-1]
                if member.is_dir() or Path(member_name).suffix.lower() != ".wav":
                    continue
                total_uncompressed += max(0, int(member.file_size))
                if member.file_size > MAX_VOCAL_STEM_BYTES or total_uncompressed > max_uncompressed_bytes:
                    raise HTTPException(status_code=413, detail="Pistele WAV din ZIP depășesc limita locală de import.")

                name_stem = Path(member_name).stem
                normalized_name = re.sub(r"[^a-z0-9]+", "-", name_stem.casefold()).strip("-")
                matches = [
                    voice for normalized, voice in voice_by_slug.items()
                    if normalized_name == normalized or normalized_name.endswith("-" + normalized)
                ]
                if len(matches) > 1:
                    raise HTTPException(status_code=422, detail=f"Numele „{member_name}” se potrivește cu mai multe voci.")
                if not matches:
                    skipped_files.append(member_name)
                    continue

                voice = matches[0]
                if voice in staged:
                    raise HTTPException(
                        status_code=422,
                        detail=f"ZIP-ul conține mai multe WAV-uri pentru {voice}. Păstrează un singur fișier per voce.",
                    )

                staged_path = staging_root / (voice_slug(voice) + ".wav")
                actual_size = 0
                with archive.open(member, "r") as source, staged_path.open("wb") as destination:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        actual_size += len(chunk)
                        if actual_size > MAX_VOCAL_STEM_BYTES:
                            raise HTTPException(status_code=413, detail=f"WAV-ul pentru {voice} depășește limita de 256 MB.")
                        destination.write(chunk)

                info = validate_vocal_wav(staged_path)
                staged[voice] = {
                    "path": staged_path,
                    "source_filename": member_name,
                    "info": info,
                }

        if not staged:
            hint = " Numele fișierelor WAV trebuie să includă numele vocii din partitură." if skipped_files else ""
            raise HTTPException(status_code=422, detail="Nu am găsit piste WAV care să corespundă vocilor din partitură." + hint)

        stems_dir = record.directory / "vocal-stems"
        stems_dir.mkdir(parents=True, exist_ok=True)
        backup_dir = staging_root / "backup"
        backup_dir.mkdir()
        targets: list[dict[str, Any]] = []
        for voice, item in staged.items():
            wav_target = vocal_stem_path(stems_dir, voice)
            meta_target = vocal_stem_metadata_path(stems_dir, voice)
            for label, target in (("wav", wav_target), ("meta", meta_target)):
                backup_path = backup_dir / (voice_slug(voice) + "." + label)
                existed = target.is_file()
                if existed:
                    shutil.copy2(target, backup_path)
                targets.append({
                    "target": target,
                    "backup": backup_path,
                    "existed": existed,
                    "voice": voice,
                })
            metadata_path = staging_root / (voice_slug(voice) + ".json")
            metadata_path.write_text(json.dumps({
                "voice": voice,
                "source_filename": item["source_filename"],
                "reference_bpm": float(reference_bpm),
                **item["info"],
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            item["metadata_path"] = metadata_path
            item["wav_target"] = wav_target
            item["meta_target"] = meta_target

        try:
            for item in staged.values():
                os.replace(item["path"], item["wav_target"])
                os.replace(item["metadata_path"], item["meta_target"])
        except OSError as exc:
            # Restore every old target, and remove any newly-created target, so a
            # partially copied choir can never masquerade as a successful import.
            for target_info in reversed(targets):
                target = target_info["target"]
                backup = target_info["backup"]
                try:
                    if target_info["existed"] and backup.exists():
                        os.replace(backup, target)
                    elif not target_info["existed"]:
                        target.unlink(missing_ok=True)
                except OSError:
                    pass
            raise HTTPException(status_code=500, detail="Nu am putut salva toate pistele vocale; modificările au fost anulate.") from exc

        imported_voices = list(staged.keys())
        return {
            "uploaded": True,
            "imported_voices": imported_voices,
            "ignored_wav_files": skipped_files,
            "reference_bpm": float(reference_bpm),
            "stems": list_vocal_stems(stems_dir, voices),
        }
    except HTTPException:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise HTTPException(status_code=422, detail="Nu am putut citi ZIP-ul vocal: " + str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
        shutil.rmtree(staging_root, ignore_errors=True)


def _replace_vocal_stem_pair(
    staged_wav: Path,
    staged_metadata: Path,
    target_wav: Path,
    target_metadata: Path,
) -> None:
    """Replace a WAV and its sidecar as one rollback-safe filesystem operation."""
    backup_id = uuid.uuid4().hex
    backup_wav = target_wav.parent / (".backup-wav-" + backup_id + ".tmp")
    backup_metadata = target_metadata.parent / (".backup-meta-" + backup_id + ".tmp")
    had_wav = target_wav.is_file()
    had_metadata = target_metadata.is_file()
    wav_backup_ready = False
    metadata_backup_ready = False
    wav_replaced = False
    metadata_replaced = False
    rollback_failed = False
    try:
        if had_wav:
            shutil.copy2(target_wav, backup_wav)
            wav_backup_ready = True
        if had_metadata:
            shutil.copy2(target_metadata, backup_metadata)
            metadata_backup_ready = True

        staged_wav.replace(target_wav)
        wav_replaced = True
        staged_metadata.replace(target_metadata)
        metadata_replaced = True
    except OSError:
        # Restore every path already replaced. Leave untouched originals alone
        # when backup creation itself was the operation that failed.
        if wav_replaced:
            try:
                if had_wav and wav_backup_ready and backup_wav.is_file():
                    backup_wav.replace(target_wav)
                else:
                    target_wav.unlink(missing_ok=True)
            except OSError:
                rollback_failed = True
        if metadata_replaced:
            try:
                if had_metadata and metadata_backup_ready and backup_metadata.is_file():
                    backup_metadata.replace(target_metadata)
                else:
                    target_metadata.unlink(missing_ok=True)
            except OSError:
                rollback_failed = True
        raise
    finally:
        # Keep a backup for manual recovery if the filesystem also rejected rollback.
        if not rollback_failed:
            backup_wav.unlink(missing_ok=True)
            backup_metadata.unlink(missing_ok=True)


@app.post("/api/scores/{score_id}/vocal-stems/{voice}")
async def upload_vocal_stem(
    score_id: str,
    voice: str,
    file: UploadFile = File(...),
    reference_bpm: float = Query(100.0, ge=30, le=240),
) -> dict:
    """Import a real/AI-synthesized voice WAV exported by OpenUtau or another local singer."""
    record = get_score(score_id)
    try:
        _ensure_score_idle(score_id)
    except HTTPException:
        await file.close()
        raise
    if voice not in record.score.part_names:
        await file.close()
        raise HTTPException(status_code=422, detail="Voce necunoscută: " + voice)
    original_name = Path(file.filename or "voice.wav").name
    if Path(original_name).suffix.lower() != ".wav":
        await file.close()
        raise HTTPException(status_code=415, detail="Importă un WAV PCM exportat din motorul vocal.")
    stems_dir = record.directory / "vocal-stems"
    stems_dir.mkdir(parents=True, exist_ok=True)
    temp_path = stems_dir / (".upload-" + uuid.uuid4().hex + ".tmp")
    try:
        size = 0
        with temp_path.open("wb") as output:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_VOCAL_STEM_BYTES:
                    raise HTTPException(status_code=413, detail="WAV-ul vocal depășește limita de 256 MB.")
                output.write(chunk)
        info = validate_vocal_wav(temp_path)
        final_path = vocal_stem_path(stems_dir, voice)
        meta_path = vocal_stem_metadata_path(stems_dir, voice)
        meta_temp = stems_dir / (".metadata-" + uuid.uuid4().hex + ".tmp")
        metadata = {
            "voice": voice,
            "source_filename": original_name,
            "reference_bpm": float(reference_bpm),
            **info,
        }
        meta_temp.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            _replace_vocal_stem_pair(temp_path, meta_temp, final_path, meta_path)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail="Nu am putut salva atomic stemul vocal local; versiunea anterioară a fost restaurată.",
            ) from exc
        return {
            "uploaded": True,
            "voice": voice,
            "reference_bpm": float(reference_bpm),
            "duration_seconds": info["duration_seconds"],
            "stems": list_vocal_stems(stems_dir, list(record.score.voice_order or record.score.part_names.keys())),
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Nu am putut salva stemul vocal local: " + str(exc)) from exc
    finally:
        await file.close()
        temp_path.unlink(missing_ok=True)
        if "meta_temp" in locals():
            meta_temp.unlink(missing_ok=True)


@app.delete("/api/scores/{score_id}/vocal-stems/{voice}")
def delete_vocal_stem(score_id: str, voice: str) -> dict:
    record = get_score(score_id)
    _ensure_score_idle(score_id)
    if voice not in record.score.part_names:
        raise HTTPException(status_code=422, detail="Voce necunoscută: " + voice)
    stems_dir = record.directory / "vocal-stems"
    vocal_stem_path(stems_dir, voice).unlink(missing_ok=True)
    vocal_stem_metadata_path(stems_dir, voice).unlink(missing_ok=True)
    return {
        "deleted": True,
        "stems": list_vocal_stems(stems_dir, list(record.score.voice_order or record.score.part_names.keys())),
    }


class OpenRomanianProjectRequest(BaseModel):
    reference_bpm: float = Field(default=100, ge=30, le=240)
    male_singer_id: str = Field(min_length=1, max_length=512)
    female_singer_id: str = Field(min_length=1, max_length=512)


@app.post("/api/scores/{score_id}/render-romanian-vocals", status_code=202)
def start_romanian_vocal_render(
    score_id: str,
    request: OpenRomanianProjectRequest,
    background_tasks: BackgroundTasks,
) -> dict:
    """Render every Romanian SATB USTX part via the local OpenUtau Core API."""
    get_score(score_id)
    api_status = openutau_api_status()
    if not api_status.get("available"):
        raise HTTPException(
            status_code=503,
            detail=api_status.get("message") or "OpenUtau Core API nu este disponibil local.",
        )
    available_ids = {item["id"] for item in api_status.get("singers", [])}
    missing = sorted({request.male_singer_id, request.female_singer_id} - available_ids)
    if missing:
        raise HTTPException(
            status_code=422,
            detail="Voicebank-urile selectate nu sunt încărcate de OpenUtau Core API: " + ", ".join(missing),
        )
    if any(
        job.get("status") in {"queued", "running"}
        for collection in (romanian_vocal_jobs, voice_video_jobs, video_jobs)
        for job in collection.values()
        if job.get("score_id") == score_id
    ):
        raise HTTPException(
            status_code=409,
            detail="Partitura are deja o randare audio/video în curs. Așteaptă finalizarea ei.",
        )
    if any(job.get("status") in {"queued", "running"} for job in romanian_vocal_jobs.values()):
        raise HTTPException(status_code=429, detail="OpenUtau Core randează deja un alt proiect. Așteaptă finalizarea lui.")

    job_id = uuid.uuid4().hex
    romanian_vocal_jobs[job_id] = {
        "job_id": job_id,
        "score_id": score_id,
        "status": "queued",
        "progress": 0.0,
        "message": "În coada motorului vocal local.",
        "rendered_voices": [],
    }
    background_tasks.add_task(_run_romanian_vocal_job, job_id, score_id, request.model_dump())
    return {"job_id": job_id, "status": "queued", "status_url": f"/api/romanian-vocal-jobs/{job_id}"}


@app.get("/api/romanian-vocal-jobs/{job_id}")
def romanian_vocal_job_status(job_id: str) -> dict:
    job = _get_job_result(romanian_vocal_jobs, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Jobul de randare vocală nu există în sesiunea curentă.")
    result = {key: value for key, value in job.items() if key != "error"}
    if job.get("status") == "completed":
        result["stems_url"] = f"/api/scores/{job['score_id']}/vocal-stems"
    if job.get("status") == "failed":
        result["error"] = job.get("error", job.get("message", "Randarea vocală a eșuat."))
    return result


@app.get("/api/openutau-api/status")
def get_openutau_api_status() -> dict:
    return openutau_api_status()


@app.post("/api/scores/{score_id}/open-romanian-project")
async def create_and_open_romanian_project(
    score_id: str,
    request: OpenRomanianProjectRequest,
) -> dict:
    """Create a local USTX project, then best-effort open it in desktop OpenUtau."""
    record = get_score(score_id)
    projects_dir = record.directory / "vocal-projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    project_id = uuid.uuid4().hex
    # Isolate each OpenUtau project so its adjacent Export/cache folders cannot
    # collide with another score or with a second render of the same score.
    project_dir = projects_dir / project_id
    project_dir.mkdir(parents=False, exist_ok=False)
    project_path = project_dir / f"{project_id}.ustx"
    report_path = project_dir / "alignment.json"
    temporary_report_path = project_dir / ".alignment.json.tmp"
    try:
        report = await run_in_threadpool(
            build_romanian_ustx,
            record.score,
            project_path,
            request.reference_bpm,
            request.male_singer_id,
            request.female_singer_id,
        )
        # The report includes a local path for internal ZIP assembly. Do not expose
        # that filesystem path to the browser; retain the machine-readable timing
        # and phoneme diagnostics only.
        public_report = {key: value for key, value in report.items() if key != "path"}
        public_report["reference_bpm"] = float(request.reference_bpm)
        temporary_report_path.write_text(
            json.dumps(public_report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary_report_path.replace(report_path)
    except ValueError as exc:
        shutil.rmtree(project_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(project_dir, ignore_errors=True)
        raise HTTPException(
            status_code=500,
            detail="Nu am putut pregăti proiectul vocal local: " + str(exc)[:500],
        ) from exc

    # Opening the desktop application is optional. A launcher failure must never
    # delete a valid USTX project or its alignment report.
    try:
        launch = await run_in_threadpool(launch_openutau_project, project_path)
    except Exception as exc:
        launch = {"launched": False, "reason": "Lansarea OpenUtau a eșuat: " + str(exc)[:300]}

    alignment = public_report.get("lyric_alignment") or {}
    return {
        "created": True,
        "launched": bool(launch.get("launched")),
        "launch_message": (
            "OpenUtau a fost lansat cu proiectul. Verifică fonemele și randează pistele WAV."
            if launch.get("launched") and launch.get("mode") == "application" else
            "Fișierul USTX a fost transmis către asocierea desktop. Verifică dacă s-a deschis în OpenUtau; "
            "dacă nu, descarcă proiectul și deschide-l manual."
            if launch.get("launched") else
            "Proiectul USTX a fost creat, dar nu am putut lansa o aplicație desktop. "
            + str(launch.get("reason") or "Descarcă-l și deschide-l manual.")
        ),
        "project_id": project_id,
        "download_url": f"/api/scores/{score_id}/vocal-projects/{project_id}.ustx",
        "report_url": f"/api/scores/{score_id}/vocal-projects/{project_id}.json",
        "filename": f"{project_id}.ustx",
        "bank_modes": report.get("bank_modes", {}),
        "approximations": report.get("approximations", {}),
        "alignment_summary": {
            "syllables": int(alignment.get("syllable_count", 0)),
            "melismas": int(alignment.get("melisma_count", 0)),
            "pauses": int(alignment.get("pause_count", 0)),
            "notes": len(alignment.get("events", [])),
        },
        "alignment_preview": list(alignment.get("events", []))[:40],
    }


@app.get("/api/scores/{score_id}/vocal-projects/{project_id}.json")
def download_romanian_alignment_report(score_id: str, project_id: str) -> FileResponse:
    record = get_score(score_id)
    if not re.fullmatch(r"[a-f0-9]{32}", project_id):
        raise HTTPException(status_code=404, detail="ID de raport vocal invalid.")
    projects_dir = (record.directory / "vocal-projects").resolve()
    project_dir = (projects_dir / project_id).resolve()
    try:
        project_dir.relative_to(projects_dir)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Raport vocal inexistent.") from exc
    report_path = (project_dir / "alignment.json").resolve()
    # Backward compatibility for USTX projects created before per-project folders.
    if not report_path.is_file():
        report_path = (projects_dir / f"{project_id}.json").resolve()
        try:
            report_path.relative_to(projects_dir)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Raport vocal inexistent.") from exc
    if not report_path.is_file() or report_path.stat().st_size == 0:
        raise HTTPException(status_code=404, detail="Raportul de aliniere vocală nu există sau este gol.")
    safe_title = "".join(
        ch for ch in record.score.title if ch.isascii() and (ch.isalnum() or ch in " -_")
    ).strip().replace(" ", "_")[:80] or "score"
    return FileResponse(
        report_path,
        filename=f"{safe_title}-Romanian-lyric-alignment.json",
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/scores/{score_id}/vocal-projects/{project_id}.ustx")
def download_romanian_ustx(score_id: str, project_id: str) -> FileResponse:
    record = get_score(score_id)
    if not re.fullmatch(r"[a-f0-9]{32}", project_id):
        raise HTTPException(status_code=404, detail="ID de proiect vocal invalid.")
    projects_dir = (record.directory / "vocal-projects").resolve()
    project_dir = (projects_dir / project_id).resolve()
    try:
        project_dir.relative_to(projects_dir)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Proiect vocal inexistent.") from exc
    project_path = (project_dir / f"{project_id}.ustx").resolve()
    # Backward compatibility for USTX projects created before per-project folders.
    if not project_path.is_file():
        project_path = (projects_dir / f"{project_id}.ustx").resolve()
        try:
            project_path.relative_to(projects_dir)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Proiect vocal inexistent.") from exc
    if not project_path.is_file() or project_path.stat().st_size == 0:
        raise HTTPException(status_code=404, detail="Proiectul vocal nu există sau este gol.")
    safe_title = "".join(
        ch for ch in record.score.title if ch.isascii() and (ch.isalnum() or ch in " -_")
    ).strip().replace(" ", "_")[:80] or "score"
    return FileResponse(
        project_path,
        filename=f"{safe_title}-Romanian-SATB.ustx",
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/scores/{score_id}/vocal-projects/{project_id}/import-exported-stems")
async def import_openutau_exported_stems(
    score_id: str,
    project_id: str,
    reference_bpm: float | None = Query(default=None, ge=30, le=240),
) -> dict:
    """Find and atomically import WAV stems exported by OpenUtau beside a USTX project."""
    record = get_score(score_id)
    if not re.fullmatch(r"[a-f0-9]{32}", project_id):
        raise HTTPException(status_code=404, detail="ID de proiect vocal invalid.")

    projects_root = (record.directory / "vocal-projects").resolve()
    project_dir = (projects_root / project_id).resolve()
    try:
        project_dir.relative_to(projects_root)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Proiect vocal inexistent.") from exc
    if not project_dir.is_dir() or project_dir.is_symlink():
        raise HTTPException(status_code=404, detail="Directorul proiectului vocal nu există.")

    project_path = project_dir / f"{project_id}.ustx"
    if not project_path.is_file() or project_path.is_symlink():
        raise HTTPException(status_code=404, detail="Fișierul USTX al proiectului nu există.")

    alignment_path = project_dir / "alignment.json"
    try:
        alignment = json.loads(alignment_path.read_text(encoding="utf-8"))
        saved_bpm = float(alignment.get("reference_bpm", 0))
    except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(
            status_code=422,
            detail="Nu pot citi tempo-ul proiectului vocal. Generează din nou proiectul USTX.",
        ) from exc
    bpm = float(reference_bpm if reference_bpm is not None else saved_bpm)
    if not 30 <= bpm <= 240:
        raise HTTPException(status_code=422, detail="Tempo-ul proiectului vocal nu este valid.")

    # OpenUtau writes <project>_<track>.wav in the chosen export directory.
    # The export directory can be the project folder or its conventional Export folder.
    export_dirs = [
        project_dir / "Export",
        project_dir / "export",
        project_dir / "Exports",
        project_dir / "exports",
        project_dir,
    ]
    export_dirs = [
        folder for folder in export_dirs
        if folder.is_dir() and not folder.is_symlink()
    ]

    def _openutau_safe_track_name(value: str) -> str:
        return re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", value)

    voices = [
        voice for voice in (record.score.voice_order or list(record.score.part_names))
        if voice in record.score.part_names
    ]
    discovered: dict[str, Path] = {}
    for voice in voices:
        expected_name = f"{project_id}_{_openutau_safe_track_name(voice)}.wav".casefold()
        for export_dir in export_dirs:
            candidate = export_dir / f"{project_id}_{_openutau_safe_track_name(voice)}.wav"
            # Case-insensitive filesystems vary. Verify the exact filename via
            # directory enumeration while refusing symlinks and nested paths.
            try:
                matches = [
                    item for item in export_dir.iterdir()
                    if item.name.casefold() == expected_name and item.is_file() and not item.is_symlink()
                ]
            except OSError:
                matches = []
            if matches:
                discovered[voice] = matches[0]
                break

    if not discovered:
        expected = ", ".join(
            f"{project_id}_{_openutau_safe_track_name(voice)}.wav" for voice in voices
        )
        raise HTTPException(
            status_code=404,
            detail=(
                "Nu am găsit WAV-uri exportate de OpenUtau pentru acest proiect. "
                "În OpenUtau folosește File → Export Audio → Export wav Files, apoi revino aici. "
                "Numele așteptate includ: " + expected
            ),
        )

    staging_root = Path(tempfile.mkdtemp(prefix=".openutau-import-", dir=record.directory))
    staged: dict[str, dict[str, Any]] = {}
    try:
        for voice, source_path in discovered.items():
            source_resolved = source_path.resolve()
            if not any(
                source_resolved.is_relative_to(folder.resolve())
                for folder in export_dirs
            ):
                raise HTTPException(status_code=422, detail="Un WAV exportat se află în afara directorului proiectului.")
            info = validate_vocal_wav(source_resolved)
            staged_path = staging_root / (voice_slug(voice) + ".wav")
            shutil.copyfile(source_resolved, staged_path)
            staged_info = validate_vocal_wav(staged_path)
            staged[voice] = {
                "path": staged_path,
                "source_filename": source_path.name,
                "info": staged_info,
            }

        stems_dir = record.directory / "vocal-stems"
        stems_dir.mkdir(parents=True, exist_ok=True)
        backup_dir = staging_root / "backup"
        backup_dir.mkdir()
        installs: list[dict[str, Any]] = []
        for voice, item in staged.items():
            wav_target = vocal_stem_path(stems_dir, voice)
            meta_target = vocal_stem_metadata_path(stems_dir, voice)
            metadata = {
                "voice": voice,
                "source_filename": item["source_filename"],
                "reference_bpm": bpm,
                "source": "openutau-export",
                "openutau_project_id": project_id,
                "imported_at": datetime.now(timezone.utc).isoformat(),
                **item["info"],
            }
            meta_temp = staging_root / (voice_slug(voice) + ".json")
            meta_temp.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            for kind, target, staged_path in (
                ("wav", wav_target, item["path"]),
                ("meta", meta_target, meta_temp),
            ):
                backup = backup_dir / (voice_slug(voice) + "." + kind)
                existed = target.is_file()
                if existed:
                    shutil.copy2(target, backup)
                installs.append({
                    "target": target,
                    "staged": staged_path,
                    "backup": backup,
                    "existed": existed,
                    "voice": voice,
                })

        installed: list[dict[str, Any]] = []
        try:
            for item in installs:
                item["staged"].replace(item["target"])
                installed.append(item)
        except OSError:
            for item in reversed(installed):
                if item["existed"] and item["backup"].is_file():
                    item["backup"].replace(item["target"])
                else:
                    item["target"].unlink(missing_ok=True)
            raise

    except HTTPException:
        raise
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Nu am putut importa exporturile OpenUtau: " + str(exc)[:500]) from exc
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    stem_report = list_vocal_stems(
        record.directory / "vocal-stems",
        list(record.score.voice_order or record.score.part_names.keys()),
    )
    return {
        "imported": sorted(staged),
        "imported_count": len(staged),
        "reference_bpm": bpm,
        "stems": stem_report,
        "message": (
            "Importate automat din OpenUtau: " + ", ".join(sorted(staged))
            + ". Partidele lipsă rămân pe synth."
        ),
    }


@app.get("/api/scores/{score_id}/vocal-project.zip")
async def download_openutau_project(
    score_id: str,
    reference_bpm: float = Query(100.0, ge=30, le=240),
    male_singer_id: str = Query(""),
    female_singer_id: str = Query(""),
) -> FileResponse:
    record = get_score(score_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="midi-mp4-openutau-"))
    archive_path = temp_dir / "openutau-vocal-project.zip"
    try:
        await run_in_threadpool(
            _write_openutau_project_zip,
            record,
            archive_path,
            reference_bpm,
            male_singer_id,
            female_singer_id,
        )
    except ValueError as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail="Nu am putut pregăti proiectul OpenUtau: " + str(exc)[:500]) from exc
    safe_title = "".join(
        ch for ch in record.score.title if ch.isascii() and (ch.isalnum() or ch in " -_")
    ).strip().replace(" ", "_")[:80] or "score"
    return FileResponse(
        archive_path,
        filename=f"{safe_title}-OpenUtau.zip",
        media_type="application/zip",
        background=BackgroundTask(shutil.rmtree, str(temp_dir), ignore_errors=True),
    )


@app.get("/api/scores/{score_id}/audio-pack.zip")
async def download_audio_pack(
    score_id: str,
    audio_format: Literal["wav", "mp3"] = Query(default="wav", alias="format"),
    reference_bpm: float = Query(100.0, ge=30, le=240),
    volumes: str = Query("{}"),
) -> FileResponse:
    """Build a local rehearsal ZIP with the full SATB mix and one isolated file per part."""
    record = get_score(score_id)
    voices = [
        part for part in (record.score.voice_order or list(record.score.part_names))
        if part in record.score.part_names
    ]
    if not voices:
        raise HTTPException(status_code=422, detail="Partitura nu conține voci exportabile.")
    try:
        volume_payload = json.loads(volumes)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Setările mixerului nu sunt JSON valid.") from exc
    validated_volumes = _validate_voice_volumes(volume_payload, set(voices))

    temporary_dir = Path(tempfile.mkdtemp(prefix="midi-mp4-audio-pack-"))
    archive_path = temporary_dir / "rehearsal-pack.zip"
    safe_title = "".join(
        ch for ch in record.score.title if ch.isascii() and (ch.isalnum() or ch in " -_")
    ).strip().replace(" ", "_")[:80] or "score"

    try:
        # Keep waveform generation and ZIP compression off the ASGI event loop.
        await run_in_threadpool(
            _write_audio_pack_zip,
            record.score,
            archive_path,
            reference_bpm,
            audio_format,
            safe_title,
            record.directory / "vocal-stems",
            validated_volumes,
        )
    except ValueError as exc:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AudioExportError as exc:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise HTTPException(
            status_code=500,
            detail="Nu am putut genera pachetul audio din cloud: " + str(exc)[:500],
        ) from exc

    return FileResponse(
        archive_path,
        filename=f"{safe_title}-rehearsal-pack.zip",
        media_type="application/zip",
        background=BackgroundTask(shutil.rmtree, str(temporary_dir), ignore_errors=True),
    )


@app.get("/api/scores/{score_id}/musicxml")
def score_musicxml(score_id: str) -> FileResponse:
    record = get_score(score_id)
    path = Path(record.score.musicxml_path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="MusicXML-ul temporar nu mai există. Importă partitura din nou.")
    safe_title = "".join(ch for ch in record.score.title if ch.isalnum() or ch in " -_").strip()[:80] or "score"
    return FileResponse(path, media_type="application/vnd.recordare.musicxml+xml",
                        filename=f"{safe_title}.musicxml")

@app.get("/api/scores/{score_id}/midi")
def download_midi(score_id: str, reference_bpm: float = Query(100.0, ge=30, le=240),
                  voice: str = Query("all")) -> Response:
    record = get_score(score_id)
    if voice not in (set(record.score.part_names) | {"all"}):
        raise HTTPException(status_code=422, detail=f"Voce necunoscută: {voice}")
    try:
        midi = make_midi_bytes(record.score, reference_bpm, voice)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    safe_name = "".join(ch for ch in record.score.title if ch.isalnum() or ch in " -_").strip()[:80] or "score"
    suffix = "-SATB" if voice == "all" else "-" + "".join(ch for ch in voice if ch.isalnum() or ch in "-_")
    return Response(content=midi, media_type="audio/midi",
                    headers={"Content-Disposition": f'attachment; filename="{safe_name}{suffix}.mid"'})

@app.get("/api/scores/{score_id}/preview.wav")
async def preview_wav(score_id: str, reference_bpm: float = Query(100.0, ge=30, le=240),
                      voices: str = Query("all"), volumes: str = Query("{}")) -> Response:
    record = get_score(score_id)
    available = set(record.score.part_names)
    selected = list(available) if voices == "all" else [v for v in voices.split(",") if v]
    unknown = sorted(set(selected) - available)
    if unknown:
        raise HTTPException(status_code=422, detail="Voce necunoscută: " + ", ".join(unknown))
    if not selected:
        raise HTTPException(status_code=422, detail="Selectează cel puțin o voce pentru preview.")
    try:
        volume_payload = json.loads(volumes)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Setările mixerului nu sunt JSON valid.") from exc
    validated_volumes = _validate_voice_volumes(volume_payload, available)
    try:
        # Timing correction belongs to the visual cursor, not the audio track.
        # Keep audio events anchored at t=0 so the frontend can shift the score against it.
        audio = await run_in_threadpool(
            mix_vocal_audio, record.score, record.directory / "vocal-stems",
            selected, reference_bpm, volume_by_voice=validated_volumes, normalize_duration=True,
        )
        if audio is None:
            render_kwargs = {"volume_by_voice": validated_volumes} if validated_volumes else {}
            audio = await run_in_threadpool(
                render_preview_wav, record.score, reference_bpm, selected, 0, **render_kwargs
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(content=audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.get("/api/scores/{score_id}/video-preview.wav")
async def video_mix_preview_wav(
    score_id: str,
    reference_bpm: float = Query(100.0, ge=30, le=240),
    voice: str = Query("all"),
    audio_mode: str = Query("accompaniment"),
    volumes: str = Query("{}"),
) -> Response:
    """Preview the exact voice/accompaniment mix used by video export."""
    record = get_score(score_id)
    available_order = list(record.score.voice_order or record.score.part_names.keys())
    available = set(available_order)
    if voice != "all" and voice not in available:
        raise HTTPException(status_code=422, detail="Voce necunoscută: " + voice)
    if audio_mode not in {"isolated", "accompaniment"}:
        raise HTTPException(status_code=422, detail="Mod audio invalid.")
    if voice == "all":
        audio_mode = "accompaniment"
    try:
        volume_payload = json.loads(volumes)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Setările mixerului nu sunt JSON valid.") from exc
    validated_volumes = _validate_voice_volumes(volume_payload, available)
    if voice == "all" or audio_mode == "accompaniment":
        selected_voices = available_order
        focus_voice = voice if voice != "all" else None
    else:
        selected_voices = [voice]
        focus_voice = None
    try:
        audio = await run_in_threadpool(
            mix_vocal_audio, record.score, record.directory / "vocal-stems",
            selected_voices, reference_bpm,
            focus_voice=focus_voice,
            volume_by_voice=validated_volumes,
            normalize_duration=True,
        )
        if audio is None:
            audio = await run_in_threadpool(
                render_preview_wav, record.score, reference_bpm, selected_voices, 0,
                focus_voice=focus_voice,
                volume_by_voice=validated_volumes,
            )
    except (ValueError, VocalSynthesisError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(content=audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.delete("/api/scores/{score_id}")
def delete_score(score_id: str) -> dict:
    record = get_score(score_id)
    if any(
        j.get("score_id") == score_id and j.get("status") in {"queued", "running"}
        for collection in (video_jobs, voice_video_jobs, romanian_vocal_jobs)
        for j in collection.values()
    ):
        raise HTTPException(status_code=409, detail="Partitura are un export video în curs. Așteaptă să se termine.")
    scores.pop(score_id, None)
    shutil.rmtree(record.directory, ignore_errors=True)

    # Remove deleted scores from the cloud-synced concert setlist so users
    # never keep broken references when they open the workspace on another device.
    settings_path = DATA_ROOT / ".concert-settings.json"
    if settings_path.is_file():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(settings, dict):
                items = settings.get("setlist", [])
                if isinstance(items, list):
                    remaining = [
                        item for item in items
                        if not isinstance(item, dict) or item.get("scoreId") != score_id
                    ]
                    if not remaining:
                        # No concert schedule remains. Remove the empty global
                        # preference file instead of keeping a stale workspace artifact.
                        settings_path.unlink(missing_ok=True)
                        settings_path.with_suffix(".tmp").unlink(missing_ok=True)
                    else:
                        settings["setlist"] = remaining
                        valid_ids = {
                            item.get("id") for item in remaining
                            if isinstance(item, dict) and isinstance(item.get("id"), str)
                        }
                        if settings.get("active_setlist_id") not in valid_ids:
                            settings["active_setlist_id"] = next(iter(valid_ids), None)
                        temporary = settings_path.with_suffix(".tmp")
                        temporary.write_text(
                            json.dumps(settings, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                        temporary.replace(settings_path)
        except (OSError, json.JSONDecodeError):
            # Score deletion should not be blocked by a damaged preference file.
            print("[midi-mp4] Could not prune deleted score from cloud concert setlist.", flush=True)

    return {"deleted": True, "score_id": score_id}

app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8765, reload=False)
