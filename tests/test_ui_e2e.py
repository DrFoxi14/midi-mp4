"""Real-browser smoke test for import, local library, audio export and restore."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

import pytest

from app.video import video_dependencies


ROOT = Path(__file__).resolve().parents[1]


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def test_browser_can_import_export_restore_and_delete_local_score(tmp_path: Path):
    deps = video_dependencies()
    if not deps.get("playwright") or not deps.get("chromium"):
        pytest.skip("Playwright Chromium is not installed locally.")

    from playwright.sync_api import sync_playwright

    port = _free_local_port()
    data_root = tmp_path / "local-score-data"
    env = os.environ.copy()
    env["MIDI_MP4_DATA_DIR"] = str(data_root)
    server = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(port),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if server.poll() is not None:
                pytest.fail("The local app server exited before becoming ready.")
            try:
                with urlopen(base_url + "/api/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except (OSError, URLError):
                time.sleep(0.25)
        else:
            pytest.fail("The local app server did not become ready in 30 seconds.")

        browser_errors: list[str] = []
        fixture = ROOT / "tests" / "fixtures" / "satb-tiny.musicxml"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(accept_downloads=True)
            page.on("pageerror", lambda error: browser_errors.append(str(error)))
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#library-count").wait_for(state="visible")
            page.wait_for_function(
                "() => document.querySelector('#library-count')?.textContent === '0 partituri'",
                timeout=15_000,
            )

            page.locator("#file-input").set_input_files(str(fixture))
            page.wait_for_function(
                "() => document.querySelector('#score-title')?.textContent.includes('Mini SATB')",
                timeout=60_000,
            )
            page.wait_for_function(
                "() => document.querySelector('#score-render svg') !== null",
                timeout=60_000,
            )
            page.wait_for_function(
                "() => document.querySelector('#library-count')?.textContent === '1 partitură'",
                timeout=15_000,
            )
            score_id = page.locator("#saved-score-list .saved-score-item").first.get_attribute("data-score-id")
            assert score_id

            # Simulate an OpenUtau "export all tracks as WAV" ZIP and import every stem
            # through the actual browser control before checking audio export.
            import io
            import wave
            import zipfile

            silent_wav_buffer = io.BytesIO()
            with wave.open(silent_wav_buffer, "wb") as wav_writer:
                wav_writer.setnchannels(1)
                wav_writer.setsampwidth(2)
                wav_writer.setframerate(22050)
                wav_writer.writeframes(b"\x00\x00" * 5512)
            vocal_zip_path = tmp_path / "openutau-vocal-stems.zip"
            with zipfile.ZipFile(vocal_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as vocal_zip:
                for vocal_name in ("Soprano", "Alto", "Tenor", "Bass"):
                    vocal_zip.writestr("OpenUtau-" + vocal_name + ".wav", silent_wav_buffer.getvalue())
            page.locator("#vocal-stem-file").set_input_files(str(vocal_zip_path))
            page.locator("#upload-vocal-stem").click()
            page.wait_for_function(
                "() => document.querySelector('#vocal-stem-status')?.textContent.includes('Import vocal în bloc reușit')",
                timeout=20_000,
            )
            vocal_status = page.evaluate(
                "(id) => fetch('/api/scores/' + id + '/vocal-stems').then(response => response.json())",
                score_id,
            )
            assert vocal_status["uploaded_count"] == 4
            assert all(part["uploaded"] for part in vocal_status["voices"])

            soprano_mixer = page.locator('#voice-mixer .voice-volume[data-voice="Soprano"]')
            soprano_mixer.evaluate("(el) => { el.value = '65'; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); }")
            page.wait_for_function(
                "(id) => fetch('/api/scores/' + id + '/mixer-settings/base').then(r => r.json()).then(settings => settings.values?.Soprano === 65)",
                arg=score_id,
                timeout=15_000,
            )
            saved_levels = page.evaluate(
                "(id) => fetch('/api/scores/' + id + '/mixer-settings/base').then(r => r.json()).then(settings => settings.values || {})",
                score_id,
            )
            assert saved_levels["Soprano"] == 65

            # The guided workflow advances in order and selecting a single lead
            # must not silently switch the selected audio mode to isolated.
            assert "Pasul 2 din 4" in page.locator("#workflow-instructions").inner_text()
            page.locator("#continue-step-2").click()
            assert "is-active" in page.locator('[data-workflow-step="2"]').get_attribute("class")
            page.locator("#continue-step-3").click()
            assert "is-active" in page.locator('[data-workflow-step="3"]').get_attribute("class")
            page.locator("#continue-step-4").click()
            assert "is-active" in page.locator('[data-workflow-step="4"]').get_attribute("class")
            page.locator("#video-voice").select_option("Bass")
            assert page.locator("#video-mode").input_value() == "accompaniment"
            mix_description = page.locator("#video-mix-explanation").inner_text()
            assert "Bass (100%)" in mix_description
            assert "Soprano 100%" in mix_description

            # Base, video and audio mixers are independent until copied/pasted.
            page.locator('#voice-mixer .voice-volume[data-voice="Bass"]').evaluate(
                "(el) => { el.value = '50'; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); }"
            )
            page.wait_for_function(
                "(id) => fetch('/api/scores/' + id + '/mixer-settings/base').then(r => r.json()).then(settings => settings.values?.Bass === 50)",
                arg=score_id,
                timeout=15_000,
            )
            base_levels = page.evaluate(
                "(id) => fetch('/api/scores/' + id + '/mixer-settings/base').then(r => r.json()).then(settings => settings.values || {})",
                score_id,
            )
            assert base_levels["Bass"] == 50
            page.locator('#video-voice-mixer button', has_text="Copiază mixul de la Pasul 2").click()
            page.locator('#video-voice-mixer button', has_text="Lipește mixul copiat").click()
            assert page.locator('#video-voice-mixer .voice-volume[data-voice="Bass"]').input_value() == "50"
            page.locator('#video-voice-mixer .voice-volume[data-voice="Bass"]').evaluate(
                "(el) => { el.value = '55'; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); }"
            )
            assert page.locator('#voice-mixer .voice-volume[data-voice="Bass"]').input_value() == "50"
            assert page.locator('#video-voice-mixer .voice-volume[data-voice="Bass"]').input_value() == "55"
            page.locator('#audio-voice-mixer button', has_text="Copiază mixul de la Pasul 2").click()
            page.locator('#audio-voice-mixer button', has_text="Lipește mixul copiat").click()
            assert page.locator('#audio-voice-mixer .voice-volume[data-voice="Bass"]').input_value() == "50"

            for button_id in ("export-audio", "export-audio-pack", "download-vocal-project"):
                assert page.locator("#" + button_id).is_enabled(), f"{button_id} should be enabled after import"

            with page.expect_download(timeout=60_000) as pending_download:
                page.locator("#export-audio").click()
            download = pending_download.value
            assert download.suggested_filename.endswith(".wav")
            downloaded_audio = tmp_path / download.suggested_filename
            download.save_as(downloaded_audio)
            assert downloaded_audio.stat().st_size > 44
            assert downloaded_audio.read_bytes()[:4] == b"RIFF"

            page.locator("#new-score").click()
            assert page.locator("#score-panel").is_hidden()
            # Re-selecting the exact same file must fire another import after reset.
            page.locator("#file-input").set_input_files(str(fixture))
            page.wait_for_function(
                "() => document.querySelector('#library-count')?.textContent === '2 partituri'",
                timeout=15_000,
            )
            page.wait_for_function(
                "() => document.querySelector('#score-render svg') !== null",
                timeout=60_000,
            )
            second_score_id = next(
                row.get_attribute("data-score-id")
                for row in page.locator("#saved-score-list .saved-score-item").all()
                if row.get_attribute("data-score-id") != score_id
            )
            assert second_score_id
            second_score = page.locator(
                '#saved-score-list .saved-score-item[data-score-id="' + second_score_id + '"]'
            )
            page.once("dialog", lambda dialog: dialog.accept())
            second_score.locator(".saved-score-actions button").nth(1).click()
            page.wait_for_function(
                "() => document.querySelector('#library-count')?.textContent === '1 partitură'",
                timeout=15_000,
            )
            assert not (data_root / second_score_id).exists()

            original_score = page.locator(
                '#saved-score-list .saved-score-item[data-score-id="' + score_id + '"]'
            )
            original_score.locator(".saved-score-actions button").first.click()
            page.wait_for_function(
                "() => document.querySelector('#score-title')?.textContent.includes('Mini SATB')",
                timeout=60_000,
            )
            page.wait_for_function(
                "() => document.querySelector('#score-render svg') !== null",
                timeout=60_000,
            )
            page.wait_for_function(
                "() => document.querySelector('#export-audio') && !document.querySelector('#export-audio').disabled",
                timeout=15_000,
            )
            assert page.locator("#export-audio").is_enabled()
            assert page.locator("#upload-vocal-stem").is_enabled()
            assert page.locator("#skip-to-step-4").is_enabled(), "Skipping the optional vocal-stem stage should work after reopening a saved score"
            assert page.locator("#continue-step-2").is_enabled()
            assert page.locator("#continue-step-3").is_enabled()
            assert page.locator("#continue-step-4").is_enabled()
            assert page.locator("#preview-video-mix").is_enabled()
            assert page.locator('#voice-mixer .voice-volume[data-voice="Soprano"]').input_value() == "65"

            page.once("dialog", lambda dialog: dialog.accept())
            page.locator("#saved-score-list .saved-score-actions button").nth(1).click()
            page.wait_for_function(
                "() => document.querySelector('#library-count')?.textContent === '0 partituri'",
                timeout=15_000,
            )
            assert page.evaluate(
                "(id) => fetch('/api/scores/' + id + '/mixer-settings/base').then(response => response.status)",
                score_id,
            ) == 404
            remaining_paths = {path.name for path in data_root.iterdir()}
            assert remaining_paths <= {".concert-settings.json"}
            assert not (data_root / score_id).exists()
            assert browser_errors == [], "Unexpected JavaScript runtime errors: " + "; ".join(browser_errors)
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)
