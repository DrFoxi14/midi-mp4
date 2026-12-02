# MIDI-MP4 Online — deployment guide

MIDI-MP4 Online is designed to be used from a browser. The browser uploads the score and receives progress/results; MuseScore, OpenUtau Core/DiffSinger, Verovio, Chromium and FFmpeg run in the hosted container. No desktop application, Python environment, MuseScore installation or OpenUtau installation is required on the user's laptop.

## Current cloud architecture

- **Modal web function** hosts the FastAPI application and serves the browser UI over HTTPS.
- **OpenUtau Core sidecar** runs in the same container and listens only on `127.0.0.1:5040`. It is never exposed as a public service. The Python API uses a private API key to communicate with it.
- **Persistent Modal Volume** is mounted at `/data`. Score files, MusicXML, metadata, generated WAV stems, uploaded voicebanks, job result manifests and video ZIPs are stored there.
- **MuseScore Studio 4.7.7** is installed in the container for MSCZ-to-MusicXML conversion.
- **Verovio + Playwright Chromium + FFmpeg** render synchronized score videos.
- The initial OpenUtau worker is CPU-based. This avoids requiring a GPU at launch, but DiffSinger rendering may be slower than a GPU-backed deployment.

The Modal function is deliberately constrained to one container so that only one container writes to the persistent volume at a time. Completed job records are stored alongside their output files and can be restored after a container restart.

## Before deployment

The repository owner needs:
1. A Modal account/workspace with billing enabled.
2. Admin access to the GitHub repository to add Actions secrets.
3. Voicebank archives that the owner is legally allowed to use. MIDI-MP4 does not redistribute voicebanks or model weights.

Cloud compute and persistent storage can incur provider charges. The deployment workflow is manual; do not activate it until the account owner has reviewed the provider's current pricing and approved the spending limits. For a minor's account or a family-managed account, a parent or account holder must approve the paid service.

## GitHub Actions secrets

In GitHub, open **Settings → Secrets and variables → Actions → New repository secret** and add the following values:

| Secret name | Purpose |
| --- | --- |
| `MODAL_TOKEN_ID` | Modal API token ID |
| `MODAL_TOKEN_SECRET` | Matching Modal API token secret |
| `MIDI_MP4_APP_PASSWORD` | Private website password; at least 16 characters |
| `MIDI_MP4_SESSION_SECRET` | Random signing secret; at least 32 characters |
| `MIDI_MP4_OPENUTAU_API_KEY` | Private sidecar API key; at least 32 characters |

Use unique secrets generated for this application. Do not paste passwords or API keys into source files, commits, issues, or chat messages. The deploy workflow creates/rotates the Modal Secret named `midi-mp4-online` from the GitHub secrets at deployment time.

## Deploy from GitHub

1. Open the `feature/all-online-cloud` branch and confirm the cloud changes have been reviewed.
2. Add the five Actions secrets above.
3. Open **Actions → Deploy MIDI-MP4 Online → Run workflow** and select `feature/all-online-cloud`.
4. Watch the build/deploy logs. The Modal CLI prints the HTTPS address of the deployed app.
5. Open that HTTPS address in any browser and sign in with `MIDI_MP4_APP_PASSWORD`.

Nothing needs to be installed or run on the laptop to use the hosted app after deployment. All file transfers and rendering jobs are initiated in the browser.

## Voicebank upload

The vocal section accepts a ZIP archive from the browser and uploads it in 8 MB chunks. The server:
- limits compressed input to 2 GB and expanded data to 4 GB;
- rejects path traversal, symbolic links, duplicate paths and malformed ZIPs;
- checks for DiffSinger bank metadata (`character.txt` or `character.yaml`, `dsconfig.yaml`, and `dsdur/dsconfig.yaml`);
- places the bank under the persistent OpenUtau Singer directory;
- restarts the private OpenUtau Core sidecar and refreshes the available singer list.

Only upload a bank if its license permits your intended use. The project does not ship third-party singers, acoustic models or vocoders.

## Supported features and current limitations

**Available in the cloud image:** MSCZ, MusicXML, MXL and MIDI import; score inspection; Romanian lyric-to-USTX preparation; individual DiffSinger part rendering; audio rendering; separate SATB video exports; ZIP packaging; persistent score library; per-score annotations; cloud-synced concert setlists; per-score base/video/audio mixer profiles; downloadable results.

**Not enabled in this deployment:** PDF/photo OMR import. The existing OMR integration requires an external OMR-SATB engine and model assets that are not packaged in this cloud image. The UI accepts only the supported score formats to avoid advertising that feature.

MIDI files often contain no lyrics. The Romanian singing stage uses lyrics supplied in the score and does not invent them. If a score has no lyric text, add lyrics to the source before expecting sung vocals.

## Security model

- The workspace is password-protected. Login issues a signed, seven-day `HttpOnly`, `Secure`, `SameSite=Strict` cookie.
- Five failed login attempts from the same observed client address trigger a 15-minute lockout.
- Every API route other than the login/session/logout routes requires a valid session.
- The OpenUtau Core API is loopback-only and requires a separate private API key.
- Voicebank ZIP extraction validates archive paths and expanded size before installation.
- This is a **single private workspace**, not a multi-user SaaS product. Anyone who receives the workspace password can access its library.

The Modal volume is persistent. Deleting the deployed app does not necessarily delete the volume; remove the volume from the Modal dashboard only when the owner explicitly intends to erase all stored scores, voicebanks and exports.
