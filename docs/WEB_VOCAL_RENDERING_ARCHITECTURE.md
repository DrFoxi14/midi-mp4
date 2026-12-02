# MIDI-MP4 Online — selected cloud vocal-rendering architecture

This document describes the active implementation on `feature/all-online-cloud`. The older hosted-GPU proposal below is historical and is not the selected design.

## Runtime

- A private Modal web function hosts the FastAPI application and serves the browser interface over HTTPS.
- The browser uploads MSCZ, MusicXML, MXL or MIDI files to the authenticated workspace. MuseScore Studio normalizes MSCZ; the application parses the resulting MusicXML and prepares independent score parts.
- A private OpenUtau Core API sidecar runs inside the same container on `127.0.0.1:5040`. It is not exposed as a public service. The FastAPI application authenticates to it with a separate API key.
- OpenUtau Core/DiffSinger produces one WAV stem per SATB part. Romanian USTX generation maps lyric syllables to singer phoneme inventories and records approximations in an alignment report.
- Verovio produces the animated score layout; Playwright Chromium renders frames; FFmpeg encodes the synchronized MP4/MOV output. One video is generated for each detected voice and bundled in a ZIP.
- Scores, normalized MusicXML, uploaded voicebanks, generated stems, job manifests and exports live on a persistent Modal Volume mounted at `/data`.

## Isolation and access

The hosted workspace uses a password-protected session. The OpenUtau API remains loopback-only and requires its own secret. Voicebank uploads are validated before extraction and installation. This deployment is a single private workspace, not a multi-tenant SaaS service.

## Operational constraints

- The initial OpenUtau worker is CPU-based. DiffSinger inference may be slow for long or dense scores; a GPU-backed worker is a later optimization.
- MIDI files frequently lack lyrics. The application does not invent them; add lyric text to the source score before requesting sung vocals.
- No third-party voicebanks, acoustic models or vocoders are bundled. The operator must upload assets whose license permits the intended use.
- PDF/photo OMR is not enabled in the cloud image because the external OMR-SATB engine and model assets are not packaged.
- The container image build and automated tests have passed, but the live Modal deployment and a real licensed voicebank audition remain outstanding. A successful mocked render test does not establish natural Romanian pronunciation or musical quality.

See [CLOUD_DEPLOYMENT.md](CLOUD_DEPLOYMENT.md) for deployment steps, required secrets, billing considerations and security details.
