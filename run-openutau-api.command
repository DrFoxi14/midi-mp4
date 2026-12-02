#!/bin/zsh
set -euo pipefail

API_DIR="$(printenv MIDI_MP4_OPENUTAU_API_DIR || true)"
if [[ -z "$API_DIR" ]]; then API_DIR="$HOME/openutau-api"; fi

# Keep the companion service private to this Mac. Do not bind it to 0.0.0.0.
API_BIND_URL="http://127.0.0.1:5040"

REPO_URL="https://github.com/stuffed-cat/openutau-api.git"
API_COMMIT="d495ce6287ce53523d7629258f9c052d9ba06656"
PROJECT="src/OpenUtau.Api/OpenUtau.Api.csproj"

if ! command -v dotnet >/dev/null 2>&1; then
  echo "Nu găsesc .NET SDK 8. Instalează .NET 8 SDK și rulează din nou acest script."
  echo "Pe macOS cu Homebrew: brew install --cask dotnet-sdk@8"
  exit 1
fi

if ! dotnet --list-sdks | grep '^8\.' >/dev/null; then
  echo "Este necesar .NET SDK 8. Instalează-l și rulează din nou."
  echo "Pe macOS cu Homebrew: brew install --cask dotnet-sdk@8"
  exit 1
fi

if ! dotnet --list-runtimes | grep '^Microsoft.AspNetCore.App 8\.' >/dev/null; then
  echo "Nu găsesc ASP.NET Core Runtime 8. Instalează .NET SDK 8 complet și rulează din nou."
  echo "Pe macOS cu Homebrew: brew install --cask dotnet-sdk@8"
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "Git nu este disponibil în PATH."
  exit 1
fi

if [[ ! -d "$API_DIR/.git" ]]; then
  echo "Clonez OpenUtau Core API în: $API_DIR"
  git clone --no-checkout "$REPO_URL" "$API_DIR"
else
  if [[ -n "$(git -C "$API_DIR" status --porcelain)" ]]; then
    echo "Folderul $API_DIR are modificări locale. Nu îl modific automat."
    echo "Salvează sau mută modificările și rulează din nou scriptul."
    exit 1
  fi
  echo "Actualizez referințele repository-ului OpenUtau Core API."
  git -C "$API_DIR" fetch --quiet origin master
fi

echo "Fixez versiunea verificată: $API_COMMIT"
git -C "$API_DIR" checkout --quiet --detach "$API_COMMIT"
git -C "$API_DIR" submodule update --init --recursive

if [[ ! -f "$API_DIR/$PROJECT" ]]; then
  echo "Nu am găsit proiectul .NET: $API_DIR/$PROJECT"
  echo "Verifică dacă submodulele OpenUtau Core s-au clonat complet."
  exit 1
fi

cd "$API_DIR"
echo "Pornesc OpenUtau Core API pe $API_BIND_URL"
echo "Lasă această fereastră deschisă cât timp generezi vocile în MIDI-MP4."
exec dotnet run --project "$PROJECT" --urls "$API_BIND_URL"
