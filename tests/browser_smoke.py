#!/usr/bin/env python3
"""Real-browser smoke test for the static MIDI-MP4 app.

Build the site into _site first, then run this script. It checks that the
SATB demo loads, Web Audio produces a non-silent signal, and MediaRecorder
creates a non-empty playable video blob.
"""
from __future__ import annotations

import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


ROOT = Path(os.environ.get("BROWSER_SITE_DIR", "_site")).resolve()
if not (ROOT / "index.html").is_file():
    raise SystemExit(f"Browser build not found at {ROOT}. Run npm run build:browser first.")


class QuietHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, _format, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
url = f"http://127.0.0.1:{server.server_address[1]}/"
failures: list[str] = []

try:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--autoplay-policy=no-user-gesture-required",
                "--use-fake-device-for-media-stream",
            ],
        )
        page = browser.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(url, wait_until="networkidle")
        page.locator("#load-demo").click()
        page.wait_for_function(
            """() => {
              const panel = document.querySelector('#score-panel');
              const diagnostics = window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.();
              return panel && !panel.hidden && diagnostics?.scoreLoaded && diagnostics.noteCount === 16
                && diagnostics.systemCount >= 2 && diagnostics.measureCount === 4 && diagnostics.lyricCount >= 16;
            }""",
            timeout=10_000,
        )

        page.locator('[data-voice-preset="Alto"]').click()
        selected = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.().selectedVoices")
        if selected != ["Alto"]:
            failures.append("Solo Alto preset did not isolate the Alto voice: " + repr(selected))
        page.locator('[data-voice-preset="all"]').click()
        selected = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.().selectedVoices")
        if len(selected or []) != 4:
            failures.append("Full choir preset did not select all four voices: " + repr(selected))
        color_counts = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.().voiceColorCounts")
        if not color_counts or any(color_counts.get(voice, 0) < 4 for voice in ["Soprano", "Alto", "Tenor", "Bass"]):
            failures.append("Score notes were not color-mapped for all SATB voices: " + repr(color_counts))

        mixer_values = {"Soprano": 65, "Alto": 82, "Tenor": 120, "Bass": 0}
        for voice, value in mixer_values.items():
            page.locator(f'[data-voice-volume="{voice}"]').evaluate(
                "(input, nextValue) => { input.value = String(nextValue); input.dispatchEvent(new Event('input', {bubbles: true})); }",
                value,
            )
        displayed = page.evaluate("""() => Object.fromEntries(
            [...document.querySelectorAll('[data-voice-volume]')].map((input) => [
                input.dataset.voiceVolume, input.closest('.mixer-channel')?.querySelector('output')?.textContent
            ])
        )""")
        expected_displayed = {voice: f"{value}%" for voice, value in mixer_values.items()}
        if displayed != expected_displayed:
            failures.append("Per-voice mixer labels did not follow their sliders: " + repr(displayed))

        page.locator("#metronome-enabled").check()
        page.locator("#preview-button").click()
        metronome_ticks = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.().metronomeTickCount")
        if not metronome_ticks or metronome_ticks < 16:
            failures.append("Metronome did not schedule all 16 quarter-note beats: " + repr(metronome_ticks))
        try:
            page.wait_for_function(
                """() => {
                  const lyric = document.querySelector('#lyric-now');
                  const measure = document.querySelector('#measure-now');
                  return lyric && !lyric.classList.contains('lyric-empty')
                    && lyric.textContent.includes('Al')
                    && measure && measure.textContent.includes('Măsura 1')
                    && measure.textContent.includes('Bătaia 1/4');
                }""",
                timeout=5_000,
            )
        except PlaywrightTimeoutError:
            cue = page.evaluate("""() => ({
              lyric: document.querySelector('#lyric-now')?.textContent,
              measure: document.querySelector('#measure-now')?.textContent,
              diagnostics: window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.()
            })""")
            failures.append("Live lyric/measure cue was not shown: " + repr(cue))
        try:
            page.wait_for_function(
                """() => {
                  const d = window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.();
                  return d && d.audioContextState === 'running'
                    && d.activeAudioNodes > 0 && d.audioRms > 0.0005;
                }""",
                timeout=5_000,
            )
        except PlaywrightTimeoutError:
            diagnostics = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.()")
            failures.append("Preview audio stayed silent or AudioContext did not run: " + repr(diagnostics))

        mixer_diagnostics = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.()")
        if mixer_diagnostics.get("voiceLevels") != mixer_values:
            failures.append("Preview did not expose the selected SATB mixer levels: " + repr(mixer_diagnostics))
        if mixer_diagnostics.get("voiceGainNodeCount") != 4:
            failures.append("Preview did not route audio through four independent voice gains: " + repr(mixer_diagnostics))
        if any(mixer_diagnostics.get("scheduledVoiceCounts", {}).get(voice, 0) <= 0 for voice in mixer_values):
            failures.append("Not all four choir voices were scheduled through the mixer: " + repr(mixer_diagnostics))

        # Change a channel while playback is active; its gain node must update without restarting.
        page.locator('[data-voice-volume="Bass"]').evaluate(
            "(input) => { input.value = '55'; input.dispatchEvent(new Event('input', {bubbles: true})); }"
        )
        live_mix = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.()")
        if live_mix.get("appliedVoiceLevels", {}).get("Bass") != 55:
            failures.append("Live fader movement did not update the active Bass channel: " + repr(live_mix))

        page.locator("#pause-button").click()
        page.locator("#export-video").click()
        try:
            page.wait_for_function(
                """() => {
                  const link = document.querySelector('#video-download');
                  return link && !link.hidden && link.href.startsWith('blob:');
                }""",
                timeout=35_000,
            )
            video = page.evaluate(
                """async () => {
                  const link = document.querySelector('#video-download');
                  const response = await fetch(link.href);
                  const blob = await response.blob();
                  return {size: blob.size, type: blob.type, filename: link.download};
                }"""
            )
            if video["size"] < 1000:
                failures.append("Video blob is unexpectedly small: " + repr(video))
            if not (video["type"].startswith("video/mp4") or video["type"].startswith("video/webm")):
                failures.append("Unexpected video MIME type: " + repr(video))
            diagnostics = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.()")
            if len(set(diagnostics.get("videoSystemTrace", []))) < 2:
                failures.append("Video did not follow more than one score system: " + repr(diagnostics))
            if not page.locator("#video-preview").is_visible():
                failures.append("Generated choir video preview is not visible in the page.")
        except PlaywrightTimeoutError:
            status = page.locator("#video-status").inner_text()
            error = page.locator("#error-banner").inner_text() if page.locator("#error-banner").is_visible() else ""
            failures.append(f"Video export did not create a downloadable blob. Status={status!r}; error={error!r}")

        page.locator("#reset-voice-mix").click()
        reset_levels = page.evaluate("window.__MIDI_MP4_DIAGNOSTICS__?.snapshot?.().voiceLevels")
        if reset_levels != {voice: 100 for voice in ["Soprano", "Alto", "Tenor", "Bass"]}:
            failures.append("Reset mixer did not restore all channels to 100%: " + repr(reset_levels))

        if page_errors:
            failures.append("Browser page errors: " + "; ".join(page_errors))

        browser.close()
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)

if failures:
    print("BROWSER SMOKE TEST FAILED")
    for failure in failures:
        print(" - " + failure)
    raise SystemExit(1)

print("BROWSER SMOKE TEST PASSED: SATB two-system demo loaded, all four/solo presets worked, the four independent mixer channels routed preview/video audio and updated live, lyric/beat cues updated, Web Audio was non-silent, and the video followed both systems.")
