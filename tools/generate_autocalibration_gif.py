#!/usr/bin/env python3
"""Generate the DDS AutoCalibration GIF used by the portfolio.

Rendering is deterministic for a given host: the same machine regenerates the
same bytes. It is not deterministic across hosts, because ``font()`` picks the
first installed system font (macOS: SFNSMono / Arial; Debian-family Linux:
DejaVu; otherwise Pillow's bitmap default) and glyph metrics differ between
them. The committed ``site/autocalibration-flow.gif`` was rendered on macOS;
regenerate it there, or bundle one font asset before expecting other hosts to
reproduce it byte for byte.
"""

from __future__ import annotations

import argparse
import math
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "site" / "autocalibration-flow.gif"

WIDTH = 1280
HEIGHT = 540
FRAME_DURATION_MS = 340
PHASE_FRAME_COUNTS = (5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 6)

PAPER = (245, 241, 232)
WHITE = (255, 253, 248)
INK = (10, 41, 66)
INK_2 = (36, 68, 90)
MUTED = (96, 113, 124)
LINE = (192, 190, 181)
MINT = (35, 117, 96)
VIOLET = (102, 83, 164)
PINK = (168, 63, 114)
AMBER = (155, 103, 30)
RED = (174, 53, 70)

LIGHT_BLUE = (180, 203, 217)
FIT_GREEN = (122, 212, 173)
FIT_PINK = (240, 146, 194)

STAGES = (
    "CHECK",
    "PLAN",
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

LOOP_STEPS = ("MEASURE", "FIT", "GATE", "UPDATE", "VERIFY")
PHASE_TO_LOOP_STEP = (
    0,  # inspect inputs
    0,  # plan the next measurement
    0,  # frequency scan
    1,  # fit
    2,  # reject at the gate
    0,  # replan the measurement
    0,  # retry the scan
    3,  # update frequency
    3,  # update amplitude
    3,  # update phase
    4,  # verify the single-qubit tuple
    0,  # measure the MS closure condition
    3,  # update MS amplitude
    3,  # update MS phase
    4,  # verify parity
    4,  # stage verified evidence
)

RUNNER_CODE = (
    (
        "for attempt in range(3):",
        'state = inspect_dds("q0")',
        "next_control = plan.next()",
        "if state.stale: continue",
    ),
    (
        "for attempt in range(3):",
        "    sample = measure(next_control)",
        "    fit = registered_fit(sample)",
        "    if verify(): break",
    ),
    (
        "for df in scan(-10, 0):",
        "    run(freq=df, tau=50e-6)",
        "    samples.append(P1)",
        "fit = fit_resonance(samples)",
    ),
    (
        "fit = fit_resonance(samples)",
        "quality = fit.r_squared",
        "sigma = fit.sigma_khz",
        "gate.check(quality, sigma)",
    ),
    (
        "if fit.r_squared < 0.90:",
        "    reject(fit.candidate)",
        "    replan(control='freq')",
        "    continue",
    ),
    (
        "attempt = 2  # bounded retry",
        "window = (-10.0, +10.0)",
        "freeze(recipe.tau)",
        "queue.rescan(window)",
    ),
    (
        "for df in scan(-10, +10):",
        "    run(freq=df, tau=50e-6)",
        "    samples.append(P1)",
        "fit = fit_resonance(samples)",
    ),
    (
        "fit = fit_resonance(samples)",
        "gate.require(fit.r2 >= .90)",
        "gate.require(fit.sigma <= .25)",
        "dds.frequency += fit.center",
    ),
    (
        "for amp in scan(0.0, 0.8):",
        "    run(amp=amp, tau=50e-6)",
        "pi_amp = fit.first_maximum",
        "dds.amplitude = pi_amp",
    ),
    (
        "for phase in scan(0.0, 1.0):",
        "    run_ramsey(phase=phase)",
        "delta_phi = fit.frame_offset",
        "dds.phase += delta_phi",
    ),
    (
        "verify.frequency(q0)",
        "verify.pi_transfer(q0, tau=50e-6)",
        "verify.relative_phase(q0)",
        "mark_fresh(q0.dds_tuple)",
    ),
    (
        "tau_ms = fixed(200e-6)",
        "loops = 1",
        "delta_hz = loops / tau_ms",
        "dds.ms_frequency = delta_hz",
    ),
    (
        "freeze(tau_ms, delta_hz)",
        "for amp in scan(ms_amp):",
        "    run_ms(amp=amp)",
        "dds.ms_amplitude = fit.balance",
    ),
    (
        "frame = shared_dds_clock()",
        "scan(ms_relative_phase)",
        "delta_phi = fit.spin_phase",
        "dds.ms_phase += delta_phi",
    ),
    (
        "for phi in scan(0.0, 1.0):",
        "    common_pi_2(q0, q1, phi)",
        "    parity += P00+P11-P01-P10",
        "gate.require(fit.contrast >= .85)",
    ),
    (
        "bundle = attach(run_id, evidence)",
        "stage.only_if(verified, bundle)",
        "physical_writeback = BLOCKED",
        "monitor_drift()  # next loop",
    ),
)

RUNNER_LOGS = (
    ("attempt 1/3", "inspect q0", "recipe time fixed"),
    ("attempt 1/3", "build loop plan", "measure -> verify"),
    ("attempt 1/3", "13/13 samples", "resonance not covered"),
    ("attempt 1/3", "R2=0.580", "sigma=4.100 kHz"),
    ("REJECT attempt 1", "baseline unchanged", "REPLAN frequency"),
    ("attempt 2/3", "patch scan window", "timing unchanged"),
    ("attempt 2/3", "25/25 samples", "peak now covered"),
    ("attempt 2/3", "fit accepted", "df=+3.200 kHz"),
    ("attempt 2/3", "fixed tau=50 us", "A=0.420 FS"),
    ("attempt 2/3", "Ramsey fit", "dphi=-0.037 turn"),
    ("attempt 2/3", "verify q0 tuple", "all gates PASS"),
    ("attempt 2/3", "K=1 closure", "delta/2pi=5 kHz"),
    ("attempt 2/3", "scan MS amplitude", "A=0.315 FS"),
    ("attempt 2/3", "align shared frame", "dphi=-0.019 turn"),
    ("attempt 2/3", "two cycles / turn", "contrast PASS"),
    ("break loop", "two tuples staged", "WRITEBACK BLOCKED"),
)

Response = Callable[[float], float]


@lru_cache(maxsize=None)
def font(
    size: int,
    *,
    bold: bool = False,
    mono: bool = False,
) -> ImageFont.FreeTypeFont:
    if mono:
        candidates = (
            "/System/Library/Fonts/SFNSMono.ttf",
            "/System/Library/Fonts/Supplemental/Courier New Bold.ttf"
            if bold
            else "/System/Library/Fonts/Supplemental/Courier New.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        )
    else:
        candidates = (
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
            if bold
            else "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        )
    for candidate in candidates:
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


def ease(value: float) -> float:
    value = max(0.0, min(1.0, value))
    return value * value * (3.0 - 2.0 * value)


def text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    text_font: ImageFont.ImageFont,
) -> float:
    return draw.textbbox((0, 0), text, font=text_font)[2]


def draw_right_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    *,
    text_font: ImageFont.ImageFont,
    fill: tuple[int, int, int],
) -> None:
    x, y = xy
    draw.text(
        (x - text_width(draw, text, text_font), y),
        text,
        font=text_font,
        fill=fill,
    )


def draw_arrow(
    draw: ImageDraw.ImageDraw,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    fill: tuple[int, int, int],
    width: int = 4,
) -> None:
    x1, y1 = start
    x2, y2 = end
    draw.line((x1, y1, x2, y2), fill=fill, width=width)
    angle = math.atan2(y2 - y1, x2 - x1)
    size = 10 + width
    left = (
        x2 - size * math.cos(angle - math.pi / 6),
        y2 - size * math.sin(angle - math.pi / 6),
    )
    right = (
        x2 - size * math.cos(angle + math.pi / 6),
        y2 - size * math.sin(angle + math.pi / 6),
    )
    draw.polygon(((x2, y2), left, right), fill=fill)


def draw_loop_ring(
    draw: ImageDraw.ImageDraw,
    phase_index: int,
    phase_progress: float,
) -> None:
    """Draw the five-step control loop; detailed phases stay inside the panels."""

    center_x, center_y, radius = 640, 82, 51
    active_step = PHASE_TO_LOOP_STEP[phase_index]
    failed_gate = phase_index == 4
    staged = phase_index == len(STAGES) - 1
    orbit = (center_x - radius, center_y - radius, center_x + radius, center_y + radius)

    for index in range(len(LOOP_STEPS)):
        start_angle = -90 + index * 72 + 17
        end_angle = -90 + (index + 1) * 72 - 17
        draw.arc(orbit, start=start_angle, end=end_angle, fill=VIOLET, width=3)
        arrow_angle = math.radians(end_angle)
        before_angle = math.radians(end_angle - 7)
        arrow_end = (
            center_x + radius * math.cos(arrow_angle),
            center_y + radius * math.sin(arrow_angle),
        )
        arrow_start = (
            center_x + radius * math.cos(before_angle),
            center_y + radius * math.sin(before_angle),
        )
        draw_arrow(draw, arrow_start, arrow_end, fill=VIOLET, width=2)

    label_positions = (
        (center_x, 5),
        (center_x + 93, 42),
        (center_x + 91, 116),
        (center_x - 91, 116),
        (center_x - 94, 42),
    )
    for index, (label, label_position) in enumerate(
        zip(LOOP_STEPS, label_positions, strict=True)
    ):
        angle = math.radians(-90 + index * 72)
        node_x = center_x + radius * math.cos(angle)
        node_y = center_y + radius * math.sin(angle)
        active = index == active_step
        complete = index < active_step
        failed = failed_gate and index == 2
        node_fill = RED if failed else PINK if active else MINT if complete else WHITE
        node_outline = RED if failed else PINK if active else MINT if complete else LINE
        node_radius = 14 + (1 if active and int(phase_progress * 8) % 2 == 0 else 0)
        draw.ellipse(
            (
                node_x - node_radius,
                node_y - node_radius,
                node_x + node_radius,
                node_y + node_radius,
            ),
            fill=node_fill,
            outline=node_outline,
            width=2,
        )
        number_font = font(9, bold=True, mono=True)
        number = str(index + 1)
        number_width = text_width(draw, number, number_font)
        draw.text(
            (node_x - number_width / 2, node_y - 6),
            number,
            font=number_font,
            fill=WHITE if failed or active or complete else MUTED,
        )
        label_font = font(9, bold=active, mono=True)
        label_width = text_width(draw, label, label_font)
        draw.text(
            (label_position[0] - label_width / 2, label_position[1]),
            label,
            font=label_font,
            fill=RED if failed else INK if active else MUTED,
        )

    if failed_gate:
        center_lines = ("FAIL", "REPLAN")
        center_color = RED
    elif staged:
        center_lines = ("PASS", "STAGED")
        center_color = MINT
    else:
        center_lines = ("ACTIVE", LOOP_STEPS[active_step])
        center_color = INK
    for line_index, line in enumerate(center_lines):
        line_font = font(8 if line_index == 0 else 9, bold=True, mono=True)
        line_width = text_width(draw, line, line_font)
        draw.text(
            (center_x - line_width / 2, center_y - 13 + line_index * 13),
            line,
            font=line_font,
            fill=center_color,
        )


def draw_runner_panel(
    draw: ImageDraw.ImageDraw,
    phase_index: int,
    progress: float,
) -> None:
    """Draw a live-looking code runner as the first of three visual columns."""

    left, top, right, bottom = 64, 166, 350, 425
    draw.rounded_rectangle(
        (left, top, right, bottom),
        radius=9,
        fill=(5, 27, 43),
        outline=(49, 88, 111),
        width=2,
    )
    draw.rectangle((left, top, right, top + 34), fill=(15, 50, 72))
    for index, color in enumerate((RED, AMBER, MINT)):
        x = left + 15 + index * 15
        draw.ellipse((x, top + 13, x + 7, top + 20), fill=color)
    draw.text(
        (left + 72, top + 10),
        "autocal_runner.py",
        font=font(11, bold=True, mono=True),
        fill=LIGHT_BLUE,
    )
    draw_right_text(
        draw,
        (right - 12, top + 10),
        "RUN" if phase_index <= 4 else "RETRY",
        text_font=font(10, bold=True, mono=True),
        fill=MINT,
    )

    code = RUNNER_CODE[phase_index]
    active_line = min(len(code) - 1, int(progress * len(code)))
    code_top = top + 48
    for index, line in enumerate(code):
        y = code_top + index * 23
        if index == active_line:
            draw.rounded_rectangle(
                (left + 8, y - 3, right - 8, y + 18),
                radius=4,
                fill=(28, 76, 91),
            )
            draw.rectangle((left + 8, y - 3, left + 11, y + 18), fill=FIT_GREEN)
        line_color = FIT_GREEN if index < active_line else WHITE if index == active_line else (92, 124, 143)
        draw_right_text(
            draw,
            (left + 35, y),
            f"{index + 1}",
            text_font=font(9, mono=True),
            fill=(86, 116, 134),
        )
        draw.text((left + 44, y), line, font=font(10, mono=True), fill=line_color)

    terminal_top = 318
    draw.rectangle((left + 8, terminal_top, right - 8, bottom - 8), fill=(2, 18, 29))
    draw.text(
        (left + 18, terminal_top + 9),
        "$ python autocal_runner.py",
        font=font(9, bold=True, mono=True),
        fill=FIT_GREEN,
    )
    visible_logs = max(1, math.ceil(progress * len(RUNNER_LOGS[phase_index])))
    for index, log_line in enumerate(RUNNER_LOGS[phase_index][:visible_logs]):
        color = RED if "REJECT" in log_line or "REPLAN" in log_line or "BLOCKED" in log_line else LIGHT_BLUE
        draw.text(
            (left + 18, terminal_top + 29 + index * 17),
            f"> {log_line}",
            font=font(9, mono=True),
            fill=color,
        )
    if int(progress * 12) % 2 == 0:
        cursor_y = terminal_top + 29 + visible_logs * 17
        draw.rectangle((left + 18, cursor_y + 2, left + 24, cursor_y + 12), fill=FIT_GREEN)


def draw_heading(
    draw: ImageDraw.ImageDraw,
    number: str,
    title: str,
    copy: str,
) -> None:
    draw.text((80, 165), number, font=font(15, bold=True, mono=True), fill=PINK)
    draw.text((80, 190), title, font=font(28, bold=True), fill=WHITE)
    draw.text((80, 228), copy, font=font(16), fill=LIGHT_BLUE)


def draw_info_panel(
    draw: ImageDraw.ImageDraw,
    heading: str,
    rows: tuple[tuple[str, str], ...],
    *,
    accent: tuple[int, int, int] = MINT,
) -> None:
    left, top, right, bottom = 640, 166, 882, 425
    draw.rounded_rectangle((left, top, right, bottom), radius=10, fill=WHITE)
    draw.rectangle((left, top, right, top + 6), fill=accent)
    draw.text((660, 188), heading, font=font(14, bold=True, mono=True), fill=accent)
    y = 228
    for label, value in rows:
        draw.text((660, y), label, font=font(12, bold=True, mono=True), fill=MUTED)
        draw.text((660, y + 19), value, font=font(17, bold=True), fill=INK)
        y += 57


def draw_check(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "01",
        "Inspect the writable DDS tuple",
        "Frequency, amplitude and phase are stale; recipe time stays fixed.",
    )
    rows = (
        ("dds_freq[q0]", "STALE", RED),
        ("dds_amp[q0]", "STALE", RED),
        ("dds_phase[q0]", "STALE", RED),
        ("sequence_time", "FIXED", MINT),
    )
    y = 270
    visible = max(1, math.ceil(progress * len(rows)))
    for index, (key, state, color) in enumerate(rows):
        if index >= visible:
            break
        draw.rounded_rectangle((80, y, 595, y + 34), radius=6, fill=INK_2)
        draw.text((95, y + 8), key, font=font(14, mono=True), fill=WHITE)
        draw_right_text(
            draw,
            (575, y + 8),
            state,
            text_font=font(13, bold=True, mono=True),
            fill=color,
        )
        y += 42
    draw_info_panel(
        draw,
        "CONTROL SURFACE",
        (
            ("WRITABLE", "freq / amp / phase"),
            ("FIXED", "sequence duration"),
            ("AFTER DDS", "MS pair lane"),
        ),
    )


def draw_plan(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "02",
        "Plan the complete control recovery",
        "Calibrate one DDS control at a time, then verify the MS pair.",
    )
    nodes = ("1Q DDS", "1Q VERIFY", "MS DDS", "PARITY")
    positions = (
        (72, 294, 180, 348),
        (210, 294, 318, 348),
        (348, 294, 470, 348),
        (500, 294, 608, 348),
    )
    for index, (node, rect) in enumerate(zip(nodes, positions, strict=True)):
        active = progress * len(nodes) >= index + 0.35
        fill = MINT if active and index < 2 else AMBER if active else INK_2
        draw.rounded_rectangle(rect, radius=7, fill=fill)
        label_font = font(11, bold=True, mono=True)
        label_width = text_width(draw, node, label_font)
        draw.text(
            (rect[0] + (rect[2] - rect[0] - label_width) / 2, rect[1] + 19),
            node,
            font=label_font,
            fill=WHITE,
        )
        if index < len(nodes) - 1:
            next_rect = positions[index + 1]
            draw_arrow(
                draw,
                (rect[2] + 5, 321),
                (next_rect[0] - 6, 321),
                fill=MINT if progress * len(nodes) >= index + 1 else MUTED,
                width=3,
            )
    draw.text(
        (72, 374),
        "Both single-qubit and MS recipe durations stay fixed.",
        font=font(15),
        fill=LIGHT_BLUE,
    )
    draw_info_panel(
        draw,
        "ORDER",
        (
            ("1Q", "freq -> amp -> phase"),
            ("MS", "detune -> amp -> phase"),
            ("END", "parity verification"),
        ),
        accent=VIOLET,
    )


def coherent_excitation(offset_khz: float, *, center_khz: float) -> float:
    """Finite square-pulse Rabi spectroscopy at a fixed 50 us duration."""

    duration_s = 50e-6
    rabi_angular = math.pi / duration_s
    detuning_angular = 2.0 * math.pi * (offset_khz - center_khz) * 1e3
    generalized = math.hypot(rabi_angular, detuning_angular)
    excitation = (rabi_angular / generalized) ** 2 * math.sin(
        0.5 * generalized * duration_s
    ) ** 2
    return 0.03 + 0.94 * excitation


def frequency_response(offset_khz: float) -> float:
    return coherent_excitation(offset_khz, center_khz=3.2)


def failed_frequency_fit(offset_khz: float) -> float:
    return coherent_excitation(offset_khz, center_khz=-0.2)


def amplitude_response(amplitude: float) -> float:
    target_amplitude = 0.42
    angle = math.pi * amplitude / (2.0 * target_amplitude)
    return 0.03 + 0.94 * math.sin(angle) ** 2


def phase_response(phase_turn: float) -> float:
    return 0.50 + 0.44 * math.cos(2.0 * math.pi * (phase_turn + 0.037))


def parity_response(analysis_phase_turn: float) -> float:
    """Two-ion parity for a common pi/2 analysis pulse: two cycles per turn."""

    return 0.0106 + 0.8573 * math.cos(
        4.0 * math.pi * (analysis_phase_turn - 0.019)
    )


def chart_xy(
    x: float,
    y: float,
    *,
    x_min: float,
    x_max: float,
) -> tuple[float, float]:
    x_fraction = (x - x_min) / (x_max - x_min)
    y_fraction = max(0.0, min(1.05, y)) / 1.05
    return 96 + x_fraction * 492, 411 - y_fraction * 142


def draw_plot_axes(
    draw: ImageDraw.ImageDraw,
    *,
    x_min_label: str,
    x_max_label: str,
    x_axis_label: str,
) -> None:
    left, top, right, bottom = 96, 267, 588, 411
    for fraction in (0.25, 0.5, 0.75):
        y = bottom - fraction * (bottom - top)
        draw.line((left, y, right, y), fill=(53, 86, 108), width=1)
    draw.line((left, bottom, right, bottom), fill=(114, 141, 158), width=2)
    draw.line((left, top, left, bottom), fill=(114, 141, 158), width=2)
    draw.text((96, 420), x_min_label, font=font(11, mono=True), fill=LIGHT_BLUE)
    draw_right_text(
        draw,
        (588, 420),
        x_max_label,
        text_font=font(11, mono=True),
        fill=LIGHT_BLUE,
    )
    axis_font = font(11, mono=True)
    axis_width = text_width(draw, x_axis_label, axis_font)
    draw.text(
        (342 - axis_width / 2, 420),
        x_axis_label,
        font=axis_font,
        fill=LIGHT_BLUE,
    )
    draw.text((96, 248), "P(|1>)", font=font(12, mono=True), fill=LIGHT_BLUE)


def draw_samples(
    draw: ImageDraw.ImageDraw,
    response: Response,
    *,
    x_min: float,
    x_max: float,
    sample_count: int,
    progress: float,
    noise_scale: float,
) -> None:
    visible_samples = max(1, round(progress * sample_count))
    for index in range(visible_samples):
        fraction = index / (sample_count - 1)
        x = x_min + fraction * (x_max - x_min)
        noise = noise_scale * (
            math.sin(index * 2.17) + 0.45 * math.cos(index * 0.79)
        )
        px, py = chart_xy(x, response(x) + noise, x_min=x_min, x_max=x_max)
        draw.ellipse(
            (px - 3.5, py - 3.5, px + 3.5, py + 3.5),
            fill=WHITE,
            outline=INK,
            width=1,
        )


def draw_fit_curve(
    draw: ImageDraw.ImageDraw,
    response: Response,
    *,
    x_min: float,
    x_max: float,
    progress: float,
    color: tuple[int, int, int],
) -> None:
    if progress <= 0:
        return
    point_count = max(2, round(100 * progress))
    points = []
    for index in range(point_count):
        fraction = index / 99
        x = x_min + fraction * (x_max - x_min)
        points.append(chart_xy(x, response(x), x_min=x_min, x_max=x_max))
    draw.line(points, fill=color, width=4, joint="curve")


def draw_frequency_chart(
    draw: ImageDraw.ImageDraw,
    *,
    x_min: float,
    x_max: float,
    sample_count: int,
    sample_progress: float = 1.0,
    fit_progress: float = 0.0,
    failed_fit: bool = False,
) -> None:
    draw_plot_axes(
        draw,
        x_min_label=f"{x_min:+g}",
        x_max_label=f"{x_max:+g}",
        x_axis_label="DDS frequency correction (kHz)",
    )
    draw_samples(
        draw,
        frequency_response,
        x_min=x_min,
        x_max=x_max,
        sample_count=sample_count,
        progress=sample_progress,
        noise_scale=0.018 if failed_fit else 0.012,
    )
    fit_response = failed_frequency_fit if failed_fit else frequency_response
    draw_fit_curve(
        draw,
        fit_response,
        x_min=x_min,
        x_max=x_max,
        progress=fit_progress,
        color=FIT_PINK if failed_fit else FIT_GREEN,
    )


def draw_frequency_first(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "03",
        "Scan DDS frequency: attempt 1",
        "The narrow -10 to 0 kHz window misses the +3.2 kHz resonance.",
    )
    draw_frequency_chart(
        draw,
        x_min=-10.0,
        x_max=0.0,
        sample_count=13,
        sample_progress=progress,
        failed_fit=True,
    )
    draw_info_panel(
        draw,
        "FREQUENCY 1",
        (
            ("WINDOW", "-10 to 0 kHz"),
            ("SAMPLES", f"{max(1, round(progress * 13))} / 13"),
            ("FIXED", "amp / phase / time"),
        ),
        accent=VIOLET,
    )


def draw_frequency_fit_first(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "04",
        "Fit frequency attempt 1",
        "Only a rising edge is visible, so the resonance fit is underconstrained.",
    )
    draw_frequency_chart(
        draw,
        x_min=-10.0,
        x_max=0.0,
        sample_count=13,
        fit_progress=progress,
        failed_fit=True,
    )
    quality = 0.31 + 0.27 * progress
    candidate = -1.0 + 0.8 * progress
    draw_info_panel(
        draw,
        "FIT OUTPUT",
        (
            ("CANDIDATE", f"{candidate:+.3f} kHz"),
            ("QUALITY", f"R2 = {quality:.3f}"),
            ("SIGMA", "4.100 kHz"),
        ),
        accent=RED,
    )


def draw_frequency_reject(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "05",
        "Reject the poor frequency fit",
        "Acceptance fails closed; no DDS value is staged or written.",
    )
    gates = (
        ("FIT QUALITY", "R2 0.580 < 0.90"),
        ("UNCERTAINTY", "4.100 kHz > 0.25"),
        ("COVERAGE", "peak outside scan"),
    )
    y = 270
    for index, (label, value) in enumerate(gates):
        failed = progress * len(gates) >= index + 0.45
        fill = RED if failed else INK_2
        draw.rounded_rectangle((80, y, 606, y + 42), radius=6, fill=fill)
        draw.text((95, y + 12), label, font=font(13, bold=True, mono=True), fill=WHITE)
        draw_right_text(
            draw,
            (590, y + 12),
            value,
            text_font=font(14, bold=True),
            fill=WHITE,
        )
        y += 52
    draw_info_panel(
        draw,
        "DECISION",
        (
            ("RESULT", "REJECT"),
            ("STAGED", "unchanged"),
            ("RETRY", "frequency only"),
        ),
        accent=RED,
    )


def draw_frequency_widen(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "06",
        "Widen the frequency scan",
        "Expand only DDS frequency; amplitude, phase and timing stay fixed.",
    )
    before = (80, 280, 270, 368)
    after = (402, 280, 606, 368)
    draw.rounded_rectangle(before, radius=8, fill=INK_2, outline=RED, width=3)
    draw.text((99, 296), "ATTEMPT 1", font=font(12, bold=True, mono=True), fill=RED)
    draw.text((99, 320), "-10 to 0 kHz", font=font(17, bold=True), fill=WHITE)
    draw.text((99, 344), "peak missed", font=font(13), fill=LIGHT_BLUE)
    draw.rounded_rectangle(after, radius=8, fill=INK_2, outline=MINT, width=3)
    draw.text((421, 296), "ATTEMPT 2", font=font(12, bold=True, mono=True), fill=MINT)
    draw.text((421, 320), "-10 to +10 kHz", font=font(17, bold=True), fill=WHITE)
    draw.text((421, 344), "peak covered", font=font(13), fill=LIGHT_BLUE)
    arrow_end = 292 + (386 - 292) * progress
    draw_arrow(draw, (292, 324), (arrow_end, 324), fill=MINT, width=4)
    draw_info_panel(
        draw,
        "RETRY PATCH",
        (
            ("CONTROL", "DDS frequency"),
            ("WINDOW", "-10..0 -> -10..+10"),
            ("UNCHANGED", "amp / phase / time"),
        ),
    )


def draw_frequency_retry(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "07",
        "Rescan DDS frequency",
        "The wider window now captures both sides of the resonance.",
    )
    draw_frequency_chart(
        draw,
        x_min=-10.0,
        x_max=10.0,
        sample_count=25,
        sample_progress=progress,
    )
    draw_info_panel(
        draw,
        "FREQUENCY 2",
        (
            ("WINDOW", "-10 to +10 kHz"),
            ("SAMPLES", f"{max(1, round(progress * 25))} / 25"),
            ("FIXED TIME", "recipe duration"),
        ),
        accent=VIOLET,
    )


def draw_frequency_lock(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "08",
        "Lock DDS frequency",
        "A covered resonance yields a precise +3.200 kHz correction.",
    )
    draw_frequency_chart(
        draw,
        x_min=-10.0,
        x_max=10.0,
        sample_count=25,
        fit_progress=progress,
    )
    quality = 0.90 + 0.096 * progress
    candidate = 2.80 + 0.40 * progress
    sigma = 0.30 - 0.22 * progress
    draw_info_panel(
        draw,
        "FREQUENCY FIT",
        (
            ("CORRECTION", f"{candidate:+.3f} kHz"),
            ("QUALITY", f"R2 = {quality:.3f}"),
            ("SIGMA", f"{sigma:.3f} kHz"),
        ),
    )


def draw_amplitude_chart(
    draw: ImageDraw.ImageDraw,
    *,
    sample_progress: float,
    fit_progress: float,
) -> None:
    draw_plot_axes(
        draw,
        x_min_label="0.0",
        x_max_label="0.8",
        x_axis_label="DDS amplitude (FS)",
    )
    draw_samples(
        draw,
        amplitude_response,
        x_min=0.0,
        x_max=0.8,
        sample_count=21,
        progress=sample_progress,
        noise_scale=0.012,
    )
    draw_fit_curve(
        draw,
        amplitude_response,
        x_min=0.0,
        x_max=0.8,
        progress=fit_progress,
        color=FIT_GREEN,
    )


def draw_amplitude_lock(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "09",
        "Fit and lock DDS amplitude",
        "At fixed 50 us, the first Rabi maximum sets the pi-pulse amplitude.",
    )
    draw_amplitude_chart(
        draw,
        sample_progress=min(1.0, progress * 1.35),
        fit_progress=max(0.0, (progress - 0.35) / 0.65),
    )
    marker_x, _ = chart_xy(0.42, 0.0, x_min=0.0, x_max=0.8)
    marker_top = 411 - 142 * max(0.0, (progress - 0.55) / 0.45)
    draw.line((marker_x, 411, marker_x, marker_top), fill=PINK, width=3)
    draw_info_panel(
        draw,
        "AMPLITUDE LOCK",
        (
            ("SETPOINT", f"{0.36 + 0.06 * progress:.3f} FS"),
            ("MODEL", "Rabi rate ~ DDS amp"),
            ("FIXED TIME", "50.0 us"),
        ),
    )


def draw_phase_chart(
    draw: ImageDraw.ImageDraw,
    *,
    sample_progress: float,
    fit_progress: float,
) -> None:
    draw_plot_axes(
        draw,
        x_min_label="0.0",
        x_max_label="1.0",
        x_axis_label="DDS phase (turn)",
    )
    draw_samples(
        draw,
        phase_response,
        x_min=0.0,
        x_max=1.0,
        sample_count=25,
        progress=sample_progress,
        noise_scale=0.012,
    )
    draw_fit_curve(
        draw,
        phase_response,
        x_min=0.0,
        x_max=1.0,
        progress=fit_progress,
        color=FIT_GREEN,
    )


def draw_phase_lock(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "10",
        "Fit relative DDS phase",
        "A Ramsey sequence turns a frame offset into a measurable fringe.",
    )
    draw_phase_chart(
        draw,
        sample_progress=min(1.0, progress * 1.45),
        fit_progress=max(0.0, (progress - 0.45) / 0.55),
    )
    correction = -0.010 - 0.027 * progress
    draw_info_panel(
        draw,
        "PHASE FIT",
        (
            ("CORRECTION", f"{correction:+.3f} turn"),
            ("REFERENCE", "shared DDS clock"),
            ("MEANING", "relative frame phase"),
        ),
        accent=VIOLET,
    )


def draw_single_qubit_verify(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "11",
        "Verify the single-qubit tuple",
        "Re-run a fixed recipe only after frequency, amplitude and phase lock.",
    )
    gates = (
        ("FREQUENCY", "R2 .996 | sigma .080 kHz"),
        ("PI TRANSFER", "P1 = .970 at 50.0 us"),
        ("PHASE", "residual .004 turn"),
    )
    y = 270
    for index, (label, value) in enumerate(gates):
        passed = progress * len(gates) >= index + 0.45
        fill = MINT if passed else INK_2
        draw.rounded_rectangle((80, y, 606, y + 42), radius=6, fill=fill)
        draw.text((95, y + 12), label, font=font(13, bold=True, mono=True), fill=WHITE)
        draw_right_text(
            draw,
            (590, y + 12),
            value,
            text_font=font(14, bold=True),
            fill=WHITE,
        )
        y += 52
    draw_info_panel(
        draw,
        "DECISION",
        (
            ("RESULT", "1Q VERIFIED"),
            ("DDS TUPLE", "fresh"),
            ("NEXT", "MS pair controls"),
        ),
    )


def draw_ms_detuning(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "12",
        "Tune MS detuning at fixed time",
        "A 200 us, one-loop recipe predicts delta/2pi = 1/tau = 5 kHz.",
    )
    draw.rounded_rectangle((80, 270, 606, 330), radius=8, fill=INK_2)
    draw.text((98, 286), "FIXED RECIPE", font=font(12, bold=True, mono=True), fill=LIGHT_BLUE)
    draw.text((98, 307), "tau_MS = 200.0 us   |   K = 1 loop", font=font(17, bold=True), fill=WHITE)
    draw.rounded_rectangle((80, 344, 606, 412), radius=8, fill=VIOLET)
    draw.text(
        (98, 359),
        "DDS FREQUENCY CONSTRAINT",
        font=font(12, bold=True, mono=True),
        fill=WHITE,
    )
    candidate = 4.5 + 0.5 * progress
    draw.text((98, 383), f"delta/2pi = K/tau -> {candidate:.3f} kHz", font=font(18, bold=True), fill=WHITE)
    draw_info_panel(
        draw,
        "MS DETUNING",
        (
            ("TUNED", "DDS sideband freq"),
            ("FIXED", "gate time 200 us"),
            ("CHECK", "closure minimum"),
        ),
        accent=VIOLET,
    )


def draw_ms_amplitude(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "13",
        "Tune MS DDS amplitude",
        "With detuning and time fixed, balance P00 and P11 at the Bell point.",
    )
    labels = (("P00", 0.501), ("P11", 0.493), ("ODD", 0.006))
    y = 278
    for index, (label, target) in enumerate(labels):
        visible = target * min(1.0, progress * 1.35)
        draw.text((80, y + 7), label, font=font(12, bold=True, mono=True), fill=LIGHT_BLUE)
        draw.rounded_rectangle((130, y, 600, y + 28), radius=5, fill=INK_2)
        draw.rounded_rectangle((130, y, 130 + 470 * visible, y + 28), radius=5, fill=MINT if index < 2 else AMBER)
        draw_right_text(draw, (590, y + 7), f"{visible:.3f}", text_font=font(12, bold=True, mono=True), fill=WHITE)
        y += 44
    draw_info_panel(
        draw,
        "MS AMPLITUDE",
        (
            ("SETPOINT", f"{0.260 + 0.055 * progress:.3f} FS"),
            ("DETUNING", "5.000 kHz locked"),
            ("FIXED TIME", "200.0 us"),
        ),
        accent=MINT,
    )


def draw_ms_phase(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "14",
        "Align the MS relative phase",
        "Correct the gate spin phase against the same analysis-frame clock.",
    )
    cards = (
        ("RED / BLUE TONES", "phase coherent", MINT),
        ("ANALYSIS FRAME", "shared reference", VIOLET),
        ("RELATIVE OFFSET", f"{-0.004 - 0.015 * progress:+.3f} turn", PINK),
    )
    y = 274
    for label, value, color in cards:
        draw.rounded_rectangle((80, y, 606, y + 40), radius=7, fill=INK_2, outline=color, width=2)
        draw.text((96, y + 12), label, font=font(12, bold=True, mono=True), fill=color)
        draw_right_text(draw, (590, y + 11), value, text_font=font(14, bold=True), fill=WHITE)
        y += 50
    draw_info_panel(
        draw,
        "PHASE SEMANTICS",
        (
            ("TUNED", "relative DDS phase"),
            ("NOT USED", "absolute RF phase"),
            ("NEXT", "parity verification"),
        ),
        accent=PINK,
    )


def parity_chart_xy(phase_turn: float, parity: float) -> tuple[float, float]:
    return 96 + phase_turn * 492, 339 - max(-1.05, min(1.05, parity)) / 1.05 * 72


def draw_parity_verify(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "15",
        "Verify the MS gate with parity",
        "A common pi/2 analysis pulse gives two parity cycles per phase turn.",
    )
    left, top, right, bottom = 96, 267, 588, 411
    draw.line((left, 339, right, 339), fill=(114, 141, 158), width=2)
    draw.line((left, top, left, bottom), fill=(114, 141, 158), width=2)
    for fraction in (0.25, 0.5, 0.75):
        x = left + fraction * (right - left)
        draw.line((x, top, x, bottom), fill=(53, 86, 108), width=1)
    draw.text((96, 420), "0.0", font=font(11, mono=True), fill=LIGHT_BLUE)
    draw_right_text(draw, (588, 420), "1.0", text_font=font(11, mono=True), fill=LIGHT_BLUE)
    draw.text((250, 420), "common analysis phase (turn)", font=font(11, mono=True), fill=LIGHT_BLUE)
    draw.text((96, 248), "PARITY", font=font(12, mono=True), fill=LIGHT_BLUE)
    visible = max(1, round(min(1.0, progress * 1.35) * 33))
    for index in range(visible):
        phase = index / 32
        noise = 0.020 * (math.sin(index * 2.17) + 0.45 * math.cos(index * 0.79))
        px, py = parity_chart_xy(phase, parity_response(phase) + noise)
        draw.ellipse((px - 3, py - 3, px + 3, py + 3), fill=WHITE, outline=INK, width=1)
    fit_progress = max(0.0, (progress - 0.35) / 0.65)
    if fit_progress > 0:
        count = max(2, round(100 * fit_progress))
        points = []
        for index in range(count):
            phase = index / 99
            points.append(parity_chart_xy(phase, parity_response(phase)))
        draw.line(points, fill=FIT_GREEN, width=4, joint="curve")
    contrast = 0.72 + 0.1373 * progress
    result = "PASS >= 0.85" if contrast >= 0.85 else "FITTING"
    draw_info_panel(
        draw,
        "PARITY FIT",
        (
            ("CONTRAST", f"{contrast:.4f}"),
            ("PERIOD", "0.5 turn"),
            ("RESULT", result),
        ),
        accent=MINT,
    )


def draw_stage(draw: ImageDraw.ImageDraw, progress: float) -> None:
    draw_heading(
        draw,
        "16",
        "Stage the verified DDS controls",
        "Keep both tuples and all evidence; synthetic data cannot write hardware.",
    )
    draw.rounded_rectangle((80, 264, 365, 331), radius=8, fill=VIOLET)
    draw.text((96, 278), "q0 DDS", font=font(12, bold=True, mono=True), fill=WHITE)
    draw.text((96, 301), "df +3.200 kHz | A .420 | ph -.037", font=font(14, bold=True), fill=WHITE)
    draw.rounded_rectangle((80, 344, 365, 411), radius=8, fill=MINT)
    draw.text((96, 358), "q0-q1 MS DDS", font=font(12, bold=True, mono=True), fill=WHITE)
    draw.text((96, 381), "d 5.000 kHz | A .315 | ph -.019", font=font(14, bold=True), fill=WHITE)
    draw.rounded_rectangle((425, 276, 606, 337), radius=8, fill=INK_2, outline=MINT, width=3)
    draw.text((445, 289), "STAGED", font=font(12, bold=True, mono=True), fill=MINT)
    draw.text((445, 311), "evidence attached", font=font(15, bold=True), fill=WHITE)
    draw.rounded_rectangle((425, 360, 606, 408), radius=8, fill=RED)
    draw.text((445, 376), "PHYSICAL WRITE", font=font(11, bold=True, mono=True), fill=WHITE)
    draw.text((445, 390), "BLOCKED", font=font(13, bold=True), fill=WHITE)
    draw_info_panel(
        draw,
        "FINAL STATUS",
        (
            ("1Q DDS", "verified / staged"),
            ("MS DDS", "verified / staged"),
            ("RECIPE TIMES", "unchanged"),
        ),
        accent=MINT,
    )


DRAW_PHASE = (
    draw_check,
    draw_plan,
    draw_frequency_first,
    draw_frequency_fit_first,
    draw_frequency_reject,
    draw_frequency_widen,
    draw_frequency_retry,
    draw_frequency_lock,
    draw_amplitude_lock,
    draw_phase_lock,
    draw_single_qubit_verify,
    draw_ms_detuning,
    draw_ms_amplitude,
    draw_ms_phase,
    draw_parity_verify,
    draw_stage,
)


def render_frame(
    phase_index: int,
    frame_index: int,
    frame_count: int,
) -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), PAPER)
    draw = ImageDraw.Draw(image)
    progress = ease(frame_index / max(1, frame_count - 1))

    draw.text(
        (50, 28),
        "DDS + MS AUTOCALIBRATION",
        font=font(23, bold=True),
        fill=INK,
    )
    draw_right_text(
        draw,
        (1230, 32),
        "5-STEP CLOSED LOOP",
        text_font=font(14, bold=True, mono=True),
        fill=MUTED,
    )
    draw_loop_ring(draw, phase_index, progress)
    draw.rounded_rectangle((50, 145, 1230, 456), radius=12, fill=INK)
    draw_runner_panel(draw, phase_index, progress)

    stage_layer = Image.new("RGBA", (960, HEIGHT), (0, 0, 0, 0))
    stage_draw = ImageDraw.Draw(stage_layer)
    DRAW_PHASE[phase_index](stage_draw, progress)
    image.paste(stage_layer, (300, 0), stage_layer)

    draw.text(
        (50, 486),
        "PHYSICS-ORDERED SYNTHETIC REPLAY  |  NO API CALL  |  NO PHYSICAL WRITE",
        font=font(13, bold=True, mono=True),
        fill=MUTED,
    )
    draw_right_text(
        draw,
        (1230, 486),
        "verify -> retry / stage",
        text_font=font(13, mono=True),
        fill=MUTED,
    )
    return image


def global_palette(frames: list[Image.Image]) -> Image.Image:
    thumb_width = 120
    thumb_height = 68
    columns = 8
    rows = math.ceil(len(frames) / columns)
    atlas = Image.new("RGB", (thumb_width * columns, thumb_height * rows), PAPER)
    for index, frame in enumerate(frames):
        thumb = frame.resize((thumb_width, thumb_height), Image.Resampling.LANCZOS)
        x = (index % columns) * thumb_width
        y = (index // columns) * thumb_height
        atlas.paste(thumb, (x, y))
    return atlas.quantize(colors=28, method=Image.Quantize.MEDIANCUT)


def build_frames() -> list[Image.Image]:
    frames: list[Image.Image] = []
    for phase_index, frame_count in enumerate(PHASE_FRAME_COUNTS):
        for frame_index in range(frame_count):
            frames.append(render_frame(phase_index, frame_index, frame_count))
    return frames


def save_gif(output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    frames = build_frames()
    palette = global_palette(frames)
    quantized = [
        frame.quantize(palette=palette, dither=Image.Dither.NONE)
        for frame in frames
    ]
    durations = [FRAME_DURATION_MS] * len(quantized)
    durations[-1] = 1200
    quantized[0].save(
        output,
        save_all=True,
        append_images=quantized[1:],
        duration=durations,
        loop=0,
        optimize=True,
        disposal=2,
    )
    display_path = (
        output.relative_to(ROOT) if output.is_relative_to(ROOT) else Path(output.name)
    )
    print(
        f"generated {display_path}: "
        f"{len(quantized)} frames, {WIDTH}x{HEIGHT}, {output.stat().st_size} bytes"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"GIF destination (default: {DEFAULT_OUTPUT})",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    save_gif(args.output.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
