#!/bin/zsh
set -euo pipefail

API_DIR="$(printenv MIDI_MP4_OPENUTAU_API_DIR || true)"
if [[ -z "$API_DIR" ]]; then API_DIR="$HOME/openutau-api"; fi

# Keep the companion service private to this Mac. Do not bind it to 0.0.0.0.
API_BIND_URL="http://127.0.0.1:5040"

REPO_URL="https://github.com/stuffed-cat/openutau-api.git"
API_COMMIT="d495ce6287ce53523d7629258f9c052d9ba06656"
PROJECT="src/OpenUtau.Api/OpenUtau.Api.csproj"
CORE_PROJECT="third_party/openutau/OpenUtau.Core/OpenUtau.Core.csproj"

fail() {
  echo "OpenUtau Core API: $1" >&2
  exit 1
}

if ! command -v dotnet >/dev/null 2>&1; then
  fail "Nu găsesc .NET SDK 10. Instalează SDK-ul de la https://dotnet.microsoft.com/download/dotnet/10.0."
fi

if ! dotnet --list-sdks | grep '^10\.' >/dev/null; then
  fail "Este necesar .NET SDK 10. Instalează-l de la https://dotnet.microsoft.com/download/dotnet/10.0."
fi

if ! dotnet --list-runtimes | grep '^Microsoft.AspNetCore.App 10\.' >/dev/null; then
  fail "Nu găsesc ASP.NET Core Runtime 10. Instalează .NET SDK 10 complet."
fi

command -v git >/dev/null 2>&1 || fail "Git nu este disponibil în PATH."
command -v python3 >/dev/null 2>&1 || fail "Python 3 este necesar pentru configurarea proiectului."

if [[ ! -d "$API_DIR/.git" ]]; then
  echo "Clonez OpenUtau Core API în: $API_DIR"
  mkdir -p "$(dirname "$API_DIR")"
  git clone --no-checkout "$REPO_URL" "$API_DIR"
else
  if [[ -n "$(git -C "$API_DIR" status --porcelain)" ]]; then
    fail "Folderul $API_DIR conține modificări locale. Nu le suprascriu automat."
  fi
  echo "Actualizez referințele repository-ului OpenUtau Core API."
  git -C "$API_DIR" fetch --quiet origin master
fi

echo "Fixez versiunea verificată: $API_COMMIT"
git -C "$API_DIR" checkout --quiet --detach "$API_COMMIT"
git -C "$API_DIR" submodule sync --recursive
git -C "$API_DIR" submodule update --init --recursive

[[ -f "$API_DIR/$PROJECT" ]] || fail "Lipsește proiectul .NET: $API_DIR/$PROJECT"
[[ -f "$API_DIR/$CORE_PROJECT" ]] || fail "Lipsește proiectul OpenUtau Core: $API_DIR/$CORE_PROJECT"

# The pinned Core submodule targets .NET 10, while its API wrapper still declares
# .NET 8. Apply the same compatibility edits used by the passing Linux image build.
# Restore both tracked project files when the server exits so the clone stays clean.
restore_project_files() {
  git -C "$API_DIR" checkout --quiet -- "$PROJECT" >/dev/null 2>&1 || true
  git -C "$API_DIR/third_party/openutau" checkout --quiet -- OpenUtau.Core/OpenUtau.Core.csproj >/dev/null 2>&1 || true
}
trap restore_project_files EXIT INT TERM

python3 - "$API_DIR/$PROJECT" "$API_DIR/$CORE_PROJECT" <<'PY'
from pathlib import Path
import sys

api_path, core_path = map(Path, sys.argv[1:])

def replace_required(path: Path, pairs: list[tuple[str, str]]) -> None:
    text = path.read_text(encoding="utf-8")
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new)
        elif new not in text:
            raise SystemExit(f"Nu pot aplica actualizarea așteptată în {path}: lipsește {old!r}.")
    path.write_text(text, encoding="utf-8")

replace_required(api_path, [
    ("<TargetFramework>net8.0</TargetFramework>", "<TargetFramework>net10.0</TargetFramework>"),
    ('Microsoft.AspNetCore.OpenApi" Version="8.0.25"', 'Microsoft.AspNetCore.OpenApi" Version="10.0.15"'),
])
replace_required(core_path, [
    ("Microsoft.ML.OnnxRuntime.Gpu.Linux", "Microsoft.ML.OnnxRuntime"),
])
PY

grep -q '<TargetFramework>net10.0</TargetFramework>' "$API_DIR/$PROJECT" || fail "Nu am putut seta target-ul .NET 10."
grep -q 'Microsoft.AspNetCore.OpenApi" Version="10.0.15"' "$API_DIR/$PROJECT" || fail "Versiunea OpenAPI nu este compatibilă cu .NET 10."
grep -q 'Microsoft.ML.OnnxRuntime"' "$API_DIR/$CORE_PROJECT" || fail "Nu am putut selecta ONNX Runtime portabil."

cd "$API_DIR"
echo "Restaur dependențele pentru macOS/Apple Silicon."
dotnet restore "$PROJECT"
echo "Pornesc OpenUtau Core API pe $API_BIND_URL"
echo "Lasă această fereastră deschisă cât timp MIDI-MP4 generează pistele vocale."
echo "Dacă DiffSinger nu detectează voicebank-uri, instalează modele compatibile în biblioteca OpenUtau a utilizatorului."
exec dotnet run --project "$PROJECT" --no-restore --urls "$API_BIND_URL"
