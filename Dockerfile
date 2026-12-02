FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MIDI_MP4_DATA_DIR=/tmp/midi-mp4

WORKDIR /app

# FFmpeg powers MP4/MOV export. Node/npm installs the browser-side OSMD renderer.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    ffmpeg \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m pip install --upgrade pip && python -m pip install -r requirements.txt

COPY package.json ./
RUN npm install --no-audit --no-fund

# The same headless Chromium used by the local video-rendering pipeline.
RUN python -m playwright install --with-deps chromium

COPY . .

RUN mkdir -p /tmp/midi-mp4

EXPOSE 10000

# One worker is intentional: score and video-job state is currently in memory.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1"]
