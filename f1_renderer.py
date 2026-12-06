"""
F1 Renderer Module

Renders all F1 display mode cards as PIL Images for the LED matrix.
All layouts are fully dynamic - dimensions are proportional to display size.
Supports 64x32, 128x32, 96x48, 192x48, and any other matrix configuration.
"""

import logging
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pytz
from PIL import Image, ImageDraw, ImageFont

from circuit_data import get_circuit_info
from logo_downloader import F1LogoLoader
from team_colors import (F1_RED, PODIUM_COLORS, get_team_code, get_team_color)

logger = logging.getLogger(__name__)

ACCENT_BAR_RATIO = 0.025  # ~3px on 128-wide display

# Bitmap-font grid sizes: these fonts only render crisply at integer multiples
# of their native pixel grid (PressStart2P at 8/16/24…, 4x6 at 6/12…). Font
# targets are snapped down to the nearest multiple so scaled sizes stay sharp.
_FONT_GRID = {
    "PressStart2P-Regular.ttf": 8,
    "4x6-font.ttf": 6,
    "5by7.regular.ttf": 7,
}


def _snap_font_size(font_name: str, target: int) -> int:
    """Snap a target pixel size down to the font's crisp grid multiple."""
    grid = _FONT_GRID.get(font_name)
    if not grid:
        return max(4, target)
    return max(grid, (target // grid) * grid)


# Native pixel heights of the bundled bitmap (BDF) fonts. These render crisply
# only at this exact size, so the loader always requests it. The renderer picks
# a size-appropriate font per panel via _font_tier rather than scaling one font.
_BDF_NATIVE_SIZE = {
    "4x6.bdf": 6,
    "5x8.bdf": 8,
    "6x10.bdf": 10,
    "7x13.bdf": 13,
    "9x15.bdf": 15,
    "10x20.bdf": 20,
}


# Compact display names for narrow panels (fit 4x6-font at 6px). On wider panels
# the full name in _TEAM_FULL is preferred; _fit_team_name picks whichever fits.
_TEAM_SHORT = {
    "mclaren":      "McLaren",
    "red_bull":     "Red Bull",
    "ferrari":      "Ferrari",
    "mercedes":     "Mercedes",
    "aston_martin": "Aston M.",   # "Aston Mtn" is 5px too wide for PressStart2P
    "alpine":       "Alpine",
    "haas":         "Haas",
    "sauber":       "Sauber",
    "williams":     "Williams",
    "rb":           "RB F1",
    "cadillac":     "Cadillac",
}

# Full constructor names — used on wide panels where they fit.
_TEAM_FULL = {
    "mclaren":      "McLaren",
    "red_bull":     "Red Bull",
    "ferrari":      "Ferrari",
    "mercedes":     "Mercedes",
    "aston_martin": "Aston Martin",
    "alpine":       "Alpine",
    "haas":         "Haas",
    "sauber":       "Sauber",
    "williams":     "Williams",
    "rb":           "RB",
    "cadillac":     "Cadillac",
}

# Short headline forms for countries whose full name is too wide for a headline.
_COUNTRY_DISPLAY = {
    "United Kingdom": "BRITAIN",
    "United States": "USA",
    "Saudi Arabia": "SAUDI",
    "United Arab Emirates": "ABU DHABI",
    "UAE": "ABU DHABI",
    "Netherlands": "DUTCH",
    "Azerbaijan": "BAKU",
}


def _team_short(constructor_id: str) -> str:
    return _TEAM_SHORT.get(constructor_id, constructor_id.replace("_", " ").title())


def _team_full(constructor_id: str) -> str:
    return _TEAM_FULL.get(constructor_id, constructor_id.replace("_", " ").title())


def _team_color_bright(constructor_id: str, min_max: int = 150) -> tuple:
    """Return team color, boosted to ensure minimum readability on dark backgrounds."""
    color = get_team_color(constructor_id)
    peak = max(color)
    if peak < min_max:
        scale = min_max / peak
        color = tuple(min(255, int(c * scale)) for c in color)
    return color


# Live-block marker. Broadcast convention is red for "live"; the header still
# spells out SC / VSC / RED, so the rail only has to say "this is happening now".
_LIVE_RAIL = (255, 40, 40)
# f1-live: the red flag's badge on the live header (design B, 2026-09-12).
# Brighter than F1 red and a solid block, so it is the one thing on the card
# that reads as an alarm.
_RED_FLAG_BADGE = (230, 0, 0)
# f1-live: the safety car's badge, and the VSC's in a darker yellow, both with
# dark letters (asked for on 2026-09-13, like the red flag's).
_SAFETY_CAR_BADGE = (255, 220, 0)
_VSC_BADGE = (235, 185, 0)
# f1-live: a sprint race recolours the live header (2026-10-10). The same
# orange the sprint results card has always used, so the two agree, and the
# bar under it dark enough to leave the white second line readable. Chosen
# from renders of five placements: the colour is the part that carries across
# the room, and unlike a word it costs no width, so it works on a 128px card
# as well as a 256px one.
_SPRINT_ORANGE = (255, 120, 0)

#: Race control has something open against this car: the broadcast's box with
#: a "!" cut into it (1.14.0). Red with a white "!" for a penalty still to
#: serve, yellow with a black "!" while the stewards have noted an incident or
#: are investigating it -- the TV tower at Abu Dhabi on 2026-12-06, lap 26: HAD
#: yellow while under investigation, STR red with a penalty to serve. 1.14.0
#: drew an investigation red too; the owner's option 1 (1.16.0) keeps red for a
#: penalty, as the TV does. Until 1.14.0 it was one thin amber "!", kept off red
#: because red means LIVE on the rail; the owner chose the TV's red anyway, and
#: in a box after a name it does not read as the rail.
_INCIDENT_NOTED = (255, 230, 0)
_INCIDENT_RED = (230, 0, 0)
_INCIDENT_BOX_W = 8
_SPRINT_BAR = (35, 14, 0)

# f1-live: the flag colours the rail, on every card in the live block
# (2026-10-11). The badge is on the header, and the header is up about 1.5% of
# a strip cycle -- which is the reasoning that put the rail there to begin
# with, below. Asked for during the Singapore race: "it is hard to tell after
# the title card goes past".
#
# The badges' own colours, so the rail and the badge agree instead of being two
# different yellows.
#
# RED is deliberately absent. A red flag cannot announce itself in red: the
# alarm red (230, 0, 0) and the live rail (255, 40, 40) are the same to the eye
# on a row -- rendered side by side and looked at, 2026-10-11, which is the
# only way that question gets settled. The badge carries the red flag, and the
# session is stopped anyway. White and a 4px rail both worked; the owner chose
# to leave the red flag alone.
# YELLOW takes the safety car's yellow rather than a third shade of its own:
# three yellows are not tellable apart on a two-pixel rail, and a local yellow
# and a safety car are the same message at a glance -- caution on track. The
# header badge is what says which (2026-10-12).
_FLAG_RAIL = {
    "YELLOW": _SAFETY_CAR_BADGE,
    "SC": _SAFETY_CAR_BADGE,
    "VSC": _VSC_BADGE,
}


def _rail_colour(flag=None, sprint=False):
    """The colour of the rail along the top of a live card.

    A flag outranks the sprint colour: a safety car matters more than which
    race this is, and the sprint has the whole card's palette to say so.
    """
    colour = _FLAG_RAIL.get(str(flag or "").upper())
    if colour:
        return colour
    return _SPRINT_ORANGE if sprint else _LIVE_RAIL


class F1Renderer:
    """Renders F1 display cards as PIL Images."""

    def __init__(self, display_width: int, display_height: int,
                 config: Optional[Dict[str, Any]] = None,
                 logo_loader: Optional[F1LogoLoader] = None,
                 custom_logger: Optional[logging.Logger] = None):
        self.display_width = display_width
        self.display_height = display_height
        self.config = config or {}
        self.logger = custom_logger or logger
        self.logo_loader = logo_loader or F1LogoLoader()

        # Aspect/tier hints used by _configure_layout for size-adaptive metrics.
        self.aspect = display_width / max(1, display_height)
        self.is_tall = display_height >= 48
        self.is_wide_short = display_width >= 160 and display_height <= 48

        # ── Visual feature flags (from config["visual"]) ──────────────
        vis = self.config.get("visual", {})

        fl = vis.get("fastest_lap_dot", {})
        self.show_fl_dot = fl.get("enabled", True)
        raw_color = fl.get("color", [180, 0, 255])
        self.fl_dot_color = tuple(raw_color) if isinstance(raw_color, (list, tuple)) else (180, 0, 255)

        gb = vis.get("gap_bar", {})
        self.show_gap_bar = gb.get("enabled", True)

        hdr = vis.get("standings_header", {})
        self.show_standings_header = hdr.get("enabled", True)
        self.standings_header_show_round = hdr.get("show_round", True)

        cm = vis.get("circuit_map", {})
        self.show_circuit_map = cm.get("enabled", True)

        cl = vis.get("championship_leaders", {})
        self.show_championship_leaders = cl.get("enabled", True)

        cb = vis.get("championship_battle", {})
        self.show_championship_battle = cb.get("enabled", True)

        ctb = vis.get("constructor_battle", {})
        self.show_constructor_battle = ctb.get("enabled", True)

        df = vis.get("driver_form", {})
        self.show_driver_form = df.get("enabled", True)

        # f1-live: how tall a driver row's team badge is drawn, in pixels; 0
        # keeps the automatic size (2026-09-26, the owner wanting bigger logos
        # and then finding 25px crowded: "let's try D" -- 22). Capped by
        # logo_box_max as the automatic size is.
        try:
            self.row_logo_px = int((self.config.get("visual") or {})
                                   .get("row_logo_height") or 0)
        except (TypeError, ValueError):
            self.row_logo_px = 0

        # f1-live: what a driver row's badge says about the team (2026-11-07,
        # the owner noticing that Audi's logo carries AUDI and the other ten carry
        # nothing, and picking from mock-ups). "logo" draws each file as it is --
        # the default, so no other wall changes on update; "code" shrinks the
        # mark and puts a three-letter code under it (MER, FER, AUD ...); "none"
        # draws marks only, dropping Audi's wordmark. Rows only: the podium and
        # winner cards keep the logo as drawn.
        label = str((self.config.get("visual") or {}).get("row_logo_label")
                    or "logo").strip().lower()
        if label not in ("logo", "code", "none"):
            self.logger.warning("f1-live: unknown visual.row_logo_label %r "
                                "(known: logo, code, none); drawing logos as they are",
                                label)
            label = "logo"
        self.row_logo_label = label
        self._row_badge_cache: Dict[Tuple[str, int], Image.Image] = {}

        rr = self.config.get("recent_races", {})
        self.show_position_delta = rr.get("show_position_delta", True)
        # f1-live: the compound and its age on a live row, in the slot the
        # places-gained figure otherwise holds (2026-09-26, picked from
        # mock-ups). Off by default: it takes that figure away, and a wall
        # that has always shown it should not lose it on an update.
        _tyres = (self.config.get("live") or {}).get("tyres", {})
        self.show_tyres = bool(_tyres.get("enabled", False))
        # Where it goes. "places_slot" trades the places-gained figure for the
        # compound AND its age; "beside_logo" keeps that figure and shows the
        # compound alone, there being no room for a number in the narrow band
        # between the driver name and the badge (2026-09-26, asked for as soon
        # as the first version went up: "can we move this anywhere on the card").
        # Default matches config_schema.json: beside_logo, the one that takes
        # nothing away from a wall that turns this on without reading the note.
        self.tyre_position = str(_tyres.get("position") or "beside_logo").strip().lower()
        if self.tyre_position not in ("places_slot", "beside_logo"):
            self.tyre_position = "beside_logo"
        self.show_dnf_status = rr.get("show_dnf_status", True)

        cs = self.config.get("constructor_standings", {})
        self.show_driver_split = cs.get("show_driver_split", True)

        up = self.config.get("upcoming", {})
        self.show_circuit_info = up.get("show_circuit_info", True)

        lrp = vis.get("last_race_points", {})
        self.show_last_race_pts = lrp.get("enabled", True)

        self.fonts = self._load_fonts()
        # Persistent 1x1 canvas for text measurement during layout config.
        self._mdraw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        self._configure_layout()

    def _configure_layout(self) -> None:
        """Derive all size-adaptive layout metrics from the panel dimensions
        and the loaded fonts. Every render_* function consumes these — this is
        the single place that reasons about display size."""
        w, h = self.display_width, self.display_height
        draw = self._mdraw
        detail, small = self.fonts["detail"], self.fonts["small"]

        self.accent_bar_width = max(2, int(w * ACCENT_BAR_RATIO))

        # Logo sizes: up to 85% of content height.
        self.logo_max = int(h * 0.85)

        # Right-side stat zone (points + W/P column). Width the column to what
        # the stat text actually needs at the current font size, clamped to a
        # sane fraction of the panel — no fixed 34/48 island that dominates
        # narrow panels or strands space on wide ones.
        stat_needed = max(
            self._tw(draw, "999pt", detail),
            self._tw(draw, "88W 88P", small),
            self._tw(draw, "+25", small),
        ) + 3
        self.stat_zone_w = min(max(stat_needed, int(w * 0.22)), int(w * 0.34))

        # Header date column reservation (e.g. "SEP 28") — replaces fixed -40/-42.
        self.header_date_reserve = self._tw(draw, "SEP 28", small) + 4

        # F1 brand logo in card headers — scale with height, cap at a crisp size.
        self.f1_logo_h = min(16, max(8, h // 3))
        self.f1_logo_w = max(10, int(w * 0.12))

        # Constructor-standings logo width — grows with panel width instead of
        # the old flat 15px cap that left a sliver on tall/wide panels.
        self.constructor_logo_w = max(15, int(w * 0.13))

        # Spacing: tighter on small panels, a touch more air on larger ones.
        self.pad_x = 2 if w <= 128 else 3
        self.gap_y = 2 if h <= 32 else 3

        # Fraction of the content height a team logo fills. Tall panels use a
        # larger logo so the card doesn't look sparse; short panels stay at 0.85.
        self.logo_fill = 0.95 if self.is_tall else 0.85
        # Width ceiling for row/standings logos so a big logo on a narrow-tall
        # panel (128x64) doesn't crowd out the name/stat columns.
        self.logo_box_max = max(12, int(w * 0.28))

    def _logo_box(self, content_h: int) -> int:
        """Square logo size for standings/row cards: fills the content height
        (per logo_fill) but never wider than logo_box_max."""
        return max(8, min(int(content_h * self.logo_fill), self.logo_box_max))

    def _font_tier(self) -> Tuple[str, str]:
        """Pick (big, small) bitmap fonts for this panel size.

        BDF fonts are pixel-perfect at their native size, so instead of scaling
        one font we choose a size-appropriate font per panel. The tier is
        width-aware (min of the height and width ratios) so a tall-but-narrow
        panel like 128x64 gets the small tier its width can host, not oversized
        type that would truncate every name."""
        s = min(self.display_height / 32.0, max(1.0, self.display_width / 128.0))
        if s >= 1.75:
            return ("10x20.bdf", "7x13.bdf")     # big panels (e.g. 256x64)
        if s >= 1.25:
            return ("7x13.bdf", "5x8.bdf")       # medium (e.g. 192x48)
        return ("6x10.bdf", "4x6.bdf")           # small / narrow (e.g. 128x32)

    def _load_fonts(self) -> Dict[str, Any]:
        cfg = self.config.get("customization", {})
        auto_scale = cfg.get("auto_scale", True)
        big, small = self._font_tier()
        defaults = {"header": big, "position": big, "detail": small, "small": small}

        # Legacy TTF fallback: if a user overrides a role with a scalable TTF and
        # gives no explicit size, scale it by the same width-aware factor and snap
        # it to the font's pixel grid so it stays crisp.
        type_scale = min(self.display_height / 32.0, max(1.0, self.display_width / 128.0))

        fonts = {}
        for key in ("header", "position", "detail", "small"):
            c = cfg.get(key + "_text", {})
            font_name = c.get("font") or defaults[key]
            user_size = c.get("font_size")
            if font_name in _BDF_NATIVE_SIZE:
                size = _BDF_NATIVE_SIZE[font_name]      # bitmap: always native px
            elif user_size:
                size = int(user_size)
            else:
                base = 8 if key in ("header", "position") else 6
                floor = 6 if key in ("header", "position") else 5
                target = max(floor, int(base * type_scale))
                size = _snap_font_size(font_name, target) if auto_scale else target
            fonts[key] = self._load_font(font_name, int(size))
        return fonts

    def _load_font(self, font_name: str, size: int) -> Union[ImageFont.FreeTypeFont, Any]:
        paths = [
            str(Path(__file__).parent / "assets" / "fonts" / font_name),
            f"assets/fonts/{font_name}",
            str(Path(__file__).parent.parent.parent / "assets" / "fonts" / font_name),
        ]
        for path in paths:
            try:
                return ImageFont.truetype(path, size)
            except (OSError, IOError):
                continue
        self.logger.warning("Could not load font %s size %d, using default", font_name, size)
        return ImageFont.load_default()

    def _to_local_dt(self, utc_iso_str: str) -> datetime:
        dt = datetime.fromisoformat(utc_iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=pytz.UTC)
        tz_str = self.config.get("timezone", "UTC")
        try:
            local_tz = pytz.timezone(tz_str)
        except pytz.exceptions.UnknownTimeZoneError:
            local_tz = pytz.UTC
        return dt.astimezone(local_tz)

    # ─── Text Helpers ──────────────────────────────────────────────────

    def _draw_text_outlined(self, draw: ImageDraw.ImageDraw, xy: Tuple[int, int],
                            text: str, font, fill=(255, 255, 255), outline=(0, 0, 0)):
        x, y = xy
        for dx, dy in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
            draw.text((x + dx, y + dy), text, font=font, fill=outline)
        draw.text((x, y), text, font=font, fill=fill)

    def _tw(self, draw: ImageDraw.ImageDraw, text: str, font) -> int:
        bbox = draw.textbbox((0, 0), text, font=font)
        return bbox[2] - bbox[0]

    def _th(self, draw: ImageDraw.ImageDraw, text: str, font) -> int:
        bbox = draw.textbbox((0, 0), text, font=font)
        return bbox[3] - bbox[1]

    def _truncate(self, draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
        if self._tw(draw, text, font) <= max_w:
            return text
        while len(text) > 1:
            text = text[:-1]
            if self._tw(draw, text + "..", font) <= max_w:
                return text + ".."
        return text

    def _wrap_text(self, draw: ImageDraw.ImageDraw, text: str, font,
                   max_w: int, max_lines: int) -> List[str]:
        """Word-wrap text into at most max_lines lines that each fit max_w.

        Prefers full words; a word longer than max_w is hard-split. If the text
        needs more than max_lines, the last line is truncated with an ellipsis so
        nothing spills over — but with enough lines the whole name shows."""
        lines: List[str] = []
        cur = ""
        words = text.split()
        i = 0
        while i < len(words) and len(lines) < max_lines:
            word = words[i]
            trial = f"{cur} {word}".strip()
            if self._tw(draw, trial, font) <= max_w:
                cur = trial
                i += 1
            elif not cur:
                # single word too wide for the line — hard-truncate it onto its own line
                lines.append(self._truncate(draw, word, font, max_w))
                i += 1
            else:
                lines.append(cur)
                cur = ""
        if cur and len(lines) < max_lines:
            lines.append(cur)
            i = len(words)
        # Anything left over (ran out of lines) → ellipsize the final line.
        if i < len(words) and lines:
            remaining = " ".join([lines[-1]] + words[i:])
            lines[-1] = self._truncate(draw, remaining, font, max_w)
        return lines

    def _fit_text(self, draw: ImageDraw.ImageDraw, candidates: List[str],
                  font, max_w: int) -> str:
        """Return the first candidate that fits max_w; else truncate the last.
        Lets wide panels show the full form and narrow ones a short form,
        driven by actual measured width rather than a font-specific table."""
        last = ""
        for c in candidates:
            if not c:
                continue
            last = c
            if self._tw(draw, c, font) <= max_w:
                return c
        return self._truncate(draw, last, font, max_w)

    def _fit_team_name(self, draw: ImageDraw.ImageDraw, constructor_id: str,
                       font, max_w: int) -> str:
        """Full team name if it fits, else the compact short form, else truncated."""
        return self._fit_text(draw, [_team_full(constructor_id),
                                     _team_short(constructor_id)], font, max_w)

    def _fit_driver_name(self, draw: ImageDraw.ImageDraw, entry: Dict,
                         font, max_w: int) -> str:
        """Driver surname if it fits the measured width, else the 3-letter code.

        Mirrors _fit_team_name so drivers get the fuller name on panels with
        room and fall back to the broadcast code only where space is tight.
        Handles both data shapes: Ergast/Jolpi carries last_name, while OpenF1
        practice data carries a full 'First LASTNAME' string in 'name'."""
        last = (entry.get("last_name") or "").strip()
        if not last:
            full = (entry.get("name") or "").strip()
            last = full.split()[-1] if full else ""
        code = entry.get("code", "???")
        return self._fit_text(draw, [last.upper(), code], font, max_w)

    def _fit_driver_name_scaled(self, draw: ImageDraw.ImageDraw, entry: Dict,
                                fonts: List, max_w: int):
        """(surname, font) at the first size it fits; the 3-letter code if none.

        _fit_driver_name() measures one font against two candidates, so a
        surname a few pixels too wide drops straight to the code -- the whole
        name given up to save those pixels. 7x13 was chosen because
        "P3 VERSTAPPEN" is 91px of the 99 between the accent bar and the team
        logo; reserving nine for the tyre ring left 90, and the name lost by
        one pixel. The owner, seeing VER on the mock-up: "the font size should
        get 1 size smaller to keep whole name" (2026-09-26). At 6x10 the same
        name is 60px, so a step down buys far more than the ring costs.

        A row that steps down is a row drawn in a smaller face than its
        neighbours, which is the cost: a long name and a short one in one
        block will not match. That is still the whole name rather than three
        letters of it.
        """
        last = (entry.get("last_name") or "").strip()
        if not last:
            full = (entry.get("name") or "").strip()
            last = full.split()[-1] if full else ""
        last = last.upper()
        primary = fonts[0]
        for font in fonts:
            if last and self._tw(draw, last, font) <= max_w:
                return last, font
        code = str(entry.get("code") or "???")
        if self._tw(draw, code, primary) <= max_w:
            return code, primary
        return self._truncate(draw, last or code, primary, max_w), primary

    def _row_logo_box(self, content_h: int) -> int:
        """Side of the square a driver row's team badge is fitted into."""
        if self.row_logo_px:
            return max(8, min(self.row_logo_px, self.logo_box_max))
        frac = 0.8 if self.is_tall else 0.65
        return min(int(content_h * frac), self.logo_box_max)

    def _row_badge(self, cid: str, box: int) -> Optional[Image.Image]:
        """A driver row's team badge, per visual.row_logo_label.

        "logo" is the file as drawn, fitted to the box. "none" is the mark alone.
        "code" is the mark shrunk to leave a line under it for the team code,
        both centred in a box-wide badge, so every code sits on one line and one
        centre down the column of rows -- the layout of the mock-up the owner
        picked. A box too small for a mark over a line of text gets the mark only.
        """
        if self.row_logo_label == "logo":
            return self.logo_loader.get_team_logo(cid, max_height=box, max_width=box)
        if self.row_logo_label == "none":
            return self.logo_loader.get_team_logo(cid, max_height=box, max_width=box,
                                                  emblem=True)
        key = (str(cid), box)
        if key in self._row_badge_cache:
            return self._row_badge_cache[key]

        font = self.fonts["small"]
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        # Measured on a full alphabet, not on the code, so every badge puts its
        # line in the same place whatever letters it holds. These glyphs are
        # taller than they look: getting this one row short clipped the foot off
        # every E, L and R in the first mock-up (MER read MFA).
        _, cap_top, _, cap_bottom = probe.textbbox((0, 0), "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                                                   font=font)
        text_h, gap = cap_bottom - cap_top, 1
        mark_h = box - text_h - gap
        if mark_h < 6:
            badge = self.logo_loader.get_team_logo(cid, max_height=box, max_width=box,
                                                   emblem=True)
        else:
            mark = self.logo_loader.get_team_logo(cid, max_height=mark_h, max_width=box,
                                                  emblem=True)
            badge = Image.new("RGBA", (box, box), (0, 0, 0, 0))
            if mark:
                badge.alpha_composite(mark.convert("RGBA"),
                                      ((box - mark.width) // 2, (mark_h - mark.height) // 2))
            draw = ImageDraw.Draw(badge)
            draw.fontmode = "1"
            code = get_team_code(cid)
            left, _, right, _ = draw.textbbox((0, 0), code, font=font)
            draw.text(((box - (right - left)) // 2 - left, mark_h + gap - cap_top), code,
                      font=font, fill=(255, 255, 255, 255))
        self._row_badge_cache[key] = badge
        return badge

    def _row_logo_y(self, content_h: int, logo_h: int, live: bool = False) -> int:
        """Top y for a row's badge, centred in the space actually free.

        Every driver row carries a 2px team-colour line along the bottom, and a
        live one a 2px rail along the top, so the badge has content_h - 4 to sit
        in rather than content_h. Centring against the full height put a 25px
        badge one pixel under the rail and made it look crowded and off (found
        2026-09-26 by measuring the rendered row -- it reads as bad centring,
        but the badge was where centring would put it; it was simply too big).
        At the automatic 20px there is enough slack for the difference not to
        show, which is why this went unnoticed.
        """
        top = 2 if live else 0
        return top + max(0, (content_h - top - 2 - logo_h) // 2)

    def _body_top(self, content_h: int, block_h: int, min_top: int = 2) -> int:
        """Top y for a content block of block_h within content_h. On tall panels
        the block is vertically centered so cards don't cluster at the top and
        leave the lower half empty; on short (<=32px) panels it stays top-aligned
        so those layouts render exactly as before."""
        if not self.is_tall:
            return min_top
        return max(min_top, (content_h - block_h) // 2)

    def _spread_ys(self, content_h: int, row_heights: List[int],
                   top_pad: int = 2) -> List[int]:
        """Y positions for a vertical stack of rows.

        On tall panels (>=48px) the rows are spread to fill content_h — the first
        sits near the top, the last near the bottom, gaps equalized — so cards use
        the whole height instead of clustering. On short panels they pack from the
        top with the compact gap, i.e. the pre-existing layout is unchanged.
        Callers that share one set of ys across two columns (e.g. a 2-row name
        column beside a 3-row stat column) keep their rows aligned."""
        n = len(row_heights)
        if n == 0:
            return []
        if not self.is_tall:
            ys, y = [], top_pad
            for h in row_heights:
                ys.append(y)
                y += h + self.gap_y
            return ys
        if n == 1:
            return [max(top_pad, (content_h - row_heights[0]) // 2)]
        total = sum(row_heights)
        gap = max(self.gap_y, (content_h - 2 * top_pad - total) / (n - 1))
        ys, y = [], float(top_pad)
        for h in row_heights:
            ys.append(int(round(y)))
            y += h + gap
        return ys

    # ─── Accent Bar ───────────────────────────────────────────────────

    def _draw_accent_bar(self, draw: ImageDraw.ImageDraw, constructor_id: str,
                         x: int = 0, extra: int = 0):
        """Team-color vertical bar on the left edge."""
        color = get_team_color(constructor_id)
        w = self.accent_bar_width + extra
        draw.rectangle([x, 0, x + w - 1, self.display_height - 1], fill=color)

    # ─── Championship Gap Bar ─────────────────────────────────────────

    def _draw_gap_bar(self, draw: ImageDraw.ImageDraw, entry: Dict,
                      constructor_id: str, x_start: int = None, x_end: int = None):
        """Proportional points bar at bottom of card (2px tall)."""
        leader_pts = entry.get("leader_points", 0)
        pts = entry.get("points", 0)
        if leader_pts <= 0:
            return

        bar_h = max(2, self.display_height // 16)
        x_s = x_start if x_start is not None else self.accent_bar_width + 1
        x_e = x_end if x_end is not None else self.display_width - 1
        bar_w = x_e - x_s
        if bar_w <= 0:
            return

        y_top = self.display_height - bar_h
        # Background
        draw.rectangle([x_s, y_top, x_e, self.display_height - 1], fill=(25, 25, 25))
        # Filled
        fill_w = int(bar_w * min(1.0, pts / leader_pts))
        if fill_w > 0:
            color = get_team_color(constructor_id)
            dim = tuple(max(0, int(c * 0.7)) for c in color)
            draw.rectangle([x_s, y_top, x_s + fill_w - 1, self.display_height - 1], fill=dim)

    # ─── Live Badge ───────────────────────────────────────────────────

    def _draw_live_badge(self, draw: ImageDraw.ImageDraw, session_type: str = "RACE"):
        pulse = max(160, min(255, int(200 + 55 * math.sin(time.time() * 4))))
        abbr = {"Race": "RACE", "Qual": "QUALI", "FP1": "FP1", "FP2": "FP2",
                "FP3": "FP3", "SS": "S.Q", "SR": "SPR"}
        label = "● " + abbr.get(session_type, session_type)
        bw = self._tw(draw, label, self.fonts["small"]) + 4
        bh = self._th(draw, label, self.fonts["small"]) + 2
        bx = self.display_width - bw - 1
        by = 1
        draw.rectangle([bx, by, bx + bw, by + bh], fill=(80, 0, 0))
        draw.text((bx + 2, by + 1), label, font=self.fonts["small"], fill=(pulse, 60, 60))

    # ─── Standings Section Header ──────────────────────────────────────

    def render_standings_header(self, title: str, round_num: int = 0,
                                 total_rounds: int = 24,
                                 season: int = 2026) -> Image.Image:
        """
        Intro card shown before the driver or constructor standings scroll.
        Shows title + season + round progress bar.

        Layout:
          Row 1: [F1 logo] [TITLE] (e.g. "DRIVER STANDINGS")
          Row 2: [2026]  [Rd N of M]
          Row 3: [season progress bar]
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        # Dark background
        draw.rectangle([0, 0, self.display_width - 1, self.display_height - 1], fill=(8, 8, 8))

        # Red left accent
        draw.rectangle([0, 0, 2, self.display_height - 1], fill=F1_RED)

        x = 4
        y = 2

        # F1 logo
        f1_logo = self.logo_loader.get_f1_logo(max_height=self.f1_logo_h, max_width=self.f1_logo_w)
        if f1_logo:
            img.paste(f1_logo, (x, y), f1_logo)
            x += f1_logo.width + 3

        # Title (e.g. "DRIVER STANDINGS")
        title_trunc = self._truncate(draw, title, self.fonts["detail"], self.display_width - x - 2)
        self._draw_text_outlined(draw, (x, y), title_trunc, self.fonts["detail"], fill=(220, 220, 220))
        y += self._th(draw, "A", self.fonts["detail"]) + 2

        # Season year/round row + progress bar. On tall panels the bar drops to
        # the bottom (with the year/round row just above it) so the header fills
        # the height instead of clustering under the title.
        if round_num > 0 and total_rounds > 0:
            sh = self._th(draw, "A", self.fonts["small"])
            if self.is_tall:
                bar_y = self.display_height - 4
                row_y = bar_y - sh - 3
            else:
                bar_y = min(y + sh + 2, self.display_height - 3)
                row_y = y

            if self.standings_header_show_round and row_y + sh <= self.display_height:
                year_text = str(season)
                rd_text = f"Rd {round_num}/{total_rounds}"
                self._draw_text_outlined(draw, (4, row_y), year_text, self.fonts["small"], fill=(100, 100, 100))
                rd_x = self.display_width - self._tw(draw, rd_text, self.fonts["small"]) - 3
                self._draw_text_outlined(draw, (rd_x, row_y), rd_text, self.fonts["small"], fill=(255, 180, 0))

            bar_x0 = 4
            bar_x1 = self.display_width - 4
            bar_w = bar_x1 - bar_x0
            draw.rectangle([bar_x0, bar_y, bar_x1, bar_y + 2], fill=(30, 30, 30))
            fill_w = int(bar_w * min(1.0, round_num / total_rounds))
            if fill_w > 0:
                draw.rectangle([bar_x0, bar_y, bar_x0 + fill_w, bar_y + 2], fill=F1_RED)

        return img

    # ─── Driver Standings Card ─────────────────────────────────────────

    def render_driver_standing(self, entry: Dict,
                                is_live: bool = False,
                                live_session: str = "") -> Image.Image:
        """
        Layout (128×32):
          [acc][logo][ P# CODE         ][PTS  ]
                     [ team name       ][ W•P ]
          [═══════════════gap bar══════════════]
        Stat zone = rightmost stat_zone_w pixels. Content never enters it.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        cid = entry.get("constructor_id", "")
        is_fav = entry.get("is_favorite", False)

        # Background tint for favorites
        if is_fav:
            tc = get_team_color(cid)
            tint = tuple(max(0, int(c * 0.15)) for c in tc)
            draw.rectangle([0, 0, self.display_width - 1, self.display_height - 1], fill=tint)

        # Gap bar at bottom
        gap_h = max(2, self.display_height // 16)
        content_h = self.display_height - gap_h
        if self.show_gap_bar:
            self._draw_gap_bar(draw, entry, cid)

        # Accent bar (wider for favorites)
        self._draw_accent_bar(draw, cid, extra=1 if is_fav else 0)
        x = self.accent_bar_width + (1 if is_fav else 0) + 2

        # Team logo (larger on tall panels so the card fills the height)
        lsz = self._logo_box(content_h)
        logo = self.logo_loader.get_team_logo(cid, lsz, lsz)
        if logo:
            ly = (content_h - logo.height) // 2
            img.paste(logo, (x, ly), logo)
            x += logo.width + 2

        # Zone boundaries
        content_max_x = self.display_width - self.stat_zone_w
        stat_x = self.display_width - self.stat_zone_w + 1

        # Rows: left column is [P#+CODE, team]; stat column is [pts, W/P, +last].
        # Spread them to fill the height on tall panels (shared ys keep the two
        # columns aligned); packed from the top on 32-high panels (unchanged).
        pos_text = f"P{entry.get('position', '?')}"
        ph = self._th(draw, pos_text, self.fonts["position"])
        sh = self._th(draw, "A", self.fonts["small"])
        wins = entry.get("wins", 0)
        poles = entry.get("poles", 0)
        wp_text = f"{wins}W {poles}P"
        pts_text = f"{int(entry.get('points', 0))}pt"
        last_race_pts = int(entry.get("last_race_pts", 0)) if self.show_last_race_pts else 0
        n_rows = 3 if last_race_pts > 0 else 2
        ys = self._spread_ys(content_h, [ph] + [sh] * (n_rows - 1))

        # ── Row 1: Position + Code (left) ────────────────────────────
        pos_color = (255, 215, 0) if is_fav else (200, 200, 200)
        self._draw_text_outlined(draw, (x, ys[0]), pos_text, self.fonts["position"], fill=pos_color)
        px = x + self._tw(draw, pos_text, self.fonts["position"]) + 3

        code_color = (255, 215, 0) if is_fav else (255, 255, 255)
        code_text = self._fit_driver_name(draw, entry, self.fonts["position"], content_max_x - px)
        self._draw_text_outlined(draw, (px, ys[0]), code_text, self.fonts["position"], fill=code_color)

        # ── Row 2: Team name (left) ──────────────────────────────────
        if ys[1] + 5 < content_h:
            team_disp = self._fit_team_name(draw, cid, self.fonts["small"], content_max_x - x)
            self._draw_text_outlined(draw, (x, ys[1]), team_disp, self.fonts["small"],
                                     fill=_team_color_bright(cid), outline=(0, 0, 0))

        # ── Stat column: points / wins·poles / last-race points ──────
        self._draw_text_outlined(draw, (stat_x, ys[0]), pts_text, self.fonts["detail"], fill=(255, 220, 50))
        if ys[1] + 5 < content_h:
            self._draw_text_outlined(draw, (stat_x, ys[1]), wp_text,
                                     self.fonts["small"], fill=(160, 160, 160))
        if last_race_pts > 0 and len(ys) > 2 and ys[2] + 4 < content_h:
            lrp_str = f"+{last_race_pts}"
            if last_race_pts >= 18:
                lrp_color = (255, 200, 50)   # gold — podium/win points
            elif last_race_pts >= 10:
                lrp_color = (100, 210, 100)  # green — solid points
            else:
                lrp_color = (120, 120, 120)  # grey — small haul
            draw.text((stat_x, ys[2]), lrp_str, font=self.fonts["small"], fill=lrp_color)

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    # ─── Constructor Standings Card ────────────────────────────────────

    def render_constructor_standing(self, entry: Dict,
                                     is_live: bool = False,
                                     live_session: str = "") -> Image.Image:
        """
        Layout (128×32):
          [acc][logo][ TEAM NAME (big, team color)  ][PTS  ]
                     [ P# · wins                    ][ W   ]
          [═══════════════gap bar══════════════════════════]
        Team name occupies its own row for full width — no prefix competing for space.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        cid = entry.get("constructor_id", "")
        is_fav = entry.get("is_favorite", False)
        tc = get_team_color(cid)

        if is_fav:
            tint = tuple(max(0, int(c * 0.15)) for c in tc)
            draw.rectangle([0, 0, self.display_width - 1, self.display_height - 1], fill=tint)

        gap_h = max(2, self.display_height // 16)
        content_h = self.display_height - gap_h
        if self.show_gap_bar:
            self._draw_gap_bar(draw, entry, cid)
        self._draw_accent_bar(draw, cid, extra=1 if is_fav else 0)
        x = self.accent_bar_width + (1 if is_fav else 0) + 2

        # Logo: fills the content height (bigger on tall panels), width capped so
        # the team name still has room on narrow panels.
        logo_h = self._logo_box(content_h)
        logo_w = logo_h if self.is_tall else min(logo_h, self.constructor_logo_w)
        logo = self.logo_loader.get_team_logo(cid, logo_h, logo_w)
        if logo:
            ly = (content_h - logo.height) // 2
            img.paste(logo, (x, ly), logo)
            x += logo.width + 2

        # Fixed stat zone on the right
        stat_x = self.display_width - self.stat_zone_w + 1
        content_max_x = stat_x - 2

        # Team name: prefer the FULL name over a shortened one. Use the big
        # (position) font if the full name fits its width, else drop to the
        # smaller detail font if the full name fits that, else fall back to the
        # short form / truncation.
        avail = content_max_x - x
        full_name = _team_full(cid)
        if self._tw(draw, full_name, self.fonts["position"]) <= avail:
            name_font, team_name = self.fonts["position"], full_name
        elif self._tw(draw, full_name, self.fonts["detail"]) <= avail:
            name_font, team_name = self.fonts["detail"], full_name
        else:
            name_font = (self.fonts["position"]
                         if self._tw(draw, _team_short(cid), self.fonts["position"]) <= avail
                         else self.fonts["detail"])
            team_name = self._fit_team_name(draw, cid, name_font, avail)

        # Rows: left [name, P#, driver-split]; right [pts, wins, +last]. Spread to
        # fill height on tall panels, packed from top on 32-high (unchanged).
        sh = self._th(draw, "A", self.fonts["small"])
        name_h = self._th(draw, "Ay", name_font)
        pos_text = f"P{entry.get('position', '?')}"
        last_race_pts = int(entry.get("last_race_pts", 0)) if self.show_last_race_pts else 0
        team_drivers = entry.get("team_drivers", [])[:2] if self.show_driver_split else []
        has_row3 = bool(team_drivers) or last_race_pts > 0
        ys = self._spread_ys(content_h, [name_h] + [sh] * (2 if has_row3 else 1), top_pad=1)

        # ── Row 1: team name (left) + points (right) ─────────────────
        self._draw_text_outlined(draw, (x, ys[0]), team_name, name_font,
                                 fill=_team_color_bright(cid), outline=(0, 0, 0))
        pts_text = f"{int(entry.get('points', 0))}pt"
        self._draw_text_outlined(draw, (stat_x, ys[0] + 1), pts_text, self.fonts["detail"],
                                 fill=(255, 220, 50))

        # ── Row 2: P# (left) + wins (right) ──────────────────────────
        if ys[1] + 5 < content_h:
            pos_color = (255, 215, 0) if is_fav else (150, 150, 150)
            self._draw_text_outlined(draw, (x, ys[1]), pos_text, self.fonts["small"],
                                     fill=pos_color)
            wins = entry.get("wins", 0)
            self._draw_text_outlined(draw, (stat_x, ys[1]), f"{wins}W",
                                     self.fonts["small"], fill=(160, 160, 160))

        # ── Row 3: driver split, OR last-race points ─────────────────
        # The driver split spans the full width (it already shows recent form);
        # only fall back to the "+N" last-race stat when there's no split, so the
        # two never collide at the content/stat-zone boundary.
        if has_row3 and len(ys) > 2 and ys[2] + 4 < content_h:
            if team_drivers:
                tc_bright = _team_color_bright(cid, min_max=120)
                parts = [(d.get("code", "???"), str(int(d.get("points", 0)))) for d in team_drivers]
                d1_str = f"{parts[0][0]} {parts[0][1]}"
                draw.text((x, ys[2]), d1_str, font=self.fonts["small"], fill=tc_bright)
                if len(parts) >= 2:
                    d2_str = f"{parts[1][0]} {parts[1][1]}"
                    # Right-align to the panel edge (not the stat-zone boundary)
                    # so the second driver has the full width and never abuts.
                    d2_x = self.display_width - self.pad_x - self._tw(draw, d2_str, self.fonts["small"])
                    d1_right = x + self._tw(draw, d1_str, self.fonts["small"]) + 4
                    if d2_x > d1_right:
                        dim_color = tuple(max(0, int(c * 0.80)) for c in tc_bright)
                        draw.text((d2_x, ys[2]), d2_str, font=self.fonts["small"], fill=dim_color)
            elif last_race_pts > 0:
                lrp_str = f"+{last_race_pts}"
                lrp_color = (255, 200, 50) if last_race_pts >= 30 else (
                             (100, 210, 100) if last_race_pts >= 15 else (120, 120, 120))
                draw.text((stat_x, ys[2]), lrp_str, font=self.fonts["small"], fill=lrp_color)

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    # ─── Recent Race Results Card ──────────────────────────────────────

    def render_race_result(self, race: Dict) -> Image.Image:
        """
        Layout:
          [GP NAME                         DATE]
          [P1  CODE  TIME  |  P2  CODE  |  P3  CODE  ]
          [team bar        |  gap text   |  gap text  ]
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        results = race.get("results", [])
        race_name = race.get("race_name", "Grand Prix")
        short_name = race_name.replace("Grand Prix", "GP")

        # ── Header row ───────────────────────────────────────────────
        header_h = self._th(draw, "A", self.fonts["detail"]) + 1
        draw.rectangle([0, 0, self.display_width - 1, header_h + 1], fill=(20, 0, 0))

        short_name_trunc = self._truncate(draw, short_name, self.fonts["detail"],
                                          self.display_width - self.header_date_reserve)
        self._draw_text_outlined(draw, (3, 1), short_name_trunc, self.fonts["detail"], fill=F1_RED)

        # Date right-aligned in header
        if race.get("date"):
            try:
                raw = race["date"]
                dt = self._to_local_dt(raw + "T12:00:00Z" if "T" not in raw else raw)
                date_str = dt.strftime("%b %d").upper()
                dw = self._tw(draw, date_str, self.fonts["small"])
                self._draw_text_outlined(draw, (self.display_width - dw - 2, 1),
                                         date_str, self.fonts["small"], fill=(110, 110, 110))
            except (ValueError, TypeError):
                pass

        # ── Podium section ────────────────────────────────────────────
        podium_y = header_h + 2
        content_h = self.display_height - podium_y
        top_n = min(len(results), 3)
        if top_n == 0:
            return img

        section_w = self.display_width // top_n
        divider_color = (40, 40, 40)

        # Row positions within a podium column: [P# , CODE , gap/time]. Spread to
        # fill the column height on tall panels, packed on 32-high (unchanged).
        sh = self._th(draw, "A", self.fonts["small"])
        dh = self._th(draw, "A", self.fonts["detail"])
        row_ys = self._spread_ys(content_h, [sh, dh, sh], top_pad=3)

        for i in range(top_n):
            r = results[i]
            pos = r.get("position", i + 1)
            cid = r.get("constructor_id", "")
            tc = get_team_color(cid)
            medal = PODIUM_COLORS.get(pos, (180, 180, 180))
            x0 = i * section_w
            x1 = x0 + section_w - 1

            # Subtle team color background in section
            tint = tuple(max(0, int(c * 0.08)) for c in tc)
            draw.rectangle([x0, podium_y, x1, self.display_height - 1], fill=tint)

            # Team color accent top bar (thin)
            draw.rectangle([x0, podium_y, x1, podium_y + 1], fill=tc)

            # Divider line
            if i > 0:
                draw.line([(x0, podium_y), (x0, self.display_height - 1)], fill=divider_color)

            # Position label (medal colored)
            pos_label = f"P{pos}"
            py2 = podium_y + row_ys[0]
            self._draw_text_outlined(draw, (x0 + 2, py2), pos_label,
                                     self.fonts["small"], fill=medal)
            label_w = self._tw(draw, pos_label, self.fonts["small"])

            # Mini logo (top-right of section) — larger on tall panels
            logo_frac = 0.6 if self.is_tall else 0.45
            mini_logo = self.logo_loader.get_team_logo(
                cid, max_height=int(content_h * logo_frac), max_width=int(section_w * 0.42))
            logo_x = x1 - (mini_logo.width + 1) if mini_logo else x1
            logo_y_pos = podium_y + 2
            if mini_logo and logo_y_pos + mini_logo.height <= self.display_height:
                img.paste(mini_logo, (logo_x, logo_y_pos), mini_logo)

            # Position delta (+N gained / -N lost) — right of pos label, before logo
            grid_pos = r.get("grid", 0)
            if self.show_position_delta and grid_pos > 0:
                delta = grid_pos - pos
                if delta > 0:
                    delta_str = f"+{delta}"
                    delta_color = (0, 210, 80)
                elif delta < 0:
                    delta_str = str(delta)
                    delta_color = (220, 50, 50)
                else:
                    delta_str = ""
                if delta_str:
                    d_w = self._tw(draw, delta_str, self.fonts["small"])
                    available_right = (logo_x - 3) if mini_logo else (x1 - 2)
                    label_right = x0 + 2 + label_w + 2
                    d_x = available_right - d_w
                    if d_x > label_right:
                        draw.text((d_x, py2), delta_str,
                                  font=self.fonts["small"], fill=delta_color)

            # Driver name (surname if it fits the column, else code) on second row
            code_y = podium_y + row_ys[1]
            code_max_w = section_w - 4 - (mini_logo.width + 2 if mini_logo else 0)
            code_trunc = self._fit_driver_name(draw, r, self.fonts["detail"], code_max_w)
            self._draw_text_outlined(draw, (x0 + 2, code_y), code_trunc,
                                     self.fonts["detail"], fill=(240, 240, 240))

            # Gap/time or retirement status on third row
            status = r.get("status", "")
            gap_y = podium_y + row_ys[2]
            if gap_y + 5 < self.display_height:
                if self.show_dnf_status and status and status not in ("Finished", ""):
                    # Retired / lapped
                    if status.startswith("+") and "Lap" in status:
                        parts = status.split()
                        gap_str = f"+{parts[0].lstrip('+')}L"
                        gap_color = (180, 120, 40)
                    else:
                        gap_str = "RET"
                        gap_color = (180, 60, 60)
                    gap_trunc = self._truncate(draw, gap_str, self.fonts["small"], section_w - 4)
                    draw.text((x0 + 2, gap_y), gap_trunc,
                              font=self.fonts["small"], fill=gap_color)
                else:
                    if i == 0:
                        gap_str = r.get("time", "")
                        gap_color = (160, 160, 160)
                    else:
                        gap_str = r.get("time", r.get("gap", ""))
                        gap_color = (255, 190, 50)
                    if gap_str:
                        gap_trunc = self._truncate(draw, gap_str, self.fonts["small"], section_w - 4)
                        draw.text((x0 + 2, gap_y), gap_trunc,
                                  font=self.fonts["small"], fill=gap_color)

            # Fastest lap: 3×3 dot in top-right corner of section
            if self.show_fl_dot and r.get("fastest_lap", False):
                fl_x = x1 - 4
                fl_y = podium_y + 2
                draw.rectangle([fl_x, fl_y, fl_x + 2, fl_y + 2], fill=self.fl_dot_color)

            # Team color line at bottom
            draw.rectangle([x0 + 1, self.display_height - 2, x1 - 1, self.display_height - 1],
                           fill=tuple(max(0, int(c * 0.6)) for c in tc))

        return img

    # ─── Favorite Driver Race Highlight Card ───────────────────────────

    def render_race_header(self, race: Dict) -> Image.Image:
        """Name card that opens the race section.

        Local patch (repo patches/patch_f1_race_rows.py). Same furniture as the
        qualifying header so the two sections read as a pair, but titled with
        the race name itself rather than a session label.
        """
        # "Italian Grand Prix" is 18 characters and will not fit at 7x13 beside
        # the F1 logo, so the GP name goes on the title line in its short form
        # and the session type sits underneath -- the same two-line shape the
        # qualifying header uses, so the two openers read as a pair.
        name = race.get("race_name", "Grand Prix")
        return self._render_session_header(
            name.replace("Grand Prix", "GP").strip(), "GRAND PRIX",
            F1_RED, (40, 0, 0))

    # f1-live: the winner pop-up (asked for on 2026-09-13: "a checkered flag
    # with the winner's name in it"). Chequered bands at both ends; the Grand
    # Prix and WINNER in gold on top; the surname big, in the team's colour.
    _CHECK = 4
    WINNER_GOLD = (255, 205, 0)
    CHECK_WHITE = (235, 235, 235)

    def render_winner_card(self, last_name: str, constructor_id: str = "",
                           race_name: str = "") -> Image.Image:
        w, h = self.display_width, self.display_height
        img = Image.new("RGBA", (w, h), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        draw.fontmode = "1"
        c = self._CHECK
        band = 4 * c
        for x0 in (0, w - band):
            for y in range(0, h, c):
                for x in range(x0, x0 + band, c):
                    if (x // c + y // c) % 2 == 0:
                        draw.rectangle([x, y, x + c - 1, y + c - 1], fill=self.CHECK_WHITE)
        left, avail = band + 2, w - 2 * band - 4
        top_font = self._row_time_font()
        race = (race_name or "").replace("Grand Prix", "GP").strip().upper()
        tries = ["%s WINNER" % race] if race else []
        if race.endswith(" GP"):
            tries.append("%s WINNER" % race[:-3])
        top = next((t for t in tries if self._tw(draw, t, top_font) <= avail), "WINNER")
        draw.text((left + (avail - self._tw(draw, top, top_font)) // 2, 2), top,
                  font=top_font, fill=self.WINNER_GOLD)
        name = (last_name or "").upper()
        name_font = self._race_position_font()
        if self._tw(draw, name, name_font) > avail:
            name_font = self._race_name_font()
        name = self._truncate(draw, name, name_font, avail)
        nw, nh = self._tw(draw, name, name_font), self._th(draw, name, name_font)
        colour = get_team_color(constructor_id) if constructor_id else (255, 255, 255)
        y = 11 + max(0, (h - 11 - nh) // 2)
        self._draw_text_outlined(draw, (left + (avail - nw) // 2, y), name, name_font,
                                 fill=colour)
        return img

    def render_live_header(self, title: str, flag: Optional[str] = None,
                           lap: Optional[int] = None,
                           session_label: Optional[str] = None,
                           gap_label: Optional[str] = None,
                           total_laps: Optional[int] = None,
                           sprint: bool = False) -> Image.Image:
        """f1-live: live_race header. Same furniture as the finished-race
        name card. A flag keeps the usual colours and gets a solid badge at
        the end of the second line. The red flag came first (design B, chosen
        2026-09-12): the card is red already, so recolouring it -- the first
        version -- barely showed. The safety car and the VSC recoloured the
        card until 2026-09-13, when they were asked for as badges too:
        SAFETY CAR in yellow, VIRTUAL SC in a darker yellow.

        ``sprint`` recolours the card orange and makes the lap counter read
        "SPRINT 12/20" instead of "LAP 12/20" (2026-10-10, the Singapore
        sprint -- F1's feed types a sprint "Race", so the card read SINGAPORE
        GP with LIVE and LAP 12/20 was the only hint it was not Sunday).

        1.9.0 put the word in the chip instead, and the owner asked for the
        chip back: LIVE is what the chip says, in every session. The counter
        carries the word now, where it costs no width -- it replaces "LAP"
        rather than joining it -- and the orange is what reads from across
        the room. Sprint qualifying is timed and already names itself on the
        second line; it is not a sprint race and stays red.
        """
        badge = {
            # (text, fill, text colour[, short text for a crowded line])
            # YELLOW is a local yellow (TrackStatus 2), added 2026-10-12. It
            # shares the safety car's colour -- see _FLAG_RAIL -- so the badge
            # is the only thing that tells the two apart.
            "YELLOW": ("YELLOW FLAG", _SAFETY_CAR_BADGE, (0, 0, 0), "YEL"),
            "SC": ("SAFETY CAR", _SAFETY_CAR_BADGE, (0, 0, 0), "SC"),
            "VSC": ("VIRTUAL SC", _VSC_BADGE, (0, 0, 0), "VSC"),
            "RED": ("RED FLAG", _RED_FLAG_BADGE, (255, 255, 255)),
        }.get((flag or "").upper())

        # The lap count and the flag's badge go on the second line, which
        # this card already has and was not using. Cramming them into the
        # title made it 133px against 124 available before the LIVE chip was
        # even drawn, so the chip landed on top of a truncated "ITALIAN GP · S".
        # f1-live: with race_gap "auto" the rows' gap column alternates the way
        # the TV tower does, so the header has to say which is up -- "+5.3" to
        # the leader and "+5.3" to the car ahead are the same four characters.
        # A flag badge wins the line: a safety car matters more than the label,
        # and the mode is still readable from the numbers themselves once you
        # know to look (leader gaps climb down the order, intervals do not).
        subtitle = ""
        if lap:
            # "LAP 49/51", as the tower shows it: the count on its own does not
            # say how much race is left (2026-09-26). total_laps is in the feed
            # already -- LapCount.TotalLaps, carried on every snapshot.
            # On a sprint the word SPRINT takes the place of LAP rather than
            # being added to the line, so saying which race it is costs two
            # characters, not a whole label (2026-10-10).
            counter = "SPRINT" if sprint else "LAP"
            subtitle = ("%s %s/%s" % (counter, lap, total_laps) if total_laps
                        else "%s %s" % (counter, lap))
            if gap_label and not badge:
                subtitle = "%s  %s" % (subtitle, gap_label)
        elif session_label:
            # Practice and qualifying have no lap counter, and the title is
            # the Grand Prix -- this is what says which session is on.
            subtitle = session_label.upper()
        if badge and not subtitle:
            subtitle = " "      # keep the two-line layout: the badge needs its line

        # Measure the chip first so the title truncates clear of it.
        probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        chip_font = self.fonts["position"]
        chip_w = self._tw(probe, "LIVE", chip_font) + 5
        img = self._render_session_header(
            title, subtitle,
            _SPRINT_ORANGE if sprint else F1_RED,
            _SPRINT_BAR if sprint else (40, 0, 0),
            reserve_right=chip_w, badge=badge)
        draw = ImageDraw.Draw(img)
        draw.fontmode = "1"
        label = "LIVE"
        f = chip_font
        lw = self._tw(draw, label, f)
        lh = self._th(draw, label, f)
        lx = self.display_width - lw - 3
        draw.rectangle([lx - 2, 2, self.display_width - 1, 3 + lh], fill=(150, 0, 0))
        self._draw_text_outlined(draw, (lx, 3), label, f, fill=(255, 255, 255))
        draw.rectangle([0, 0, self.display_width - 1, 1],
                       fill=_rail_colour(flag, sprint))
        return img

    def _race_position_font(self):
        """Font for the finishing position on a race row.

        Local patch (repo patches/patch_f1_race_rows.py). One tier above the
        rest of the row so the position reads first. Cached: _load_font() hits
        the filesystem and this is called once per card.

        Only on short panels. At >=48px the renderer's own tier already picks a
        large face and overriding it here would shrink the number.
        """
        cached = getattr(self, "_race_pos_font_cache", None)
        if cached is not None:
            return cached
        font = self.fonts["position"]
        if not self.is_tall:
            try:
                bigger = self._load_font("9x15.bdf", 15)
                if bigger is not None:
                    font = bigger
            except Exception:
                self.logger.debug("9x15.bdf unavailable; race positions stay at "
                                  "the default size")
        self._race_pos_font_cache = font
        return font

    def _race_name_font(self):
        """Font for the driver surname on a race row.

        Local patch. Bigger than the 6x10 the rest of the row uses, but a tier
        below the position number so the number still leads. 7x13 is the
        largest that fits: measured against the top ten at Monza, the usable
        width between the accent bar and the team logo is 99px, and
        "P3 VERSTAPPEN" needs 91px at 7x13 against 111px at 9x15 -- 9x15
        overflows ANTONELLI, VERSTAPPEN and COLAPINTO, which would silently
        collapse them back to the three-letter code.

        Cached; only on short panels, for the same reason as the number.
        """
        cached = getattr(self, "_race_name_font_cache", None)
        if cached is not None:
            return cached
        font = self.fonts["position"]
        if not self.is_tall:
            try:
                bigger = self._load_font("7x13.bdf", 13)
                if bigger is not None:
                    font = bigger
            except Exception:
                self.logger.debug("7x13.bdf unavailable; race names stay at "
                                  "the default size")
        self._race_name_font_cache = font
        return font

    def _row_time_font(self):
        """Font for the times on a driver card's second line, and for the next
        session's time on the upcoming card.

        f1-live, 2026-09-12. The user found both hard to read from across the
        room ("make the F1 times on the cards a little bigger"; "make the race
        time easier to read"). They were in the 4x6 faces, 6px on a 32px card,
        the smallest type on the wall. 5x8 is one step up and still fits:
        "1:31.824" is 40px and "+0.011" 30px of the ~99px between the accent
        bar and the logo, and "RACE 9:00A" is 50px of the upcoming card's
        58px text column. 6x10 would not fit that column with the label.

        Short panels only, like the position and name fonts; cached.
        """
        cached = getattr(self, "_row_time_font_cache", None)
        if cached is not None:
            return cached
        font = self.fonts["detail"]
        if not self.is_tall:
            try:
                bigger = self._load_font("5x8.bdf", 8)
                if bigger is not None:
                    font = bigger
            except Exception:
                self.logger.debug("5x8.bdf unavailable; times stay at the "
                                  "default size")
        self._row_time_font_cache = font
        return font

    def _period_dot(self, font) -> List[Tuple[int, int]]:
        """Pixels of the full stop _draw_time_text draws in `font`, relative to
        where that character's cell is drawn: the colon's lower dot. Empty for
        any face but the 5x8 time font, whose own full stop is fine to use.

        f1-live (2026-09-12): 5x8's "." is a small plus sign, three rows tall
        and dipping below the digits. On the panel "1:31.824" read as a comma
        and "+0.011" as "+0+011". The colon's dot is the same 2x2 block the
        time already carries. Cached."""
        if font is not getattr(self, "_row_time_font_cache", None) or font is self.fonts["detail"]:
            return []
        cached = getattr(self, "_period_dot_cache", None)
        if cached is not None:
            return cached
        img = Image.new("L", (24, 24))
        d = ImageDraw.Draw(img)
        d.fontmode = "1"
        d.text((0, 0), ":", font=font, fill=255)
        px = img.load()
        pts = [(x, y) for y in range(24) for x in range(24) if px[x, y] > 127]
        rows = sorted({y for _x, y in pts})
        split, widest = None, 1
        for a, b in zip(rows, rows[1:]):     # the colon's two dots: the widest gap
            if b - a > widest:
                split, widest = b, b - a
        dot = [(x, y) for x, y in pts if split is not None and y >= split]
        self._period_dot_cache = dot
        return dot

    def _draw_time_text(self, draw: ImageDraw.ImageDraw, xy: Tuple[int, int],
                        text: str, font, fill, outlined: bool = True) -> None:
        """Draw a lap time, race time or gap, with each "." drawn as the colon's
        lower dot in the 5x8 time font (see _period_dot). Anything else is drawn
        exactly as before."""
        dot = self._period_dot(font) if "." in text else []
        if not dot:
            if outlined:
                self._draw_text_outlined(draw, xy, text, font, fill=fill)
            else:
                draw.text(xy, text, font=font, fill=fill)
            return
        x, y = xy
        parts = text.split(".")
        for i, part in enumerate(parts):
            if part:
                if outlined:
                    self._draw_text_outlined(draw, (x, y), part, font, fill=fill)
                else:
                    draw.text((x, y), part, font=font, fill=fill)
                x += int(round(draw.textlength(part, font=font)))
            if i < len(parts) - 1:
                for ox, oy in dot:
                    draw.point((x + ox, y + oy), fill=fill)
                x += int(round(draw.textlength(".", font=font)))

    # f1-live: the fastest-lap stopwatch (2026-09-13). Purple is what F1's own
    # timing uses for the fastest; the lap time beside it is a lighter orchid,
    # so it reads as neither part of the stopwatch nor of the white gap.
    # f1-live: Pirelli's own colours. HARD is deliberately a shade off white:
    # pure white on a 4mm panel is hard to tell from ordinary white text at a
    # glance, which the mock-up showed before any of this was built.
    TYRE_COLORS = {
        "SOFT": (218, 41, 28),
        "MEDIUM": (255, 242, 0),
        "HARD": (205, 205, 200),
        "INTERMEDIATE": (67, 176, 42),
        "WET": (0, 103, 173),
    }
    # A ring, not a disc: at five pixels a filled dot reads as a full stop.
    _TYRE_RING = (" ### ",
                  "#   #",
                  "#   #",
                  "#   #",
                  " ### ")
    # Beside the badge there is height to spare and no number to sit next to,
    # so the ring can be bigger and read from further back.
    _TYRE_RING_BIG = ("  ###  ",
                      " #   # ",
                      "#     #",
                      "#     #",
                      "#     #",
                      " #   # ",
                      "  ###  ")

    FL_PURPLE = (170, 70, 255)
    FL_TIME = (240, 130, 255)
    _FL_ICON = ("..#..", ".###.", ".###.", "#####", "#####", "#####", ".###.")
    _FL_HAND = ((2, 3), (2, 4), (3, 4))

    def _draw_incident_marker(self, draw, kind: str, x: int, y0: int,
                              y1: int) -> None:
        """Race control's box on a driver row: x is its left edge, rows y0..y1
        the position number's ink, so it is the same height on every row
        whatever size the name came out. Red for a penalty, yellow for
        anything short of one. The "!" is cut into it: unlit on the yellow
        box, white on the red one."""
        w = _INCIDENT_BOX_W
        if x + w > self.display_width or y1 - y0 < 7:
            return
        if kind == "penalty":
            fill, glyph = _INCIDENT_RED, (255, 255, 255)
        else:
            fill, glyph = _INCIDENT_NOTED, (0, 0, 0)
        draw.rectangle([x, y0, x + w - 1, y1], fill=fill)
        gx = x + (w - 2) // 2
        draw.rectangle([gx, y0 + 2, gx + 1, y1 - 5], fill=glyph)
        draw.rectangle([gx, y1 - 3, gx + 1, y1 - 2], fill=glyph)

    def _draw_fastest_lap(self, draw, x: int, y: int, right_limit: int,
                          lap_time: str, font) -> None:
        """The stopwatch at (x, y), then the lap time if it fits before
        right_limit -- a digit shorter at a time, down to whole seconds -- so
        nothing is drawn past right_limit."""
        icon_w = len(self._FL_ICON[0])
        if x + icon_w > right_limit:
            return
        for dy, line in enumerate(self._FL_ICON):
            for dx, ch in enumerate(line):
                if ch == "#":
                    draw.point((x + dx, y + dy), fill=self.FL_PURPLE)
        for dx, dy in self._FL_HAND:
            draw.point((x + dx, y + dy), fill=(240, 240, 240))
        text = lap_time.strip()
        if not text:
            return
        tries = [text]
        if "." in text:
            head, frac = text.split(".", 1)
            tries += [head + "." + frac[:n] for n in range(len(frac) - 1, 0, -1)] + [head]
        tx = x + icon_w + 3
        for t in tries:
            if tx + self._tw(draw, t, font) <= right_limit:
                self._draw_time_text(draw, (tx, y), t, font, self.FL_TIME)
                return

    def _draw_tyre(self, draw, entry: Dict, logo_x: int, row2: int, font) -> int:
        """Compound ring and laps-on-it, right-aligned against the team logo.

        Returns the x it starts at, so the caller can stop the fastest-lap
        time before it -- the one collision the mock-ups turned up. Returns
        None when there is nothing to draw, and the caller keeps the
        places-gained figure it would otherwise have replaced.
        """
        colour = self.TYRE_COLORS.get(str(entry.get("tyre") or "").upper())
        if not colour:
            return None
        age = entry.get("tyre_age")
        try:
            age_val = int(age) if age is not None else None
        except (TypeError, ValueError):
            age_val = None
        # A set that has not completed a lap says NEW rather than 0, for the
        # one lap it is true (2026-09-26, watching cars leave the pits under
        # the safety car: "put the New tag for 1 lap then start the counter").
        # A scrubbed set is not caught by this: the feed counts the laps
        # already on it, so it starts at those rather than at zero.
        if age_val is None:
            age_text = ""
        elif age_val <= 0:
            age_text = "NEW"
        else:
            age_text = str(age_val)
        ring_w = len(self._TYRE_RING[0])
        x = logo_x - 2 - (self._tw(draw, age_text, font) + 2 if age_text else 0) - ring_w
        if x < 20:                      # no room on a narrow panel: skip it
            return None
        for dy, line in enumerate(self._TYRE_RING):
            for dx, ch in enumerate(line):
                if ch == "#":
                    draw.point((x + dx, row2 + 1 + dy), fill=colour)
        if age_text:
            draw.text((x + ring_w + 2, row2), age_text, font=font,
                      fill=(170, 170, 170))
        return x

    def _tyre_colour(self, entry: Dict):
        """The compound colour for a row, or None when there is nothing to draw."""
        return self.TYRE_COLORS.get(str(entry.get("tyre") or "").upper())

    def _draw_tyre_beside_logo(self, draw, colour, logo_x: int, height: int) -> None:
        """The ring in the band between the driver name and the team badge.

        Nothing else lives there, so the places-gained figure below keeps its
        place. The caller has already shortened the name to make room -- the
        name is allowed to run to the badge otherwise, and a long one would
        have been drawn straight through this.
        """
        glyph = self._TYRE_RING_BIG
        x = logo_x - len(glyph[0]) - 2
        y = (height - len(glyph)) // 2
        for dy, line in enumerate(glyph):
            for dx, ch in enumerate(line):
                if ch == "#":
                    draw.point((x + dx, y + dy), fill=colour)

    def render_race_row(self, entry: Dict, live: bool = False,
                        flag: Optional[str] = None) -> Image.Image:
        """One finisher, as a full card.

        Local patch (repo patches/patch_f1_race_rows.py). Deliberately NOT a
        call into _render_driver_row(): that one puts the lap time on line 1
        beside the name, which squeezes the name down to the 3-letter code and
        is what qualifying wants. Here the time drops to line 2, which leaves
        line 1 wide enough for the surname.

        Line 1:  P<pos>  SURNAME
        Line 2:  time or gap (left)        places gained/lost (right, by logo)
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing, as elsewhere in this renderer: pixel fonts go
        # muddy on a 1:1 LED matrix otherwise.
        draw.fontmode = "1"

        cid = entry.get("constructor_id", "")
        tc = get_team_color(cid)
        self._draw_accent_bar(draw, cid)
        x = self.accent_bar_width + 2

        content_h = self.display_height
        row_logo_w = self._row_logo_box(content_h)
        logo_x = self.display_width - row_logo_w - 2
        content_max_x = logo_x - 2
        # Decided before the name is measured: in "beside_logo" the ring sits
        # where a long surname would otherwise reach, so the name has to be
        # given a nearer right edge rather than being drawn through it.
        beside_logo = (live and self.show_tyres
                       and self.tyre_position == "beside_logo"
                       and self._tyre_colour(entry) is not None)
        if beside_logo:
            content_max_x -= len(self._TYRE_RING_BIG[0]) + 2
        # The same for race control's box: the name gives it room, stepping
        # down a size if it must (in the mock-ups VERSTAPPEN ran into the badge).
        if entry.get("incident"):
            content_max_x -= _INCIDENT_BOX_W + 4

        pos_font = self._race_position_font()
        pos_text = "P%s" % entry.get("position", "?")
        ph = self._th(draw, pos_text, pos_font)
        # f1-live: the time line in 5x8, not the 4x6 detail face (2026-09-12).
        line2_font = self._row_time_font()
        sh = self._th(draw, "A", line2_font)
        ys = self._spread_ys(content_h, [ph, sh])
        top, row2 = ys[0], ys[1]

        self._draw_text_outlined(draw, (x, top), pos_text, pos_font,
                                 fill=(200, 200, 200))
        px = x + self._tw(draw, pos_text, pos_font) + 3
        name_font = self._race_name_font()
        # A step down in size before giving the surname up for the code.
        name, name_font = self._fit_driver_name_scaled(
            draw, entry, [name_font, self.fonts["position"]], content_max_x - px)
        # Sit the number and the name on a common baseline, measured from the
        # rendered GLYPHS. The number is 9x15 and the name 6x10, and offsetting
        # by the difference in font height put the surname four rows low, so it
        # read as detached from its own number. Qualifying escapes this by
        # drawing both in one font.
        #
        # Do NOT use draw.textbbox() here: on these bitmap faces it returns the
        # advance box, not the ink. Measured, "P4" in 9x15 reports (0,1,18,16)
        # -- the full 15px box with a zero ink offset -- which makes any
        # "ink-aligned" formula built on it collapse back to the box maths it
        # was meant to replace. font.getmask().getbbox() gives the true extent:
        # "P4" inks rows 2-11 of its box, "NORRIS" rows 1-7 of its own.
        name_y = top + max(0, ph - self._th(draw, "A", name_font))
        pos_ink = None
        try:
            pos_ink = pos_font.getmask(pos_text, mode="1").getbbox()
            name_ink = name_font.getmask(name, mode="1").getbbox()
            if pos_ink and name_ink:
                name_y = top + pos_ink[3] - name_ink[3]
        except Exception:
            pass    # keep the box-based fallback rather than fail to draw
        # Surname in the team's colour. The accent bar and the underline already
        # carry it, so the name reinforces the same cue rather than introducing
        # a new one -- and on a scrolling ticker the colour is readable long
        # before the letters are.
        self._draw_text_outlined(draw, (px, name_y), name, name_font, fill=tc)

        # Race control's box just past the name, as on the broadcast tower. The
        # name keeps the team colour: the box is an extra mark rather than a
        # recolour, because the colour already means the team. Two colours, as
        # the TV has them: yellow for noted, red for investigated or penalised.
        if entry.get("incident"):
            nw = self._tw(draw, name, name_font)
            if pos_ink:
                y0, y1 = top + pos_ink[1], top + pos_ink[3] - 1
            else:
                y0, y1 = name_y, name_y + self._th(draw, "A", name_font) - 1
            self._draw_incident_marker(draw, str(entry.get("incident")),
                                       px + nw + 3, y0, y1)

        # Line 2 left: time for the winner, gap for the rest. A driver who was
        # lapped or retired gets the reason instead -- their "gap" is a figure
        # from a different lap and means nothing to a reader.
        status = str(entry.get("status", ""))
        if status and status != "Finished" and not status.startswith("+"):
            line2, line2_fill = status.upper()[:9], (220, 140, 60)
        else:
            line2 = entry.get("time", "") or ""
            # Trim a race duration ("1:23:45.678" -> "1:23:45"), never a
            # lap time. A practice or qualifying row's "1:34.077" IS the
            # figure, and cut to "1:34" the whole top ten reads alike --
            # the regression the qualifying rows once had. Two colons is a
            # duration; one is a lap.
            if (line2 and "." in line2 and not line2.startswith("+")
                    and line2.count(":") >= 2):
                line2 = line2.rsplit(".", 1)[0]
            line2_fill = (210, 210, 210)
        line2_end = x
        if line2:
            line2_shown = self._truncate(draw, line2, line2_font, content_max_x - x)
            self._draw_time_text(draw, (x, row2), line2_shown, line2_font, line2_fill)
            line2_end = x + self._tw(draw, line2_shown, line2_font)

        # Line 2 right: the tyre if we have one, else places gained or lost,
        # tucked against the team logo. Both want the same strip of row, and
        # during a race the compound and its age say more than how many places
        # a car is up on its grid slot (2026-09-26).
        right_limit = content_max_x
        if beside_logo:
            self._draw_tyre_beside_logo(draw, self._tyre_colour(entry), logo_x,
                                        content_h)
        tyre_x = (self._draw_tyre(draw, entry, logo_x, row2, line2_font)
                  if (live and self.show_tyres and not beside_logo) else None)
        if tyre_x is not None:
            right_limit = tyre_x - 3
        grid_pos = entry.get("grid", 0)
        pos_val = entry.get("position", 0)
        if tyre_x is None and self.show_position_delta and grid_pos > 0 and pos_val > 0:
            delta = grid_pos - pos_val
            if delta != 0:
                delta_str = "+%d" % delta if delta > 0 else str(delta)
                delta_color = (0, 210, 80) if delta > 0 else (220, 50, 50)
                d_w = self._tw(draw, delta_str, line2_font)
                d_x = logo_x - d_w - 2
                if d_x > x + 20:
                    draw.text((d_x, row2), delta_str, font=line2_font,
                              fill=delta_color)
                    right_limit = d_x - 3

        # f1-live: the race's fastest lap on the live board (asked for on
        # 2026-09-13, picked from mock-ups): a purple stopwatch after the gap,
        # and the lap time beside it in its own colour.
        live_fl = bool(live and entry.get("fastest_lap", False))
        if live_fl:
            self._draw_fastest_lap(draw, line2_end + 3, row2, right_limit,
                                   str(entry.get("fastest_lap_time") or ""), line2_font)

        logo = self._row_badge(cid, row_logo_w)
        if logo:
            img.paste(logo, (self.display_width - logo.width - 2,
                             self._row_logo_y(content_h, logo.height, live)), logo)

        # The upstream corner dot, for finished races; a live row has the
        # stopwatch instead.
        if self.show_fl_dot and entry.get("fastest_lap", False) and not live_fl:
            draw.rectangle([self.display_width - 4, 2, self.display_width - 2, 4],
                           fill=self.fl_dot_color)

        draw.rectangle([self.accent_bar_width, content_h - 2,
                        self.display_width - 1, content_h - 1],
                       fill=tuple(max(0, int(c * 0.4)) for c in tc))

        # Live marker. A badge on the section's intro card alone would be seen
        # almost never: one 128px card is on screen ~5s of a 342s strip cycle,
        # so the header is up 1.5% of the time and a glance during a race lands
        # on a driver row. A live row is otherwise indistinguishable from a
        # finished-race row -- both show a gap. This rail runs unbroken along
        # the top of every card in the live block, so the whole section reads as
        # live from any glance. Drawn last so nothing paints over it.
        #
        # Since 2026-10-11 the flag colours it too, by exactly the argument
        # above: the SAFETY CAR badge rides the header, so for the other 98.5%
        # of the cycle the rows gave no sign a flag was out. Same helper as the
        # header uses, so the two cannot drift apart.
        if live:
            draw.rectangle([0, 0, self.display_width - 1, 1],
                           fill=_rail_colour(flag))
        return img

    def render_favorite_race_card(self, race: Dict, result: Dict) -> Image.Image:
        """
        Full-width single-driver card shown when the favorite driver finishes
        outside the podium. Shows position, driver code, gap, delta, and points.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        cid = result.get("constructor_id", "")
        pos = result.get("position", 0)
        tc = get_team_color(cid)
        tc_bright = _team_color_bright(cid)

        # Subtle team background tint
        tint = tuple(max(0, int(c * 0.10)) for c in tc)
        draw.rectangle([0, 0, self.display_width - 1, self.display_height - 1], fill=tint)

        # ── Header (same style as podium card) ─────────────────────────
        header_h = self._th(draw, "A", self.fonts["detail"]) + 1
        draw.rectangle([0, 0, self.display_width - 1, header_h + 1], fill=(20, 0, 0))
        race_name = race.get("race_name", "Grand Prix").replace("Grand Prix", "GP")
        name_trunc = self._truncate(draw, race_name, self.fonts["detail"],
                                    self.display_width - self.header_date_reserve)
        self._draw_text_outlined(draw, (3, 1), name_trunc, self.fonts["detail"], fill=F1_RED)
        if race.get("date"):
            try:
                raw = race["date"]
                dt = self._to_local_dt(raw + "T12:00:00Z" if "T" not in raw else raw)
                date_str = dt.strftime("%b %d").upper()
                dw = self._tw(draw, date_str, self.fonts["small"])
                self._draw_text_outlined(draw, (self.display_width - dw - 2, 1),
                                         date_str, self.fonts["small"], fill=(110, 110, 110))
            except (ValueError, TypeError):
                pass

        self._draw_accent_bar(draw, cid)
        x = self.accent_bar_width + 3
        content_y = header_h + 3

        # ── Team logo (right side) ──────────────────────────────────────
        logo = self.logo_loader.get_team_logo(
            cid,
            max_height=self.display_height - header_h - 4,
            max_width=int(self.display_width * 0.20))
        logo_left = self.display_width
        if logo:
            logo_x = self.display_width - logo.width - 3
            logo_y = header_h + (self.display_height - header_h - logo.height) // 2
            img.paste(logo, (logo_x, logo_y), logo)
            logo_left = logo_x - 3

        # ── Row 1: position + driver code ──────────────────────────────
        pos_label = f"P{pos}"
        pos_color = (180, 180, 180)
        self._draw_text_outlined(draw, (x, content_y), pos_label,
                                 self.fonts["position"], fill=pos_color)
        pos_w = self._tw(draw, pos_label, self.fonts["position"])

        # Name is bounded by the team logo on the right (a different row from the
        # header date, so no header_date_reserve here); the gap/status drawn after
        # it has its own overlap checks below.
        code_x = x + pos_w + 4
        code_trunc = self._fit_driver_name(draw, result, self.fonts["position"],
                                           logo_left - code_x)
        self._draw_text_outlined(draw, (code_x, content_y), code_trunc,
                                 self.fonts["position"], fill=tc_bright)

        # Gap / status (right-aligned before logo)
        status = result.get("status", "")
        if self.show_dnf_status and status and status not in ("Finished", ""):
            if status.startswith("+") and "Lap" in status:
                parts = status.split()
                gap_str = f"+{parts[0].lstrip('+')}L"
                gap_color = (180, 120, 40)
            else:
                gap_str = "RET"
                gap_color = (180, 60, 60)
        else:
            gap_str = result.get("time", result.get("gap", ""))
            gap_color = (255, 190, 50)

        if gap_str:
            code_right = code_x + self._tw(draw, code_trunc, self.fonts["position"]) + 4
            avail_gap = logo_left - code_right
            if avail_gap > 18:
                gap_trunc = self._truncate(draw, gap_str, self.fonts["small"], avail_gap)
                g_x = logo_left - self._tw(draw, gap_trunc, self.fonts["small"])
                if g_x > code_right:
                    draw.text((g_x, content_y + 2), gap_trunc,
                              font=self.fonts["small"], fill=gap_color)

        # ── Row 2: position delta + points scored ──────────────────────
        row2_y = content_y + self._th(draw, pos_label, self.fonts["position"]) + 2
        if row2_y + 4 < self.display_height - 2:
            cur_x = x
            # Position delta
            grid_pos = result.get("grid", 0)
            if self.show_position_delta and grid_pos > 0:
                delta = grid_pos - pos
                if delta > 0:
                    delta_str, delta_color = f"+{delta}", (0, 210, 80)
                elif delta < 0:
                    delta_str, delta_color = str(delta), (220, 50, 50)
                else:
                    delta_str, delta_color = "=0", (120, 120, 120)
                draw.text((cur_x, row2_y), delta_str,
                          font=self.fonts["small"], fill=delta_color)
                cur_x += self._tw(draw, delta_str, self.fonts["small"]) + 4

            # Points scored this race
            pts = result.get("points", 0)
            if pts > 0:
                pts_str = f"+{int(pts)}pts"
                pts_color = (255, 220, 50)
            else:
                pts_str = "0pts"
                pts_color = (80, 80, 80)
            if cur_x + self._tw(draw, pts_str, self.fonts["small"]) < logo_left:
                draw.text((cur_x, row2_y), pts_str,
                          font=self.fonts["small"], fill=pts_color)

        # Team color bottom bar
        draw.rectangle([0, self.display_height - 2,
                         self.display_width - 1, self.display_height - 1],
                        fill=tuple(max(0, int(c * 0.6)) for c in tc))

        return img

    # ─── Race Points Haul Card ─────────────────────────────────────────

    def render_race_points_haul(self, race: Dict, top_n: int = 5) -> Image.Image:
        """
        Bar chart of points scored per driver in a race.
        Uses race["all_results"] (full 20-driver list) when available,
        falling back to race["results"].
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        all_results = race.get("all_results", race.get("results", []))
        # Only drivers who scored points, sorted by points descending
        point_scorers = sorted(
            [r for r in all_results if float(r.get("points", 0)) > 0],
            key=lambda r: float(r.get("points", 0)),
            reverse=True)[:top_n]

        race_name = race.get("race_name", "Grand Prix")
        short_name = race_name.replace("Grand Prix", "GP")

        # Header
        header_h = self._th(draw, "A", self.fonts["detail"]) + 1
        draw.rectangle([0, 0, self.display_width - 1, header_h + 1], fill=(20, 0, 0))
        title = f"{short_name} PTS"
        title_trunc = self._truncate(draw, title, self.fonts["detail"],
                                     self.display_width - 4)
        self._draw_text_outlined(draw, (3, 1), title_trunc,
                                 self.fonts["detail"], fill=F1_RED)

        if not point_scorers:
            return img

        content_y = header_h + 2
        content_h = self.display_height - content_y - 1
        n = len(point_scorers)
        row_h = max(4, content_h // n)

        max_pts = float(point_scorers[0].get("points", 25))
        if max_pts <= 0:
            max_pts = 25.0

        # Layout columns
        accent_w = 2
        code_x = accent_w + 2
        code_field_w = self._tw(draw, "NOR", self.fonts["small"]) + 1
        pts_str_max = self._tw(draw, "26", self.fonts["small"]) + 2
        bar_x0 = code_x + code_field_w + 2
        bar_x1 = self.display_width - pts_str_max - 2
        bar_available = max(1, bar_x1 - bar_x0)

        for i, r in enumerate(point_scorers):
            row_y = content_y + i * row_h
            if row_y >= self.display_height - 1:
                break

            cid = r.get("constructor_id", "")
            tc = get_team_color(cid)
            tc_bright = _team_color_bright(cid, min_max=120)
            pts = float(r.get("points", 0))
            code = r.get("code", "???")

            row_bot = min(row_y + row_h - 1, self.display_height - 2)

            # Team accent bar on left
            draw.rectangle([0, row_y, accent_w - 1, row_bot], fill=tc)

            # Driver code
            code_trunc = self._truncate(draw, code, self.fonts["small"], code_field_w)
            text_h = self._th(draw, "A", self.fonts["small"])
            cy = row_y + max(0, (row_h - text_h) // 2)
            draw.text((code_x, cy), code_trunc, font=self.fonts["small"], fill=tc_bright)

            # Points bar (team color fill)
            fill_ratio = pts / max_pts
            fill_w = max(1, int(bar_available * fill_ratio))
            bar_top = row_y + 1
            bar_bot = row_bot - 1
            if bar_bot > bar_top:
                bar_color = tuple(max(0, int(c * 0.55)) for c in tc)
                draw.rectangle([bar_x0, bar_top, bar_x0 + fill_w, bar_bot],
                               fill=bar_color)

            # Points number right-aligned
            pts_int = int(pts) if pts == int(pts) else pts
            pts_str = str(pts_int)
            pts_w = self._tw(draw, pts_str, self.fonts["small"])
            pts_x = self.display_width - pts_w - 2
            draw.text((pts_x, cy), pts_str, font=self.fonts["small"], fill=(200, 200, 200))

            # Row separator
            if i < n - 1 and row_y + row_h < self.display_height - 1:
                draw.line([(2, row_y + row_h - 1),
                           (self.display_width - 2, row_y + row_h - 1)],
                          fill=(25, 25, 25))

        return img

    # ─── Recent Race Winners Summary Card ─────────────────────────────

    def render_recent_winners_card(self, recent_races: List[Dict]) -> Image.Image:
        """
        Compact summary card: one row per recent race showing the winner.
        Row: team accent bar | race short name | team name | winner code.
        Shown at the start of the recent races scroll section.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        n = len(recent_races)

        # Header
        header_h = self._th(draw, "A", self.fonts["detail"]) + 1
        draw.rectangle([0, 0, self.display_width - 1, header_h + 1], fill=(20, 0, 0))
        title = f"WINNERS L{n}"
        title_w = self._tw(draw, title, self.fonts["detail"])
        self._draw_text_outlined(draw, ((self.display_width - title_w) // 2, 1),
                                 title, self.fonts["detail"], fill=F1_RED)

        content_y = header_h + 2
        content_h = self.display_height - content_y - 1
        row_h = max(5, content_h // max(1, n))

        for i, race in enumerate(recent_races):
            row_y = content_y + i * row_h
            if row_y >= self.display_height - 2:
                break

            results = race.get("results", [])
            if not results:
                continue

            winner = results[0]
            cid = winner.get("constructor_id", "")
            code = winner.get("code", "???")
            tc = get_team_color(cid)
            tc_bright = _team_color_bright(cid, min_max=130)

            row_bot = min(row_y + row_h - 1, self.display_height - 2)

            # Team accent bar
            draw.rectangle([0, row_y, 2, row_bot], fill=tc)

            # Race name (short)
            race_name = race.get("race_name", "")
            short = (race_name
                     .replace("Grand Prix", "GP")
                     .replace("Las Vegas", "LV")
                     .replace("Abu Dhabi", "Abu D")
                     .replace("Saudi Arabian", "Saudi"))

            text_h = self._th(draw, "A", self.fonts["small"])
            cy = row_y + max(0, (row_h - text_h) // 2)

            # Right side: winner code then team name (left of code)
            code_w = self._tw(draw, code, self.fonts["small"])
            code_x = self.display_width - code_w - 2
            draw.text((code_x, cy), code, font=self.fonts["small"], fill=tc_bright)

            team_abbr = _team_short(cid)
            team_dim = tuple(max(0, int(c * 0.55)) for c in tc_bright)
            team_w = self._tw(draw, team_abbr, self.fonts["small"])
            team_x = code_x - team_w - 3

            # Race name on left
            race_max_w = max(10, team_x - 6)
            race_trunc = self._truncate(draw, short, self.fonts["small"], race_max_w)
            draw.text((4, cy), race_trunc, font=self.fonts["small"], fill=(140, 140, 140))

            # Team name between race and code (if it fits)
            race_right = 4 + self._tw(draw, race_trunc, self.fonts["small"]) + 2
            if team_x > race_right:
                draw.text((team_x, cy), team_abbr, font=self.fonts["small"], fill=team_dim)

            # Row separator
            if i < n - 1 and row_y + row_h < self.display_height - 1:
                draw.line([(2, row_y + row_h - 1),
                           (self.display_width - 2, row_y + row_h - 1)],
                          fill=(25, 25, 25))

        return img

    # ─── Shared Driver Row ─────────────────────────────────────────────

    def _render_driver_row(self, entry: Dict, time_key: str = "",
                           gap_key: str = "", show_eliminated: bool = False,
                           session_label: str = "") -> Image.Image:
        """Driver row used by qualifying, practice, sprint."""
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        cid = entry.get("constructor_id", "")
        tc = get_team_color(cid)
        self._draw_accent_bar(draw, cid)
        x = self.accent_bar_width + 2

        content_h = self.display_height
        # Team logo on the right — bigger on tall panels. Reserve exactly the
        # width it occupies (it's drawn at the same fraction below).
        row_logo_w = self._row_logo_box(content_h)
        content_max_x = self.display_width - (row_logo_w + 4)

        # Local patch: same shape as render_race_row -- the name owns line 1 and
        # the time drops to line 2. Keeping the time beside the name is what
        # forced the surname back to a three-letter code: measured on Monza,
        # "P1 ANTONELLI 1:19.331" needs 105px of the 99px available even at the
        # old 6x10, so ANTONELLI and VERSTAPPEN were already rendering as ANT
        # and VER. Moving the time down frees the whole line for the name.
        pos_font = self._race_position_font()
        name_font = self._race_name_font()
        pos_text = f"P{entry.get('position', '?')}"
        ph = self._th(draw, pos_text, pos_font)
        # f1-live: line 2 (time, gap, OUT, places) in 5x8, not 4x6 (2026-09-12).
        time_font = self._row_time_font()
        sh = self._th(draw, "A", time_font)
        # Line 2 must end above the 2px team-colour line along the bottom.
        line2_fits = lambda y: y + sh <= content_h - 2  # noqa: E731
        ys = self._spread_ys(content_h, [ph, sh])
        top = ys[0]
        row2_y = ys[1]

        self._draw_text_outlined(draw, (x, top), pos_text, pos_font,
                                 fill=(200, 200, 200))
        px = x + self._tw(draw, pos_text, pos_font) + 3

        name = self._fit_driver_name(draw, entry, name_font, content_max_x - px)
        # Sit number and name on a common baseline measured from the glyphs.
        # draw.textbbox() reports the advance box on these bitmap faces, not the
        # ink, so it cannot be used here -- see render_race_row.
        name_y = top + max(0, ph - self._th(draw, "A", name_font))
        try:
            pos_ink = pos_font.getmask(pos_text, mode="1").getbbox()
            name_ink = name_font.getmask(name, mode="1").getbbox()
            if pos_ink and name_ink:
                name_y = top + pos_ink[3] - name_ink[3]
        except Exception:
            pass
        self._draw_text_outlined(draw, (px, name_y), name, name_font, fill=tc)

        # Line 2 left: the lap time, milliseconds INTACT. The old layout trimmed
        # them to buy width beside the name, which on a qualifying board threw
        # away the only thing that separates the drivers -- 1:21.786, 1:21.846
        # and 1:21.966 all rendered as a flat "1:21". On its own line the full
        # time costs about 32px of the ~99 available, so there is no reason to
        # cut it.
        time_str = entry.get(time_key, "") if time_key else ""
        if time_str:
            self._draw_time_text(
                draw, (x, row2_y),
                self._truncate(draw, time_str, time_font, content_max_x - x),
                time_font, (210, 210, 210))
        elif show_eliminated and entry.get("eliminated_in", ""):
            self._draw_text_outlined(draw, (x, row2_y), "OUT", time_font,
                                     fill=(220, 60, 60))

        # Line 2 right: the gap, right-aligned so it never collides with the time.
        gap_str = entry.get(gap_key, "") if gap_key else ""
        if gap_str and line2_fits(row2_y):
            gap_trunc = self._truncate(draw, gap_str, time_font,
                                       content_max_x - x)
            gw = self._tw(draw, gap_trunc, time_font)
            self._draw_time_text(draw, (max(x, content_max_x - gw), row2_y), gap_trunc,
                                 time_font, (255, 200, 50), outlined=False)

        # Position delta (+N/-N) — shown when entry has a grid position (sprint results)
        grid_pos = entry.get("grid", 0)
        pos_val = entry.get("position", 0)
        if self.show_position_delta and grid_pos > 0 and pos_val > 0:
            delta = grid_pos - pos_val
            if delta != 0:
                delta_str = f"+{delta}" if delta > 0 else str(delta)
                delta_color = (0, 210, 80) if delta > 0 else (220, 50, 50)
                d_w = self._tw(draw, delta_str, time_font)
                d_x = content_max_x - d_w
                if line2_fits(row2_y) and d_x > x + 20:
                    draw.text((d_x, row2_y), delta_str,
                              font=time_font, fill=delta_color)

        # Team logo right-aligned
        logo = self._row_badge(cid, row_logo_w)
        if logo:
            lx = self.display_width - logo.width - 2
            ly = self._row_logo_y(content_h, logo.height)
            img.paste(logo, (lx, ly), logo)

        # Fastest lap dot (sprint results only — same 3×3 purple dot as race result)
        if self.show_fl_dot and entry.get("fastest_lap", False):
            draw.rectangle([self.display_width - 4, 2, self.display_width - 2, 4],
                           fill=self.fl_dot_color)

        # Bottom team color accent line
        draw.rectangle([self.accent_bar_width, content_h - 2,
                        self.display_width - 1, content_h - 1],
                       fill=tuple(max(0, int(c * 0.4)) for c in tc))

        return img

    # ─── Qualifying Team H2H Card ──────────────────────────────────────

    def render_qualifying_team_duel_card(self, qualifying: Dict) -> Image.Image:
        """
        Compact card showing intra-team qualifying battles for all constructors.
        Each row: team accent bar | team name | winner code | vs | loser code | Δpos
        Winner rendered in bright team color, loser dimmed.
        Teams sorted by their best qualifier's position.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        results = qualifying.get("results", [])
        race_name = qualifying.get("race_name", "")
        short_name = race_name.replace("Grand Prix", "GP")

        # Group results by constructor; positions already in order
        team_map: Dict[str, List[Dict]] = {}
        for r in results:
            cid = r.get("constructor_id", "")
            if cid:
                team_map.setdefault(cid, []).append(r)

        # Build duels sorted by the better driver's position
        duels = []
        for cid, entries in team_map.items():
            if len(entries) < 2:
                continue
            e1, e2 = sorted(entries, key=lambda e: e.get("position", 99))[:2]
            # e1 = better qualifier (lower position number)
            pos1 = e1.get("position", 99)
            pos2 = e2.get("position", 99)
            duels.append((pos1, cid, e1, e2, pos2 - pos1))

        duels.sort(key=lambda d: d[0])

        # Header
        header_h = self._th(draw, "A", self.fonts["detail"]) + 1
        draw.rectangle([0, 0, self.display_width - 1, header_h + 1], fill=(15, 0, 30))
        hdr_text = f"QUALI H2H"
        if short_name:
            hdr_text = f"{short_name} H2H"
        hdr_w = self._tw(draw, hdr_text, self.fonts["detail"])
        self._draw_text_outlined(draw, ((self.display_width - hdr_w) // 2, 1),
                                 hdr_text, self.fonts["detail"], fill=(180, 80, 255))

        content_y = header_h + 2
        content_h = self.display_height - content_y - 1
        n_teams = min(len(duels), 5)
        if n_teams == 0:
            return img

        row_h = max(4, content_h // n_teams)
        text_h = self._th(draw, "A", self.fonts["small"])

        for i, (pos1, cid, winner, loser, delta) in enumerate(duels[:n_teams]):
            row_y = content_y + i * row_h
            if row_y >= self.display_height - 1:
                break

            tc = get_team_color(cid)
            tc_bright = _team_color_bright(cid, min_max=130)
            tc_dim = tuple(max(0, int(c * 0.45)) for c in tc_bright)
            row_bot = min(row_y + row_h - 1, self.display_height - 2)

            # Team accent bar
            draw.rectangle([0, row_y, 1, row_bot], fill=tc)

            cy = row_y + max(0, (row_h - text_h) // 2)

            # Layout: [acc][team_abbr][winner_code][>][loser_code][delta]
            x = 3
            # Compact fixed column — fit the short name to it (measured, no [:5] guess).
            team_max = self._tw(draw, "RSTM.", self.fonts["small"]) + 2
            team_trunc = self._truncate(draw, _team_short(cid), self.fonts["small"], team_max)
            draw.text((x, cy), team_trunc, font=self.fonts["small"], fill=tc_dim)
            x += team_max + 2

            w_code = winner.get("code", "???")
            draw.text((x, cy), w_code, font=self.fonts["small"], fill=tc_bright)
            x += self._tw(draw, "NOR", self.fonts["small"]) + 2

            # ">" separator
            draw.text((x, cy), ">", font=self.fonts["small"], fill=(60, 60, 60))
            x += self._tw(draw, ">", self.fonts["small"]) + 2

            l_code = loser.get("code", "???")
            draw.text((x, cy), l_code, font=self.fonts["small"], fill=tc_dim)
            x += self._tw(draw, "NOR", self.fonts["small"]) + 3

            # Position delta (how many spots ahead)
            if delta > 0:
                delta_str = f"+{delta}"
                draw.text((x, cy), delta_str, font=self.fonts["small"], fill=(100, 100, 100))

            # Row separator
            if i < n_teams - 1 and row_y + row_h < self.display_height - 1:
                draw.line([(2, row_y + row_h - 1),
                           (self.display_width - 2, row_y + row_h - 1)],
                          fill=(25, 25, 25))

        return img

    # ─── Qualifying Card ───────────────────────────────────────────────

    def render_qualifying_entry(self, entry: Dict, session_label: str = "Q3") -> Image.Image:
        session_key = session_label.lower()
        return self._render_driver_row(entry, time_key=session_key,
                                       gap_key=f"{session_key}_gap",
                                       show_eliminated=True, session_label=session_label)

    def _render_session_header(self, title: str, subtitle: str,
                               title_color: tuple, bar_color: tuple,
                               reserve_right: int = 0,
                               badge: Optional[Tuple] = None) -> Image.Image:
        """Shared layout for the qualifying/practice/sprint intro headers:
        colored top bar + F1 logo + title (+ optional subtitle). On tall panels
        the content group is vertically centered and the bar grows to contain it
        so the header fills the height instead of clustering at the top.

        f1-live: ``badge`` -- (text, fill, text colour[, short text]) -- is
        drawn as a solid block at the right end of the subtitle line, and the
        subtitle is cut short of it: the flags on the live header (the red
        flag 2026-09-12, the safety car and VSC 2026-09-13). The short text,
        if given, replaces the full one where that would cut the subtitle."""
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        # Local patch: on a 32px panel this used to draw the title in the 4x6
        # "detail" face with the coloured bar covering only the top half, which
        # left the bottom half of every header card empty and made the section
        # openers look like an afterthought next to the driver rows. Title now
        # uses the same 7x13 the names use, the subtitle the 6x10 beneath it,
        # and the two are spread over the full height. Tall panels keep the
        # original behaviour.
        title_font = self.fonts["detail"] if self.is_tall else self._race_name_font()
        sub_font = self.fonts["small"] if self.is_tall else self.fonts["position"]

        title_h = self._th(draw, "Ay", title_font)
        sub_h = self._th(draw, "Ay", sub_font) if subtitle else 0

        # No F1 badge on a short panel. The bundled asset is a placeholder -- a
        # red rectangle with a white "F1", 443 bytes, 23 colours -- and at the
        # 15x10 it gets drawn at here the letterforms collapse into the red and
        # it reads as a plain red square. It was also taking ~17px of the width
        # the race name needs. The header text is already in F1 red, so nothing
        # is lost. Tall panels have the room to render it legibly and keep it.
        f1_logo = None
        if self.is_tall:
            f1_logo = self.logo_loader.get_f1_logo(
                max_height=self.f1_logo_h, max_width=self.f1_logo_w)
        hx = 2 if not f1_logo else f1_logo.width + 5

        if self.is_tall:
            group_h = title_h + (self.gap_y + sub_h if subtitle else 0)
            top = self._body_top(self.display_height, group_h)
            bar_bottom = max(self.display_height // 2, top + group_h + 1)
            ry = top + title_h + self.gap_y
        else:
            # Fill the card: bar behind everything, the two lines spread over
            # the height the way a driver row spreads its own two lines.
            bar_bottom = self.display_height - 1
            if subtitle:
                ys = self._spread_ys(self.display_height, [title_h, sub_h])
                top, ry = ys[0], ys[1]
            else:
                top = self._body_top(self.display_height, title_h)
                ry = None
        draw.rectangle([0, 0, self.display_width - 1, bar_bottom], fill=bar_color)

        if f1_logo:
            ly = top + max(0, (title_h - f1_logo.height) // 2)
            img.paste(f1_logo, (2, ly), f1_logo)

        # Step the title down a tier rather than truncate it. Most GP names fit
        # at 7x13 once shortened ("Italian GP" is 70px of 124), but the calendar
        # has outliers -- "United Arab Emirates GP" is 161px -- and a clipped
        # race name is worse than a smaller complete one.
        avail = self.display_width - hx - 2 - reserve_right
        if not self.is_tall and self._tw(draw, title, title_font) > avail:
            for candidate in (self.fonts["position"], self.fonts["detail"]):
                if self._tw(draw, title, candidate) <= avail:
                    title_font = candidate
                    title_h = self._th(draw, "Ay", title_font)
                    break
        title_trunc = self._truncate(draw, title, title_font, avail)
        self._draw_text_outlined(draw, (hx, top), title_trunc, title_font, fill=title_color)

        if subtitle and ry is not None:
            room = self.display_width - 4
            if badge:
                # Leave the badge its width plus a gap, so a long session name
                # is cut short of it rather than disappearing under it. Its
                # short text, if it has one, where the full one would cut the
                # line: VSC beside PRACTICE 3, or SC beside the lap on a 64px
                # card.
                text = badge[0]
                if len(badge) > 3 and (self._tw(draw, subtitle, sub_font)
                                       > room - self._tw(draw, text, sub_font) - 8):
                    text = badge[3]
                badge = (text,) + tuple(badge[1:3])
                room -= self._tw(draw, text, sub_font) + 8
            sub = self._truncate(draw, subtitle, sub_font, room)
            if ry + 5 < self.display_height:
                self._draw_text_outlined(draw, (2, ry), sub, sub_font,
                                         fill=(190, 190, 190))
                if badge:
                    self._draw_badge(draw, ry, badge, sub_font)
        return img

    def _draw_badge(self, draw: ImageDraw.ImageDraw, y: int, badge, font) -> None:
        """f1-live: a solid block with text, right-aligned on the line at y --
        a flag's badge on the live header (design B: the red flag 2026-09-12,
        the safety car and VSC 2026-09-13)."""
        text, fill, text_fill = badge
        x = self.display_width - self._tw(draw, text, font) - 4
        box = draw.textbbox((x, y), text, font=font)
        draw.rectangle([box[0] - 2, box[1] - 2, box[2] + 1, box[3] + 1], fill=fill)
        draw.text((x, y), text, font=font, fill=text_fill)

    def render_session_result_header(self, title: str, race_name: str = "") -> Image.Image:
        # f1-live: last_session. The qualifying header card for any finished
        # session: same colours and layout as render_qualifying_header, gold on
        # a dark purple bar, the session on the big line and the Grand Prix
        # under it. A practice result was asked to look exactly like the Q3
        # qualifying results (2026-09-11).
        return self._render_session_header(
            title, race_name.replace("Grand Prix", "GP").strip(),
            (255, 215, 0), (15, 0, 30))

    def render_qualifying_header(self, session_label: str = "Q3", race_name: str = "") -> Image.Image:
        subtitle = race_name.replace("Grand Prix", "GP") if race_name else ""
        return self._render_session_header(f"QUALIFYING - {session_label}", subtitle,
                                           (255, 215, 0), (15, 0, 30))

    # ─── Practice Card ─────────────────────────────────────────────────

    def render_practice_entry(self, entry: Dict) -> Image.Image:
        return self._render_driver_row(entry, time_key="best_lap", gap_key="gap")

    def render_practice_header(self, session_name: str = "FP3", circuit: str = "") -> Image.Image:
        label = f"FREE PRACTICE {session_name[-1]}" if len(session_name) == 3 else session_name
        return self._render_session_header(label, circuit or "", (80, 220, 120), (0, 20, 10))

    # ─── Sprint Card ───────────────────────────────────────────────────

    def render_sprint_entry(self, entry: Dict) -> Image.Image:
        return self._render_driver_row(entry, time_key="time")

    def render_sprint_header(self, race_name: str = "") -> Image.Image:
        subtitle = race_name.replace("Grand Prix", "GP") if race_name else ""
        return self._render_session_header("SPRINT RACE", subtitle, (255, 120, 0), (30, 10, 0))

    # ─── Upcoming Race Card ────────────────────────────────────────────

    def _countdown_text(self, race: Dict):
        """(text, colour) for the upcoming card's countdown, or None.

        Precision is scaled to distance. This card is a frozen bitmap in the
        scroll strip and is only re-rendered when the strip rebuilds -- measured
        at once in thirty minutes -- so a minutes field on a multi-day countdown
        is false precision that visibly drifts: it read 49M while the truth was
        45M. Above a day the minutes are noise and the hours figure changes
        slowly enough that a stale card stays honest. Inside a day minutes
        matter, so they stay. Under an hour it becomes a word.
        """
        countdown = race.get("countdown_seconds")
        if countdown is None:
            # Nothing left to count down to because this race is being run:
            # the last session of the weekend, and at Abu Dhabi of the season.
            # The slot was blank and the card half empty (2026-12-06, the
            # owner's pick "3" of three mock-ups).
            if any(s.get("type_abbr") == "Race" and s.get("status_state") == "in"
                   for s in race.get("sessions") or []):
                return "RACE LIVE", (235, 235, 0)
            return None
        if countdown < 0:
            return None
        if countdown < 3600:
            labels = {"Race": "RACE DAY!", "Qual": "QUALIFYING", "FP1": "FP1 SOON",
                      "FP2": "FP2 SOON", "FP3": "FP3 SOON", "SS": "S.QUALI",
                      "SR": "SPRINT"}
            # No pulse here. The old code varied the colour by sin(time.time()),
            # which cannot animate: the card is rendered once into the strip and
            # then scrolls as a fixed bitmap.
            return labels.get(race.get("next_session_type", "Race"), "RACE DAY!"), (235, 235, 0)
        d = int(countdown // 86400)
        h = int((countdown % 86400) // 3600)
        m = int((countdown % 3600) // 60)
        return (f"{d}D {h}H" if d > 0 else f"{h}H {m}M"), (50, 230, 80)

    def _fit_font(self, draw, text: str, avail_w: int, tiers):
        """Largest of `tiers` whose rendering of `text` fits avail_w."""
        for name, size in tiers:
            try:
                f = self._load_font(name, size)
            except Exception:
                continue
            if f is not None and self._tw(draw, text, f) <= avail_w:
                return f
        return self.fonts["detail"]

    # Session labels on the upcoming card's next-session line, 4 chars max
    # (see render_upcoming_race).
    _SESSION_ABBR = {"FP1": "FP1", "FP2": "FP2", "FP3": "FP3",
                     "Qual": "QUAL", "Race": "RACE", "SS": "SQ", "SR": "SPR"}

    def _next_session_min_line(self, race: Dict) -> str:
        """The shortest next-session line the upcoming card draws -- the session
        and its clock, the weekday already dropped -- or "" when there is none.

        f1-live (2026-09-12): measured before the countdown is sized, so the
        countdown can leave the text column room for it."""
        next_type = race.get("next_session_type", "")
        next_date = next((s["date"] for s in race.get("sessions", [])
                          if s.get("type_abbr") == next_type and s.get("date")), "")
        if not (next_type and next_date):
            return ""
        label = self._SESSION_ABBR.get(next_type, next_type)
        try:
            clock = self._to_local_dt(next_date).strftime("%I:%M%p").upper().lstrip("0")[:-1]
        except (ValueError, TypeError):
            return f"NEXT: {label}"
        return f"{label} {clock}"

    def render_upcoming_race(self, race: Dict) -> Image.Image:
        """
        Layout:
          Left zone (60% width): GP name · location · next session · countdown
          Right zone (40% width): Circuit outline image
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        # Circuit map on the RIGHT — a bigger outline that fills the height, so
        # the course is the visual anchor rather than a small side thumbnail.
        circuit_img = None
        if self.show_circuit_map:
            map_w = int(self.display_width * (0.46 if self.is_tall else 0.40))
            circuit_img = self.logo_loader.get_circuit_image(
                circuit_name=race.get("circuit_name", ""),
                city=race.get("city", ""),
                max_height=self.display_height - 2,
                max_width=map_w)

        if circuit_img:
            cx = self.display_width - circuit_img.width - 2
            cy = (self.display_height - circuit_img.height) // 2
            img.paste(circuit_img, (cx, cy), circuit_img)
            text_max_x = cx - 3
        else:
            text_max_x = self.display_width - 2

        # Red left accent stripe
        draw.rectangle([0, 0, 2, self.display_height - 1], fill=F1_RED)
        x = 4

        # The countdown is the point of this card, so it is laid out FIRST and
        # the text rows take what is left. It used to be drawn last, in the 4x6
        # "detail" face, in a thin strip along the bottom -- the smallest thing
        # on a card whose whole job is to say how long until the next race,
        # while a sponsor prefix ("Tag Heuer Spanish GP") had a full line at the
        # same size. With no circuit map the right half of the card was empty.
        #
        # With the full width available it moves to a right-hand zone, vertically
        # centred, in the largest face that fits. With a map drawn there is no
        # room for that, so it stays in the bottom strip.
        cd = self._countdown_text(race)
        cd_font = None
        cd_wide = cd is not None and circuit_img is None and not self.is_tall
        if cd_wide:
            zone = int(self.display_width * 0.62)      # right-hand share
            # f1-live (2026-09-12): the next session's time is 5x8 now, and
            # "RACE 9:00A" is 50px. Beside a 7-character countdown in 10x20
            # ("12H 41M", 70px) the column had 48px and cut the time to
            # "RACE 1:..". Leave the column the width of the session and its
            # clock, and let the countdown drop a tier to fit what remains --
            # at 9x15 it is still the biggest thing on the card.
            need = self._next_session_min_line(race)
            if need:
                zone = min(zone, self.display_width - x - 6
                           - self._tw(draw, need, self._row_time_font()))
            cd_font = self._fit_font(draw, cd[0], zone,
                                     [("10x20.bdf", 20), ("9x15.bdf", 15),
                                      ("7x13.bdf", 13), ("6x10.bdf", 10)])
            cd_w = self._tw(draw, cd[0], cd_font)
            text_max_x = self.display_width - cd_w - 6
        text_w = text_max_x - x

        # ── Build the stacked info rows (headline, GP name, next session) ──
        country = race.get("country", "")
        city = race.get("city", "")
        race_name = race.get("short_name", race.get("name", ""))

        if country:
            short_form = _COUNTRY_DISPLAY.get(country, "")
            headline = self._fit_text(draw, [country.upper(), short_form.upper()],
                                      self.fonts["header"], text_w)
        else:
            headline = race_name.replace("Grand Prix", "").replace("GP", "").strip().upper()
            headline = self._truncate(draw, headline, self.fonts["header"], text_w)
        rows = [(headline, self.fonts["header"], (255, 255, 255))]

        # Second line: the CITY, not the race's marketing name. The headline
        # already carries the country, so "Tag Heuer Spanish GP" repeats it and
        # spends the width on a sponsor -- and once the countdown takes its
        # zone there is not room for it, so it truncated to "Tag Heuer Sp..".
        # The city actually disambiguates: Spain has two rounds in 2026 and
        # this one is Madrid. Falls back to the race name where no city is given.
        sub = (city or race_name.replace("Grand Prix", "GP")).upper()
        if sub:
            rows.append((self._truncate(draw, sub, self.fonts["small"], text_w),
                         self.fonts["small"], (120, 120, 120)))

        next_type = race.get("next_session_type", "")
        next_date = next((s["date"] for s in race.get("sessions", [])
                          if s.get("type_abbr") == next_type and s.get("date")), "")
        # f1-live: the session and its time in 5x8, not the 4x6 small face
        # (2026-09-12, "make the race time easier to read"). The fitting below
        # measures in the same face, so the weekday still goes first when the
        # line is too long for the column.
        time_font = self._row_time_font()
        if next_type and next_date:
            # 4 chars max. The left column is 58px once the countdown takes its
            # zone, and "QUALI SAT 2:00P" measured 60 -- two pixels over, which
            # would have eaten the meridiem off the end of the time.
            sess_label = self._SESSION_ABBR.get(next_type, next_type)
            try:
                dt = self._to_local_dt(next_date)
                # "FP1 FRI 11:30A" rather than "FP1: FRI 11:30AM" -- the colon
                # and the M cost 8px the narrowed column does not have, and the
                # single letter is unambiguous.
                # Strip the leading zero from the HOUR, not from the whole
                # string. The original .lstrip("0") ran on "SAT 02:00PM", which
                # begins with the day, so it never removed anything and the
                # card rendered "QUAL SAT 02:.." -- four pixels of dead zero
                # that pushed the meridiem off the end.
                day = dt.strftime("%a").upper()
                clock = dt.strftime("%I:%M%p").upper().lstrip("0")[:-1]
                time_str = f"{day} {clock}"
                # A 12:xx session runs two pixels past the column ("QUAL SAT
                # 12:30P" is 60 against 58). Drop the day rather than let the
                # meridiem be clipped: the countdown beside it already says how
                # far away this is, so the weekday is the least-loaded token
                # here, while "P" versus a truncated nothing is not recoverable.
                if self._tw(draw, f"{sess_label} {time_str}",
                            time_font) > text_w:
                    time_str = clock
                next_line = f"{sess_label} {time_str}"
            except (ValueError, TypeError):
                next_line = f"NEXT: {sess_label}"
            rows.append((self._truncate(draw, next_line, time_font, text_w),
                         time_font, (80, 200, 255)))

        # Rows fill the height; only the narrow layout reserves a bottom strip.
        bottom_reserve = (self._th(draw, "A", self.fonts["detail"]) + 4)             if (cd is not None and not cd_wide) else 0
        avail_h = self.display_height - bottom_reserve
        row_heights = [self._th(draw, t, f) for t, f, _ in rows]
        ys = self._spread_ys(avail_h, row_heights, top_pad=1)
        for (text, font, fill), ry, rh in zip(rows, ys, row_heights, strict=True):
            # Drop a row that would run into the reserved countdown strip
            # (happens when packed on a short panel with no room to spare).
            if ry + rh <= avail_h:
                self._draw_text_outlined(draw, (x, ry), text, font, fill=fill)

        if cd is not None:
            cd_text, cd_fill = cd
            if cd_wide:
                fh = self._th(draw, cd_text, cd_font)
                cw = self._tw(draw, cd_text, cd_font)
                self._draw_text_outlined(
                    draw, (self.display_width - cw - 3,
                           max(0, (self.display_height - fh) // 2)),
                    cd_text, cd_font, fill=cd_fill)
            else:
                cnt_y = self.display_height - self._th(draw, "A", self.fonts["detail"]) - 2
                self._draw_text_outlined(
                    draw, (x, cnt_y),
                    self._truncate(draw, cd_text, self.fonts["detail"], text_max_x - x),
                    self.fonts["detail"], fill=cd_fill)

        return img

    # ─── Circuit Info Card ────────────────────────────────────────────

    def render_circuit_info_card(self, race: Dict) -> Image.Image:
        """
        Static circuit facts card: laps, length, total distance, lap record.
        Shown after the upcoming race card in the scroll sequence.

        Layout (128×32 example):
          [acc] MONACO              78 laps
                3.337 km/lap  ·  260.3 km
                REC 1:10.166  HAM  2021
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        circuit_name = race.get("circuit_name", "")
        city = race.get("city", "")
        info = get_circuit_info(circuit_name, city)

        if not info:
            # Fallback: just show "CIRCUIT DATA N/A" centered
            self._draw_accent_bar(draw, "")
            x = self.accent_bar_width + 3
            draw.text((x, self.display_height // 2 - 3), "CIRCUIT DATA N/A",
                      font=self.fonts["small"], fill=(80, 80, 80))
            return img

        # Red left accent bar
        draw.rectangle([0, 0, self.accent_bar_width - 1, self.display_height - 1],
                       fill=F1_RED)
        x = self.accent_bar_width + 3

        laps = info["laps"]
        length_km = info["length_km"]
        total_km = round(laps * length_km, 1)

        # ── Row 1: circuit display name (left) + laps (right) ────────
        name_disp = info["name"]
        laps_str = f"{laps}L"
        laps_w = self._tw(draw, laps_str, self.fonts["detail"])
        name_max_w = self.display_width - x - laps_w - 4
        name_trunc = self._truncate(draw, name_disp, self.fonts["detail"], name_max_w)
        self._draw_text_outlined(draw, (x, 2), name_trunc, self.fonts["detail"],
                                 fill=(255, 220, 0))
        draw.text((self.display_width - laps_w - 2, 2), laps_str,
                  font=self.fonts["detail"], fill=(180, 180, 180))

        row1_h = self._th(draw, name_trunc, self.fonts["detail"])

        # ── Row 2: per-lap distance · total race distance ─────────────
        row2_y = 2 + row1_h + 2
        km_str = f"{length_km}km"
        total_str = f"{total_km}km"
        sep_str = "  "
        full_str = km_str + sep_str + total_str
        if self._tw(draw, full_str, self.fonts["small"]) <= self.display_width - x - 2:
            draw.text((x, row2_y), km_str, font=self.fonts["small"], fill=(140, 200, 255))
            draw.text((x + self._tw(draw, km_str + sep_str, self.fonts["small"]), row2_y),
                      total_str, font=self.fonts["small"], fill=(80, 80, 80))
        else:
            draw.text((x, row2_y), km_str, font=self.fonts["small"], fill=(140, 200, 255))

        row2_h = self._th(draw, "A", self.fonts["small"])

        # ── Row 3: lap record ─────────────────────────────────────────
        row3_y = row2_y + row2_h + 2
        if row3_y + 4 < self.display_height - 2:
            rec_time = info.get("record_time", "")
            rec_driver = info.get("record_driver", "")
            rec_year = info.get("record_year", "")
            if rec_time:
                rec_label = "REC"
                rec_label_w = self._tw(draw, rec_label, self.fonts["small"])
                draw.text((x, row3_y), rec_label,
                          font=self.fonts["small"], fill=(80, 80, 80))
                rx = x + rec_label_w + 3
                draw.text((rx, row3_y), rec_time,
                          font=self.fonts["small"], fill=(255, 180, 0))
                rx += self._tw(draw, rec_time, self.fonts["small"]) + 4
                if rec_driver:
                    draw.text((rx, row3_y), rec_driver,
                              font=self.fonts["small"], fill=(200, 200, 200))
                    rx += self._tw(draw, rec_driver, self.fonts["small"]) + 3
                if rec_year and rx + self._tw(draw, str(rec_year), self.fonts["small"]) < self.display_width - 2:
                    draw.text((rx, row3_y), f"'{str(rec_year)[-2:]}",
                              font=self.fonts["small"], fill=(80, 80, 80))

        # Bottom red accent line
        draw.rectangle([self.accent_bar_width, self.display_height - 2,
                         self.display_width - 1, self.display_height - 1],
                        fill=(60, 0, 0))

        return img

    # ─── Calendar Entry Card ──────────────────────────────────────────

    def render_calendar_entry(self, entry: Dict) -> Image.Image:
        """
        Layout (two rows):
          Row 1: [DATE] [SESSION-TYPE colored]
          Row 2: [Event name (small)]
                 Time right-aligned on row 2
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        date_str = entry.get("date", "")
        date_disp = day_disp = ""
        if date_str:
            try:
                dt = self._to_local_dt(date_str)
                date_disp = dt.strftime("%b %d").upper()
                day_disp = dt.strftime("%a").upper()
            except (ValueError, TypeError):
                pass

        sess_type = entry.get("session_type", "")
        sess_colors = {
            "Race": (229, 30, 30), "Qual": (255, 200, 0), "Qualifying": (255, 200, 0),
            "FP1": (80, 210, 100), "FP2": (80, 210, 100), "FP3": (80, 210, 100),
            "SS": (255, 150, 0), "SR": (255, 100, 0),
            "Sprint": (255, 100, 0), "SprintQualifying": (255, 150, 0),
        }
        sess_labels = {"FP1": "FP1", "FP2": "FP2", "FP3": "FP3",
                       "Qual": "QUALI", "Qualifying": "QUALI",
                       "Race": "RACE", "SS": "S.Q", "SR": "SPRINT",
                       "Sprint": "SPRINT", "SprintQualifying": "S.QUALI"}
        sess_label = sess_labels.get(sess_type, sess_type)
        sess_color = sess_colors.get(sess_type, (180, 180, 180))

        # Event name + session time are resolved up front so row 1 can reserve
        # space for the (tall-panel) right-aligned time and keep the date/session
        # cluster from ever running underneath it.
        event = entry.get("event_name", entry.get("name", "")).replace("Grand Prix", "GP")
        time_str = entry.get("status_detail", "")
        row2_y = 2 + self._th(draw, "A", self.fonts["detail"]) + 3

        # On tall panels the time is drawn right-aligned on row 1; reserve its
        # width. On short panels the time lives on row 2, so row 1 has full width.
        time_w1 = self._tw(draw, time_str, self.fonts["small"]) if (time_str and self.is_tall) else 0
        row1_max_x = self.display_width - 2 - (time_w1 + 3 if time_w1 else 0)
        if time_w1:
            draw.text((self.display_width - time_w1 - 2, 2), time_str,
                      font=self.fonts["small"], fill=(120, 120, 120))

        # Row 1: date + weekday + session-type badge, laid out left→right and
        # clamped to row1_max_x so nothing overlaps the reserved time.
        x = 2
        if date_disp:
            self._draw_text_outlined(draw, (x, 2), date_disp, self.fonts["detail"],
                                     fill=(220, 220, 220))
            x += self._tw(draw, date_disp, self.fonts["detail"]) + 4

        # The weekday is the least important element — draw it only if it plus a
        # usable session badge still fit before the reserved time.
        if day_disp:
            day_w = self._tw(draw, day_disp, self.fonts["small"])
            badge_reserve = (self._tw(draw, sess_label, self.fonts["detail"]) + 6) if sess_label else 0
            if x + day_w + 4 + badge_reserve <= row1_max_x:
                self._draw_text_outlined(draw, (x, 2), day_disp, self.fonts["small"],
                                         fill=(100, 100, 100))
                x += day_w + 4

        if sess_label:
            # Session badge, truncated to the width left before the reserved time
            # and height-clamped so the badge never bleeds into the event row.
            avail_badge = row1_max_x - x - 4
            if avail_badge >= 8:
                sess_label = self._truncate(draw, sess_label, self.fonts["detail"], avail_badge)
                sw = self._tw(draw, sess_label, self.fonts["detail"]) + 4
                sh = min(self._th(draw, sess_label, self.fonts["detail"]) + 2, row2_y - 2)
                badge_color = tuple(max(0, int(c * 0.3)) for c in sess_color)
                draw.rectangle([x, 1, min(x + sw, row1_max_x), 1 + sh], fill=badge_color)
                self._draw_text_outlined(draw, (x + 2, 2), sess_label, self.fonts["detail"],
                                         fill=sess_color, outline=(0, 0, 0))

        if self.is_tall:
            # Bigger, word-wrapped name filling the space below the header so the
            # full event name is readable — no ellipsis. Time was drawn up on the
            # header row (right-aligned) so the name gets the full width.
            avail_w = self.display_width - 4
            avail_h = self.display_height - row2_y - 2
            name_font = self.fonts["position"]
            lh = self._th(draw, "Ay", name_font) + 2
            lines = self._wrap_text(draw, event, name_font, avail_w, max(1, avail_h // lh))
            # If even the wrap had to ellipsize, drop to the smaller font so more
            # words fit per line and across more lines — the whole name shows.
            if lines and lines[-1].endswith("..") and name_font is not self.fonts["detail"]:
                name_font = self.fonts["detail"]
                lh = self._th(draw, "Ay", name_font) + 2
                lines = self._wrap_text(draw, event, name_font, avail_w, max(1, avail_h // lh))

            y = row2_y + max(0, (avail_h - len(lines) * lh) // 2)
            for line in lines:
                self._draw_text_outlined(draw, (2, y), line, name_font, fill=(210, 210, 210))
                y += lh
        elif row2_y + 5 < self.display_height:
            # Short panel: single small row, truncated (unchanged).
            time_w = self._tw(draw, time_str, self.fonts["small"]) + 2 if time_str else 0
            ev = self._truncate(draw, event, self.fonts["small"],
                                self.display_width - 2 - time_w - 2)
            self._draw_text_outlined(draw, (2, row2_y), ev, self.fonts["small"],
                                     fill=(150, 150, 150))
            if time_str:
                tx = self.display_width - time_w
                draw.text((tx, row2_y), time_str, font=self.fonts["small"], fill=(100, 100, 100))

        return img

    # ─── MY DRIVER Spotlight ─────────────────────────────────────────

    def render_favorite_driver_spotlight(
            self, driver_entry: Dict,
            is_live: bool = False, live_session: str = "",
            recent_races: List[Dict] = None) -> Image.Image:
        """
        Hero card for the tracked driver. Full width, rich team-color background.

        Layout:
          [thick team bar][LOGO][ CODE  P#  PTS · GAP ]
                                [ team name           ]
                                [ W · P    MY DRIVER  ]
          [═══════════════gap bar════════════════════]
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        cid = driver_entry.get("constructor_id", "")
        tc = get_team_color(cid)

        # Dual-zone gradient background
        lw = self.display_width * 2 // 3
        tint_l = tuple(max(0, int(c * 0.22)) for c in tc)
        tint_r = tuple(max(0, int(c * 0.08)) for c in tc)
        draw.rectangle([0, 0, lw, self.display_height - 1], fill=tint_l)
        draw.rectangle([lw, 0, self.display_width - 1, self.display_height - 1], fill=tint_r)

        # Gap bar
        gap_h = max(2, self.display_height // 16)
        content_h = self.display_height - gap_h
        if self.show_gap_bar:
            self._draw_gap_bar(draw, driver_entry, cid)

        # Thick accent bar
        accent_w = max(4, self.accent_bar_width + 2)
        draw.rectangle([0, 0, accent_w - 1, self.display_height - 1], fill=tc)
        x = accent_w + 2

        # Logo
        logo_sz = int(content_h * 0.88)
        logo = self.logo_loader.get_team_logo(cid, logo_sz, logo_sz)
        if logo:
            ly = (content_h - logo.height) // 2
            img.paste(logo, (x, ly), logo)
            x += logo.width + 3

        # ── Row 1: driver name (big, team color) + P# + PTS ─────────────
        pos_text = f"P{driver_entry.get('position', '?')}"
        pts = int(driver_entry.get("points", 0))
        pts_text = f"{pts}pt"
        pts_x = self.display_width - self._tw(draw, pts_text, self.fonts["detail"]) - 2
        # The name grows into the space left of the P# and right-aligned points;
        # it falls back to the 3-letter code when that space is tight.
        name_budget = pts_x - x - self._tw(draw, pos_text, self.fonts["small"]) - 6
        name = self._fit_driver_name(draw, driver_entry, self.fonts["position"], name_budget)
        self._draw_text_outlined(draw, (x, 1), name, self.fonts["position"],
                                 fill=_team_color_bright(cid), outline=(0, 0, 0))
        cx = x + self._tw(draw, name, self.fonts["position"]) + 3

        self._draw_text_outlined(draw, (cx, 2), pos_text, self.fonts["small"],
                                 fill=(255, 215, 0))
        cx += self._tw(draw, pos_text, self.fonts["small"]) + 3

        self._draw_text_outlined(draw, (pts_x, 2), pts_text, self.fonts["detail"],
                                 fill=(255, 220, 50))

        # ── Row 2: Team name + GAP ───────────────────────────────
        row2_y = 1 + self._th(draw, name, self.fonts["position"]) + 2
        if row2_y + 5 < content_h:
            gap = driver_entry.get("gap_to_leader", 0)
            gap_text = f"-{int(gap)}" if gap > 0 else "LEADER"
            gap_x = self.display_width - self._tw(draw, gap_text, self.fonts["small"]) - 2
            draw.text((gap_x, row2_y), gap_text, font=self.fonts["small"],
                      fill=(255, 100, 100) if gap > 0 else (100, 255, 100))

            team_disp = self._fit_team_name(draw, cid, self.fonts["small"], gap_x - x - 2)
            self._draw_text_outlined(draw, (x, row2_y), team_disp, self.fonts["small"],
                                     fill=_team_color_bright(cid))

        # ── Row 3: Wins · Poles + recent form boxes + "MY DRIVER" badge ────
        row3_y = row2_y + self._th(draw, "A", self.fonts["small"]) + 2 if row2_y + 5 < content_h else row2_y
        if row3_y + 5 < content_h:
            wins = driver_entry.get("wins", 0)
            poles = driver_entry.get("poles", 0)
            wp_text = f"{wins}W  {poles}P"
            draw.text((x, row3_y), wp_text, font=self.fonts["small"], fill=(130, 130, 130))
            wp_right = x + self._tw(draw, wp_text, self.fonts["small"]) + 3

            badge_label = "MY DRIVER"
            badge_lw = self._tw(draw, badge_label, self.fonts["small"]) + 4
            badge_x = self.display_width - badge_lw - 1
            badge_col = tuple(max(0, int(c * 0.35)) for c in tc)
            draw.rectangle([badge_x, row3_y - 1, badge_x + badge_lw,
                            row3_y + self._th(draw, badge_label, self.fonts["small"]) + 1],
                           fill=badge_col)
            draw.text((badge_x + 2, row3_y), badge_label,
                      font=self.fonts["small"], fill=_team_color_bright(cid))

            # Recent form boxes: last N race positions for this driver
            if recent_races:
                drv_code = driver_entry.get("code", "")
                pos_history: List[Any] = []
                for rrace in recent_races:
                    all_results = rrace.get("all_results", rrace.get("results", []))
                    for rr in all_results:
                        if rr.get("code", "") == drv_code:
                            pos = rr.get("position", 0)
                            status = rr.get("status", "")
                            is_dnf = (status and status not in ("Finished", "")
                                      and not status.startswith("+"))
                            pos_history.append("DNF" if is_dnf else (int(pos) if pos else 20))
                            break

                box_sz = max(4, self._th(draw, "A", self.fonts["small"]))
                n_boxes = len(pos_history)
                boxes_w = n_boxes * (box_sz + 1)
                avail = badge_x - 4 - wp_right
                if n_boxes > 0 and boxes_w <= avail:
                    bx0 = badge_x - 4 - boxes_w
                    for j, pv in enumerate(pos_history):
                        bx = bx0 + j * (box_sz + 1)
                        if pv == "DNF":
                            bg, fg, lbl = (70, 15, 15), (200, 70, 70), "R"
                        elif pv == 1:
                            bg, fg, lbl = (55, 42, 0), (255, 210, 0), "1"
                        elif pv == 2:
                            bg, fg, lbl = (38, 38, 38), (195, 195, 195), "2"
                        elif pv == 3:
                            bg, fg, lbl = (45, 23, 0), (195, 110, 45), "3"
                        elif pv <= 10:
                            bg, fg, lbl = (0, 38, 18), (0, 170, 80), str(pv)
                        else:
                            bg, fg, lbl = (22, 22, 22), (90, 90, 90), str(pv)
                        draw.rectangle([bx, row3_y, bx + box_sz - 1, row3_y + box_sz - 1], fill=bg)
                        lw_ = self._tw(draw, lbl, self.fonts["small"])
                        lh_ = self._th(draw, lbl, self.fonts["small"])
                        draw.text((bx + max(0, (box_sz - lw_) // 2),
                                   row3_y + max(0, (box_sz - lh_) // 2)),
                                  lbl, font=self.fonts["small"], fill=fg)

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    # ─── MY TEAM Spotlight ─────────────────────────────────────────────

    def render_favorite_team_spotlight(
            self, team_entry: Dict,
            driver_entries: List[Dict] = None,
            is_live: bool = False, live_session: str = "") -> Image.Image:
        """
        Hero card for the tracked constructor.

        Layout:
          [thick bar][LOGO][ TEAM NAME (big)     PTS  ]
                           [ P# · W              GAP  ]
                           [ MY TEAM badge            ]
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        cid = team_entry.get("constructor_id", "")
        tc = get_team_color(cid)

        tint = tuple(max(0, int(c * 0.18)) for c in tc)
        draw.rectangle([0, 0, self.display_width - 1, self.display_height - 1], fill=tint)

        gap_h = max(2, self.display_height // 16)
        content_h = self.display_height - gap_h
        if self.show_gap_bar:
            self._draw_gap_bar(draw, team_entry, cid)

        accent_w = max(4, self.accent_bar_width + 2)
        draw.rectangle([0, 0, accent_w - 1, self.display_height - 1], fill=tc)
        x = accent_w + 2

        logo_sz = int(content_h * 0.88)
        logo = self.logo_loader.get_team_logo(cid, logo_sz, logo_sz)
        if logo:
            ly = (content_h - logo.height) // 2
            img.paste(logo, (x, ly), logo)
            x += logo.width + 3

        # ── Row 1: Team name + PTS ───────────────────────────────
        pts = int(team_entry.get("points", 0))
        pts_text = f"{pts}pt"
        pts_w = self._tw(draw, pts_text, self.fonts["detail"]) + 2
        pts_x = self.display_width - pts_w

        team_name = self._fit_team_name(draw, cid, self.fonts["position"], pts_x - x - 2)
        self._draw_text_outlined(draw, (x, 1), team_name, self.fonts["position"],
                                 fill=_team_color_bright(cid), outline=(0, 0, 0))
        self._draw_text_outlined(draw, (pts_x, 2), pts_text, self.fonts["detail"],
                                 fill=(255, 220, 50))

        # ── Row 2: Position + Wins + GAP ────────────────────────
        row2_y = 1 + self._th(draw, team_name, self.fonts["position"]) + 2
        if row2_y + 5 < content_h:
            pos = team_entry.get("position", "?")
            wins = team_entry.get("wins", 0)
            gap = team_entry.get("gap_to_leader", 0)

            pw_text = f"P{pos}  {wins}W"
            self._draw_text_outlined(draw, (x, row2_y), pw_text, self.fonts["small"],
                                     fill=(200, 200, 200))

            if gap > 0:
                gap_text = f"-{int(gap)}"
                gx = self.display_width - self._tw(draw, gap_text, self.fonts["small"]) - 2
                draw.text((gx, row2_y), gap_text, font=self.fonts["small"], fill=(255, 100, 100))

        # ── Row 3: MY TEAM badge ─────────────────────────────────
        row3_y = row2_y + self._th(draw, "A", self.fonts["small"]) + 2 if row2_y + 5 < content_h else row2_y
        if row3_y + 5 < content_h:
            label = "MY TEAM"
            lw2 = self._tw(draw, label, self.fonts["small"]) + 4
            lx = self.display_width - lw2 - 1
            badge_col = tuple(max(0, int(c * 0.35)) for c in tc)
            draw.rectangle([lx, row3_y - 1, lx + lw2, row3_y + self._th(draw, label, self.fonts["small"]) + 1],
                           fill=badge_col)
            draw.text((lx + 2, row3_y), label, font=self.fonts["small"], fill=_team_color_bright(cid))

            # Show drivers if available
            if driver_entries:
                drivers_text = " · ".join(d.get("code", "") for d in driver_entries[:2])
                d_trunc = self._truncate(draw, drivers_text, self.fonts["small"], lx - x - 2)
                draw.text((x, row3_y), d_trunc, font=self.fonts["small"], fill=(100, 100, 100))

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    # ─── Driver Form Guide Card ───────────────────────────────────────

    def render_driver_form_card(
            self, drivers: List[Dict], recent_races: List[Dict]) -> Image.Image:
        """
        2-column grid showing recent race positions for top drivers.
        Each position shown as a small colored box: gold(P1), silver(P2),
        bronze(P3), green(P4-10), gray(P11+), red(DNF).
        Races shown left=oldest, right=most recent.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        # Build position history per driver code from all race results
        pos_history: Dict[str, List] = {}
        for race in recent_races:
            all_results = race.get("all_results", race.get("results", []))
            for r in all_results:
                code = r.get("code", "")
                if not code:
                    continue
                pos = r.get("position", 0)
                status = r.get("status", "")
                is_dnf = (status and status not in ("Finished", "")
                          and not status.startswith("+"))
                pos_val: Any = "DNF" if is_dnf else (int(pos) if pos else 20)
                pos_history.setdefault(code, []).append(pos_val)

        n_races = len(recent_races)

        # Header
        header_h = self._th(draw, "A", self.fonts["detail"]) + 1
        draw.rectangle([0, 0, self.display_width - 1, header_h + 1], fill=(15, 15, 20))
        title = f"FORM L{n_races}"
        title_w = self._tw(draw, title, self.fonts["detail"])
        draw.text(((self.display_width - title_w) // 2, 1),
                  title, font=self.fonts["detail"], fill=(100, 100, 100))

        content_y = header_h + 2
        content_h = self.display_height - content_y - 1

        n_rows = 4
        n_cols = 2
        row_h = max(4, content_h // n_rows)
        col_w = self.display_width // n_cols

        # Size of each position indicator box
        box_sz = max(4, row_h - 2)
        box_gap = 1
        code_field = self._tw(draw, "NOR", self.fonts["small"]) + 2

        display_drivers = drivers[: n_cols * n_rows]

        for i, driver in enumerate(display_drivers):
            col = i % n_cols
            row = i // n_cols
            x0 = col * col_w
            row_y = content_y + row * row_h

            code = driver.get("code", "")
            cid = driver.get("constructor_id", "")
            tc_bright = _team_color_bright(cid, min_max=110)

            text_h = self._th(draw, "A", self.fonts["small"])
            cy = row_y + max(0, (row_h - text_h) // 2)
            draw.text((x0 + 2, cy), code, font=self.fonts["small"], fill=tc_bright)

            history = pos_history.get(code, [])
            box_x = x0 + 2 + code_field

            for j, pos_val in enumerate(history[:n_races]):
                bx = box_x + j * (box_sz + box_gap)
                by = row_y + max(0, (row_h - box_sz) // 2)

                if pos_val == "DNF":
                    bg, fg, label = (70, 15, 15), (200, 70, 70), "R"
                elif pos_val == 1:
                    bg, fg, label = (55, 42, 0), (255, 210, 0), "1"
                elif pos_val == 2:
                    bg, fg, label = (38, 38, 38), (195, 195, 195), "2"
                elif pos_val == 3:
                    bg, fg, label = (45, 23, 0), (195, 110, 45), "3"
                elif pos_val <= 10:
                    bg, fg, label = (0, 38, 18), (0, 170, 80), str(pos_val)
                else:
                    bg, fg, label = (22, 22, 22), (90, 90, 90), str(pos_val)

                draw.rectangle([bx, by, bx + box_sz - 1, by + box_sz - 1], fill=bg)
                lbl_w = self._tw(draw, label, self.fonts["small"])
                lbl_h = self._th(draw, label, self.fonts["small"])
                lx = bx + max(0, (box_sz - lbl_w) // 2)
                ly = by + max(0, (box_sz - lbl_h) // 2)
                draw.text((lx, ly), label, font=self.fonts["small"], fill=fg)

            # Column divider
            if col == 0 and i + 1 < len(display_drivers):
                draw.line([(col_w, row_y), (col_w, row_y + row_h - 1)], fill=(30, 30, 30))

        return img

    # ─── Championship Leaders Card ────────────────────────────────────

    def render_championship_leaders(
            self, driver_leader: Dict, constructor_leader: Dict,
            is_live: bool = False, live_session: str = "") -> Image.Image:
        """
        Side-by-side: left = P1 driver, right = P1 constructor.
        Full height — no header bar. Small section labels at top of each half.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        drv_id = driver_leader.get("constructor_id", "")
        con_id = constructor_leader.get("constructor_id", "")

        half_w = self.display_width // 2

        # Background tints
        drv_tint = tuple(max(0, int(c * 0.14)) for c in get_team_color(drv_id))
        con_tint = tuple(max(0, int(c * 0.14)) for c in get_team_color(con_id))
        draw.rectangle([0, 0, half_w - 1, self.display_height - 1], fill=drv_tint)
        draw.rectangle([half_w, 0, self.display_width - 1, self.display_height - 1], fill=con_tint)

        # Center divider
        draw.line([(half_w, 0), (half_w, self.display_height - 1)], fill=(50, 50, 50))

        label_h = self._th(draw, "A", self.fonts["detail"])

        # Small section labels at top of each half
        draw.text((3, 1), "DRIVER", font=self.fonts["detail"], fill=(80, 80, 80))
        con_label = "CONSTR."
        cl_w = self._tw(draw, con_label, self.fonts["detail"])
        draw.text((self.display_width - cl_w - 4, 1), con_label,
                  font=self.fonts["detail"], fill=(80, 80, 80))

        content_y = label_h + 3
        content_h = self.display_height - content_y

        # ── Left accent bar + logo ────────────────────────────────
        draw.rectangle([0, 0, 2, self.display_height - 1], fill=get_team_color(drv_id))

        logo_sz = max(6, int(content_h * 0.65))
        drv_logo = self.logo_loader.get_team_logo(drv_id, logo_sz, logo_sz)
        dx = 4
        if drv_logo:
            img.paste(drv_logo, (dx, content_y + (content_h - drv_logo.height) // 2), drv_logo)
            dx += drv_logo.width + 2

        # Driver code + pts
        drv_code = driver_leader.get("code", "???")
        drv_pts  = int(driver_leader.get("points", 0))
        drv_wins = int(driver_leader.get("wins", 0))
        max_drv_w = half_w - dx - 2
        code_trunc = self._truncate(draw, drv_code, self.fonts["position"], max_drv_w)
        self._draw_text_outlined(draw, (dx, content_y), code_trunc, self.fonts["position"],
                                 fill=_team_color_bright(drv_id))
        pts_y = content_y + self._th(draw, drv_code, self.fonts["position"]) + 1
        if pts_y + 5 < self.display_height:
            wins_text = f"{drv_pts}pt  {drv_wins}W"
            wins_text = self._truncate(draw, wins_text, self.fonts["small"], max_drv_w)
            self._draw_text_outlined(draw, (dx, pts_y), wins_text,
                                     self.fonts["small"], fill=(255, 220, 50))

        # ── Right accent bar + logo ───────────────────────────────
        draw.rectangle([self.display_width - 3, 0,
                        self.display_width - 1, self.display_height - 1],
                       fill=get_team_color(con_id))

        con_logo = self.logo_loader.get_team_logo(con_id, logo_sz, logo_sz)
        cx2 = half_w + 3
        if con_logo:
            img.paste(con_logo, (cx2, content_y + (content_h - con_logo.height) // 2), con_logo)
            cx2 += con_logo.width + 2

        # Constructor name + pts
        con_pts  = int(constructor_leader.get("points", 0))
        con_wins = int(constructor_leader.get("wins", 0))
        max_con_w = self.display_width - cx2 - 5
        con_name_font = (self.fonts["position"]
                         if self._tw(draw, _team_short(con_id), self.fonts["position"]) <= max_con_w
                         else self.fonts["detail"])
        con_name = self._fit_team_name(draw, con_id, con_name_font, max_con_w)
        self._draw_text_outlined(draw, (cx2, content_y), con_name, con_name_font,
                                 fill=_team_color_bright(con_id))
        con_pts_y = content_y + self._th(draw, con_name, con_name_font) + 1
        if con_pts_y + 5 < self.display_height:
            con_stat = f"{con_pts}pt  {con_wins}W"
            con_stat = self._truncate(draw, con_stat, self.fonts["small"], max_con_w)
            self._draw_text_outlined(draw, (cx2, con_pts_y), con_stat,
                                     self.fonts["small"], fill=(255, 220, 50))

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    # ─── Championship Battle Card ─────────────────────────────────────

    def render_championship_battle_card(
            self, p1: Dict, p2: Dict,
            remaining_races: int = 0,
            gap_trend: int = 0,
            is_live: bool = False, live_session: str = "") -> Image.Image:
        """
        Driver championship title fight card.
        Left half = P1 (leader), right half = P2 (challenger).
        Bottom: gap in points + races remaining + closability bar.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        p1_cid = p1.get("constructor_id", "")
        p2_cid = p2.get("constructor_id", "")
        p1_pts = int(p1.get("points", 0))
        p2_pts = int(p2.get("points", 0))
        gap = p1_pts - p2_pts

        # Max remaining points (rough: 26 per race incl bonus point)
        max_catchable = remaining_races * 26

        half_w = self.display_width // 2

        # Background tints
        p1_tc = get_team_color(p1_cid)
        p2_tc = get_team_color(p2_cid)
        draw.rectangle([0, 0, half_w - 1, self.display_height - 1],
                       fill=tuple(max(0, int(c * 0.12)) for c in p1_tc))
        draw.rectangle([half_w, 0, self.display_width - 1, self.display_height - 1],
                       fill=tuple(max(0, int(c * 0.12)) for c in p2_tc))

        # Accent bars: left edge P1, right edge P2
        draw.rectangle([0, 0, 2, self.display_height - 1], fill=p1_tc)
        draw.rectangle([self.display_width - 3, 0,
                         self.display_width - 1, self.display_height - 1], fill=p2_tc)

        # Center divider
        draw.line([(half_w, 0), (half_w, self.display_height - 1)], fill=(40, 40, 40))

        # "BATTLE" header label
        hdr_y = 1
        hdr_h = self._th(draw, "A", self.fonts["detail"]) + 1

        battle_label = "BATTLE"
        bl_w = self._tw(draw, battle_label, self.fonts["detail"])
        draw.text(((self.display_width - bl_w) // 2, hdr_y),
                  battle_label, font=self.fonts["detail"], fill=(80, 80, 80))

        # Gap bar height (drawn at bottom)
        bar_h = 3
        content_y = hdr_y + hdr_h + 1
        # Reserve: bottom 2px team bar + bar_h + 1px gap row spacing
        gap_row_h = self._th(draw, "A", self.fonts["small"])
        bar_y = self.display_height - bar_h
        gap_row_y = bar_y - gap_row_h - 1
        content_h = gap_row_y - content_y - 1

        # ── Left half: P1 driver ───────────────────────────────────
        logo_sz = max(6, int(content_h * 0.75))
        p1_logo = self.logo_loader.get_team_logo(p1_cid, logo_sz, logo_sz)
        dx = 4
        if p1_logo:
            ly = content_y + (content_h - p1_logo.height) // 2
            img.paste(p1_logo, (dx, ly), p1_logo)
            dx += p1_logo.width + 2

        p1_code = p1.get("code", "???")
        p1_max_w = half_w - dx - 3
        code_trunc = self._truncate(draw, p1_code, self.fonts["position"], p1_max_w)
        self._draw_text_outlined(draw, (dx, content_y), code_trunc,
                                 self.fonts["position"], fill=_team_color_bright(p1_cid))
        pts_y = content_y + self._th(draw, code_trunc, self.fonts["position"]) + 1
        if pts_y + 4 < gap_row_y:
            pts_str = f"{p1_pts}pt"
            self._draw_text_outlined(draw, (dx, pts_y), pts_str,
                                     self.fonts["small"], fill=(255, 220, 50))

        # ── Right half: P2 driver (mirrored — name left of logo) ──
        p2_code = p2.get("code", "???")
        p2_logo = self.logo_loader.get_team_logo(p2_cid, logo_sz, logo_sz)
        p2_logo_x = self.display_width - 3
        if p2_logo:
            p2_logo_x = self.display_width - p2_logo.width - 4
            ly = content_y + (content_h - p2_logo.height) // 2
            img.paste(p2_logo, (p2_logo_x, ly), p2_logo)

        p2_max_w = p2_logo_x - half_w - 4
        p2_trunc = self._truncate(draw, p2_code, self.fonts["position"], p2_max_w)
        p2_code_w = self._tw(draw, p2_trunc, self.fonts["position"])
        p2_code_x = p2_logo_x - p2_code_w - 2
        if p2_code_x < half_w + 3:
            p2_code_x = half_w + 3
        self._draw_text_outlined(draw, (p2_code_x, content_y), p2_trunc,
                                 self.fonts["position"], fill=_team_color_bright(p2_cid))
        pts_y2 = content_y + self._th(draw, p2_trunc, self.fonts["position"]) + 1
        if pts_y2 + 4 < gap_row_y:
            pts_str2 = f"{p2_pts}pt"
            pts_w2 = self._tw(draw, pts_str2, self.fonts["small"])
            self._draw_text_outlined(draw, (p2_logo_x - pts_w2 - 2, pts_y2),
                                     pts_str2, self.fonts["small"], fill=(255, 220, 50))

        # ── Gap row (center) ──────────────────────────────────────
        if gap >= 0:
            gap_str = f"-{gap}pts"
        else:
            gap_str = f"+{abs(gap)}pts"
        gap_w = self._tw(draw, gap_str, self.fonts["small"])
        gap_x = (self.display_width - gap_w) // 2
        draw.text((gap_x, gap_row_y), gap_str,
                  font=self.fonts["small"], fill=(220, 220, 220))

        # Gap trend: +N = leader extended (red), -N = gap closed (green)
        if gap_trend != 0:
            trend_str = f"+{gap_trend}" if gap_trend > 0 else str(gap_trend)
            trend_color = (220, 80, 50) if gap_trend > 0 else (0, 200, 80)
            trend_w = self._tw(draw, trend_str, self.fonts["small"])
            trend_x = gap_x + gap_w + 2
            # Estimate space before right-side label
            clinch_reserve = self._tw(draw, "ALIVE", self.fonts["small"]) + 6
            if trend_x + trend_w < self.display_width - clinch_reserve:
                draw.text((trend_x, gap_row_y), trend_str,
                          font=self.fonts["small"], fill=trend_color)

        # Races remaining (left side of gap row)
        if remaining_races > 0:
            races_str = f"{remaining_races}L"  # L = races Left
            draw.text((4, gap_row_y), races_str,
                      font=self.fonts["small"], fill=(100, 100, 100))

        # Clinched / alive indicator (right side of gap row)
        if max_catchable > 0:
            if gap > max_catchable:
                clinch_str = "WON"
                clinch_color = (0, 220, 80)
            elif gap > max_catchable * 0.75:
                clinch_str = "NEAR"
                clinch_color = (255, 180, 0)
            else:
                clinch_str = "ALIVE"
                clinch_color = (180, 180, 180)
            clinch_w = self._tw(draw, clinch_str, self.fonts["small"])
            draw.text((self.display_width - clinch_w - 4, gap_row_y),
                      clinch_str, font=self.fonts["small"], fill=clinch_color)

        # ── Closability gap bar ───────────────────────────────────
        bar_x0 = 3
        bar_x1 = self.display_width - 4
        bar_w = bar_x1 - bar_x0
        draw.rectangle([bar_x0, bar_y, bar_x1, bar_y + bar_h - 1], fill=(25, 25, 25))
        if max_catchable > 0:
            fill_ratio = min(1.0, gap / max_catchable)
            fill_w = int(bar_w * fill_ratio)
            if fill_w > 0:
                # P2's team color: large fill = hard to close, small fill = alive
                bar_fill = tuple(max(0, int(c * 0.7)) for c in p2_tc)
                draw.rectangle([bar_x0, bar_y, bar_x0 + fill_w, bar_y + bar_h - 1],
                               fill=bar_fill)
            # P1 team color accent at left edge of bar
            draw.rectangle([bar_x0, bar_y, bar_x0 + 2, bar_y + bar_h - 1],
                           fill=tuple(max(0, int(c * 0.9)) for c in p1_tc))

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    def render_constructor_battle_card(
            self, p1: Dict, p2: Dict,
            remaining_races: int = 0,
            gap_trend: int = 0,
            is_live: bool = False, live_session: str = "") -> Image.Image:
        """
        Constructor championship title fight card.
        Left half = P1 constructor (leader), right half = P2 (challenger).
        Bottom: gap in points + races remaining + closability bar.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        p1_cid = p1.get("constructor_id", "")
        p2_cid = p2.get("constructor_id", "")
        p1_pts = int(p1.get("points", 0))
        p2_pts = int(p2.get("points", 0))
        gap = p1_pts - p2_pts

        # Max points a constructor can score in one race (1-2 sweep + fastest lap)
        max_catchable = remaining_races * 44

        half_w = self.display_width // 2

        # Background tints
        p1_tc = get_team_color(p1_cid)
        p2_tc = get_team_color(p2_cid)
        draw.rectangle([0, 0, half_w - 1, self.display_height - 1],
                       fill=tuple(max(0, int(c * 0.12)) for c in p1_tc))
        draw.rectangle([half_w, 0, self.display_width - 1, self.display_height - 1],
                       fill=tuple(max(0, int(c * 0.12)) for c in p2_tc))

        # Accent bars: left edge P1, right edge P2
        draw.rectangle([0, 0, 2, self.display_height - 1], fill=p1_tc)
        draw.rectangle([self.display_width - 3, 0,
                         self.display_width - 1, self.display_height - 1], fill=p2_tc)

        # Center divider
        draw.line([(half_w, 0), (half_w, self.display_height - 1)], fill=(40, 40, 40))

        # "CONSTR" header label
        hdr_y = 1
        hdr_h = self._th(draw, "A", self.fonts["detail"]) + 1
        constr_label = "CONSTR"
        cl_w = self._tw(draw, constr_label, self.fonts["detail"])
        draw.text(((self.display_width - cl_w) // 2, hdr_y),
                  constr_label, font=self.fonts["detail"], fill=(80, 80, 80))

        # Gap bar height (drawn at bottom)
        bar_h = 3
        content_y = hdr_y + hdr_h + 1
        gap_row_h = self._th(draw, "A", self.fonts["small"])
        bar_y = self.display_height - bar_h
        gap_row_y = bar_y - gap_row_h - 1
        content_h = gap_row_y - content_y - 1

        logo_sz = max(8, content_h - 2)

        # ── Left half: P1 constructor ──────────────────────────────
        p1_logo = self.logo_loader.get_team_logo(p1_cid, logo_sz, logo_sz)
        p1_dx = 4
        if p1_logo:
            ly = content_y + (content_h - p1_logo.height) // 2
            img.paste(p1_logo, (p1_dx, ly), p1_logo)
            p1_dx += p1_logo.width + 2

        p1_max_w = half_w - p1_dx - 3
        name1_trunc = self._fit_team_name(draw, p1_cid, self.fonts["small"], p1_max_w)
        self._draw_text_outlined(draw, (p1_dx, content_y), name1_trunc,
                                 self.fonts["small"], fill=_team_color_bright(p1_cid))
        pts_y1 = content_y + self._th(draw, name1_trunc, self.fonts["small"]) + 1
        if pts_y1 + 4 < gap_row_y:
            pts_str1 = f"{p1_pts}pt"
            self._draw_text_outlined(draw, (p1_dx, pts_y1), pts_str1,
                                     self.fonts["small"], fill=(255, 220, 50))

        # ── Right half: P2 constructor (mirrored) ──────────────────
        p2_logo = self.logo_loader.get_team_logo(p2_cid, logo_sz, logo_sz)
        p2_logo_x = self.display_width - 3
        if p2_logo:
            p2_logo_x = self.display_width - p2_logo.width - 4
            ly = content_y + (content_h - p2_logo.height) // 2
            img.paste(p2_logo, (p2_logo_x, ly), p2_logo)

        p2_max_w = p2_logo_x - half_w - 4
        name2_trunc = self._fit_team_name(draw, p2_cid, self.fonts["small"], p2_max_w)
        name2_w = self._tw(draw, name2_trunc, self.fonts["small"])
        name2_x = p2_logo_x - name2_w - 2
        if name2_x < half_w + 3:
            name2_x = half_w + 3
        self._draw_text_outlined(draw, (name2_x, content_y), name2_trunc,
                                 self.fonts["small"], fill=_team_color_bright(p2_cid))
        pts_y2 = content_y + self._th(draw, name2_trunc, self.fonts["small"]) + 1
        if pts_y2 + 4 < gap_row_y:
            pts_str2 = f"{p2_pts}pt"
            pts_w2 = self._tw(draw, pts_str2, self.fonts["small"])
            self._draw_text_outlined(draw, (p2_logo_x - pts_w2 - 2, pts_y2),
                                     pts_str2, self.fonts["small"], fill=(255, 220, 50))

        # ── Gap row (center) ──────────────────────────────────────
        gap_str = f"-{gap}pts" if gap >= 0 else f"+{abs(gap)}pts"
        gap_w = self._tw(draw, gap_str, self.fonts["small"])
        gap_x = (self.display_width - gap_w) // 2
        draw.text((gap_x, gap_row_y), gap_str,
                  font=self.fonts["small"], fill=(220, 220, 220))

        # Gap trend: +N = leader extended (red), -N = gap closed (green)
        if gap_trend != 0:
            trend_str = f"+{gap_trend}" if gap_trend > 0 else str(gap_trend)
            trend_color = (220, 80, 50) if gap_trend > 0 else (0, 200, 80)
            trend_w = self._tw(draw, trend_str, self.fonts["small"])
            trend_x = gap_x + gap_w + 2
            clinch_reserve = self._tw(draw, "ALIVE", self.fonts["small"]) + 6
            if trend_x + trend_w < self.display_width - clinch_reserve:
                draw.text((trend_x, gap_row_y), trend_str,
                          font=self.fonts["small"], fill=trend_color)

        if remaining_races > 0:
            races_str = f"{remaining_races}L"
            draw.text((4, gap_row_y), races_str,
                      font=self.fonts["small"], fill=(100, 100, 100))

        if max_catchable > 0:
            if gap > max_catchable:
                clinch_str = "WON"
                clinch_color = (0, 220, 80)
            elif gap > max_catchable * 0.75:
                clinch_str = "NEAR"
                clinch_color = (255, 180, 0)
            else:
                clinch_str = "ALIVE"
                clinch_color = (180, 180, 180)
            clinch_w = self._tw(draw, clinch_str, self.fonts["small"])
            draw.text((self.display_width - clinch_w - 4, gap_row_y),
                      clinch_str, font=self.fonts["small"], fill=clinch_color)

        # ── Closability gap bar ───────────────────────────────────
        bar_x0 = 3
        bar_x1 = self.display_width - 4
        bar_w = bar_x1 - bar_x0
        draw.rectangle([bar_x0, bar_y, bar_x1, bar_y + bar_h - 1], fill=(25, 25, 25))
        if max_catchable > 0:
            fill_ratio = min(1.0, gap / max_catchable)
            fill_w = int(bar_w * fill_ratio)
            if fill_w > 0:
                bar_fill = tuple(max(0, int(c * 0.7)) for c in p2_tc)
                draw.rectangle([bar_x0, bar_y, bar_x0 + fill_w, bar_y + bar_h - 1],
                               fill=bar_fill)
            draw.rectangle([bar_x0, bar_y, bar_x0 + 2, bar_y + bar_h - 1],
                           fill=tuple(max(0, int(c * 0.9)) for c in p1_tc))

        if is_live and live_session:
            self._draw_live_badge(draw, live_session)

        return img

    def render_race_gap_chart(self, race: Dict, top_n: int = 5) -> Image.Image:
        """
        Horizontal bar chart of race finish gaps for top_n finishers.
        Winner = full-width bar; others = bars shortened proportional to gap.
        Team-colored bars. Appears after the podium card per race.
        """
        img = Image.new("RGBA", (self.display_width, self.display_height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        # Disable anti-aliasing: pixel/bitmap fonts (e.g. PressStart2P) get
        # anti-aliased into dim partial-lit pixels on a 1:1 LED matrix, muddying
        # glyphs. 1-bit mode keeps strokes crisp.
        draw.fontmode = "1"

        all_results = race.get("all_results", [])
        # Use top_n finishers by position; skip DNFs / retirements with no time gap
        entries = [r for r in all_results if isinstance(r.get("position"), int)
                   and r.get("position", 0) > 0]
        entries = sorted(entries, key=lambda r: r.get("position", 99))[:top_n]

        if not entries:
            return img

        # Parse gap times → seconds for proportional bars
        # Winner has an absolute time; others have "+12.345" or "+1 Lap" etc.
        def parse_gap(entry: Dict) -> Optional[float]:
            t = entry.get("time", "")
            if not t:
                return None
            t = t.strip()
            if t.startswith("+"):
                try:
                    return float(t[1:].split()[0])
                except ValueError:
                    return None
            return 0.0  # winner

        gaps = [parse_gap(e) for e in entries]

        # Find max finite gap for scaling
        finite_gaps = [g for g in gaps if g is not None]
        max_gap = max(finite_gaps) if finite_gaps else 0.0
        if max_gap <= 0:
            max_gap = 1.0  # prevent divide-by-zero

        # Layout
        row_h = max(4, self.display_height // len(entries))
        label_w = 18
        bar_x0 = label_w + 1
        bar_max_w = self.display_width - bar_x0 - 2

        # Header: race name
        race_name = race.get("race_name", "")
        if race_name:
            short_gp = race_name.replace(" Grand Prix", " GP")
            short_gp = short_gp[:14] if len(short_gp) > 14 else short_gp
            hdr_w = self._tw(draw, short_gp, self.fonts["small"])
            draw.text(((self.display_width - hdr_w) // 2, 1),
                      short_gp, font=self.fonts["small"], fill=(120, 120, 120))
            start_y = 1 + self._th(draw, short_gp, self.fonts["small"]) + 1
        else:
            start_y = 1

        n_rows = len(entries)
        available_h = self.display_height - start_y
        row_h = max(4, available_h // n_rows)

        for i, (entry, gap_secs) in enumerate(zip(entries, gaps)):
            row_y = start_y + i * row_h
            cid = entry.get("constructor_id", "")
            code = entry.get("code", "")[:3]
            tc = _team_color_bright(cid, min_max=120)

            # Driver code label (left): actual finishing position
            pos = entry.get("position", i + 1)
            label = f"{pos}.{code}"
            draw.text((1, row_y), label, font=self.fonts["small"], fill=tc)

            # Bar
            if gap_secs is None:
                # Lapped or retired: show thin stub bar in grey
                bar_fill_w = max(2, bar_max_w // 8)
                bar_color = (60, 60, 60)
            elif gap_secs == 0.0:
                bar_fill_w = bar_max_w
                bar_color = tc
            else:
                ratio = 1.0 - min(1.0, gap_secs / max_gap)
                bar_fill_w = max(2, int(bar_max_w * ratio))
                bar_color = tuple(max(0, int(c * 0.75)) for c in tc)

            bar_y0 = row_y + 1
            bar_y1 = row_y + row_h - 2
            if bar_y1 > bar_y0:
                draw.rectangle([bar_x0, bar_y0,
                                 bar_x0 + bar_fill_w, bar_y1],
                                fill=bar_color)

        return img

    # ─── F1 Separator Card ────────────────────────────────────────────

    def render_f1_separator(self) -> Image.Image:
        """F1 logo separator card for vegas scroll transition."""
        img = Image.new("RGBA", (self.display_height, self.display_height), (0, 0, 0, 255))
        logo = self.logo_loader.get_f1_logo(
            max_height=int(self.display_height * 0.65),
            max_width=int(self.display_height * 0.65))
        if logo:
            x = (self.display_height - logo.width) // 2
            y = (self.display_height - logo.height) // 2
            img.paste(logo, (x, y), logo)
        return img
