# MIDI-MP4 web test deployment

This adds a hosted test setup while preserving the existing local-first workflow:

- GitHub Pages serves the existing HTML/CSS/JavaScript interface.
- Render runs the Python FastAPI backend in Docker, including Music21, Verovio, Chromium and FFmpeg.
- The browser connects to the backend URL entered in the **Server de procesare** panel.

## 1. Publish the frontend

After merging this branch into `main`:

1. Open the repository's **Settings → Pages**.
2. Under **Build and deployment → Source**, select **GitHub Actions**.
3. Open **Actions → Deploy MIDI-MP4 web frontend** and confirm the workflow succeeds.

The expected frontend URL is:

`https://drfoxi14.github.io/midi-mp4/`

GitHub Pages only serves the browser interface. It does not run the Python processing engine.

## 2. Deploy the Python API

1. Create or sign in to a Render account and connect GitHub.
2. Choose **New → Blueprint** and select this repository.
3. Render reads `render.yaml` and builds the Dockerfile.
4. When Render prompts for `MIDI_MP4_ACCESS_KEY`, provide a fresh random value. Generate one locally, for example:

   ```bash
   openssl rand -hex 32
   ```

5. Complete the Blueprint creation and wait for the service deployment to succeed.
6. Copy the service URL, for example `https://midi-mp4-api.onrender.com`. Use the exact URL shown by Render, not the example.

The Blueprint configures CORS for `https://drfoxi14.github.io`, requires the access key for processing endpoints, and keeps the secret out of Git.

## 3. Connect the browser

1. Open `https://drfoxi14.github.io/midi-mp4/`.
2. In **Server de procesare**, paste the Render service URL into **URL backend**.
3. Paste the same `MIDI_MP4_ACCESS_KEY` value into **Cheie de acces**.
4. Press **Conectează serverul**.
5. When the status says the backend is connected, import a short MusicXML file and test MIDI/WAV first, then video export.

The browser stores the URL and key in its local storage. Do not enter the key on a shared/public device.

## Important test limitations

- This is a test deployment, not a production service. Do not upload private choir materials, personal data or unpublished scores that you are not comfortable sending to the hosted server.
- In web mode, uploaded MusicXML and generated files are processed on the Render server, not on your Mac.
- The current app keeps score/session and video-job metadata in process memory. Use one server instance and one browser session; a server restart clears active sessions.
- Render's Free web services spin down after 15 minutes without inbound traffic. The next request can take about a minute to wake the service. Files on the Free instance's filesystem are also lost when it spins down or restarts.
- Use short scores and 1080p for initial tests. 4K and long exports are more demanding and may exceed free-instance resources.
- The backend is protected by a shared test key, not individual user accounts. Anyone who has that key can use the test API. Rotate it in Render if it is shared accidentally.
- Do not remove the access-key requirement or widen the CORS allowlist to `*`.

## Local mode remains available

The current `run-macos.command` workflow is unchanged. When the app is served from the local FastAPI server, leave the backend URL blank and the interface connects to the same-origin local API.
