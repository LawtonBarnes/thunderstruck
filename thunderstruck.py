#!/usr/bin/env python3
"""THUNDERSTRUCK -- a 1970s/80s TV-weather radar for a CRT: live NOAA
reflectivity over North Texas, painted by a rotating orange sweep on a
slow-decay phosphor (echoes hold full brightness for
HOLD then fade out over FADE), under a "plastic overlay" of orange state lines and
white airport codes, over a JOAN JET-style blue map of freeways and rivers,
with JOAN JET's vignette. Current conditions only -- no loop.

Raspberry Pi + composite video, same appliance setup as the sibling apps
under /opt: the framebuffer-write, console-mode, ABOUT and power-dialog
code below is copied from spacetruckin.py rather than shared, per this
fleet's no-shared-library convention.

How a frame is made (everything per-pixel is precomputed, so a frame is
two numpy adds and one table lookup -- cheap enough for a Pi 3B):

  * ANGLE  -- each screen pixel's bearing from the radar, 0..1023 per
    revolution, clockwise from north, computed once in true 4:3 screen
    geometry so the sweep is round on the CRT at any framebuffer size.
  * BASE   -- each pixel's (static combo, echo level) packed into one
    index. A static combo is one distinct (overlay ink + level, blue map
    level, vignette level) that occurs on screen -- several hundred --
    plus one all-black combo for where the vignette is solid. The overlay
    (state lines + labels) and the blue map are drawn once at 2x the XGA
    design size and scaled down, so antialiasing survives. The vignette
    is JOAN JET's, in VIGNETTE_LEVELS steps with a 4x4 Bayer dither
    between them (a per-frame darkening pass cost ~26 ms on a Pi 3B+);
    city labels are left out of it, like JOAN JET's HUD text.
  * LUT    -- for every (overlay, echo, age) the final framebuffer pixel
    value. "Age" is how far behind the sweep the pixel is; the table holds
    the phosphor decay (echoes fade out over FADE_DEG) and the sweep's
    own short fan, so the frame is just LUT[BASE + age].

New radar data only takes effect where the sweep passes over it (the
pixels are kept sorted by angle so the swept slice is a contiguous run),
the way the real thing repainted once per turn.
"""
import argparse
import configparser
import datetime
import fcntl
import io
import json
import math
import mmap
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zoneinfo
from pathlib import Path

import numpy as np

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame  # noqa: E402  (must come after SDL env vars are set)

VERSION = "1.2"

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "settings.ini"
MAP_PATH = BASE_DIR / "data" / "map.json"
VIGNETTE_PATH = BASE_DIR / "vignette.png"  # JOAN JET's, 720x480 black with varying alpha
UI_FONT_PATH = BASE_DIR / "VCR_OSD_MONO_1.001.ttf"  # map labels + ABOUT/power dialog, same as the fleet
LABEL_FONT_PATH = UI_FONT_PATH
LOGO_PATH = BASE_DIR / "metalshop-logo.png"
SPLASH_SECONDS = 5.0
SPLASH_PATH = BASE_DIR / "splash.png"
SPLASH_Y_OFFSET = 40  # fleet splash layout (spacetruckin.py): image raised from dead-center,
SPLASH_VERSION_FONT_SIZE = 22  # orange VERSION line underneath
SPLASH_VERSION_GAP = 20

# Everything is laid out on an XGA canvas (square pixels, 4:3) and scaled
# to whatever the framebuffer is -- 720x480 on the puppets, where the 4:3
# CRT stretches it back to the right shape.
DESIGN_W, DESIGN_H = 1024, 768
SUPERSAMPLE = 2  # overlay drawn at 2x then scaled down = antialiased lines

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
ORANGE = (0xFF, 0xA5, 0x00)

# --- Look --------------------------------------------------------------

ANGLE_STEPS = 1024  # bearing resolution per revolution (power of 2: wraps with a mask)
FAN_GAMMA = 1.3  # sweep fan brightness curve across its width
FAN_PEAK = 0.6  # fan brightness just behind the head line (head itself = 1.0)
HEAD_STEPS = 2  # angle steps of full-brightness head line
DECAY_GAMMA = 1.6  # phosphor curve: quick drop, long tail, gone at FADE_DEG
OVERLAY_LEVELS = 8  # per ink color: 0 = none .. 7 = solid
OVERLAY_INKS = (WHITE, ORANGE)  # level slots: 0, then 1..7 white, then 1..7 orange
BG_LEVELS = 16  # blue map intensity steps
VIGNETTE_LEVELS = 8  # dithered between, so no banding
BAYER4 = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]], dtype=np.float32) / 16 + 1 / 32
LABEL_SOLID = 4  # white-ink level at and above which a pixel skips the vignette

# The blue map, after JOAN JET's maprender.py COLORTRAK far-range styles
# (pure blue on black; widths x1.6 from its 480-line SD to this XGA design).
# Drawn bottom to top: (map.json key, blue, width).
BG_LAYERS = [
    ("counties", 0x48, 1.6),  # ~1 px on a 480-line tube (JOAN JET draws them dashed; solid here)
    ("freeways", 0x58, 14),  # glow underlay
    ("rivers", 0x78, 3.5),  # ~2 px on a 480-line tube
    ("freeways", 0xFF, 5),  # core
]
ECHO_LEVELS = 16

# Echo colors, light rain -> heavy, before decay. Amber phosphor: deep
# red-orange where it's faint, burning toward yellow-white in the cores.
ECHO_RAMP = [
    (0.00, (110, 26, 0)),
    (0.45, (235, 110, 10)),
    (0.80, (255, 185, 50)),
    (1.00, (255, 235, 150)),
]

LINE_WIDTH = 3  # design px (XGA); 2px minimum on composite per JOAN JET
DOT_RADIUS = 5
LABEL_FONT_SIZE = 32  # = JOAN JET's 20 px callsigns once XGA is scaled to 480 lines
LABEL_GAP = 7

# (airport code, lat, lon, where the label sits relative to the dot).
# Codes, not city names; the metroplex is FTW (Meacham) + DAL (Love Field).
CITIES = [
    ("DAL", 32.7767, -96.7970, "r"),  # Dallas
    ("FTW", 32.7555, -97.3308, "l"),  # Fort Worth
    ("SWI", 33.6357, -96.6089, "r"),  # Sherman
    ("TXK", 33.4251, -94.0477, "a"),  # Texarkana
    ("TYR", 32.3513, -95.3011, "l"),  # Tyler
    ("SHV", 32.5252, -93.7502, "b"),  # Shreveport
    ("ACT", 31.5493, -97.1467, "r"),  # Waco
    ("AUS", 30.2672, -97.7431, "r"),  # Austin
    ("LFK", 31.3382, -94.7291, "r"),  # Lufkin
    ("ABI", 32.4487, -99.7331, "r"),  # Abilene
    ("SJT", 31.4638, -100.4370, "r"),  # San Angelo
    ("SPS", 33.9137, -98.4934, "b"),  # Wichita Falls
    ("LAW", 34.6036, -98.3959, "r"),  # Lawton
    ("ADM", 34.1743, -97.1436, "r"),  # Ardmore
    ("OKC", 35.4676, -97.5164, "b"),  # Oklahoma City
]

# --- Data --------------------------------------------------------------

# NOAA/NCEP's GeoServer serves the MRMS base reflectivity mosaic (QC'd,
# all radars merged, ~2 minute updates) as a colored PNG for any lat/lon
# box. The colors follow a continuous NWS-style dBZ ramp; DBZ_ANCHORS
# walks it so each color can be turned back into a dBZ value.
WMS_URL = "https://opengeo.ncep.noaa.gov/geoserver/conus/conus_bref_qcd/ows"
WMS_LAYER = "conus_bref_qcd"
FETCH_W, FETCH_H = 640, 480  # pulled at this size, then deliberately coarsened
COARSE_W, COARSE_H = 160, 120  # the "less detailed" grid the blobs are made from
HTTP_TIMEOUT = 30
FETCH_RETRY = 60
USER_AGENT = f"THUNDERSTRUCK/{VERSION} (Raspberry Pi CRT weather radar)"

DBZ_ANCHORS = [
    ((119, 133, 173), 0), ((67, 94, 159), 8), ((94, 173, 207), 13),
    ((88, 194, 185), 16), ((75, 214, 148), 18), ((14, 214, 20), 20),
    ((9, 94, 9), 30), ((34, 107, 8), 31), ((107, 147, 5), 32.5),
    ((206, 200, 2), 34.5), ((255, 226, 0), 36), ((255, 177, 0), 42),
    ((255, 0, 0), 50), ((216, 0, 0), 55), ((150, 0, 0), 58),
    ((255, 0, 255), 63), ((140, 60, 200), 68), ((255, 255, 255), 72),
]

POWER_OPTIONS = ["NO", "YES", "RESTART"]
MOUSE_MOVE_THRESHOLD = 12
EXIT_GOTO_HOME = 42

KDSETMODE = 0x4B3A
KD_TEXT = 0x00
KD_GRAPHICS = 0x01
FBIO_WAITFORVSYNC = 0x40044620

TZ = zoneinfo.ZoneInfo("America/Chicago")


def load_settings():
    parser = configparser.ConfigParser()
    parser["thunderstruck"] = {
        "center_lat": "32.80",
        "center_lon": "-97.05",
        "center_name": "DALLAS-FORT WORTH",
        "half_height_mi": "200",
        "sweep_seconds": "12",
        "hold_degrees": "90",
        "fade_degrees": "90",
        "fan_degrees": "24",
        "min_dbz": "18",
        "max_dbz": "52",
        "refresh_minutes": "3",
        "fps": "30",
    }
    parser.read(SETTINGS_PATH)
    s = parser["thunderstruck"]
    out = {
        "center_lat": s.getfloat("center_lat"),
        "center_lon": s.getfloat("center_lon"),
        "center_name": s.get("center_name").upper(),
        "half_height_mi": s.getfloat("half_height_mi"),
        "sweep_seconds": max(1.0, s.getfloat("sweep_seconds")),
        "hold_degrees": min(270.0, max(0.0, s.getfloat("hold_degrees"))),
        "fade_degrees": max(5.0, s.getfloat("fade_degrees")),
        "fan_degrees": min(180.0, max(1.0, s.getfloat("fan_degrees"))),
        "min_dbz": s.getfloat("min_dbz"),
        "max_dbz": s.getfloat("max_dbz"),
        "refresh_minutes": max(1.0, s.getfloat("refresh_minutes")),
        "fps": max(1, s.getint("fps")),
    }
    out["fade_degrees"] = min(out["fade_degrees"], 359.0 - out["hold_degrees"])
    return out


# --- Geometry ----------------------------------------------------------

class Projection:
    """Flat lat/lon -> design-pixel mapping centered on the radar. At this
    scale (~400 miles tall) a cos(lat)-scaled equirectangular grid is
    indistinguishable from anything fancier -- and it is linear in lon/lat,
    so NOAA's EPSG:4326 image lines up with a plain resize."""

    MI_PER_DEG_LAT = 69.0

    def __init__(self, settings):
        self.lat0 = settings["center_lat"]
        self.lon0 = settings["center_lon"]
        self.half_h_mi = settings["half_height_mi"]
        self.half_w_mi = self.half_h_mi * DESIGN_W / DESIGN_H
        mi_per_deg_lon = self.MI_PER_DEG_LAT * math.cos(math.radians(self.lat0))
        self.half_lat = self.half_h_mi / self.MI_PER_DEG_LAT
        self.half_lon = self.half_w_mi / mi_per_deg_lon

    def bbox(self):
        """(lat_min, lon_min, lat_max, lon_max) of the screen."""
        return (self.lat0 - self.half_lat, self.lon0 - self.half_lon,
                self.lat0 + self.half_lat, self.lon0 + self.half_lon)

    def to_px(self, lat, lon, scale=1):
        x = (lon - self.lon0) / self.half_lon * (DESIGN_W / 2) + DESIGN_W / 2
        y = (self.lat0 - lat) / self.half_lat * (DESIGN_H / 2) + DESIGN_H / 2
        return (x * scale, y * scale)


def angle_map(width, height):
    """Each pixel's bearing from screen center in ANGLE_STEPS units,
    clockwise from north, measured in 4:3 screen geometry (not pixels)."""
    xs = (np.arange(width, dtype=np.float32) + 0.5 - width / 2) * (4.0 / width)
    ys = (np.arange(height, dtype=np.float32) + 0.5 - height / 2) * (3.0 / height)
    theta = np.arctan2(xs[None, :], -ys[:, None])  # 0 = up, clockwise positive
    steps = np.round((theta % (2 * np.pi)) / (2 * np.pi) * ANGLE_STEPS).astype(np.int64) % ANGLE_STEPS
    return steps.astype(np.uint16)


# --- Overlay (map + labels) --------------------------------------------

def _polylines(surf, runs, proj, color, width, ss):
    for run in runs:
        pts = [proj.to_px(lat, lon, ss) for lon, lat in run]
        if len(pts) >= 2:
            w = max(1, round(width * ss))
            pygame.draw.lines(surf, color, False, pts, w)
            if w > 2:
                for p in pts[1:-1]:  # round the joins so thick polylines don't notch
                    pygame.draw.circle(surf, color, p, w / 2)


def draw_overlay(proj, size):
    """(overlay, blue map) surfaces at `size`, antialiased by drawing at
    SUPERSAMPLE x the design size and scaling down. The overlay is
    channel-coded: red = white ink (labels, dots), green = orange ink (state
    lines); the map's level is its blue. Radar.__init__ decodes them."""
    ss = SUPERSAMPLE
    white_ink, orange_ink = (255, 0, 0), (0, 255, 0)
    try:
        linework = json.loads(MAP_PATH.read_text())
    except (OSError, ValueError) as exc:
        print(f"Map load failed: {exc}", file=sys.stderr)
        linework = {}
    bg = pygame.Surface((DESIGN_W * ss, DESIGN_H * ss))
    bg.fill(BLACK)
    for key, blue, width in BG_LAYERS:
        _polylines(bg, linework.get(key, []), proj, (0, 0, blue), width, ss)
    big = pygame.Surface((DESIGN_W * ss, DESIGN_H * ss))
    big.fill(BLACK)
    _polylines(big, linework.get("states", []), proj, orange_ink, LINE_WIDTH, ss)
    font = pygame.font.Font(str(LABEL_FONT_PATH), LABEL_FONT_SIZE * ss)
    for name, lat, lon, side in CITIES:
        x, y = proj.to_px(lat, lon, ss)
        pygame.draw.circle(big, white_ink, (x, y), DOT_RADIUS * ss)
        text = font.render(name.upper(), True, white_ink)
        tw, th = text.get_size()
        gap = (DOT_RADIUS + LABEL_GAP) * ss
        if side == "l":
            pos = (x - gap - tw, y - th / 2)
        elif side == "a":
            pos = (x - tw / 2, y - gap - th)
        elif side == "b":
            pos = (x - tw / 2, y + gap - th * 0.12)
        else:
            pos = (x + gap, y - th / 2)
        big.blit(text, pos)
    return pygame.transform.smoothscale(big, size), pygame.transform.smoothscale(bg, size)


def vignette_factor(size):
    """Per-pixel brightness kept by the vignette (1 = clear, 0 = black), (h, w)."""
    try:
        img = pygame.image.load(str(VIGNETTE_PATH))
    except (OSError, pygame.error) as exc:
        print(f"Vignette load failed: {exc}", file=sys.stderr)
        return np.ones((size[1], size[0]), dtype=np.float32)
    img = pygame.transform.smoothscale(img, size)
    return 1.0 - pygame.surfarray.array_alpha(img).T.astype(np.float32) / 255.0


# --- Radar data --------------------------------------------------------

def _dense_ramp():
    """DBZ_ANCHORS interpolated into a fine (colors, dbz) ladder."""
    cols, vals = [], []
    for (c0, d0), (c1, d1) in zip(DBZ_ANCHORS, DBZ_ANCHORS[1:]):
        for t in np.linspace(0, 1, 12, endpoint=False):
            cols.append([c0[i] + (c1[i] - c0[i]) * t for i in range(3)])
            vals.append(d0 + (d1 - d0) * t)
    cols.append(DBZ_ANCHORS[-1][0])
    vals.append(DBZ_ANCHORS[-1][1])
    return np.array(cols, dtype=np.float32), np.array(vals, dtype=np.float32)


RAMP_COLORS, RAMP_DBZ = _dense_ramp()


def fetch_reflectivity(proj):
    """-> (dBZ grid FETCH_H x FETCH_W float32, NaN = no echo)."""
    lat0, lon0, lat1, lon1 = proj.bbox()
    query = urllib.parse.urlencode({
        "service": "WMS", "version": "1.3.0", "request": "GetMap",
        "layers": WMS_LAYER, "styles": "", "crs": "EPSG:4326",
        "bbox": f"{lat0:.4f},{lon0:.4f},{lat1:.4f},{lon1:.4f}",
        "width": FETCH_W, "height": FETCH_H,
        "format": "image/png", "transparent": "true",
    })
    req = urllib.request.Request(f"{WMS_URL}?{query}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = resp.read()
        ctype = resp.headers.get("Content-Type", "")
    if "png" not in ctype:
        raise OSError(f"unexpected response ({ctype}): {data[:200]!r}")
    img = pygame.image.load(io.BytesIO(data), "radar.png")
    if img.get_size() != (FETCH_W, FETCH_H):
        img = pygame.transform.scale(img, (FETCH_W, FETCH_H))
    rgb = pygame.surfarray.array3d(img).transpose(1, 0, 2)  # (H, W, 3)
    alpha = pygame.surfarray.array_alpha(img).T
    dbz = np.full((FETCH_H, FETCH_W), np.nan, dtype=np.float32)
    lit = alpha > 0
    if lit.any():
        packed = (rgb[lit].astype(np.int32) * np.array([65536, 256, 1])).sum(axis=1)
        uniq, inverse = np.unique(packed, return_inverse=True)
        ucols = np.stack([uniq >> 16, (uniq >> 8) & 255, uniq & 255], axis=1).astype(np.float32)
        dist = ((ucols[:, None, :] - RAMP_COLORS[None, :, :]) ** 2).sum(axis=2)
        dbz[lit] = RAMP_DBZ[dist.argmin(axis=1)][inverse]
    return dbz


def echo_levels(dbz, settings, size):
    """dBZ grid -> soft amber blobs: intensity 0..1 from min_dbz..max_dbz,
    averaged down to the coarse grid, then smoothly scaled up to the
    framebuffer and quantized to ECHO_LEVELS (uint8, 0 = nothing)."""
    span = settings["max_dbz"] - settings["min_dbz"]
    inten = np.nan_to_num((dbz - settings["min_dbz"]) / span, nan=0.0)
    inten = np.clip(inten, 0.0, 1.0)
    fy, fx = FETCH_H // COARSE_H, FETCH_W // COARSE_W
    coarse = inten.reshape(COARSE_H, fy, COARSE_W, fx).mean(axis=(1, 3))
    gray = (np.clip(coarse, 0, 1) * 255).astype(np.uint8)
    surf = pygame.surfarray.make_surface(np.repeat(gray.T[:, :, None], 3, axis=2))
    surf = pygame.transform.smoothscale(surf, (COARSE_W // 2, COARSE_H // 2))  # extra softening
    surf = pygame.transform.smoothscale(surf, size)
    v = pygame.surfarray.array_red(surf).T.astype(np.float32) / 255.0
    # Gentle edge shaping: drop the faint haze, keep blob shoulders soft.
    v = np.clip((v - 0.04) / 0.70, 0.0, 1.0)
    v = v * v * (3 - 2 * v)  # smoothstep
    return np.round(v * (ECHO_LEVELS - 1)).astype(np.uint8)


# --- Color table -------------------------------------------------------

def echo_color(v):
    if v <= 0:
        return np.zeros(3)
    for (t0, c0), (t1, c1) in zip(ECHO_RAMP, ECHO_RAMP[1:]):
        if v <= t1:
            t = (v - t0) / (t1 - t0)
            return np.array(c0) + (np.array(c1) - np.array(c0)) * t
    return np.array(ECHO_RAMP[-1][1], dtype=float)


def build_lut(settings, bpp, combos):
    """(len(combos) * ECHO_LEVELS * ANGLE_STEPS) framebuffer pixel values,
    indexed [(combo * ECHO_LEVELS + echo) * ANGLE_STEPS + age]. A combo is
    (overlay slot, blue map level, vignette level), or (-1, 0, 0) for solid black."""
    age = np.arange(ANGLE_STEPS, dtype=np.float32)
    fade = settings["fade_degrees"] / 360 * ANGLE_STEPS
    fan = settings["fan_degrees"] / 360 * ANGLE_STEPS
    hold = settings["hold_degrees"] / 360 * ANGLE_STEPS
    t = np.clip((age - hold) / fade, 0, 1)
    decay = (1 - t) ** DECAY_GAMMA  # full brightness through the hold, then the fade
    decay[age >= hold + fade] = 0
    f = np.clip(1 - age / fan, 0, 1) ** FAN_GAMMA * FAN_PEAK
    f[age < HEAD_STEPS] = 1.0
    fan_rgb = np.array(ORANGE, dtype=np.float32)[None, :] * f[:, None]  # (A, 3)

    echo_rgb = np.array([echo_color(e / (ECHO_LEVELS - 1)) for e in range(ECHO_LEVELS)],
                        dtype=np.float32)  # (E, 3)
    under = echo_rgb[:, None, :] * decay[None, :, None] + fan_rgb[None, :, :]  # (E, A, 3)
    under = np.clip(under, 0, 255)
    # The blue map shows through where the echo/sweep is dark and gives way
    # as it brightens, rather than adding to it (blue + amber = pink).
    lit = (under.max(axis=2) / 255.0)[:, :, None]  # (E, A, 1)

    alpha = np.linspace(0, 1, OVERLAY_LEVELS, dtype=np.float32)[1:]
    slot_a = np.concatenate([[0.0]] + [alpha] * len(OVERLAY_INKS)).astype(np.float32)
    slot_rgb = np.concatenate([[[0, 0, 0]]] + [[ink] * len(alpha) for ink in OVERLAY_INKS]
                              ).astype(np.float32)
    out = np.empty((len(combos), ECHO_LEVELS, ANGLE_STEPS), dtype=np.uint16 if bpp == 16 else np.uint32)
    chunk = 16
    for c0 in range(0, len(combos), chunk):
        cs = combos[c0:c0 + chunk]
        slot, bgl = np.maximum(cs[:, 0], 0), cs[:, 1]
        vf = (cs[:, 2] / (VIGNETTE_LEVELS - 1)).astype(np.float32)[:, None, None, None]
        oa = slot_a[slot][:, None, None, None]
        orgb = slot_rgb[slot][:, None, None, :]
        blue = np.zeros((len(cs), 3), dtype=np.float32)
        blue[:, 2] = bgl / (BG_LEVELS - 1) * 255
        scene = under[None] + blue[:, None, None, :] * (1 - lit[None])  # (C, E, A, 3)
        keep = (cs[:, 0] >= 0).astype(np.float32)[:, None, None, None]  # -1 = solid black
        rgb = np.clip(np.round((oa * orgb + (1 - oa) * scene) * vf * keep), 0, 255).astype(np.uint32)
        r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
        if bpp == 16:
            out[c0:c0 + chunk] = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
        else:
            out[c0:c0 + chunk] = b | (g << 8) | (r << 16)
    return out.ravel()


# --- Framebuffer (copied from spacetruckin.py) -------------------------

def splitter_screen():
    """SPLITTER (2026-11-28): on a Pi 5's second HDMI port, STRINGS sets
    SPLITTER_SCREEN to a JSON (path/width/height/bpp/stride) describing the
    shared-memory screen to draw into instead of /dev/fb0. None otherwise."""
    path = os.environ.get("SPLITTER_SCREEN")
    if not path:
        return None
    import json
    return json.loads(Path(path).read_text())


def fb_geometry(dev="/dev/fb0"):
    split = splitter_screen()
    if split:
        return split["width"], split["height"], split["bpp"]
    sys_dir = Path("/sys/class/graphics") / Path(dev).name
    width, height = (int(x) for x in (sys_dir / "virtual_size").read_text().split(","))
    bpp = int((sys_dir / "bits_per_pixel").read_text())
    return width, height, bpp


def surface_to_raw(surface, bpp, rgb565=None):
    width, height = surface.get_size()
    if bpp == 16:
        if rgb565 is None:
            rgb565 = pygame.Surface((width, height), 0, 16)
        rgb565.blit(surface, (0, 0))
        return rgb565.get_buffer().raw
    arr = pygame.surfarray.pixels3d(surface).transpose(1, 0, 2)
    alpha = np.zeros((height, width, 1), dtype=np.uint8)
    return np.concatenate([arr[:, :, ::-1], alpha], axis=2).astype(np.uint8).tobytes()


class FrameBuffer:
    def __init__(self, dev="/dev/fb0"):
        split = splitter_screen()
        if split:
            dev = split["path"]
        sys_dir = Path("/sys/class/graphics") / Path(dev).name
        self.width, self.height, self.bpp = fb_geometry(dev)
        self.stride = split["stride"] if split else int((sys_dir / "stride").read_text())
        self.bypp = self.bpp // 8
        self.row_bytes = self.width * self.bypp
        size = self.stride * self.height
        self.fd = os.open(dev, os.O_RDWR)
        self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
        if self.bpp not in (16, 32):
            raise RuntimeError(f"Unsupported framebuffer depth: {self.bpp}bpp")
        self.rgb565 = None
        self.vsync = True

    def write_surface(self, surface):
        if surface.get_size() != (self.width, self.height):
            surface = pygame.transform.smoothscale(surface, (self.width, self.height))
        if self.bpp == 16 and self.rgb565 is None:
            self.rgb565 = pygame.Surface((self.width, self.height), 0, 16)
        self.write_raw(surface_to_raw(surface, self.bpp, self.rgb565))

    def write_raw(self, raw):
        if self.vsync:
            try:
                fcntl.ioctl(self.fd, FBIO_WAITFORVSYNC, struct.pack("I", 0))
            except OSError as exc:
                print(f"FBIO_WAITFORVSYNC unavailable ({exc}) -- writing unsynced.", file=sys.stderr)
                self.vsync = False
        if self.stride == self.row_bytes:
            self.mm.seek(0)
            self.mm.write(raw)
        else:
            for y in range(self.height):
                self.mm.seek(y * self.stride)
                self.mm.write(raw[y * self.row_bytes:(y + 1) * self.row_bytes])

    def close(self):
        self.mm.close()
        os.close(self.fd)


# --- ABOUT screen (fleet layout, copied from spacetruckin.py) ----------

ABOUT_MARGIN_Y = 48
ABOUT_LINE_GAP = 8
ABOUT_COLUMN_GAP = 16


def load_about_logo(frame_w):
    try:
        img = pygame.image.load(str(LOGO_PATH)).convert_alpha()
    except (pygame.error, OSError) as exc:
        print(f"Logo load failed: {exc}", file=sys.stderr)
        return None
    w, h = img.get_size()
    # Square-pixel art: stretch on the 720-wide NTSC framebuffer only.
    stretch = 720 / 640 if frame_w == 720 else 1.0
    return pygame.transform.smoothscale(img, (round(w * stretch), h))


def draw_about_screen(canvas, title_font, body_font, logo, title, rows):
    frame_w, frame_h = canvas.get_size()
    canvas.fill(BLACK)
    title_surf = title_font.render(title, True, ORANGE)
    canvas.blit(title_surf, ((frame_w - title_surf.get_width()) // 2, ABOUT_MARGIN_Y))
    top = ABOUT_MARGIN_Y + title_surf.get_height()
    bottom = frame_h - ABOUT_MARGIN_Y
    if logo is not None:
        bottom -= logo.get_height()
        canvas.blit(logo, ((frame_w - logo.get_width()) // 2, bottom))
    if not rows:
        return
    label_surfs = [body_font.render(label, True, ORANGE) if label else None for label, _ in rows]
    value_surfs = [body_font.render(str(value), True, WHITE) for _, value in rows]
    label_w = max((l.get_width() for l in label_surfs if l), default=0)
    value_w = max(v.get_width() for v in value_surfs)
    line_h = body_font.get_linesize() + ABOUT_LINE_GAP
    x0 = (frame_w - (label_w + ABOUT_COLUMN_GAP + value_w)) // 2
    y = top + (bottom - top - line_h * len(rows)) // 2
    for label_surf, value_surf in zip(label_surfs, value_surfs):
        if label_surf:
            canvas.blit(label_surf, (x0 + label_w - label_surf.get_width(), y))
        canvas.blit(value_surf, (x0 + label_w + ABOUT_COLUMN_GAP, y))
        y += line_h


# --- Radar engine (shared by the player and --snapshot) ----------------

class Radar:
    def __init__(self, settings, width, height, bpp):
        self.settings = settings
        self.width, self.height, self.bpp = width, height, bpp
        self.proj = Projection(settings)
        self.angle = angle_map(width, height)
        flat = self.angle.ravel()
        self.order = np.argsort(flat, kind="stable")
        self.sorted_angle = flat[self.order]
        overlay, bg = draw_overlay(self.proj, (width, height))
        steps = OVERLAY_LEVELS - 1
        w_lvl = np.round(pygame.surfarray.array_red(overlay).T / 255.0 * steps).astype(np.int64)
        o_lvl = np.round(pygame.surfarray.array_green(overlay).T / 255.0 * steps).astype(np.int64)
        # Where they overlap (a label over a line) the stronger ink wins, ties to white.
        slot = np.where(w_lvl >= o_lvl, w_lvl, np.where(o_lvl > 0, o_lvl + steps, 0))
        bg_lvl = np.round(pygame.surfarray.array_blue(bg).T / 255.0 * (BG_LEVELS - 1)).astype(np.int64)
        vf = vignette_factor((width, height))
        label = (slot >= LABEL_SOLID) & (slot <= steps)  # solid-ish white ink: above the vignette
        black = (vf < 0.5 / 256) & ~label
        dither = np.tile(BAYER4, (height // 4 + 1, width // 4 + 1))[:height, :width]
        vig = np.clip(np.floor(vf * (VIGNETTE_LEVELS - 1) + dither), 0, VIGNETTE_LEVELS - 1).astype(np.int64)
        vig[label] = VIGNETTE_LEVELS - 1
        key = np.where(black, -1, (slot * BG_LEVELS + bg_lvl) * VIGNETTE_LEVELS + vig)
        keys, inverse = np.unique(key.ravel(), return_inverse=True)
        k = np.maximum(keys, 0)
        combos = np.stack([np.where(keys < 0, -1, k // (BG_LEVELS * VIGNETTE_LEVELS)),
                           k // VIGNETTE_LEVELS % BG_LEVELS, k % VIGNETTE_LEVELS], axis=1)
        self.static = inverse.reshape(height, width).astype(np.uint32)
        self.lut = build_lut(settings, bpp, combos)
        self.combo_count = len(combos)
        empty = np.zeros((height, width), dtype=np.uint8)
        self.base = self._base_for(empty)  # what's on screen
        self.pending = self.base.copy()  # newest data, revealed by the sweep
        self.age = np.empty((height, width), dtype=np.uint16)
        self.idx = np.empty((height, width), dtype=np.uint32)
        self.out = np.empty((height, width), dtype=self.lut.dtype)
        self.last_step = None
        self.lock = threading.Lock()

    def _base_for(self, levels):
        return ((self.static * ECHO_LEVELS + levels) * ANGLE_STEPS).astype(np.uint32)

    def set_echoes(self, levels, immediate=False):
        new = self._base_for(levels)
        with self.lock:
            self.pending = new
            if immediate:
                self.base = new.copy()

    def sweep_step(self, now):
        rev = (now / self.settings["sweep_seconds"]) % 1.0
        return int(rev * ANGLE_STEPS) % ANGLE_STEPS

    def _reveal(self, a0, a1):
        """Copy pending -> base for bearings in (a0, a1] (wrapping)."""
        if a0 == a1:
            return
        if a1 > a0:
            spans = [(a0 + 1, a1 + 1)]
        else:
            spans = [(a0 + 1, ANGLE_STEPS), (0, a1 + 1)]
        base, pending = self.base.ravel(), self.pending.ravel()
        for lo, hi in spans:
            i0 = np.searchsorted(self.sorted_angle, lo, "left")
            i1 = np.searchsorted(self.sorted_angle, hi, "left")
            sel = self.order[i0:i1]
            base[sel] = pending[sel]

    def render(self, now):
        step = self.sweep_step(now)
        with self.lock:
            if self.last_step is not None:
                self._reveal(self.last_step, step)
            self.last_step = step
            np.subtract(np.uint16(step), self.angle, out=self.age)
            np.bitwise_and(self.age, ANGLE_STEPS - 1, out=self.age)
            np.add(self.base, self.age, out=self.idx)
        np.take(self.lut, self.idx, out=self.out, mode="clip")  # clip: no out= buffering
        return self.out


def lut_value_to_rgb(arr, bpp):
    if bpp == 16:
        a = arr.astype(np.uint32)
        r = ((a >> 11) & 31) * 255 // 31
        g = ((a >> 5) & 63) * 255 // 63
        b = (a & 31) * 255 // 31
    else:
        r, g, b = (arr >> 16) & 255, (arr >> 8) & 255, arr & 255
    return np.stack([r, g, b], axis=2).astype(np.uint8)


# --- Player ------------------------------------------------------------

class ThunderstruckApp:
    def __init__(self):
        import evdev  # noqa: F401  (player only -- --snapshot runs without it)
        self.settings = load_settings()
        self._quit_requested = False
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        pygame.init()
        self.fb = FrameBuffer()
        pygame.display.set_mode((self.fb.width, self.fb.height))  # headless (dummy driver)
        self.ui_font = pygame.font.Font(str(UI_FONT_PATH), 36)
        self.option_font = pygame.font.Font(str(UI_FONT_PATH), 32)
        self.about_body_font = pygame.font.Font(str(UI_FONT_PATH), 26)
        self.about_logo = load_about_logo(self.fb.width)
        self.about_canvas = None
        self.power_dialog_active = False
        self.power_dialog_selection = 0
        self.pending_power_action = None
        self.pending_exit_code = 0
        self._rel_accum = {"x": 0, "y": 0}

        self.kbd_devices = self._find_keyboards()
        import selectors
        self.selector = selectors.DefaultSelector()
        for dev in self.kbd_devices:
            self.selector.register(dev, selectors.EVENT_READ)
            try:
                dev.grab()
            except OSError as exc:
                print(f"Couldn't grab {dev.path} exclusively: {exc}", file=sys.stderr)

        self.tty_fd = None
        self.console_graphics_mode = False
        try:
            self.tty_fd = os.open("/dev/tty", os.O_RDWR)
            fcntl.ioctl(self.tty_fd, KDSETMODE, KD_GRAPHICS)
            self.console_graphics_mode = True
        except OSError as exc:
            print(f"Console graphics mode not available: {exc}", file=sys.stderr)

        splash_until = time.monotonic() + SPLASH_SECONDS
        self.fb.write_surface(self.build_splash())
        self.radar = Radar(self.settings, self.fb.width, self.fb.height, self.fb.bpp)
        self.last_fetch_ok = None  # datetime of the last good fetch
        self.last_fetch_error = None
        self.first_data = threading.Event()
        self.fetch_thread = threading.Thread(target=self._fetch_loop, daemon=True)
        self.fetch_thread.start()
        time.sleep(max(0.0, splash_until - time.monotonic()))

    def _handle_signal(self, signum, frame):
        self._quit_requested = True

    @staticmethod
    def _find_keyboards():
        import evdev
        from evdev import ecodes
        devices = []
        # SPLITTER screen N (2026-11-28): STRINGS_INPUT names the one relay
        # keyboard that screen's STRINGS types into -- read only that, and grab
        # it so the app on the other HDMI port never sees those keys.
        only = os.environ.get("STRINGS_INPUT")
        for path in evdev.list_devices():
            dev = evdev.InputDevice(path)
            if only:
                if dev.name == only:
                    try:
                        dev.grab()
                    except OSError:
                        pass
                    devices.append(dev)
                continue
            if dev.capabilities().get(ecodes.EV_KEY):
                devices.append(dev)
        if not devices:
            print("No keyboard input device found -- running headless/unattended.", file=sys.stderr)
        return devices

    def build_splash(self):
        """Fleet splash: splash.png at its own native size on black,
        raised SPLASH_Y_OFFSET, VERSION underneath. Built at the real
        framebuffer size (not DESIGN_W x DESIGN_H) so the art stays
        pixel-for-pixel like the other apps' splashes. Falls back to a
        text title if the image won't load."""
        try:
            img = pygame.image.load(str(SPLASH_PATH)).convert()
        except (pygame.error, OSError) as exc:
            print(f"Splash load failed: {exc}", file=sys.stderr)
            img = None
        if img is not None:
            w, h = self.fb.width, self.fb.height
            canvas = pygame.Surface((w, h))
            canvas.fill(BLACK)
            img_y = (h - img.get_height()) // 2 - SPLASH_Y_OFFSET
            canvas.blit(img, ((w - img.get_width()) // 2, img_y))
            vfont = pygame.font.Font(str(UI_FONT_PATH), SPLASH_VERSION_FONT_SIZE)
            v = vfont.render(f"VERSION {VERSION}", True, ORANGE)
            canvas.blit(v, ((w - v.get_width()) // 2, img_y + img.get_height() + SPLASH_VERSION_GAP))
            return canvas
        canvas = pygame.Surface((DESIGN_W, DESIGN_H))
        canvas.fill(BLACK)
        title_font = pygame.font.Font(str(LABEL_FONT_PATH), 120)
        title = title_font.render("THUNDERSTRUCK", True, ORANGE)
        y = (DESIGN_H - title.get_height()) // 2 - 40
        canvas.blit(title, ((DESIGN_W - title.get_width()) // 2, y))
        vfont = pygame.font.Font(str(UI_FONT_PATH), 31)
        v = vfont.render(f"VERSION {VERSION}", True, ORANGE)
        canvas.blit(v, ((DESIGN_W - v.get_width()) // 2, y + title.get_height() + 24))
        return canvas

    def _fetch_loop(self):
        try:
            os.nice(5)  # Linux: per-thread
        except OSError:
            pass
        first = True
        while True:
            try:
                dbz = fetch_reflectivity(self.radar.proj)
                levels = echo_levels(dbz, self.settings, (self.fb.width, self.fb.height))
                # The very first picture appears all at once under the
                # sweep's normal fade; after that the sweep repaints it.
                self.radar.set_echoes(levels, immediate=first)
                first = False
                self.last_fetch_ok = datetime.datetime.now(TZ)
                self.last_fetch_error = None
                self.first_data.set()
                wait = self.settings["refresh_minutes"] * 60
            except Exception as exc:  # network, decode -- keep the last picture
                print(f"[fetch] {exc}", file=sys.stderr, flush=True)
                self.last_fetch_error = str(exc)[:40]
                wait = FETCH_RETRY
            time.sleep(wait)

    def toggle_about(self):
        if self.about_canvas is not None:
            self.about_canvas = None
            return
        s = self.settings
        if self.last_fetch_ok:
            status = self.last_fetch_ok.strftime("%I:%M %p %Z").lstrip("0")
        else:
            status = "WAITING"
        if self.last_fetch_error:
            status += " (RETRYING)"
        canvas = pygame.Surface((self.fb.width, self.fb.height))
        draw_about_screen(canvas, self.ui_font, self.about_body_font, self.about_logo,
                          f"THUNDERSTRUCK {VERSION}", [
                              ("SOURCE", "NOAA MRMS"),
                              ("", "BASE REFLECTIVITY"),
                              ("UPDATED", status),
                              ("CENTER", s["center_name"]),
                              ("RANGE", f"{s['half_height_mi']:g} MI"),
                              ("SWEEP", f"{s['sweep_seconds']:g} SEC"),
                              ("REFRESH", f"{s['refresh_minutes']:g} MIN"),
                          ])
        self.about_canvas = canvas

    def draw_power_dialog(self, canvas):
        lines = ["ARE YOU SURE YOU WANT", "TO SHUT DOWN?"]
        line_surfs = [self.ui_font.render(line, True, WHITE) for line in lines]
        option_surfs = [
            self.option_font.render(opt, True, BLACK if i == self.power_dialog_selection else ORANGE)
            for i, opt in enumerate(POWER_OPTIONS)
        ]
        pad_x, pad_y, gap = 40, 24, 40
        options_w = sum(s.get_width() for s in option_surfs) + gap * (len(option_surfs) - 1)
        content_w = max(max(s.get_width() for s in line_surfs), options_w)
        content_h = (sum(s.get_height() for s in line_surfs) + 10 * (len(line_surfs) - 1)
                     + 30 + option_surfs[0].get_height())
        box = pygame.Surface((content_w + pad_x * 2, content_h + pad_y * 2))
        box.fill(BLACK)
        pygame.draw.rect(box, ORANGE, box.get_rect(), 3)
        y = pad_y
        for surf in line_surfs:
            box.blit(surf, ((box.get_width() - surf.get_width()) // 2, y))
            y += surf.get_height() + 10
        y += 20
        x = (box.get_width() - options_w) // 2
        for i, surf in enumerate(option_surfs):
            if i == self.power_dialog_selection:
                highlight = pygame.Rect(x - 10, y - 6, surf.get_width() + 20, surf.get_height() + 12)
                pygame.draw.rect(box, ORANGE, highlight)
            box.blit(surf, (x, y))
            x += surf.get_width() + gap
        frame_w, frame_h = canvas.get_size()
        canvas.blit(box, ((frame_w - box.get_width()) // 2, (frame_h - box.get_height()) // 2))

    def handle_keycode(self, code):
        from evdev import ecodes
        if self.power_dialog_active:
            return self.handle_power_dialog_keycode(code)
        if code in (ecodes.KEY_HOMEPAGE, ecodes.KEY_HOME):
            return "quit_home"
        elif code in (ecodes.KEY_Q, ecodes.KEY_ESC, ecodes.KEY_COMPOSE):
            return "quit"
        elif code == ecodes.KEY_BACK:
            self.toggle_about()
        elif code == ecodes.KEY_POWER:
            self.power_dialog_active = True
            self.power_dialog_selection = 0
        return None

    def handle_power_dialog_keycode(self, code):
        from evdev import ecodes
        if code in (ecodes.KEY_LEFT, ecodes.KEY_UP):
            self.power_dialog_selection = (self.power_dialog_selection - 1) % len(POWER_OPTIONS)
        elif code in (ecodes.KEY_RIGHT, ecodes.KEY_DOWN):
            self.power_dialog_selection = (self.power_dialog_selection + 1) % len(POWER_OPTIONS)
        elif code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER, ecodes.BTN_LEFT, ecodes.BTN_MOUSE):
            choice = POWER_OPTIONS[self.power_dialog_selection]
            if choice == "NO":
                self.power_dialog_active = False
            else:
                return "shutdown" if choice == "YES" else "restart"
        elif code in (ecodes.KEY_ESC, ecodes.KEY_BACK, ecodes.KEY_POWER):
            self.power_dialog_active = False
        return None

    def handle_rel_event(self, code, value):
        from evdev import ecodes
        if code == ecodes.REL_X:
            axis = "x"
        elif code == ecodes.REL_Y:
            axis = "y"
        else:
            return None
        self._rel_accum[axis] += value
        accum = self._rel_accum[axis]
        if abs(accum) < MOUSE_MOVE_THRESHOLD:
            return None
        self._rel_accum[axis] = 0
        if axis == "x":
            synthetic = ecodes.KEY_RIGHT if accum > 0 else ecodes.KEY_LEFT
        else:
            synthetic = ecodes.KEY_DOWN if accum > 0 else ecodes.KEY_UP
        return self.handle_keycode(synthetic)

    def render(self):
        if self.about_canvas is not None or self.power_dialog_active:
            if self.about_canvas is not None:
                canvas = self.about_canvas.copy()
            else:
                rgb = lut_value_to_rgb(self.radar.render(time.monotonic()), self.fb.bpp)
                canvas = pygame.surfarray.make_surface(rgb.transpose(1, 0, 2))
            if self.power_dialog_active:
                self.draw_power_dialog(canvas)
            self.fb.write_surface(canvas)
            return
        self.fb.write_raw(self.radar.render(time.monotonic()).tobytes())

    def run(self):
        from evdev import ecodes
        frame_dt = 1.0 / self.settings["fps"]
        frames, t_report = 0, time.monotonic() + 30
        try:
            running = True
            while running and not self._quit_requested:
                t0 = time.monotonic()
                for key, _ in self.selector.select(timeout=0):
                    for event in key.fileobj.read():
                        if event.type == ecodes.EV_KEY and event.value == 1:
                            result = self.handle_keycode(event.code)
                        elif event.type == ecodes.EV_REL:
                            result = self.handle_rel_event(event.code, event.value)
                        else:
                            continue
                        if result == "quit":
                            running = False
                        elif result == "quit_home":
                            running = False
                            self.pending_exit_code = EXIT_GOTO_HOME
                        elif result in ("shutdown", "restart"):
                            self.pending_power_action = result
                            running = False
                if not running:
                    break
                self.render()
                frames += 1
                now = time.monotonic()
                if now >= t_report:
                    print(f"{frames / 30:.1f} fps", file=sys.stderr, flush=True)
                    frames, t_report = 0, now + 30
                idle = 0.1 if (self.about_canvas is not None or self.power_dialog_active) else frame_dt
                time.sleep(max(0.0, idle - (now - t0)))
        finally:
            for dev in self.kbd_devices:
                try:
                    dev.ungrab()
                except OSError:
                    pass
            self.fb.close()
            if self.console_graphics_mode:
                fcntl.ioctl(self.tty_fd, KDSETMODE, KD_TEXT)
                os.write(self.tty_fd, b"\033[2J\033[H")
            if self.tty_fd is not None:
                os.close(self.tty_fd)
            pygame.quit()

        if self.pending_power_action == "shutdown":
            subprocess.run(["sudo", "shutdown", "-h", "now"])
        elif self.pending_power_action == "restart":
            subprocess.run(["sudo", "shutdown", "-r", "now"])
        sys.exit(self.pending_exit_code)


# --- Dev snapshot ------------------------------------------------------

def snapshot(path, size, at_degrees, bpp=32):
    """Renders one frame to a PNG without touching the framebuffer: the
    sweep at `at_degrees`, with a fresh fetch shown as if the sweep had
    just painted a full turn."""
    pygame.init()
    pygame.display.set_mode((1, 1))
    settings = load_settings()
    w, h = size
    radar = Radar(settings, w, h, bpp)
    t = time.monotonic()
    dbz = fetch_reflectivity(radar.proj)
    radar.set_echoes(echo_levels(dbz, settings, (w, h)), immediate=True)
    now = at_degrees / 360 * settings["sweep_seconds"]
    t0 = time.monotonic()
    out = radar.render(now)
    t1 = time.monotonic()
    rgb = lut_value_to_rgb(out, bpp)
    surf = pygame.surfarray.make_surface(rgb.transpose(1, 0, 2))
    pygame.image.save(surf, path)
    lit = int((np.nan_to_num(dbz, nan=-99) >= settings["min_dbz"]).sum())
    print(f"{radar.combo_count} static combos, LUT {radar.lut.nbytes / 1e6:.1f} MB ({bpp}bpp)")
    print(f"saved {path} {w}x{h}; fetch+setup {t0 - t:.2f}s, frame {1000 * (t1 - t0):.1f}ms, "
          f"{lit} px >= {settings['min_dbz']:g} dBZ")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--snapshot", metavar="PNG", help="render one frame to a PNG and exit")
    parser.add_argument("--size", default="1024x768", help="snapshot size, WxH")
    parser.add_argument("--at", type=float, default=135.0, help="snapshot sweep angle, degrees")
    parser.add_argument("--bpp", type=int, choices=(16, 32), default=32, help="snapshot pixel format")
    args = parser.parse_args()
    if args.snapshot:
        w, h = (int(v) for v in args.size.lower().split("x"))
        snapshot(args.snapshot, (w, h), args.at, args.bpp)
    else:
        ThunderstruckApp().run()


if __name__ == "__main__":
    main()
