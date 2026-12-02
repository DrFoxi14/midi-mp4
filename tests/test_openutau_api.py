from __future__ import annotations

from pathlib import Path
import wave

from io import BytesIO
import httpx
import pytest

from app.openutau_api import (
    OpenUtauAPIClient,
    OpenUtauAPIConfig,
    OpenUtauAPIError,
    openutau_api_status,
)


def _valid_wav(sample_rate: int = 44100) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(sample_rate)
        target.writeframes(b"\x00\x00" * sample_rate)
    return output.getvalue()


def _config(**kwargs) -> OpenUtauAPIConfig:
    defaults = {
        "base_url": "http://127.0.0.1:5040",
        "api_key": None,
        "allow_remote": False,
        "timeout_seconds": 30.0,
    }
    defaults.update(kwargs)
    return OpenUtauAPIConfig(**defaults)


def test_status_discovers_diffsinger_singers_and_renderer():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/diffsinger/singers":
            return httpx.Response(200, json=[
                {"id": "female-ro", "name": "Romanian Female"},
                {"id": "male-ro", "name": "Romanian Male"},
            ])
        if request.url.path == "/api/renderers":
            assert request.url.params.get("singerType") == "DiffSinger"
            return httpx.Response(200, json=["CLASSIC", "DIFFSINGER"])
        return httpx.Response(404)

    client = OpenUtauAPIClient(_config(), transport=httpx.MockTransport(handler))
    result = client.status()
    assert result["available"] is True
    assert result["singer_count"] == 2
    assert result["singers"][0] == {"id": "female-ro", "name": "Romanian Female"}


def test_status_reports_unavailable_when_diff_singer_renderer_is_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/diffsinger/singers":
            return httpx.Response(200, json=[{"id": "female-ro", "name": "Romanian Female"}])
        if request.url.path == "/api/renderers":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    client = OpenUtauAPIClient(_config(), transport=httpx.MockTransport(handler))
    result = client.status()
    assert result["reachable"] is True
    assert result["singer_count"] == 1
    assert result["per_part_render"] is False
    assert result["available"] is False


def test_status_rejects_non_list_singer_payload():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})
    client = OpenUtauAPIClient(_config(), transport=httpx.MockTransport(handler))
    with pytest.raises(OpenUtauAPIError, match="format neașteptat"):
        client.status()


def test_remote_api_is_rejected_without_explicit_opt_in():
    with pytest.raises(OpenUtauAPIError, match="server extern"):
        OpenUtauAPIClient(_config(base_url="https://example.com"))


def test_remote_api_can_be_explicitly_enabled():
    client = OpenUtauAPIClient(_config(base_url="https://example.com", allow_remote=True),
                               transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[])))
    assert client.config.allow_remote


def test_render_part_uploads_ustx_and_returns_valid_wav(tmp_path: Path):
    project = tmp_path / "choir.ustx"
    project.write_text("{}", encoding="utf-8")
    rendered = _valid_wav()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/project/render/part"
        assert request.url.params.get("partIndex") == "2"
        assert request.url.params.get("sampleRate") == "44100"
        assert b"choir.ustx" in request.read()
        return httpx.Response(200, content=rendered, headers={"content-type": "audio/wav"})

    client = OpenUtauAPIClient(_config(), transport=httpx.MockTransport(handler))
    result = client.render_part(project, 2)
    assert result == rendered


def test_render_part_rejects_non_wav_response(tmp_path: Path):
    project = tmp_path / "choir.ustx"
    project.write_text("{}", encoding="utf-8")
    client = OpenUtauAPIClient(
        _config(),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"error": "no wav"})),
    )
    with pytest.raises(OpenUtauAPIError, match="WAV PCM valid"):
        client.render_part(project, 0)


def test_render_part_surfaces_api_failure(tmp_path: Path):
    project = tmp_path / "choir.ustx"
    project.write_text("{}", encoding="utf-8")
    client = OpenUtauAPIClient(
        _config(),
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="DiffSinger renderer failed")),
    )
    with pytest.raises(OpenUtauAPIError, match="DiffSinger renderer failed"):
        client.render_part(project, 0)


def test_openutau_api_status_reports_unreachable_without_crashing(monkeypatch):
    monkeypatch.setenv("MIDI_MP4_OPENUTAU_API_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("MIDI_MP4_OPENUTAU_API_TIMEOUT_SECONDS", "10")
    status = openutau_api_status()
    assert status["reachable"] is False
    assert status["available"] is False
