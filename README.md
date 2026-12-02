# MIDI-MP4 — Online SATB workstation

Browser-first SATB workstation for importing scores, inspecting notation, generating separate MIDI tracks, rendering Romanian DiffSinger vocals and exporting synchronized score videos in the cloud.

**Cloud deployment status: browser studio published; cardless online rendering is in development.** The app must not require a credit card, subscription, paid trial or billing activation. The previous Modal deployment path has been removed. The target design uses GitHub's free standard runners on this public repository for temporary CPU rendering, with Cloudflare Workers/KV Free as a lightweight job coordinator. The runner is not an always-on server; jobs start on demand, use CPU-only DiffSinger, and results are temporary. The full cardless upload, encryption, orchestration and download workflow is not yet implemented or production-ready.

## Privacy model

- Raw score files must never be committed to this public repository or placed in public build artifacts. The planned job transport uses browser-side encryption, temporary chunk storage in Workers KV, and encrypted result artifacts.
- The Worker is only an authenticated coordinator; all score conversion, DiffSinger, audio and video processing runs on the ephemeral GitHub-hosted runner.
- No R2, Modal, paid GPU, paid plan, paid container or billing activation is part of the target design.
- Voicebanks are supplied by the workspace owner under licenses that permit the intended use; this repository does not redistribute voicebanks or model weights.
- The public repository requires end-to-end encryption for job inputs and outputs. The implementation and security tests are still outstanding; do not use it for private scores until those checks pass.

## Cardless cloud rendering architecture

The previous Modal + persistent-volume design is discontinued. The replacement design is documented in [docs/CLOUD_DEPLOYMENT.md](docs/CLOUD_DEPLOYMENT.md): GitHub's standard public runners perform temporary CPU rendering, while a Cloudflare Worker and Workers KV Free coordinate encrypted jobs. This is an on-demand job runner, not a persistent web server.

The older local launch scripts and [local rendering notes](docs/LOCAL_RENDERING_ARCHITECTURE.md) are retained for contributors and regression testing; they are not required for hosted use.

## Hosted use

The published GitHub Pages Browser Studio is available at [drfoxi14.github.io/midi-mp4](https://drfoxi14.github.io/midi-mp4/). It currently runs the browser-only MusicXML workflow; it does not yet invoke the hosted DiffSinger/video job runner. The cardless job pipeline is still being implemented. No card or paid subscription should be added to enable it.

## Local development for contributors only (not required for hosted use)

**Recommended: use Git so updating later is one command.** Open Terminal and paste this block once. It clones the current development branch into `~/midi-mp4`, then launches the app:

```bash
if [ -d "$HOME/midi-mp4/.git" ]; then
  git -C "$HOME/midi-mp4" switch feature/conductor-volume-mixer && git -C "$HOME/midi-mp4" pull --ff-only
else
  git clone --branch feature/conductor-volume-mixer https://github.com/DrFoxi14/midi-mp4.git "$HOME/midi-mp4"
fi
cd "$HOME/midi-mp4" && chmod +x run-macos.command && ./run-macos.command
```

**Next time you want the latest version**, stop the running server with `Ctrl+C` in its Terminal window, then paste:

```bash
git -C "$HOME/midi-mp4" pull --ff-only
cd "$HOME/midi-mp4" && ./run-macos.command
```

This updates the source code without re-downloading the whole ZIP manually. Keep your score files and exports backed up separately. These commands follow the `feature/conductor-volume-mixer` development branch; it can change while features are being tested. If a pull cannot fast-forward, stop and inspect local changes rather than forcing the update.

If you already run a ZIP copy from `~/midi-mp4-download/midi-mp4-feature-romanian-singing`, this Git-based setup creates a separate copy in `~/midi-mp4`; it does not overwrite the ZIP copy.

## Quick launch on macOS

After cloning the repository, double-click `run-macos.command` in Finder or run `./run-macos.command` in Terminal. The launcher creates a Python virtual environment, installs project dependencies when needed, installs the local browser renderer and Playwright Chromium, starts the local server, waits for its health endpoint, and then opens the interface at `http://127.0.0.1:8765`. Keep the Terminal window open while using the app.

The launcher does not install Homebrew, FFmpeg, or MuseScore automatically. Without FFmpeg the video export remains unavailable, while import/MIDI/preview can still work. A first-time setup needs an internet connection to download open-source packages and Chromium; score processing and media generation remain on the local machine.

## Guided workflow and video mix preview

The web interface now guides the user through four stages:

1. **Import the score** (MSCZ, MusicXML, MXL, MIDI `.mid`/`.midi`; PDF/image only when OMR-SATB is configured). MIDI imports can lack lyrics and engraved notation layout; reliable SATB splitting requires a separate MIDI track per voice.
2. **Check and mix**: inspect the score, set tempo, listen to the preview and adjust each part's fader. The fader value is a linear user level: 0% mutes a part, 50% halves its level, and 100% is the normal level.
3. **Romanian singing**: choose a local female and male DiffSinger singer, generate a Romanian USTX project from the MusicXML lyrics, render the vocal WAV tracks in OpenUtau, then use MIDI-MP4's automatic local export import or upload WAV/ZIP files manually. Parts without an imported stem use the local synthesized fallback.
4. **Preview and export video**: choose a lead voice and either *selected voice only* or *lead + accompaniment*. When a single voice is selected, changing the voice no longer resets the accompaniment mode. Use **Listen to the video mix** before rendering: it generates the same local audio route and fader settings as the video export, so the mix can be checked before spending time on a render. The **Generate all videos per voice** action creates one ZIP with one isolated-part MP4/MOV for each detected voice. Each video uses an imported singing WAV when available; the ZIP manifest clearly identifies when a part had to fall back to the instrumental synth. The render runs as a background job with per-voice progress, and the ZIP remains available for redownload.

In lead + accompaniment mode, the selected lead is kept in front and the remaining parts are quieter, but not intentionally muted. The exact balance still depends on the source vocal stems, synthesis timbre and fader settings; always audition the preview before the final export.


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

## Romanian choir singing (beta)

MIDI-MP4 reads lyric text and syllabic metadata from MusicXML and can create a native OpenUtau `.ustx` project with four separate SATB tracks. The local singer scanner checks the standard OpenUtau Singer folders and the configured Additional Singer Path from `prefs.json`. You can also set `MIDI_MP4_OPENUTAU_SINGERS` to a Singer root.

In the “Voci realiste” stage:

1. Select a female DiffSinger voicebank for Soprano/Alto and a male voicebank for Tenor/Bass.
2. Choose **Generează și deschide în OpenUtau**. MIDI-MP4 creates the USTX project locally and best-effort opens it in the installed desktop application. If the app cannot be launched, the USTX remains downloadable. You can still download the complete project ZIP.
3. Inspect the phonemes and render each track to WAV in OpenUtau using **File → Export Audio → Export wav Files**. OpenUtau writes per-track files into the project's `Export/` directory; the names include the USTX filename and track name.
4. Return to MIDI-MP4 and choose **Importă automat WAV-urile din OpenUtau**. It finds the matching local WAVs, validates them, and imports the available S/A/T/B stems together. Missing parts continue to use the local synth fallback. Manual WAV/ZIP import remains available.
5. Download the generated **Romanian lyric alignment JSON** to inspect every note's onset, duration, syllable, phonemes, melisma/pause classification, and seconds computed across tempo changes.

### Lyric-to-note timing

The project uses 480 USTX ticks per quarter note. A whole note in 4/4 therefore stays 1920 ticks long. A syllable is assigned to the note carrying its MusicXML lyric. A directly contiguous lyricless note is marked `+~` to extend that syllable; a rest or timing gap ends the extension. The `+~` behavior is part of OpenUtau's DiffSinger phonemizer, not a MIDI-MP4-only convention. See the [OpenUtau phonemizer documentation](https://openutau.com/Phonemizers/).

A note's complete duration belongs to the syllable, but its consonants and vowels are articulated according to the singer's phoneme-duration model. The system must not merely stretch the last written character across the full note. Tempo changes are converted into precise seconds in the alignment report.

The Romanian grapheme-to-phoneme pass is deterministic and rule-based. When a selected singer is a NeoDIVA Multi-Dict voicebank with the Romanian `ro/` inventory, MIDI-MP4 emits native Romanian phoneme tokens (including `ro/ax`, `ro/ux`, `ro/sh`, `ro/ts`, `ro/ch`, `ro/dg`, `ro/ea`, `ro/eo`, and `ro/oa`) and does not fall back to English ARPAbet. For other DiffSinger banks it can build an approximate cross-language project and records the substitutions. It rejects a syllable when the selected singer does not expose the required phones.

**Important quality boundary:** the repository does not bundle a Romanian-trained DiffSinger model, singer voicebank, or vocoder. Automatic per-voice WAV rendering is available when the separate local OpenUtau Core API service, compatible DiffSinger voicebanks and their renderers are installed and running. Without that service, MIDI-MP4 keeps the desktop OpenUtau handoff and manual WAV import. Listen to the rendered stems and check the alignment report before the final MP4.



## Automated Romanian singing (optional local OpenUtau Core API)

MIDI-MP4 can render each generated SATB USTX part to a separate PCM WAV through the companion **OpenUtau Core API**. When the local service is running and female/male DiffSinger banks are selected, the final **Generează voci umane + toate videoclipurile** action checks the existing stems and automatically renders any missing, stale or wrong-tempo voices before creating the four separate videos. Existing valid WAVs are preserved. You can also use **Generează automat vocile WAV** on its own; MIDI-MP4 renders each required track, validates the WAVs and imports the vocal stems atomically.

The companion API is a separate project and is not bundled into this repository. It currently targets .NET 8, so it requires the .NET 8 SDK and ASP.NET Core 8 runtime, the OpenUtau Core submodule, the same local DiffSinger voicebanks, and the required DiffSinger renderers/vocoders. On macOS with Homebrew, install the matching SDK with `brew install --cask dotnet-sdk@8`. .NET 8 is out of support as of November 10, 2026; the companion API should be upgraded to a supported target framework before any network-facing deployment. The launcher binds to `127.0.0.1` only. One way to prepare it is:

~~~bash
chmod +x ./run-openutau-api.command
./run-openutau-api.command
~~~

Run this script in a second Terminal window and leave it open while using MIDI-MP4. It checks out the companion API at the inspected commit `d495ce6` and initializes its OpenUtau Core submodule. The MIDI-MP4 client checks the DiffSinger singer-discovery endpoint and confirms that the API advertises the `DIFFSINGER` renderer before enabling automatic rendering. Both programs should run as the same macOS user and use the same OpenUtau Singer folders (including the `AdditionalSingerPath` in `prefs.json`); the singer IDs are relative paths inside those folders. The default endpoint is http://127.0.0.1:5040.

Optional environment variables for the MIDI-MP4 process:

~~~bash
export MIDI_MP4_OPENUTAU_API_URL="http://127.0.0.1:5040"
# The companion service always binds to 127.0.0.1:5040.
# Only if the companion API has authentication enabled:
export MIDI_MP4_OPENUTAU_API_KEY="your-local-api-key"
# Remote hosts are rejected by default. Enable only when you explicitly accept
# sending the USTX project and score content to that remote service:
export MIDI_MP4_OPENUTAU_API_ALLOW_REMOTE="true"
export MIDI_MP4_OPENUTAU_API_TIMEOUT_SECONDS="1800"
~~~

The API URL is restricted to loopback addresses by default. MIDI-MP4 does not install voicebanks or model weights, does not claim that a missing DiffSinger renderer is available, and preserves the generated USTX project if a render fails so the manual OpenUtau workflow remains possible. Verify the resulting audio by listening before publishing; phoneme mapping and a successful HTTP render do not prove natural pronunciation or musical quality.

## Optional OMR-SATB import (PDF, scan or photo)

To import a scanned score or a phone photo directly, configure the separate local OMR-SATB repository. The app does not bundle its model weights:

```bash
export OMR_SATB_DIR="/absolute/path/to/omr-satb/omr"
# Optional: Python environment where OMR-SATB's dependencies are installed
export OMR_SATB_PYTHON="/absolute/path/to/omr-venv/bin/python"
```

The OMR folder must contain `piesa.py`, `step21_musicxml.py`, `pixnet.pt`, `symbols.pkl`, and `music_prior.pkl`. Use the Python environment with OMR-SATB's own requirements and assets. The health endpoint reports whether the app can locate the local model assets. PDF/photo import calls this local pipeline, then opens its MusicXML output in MIDI-MP4. The conversion can take several minutes per page; incomplete OMR runs are rejected rather than silently treated as complete scores.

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

The suite checks tempo scaling, tempo changes, MIDI track separation, tied-note merging, SATB mapping, per-voice mixer levels and validation, a minimal four-part MusicXML fixture, video timeline helpers, and API-level consent/voice validation. It also verifies one isolated video per detected voice, the audio-source manifest, and the explicit engraving-consent gate. When the full local video toolchain is available, it also renders the tiny SATB fixture to an actual MP4 and verifies the output. This is a build smoke test, not proof of correctness for a broad library of real choral scores.

## Implemented
- Generate a single ZIP containing one isolated MP4/MOV for every detected voice. The manifest distinguishes imported singing WAVs from the instrumental synth fallback. The render runs as a background job with progress and retained local downloads.

- Import MusicXML `.musicxml`, `.xml`, compressed MusicXML `.mxl`, MIDI `.mid`/`.midi`, and MuseScore `.mscz`. MSCZ is converted with the local MuseScore CLI; MIDI is parsed with music21 and normalized to MusicXML. When OMR-SATB is configured locally, also import PDF scans and image files through its PDF/photo-to-MusicXML pipeline.
- Parse notes, rests, durations, pitches, ties, measures and tempo-mark positions with music21.
- Record original part order and apply SATB-name detection with an order-based fallback for common four-part exports.
- Generate multitrack MIDI with independent Soprano, Alto, Tenor and Bass tracks; download the full file or individual voice files.
- Change reference tempo while preserving tempo ratios. Example: original markings 60 and 90 BPM become 80 and 120 BPM at reference 80.
- Generate an offline piano-inspired WAV preview with selectable parts and a global offset. An optional sampled-piano backend uses local FluidSynth plus an existing local SF2/SF3 SoundFont; without that configuration it explicitly falls back to synthesized audio.
- Export a full SATB mix, an isolated part, or a foreground voice with accompaniment as local WAV or MP3; export a standalone ZIP with a full mix and separate tracks.
- Read lyric text and syllabic metadata from MusicXML; generate a Romanian SATB USTX project with per-track female/male DiffSinger singer assignment and phonetic hints based on each singer's available phoneme inventory. The ZIP also includes source MusicXML, full/per-voice MIDI and a phoneme-approximation report.
- Import a single rendered PCM vocal WAV or a ZIP of multiple named WAV stems in one atomic operation. Preview, audio/video exports and rehearsal packs then use the imported sung parts while missing parts use the local synth fallback.
- Adjust each choir part's playback level independently (0–100%) in the conductor mixer; mixer levels persist per saved score and are restored when reopened. The same mix is applied to generated WAV previews and exported video audio.
- Run non-destructive preflight checks for practical vocal range, large melodic leaps, voice crossings, and missing parts. If the score came through OMR-SATB, surface its low-confidence notes and Music Intelligence suspicions, with a link to the full analysis report.
- Analyze a recorded, isolated singer from a local PCM WAV and compare estimated fundamental pitch against the selected score part. The report marks notes in tolerance, sharp/flat deviations, unclear samples, and overlapping-note events it skipped.
- Define measure-range rehearsal loops, use a 1- or 2-bar count-in, and optionally raise/lower reference tempo in steps on each repetition.
- Save conductor notes to measures, tagged by voice and rehearsal topic. Notes are persisted locally beside the score.
- Create a rehearsal-pack ZIP with MusicXML, full-score and per-voice MIDI/WAV, offline HTML pages for individual singers, conductor annotations, and the preflight report. An optional checkbox renders an MP4 for the full score and each voice.
- Maintain a concert setlist with ordering controls and current/next piece display, persistent current selection, and optional auto-advance when a setlist item finishes. The UI distinguishes the selected item from the item actually playing. Browse the saved-score library from the interface, reopen a persisted score after app/browser restarts, and delete an old or damaged local record safely. The setlist and auto-advance preference stay in browser local storage.
- Render MusicXML locally with OpenSheetMusicDisplay in the browser.
- Render MP4/MOV using Verovio SVG engraving, note-event highlights, a moving vertical cursor, the adjacent-system viewport, a synthesized WAV track, and local FFmpeg H.264/AAC encoding.
- Select a full-score video or an individual voice, resolution (1080p/4K), container (MP4/MOV), and isolated/accompaniment preview mode.
- Run video renders as local background jobs with progress and a download endpoint. The renderer lays out measures on a continuous horizontal strip and streams RGB frames directly to FFmpeg instead of writing a separate PNG file for every output frame.

## Known limitations

- MIDI input carries note/timing events, not guaranteed lyrics or page layout. For reliable SATB separation, the MIDI should contain one track per voice.

- **Video engraving is produced by Verovio.** It may look different from the original MuseScore page layout; exact layout preservation has not been claimed.
- The current preview is an offline synthesized timbre, not a bundled sampled grand piano or a human-vocal synthesizer. Romanian USTX generation is automated, but no Romanian-trained voicebank, vocoder or headless neural renderer is bundled; OpenUtau performs the WAV rendering. The rule-based G2P pass may approximate Romanian phonemes when the selected singer lacks exact phones. MP3 export requires local FFmpeg with `libmp3lame`; WAV does not. In accompaniment mode the selected part is emphasized.
- PDF/photo recognition is optional and depends on a correctly configured OMR-SATB installation. Its uncertainty report is advisory, not proof that every note was read correctly.
- Preflight warnings are heuristics and do not edit the score. Practical range values vary by singer and voice type; crossings and leaps may be intentional. Recording analysis is limited to one isolated singer/part at a time; it is not live polyphonic choir transcription or a substitute for listening. Timing alignment uses the chosen tempo and a global offset rather than automatic performance alignment.
- Individual video export assumes one notated staff per SATB part, ordered as in the source. Unusual grand-staff/condensed layouts may require further mapping.
- Video notation is laid out as one continuous horizontal strip so the cursor can pan across measures in order; very long arrangements can produce a very wide SVG and take longer to render. The current hard duration cap is 20 minutes per export. Each concurrent video job has its own temporary frame/audio directory to avoid cross-job collisions.
- Repeats/navigation signs, transposing-instrument notation, unusual tempo placement, and every MusicXML edge case are not guaranteed to be handled identically to a conductor's performance.
- The cursor's note mapping and rendering have not yet been validated across a broad collection of real SATB arrangements. A tiny synthetic fixture is not sufficient evidence of production readiness.

The application labels unavailable dependencies and export errors explicitly. Check `GET /api/health` for local dependency status.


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



## Remote cloud processing status

The published GitHub Pages Browser Studio remains static and browser-only. The full FastAPI + DiffSinger rendering API is not currently deployed. The old Modal runtime and billing workflow have been removed. The no-card replacement (Cloudflare Workers/KV Free coordinator plus temporary GitHub Actions public runner) is specified in [docs/CLOUD_DEPLOYMENT.md](docs/CLOUD_DEPLOYMENT.md), but its encrypted upload, authenticated job dispatch, runner lifecycle and encrypted result delivery still need implementation and end-to-end verification.

Do not expose the FastAPI port publicly. Until the cardless job pipeline passes its privacy/security tests, use the published static Browser Studio only for its currently supported in-browser MusicXML workflow.

The static Browser Studio can still be published independently through GitHub Pages. It does not call the FastAPI backend and processes the supported MusicXML workflow inside the browser.
