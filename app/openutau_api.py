"""Private HTTP client for the OpenUtau Core API renderer.

In the online deployment the API runs as a loopback-only sidecar beside
MIDI-MP4. Scores and generated voice stems never leave the private cloud
workspace. Remote hosts remain rejected unless explicitly configured.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import wave
from io import BytesIO
from urllib.parse import urlsplit
from typing import Any

import httpx


DEFAULT_OPENUTAU_API_URL = "http://127.0.0.1:5040"
DIFFSINGER_ENDPOINT = "/api/diffsinger/singers"
RENDERERS_ENDPOINT = "/api/renderers"
RENDER_PART_ENDPOINT = "/api/project/render/part"


class OpenUtauAPIError(RuntimeError):
    """The local OpenUtau Core API is unavailable or could not render a part."""


@dataclass(frozen=True)
class OpenUtauAPIConfig:
    base_url: str
    api_key: str | None
    allow_remote: bool
    timeout_seconds: float


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


def load_config() -> OpenUtauAPIConfig:
    base_url = os.environ.get("MIDI_MP4_OPENUTAU_API_URL", DEFAULT_OPENUTAU_API_URL).strip()
    if not base_url:
        base_url = DEFAULT_OPENUTAU_API_URL
    if not base_url.startswith(("http://", "https://")):
        raise OpenUtauAPIError("MIDI_MP4_OPENUTAU_API_URL trebuie să fie un URL HTTP(S).")
    parsed = urlsplit(base_url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise OpenUtauAPIError("URL-ul OpenUtau API nu este valid.")
    try:
        timeout = float(os.environ.get("MIDI_MP4_OPENUTAU_API_TIMEOUT_SECONDS", "1800"))
    except ValueError as exc:
        raise OpenUtauAPIError("MIDI_MP4_OPENUTAU_API_TIMEOUT_SECONDS trebuie să fie numeric.") from exc
    if not 10 <= timeout <= 7200:
        raise OpenUtauAPIError("Timeout-ul OpenUtau API trebuie să fie între 10 și 7200 secunde.")
    return OpenUtauAPIConfig(
        base_url=base_url.rstrip("/"),
        api_key=os.environ.get("MIDI_MP4_OPENUTAU_API_KEY", "").strip() or None,
        allow_remote=_truthy(os.environ.get("MIDI_MP4_OPENUTAU_API_ALLOW_REMOTE")),
        timeout_seconds=timeout,
    )


def _is_loopback(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.casefold().strip("[]")
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")


class OpenUtauAPIClient:
    """Small, injectable client for the companion OpenUtau API service."""

    def __init__(
        self,
        config: OpenUtauAPIConfig | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config or load_config()
        parsed = urlsplit(self.config.base_url)
        if not _is_loopback(parsed.hostname) and not self.config.allow_remote:
            raise OpenUtauAPIError(
                "OpenUtau API este configurat pe un server extern. "
                "Setează MIDI_MP4_OPENUTAU_API_ALLOW_REMOTE=true numai dacă accepți explicit trimiterea partiturilor către acel server."
            )
        self.transport = transport
        self.headers = {"X-Api-Key": self.config.api_key} if self.config.api_key else {}

    def _client(self, timeout: httpx.Timeout | float) -> httpx.Client:
        return httpx.Client(
            base_url=self.config.base_url,
            headers=self.headers,
            timeout=timeout,
            transport=self.transport,
            trust_env=False,
            follow_redirects=False,
        )

    @staticmethod
    def _decode_error(response: httpx.Response) -> str:
        detail = (response.text or "").strip().replace("\x00", "")[:600]
        return detail or f"HTTP {response.status_code}"

    def status(self) -> dict[str, Any]:
        """Check the DiffSinger discovery and renderer endpoints without uploading a score."""
        try:
            timeout = httpx.Timeout(connect=0.6, read=1.5, write=1.0, pool=0.6)
            with self._client(timeout) as client:
                singers_response = client.get(DIFFSINGER_ENDPOINT)
                if singers_response.status_code in {401, 403}:
                    raise OpenUtauAPIError("OpenUtau API cere o cheie de acces. Configurează MIDI_MP4_OPENUTAU_API_KEY.")
                singers_response.raise_for_status()
                singers_payload = singers_response.json()
                if not isinstance(singers_payload, list):
                    raise OpenUtauAPIError("Endpointul DiffSinger a returnat un format neașteptat.")
                singers = []
                for item in singers_payload:
                    if not isinstance(item, dict):
                        continue
                    singer_id = item.get("id") or item.get("Id")
                    name = item.get("name") or item.get("Name") or singer_id
                    if singer_id:
                        singers.append({"id": str(singer_id), "name": str(name or singer_id)})
                renderer_response = client.get(RENDERERS_ENDPOINT, params={"singerType": "DiffSinger"})
                renderer_available = False
                if renderer_response.is_success:
                    try:
                        renderer_payload = renderer_response.json()
                    except ValueError:
                        renderer_payload = []
                    renderer_available = (
                        isinstance(renderer_payload, list)
                        and any(str(item).strip().upper() == "DIFFSINGER" for item in renderer_payload)
                    )
                return {
                    "configured": True,
                    "reachable": True,
                    "available": bool(singers) and renderer_available,
                    "singer_count": len(singers),
                    "singers": singers,
                    "per_part_render": renderer_available,
                    "api_url": self.config.base_url,
                    "message": (
                        f"OpenUtau Core API conectat; {len(singers)} voicebank-uri DiffSinger detectate. Randarea individuală pe track este disponibilă."
                        if singers and renderer_available else
                        "OpenUtau Core API este conectat, dar nu a confirmat voicebank-uri DiffSinger și endpointul de randare."
                    ),
                }
        except OpenUtauAPIError:
            raise
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise OpenUtauAPIError(
                "Nu pot comunica cu OpenUtau Core API la "
                + self.config.base_url
                + ". Verifică disponibilitatea serviciului DiffSinger privat din cloud. "
                + str(exc)[:240]
            ) from exc

    def render_part(
        self,
        project_path: Path,
        part_index: int,
        *,
        sample_rate: int = 44100,
    ) -> bytes:
        """Render exactly one USTX voice part to mono PCM WAV."""
        path = Path(project_path)
        if path.suffix.casefold() != ".ustx" or not path.is_file() or path.stat().st_size == 0:
            raise OpenUtauAPIError("Proiectul USTX lipsește sau este gol.")
        if isinstance(part_index, bool) or not isinstance(part_index, int) or part_index < 0:
            raise OpenUtauAPIError("Indicele partidei USTX trebuie să fie un întreg nenegativ.")
        if sample_rate not in {22050, 44100, 48000}:
            raise OpenUtauAPIError("Rata WAV solicitată nu este acceptată.")
        params = {
            "partIndex": part_index,
            "sampleRate": sample_rate,
            "bitDepth": 16,
            "channels": 1,
            "format": "wav",
        }
        try:
            timeout = httpx.Timeout(
                connect=8.0,
                read=self.config.timeout_seconds,
                write=60.0,
                pool=8.0,
            )
            with self._client(timeout) as client:
                response = client.post(
                    RENDER_PART_ENDPOINT,
                    params=params,
                    files={"file": (path.name, path.read_bytes(), "application/octet-stream")},
                )
                if not response.is_success:
                    raise OpenUtauAPIError(
                        f"Randarea partidei {part_index} a eșuat: {self._decode_error(response)}"
                    )
                data = response.content
                if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
                    raise OpenUtauAPIError(
                        f"OpenUtau API nu a returnat un WAV PCM valid pentru partida {part_index}."
                    )
                try:
                    with wave.open(BytesIO(data), "rb") as wav:
                        if wav.getcomptype() != "NONE" or wav.getnchannels() not in {1, 2}:
                            raise OpenUtauAPIError("OpenUtau API a returnat un format WAV neacceptat.")
                        if wav.getnframes() <= 0 or wav.getframerate() != sample_rate:
                            raise OpenUtauAPIError("WAV-ul randat are durată nulă sau sample rate neașteptat.")
                except (wave.Error, EOFError) as exc:
                    raise OpenUtauAPIError("WAV-ul returnat de OpenUtau API este corupt.") from exc
                return data
        except OpenUtauAPIError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise OpenUtauAPIError(
                f"Nu am putut randa partida {part_index} prin OpenUtau Core API: {str(exc)[:400]}"
            ) from exc


def openutau_api_status() -> dict[str, Any]:
    """Non-fatal health status for the optional local singing renderer."""
    try:
        return OpenUtauAPIClient().status()
    except OpenUtauAPIError as exc:
        config_url = DEFAULT_OPENUTAU_API_URL
        try:
            config_url = load_config().base_url
        except OpenUtauAPIError:
            pass
        return {
            "configured": True,
            "reachable": False,
            "available": False,
            "singer_count": 0,
            "singers": [],
            "per_part_render": False,
            "api_url": config_url,
            "message": str(exc),
        }
