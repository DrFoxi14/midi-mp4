from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_cloud_dockerfile_uses_supported_dotnet_and_verified_musescore():
    dockerfile = (ROOT / "cloud" / "Dockerfile").read_text(encoding="utf-8")
    assert "mcr.microsoft.com/dotnet/sdk:10.0-noble" in dockerfile
    assert "mcr.microsoft.com/dotnet/aspnet:10.0-noble" in dockerfile
    assert "python:3.12-slim-bookworm" not in dockerfile
    assert "python3 -m venv /opt/venv" in dockerfile
    assert "libicu74" in dockerfile
    assert "net10.0" in dockerfile
    assert "Microsoft.ML.OnnxRuntime.Gpu.Linux/Microsoft.ML.OnnxRuntime" in dockerfile
    assert 'grep -Eq \'Microsoft.ML.OnnxRuntime" Version="[0-9]' in dockerfile
    assert 'Version="1.24.4"' not in dockerfile
    assert "libfuse2" in dockerfile.split("FROM python:")[0]
    assert 'Microsoft.AspNetCore.OpenApi" Version="10.0.15"' in dockerfile
    assert "MuseScore-Studio-4.7.7.261109195-x86_64.AppImage" in dockerfile
    assert "8597105814359676483807ce4c4051eaf439bd723ebccaa9160632f56c05a02d" in dockerfile
    assert "QT_QPA_PLATFORM=offscreen" in dockerfile


def test_modal_runtime_is_private_persistent_and_single_writer():
    modal_source = (ROOT / "cloud" / "modal_app.py").read_text(encoding="utf-8")
    assert 'OPENUTAU_URL = "http://127.0.0.1:5040"' in modal_source
    assert 'volumes={"/data": data_volume}' in modal_source
    assert "data_volume.reload()" in modal_source
    assert "configure_cloud_volume_commit(data_volume.commit)" in modal_source
    assert "max_containers=1" in modal_source
    assert "Auth__Enabled" in modal_source
    assert "Auth__ApiKey" in modal_source
    assert "@modal.asgi_app(requires_proxy_auth=False)" in modal_source


def test_cloud_deploy_is_manual_and_only_for_the_cloud_branch():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    assert "deploy-online:" in workflow
    assert "github.event_name == 'workflow_dispatch'" in workflow
    assert "refs/heads/feature/all-online-cloud" in workflow
    assert 'modal deploy -m cloud.modal_app' in workflow
    assert "MODAL_TOKEN_ID" in workflow
    assert "MIDI_MP4_APP_PASSWORD" in workflow
