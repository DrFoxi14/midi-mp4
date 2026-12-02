# MIDI-MP4 Online — no-card deployment architecture

## Hard requirements

This project must not require a credit card, a paid plan, billing activation, a paid trial or a spending commitment. Do not configure or deploy Modal, Cloudflare R2, paid Containers, paid GPU workers or any other paid compute/storage provider.

The earlier Modal design is discontinued and its automatic deployment workflow has been removed.

## Selected no-card architecture (implementation in progress)

### 1. Browser interface

GitHub Pages hosts the interface. Users open the web app in a browser; no desktop software, local Python, MuseScore installation or terminal is required.

### 2. Lightweight job coordinator

A Cloudflare Worker on the Workers Free plan accepts authenticated job requests, stores short-lived job metadata and encrypted chunks in Workers KV, and dispatches a GitHub Actions workflow. The Worker does not render audio/video. Workers Free has a published limit of 100,000 requests/day and 10 ms CPU per invocation; Workers KV is included in Free with daily quotas. The coordinator must stay within these limits.

No R2 bucket or R2 subscription is used. R2's setup flow requires adding an R2 subscription, so it is explicitly excluded.

### 3. Ephemeral rendering worker

A standard GitHub-hosted Linux runner on this public repository builds and runs the pinned cloud Docker image. GitHub documents standard runners on public repositories as free and unlimited; the standard Ubuntu runner currently has 4 CPUs, 16 GB RAM and 14 GB SSD. There is no GPU. DiffSinger must therefore use the CPU ONNX runtime and may render slowly.

The runner is temporary and exists only while a job is processing. It is not a permanent web server and has no persistent disk after the workflow ends.

### 4. Privacy and data transport

This repository is public. Consequently, raw score files, raw voicebanks, unencrypted video/audio exports and user secrets must never be committed to Git, attached to public issues, printed in Actions logs or uploaded as readable workflow artifacts.

The intended data path is:
1. The browser encrypts each input file using WebCrypto before upload.
2. Encrypted chunks are stored temporarily in Workers KV (maximum 25 MiB per KV value, 1 GB account storage on Free).
3. The Worker triggers a workflow with a random job ID; no score content or encryption key is sent in workflow inputs.
4. The runner authenticates to the Worker, retrieves the encryption key and encrypted chunks, then decrypts them only in its temporary workspace.
5. The runner renders the score with MuseScore, OpenUtau Core/DiffSinger, Verovio, Chromium and FFmpeg.
6. Outputs are encrypted before being uploaded as GitHub Actions artifacts.
7. The browser downloads the encrypted result through the Worker and decrypts it locally with the job key.
8. Temporary KV chunks and job secrets are deleted after expiration; runner workspaces disappear when the job ends.

This encryption flow is a design requirement, not yet a completed or security-audited implementation. The app must not advertise private cloud rendering until encryption, access control, cleanup and artifact-download tests pass.

## Free-tier limits and user-visible behavior

- No GPU: CPU DiffSinger rendering can be substantially slower than GPU inference.
- GitHub artifacts on a Free account have limited storage; use short retention (one day) and enforce an output-size cap. The user must download the result before it expires.
- Workers Free and KV Free enforce request, CPU, read/write and storage quotas. When a quota is reached, the job must fail closed with a clear message; it must never silently switch to a paid plan.
- A GitHub Actions runner is not an always-on instance. Every render is a queued, on-demand job.
- Persistent multi-score cloud library and permanent file retention are not part of this initial free architecture.
- User-supplied DiffSinger voicebanks are still needed for human-sounding vocals. No proprietary bank or model weights are bundled.

## Current implementation status

- [x] Browser Studio published on GitHub Pages.
- [x] Public-repository CI tests the local workstation and browser app.
- [x] Cloud Docker image builds successfully in GitHub Actions.
- [x] Modal deploy workflow and Modal runtime file removed from the cloud branch.
- [ ] Cloudflare Worker coordinator, Workers KV binding and authenticated job API.
- [ ] Browser-side encrypted chunk upload and encrypted artifact download.
- [ ] GitHub Actions on-demand runner workflow with runner-to-Worker authentication.
- [ ] Runner script that starts OpenUtau Core, imports the score, renders DiffSinger stems and creates the per-voice video ZIP.
- [ ] Output encryption, expiry cleanup, size limits and security tests.
- [ ] End-to-end test from GitHub Pages upload to a real four-voice result.

## References

- [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage): standard runners for public repositories are free.
- [GitHub-hosted runner specifications](https://docs.github.com/en/actions/reference/runners/github-hosted-runners): standard Linux runner resources.
- [Cloudflare Workers limits](https://developers.cloudflare.com/workers/platform/limits/): Workers Free quotas.
- [Cloudflare Workers KV pricing](https://developers.cloudflare.com/kv/platform/pricing/): KV included with Free plan.
- [Cloudflare R2 setup](https://developers.cloudflare.com/r2/get-started/): R2 requires a subscription checkout and is not used.
