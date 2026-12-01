# MIDI-MP4 — local SATB workstation

Local-first workstation for importing SATB scores, inspecting notation, generating separate MIDI tracks, previewing parts with a local synthesizer, and rendering synchronized score videos.

**Status: active beta, not production-certified.** MIDI generation, the local browser interface, a synthetic piano-like preview, and a first video-rendering pipeline are implemented. Broad validation on real SATB scores and faithful preservation of MuseScore's original engraving are still outstanding.

## Privacy model

- Score files and generated media stay on the machine running the application.
- Normal score-processing and video-rendering jobs do not call cloud APIs or upload scores to an external server.
- The web server binds to `127.0.0.1` by default. Do not expose this development server to a public interface.
- Initial installation downloads open-source packages. Chromium must also be installed for local geometry calculation.

## Requirements

- Python 3.11+
- Node.js/npm (local score display renderer)
- FFmpeg with `libx264` and AAC encoder support (video export)
- Playwright's local Chromium browser (video export)
- MuseScore 4 CLI (optional; necessary for direct `.mscz` import)

## Install and update on macOS (easy mode)

For an easy local install that you can update later without downloading ZIP files, open Terminal and paste this block once. It creates a Git checkout at `~/midi-mp4` using the current development branch and launches the app:

```bash
if [ -d "$HOME/midi-mp4/.git" ]; then
  git -C "$HOME/midi-mp4" switch feature/conductor-volume-mixer && git -C "$HOME/midi-mp4" pull --ff-only
else
  git clone --branch feature/conductor-volume-mixer https://github.com/DrFoxi14/midi-mp4.git "$HOME/midi-mp4"
fi
cd "$HOME/midi-mp4" && chmod +x run-macos.command && ./run-macos.command
```

**To update the app later:** stop the running server with `Ctrl+C` in its Terminal window, then paste:

```bash
git -C "$HOME/midi-mp4" pull --ff-only
cd "$HOME/midi-mp4" && ./run-macos.command
```

This updates the source code in place. If Git says the update cannot be fast-forwarded, stop and inspect local changes rather than forcing it. The commands track `feature/conductor-volume-mixer`, which is a development branch and may change before release. Your existing ZIP-based copy is not overwritten; the Git checkout is separate. Keep scores and exports backed up independently.

## Quick launch on macOS

After cloning the repository, double-click `run-macos.command` in Finder or run `./run-macos.command` in Terminal. The launcher creates a Python virtual environment, installs project dependencies when needed, installs the local browser renderer and Playwright Chromium, starts the local server, waits for its health endpoint, and then opens the interface at `http://127.0.0.1:8765`. Keep the Terminal window open while using the app.

The launcher does not install Homebrew, FFmpeg, or MuseScore automatically. Without FFmpeg the video export remains unavailable, while import/MIDI/preview can still work. A first-time setup needs an internet connection to download open-source packages and Chromium; score processing and media generation remain on the local machine.

## Setup on macOS

From the cloned repository directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
npm install
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Open http://127.0.0.1:8765. Check http://127.0.0.1:8765/api/health for installed video dependencies, including the actual local Chromium binary and FFmpeg H.264/AAC encoders. If FFmpeg is not installed, install it using the package manager you already use on the Mac.

MuseScore 4 CLI is detected on PATH or in its standard macOS application location. If it is unavailable, export the score from MuseScore as MusicXML and import that file.

## Browser-only GitHub Pages build

A static browser client is available in `web/browser/`. It does not call FastAPI, Render, or any remote processing service.

- Import: MusicXML `.musicxml`, `.xml`, and compressed MusicXML `.mxl` (maximum source file size 50 MB).
- Display: OpenSheetMusicDisplay renders the imported score in the browser. The browser build normalizes SATB clefs to treble for Soprano/Alto and bass for Tenor/Bass where the part/staff mapping is unambiguous.
- Voice analysis: the browser parser reads MusicXML part, staff, voice ID, clef, pitch, rests, durations, ties, lyrics, measures and tempo markings. It can split the common two-staff SATB layout into four independent voices.
- Rehearsal presets: select the complete choir or isolate Soprano, Alto, Tenor or Bass with one tap; the same selection controls preview and video audio. Use the SATB mixer for per-voice volume from mute to 150% and independent stereo positioning from full left to full right, including while playback is running. The mix is saved locally per MusicXML score and restored when that score is imported again; it is not uploaded or embedded in the score file.
- Preview: a lightweight synthesized preview runs locally through Web Audio API; the OSMD cursor follows the audio clock. The rehearsal panel displays the active lyric syllable, measure, beat, and measure progress. Four independent SATB volume faders and stereo-pan controls update live and are shared by preview and video audio; the mix is saved locally per score and the MIDI export remains unchanged.
- MIDI: downloads the full ensemble as separate tracks or an individual named voice.
- Choir video: each complete music system is shown as one readable frame, keeping the paired treble/bass staves together. The red guide follows the current notes within that system; the next system enters with a short crossfade. The header identifies the current system, measure and beat; the footer shows selected voices, current lyric syllable and measure progress. A player preview appears before download.
- Video export: browser-native recording combines the score system, moving guide, lyric/beat cues and synthesized audio. It exports MP4 when the browser supports MP4 recording, otherwise WebM. The browser tab must remain open and visible while the real-time recording runs.
- Demo: use **Încarcă demo SATB** to test a two-staff score with Soprano/Alto in treble clef and Tenor/Bass in bass clef, across two systems. The demo includes a short syllabic lyric line. The automated browser test checks solo/full-choir presets, live lyric/beat cues and progression through both systems.
- Not included yet: direct MuseScore `.mscz` import. The browser parser remains a first implementation; unusual notation constructs still need separate validation.

GitHub Actions builds this static client. The site address is `https://drfoxi14.github.io/midi-mp4/`. GitHub Pages uses static hosting only; there is no remote score-processing backend.

## Hosted web test

The FastAPI service can serve the complete interface and processing API from one Render URL. GitHub Pages is also configured as an optional separate frontend.

See [docs/WEB_TEST_DEPLOYMENT.md](docs/WEB_TEST_DEPLOYMENT.md) for deployment steps.

**Web-mode privacy:** in a hosted test, MusicXML files and SoundFonts you upload are sent to the remote server for processing. Use only test material you are allowed to upload. The hosted API uses a shared access key and is not a production multi-user service.

## Optional sampled-piano sound

The default preview is synthesized and needs no extra assets. For a sampled piano, install FluidSynth locally and point the app at a SoundFont file you already have:

```bash
export MIDI_MP4_SOUNDFONT="/absolute/path/to/your-piano.sf2"
# Optional if FluidSynth is not named "fluidsynth" or not on PATH:
export MIDI_MP4_FLUIDSYNTH="/absolute/path/to/fluidsynth"
```

The app accepts local `.sf2` and `.sf3` files through the "Alege SoundFont local" control (max 512 MB), or via `MIDI_MP4_SOUNDFONT`. The uploaded file is posted only to the local API at 127.0.0.1 and saved under the local application data folder; no cloud service is involved. If FluidSynth is missing, the interface says so and keeps the built-in synthesized preview available.

## Tests

```bash
python -m pytest
```

The suite checks tempo scaling, tempo changes, MIDI track separation, tied-note merging, SATB mapping, a minimal four-part MusicXML fixture, video timeline helpers, and API-level consent/voice validation. When the full local video toolchain is available, it also renders the tiny SATB fixture to an actual MP4 and verifies the output. This is a build smoke test, not proof of correctness for a broad library of real choral scores.

## Implemented

- Import MusicXML `.musicxml`, `.xml`, compressed MusicXML `.mxl`, and MuseScore `.mscz` using the local MuseScore CLI for conversion.
- Parse notes, rests, durations, pitches, ties, measures and tempo-mark positions with music21.
- Record original part order and apply SATB-name detection with an order-based fallback for common four-part exports.
- Generate multitrack MIDI with independent Soprano, Alto, Tenor and Bass tracks; download the full file or individual voice files.
- Change reference tempo while preserving tempo ratios. Example: original markings 60 and 90 BPM become 80 and 120 BPM at reference 80.
- Generate an offline piano-inspired WAV preview with selectable parts and a global offset. An optional sampled-piano backend uses local FluidSynth plus an existing local SF2/SF3 SoundFont; without that configuration it explicitly falls back to synthesized audio.
- Render MusicXML locally with OpenSheetMusicDisplay in the browser.
- Render MP4/MOV using Verovio SVG engraving, note-event highlights, a moving vertical cursor, the adjacent-system viewport, a synthesized WAV track, and local FFmpeg H.264/AAC encoding.
- Select a full-score video or an individual voice, resolution (1080p/4K), container (MP4/MOV), and isolated/accompaniment preview mode.
- Run video renders as local background jobs with progress and a download endpoint.

## Known limitations

- **Video engraving is produced by Verovio.** It may look different from the original MuseScore page layout; exact layout preservation has not been claimed.
- The current preview is an offline synthesized timbre, not a bundled sampled grand piano or a human-vocal synthesizer. In accompaniment mode, the selected part is emphasized in the synthetic mix.
- Individual video export assumes one notated staff per SATB part, ordered as in the source. Unusual grand-staff/condensed layouts may require further mapping.
- Very long scores that cannot fit Verovio's single continuous canvas are rejected rather than silently truncated. The current hard duration cap is 20 minutes per export. Each concurrent video job has its own temporary frame/audio directory to avoid cross-job collisions.
- Repeats/navigation signs, transposing-instrument notation, unusual tempo placement, and every MusicXML edge case are not guaranteed to be handled identically to a conductor's performance.
- The cursor's note mapping and rendering have not yet been validated across a broad collection of real SATB arrangements. A tiny synthetic fixture is not sufficient evidence of production readiness.

The application labels unavailable dependencies and export errors explicitly. Check `GET /api/health` for local dependency status.
