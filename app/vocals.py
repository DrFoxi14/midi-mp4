"""Local singing-voice workflow helpers for OpenUtau/DiffSinger rendered WAV stems."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import wave
from typing import Any

from app.core import ScoreData, render_preview_wav, scaled_tempos, seconds_at_q

MAX_VOCAL_STEM_BYTES = 256 * 1024 * 1024


class VocalSynthesisError(ValueError):
    """A clear, user-correctable error while mixing imported vocal stems."""


def voice_slug(voice: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", voice.casefold()).strip("-_")
    return slug or "part"


def vocal_stem_path(stems_dir: Path, voice: str) -> Path:
    return stems_dir / f"{voice_slug(voice)}.wav"


def vocal_stem_metadata_path(stems_dir: Path, voice: str) -> Path:
    return stems_dir / f"{voice_slug(voice)}.json"


def validate_vocal_wav(path: Path) -> dict[str, Any]:
    """Accept uncompressed PCM WAVs that are safe to align and mix locally."""
    if not path.is_file() or path.stat().st_size < 44:
        raise ValueError("Fișierul WAV este gol sau incomplet.")
    if path.stat().st_size > MAX_VOCAL_STEM_BYTES:
        raise ValueError("Fișierul vocal WAV depășește limita de 256 MB.")
    try:
        with wave.open(str(path), "rb") as source:
            channels = source.getnchannels()
            sample_width = source.getsampwidth()
            sample_rate = source.getframerate()
            frame_count = source.getnframes()
            compression = source.getcomptype()
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError("Fișierul nu este un WAV PCM valid: " + str(exc)) from exc
    if compression != "NONE":
        raise ValueError("WAV-ul trebuie să conțină PCM necomprimat.")
    if channels not in {1, 2}:
        raise ValueError("WAV-ul trebuie să fie mono sau stereo.")
    if sample_width not in {2, 3, 4}:
        raise ValueError("WAV-ul trebuie să folosească PCM pe 16, 24 sau 32 de biți.")
    if not 8000 <= sample_rate <= 192000:
        raise ValueError("Rata de eșantionare trebuie să fie între 8 kHz și 192 kHz.")
    duration = frame_count / max(1, sample_rate)
    if duration <= 0.05:
        raise ValueError("WAV-ul vocal este prea scurt.")
    if duration > 20 * 60:
        raise ValueError("Durata maximă a unui stem vocal este de 20 de minute.")
    return {
        "channels": channels,
        "sample_width_bytes": sample_width,
        "sample_rate": sample_rate,
        "frames": frame_count,
        "duration_seconds": round(duration, 3),
        "bytes": path.stat().st_size,
        "format": "wav-pcm",
    }


def stem_metadata(stems_dir: Path, voice: str) -> dict[str, Any] | None:
    # Metadata is read independently from the audio file so inventory/status
    # can detect an orphaned sidecar when its WAV was deleted or truncated.
    meta_path = vocal_stem_metadata_path(stems_dir, voice)
    if not meta_path.is_file():
        return None
    try:
        result = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(result, dict):
        return None
    return result


def mark_vocal_stem_stale(
    stems_dir: Path,
    voice: str,
    details: dict[str, Any] | None = None,
) -> bool:
    """Mark an imported vocal rendering unusable after its score has changed."""
    meta = stem_metadata(stems_dir, voice)
    if not meta:
        return False

    meta["stale"] = True
    meta["stale_reason"] = "manual_pitch_correction"
    if details:
        meta["stale_details"] = {
            key: details[key]
            for key in ("measure", "start_q", "old_pitch", "new_pitch")
            if key in details
        }

    metadata_path = vocal_stem_metadata_path(stems_dir, voice)
    temporary_path = metadata_path.with_name(metadata_path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary_path.replace(metadata_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return True


def list_vocal_stems(stems_dir: Path, voices: list[str]) -> dict[str, Any]:
    items = []
    for voice in voices:
        wav_path = vocal_stem_path(stems_dir, voice)
        meta = stem_metadata(stems_dir, voice) if stems_dir.exists() else None
        stale = bool(meta and meta.get("stale"))
        wav_exists = wav_path.is_file()
        validation_error = None
        if meta and wav_exists:
            try:
                # The manifest and auto-render decision must never trust a WAV
                # merely because its sidecar metadata still exists on disk.
                validate_vocal_wav(wav_path)
            except ValueError as exc:
                validation_error = str(exc)
        missing_file = bool(meta) and not wav_exists
        orphan_file = wav_exists and not meta
        uploaded = bool(meta) and wav_exists
        usable = uploaded and not stale and validation_error is None
        items.append({
            "voice": voice,
            "uploaded": uploaded,
            "stale": stale,
            "stale_reason": meta.get("stale_reason") if stale else None,
            "missing_file": missing_file,
            "orphan_file": orphan_file,
            "invalid_file": validation_error is not None,
            "validation_error": validation_error,
            "usable": usable,
            "reference_bpm": meta.get("reference_bpm") if meta else None,
            "duration_seconds": meta.get("duration_seconds") if meta else None,
            "filename": wav_path.name if uploaded else None,
        })
    count = sum(1 for item in items if item["uploaded"])
    stale_count = sum(1 for item in items if item["stale"])
    unusable_count = sum(
        1 for item in items
        if not item["usable"] and (item["missing_file"] or item["orphan_file"] or item["invalid_file"])
    )
    usable_count = sum(1 for item in items if item["usable"])
    message = f"{count}/{len(items)} piste vocale WAV prezente. "
    if stale_count:
        message += f"{stale_count} depășite după corecturi sunt ignorate; regenerează aceste voci. "
    if unusable_count:
        message += f"{unusable_count} stem-uri lipsesc sau au WAV invalid și vor fi regenerate ori sintetizate. "
    message += "Vocile fără stem utilizabil folosesc sintetizatorul local."
    return {
        "voices": items,
        "uploaded_count": count,
        "usable_count": usable_count,
        "total_voices": len(items),
        "all_uploaded": bool(items) and count == len(items),
        "all_usable": bool(items) and usable_count == len(items),
        "message": message,
    }


def vocal_engine_status() -> dict[str, Any]:
    """Detect OpenUtau if installed; never imply a neural singer is bundled."""
    candidates: list[Path] = []
    configured = os.environ.get("MIDI_MP4_OPENUTAU", "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())
    for command in ("OpenUtau", "openutau"):
        found = shutil.which(command)
        if found:
            candidates.append(Path(found))
    home = Path.home()
    candidates.extend([
        Path("/Applications/OpenUtau.app"),
        home / "Applications" / "OpenUtau.app",
        home / ".local" / "bin" / "OpenUtau",
    ])
    openutau = next((path for path in candidates if path.exists()), None)

    # OpenUtau on macOS stores its Core data under ~/Library/OpenUtau,
    # not ~/Library/Application Support/OpenUtau. Include the legacy and
    # user-configured AdditionalSingerPath roots as well.
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    data_dirs = [
        home / "Library" / "OpenUtau",
        Path(xdg_data_home).expanduser() / "OpenUtau" if xdg_data_home else home / ".local" / "share" / "OpenUtau",
        home / ".local" / "share" / "OpenUtau",
        home / ".local" / "share" / "openutau",
        home / ".config" / "OpenUtau",
        home / "Library" / "Application Support" / "OpenUtau",
    ]
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        data_dirs.insert(0, Path(appdata).expanduser() / "OpenUtau")

    singer_dirs: list[Path] = []
    configured_singers = os.environ.get("MIDI_MP4_OPENUTAU_SINGERS", "").strip()
    if configured_singers:
        singer_dirs.append(Path(configured_singers).expanduser())
    for data_dir in data_dirs:
        singer_dirs.extend([
            data_dir / "Singers",
            data_dir / "Content" / "Singers",
        ])
        preferences_path = data_dir / "prefs.json"
        try:
            preferences = json.loads(preferences_path.read_text(encoding="utf-8"))
            additional = str(preferences.get("AdditionalSingerPath") or "").strip()
            if additional:
                singer_dirs.append(Path(additional).expanduser())
        except (OSError, json.JSONDecodeError, AttributeError, TypeError):
            pass

    unique_roots: list[Path] = []
    seen_roots: set[str] = set()
    for path in singer_dirs:
        if not path.is_dir():
            continue
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key not in seen_roots:
            unique_roots.append(path)
            seen_roots.add(key)

    singer_root: Path | None = None
    singer_banks: set[str] = set()
    for root in unique_roots:
        root_banks: set[str] = set()
        try:
            for pattern in ("character.txt", "character.yaml"):
                for character_file in root.rglob(pattern):
                    if character_file.is_file():
                        try:
                            root_banks.add(str(character_file.parent.resolve()))
                        except OSError:
                            root_banks.add(str(character_file.parent))
        except OSError:
            continue
        if root_banks and singer_root is None:
            singer_root = root
        singer_banks.update(root_banks)
    singer_count = len(singer_banks)

    return {
        "engine": "OpenUtau + compatible singing voicebank",
        "openutau_available": openutau is not None,
        "openutau_path": str(openutau) if openutau else None,
        "singer_bank_count": singer_count,
        "singer_bank_directory": str(singer_root) if singer_root else None,
        "headless_render_available": False,
        "message": (
            "OpenUtau desktop a fost detectat pentru fallback-ul manual. "
            "Starea randării vocale automate prin OpenUtau Core API este afișată separat."
            if openutau else
            "OpenUtau desktop nu a fost detectat automat. Poți folosi proiectul USTX "
            "cu serviciul OpenUtau Core API sau poți instala aplicația desktop pentru fallback manual."
        ),
    }


def mix_vocal_audio(
    score: ScoreData,
    stems_dir: Path | None,
    voices: list[str],
    reference_bpm: float,
    focus_voice: str | None = None,
    volume_by_voice: dict[str, int] | None = None,
    normalize_duration: bool = False,
) -> bytes | None:
    """Use imported singing WAVs where available and synthesize only missing parts.

    Returns None when there are no imported singing stems, allowing the caller to
    retain the established offline preview path without changing its sound.
    Stems must have been rendered at the requested reference BPM to preserve sync.
    """
    if not stems_dir or not stems_dir.is_dir() or not voices:
        return None
    available: dict[str, Path] = {}
    for voice in voices:
        path = vocal_stem_path(stems_dir, voice)
        if not path.is_file():
            continue
        meta = stem_metadata(stems_dir, voice)
        # A WAV without its sidecar, or an invalid WAV with an old sidecar,
        # is not a usable singing take. Fall back to the local synth rather
        # than letting a damaged cache file break a whole video export.
        if not meta:
            continue
        try:
            validate_vocal_wav(path)
        except ValueError:
            continue
        # A pitch edit changes the score timeline semantically; never reuse a
        # rendered singer WAV that predates that correction.
        if meta.get("stale"):
            continue
        stem_bpm = float(meta.get("reference_bpm", 0))
        if abs(stem_bpm - float(reference_bpm)) > 0.01:
            raise VocalSynthesisError(
                f"Stemul pentru {voice} a fost randat la {stem_bpm:g} BPM, "
                f"dar exportul cere {float(reference_bpm):g} BPM. "
                "Redă din nou vocea în OpenUtau la tempo-ul ales și reimportă WAV-ul."
            )
        available[voice] = path
    if not available:
        return None

    # A solo uploaded WAV can bypass FFmpeg only if no processing is needed.
    def voice_level(name: str) -> float:
        try:
            value = float((volume_by_voice or {}).get(name, 100))
        except (TypeError, ValueError):
            value = 100.0
        return max(0.0, min(100.0, value)) / 100.0

    if (len(voices) == 1 and voices[0] in available and not focus_voice
            and voice_level(voices[0]) >= 0.9999 and not normalize_duration):
        return available[voices[0]].read_bytes()

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VocalSynthesisError(
            "Pentru a combina mai multe piste vocale importate este necesar FFmpeg local."
        )

    duration = seconds_at_q(score.total_quarters, scaled_tempos(score.tempos, reference_bpm)) + 1.25
    if duration <= 0 or duration > 20 * 60:
        raise VocalSynthesisError("Durata mixului vocal trebuie să fie între 0 și 20 de minute.")

    with tempfile.TemporaryDirectory(prefix="midi-mp4-vocal-mix-") as temp_name:
        temp_dir = Path(temp_name)
        input_paths: list[Path] = []
        for index, voice in enumerate(voices):
            path = available.get(voice)
            if path is not None:
                input_paths.append(path)
            else:
                synth = render_preview_wav(score, reference_bpm, [voice], 0)
                synth_path = temp_dir / f"synth-{index}.wav"
                synth_path.write_bytes(synth)
                input_paths.append(synth_path)

        filters: list[str] = []
        labels: list[str] = []
        for index, voice in enumerate(voices):
            # An isolated part should respect the chosen fader as its only gain.
            # Reserve the extra attenuation for background accompaniment in a lead mix,
            # or for balancing voices in a full SATB mix.
            if len(voices) == 1 and not focus_voice:
                gain = 1.0
            elif focus_voice and voice == focus_voice:
                gain = 1.0
            elif focus_voice:
                # Duck background parts, but keep them clearly audible when their
                # faders are around 50%. The old 0.25 factor made 50% parts nearly
                # disappear behind a full-level imported lead stem.
                gain = 0.55
            else:
                gain = 0.62 / max(1.0, len(voices) ** 0.5)
            gain *= voice_level(voice)
            # Focused mixes normalize every source to a common loudness before
            # the user fader and lead/accompaniment balance. This prevents a normalized
            # imported lead WAV from masking much quieter synth-fallback parts.
            loudness_match = "loudnorm=I=-20:TP=-2:LRA=11," if focus_voice else ""
            filters.append(
                f"[{index}:a]aresample=22050,"
                f"aformat=sample_fmts=fltp:channel_layouts=mono,"
                f"{loudness_match}volume={gain:.4f},apad,atrim=duration={duration:.3f}[a{index}]"
            )
            labels.append(f"[a{index}]")
        filters.append(
            "".join(labels)
            + f"amix=inputs={len(voices)}:duration=longest:dropout_transition=0:normalize=0,"
              f"alimiter=limit=0.95[out]"
        )
        output_path = temp_dir / "vocal-mix.wav"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin"]
        for input_path in input_paths:
            command += ["-i", str(input_path)]
        command += [
            "-filter_complex", ";".join(filters), "-map", "[out]",
            "-ar", "22050", "-ac", "1", "-c:a", "pcm_s16le",
            "-t", f"{duration:.3f}", str(output_path),
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, check=False,
                timeout=max(120, min(1800, int(duration * 3 + 60))),
            )
        except subprocess.TimeoutExpired as exc:
            raise VocalSynthesisError("Mixarea vocală a depășit limita de timp.") from exc
        except OSError as exc:
            raise VocalSynthesisError("Nu am putut porni FFmpeg pentru mix vocal: " + str(exc)) from exc
        if completed.returncode != 0 or not output_path.is_file() or output_path.stat().st_size < 44:
            detail = (completed.stderr or completed.stdout or "FFmpeg nu a produs un WAV valid.").strip()[-800:]
            raise VocalSynthesisError("Mixarea vocilor a eșuat: " + detail)
        try:
            return output_path.read_bytes()
        except OSError as exc:
            raise VocalSynthesisError("Nu am putut citi mixul vocal generat.") from exc
