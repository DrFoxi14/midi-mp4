# MIDI-MP4 — free proof first, Mac runtime after validation

## Non-negotiable constraint

No credit card, no subscription, no billing activation, no paid trial and no paid cloud provider. Modal and Cloudflare R2 are excluded. We do not need to deploy a permanent cloud service to prove that the rendering pipeline works.

## Phase 1 — free, reproducible proof

The public GitHub Actions runner builds the pinned CPU Docker image and runs `tests/cloud_render_smoke.py` against the repository's public SATB demo score. The smoke test:

1. Imports the MusicXML through the real FastAPI upload endpoint.
2. Confirms all four SATB voices are detected in the correct order.
3. Runs the real video renderer for Soprano, Alto, Tenor and Bass.
4. Packages the four generated MP4 files into one ZIP.
5. Checks every MP4 with FFprobe and confirms it has a playable duration.
6. Publishes the demo ZIP as a public CI artifact for one day, so the output can be inspected.

This is a fixed public test fixture only. It does not accept private user uploads, store personal scores or expose a public rendering API. The public runner is temporary and uses CPU; there is no GPU and no always-on server.

The current automated smoke test intentionally uses the instrumental synth fallback because no DiffSinger voicebank is bundled. It proves score import, SATB separation, synchronized score-video rendering, ZIP packaging and playable MP4 output. It does **not** prove human vocal quality.

## Phase 2 — validate human voices

Human-sounding vocals require a compatible DiffSinger voicebank whose license permits the intended use. No proprietary bank, singer weights or vocoder are bundled in this repository. A real vocal test must use a voicebank supplied by the owner and must confirm:

- the bank is detected by OpenUtau Core;
- Romanian phonemes are supported or approximations are clearly reported;
- each SATB part produces a valid WAV;
- the corresponding video uses the singing WAV rather than instrumental fallback;
- pronunciation, timing, voice quality and mix are acceptable by listening.

No claim of natural Romanian singing is made until this test passes.

## Phase 3 — move the complete renderer to the user's Mac

If the free CI output is good enough, the same pinned rendering stack can be run locally on the user's MacBook. In that arrangement:

- the browser interface connects to a FastAPI service on the Mac;
- MuseScore, OpenUtau Core/DiffSinger, Verovio, Chromium and FFmpeg run locally;
- source scores, voicebanks, stems and exports remain on the Mac;
- no cloud storage, cloud compute, card, subscription or remote service is required;
- the Mac can use its available CPU/RAM for rendering; GPU acceleration is a separate engineering task and must not be assumed for ONNX models without validation.

The existing `run-macos.command` and `run-openutau-api.command` scripts are the starting point. The pinned OpenUtau Core API wrapper is aligned to .NET 10 at launch, and its Linux-specific GPU ONNX package is replaced with the portable ONNX Runtime package. The Mac script therefore requires the .NET 10 SDK and ASP.NET Core Runtime 10. Before calling the Mac setup complete, still verify Python/Node dependencies, MuseScore CLI and DiffSinger ONNX rendering on Apple Silicon. The current Linux container is not itself a native macOS build.

## Current implementation status

- [x] Browser Studio published on GitHub Pages.
- [x] Conductor workstation integrated into `main`.
- [x] Mixer save concurrency issue fixed and covered by tests.
- [x] Paid Modal runtime and deploy workflow removed.
- [x] Public SATB MusicXML fixture available.
- [x] CI workflow builds the pinned CPU runtime and runs a real four-video smoke test.
- [x] Smoke output is retained as a one-day GitHub Actions artifact for inspection.
- [ ] Confirm latest CI run passes the actual four-video container smoke test.
- [ ] Inspect and listen to the generated ZIP artifact.
- [ ] Test a licensed DiffSinger voicebank for genuine human-sounding vocals.
- [ ] Validate the complete native Apple Silicon setup and local launch scripts.

## Important limits

- CI smoke test uses a public fixture, not private uploads.
- CPU rendering may be slow; that is acceptable for the first proof.
- No permanent hosted service is planned.
- The smoke-test ZIP expires after one day, so download it while the workflow artifact is available.
- The user should not upload private scores or voicebanks to this public repository.
