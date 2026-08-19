from __future__ import annotations

from pathlib import Path

from PIL import Image

from tools.generate_autocalibration_gif import (
    DEFAULT_OUTPUT,
    FONT_DIR,
    FONT_FILES,
    FRAME_DURATION_MS,
    LOOP_STEPS,
    PHASE_FRAME_COUNTS,
    PHASE_TO_LOOP_STEP,
    RUNNER_CODE,
    STAGES,
    font,
    save_gif,
)


def test_external_output_is_deterministic(tmp_path: Path) -> None:
    output = tmp_path / "autocalibration-check.gif"

    save_gif(output)
    first = output.read_bytes()
    save_gif(output)

    assert output.read_bytes() == first
    assert first.startswith(b"GIF89a")
    assert len(PHASE_FRAME_COUNTS) == len(STAGES)
    assert LOOP_STEPS == ("MEASURE", "FIT", "GATE", "UPDATE", "VERIFY")
    assert len(PHASE_TO_LOOP_STEP) == len(STAGES)
    assert PHASE_TO_LOOP_STEP[4] == 2
    assert PHASE_TO_LOOP_STEP[5] == 0
    assert STAGES[2:] == (
        "FREQ1",
        "FIT1",
        "REJECT",
        "WIDEN",
        "FREQ2",
        "LOCK F",
        "LOCK A",
        "LOCK PH",
        "1Q OK",
        "MS DELTA",
        "MS AMP",
        "MS PH",
        "PARITY",
        "STAGE",
    )
    assert FRAME_DURATION_MS == 340
    assert RUNNER_CODE[0][0] == "for attempt in range(3):"
    assert "continue" in RUNNER_CODE[4][-1]
    assert "monitor_drift" in RUNNER_CODE[-1][-1]
    with Image.open(output) as animation:
        assert animation.size == (1280, 540)
        assert animation.is_animated
        assert animation.n_frames > len(STAGES)
        assert animation.info["loop"] == 0
        duration_ms = 0
        for frame_index in range(animation.n_frames):
            animation.seek(frame_index)
            duration_ms += animation.info["duration"]
        assert duration_ms >= 28_000


def test_text_uses_only_the_bundled_fonts() -> None:
    for (bold, mono), name in FONT_FILES.items():
        face = font(12, bold=bold, mono=mono)
        assert Path(face.path) == FONT_DIR / name
        assert face.getname()[0] in {"DejaVu Sans", "DejaVu Sans Mono"}


def test_committed_gif_is_a_fresh_render_of_the_bundled_fonts(tmp_path: Path) -> None:
    """The cross-host guarantee: any host with the same Pillow release reproduces the asset."""

    output = tmp_path / "autocalibration-flow.gif"
    save_gif(output)

    assert output.read_bytes() == DEFAULT_OUTPUT.read_bytes()
