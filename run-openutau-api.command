#!/bin/zsh
set -euo pipefail

API_DIR="$(printenv MIDI_MP4_OPENUTAU_API_DIR || true)"
if [[ -z "$API_DIR" ]]; then API_DIR="$HOME/openutau-api"; fi

API_URL="$(printenv MIDI_MP4_OPENUTAU_API_URL || true)"
if [[ -z "$API_URL" ]]; then API_URL="http://127.0.0.1:5040"; fi

REPO_URL="https://github.com/stuffed-cat/openutau-api.git"
PROJECT="src/OpenUtau.Api/OpenUtau.Api.csproj"

if ! command -v dotnet >/dev/null 2>&1; then
  echo "Nu găsesc .NET SDK 8. Instalează .NET 8 SDK și rulează din nou acest script."
  echo "Pe macOS cu Homebrew: brew install --cask dotnet-sdk"
  exit 1
fi

if ! dotnet --list-sdks | grep -q '^8\.'; then
  echo "Este necesar .NET SDK 8. Instalează-l și rulează din nou."
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "Git nu este disponibil în PATH."
  exit 1
fi

if [[ ! -d "$API_DIR/.git" ]]; then
  echo "Clonez OpenUtau Core API în: $API_DIR"
  git clone --recurse-submodules "$REPO_URL" "$API_DIR"
else
  echo "Verific submodulele OpenUtau Core din: $API_DIR"
  git -C "$API_DIR" submodule update --init --recursive
fi

if [[ ! -f "$API_DIR/$PROJECT" ]]; then
  echo "Nu am găsit proiectul .NET: $API_DIR/$PROJECT"
  echo "Verifică dacă submodulele OpenUtau Core s-au clonat complet."
  exit 1
fi

cd "$API_DIR"
echo "Pornesc OpenUtau Core API pe $API_URL"
echo "Lasă această fereastră deschisă cât timp generezi vocile în MIDI-MP4."
exec dotnet run --project "$PROJECT" --urls "$API_URL"
