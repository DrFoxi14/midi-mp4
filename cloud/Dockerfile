# Reproducible, all-cloud MIDI-MP4 image.
# The pinned OpenUtau HTTP companion targets .NET 8, while its pinned OpenUtau
# Core uses .NET 10. Build both on the supported .NET 10 LTS runtime.
FROM mcr.microsoft.com/dotnet/sdk:10.0-bookworm-slim AS openutau-build

ARG OPENUTAU_API_COMMIT=d495ce6287ce53523d7629258f9c052d9ba06656
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates libfuse2 \
    && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/stuffed-cat/openutau-api.git /src/openutau-api \
    && git -C /src/openutau-api checkout --detach ${OPENUTAU_API_COMMIT} \
    && git -C /src/openutau-api submodule sync --recursive \
    && git -C /src/openutau-api submodule update --init --recursive

# Upgrade the companion wrapper to the .NET 10 target used by its pinned Core
# submodule and align the ASP.NET Core OpenAPI package with that target.
WORKDIR /src/openutau-api
RUN sed -i 's/<TargetFramework>net8.0<\//<TargetFramework>net10.0<\//; s/Microsoft.AspNetCore.OpenApi" Version="8.0.25"/Microsoft.AspNetCore.OpenApi" Version="10.0.15"/' \
    src/OpenUtau.Api/OpenUtau.Api.csproj \
    && sed -i 's/Microsoft.ML.OnnxRuntime.Gpu.Linux/Microsoft.ML.OnnxRuntime/' \
    third_party/openutau/OpenUtau.Core/OpenUtau.Core.csproj \
    && grep -q '<TargetFramework>net10.0</TargetFramework>' src/OpenUtau.Api/OpenUtau.Api.csproj \
    && grep -q 'Microsoft.ML.OnnxRuntime" Version="1.24.4"' third_party/openutau/OpenUtau.Core/OpenUtau.Core.csproj \
    && ! grep -q 'Microsoft.ML.OnnxRuntime.Gpu.Linux' third_party/openutau/OpenUtau.Core/OpenUtau.Core.csproj \
    && dotnet restore src/OpenUtau.Api/OpenUtau.Api.csproj \
    && dotnet publish src/OpenUtau.Api/OpenUtau.Api.csproj -c Release --no-restore -o /opt/openutau

FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DOTNET_ROOT=/usr/share/dotnet \
    PATH="/usr/share/dotnet:/usr/local/bin:$PATH" \
    QT_QPA_PLATFORM=offscreen \
    SDL_AUDIODRIVER=dummy \
    MIDI_MP4_DATA_DIR=/data/midi-mp4 \
    XDG_DATA_HOME=/data/home/.local/share \
    HOME=/data/home

# The ASP.NET Core 10 runtime matches the pinned OpenUtau Core project.
COPY --from=mcr.microsoft.com/dotnet/aspnet:10.0-bookworm-slim /usr/share/dotnet /usr/share/dotnet
COPY --from=mcr.microsoft.com/dotnet/aspnet:10.0-bookworm-slim /usr/bin/dotnet /usr/bin/dotnet

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg git npm \
    fluidsynth timidity libasound2 libasound2-plugins \
    libfuse2 libfontconfig1 libfreetype6 libgdiplus libglib2.0-0 \
    libcairo2 libpango-1.0-0 libgdk-pixbuf-2.0-0 libgomp1 libicu72 \
    libstdc++6 zlib1g fonts-dejavu-core fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# MuseScore CLI is needed to convert .mscz into normalized MusicXML in cloud.
ARG MUSESCORE_VERSION=4.7.7
ARG MUSESCORE_APPIMAGE=MuseScore-Studio-4.7.7.261109195-x86_64.AppImage
ARG MUSESCORE_SHA256=8597105814359676483807ce4c4051eaf439bd723ebccaa9160632f56c05a02d
RUN curl -fsSL "https://github.com/musescore/MuseScore/releases/download/v${MUSESCORE_VERSION}/${MUSESCORE_APPIMAGE}" -o /tmp/musescore.AppImage \
    && echo "${MUSESCORE_SHA256}  /tmp/musescore.AppImage" | sha256sum -c - \
    && chmod +x /tmp/musescore.AppImage \
    && cd /opt && /tmp/musescore.AppImage --appimage-extract >/dev/null \
    && mv /opt/squashfs-root /opt/musescore \
    && ln -s /opt/musescore/AppRun /usr/local/bin/mscore \
    && rm -f /tmp/musescore.AppImage

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt
COPY package.json ./package.json
RUN npm install --no-audit --no-fund
RUN python -m playwright install --with-deps chromium

COPY . /app
COPY --from=openutau-build /opt/openutau /opt/openutau
RUN mkdir -p /data/midi-mp4 /data/home/.local/share/OpenUtau/Singers

EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
