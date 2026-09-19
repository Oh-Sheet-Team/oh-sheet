"""AMT-APC piano-cover transcription wrapper.

AMT-APC is not a Python package. Its supported inference surface is the
upstream ``python -m infer`` command, which loads a checkpoint and writes a
MIDI file. Keep that boundary explicit here instead of importing the
repository's implementation modules (whose generic names such as ``models``
and ``data`` are not a stable application API).

The source checkout and checkpoint are provisioned by
``scripts/bootstrap_amt_apc.py``. Docker images bake both in; local users run
``make install-amt-apc`` and set ``OHSHEET_AMT_APC_ROOT`` to the printed path.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.services.transcription_cleanup import NoteEvent

log = logging.getLogger(__name__)

_UPSTREAM_REVISION = "78c1afbbfc9460cf477b526bbd226e0b0a033f36"


@dataclass
class AmtApcStats:
    """Diagnostics emitted by one AMT-APC CLI inference run."""

    model_id: str = f"amt-apc@{_UPSTREAM_REVISION[:7]}"
    style: str = ""
    note_count: int = 0
    audio_duration_sec: float = 0.0
    warnings: list[str] = field(default_factory=list)

    def as_warnings(self) -> list[str]:
        out = list(self.warnings)
        if self.note_count == 0:
            out.append("amt_apc: model produced zero notes")
        return out


def _select_device(override: str | None) -> str:
    """Pick a torch device, preferring the local hardware accelerator."""
    if override:
        return override
    try:
        import torch  # noqa: PLC0415
    except ImportError:
        return "cpu"
    if torch.cuda.is_available():
        return "cuda"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _resolve_amt_apc_paths() -> tuple[Path, Path]:
    """Return the provisioned upstream checkout and checkpoint path."""
    if settings.amt_apc_root is None:
        raise ImportError(
            "AMT-APC is not provisioned; run `make install-amt-apc` and set "
            "OHSHEET_AMT_APC_ROOT, or use an Oh Sheet Docker image built with "
            "AMT-APC support."
        )

    root = settings.amt_apc_root.expanduser().resolve()
    infer_module = root / "infer" / "__main__.py"
    if not infer_module.is_file():
        raise ImportError(
            f"AMT-APC source is incomplete at {root}; run "
            "scripts/bootstrap_amt_apc.py again."
        )

    checkpoint = settings.amt_apc_checkpoint_path
    if checkpoint is None:
        checkpoint = root / "models" / "params" / "apc.pth"
    checkpoint = checkpoint.expanduser().resolve()
    if not checkpoint.is_file():
        raise ImportError(
            f"AMT-APC checkpoint is missing at {checkpoint}; run "
            "scripts/bootstrap_amt_apc.py again."
        )
    return root, checkpoint


def _audio_duration_sec(audio_path: Path) -> float:
    """Best-effort duration for diagnostics, without affecting inference."""
    try:
        import librosa  # noqa: PLC0415

        return float(librosa.get_duration(path=str(audio_path)))
    except Exception as exc:  # noqa: BLE001 - diagnostics must not sink a job
        log.debug("amt_apc: could not read duration for %s: %s", audio_path, exc)
        return 0.0


def _pretty_midi_to_note_events(pm: Any) -> list[NoteEvent]:
    """Convert AMT-APC's generated MIDI into the internal note encoding."""
    events: list[NoteEvent] = []
    for instrument in pm.instruments:
        for note in instrument.notes:
            amplitude = float(note.velocity) / 127.0
            events.append((
                float(note.start),
                float(note.end),
                int(note.pitch),
                float(max(0.0, min(1.0, amplitude))),
                [],
            ))
    events.sort(key=lambda event: (event[0], event[2]))
    return events


def _run_amt_apc_cli(
    *,
    root: Path,
    checkpoint: Path,
    audio_path: Path,
    output_path: Path,
    device: str,
) -> None:
    """Invoke AMT-APC's documented CLI and require a successful MIDI output."""
    executable = settings.amt_apc_python_executable or sys.executable
    command = [
        executable,
        "-m",
        "infer",
        str(audio_path),
        "--output",
        str(output_path),
        "--style",
        settings.amt_apc_style,
        "--path_model",
        str(checkpoint),
        "--device",
        device,
    ]
    env = os.environ.copy()
    source_path = str(root)
    env["PYTHONPATH"] = (
        source_path
        if not env.get("PYTHONPATH")
        else f"{source_path}{os.pathsep}{env['PYTHONPATH']}"
    )
    try:
        completed = subprocess.run(
            command,
            cwd=root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=settings.amt_apc_timeout_sec,
        )
    except FileNotFoundError as exc:
        raise ImportError(
            f"AMT-APC Python executable was not found: {executable}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            "AMT-APC inference timed out after "
            f"{settings.amt_apc_timeout_sec}s."
        ) from exc

    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()[-1500:]
        raise RuntimeError(
            f"AMT-APC inference failed with exit {completed.returncode}: {stderr}"
        )
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError("AMT-APC exited successfully but did not produce MIDI.")


def run_amt_apc(audio_path: Path) -> tuple[list[NoteEvent], Any, AmtApcStats]:
    """Generate a piano cover with AMT-APC's upstream ``infer`` command.

    The caller owns policy: cover-mode jobs intentionally surface failures
    instead of silently returning a faithful Basic Pitch transcription under a
    misleading "Piano cover" label.
    """
    root, checkpoint = _resolve_amt_apc_paths()
    stats = AmtApcStats(style=settings.amt_apc_style)
    stats.audio_duration_sec = _audio_duration_sec(audio_path)
    device = _select_device(settings.amt_apc_device)

    with tempfile.TemporaryDirectory(prefix="amt_apc_") as tmpdir:
        midi_path = Path(tmpdir) / "cover.mid"
        log.info(
            "amt_apc: generating cover style=%s device=%s audio=%s",
            settings.amt_apc_style,
            device,
            audio_path,
        )
        _run_amt_apc_cli(
            root=root,
            checkpoint=checkpoint,
            audio_path=audio_path,
            output_path=midi_path,
            device=device,
        )
        try:
            import pretty_midi  # noqa: PLC0415

            pm = pretty_midi.PrettyMIDI(str(midi_path))
        except ImportError as exc:
            raise ImportError(
                "pretty_midi is required to read AMT-APC output; install "
                "the [amt_apc] extra."
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"AMT-APC produced unreadable MIDI: {exc}") from exc

    note_events = _pretty_midi_to_note_events(pm)
    stats.note_count = len(note_events)
    log.info(
        "amt_apc: done notes=%d duration=%.1fs style=%s device=%s",
        stats.note_count,
        stats.audio_duration_sec,
        settings.amt_apc_style,
        device,
    )
    return note_events, pm, stats
