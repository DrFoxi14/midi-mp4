# MIDI-MP4 web test deployment

The fastest web test is to deploy the full FastAPI application to Render. The same service serves both:

- the interface at `/`
- the processing API at `/api/*`

GitHub Pages is an optional second frontend if you specifically want the `github.io` address.

## 1. Deploy the full app to Render

1. Open the Render Dashboard and connect your GitHub account.
2. Choose **New → Blueprint** and select `DrFoxi14/midi-mp4`.
3. Render reads `render.yaml` and builds the Dockerfile.
4. When Render prompts for `MIDI_MP4_ACCESS_KEY`, generate a fresh random value on your Mac:

   ```bash
   openssl rand -hex 32
   ```

5. Paste that value into Render's secret field. Do not commit it to Git or send it in a chat.
6. Complete the Blueprint creation and wait for deployment to succeed.
7. Copy the exact service URL shown by Render.

The Docker image installs Python dependencies, OSMD, Chromium and FFmpeg. It starts FastAPI on Render's assigned port.

## 2. Test the app directly on Render

1. Open the Render service URL itself in your browser. The complete MIDI-MP4 interface is served at the root path.
2. In **Server de procesare**, leave **URL backend** empty.
3. Paste the `MIDI_MP4_ACCESS_KEY` value into **Cheie de acces**.
4. Press **Conectează serverul**.
5. When the status says the backend is connected, import a short MusicXML file. Test the notation view, MIDI download and audio preview first; then try a short 1080p video.

Because the interface and API share the same Render origin, this route does not need cross-origin configuration.

## 3. Optional: publish the same frontend at GitHub Pages

After the Render service is deployed:

1. Open the repository's **Settings → Pages**.
2. Under **Build and deployment → Source**, select **GitHub Actions**.
3. Open **Actions → Deploy MIDI-MP4 web frontend** and run the workflow again if it does not start automatically.
4. Wait for the workflow to finish.

The expected frontend URL is:

`https://drfoxi14.github.io/midi-mp4/`

Then open that address, enter the Render service URL in **URL backend**, enter the same key in **Cheie de acces**, and press **Conectează serverul**. The Render Blueprint already allows the GitHub Pages origin through its CORS configuration.

## Important test limitations

- This is a test deployment, not a production service. Do not upload private choir materials, personal data or unpublished scores that you are not comfortable sending to the hosted server.
- In web mode, uploaded MusicXML and SoundFonts are sent to Render for processing, not processed on your Mac.
- The current app keeps score/session and video-job metadata in process memory. A Render restart or spin-down clears active sessions and jobs.
- Render Free web services have 512 MB RAM and 0.1 CPU, spin down after 15 minutes without incoming traffic, and take about a minute to wake. Their filesystem is ephemeral, so uploaded files disappear on restart or spin-down. This is fine for short experiments, but not reliable storage.
- Chromium + FFmpeg video rendering may exceed the Free service's resources. Start with short scores and 1080p; video rendering is not guaranteed on the Free plan.
- The backend is protected by one shared test key, not individual user accounts. Anyone who has that key can use the test API. Rotate it in Render if it is shared accidentally.
- The browser stores the URL and key in its local storage. Do not enter the key on a shared/public device.
- Do not remove the access-key requirement or widen the CORS allowlist to `*`.

## Local mode remains available

The existing `run-macos.command` workflow is unchanged. When the app is running locally, leave **URL backend** empty and do not enter an access key; the same-origin local API accepts local requests without one.
