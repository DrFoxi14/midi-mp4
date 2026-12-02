"""Modal deployment for the private, cloud-only MIDI-MP4 workstation."""
from __future__ import annotations

import atexit
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

import modal

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = Path("/app")
DATA_ROOT = Path("/data/midi-mp4")
HOME_ROOT = Path("/data/home")
OPENUTAU_URL = "http://127.0.0.1:5040"
OPENUTAU_DLL = "/opt/openutau/OpenUtau.Api.dll"
OPENUTAU_API_COMMIT = "d495ce6287ce53523d7629258f9c052d9ba06656"
MODAL_SECRET_NAME = "midi-mp4-online"
VOLUME_NAME = "midi-mp4-online-data"

app = modal.App("midi-mp4-online")
data_volume = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)
online_secret = modal.Secret.from_name(MODAL_SECRET_NAME)

image = modal.Image.from_dockerfile(
    str(REPOSITORY_ROOT / "cloud" / "Dockerfile"),
    context_dir=str(REPOSITORY_ROOT),
)

_openutau_process: subprocess.Popen | None = None
_openutau_log = None


def _stop_openutau() -> None:
    global _openutau_process, _openutau_log
    process = _openutau_process
    _openutau_process = None
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    if _openutau_log is not None:
        try:
            _openutau_log.close()
        except OSError:
            pass
        _openutau_log = None


atexit.register(_stop_openutau)


def _wait_for_openutau(api_key: str, process: subprocess.Popen, timeout_seconds: int = 300) -> None:
    # Wait for the authenticated renderer-discovery route, even if the user
    # has not uploaded a voicebank yet. A zero-bank state is still a healthy API.
    url = OPENUTAU_URL + "/api/renderers?singerType=DiffSinger"
    deadline = time.monotonic() + timeout_seconds
    last_error = "serviciul încă pornește"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("OpenUtau Core API s-a oprit în timpul pornirii.")
        request = urllib.request.Request(
            url,
            headers={"X-Api-Key": api_key},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=4) as response:
                if response.status == 200:
                    return
                last_error = f"HTTP {response.status}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)[:240]
        time.sleep(2)
    raise RuntimeError("OpenUtau Core API nu a devenit disponibil: " + last_error)


def _start_openutau_sidecar(api_key: str) -> None:
    global _openutau_process, _openutau_log
    if _openutau_process is not None and _openutau_process.poll() is None:
        _wait_for_openutau(api_key, _openutau_process, timeout_seconds=20)
        return
    if not Path(OPENUTAU_DLL).is_file():
        raise RuntimeError("Imaginea cloud nu conține OpenUtau.Api.dll.")

    sidecar_env = os.environ.copy()
    sidecar_env.update({
        "Auth__Enabled": "true",
        "Auth__HeaderName": "X-Api-Key",
        "Auth__ApiKey": api_key,
        "Upload__MaxRequestBodySizeBytes": str(256 * 1024 * 1024),
        "ASPNETCORE_URLS": OPENUTAU_URL,
        "DOTNET_NOLOGO": "true",
        "DOTNET_CLI_TELEMETRY_OPTOUT": "true",
        "HOME": str(HOME_ROOT),
        "XDG_DATA_HOME": str(HOME_ROOT / ".local" / "share"),
    })
    Path("/tmp").mkdir(exist_ok=True)
    _openutau_log = open("/tmp/openutau-api.log", "a", encoding="utf-8")
    _openutau_process = subprocess.Popen(
        ["dotnet", OPENUTAU_DLL, "--urls", OPENUTAU_URL],
        cwd="/opt/openutau",
        env=sidecar_env,
        stdin=subprocess.DEVNULL,
        stdout=_openutau_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    _wait_for_openutau(api_key, _openutau_process)


def _restart_openutau_sidecar(api_key: str) -> None:
    _stop_openutau()
    _start_openutau_sidecar(api_key)


@app.function(
    image=image,
    secrets=[online_secret],
    volumes={"/data": data_volume},
    cpu=8,
    memory=16384,
    timeout=21600,
    startup_timeout=2400,
    max_containers=1,
    max_concurrency=8,
    scaledown_window=300,
)
@modal.asgi_app(requires_proxy_auth=False)
def online_web():
    """Expose the password-protected FastAPI application at a Modal HTTPS URL."""
    os.environ.update({
        "HOME": str(HOME_ROOT),
        "XDG_DATA_HOME": str(HOME_ROOT / ".local" / "share"),
        "MIDI_MP4_DATA_DIR": str(DATA_ROOT),
        "MIDI_MP4_DEPLOYMENT_MODE": "online",
        "MIDI_MP4_REQUIRE_LOGIN": "true",
        "MIDI_MP4_OPENUTAU_API_URL": OPENUTAU_URL,
        "MIDI_MP4_OPENUTAU_API_ALLOW_REMOTE": "false",
        "MIDI_MP4_OPENUTAU_SINGERS": str(HOME_ROOT / ".local" / "share" / "OpenUtau" / "Singers"),
    })
    password = os.environ.get("MIDI_MP4_APP_PASSWORD", "")
    session_secret = os.environ.get("MIDI_MP4_SESSION_SECRET", "")
    api_key = os.environ.get("MIDI_MP4_OPENUTAU_API_KEY", "")
    if len(password) < 16 or len(session_secret) < 32 or len(api_key) < 32:
        raise RuntimeError(
            "Configurează MIDI_MP4_APP_PASSWORD (minim 16 caractere), "
            "MIDI_MP4_SESSION_SECRET și MIDI_MP4_OPENUTAU_API_KEY (minim 32 caractere)."
        )

    # Restore the persistent disk before creating paths or importing app.main:
    # DATA_ROOT and OpenUtau's XDG paths are resolved at module import time.
    data_volume.reload()
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    HOME_ROOT.mkdir(parents=True, exist_ok=True)
    if str(APP_ROOT) not in os.sys.path:
        os.sys.path.insert(0, str(APP_ROOT))
    _start_openutau_sidecar(api_key)

    from app.main import app as fastapi_app, configure_cloud_volume_commit

    configure_cloud_volume_commit(data_volume.commit)
    fastapi_app.state.openutau_restart = lambda: _restart_openutau_sidecar(api_key)
    return fastapi_app
