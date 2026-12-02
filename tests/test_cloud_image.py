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


def test_paid_modal_runtime_and_deploy_are_removed():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert not (ROOT / "cloud" / "modal_app.py").exists()
    assert "deploy-online:" not in workflow
    assert "modal deploy" not in workflow
    assert "MODAL_TOKEN_ID" not in workflow
    assert "MIDI_MP4_APP_PASSWORD" not in workflow


def test_free_public_runner_builds_and_smoke_tests_real_satb_videos():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    smoke_test = (ROOT / "tests" / "cloud_render_smoke.py").read_text(encoding="utf-8")
    assert "runs-on: ubuntu-latest" in workflow
    assert "docker buildx build --load --file cloud/Dockerfile" in workflow
    assert "tests/cloud_render_smoke.py" in workflow
    assert '["ffprobe", "-v", "error"' in smoke_test
    assert 'expected_voices = ["Soprano", "Alto", "Tenor", "Bass"]' in smoke_test
    assert "instrumental_synth_fallback" in smoke_test



def test_cloud_smoke_script_imports_application_from_container_path():
    smoke_test = (ROOT / "tests" / "cloud_render_smoke.py").read_text(encoding="utf-8")
    assert "import sys" in smoke_test
    assert "sys.path.insert(0, str(ROOT))" in smoke_test
    assert "from app.main import app" in smoke_test


def test_macos_openutau_api_uses_the_same_pinned_dotnet_10_toolchain():
    launcher = (ROOT / "run-openutau-api.command").read_text(encoding="utf-8")
    assert "dotnet-sdk 10" in launcher
    assert "Microsoft.AspNetCore.App 10" in launcher
    assert "<TargetFramework>net10.0</TargetFramework>" in launcher
    assert 'Microsoft.AspNetCore.OpenApi" Version="10.0.15"' in launcher
    assert "Microsoft.ML.OnnxRuntime.Gpu.Linux" in launcher
    assert "Microsoft.ML.OnnxRuntime" in launcher



def test_macos_singing_api_binds_only_to_loopback_and_restores_pinned_sources():
    launcher = (ROOT / "run-openutau-api.command").read_text(encoding="utf-8")
    assert 'API_BIND_URL="http://127.0.0.1:5040"' in launcher
    assert "0.0.0.0" in launcher
    assert "trap restore_project_files EXIT INT TERM" in launcher
    assert 'git -C "$API_DIR/third_party/openutau" checkout --quiet -- OpenUtau.Core/OpenUtau.Core.csproj' in launcher



def test_macos_singing_api_runs_under_shell_trap_for_source_cleanup():
    launcher = (ROOT / "run-openutau-api.command").read_text(encoding="utf-8")
    assert 'dotnet run --project "$PROJECT" --no-restore --urls "$API_BIND_URL"' in launcher
    assert 'exec dotnet run --project "$PROJECT"' not in launcher
