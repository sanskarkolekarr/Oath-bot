"""Dark-mode Pillow PNG stat card renderers (in-memory BytesIO)."""

from __future__ import annotations

import functools
import io
import os
import unicodedata
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from src.ranks import YEAR_OATHKEEPER_RP, CycleInfo, RankTier, get_next_cycle_rank

# Sleek obsidian / silver palette matching bot.jpg
BG_COLOR = "#090A0D"
PANEL_COLOR = "#12141A"
PANEL_ALT = "#181B23"
BORDER_COLOR = "#282D3A"
TEXT_PRIMARY = "#F4F6FA"
TEXT_MUTED = "#8E96A6"
GREEN = "#3FB950"
RED = "#F85149"
GOLD = "#F5CE57"
ACCENT = "#7AA2F7"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOT_LOGO_PATH = PROJECT_ROOT / "bot.jpg"


def _sanitize_text(text: str) -> str:
    """Normalize mathematical/fancy Unicode characters (e.g. 𝚟𝚘𝚒𝚍 -> void) to prevent tofu boxes."""
    normalized = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in normalized if ch.isprintable())


@functools.lru_cache(maxsize=32)
def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _truncate_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int
) -> str:
    clean = _sanitize_text(text)
    if draw.textlength(clean, font=font) <= max_width:
        return clean
    ellipsis = "..."
    trimmed = clean
    while trimmed and draw.textlength(trimmed + ellipsis, font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    clean = _sanitize_text(text).strip()
    if not clean:
        return []
    words = clean.split()
    lines: list[str] = []
    current = ""

    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
                current = word
            else:
                lines.append(_truncate_text(draw, word, font, max_width))
                current = ""
            if len(lines) >= max_lines:
                break

    if current and len(lines) < max_lines:
        lines.append(current)
    elif current and len(lines) == max_lines:
        lines[-1] = _truncate_text(draw, f"{lines[-1]} {current}", font, max_width)

    return lines[:max_lines]


def _to_png_bytes(img: Image.Image) -> io.BytesIO:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf


@functools.lru_cache(maxsize=8)
def _load_cached_logo(size: int) -> Image.Image | None:
    if not BOT_LOGO_PATH.exists():
        return None
    try:
        with Image.open(BOT_LOGO_PATH) as im:
            return im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        return None


@functools.lru_cache(maxsize=8)
def _circle_mask(size: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    return mask


def warm_card_assets() -> None:
    """Pre-load fonts and bot logo into memory on startup."""
    for sz, is_bold in (
        (31, True), (30, True), (28, True), (25, True), (24, True), (20, True),
        (17, False), (16, False), (15, True), (14, True), (13, True),
    ):
        _load_font(sz, bold=is_bold)
    for logo_sz in (44, 46):
        _load_cached_logo(logo_sz)
        _circle_mask(logo_sz)


def _paste_circle_image(
    canvas: Image.Image,
    image_source: bytes | Path,
    xy: tuple[int, int],
    size: int,
    ring_color: str | None = None,
    ring_width: int = 3,
) -> None:
    src: Image.Image | None = None
    if isinstance(image_source, Path) and image_source == BOT_LOGO_PATH:
        src = _load_cached_logo(size)
    else:
        try:
            if isinstance(image_source, Path):
                if not image_source.exists():
                    return
                with Image.open(image_source) as im:
                    src = im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
            else:
                with Image.open(io.BytesIO(image_source)) as im:
                    src = im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        except Exception:
            return

    if src is None:
        return

    mask = _circle_mask(size)

    x, y = xy
    if ring_color:
        draw = ImageDraw.Draw(canvas)
        pad = ring_width
        draw.ellipse(
            (x - pad, y - pad, x + size + pad - 1, y + size + pad - 1),
            outline=ring_color,
            width=ring_width,
        )
    canvas.paste(src, (x, y), mask)


def _draw_progress_bar(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int, int, int],
    ratio: float,
    fill_color: str,
    bg_color: str = "#222632",
) -> None:
    x0, y0, x1, y1 = xy
    radius = (y1 - y0) // 2
    draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=bg_color)
    clamped = max(0.0, min(1.0, ratio))
    fill_width = int((x1 - x0) * clamped)
    if fill_width > radius * 2:
        draw.rounded_rectangle([x0, y0, x0 + fill_width, y1], radius=radius, fill=fill_color)
    elif fill_width > 0:
        draw.rounded_rectangle(
            [x0, y0, x0 + max(fill_width, radius * 2), y1], radius=radius, fill=fill_color
        )


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    bg_color: str,
    text_color: str = TEXT_PRIMARY,
    font: ImageFont.ImageFont | None = None,
    outline: str | None = None,
) -> int:
    fnt = font or _load_font(15, bold=True)
    clean = _sanitize_text(text)
    tw = int(draw.textlength(clean, font=fnt))
    pad_x = 14
    h = 30
    draw.rounded_rectangle(
        [x, y, x + tw + pad_x * 2, y + h],
        radius=15,
        fill=bg_color,
        outline=outline,
        width=1 if outline else 0,
    )
    draw.text((x + pad_x, y + 5), clean, font=fnt, fill=text_color)
    return x + tw + pad_x * 2


def _shade_hex(color_hex: str, factor: float) -> str:
    """Lighten (>1.0) or darken (<1.0) a #RRGGBB color."""
    c = color_hex.lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    r = max(0, min(255, int(r * factor)))
    g = max(0, min(255, int(g * factor)))
    b = max(0, min(255, int(b * factor)))
    return f"#{r:02X}{g:02X}{b:02X}"


def _draw_rank_emblem(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    size: int,
    rank_name: str,
    color_hex: str,
) -> None:
    """Draw a Free Fire-style metallic shield/wing/crown emblem for each rank tier."""
    parts = rank_name.strip().split()
    family = parts[0].lower() if parts else "initiate"
    div = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    r = size * 0.44
    dark = _shade_hex(color_hex, 0.35)
    mid = _shade_hex(color_hex, 0.72)
    bright = _shade_hex(color_hex, 1.32)

    # Side wings for Vanguard and above
    if family in ("vanguard", "sentinel", "warden", "ascendant", "sovereign", "oathkeeper"):
        wing_span = 1.28 if family in ("sovereign", "oathkeeper") else 1.12
        for side in (-1, 1):
            wing = [
                (cx + side * r * 0.55, cy - r * 0.25),
                (cx + side * r * wing_span, cy - r * 0.62),
                (cx + side * r * (wing_span - 0.12), cy - r * 0.10),
                (cx + side * r * (wing_span - 0.22), cy + r * 0.18),
                (cx + side * r * 0.50, cy + r * 0.25),
            ]
            draw.polygon(wing, fill=mid, outline=bright)

    # Crown spikes for Sentinel and above
    if family in ("sentinel", "warden", "ascendant", "sovereign", "oathkeeper"):
        crown = [
            (cx - r * 0.45, cy - r * 0.62),
            (cx - r * 0.32, cy - r * 1.02),
            (cx - r * 0.12, cy - r * 0.75),
            (cx, cy - r * 1.15),
            (cx + r * 0.12, cy - r * 0.75),
            (cx + r * 0.32, cy - r * 1.02),
            (cx + r * 0.45, cy - r * 0.62),
        ]
        draw.polygon(crown, fill=color_hex, outline=bright)

    # Main shield / crystal body
    if family in ("ascendant", "oathkeeper"):
        body = [
            (cx, cy - r * 0.85),
            (cx + r * 0.72, cy - r * 0.15),
            (cx + r * 0.48, cy + r * 0.55),
            (cx, cy + r * 0.96),
            (cx - r * 0.48, cy + r * 0.55),
            (cx - r * 0.72, cy - r * 0.15),
        ]
    else:
        body = [
            (cx - r * 0.70, cy - r * 0.65),
            (cx, cy - r * 0.82),
            (cx + r * 0.70, cy - r * 0.65),
            (cx + r * 0.62, cy + r * 0.25),
            (cx, cy + r * 0.92),
            (cx - r * 0.62, cy + r * 0.25),
        ]
    draw.polygon(body, fill=dark, outline=color_hex)

    # Inner metallic bevel
    inner = [
        (cx + (px - cx) * 0.74, cy + (py - cy) * 0.74)
        for px, py in body
    ]
    draw.polygon(inner, fill=mid, outline=bright)

    # Center core motif
    if family == "initiate":
        core = [(cx, cy - r * 0.35), (cx + r * 0.24, cy + r * 0.18), (cx, cy + r * 0.04), (cx - r * 0.24, cy + r * 0.18)]
        draw.polygon(core, fill=bright)
    elif family in ("vanguard", "warden"):
        core = [(cx, cy - r * 0.42), (cx + r * 0.28, cy), (cx, cy + r * 0.42), (cx - r * 0.28, cy)]
        draw.polygon(core, fill=bright)
    else:
        # Radiant star / diamond core
        core = [
            (cx, cy - r * 0.44),
            (cx + r * 0.14, cy - r * 0.14),
            (cx + r * 0.40, cy),
            (cx + r * 0.14, cy + r * 0.14),
            (cx, cy + r * 0.44),
            (cx - r * 0.14, cy + r * 0.14),
            (cx - r * 0.40, cy),
            (cx - r * 0.14, cy - r * 0.14),
        ]
        draw.polygon(core, fill=bright)

    # Division pips (1..4) at bottom of shield
    if div > 0:
        pip_r = max(2, int(size * 0.045))
        spacing = pip_r * 3
        start_x = cx - ((div - 1) * spacing) / 2
        py = cy + r * 0.64
        for i in range(div):
            px = start_x + i * spacing
            draw.ellipse((px - pip_r, py - pip_r, px + pip_r, py + pip_r), fill=TEXT_PRIMARY)


def render_logout_card(
    *,
    display_name: str,
    session_date: str,
    completion_pct: float,
    earned_rp: int,
    completed_count: int,
    missed_count: int,
    total_tasks: int,
    rank: RankTier,
    level: int,
    cycle_rp: int,
    year_rp: int,
    cycle_info: CycleInfo,
    is_clean_sweep: bool,
    is_free_day: bool = False,
    avatar_bytes: bytes | None = None,
) -> io.BytesIO:
    """Render the whole-day /logout summary card as a PNG BytesIO buffer."""
    width, height = 920, 500
    img = Image.new("RGBA", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(30, bold=True)
    f_sub = _load_font(17, bold=False)
    f_big = _load_font(44, bold=True)
    f_label = _load_font(14, bold=True)
    f_val = _load_font(24, bold=True)
    f_pill = _load_font(14, bold=True)

    draw.rounded_rectangle([18, 18, width - 18, height - 18], radius=22, fill=PANEL_COLOR, outline=BORDER_COLOR, width=2)
    draw.rounded_rectangle([18, 18, width - 18, 25], radius=4, fill=rank.color_hex)

    # Header: Avatar + Name + Bot Logo
    name_x = 48
    if avatar_bytes:
        _paste_circle_image(img, avatar_bytes, (48, 46), 62, ring_color=rank.color_hex, ring_width=3)
        name_x = 128

    safe_name = _truncate_text(draw, display_name, f_title, 420)
    draw.text((name_x, 46), safe_name, font=f_title, fill=TEXT_PRIMARY)
    draw.text((name_x, 84), f"Daily Logout  •  {session_date}", font=f_sub, fill=TEXT_MUTED)

    # Bot logo badge top-right + pills
    _paste_circle_image(img, BOT_LOGO_PATH, (width - 92, 44), 44, ring_color=BORDER_COLOR, ring_width=2)
    px = width - 108
    phase_color = "#1F2A44"
    phase_text = f"Cycle {cycle_info.cycle_number} • {cycle_info.phase}"
    pw = int(draw.textlength(phase_text, font=f_pill)) + 28
    _draw_pill(draw, px - pw, 52, phase_text, phase_color, font=f_pill, outline=BORDER_COLOR)
    next_x = px - pw - 10
    if is_free_day:
        fd_text = "FREE DAY"
        fw = int(draw.textlength(fd_text, font=f_pill)) + 28
        _draw_pill(draw, next_x - fw, 52, fd_text, "#20334A", text_color=ACCENT, font=f_pill, outline=ACCENT)
        next_x -= fw + 10
    if is_clean_sweep:
        sweep_text = "100% CLEAN SWEEP"
        sw = int(draw.textlength(sweep_text, font=f_pill)) + 28
        _draw_pill(draw, next_x - sw, 52, sweep_text, "#1D442B", text_color=GREEN, font=f_pill, outline=GREEN)

    # Completion Progress Panel
    draw.rounded_rectangle([48, 134, width - 48, 266], radius=16, fill=PANEL_ALT, outline=BORDER_COLOR, width=1)
    draw.text((72, 150), "DAILY COMPLETION", font=f_label, fill=TEXT_MUTED)
    pct_color = GREEN if completion_pct >= 80 else (GOLD if completion_pct >= 50 else RED)
    draw.text((72, 174), f"{completion_pct:.1f}%", font=f_big, fill=pct_color)

    rp_text = f"+{earned_rp:,} RP" if earned_rp >= 0 else f"{earned_rp:,} RP"
    rp_color = ACCENT if earned_rp >= 0 else RED
    rp_w = draw.textlength(rp_text, font=f_big)
    draw.text((width - 72 - rp_w, 174), rp_text, font=f_big, fill=rp_color)

    _draw_progress_bar(draw, (72, 234, width - 72, 248), completion_pct / 100.0, pct_color)

    # 4 Stat Boxes
    boxes = [
        ("TASKS DONE", f"{completed_count}/{total_tasks}", GREEN),
        ("MISSED", f"{missed_count}", RED if missed_count > 0 else TEXT_MUTED),
        ("CYCLE RANK", rank.name, rank.color_hex),
        ("LEVEL", f"LV. {level}", GOLD),
    ]
    box_w = 191
    gap = 18
    start_x = 48
    for i, (label, val, color) in enumerate(boxes):
        bx0 = start_x + i * (box_w + gap)
        bx1 = bx0 + box_w
        draw.rounded_rectangle([bx0, 288, bx1, 404], radius=14, fill=PANEL_ALT, outline=BORDER_COLOR, width=1)
        draw.text((bx0 + 18, 306), label, font=f_label, fill=TEXT_MUTED)
        if label == "CYCLE RANK":
            _draw_rank_emblem(draw, bx1 - 30, 324, 38, rank.name, rank.color_hex)
            val_txt = _truncate_text(draw, val, f_val, box_w - 64)
        else:
            val_txt = _truncate_text(draw, val, f_val, box_w - 32)
        draw.text((bx0 + 18, 340), val_txt, font=f_val, fill=color)

    footer_left = (
        f"Cycle RP: {cycle_rp:,}   •   Full-Year RP: {year_rp:,}   •   "
        f"Day {cycle_info.day_in_cycle}/{cycle_info.total_days} ({cycle_info.days_remaining}d left)"
    )
    draw.text((48, 434), footer_left, font=f_sub, fill=TEXT_MUTED)

    return _to_png_bytes(img)


def render_profile_card(
    *,
    display_name: str,
    cycle_rank: RankTier,
    year_rank: RankTier,
    level: int,
    cycle_rp: int,
    year_rp: int,
    tasks_done: int,
    tasks_missed: int,
    days_logged: int,
    clean_sweeps: int,
    cycle_info: CycleInfo,
    is_locked: bool,
    oath: str | None = None,
    avatar_bytes: bytes | None = None,
    is_free_day: bool = False,
    free_days_balance: int | None = None,
    level_progress: tuple[int, int] | None = None,
) -> io.BytesIO:
    """Render the /profile player stat card as a PNG BytesIO buffer."""
    has_oath = bool(oath and _sanitize_text(oath).strip())
    width = 940
    height = 610 if has_oath else 530
    img = Image.new("RGBA", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(31, bold=True)
    f_sub = _load_font(17, bold=False)
    f_oath = _load_font(16, bold=False)
    f_label = _load_font(13, bold=True)
    f_val = _load_font(25, bold=True)
    f_pill = _load_font(14, bold=True)

    # Card shell
    draw.rounded_rectangle([18, 18, width - 18, height - 18], radius=22, fill=PANEL_COLOR, outline=BORDER_COLOR, width=2)
    draw.rounded_rectangle([18, 18, width - 18, 25], radius=4, fill=cycle_rank.color_hex)

    # Header: Avatar + Name + Level Pill + Bot Logo
    name_x = 48
    if avatar_bytes:
        _paste_circle_image(img, avatar_bytes, (48, 44), 64, ring_color=cycle_rank.color_hex, ring_width=3)
        name_x = 130

    safe_name = _truncate_text(draw, display_name, f_title, 460)
    draw.text((name_x, 44), safe_name, font=f_title, fill=TEXT_PRIMARY)
    lvl_sub = f"Level {level}"
    if level_progress is not None:
        lvl_sub += f" ({level_progress[0]:,}/{level_progress[1]:,} RP)"
    draw.text(
        (name_x, 84),
        f"{lvl_sub}  •  {cycle_info.label} • Day {cycle_info.day_in_cycle}/{cycle_info.total_days} ({cycle_info.phase})",
        font=f_sub,
        fill=TEXT_MUTED,
    )

    _paste_circle_image(img, BOT_LOGO_PATH, (width - 92, 44), 44, ring_color=BORDER_COLOR, ring_width=2)
    lv_text = f"LEVEL {level}"
    lv_w = int(draw.textlength(lv_text, font=f_pill)) + 28
    _draw_pill(draw, width - 108 - lv_w, 51, lv_text, "#1F2A44", font=f_pill, outline=ACCENT)
    p_cursor = width - 108 - lv_w - 10
    if free_days_balance is not None:
        fd_text = f"FREE DAYS LEFT: {free_days_balance}"
        fw = int(draw.textlength(fd_text, font=f_pill)) + 28
        _draw_pill(draw, p_cursor - fw, 51, fd_text, "#1A1E29", text_color=TEXT_MUTED, font=f_pill, outline=BORDER_COLOR)
        p_cursor -= fw + 10
    if is_free_day:
        fda_text = "FREE DAY ACTIVE"
        fw2 = int(draw.textlength(fda_text, font=f_pill)) + 28
        _draw_pill(draw, p_cursor - fw2, 51, fda_text, "#20334A", text_color=ACCENT, font=f_pill, outline=ACCENT)

    y_cursor = 130

    # Oath Banner (directly on the card!)
    if has_oath and oath:
        oath_lines = _wrap_text(draw, f'"{oath}"', f_oath, width - 150, max_lines=2)
        banner_h = 68 if len(oath_lines) == 2 else 52
        draw.rounded_rectangle(
            [48, y_cursor, width - 48, y_cursor + banner_h],
            radius=12,
            fill=PANEL_ALT,
            outline=BORDER_COLOR,
            width=1,
        )
        draw.rounded_rectangle(
            [48, y_cursor, 54, y_cursor + banner_h],
            radius=3,
            fill=cycle_rank.color_hex,
        )
        draw.text((70, y_cursor + 8), "THE OATH", font=f_label, fill=cycle_rank.color_hex)
        for i, line in enumerate(oath_lines):
            draw.text((70, y_cursor + 26 + i * 20), line, font=f_oath, fill=TEXT_PRIMARY)
        y_cursor += banner_h + 18

    # Two Rank Panels (Cycle Rank & Year Rank)
    panel_w = 412
    draw.rounded_rectangle([48, y_cursor, 48 + panel_w, y_cursor + 144], radius=14, fill=PANEL_ALT, outline=BORDER_COLOR, width=1)
    cycle_label = "CYCLE RANK"
    draw.text((68, y_cursor + 16), cycle_label, font=f_label, fill=TEXT_MUTED)
    draw.text((68, y_cursor + 38), cycle_rank.name, font=f_val, fill=cycle_rank.color_hex)
    draw.text((68, y_cursor + 74), f"{cycle_rp:,} Cycle RP", font=f_sub, fill=TEXT_PRIMARY)
    _draw_rank_emblem(draw, 48 + panel_w - 54, y_cursor + 56, 66, cycle_rank.name, cycle_rank.color_hex)

    next_tier, needed = get_next_cycle_rank(cycle_rp)
    if next_tier is not None:
        span = max(1, next_tier.min_rp - cycle_rank.min_rp)
        prog = (cycle_rp - cycle_rank.min_rp) / span
        _draw_progress_bar(draw, (68, y_cursor + 112, 48 + panel_w - 20, y_cursor + 124), prog, cycle_rank.color_hex)
    else:
        _draw_progress_bar(draw, (68, y_cursor + 112, 48 + panel_w - 20, y_cursor + 124), 1.0, cycle_rank.color_hex)

    rx0 = width - 48 - panel_w
    draw.rounded_rectangle([rx0, y_cursor, width - 48, y_cursor + 144], radius=14, fill=PANEL_ALT, outline=BORDER_COLOR, width=1)
    draw.text((rx0 + 20, y_cursor + 16), "FULL-YEAR STANDING", font=f_label, fill=TEXT_MUTED)
    draw.text((rx0 + 20, y_cursor + 38), year_rank.name, font=f_val, fill=year_rank.color_hex)
    draw.text((rx0 + 20, y_cursor + 74), f"{year_rp:,} / {YEAR_OATHKEEPER_RP:,} Year RP", font=f_sub, fill=TEXT_PRIMARY)
    _draw_rank_emblem(draw, width - 48 - 54, y_cursor + 56, 66, year_rank.name, year_rank.color_hex)
    next_msg = f"Next Cycle Tier: {next_tier.name} ({needed:,} RP)" if next_tier else "Max Cycle Tier Reached"
    draw.text((rx0 + 20, y_cursor + 108), next_msg, font=f_label, fill=TEXT_MUTED)

    y_cursor += 164

    # Metrics Grid (6 boxes in 3x2)
    ratio_str = (
        f"{tasks_done / tasks_missed:.2f}"
        if tasks_missed > 0
        else (f"{tasks_done}.00" if tasks_done > 0 else "0.00")
    )
    clear_rate = f"{(clean_sweeps / days_logged) * 100:.1f}%" if days_logged > 0 else "0.0%"

    metrics = [
        ("TASKS DONE", f"{tasks_done:,}", GREEN),
        ("TASKS MISSED", f"{tasks_missed:,}", RED if tasks_missed > 0 else TEXT_MUTED),
        ("DONE / MISSED RATIO", ratio_str, ACCENT),
        ("DAYS LOGGED", f"{days_logged:,}", TEXT_PRIMARY),
        ("CLEAN SWEEPS", f"{clean_sweeps:,}", GOLD),
        ("100% CLEAR RATE", clear_rate, GREEN),
    ]
    box_w = 269
    box_h = 92
    gap_x = 18
    gap_y = 16
    for idx, (label, val, color) in enumerate(metrics):
        col = idx % 3
        row = idx // 3
        bx0 = 48 + col * (box_w + gap_x)
        by0 = y_cursor + row * (box_h + gap_y)
        draw.rounded_rectangle([bx0, by0, bx0 + box_w, by0 + box_h], radius=12, fill=PANEL_ALT, outline=BORDER_COLOR, width=1)
        draw.text((bx0 + 18, by0 + 16), label, font=f_label, fill=TEXT_MUTED)
        draw.text((bx0 + 18, by0 + 42), val, font=f_val, fill=color)

    return _to_png_bytes(img)


def render_leaderboard_card(
    *,
    title: str,
    subtitle: str,
    entries: list[dict[str, Any]],
) -> io.BytesIO:
    """Render the /leaderboard ranked board as a PNG BytesIO buffer."""
    rows_count = max(1, len(entries))
    row_h = 56
    header_h = 128
    footer_h = 36
    width = 940
    height = header_h + rows_count * row_h + footer_h

    img = Image.new("RGBA", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(28, bold=True)
    f_sub = _load_font(17, bold=False)
    f_row = _load_font(20, bold=True)
    f_meta = _load_font(17, bold=False)

    draw.rounded_rectangle([18, 18, width - 18, height - 18], radius=22, fill=PANEL_COLOR, outline=BORDER_COLOR, width=2)
    draw.rounded_rectangle([18, 18, width - 18, 25], radius=4, fill=ACCENT)

    draw.text((48, 44), _truncate_text(draw, title, f_title, 740), font=f_title, fill=TEXT_PRIMARY)
    draw.text((48, 82), _truncate_text(draw, subtitle, f_sub, 740), font=f_sub, fill=TEXT_MUTED)
    _paste_circle_image(img, BOT_LOGO_PATH, (width - 92, 42), 46, ring_color=BORDER_COLOR, ring_width=2)

    if not entries:
        draw.text((48, header_h + 12), "No players ranked yet.", font=f_row, fill=TEXT_MUTED)
        return _to_png_bytes(img)

    for idx, entry in enumerate(entries):
        y0 = header_h + idx * row_h
        y1 = y0 + row_h - 8
        bg = PANEL_ALT if idx % 2 == 0 else "#141720"
        draw.rounded_rectangle([44, y0, width - 44, y1], radius=10, fill=bg, outline=BORDER_COLOR, width=1)

        pos = entry["rank_pos"]
        pos_color = GOLD if pos == 1 else ("#D0D7E2" if pos == 2 else ("#CD7F32" if pos == 3 else TEXT_MUTED))
        draw.text((64, y0 + 12), f"#{pos}", font=f_row, fill=pos_color)

        name_txt = _truncate_text(draw, entry["name"], f_row, 350)
        draw.text((126, y0 + 12), name_txt, font=f_row, fill=TEXT_PRIMARY)

        sec_txt = _truncate_text(draw, entry["secondary"], f_meta, 220)
        sec_w = draw.textlength(sec_txt, font=f_meta)
        draw.text((width - 270 - sec_w, y0 + 14), sec_txt, font=f_meta, fill=TEXT_MUTED)

        pri_txt = _truncate_text(draw, entry["primary"], f_row, 200)
        pri_w = draw.textlength(pri_txt, font=f_row)
        draw.text((width - 64 - pri_w, y0 + 12), pri_txt, font=f_row, fill=entry.get("accent_hex", ACCENT))

    return _to_png_bytes(img)
