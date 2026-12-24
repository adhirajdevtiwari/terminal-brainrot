#!/usr/bin/env python3
"""
brainrot - play a video as coloured ASCII art in your terminal, or in a small
corner pane while you keep working.

It is asciiplayer.py with three additions: --loop, --pane WxH (+ --corner), and
URL input through yt-dlp.

Needs: Python 3.8+, ffmpeg on your PATH. yt-dlp only if you pass a URL.
Nothing to pip install.

    python brainrot.py clip.mp4
    python brainrot.py clip.mp4 --loop --pane 40x22 --corner br --border
    python brainrot.py https://www.youtube.com/shorts/XXXXXXXXXXX --loop --pane 34x20
    python brainrot.py clip.mp4 --mode braille --pane 40x20
    python brainrot.py --feed "https://www.youtube.com/@channel/shorts" --pane 28x30

Press q (or Ctrl+C) to quit.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import queue
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time

BLOCK = "\u2580"           # U+2580 UPPER HALF BLOCK
RESET = "\x1b[0m"
HOME = "\x1b[H"
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"
NO_WRAP = "\x1b[?7l"       # a full-width write would otherwise scroll the screen
WRAP = "\x1b[?7h"
DEFAULT_RAMP = " .:-=+*#%@"

# corner -> which sides of the terminal the pane is pinned to
CORNERS = {"tl": ("top", "left"), "tr": ("top", "right"),
           "bl": ("bottom", "left"), "br": ("bottom", "right")}


# --------------------------------------------------------------------------
# terminal plumbing
# --------------------------------------------------------------------------

def enable_ansi() -> None:
    """Turn on ANSI escape handling in the Windows console. No-op elsewhere."""
    if os.name != "nt":
        return
    try:
        os.system("")
    except Exception:
        pass
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.SetConsoleOutputCP(65001)          # UTF-8, so the block char survives
        handle = k32.GetStdHandle(-11)          # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(handle, ctypes.byref(mode)):
            k32.SetConsoleMode(handle, ctypes.c_uint32(mode.value | 0x0004))
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def term_size():
    size = shutil.get_terminal_size(fallback=(100, 30))
    return size.columns, size.lines


class Keyboard:
    """Non-blocking single key reads, and putting the terminal back afterwards."""

    def __init__(self):
        self.fd = None
        self.saved = None
        self.win = os.name == "nt"
        if not sys.stdin.isatty():
            return
        if self.win:
            return
        try:
            import termios
            import tty

            self.fd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)              # keeps Ctrl+C working
        except Exception:
            self.fd = None

    def key(self):
        if self.win:
            try:
                import msvcrt
            except Exception:
                return None
            if msvcrt.kbhit():
                return msvcrt.getwch()
            return None
        if self.fd is None:
            return None
        import select

        ready, _, _ = select.select([self.fd], [], [], 0)
        if not ready:
            return None
        try:
            return os.read(self.fd, 1).decode("utf-8", "ignore")
        except Exception:
            return None

    def restore(self):
        if self.fd is not None and self.saved is not None:
            try:
                import termios

                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
            except Exception:
                pass
        self.fd = None


# --------------------------------------------------------------------------
# ffmpeg
# --------------------------------------------------------------------------

def need_ffmpeg():
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        return ffmpeg, ffprobe
    sys.stderr.write(
        "ffmpeg was not found on your PATH. This player uses ffmpeg to decode\n"
        "video, so install it first:\n\n"
    )
    if os.name == "nt":
        sys.stderr.write(
            "  Windows (PowerShell or cmd):\n"
            "    winget install --id Gyan.FFmpeg -e\n"
            "  or, if you use Chocolatey:\n"
            "    choco install ffmpeg\n"
        )
    elif sys.platform == "darwin":
        sys.stderr.write("  macOS:\n    brew install ffmpeg\n")
    else:
        sys.stderr.write(
            "  Debian/Ubuntu:\n    sudo apt update && sudo apt install ffmpeg\n"
            "  Fedora:\n    sudo dnf install ffmpeg\n"
            "  Arch:\n    sudo pacman -S ffmpeg\n"
        )
    sys.stderr.write(
        "\nClose and reopen your terminal after installing, then check with:\n"
        "    ffmpeg -version\n"
    )
    raise SystemExit(2)


def log(message: str) -> None:
    """Progress output. Silent on a terminal, printed when redirected to a file.

    A pane is drawn on the same terminal, so anything written to it mid-play
    would scroll the screen and break the illusion.
    """
    try:
        if sys.stderr.isatty():
            return
    except Exception:
        pass
    sys.stderr.write(message)


def is_url(text: str) -> bool:
    lowered = text.lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def need_ytdlp():
    ytdlp = shutil.which("yt-dlp")
    if ytdlp:
        return ytdlp
    sys.stderr.write(
        "You passed a URL, so I need yt-dlp to fetch it. It was not found on\n"
        "your PATH. Install it first:\n\n"
        "  any platform, if you have Python:\n"
        "    python -m pip install -U yt-dlp\n"
        "  Windows (winget):\n"
        "    winget install --id yt-dlp.yt-dlp -e\n"
        "  macOS:\n"
        "    brew install yt-dlp\n"
        "  Debian/Ubuntu:\n"
        "    sudo apt install yt-dlp\n"
    )
    sys.stderr.write(
        "\nClose and reopen your terminal after installing, then check with:\n"
        "    yt-dlp --version\n"
        "\nOr skip the download entirely: save the clip yourself and pass the\n"
        "file path instead of the URL.\n"
    )
    raise SystemExit(2)


def fetch_url(ytdlp: str, url: str, cache_dir: str, no_cache: bool) -> str:
    """Download a URL once, then keep the file so --loop is instant next time."""
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    os.makedirs(cache_dir, exist_ok=True)
    target = os.path.join(cache_dir, key + ".mp4")
    if os.path.exists(target) and os.path.getsize(target) > 0 and not no_cache:
        return target

    log("fetching %s\n" % url)
    # 720p max: a corner pane is a few dozen cells wide, so anything bigger is
    # downloaded only to be thrown away, and the decode costs CPU for nothing.
    cmd = [
        ytdlp, "--no-playlist", "--no-warnings", "-q",
        "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b",
        "--merge-output-format", "mp4",
        "-o", target, url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not os.path.exists(target):
        sys.stderr.write(
            "\nyt-dlp could not fetch that URL (exit %d).\n"
            "Common causes: the site wants a sign-in (try --cookies-from-browser),\n"
            "the video is region-locked, or yt-dlp is out of date:\n"
            "    python -m pip install -U yt-dlp\n"
            "You can also save the clip yourself and pass the file path.\n"
            % result.returncode
        )
        raise SystemExit(2)
    return target


def probe(ffprobe: str, path: str):
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries",
        "stream=width,height,sample_aspect_ratio,display_aspect_ratio,"
        "r_frame_rate,avg_frame_rate"
        ":stream_tags=rotate:stream_side_data=rotation:format=duration",
        "-of", "default=nw=1", path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise SystemExit("ffprobe could not read that video:\n" + res.stderr.strip())
    info = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            info[key.strip()] = val.strip()
    return info


def parse_ratio(text: str, fallback: float) -> float:
    """ffprobe writes frame rates as 30000/1001 and aspect ratios as 16:9."""
    try:
        separator = "/" if "/" in text else ":"
        num, den = text.split(separator)
        num, den = float(num), float(den)
        if num > 0 and den > 0:
            return num / den
    except Exception:
        pass
    return fallback


def video_aspect(info) -> float:
    """Display aspect ratio: what the picture should look like, not raw pixels."""
    width = float(info.get("width", 0) or 0)
    height = float(info.get("height", 0) or 0)
    if not width or not height:
        return 16 / 9
    dar = info.get("display_aspect_ratio", "")
    if dar and dar not in ("0:1", "N/A"):
        aspect = parse_ratio(dar, width / height)
    else:
        sar = parse_ratio(info.get("sample_aspect_ratio", "1:1"), 1.0)
        aspect = width * sar / height
    # phone videos are often stored landscape with a "rotate me" flag. ffmpeg
    # applies that flag itself, so the picture arrives portrait: flip the shape.
    rotation = info.get("rotation") or info.get("rotate") or "0"
    try:
        if int(float(rotation)) % 180 == 90:
            aspect = 1.0 / aspect
    except ValueError:
        pass
    return aspect


def video_fps(info) -> float:
    for key in ("r_frame_rate", "avg_frame_rate"):
        text = info.get(key, "")
        if text and text not in ("0/0", "N/A"):
            fps = parse_ratio(text, 0.0)
            if 1.0 <= fps <= 240.0:
                return fps
    return 25.0


class Decoder:
    """ffmpeg, decoding straight into raw RGB frames on a pipe."""

    def __init__(self, ffmpeg: str, path: str, width: int, height: int,
                 loop: bool = False, rate: float = None):
        self.ffmpeg = ffmpeg
        self.path = path
        self.width = width
        self.height = height
        self.loop = loop
        self.rate = rate
        self.frame_bytes = width * height * 3
        self.proc = None
        self.start(0.0)

    def start(self, seek: float) -> None:
        self.close()
        cmd = [self.ffmpeg, "-v", "error", "-nostdin"]
        if self.loop:
            # -stream_loop -1 makes ffmpeg itself wrap round to the start, so
            # there is no restart gap and no re-open between loops. -ss is
            # ignored by ffmpeg when combined with -stream_loop for the first
            # pass, which is fine: we only ever seek on a resize.
            cmd += ["-stream_loop", "-1"]
        if seek > 0:
            cmd += ["-ss", "%.3f" % seek]
        # a frame rate cap has to drop frames, not stretch the clip: resample
        # in ffmpeg so a 60 fps source still lasts 60 seconds at --fps 30
        filters = "scale=%d:%d:flags=area,setsar=1" % (self.width, self.height)
        if self.rate:
            filters += ",fps=%g" % self.rate
        cmd += [
            "-i", self.path,
            "-an", "-sn", "-dn",                       # no audio, subs or data
            "-vf", filters,
            "-f", "rawvideo",
            "-pix_fmt", "rgb24",
            "-",
        ]
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )

    def read(self):
        buf = self.proc.stdout.read(self.frame_bytes)
        if not buf or len(buf) < self.frame_bytes:
            return None
        return buf

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.stdout.close()
            except Exception:
                pass
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

_ESC = {}
_PAIR = {}

# A cell can only carry two colours, so every mode below splits the cell into
# sub-pixels, thresholds them, and paints the "on" sub-pixels with the
# foreground and the rest with the background.
#
#   mode     sub-pixels per cell   what it buys
#   half     1 x 2                 square pixels, the original look
#   quad     2 x 2                 twice the horizontal detail, still coloured
#   braille  2 x 4                 twice the detail both ways, one colour
#   ramp     1 x 1                 classic ASCII, brightness to character

QUAD = (" \u2597\u2596\u2584\u259d\u2590\u259e\u259f"
        "\u2598\u259a\u258c\u2599\u2580\u259c\u259b\u2588")
# index = tl*8 + tr*4 + bl*2 + br, so QUAD[0] is empty and QUAD[15] is full

BRAILLE_BITS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))
#                  left   right      rows top to bottom, braille dot numbers

MODE_GRID = {"half": (1, 2), "quad": (2, 2), "braille": (2, 4), "ramp": (1, 1)}


def esc_pair(tr, tg, tb, br, bg, bb) -> str:
    """Foreground and background in a single SGR sequence: 2 bytes cheaper per cell."""
    key = (tr, tg, tb, br, bg, bb)
    cached = _PAIR.get(key)
    if cached is None:
        cached = "\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm" % (tr, tg, tb, br, bg, bb)
        if len(_PAIR) < 60000:
            _PAIR[key] = cached
    return cached


def esc(r: int, g: int, b: int) -> str:
    key = (r, g, b)
    cached = _ESC.get(key)
    if cached is None:
        cached = "\x1b[38;2;%d;%d;%dm" % (r, g, b)
        if len(_ESC) < 30000:
            _ESC[key] = cached
    return cached


def _render(px, cols: int, rows: int, top, left, cell) -> str:
    """Walk the cell grid, ask cell(x, y) for (char, fg, bg), write the frame.

    top=None means full screen: rows are separated by a newline. With a top and
    left, every row is placed with an absolute cursor move and no newline is
    ever written, so a pane at the bottom of the screen cannot scroll it.
    """
    placed = top is not None
    out = [] if placed else [HOME]
    append = out.append
    last = None
    for y in range(rows):
        if placed:
            append("\x1b[%d;%dH" % (top + y, left + 1))
        for x in range(cols):
            ch, fg, bg = cell(x, y)
            key = (ch, fg, bg)
            if key != last:                      # same colours as the cell before?
                if bg is None:                   # ramp mode: leave the background alone
                    append(esc(fg[0], fg[1], fg[2]))
                else:
                    append(esc_pair(fg[0], fg[1], fg[2], bg[0], bg[1], bg[2]))
                last = key
            append(ch)
        if not placed and y != rows - 1:
            append("\r\n")
    return "".join(out)


def render_halfblock(px, cols: int, rows: int, top=None, left=None) -> str:
    """Each cell: foreground colour paints the upper pixel, background the lower."""
    stride = cols * 3

    def cell(x, y):
        i = (y * 2) * stride + x * 3
        j = i + stride
        return BLOCK, (px[i], px[i + 1], px[i + 2]), (px[j], px[j + 1], px[j + 2])

    return _render(px, cols, rows, top, left, cell)


def render_quad(px, cols: int, rows: int, top=None, left=None) -> str:
    """2x2 sub-pixels per cell, painted with one foreground and one background."""
    stride = cols * 2 * 3

    def cell(x, y):
        i = (y * 2) * stride + (x * 2) * 3
        k = i + stride
        sub = ((px[i], px[i + 1], px[i + 2]), (px[i + 3], px[i + 4], px[i + 5]),
               (px[k], px[k + 1], px[k + 2]), (px[k + 3], px[k + 4], px[k + 5]))
        lum = [c[0] * 299 + c[1] * 587 + c[2] * 114 for c in sub]
        mean = (lum[0] + lum[1] + lum[2] + lum[3]) / 4.0
        bits = 0
        on = [0, 0, 0]
        off = [0, 0, 0]
        n_on = n_off = 0
        for index in range(4):
            r, g, b = sub[index]
            if lum[index] >= mean:
                bits |= 8 >> index
                on[0] += r
                on[1] += g
                on[2] += b
                n_on += 1
            else:
                off[0] += r
                off[1] += g
                off[2] += b
                n_off += 1
        fg = (on[0] // n_on, on[1] // n_on, on[2] // n_on) if n_on else (0, 0, 0)
        bg = (off[0] // n_off, off[1] // n_off, off[2] // n_off) if n_off else fg
        return QUAD[bits], fg, bg

    return _render(px, cols, rows, top, left, cell)


def render_braille(px, cols: int, rows: int, top=None, left=None) -> str:
    """2x4 sub-pixels per cell: the finest shape, but one colour for the dots."""
    stride = cols * 2 * 3

    def cell(x, y):
        base = (y * 4) * stride + (x * 2) * 3
        sub = []
        for dy in range(4):
            row = base + dy * stride
            sub.append((px[row], px[row + 1], px[row + 2]))
            sub.append((px[row + 3], px[row + 4], px[row + 5]))
        lum = [c[0] * 299 + c[1] * 587 + c[2] * 114 for c in sub]
        mean = sum(lum) / 8.0
        bits = 0
        on = [0, 0, 0]
        off = [0, 0, 0]
        n_on = n_off = 0
        for index in range(8):
            r, g, b = sub[index]
            if lum[index] >= mean:
                bits |= BRAILLE_BITS[index // 2][index % 2]
                on[0] += r
                on[1] += g
                on[2] += b
                n_on += 1
            else:
                off[0] += r
                off[1] += g
                off[2] += b
                n_off += 1
        fg = (on[0] // n_on, on[1] // n_on, on[2] // n_on) if n_on else (0, 0, 0)
        bg = (off[0] // n_off, off[1] // n_off, off[2] // n_off) if n_off else fg
        return chr(0x2800 + bits), fg, bg

    return _render(px, cols, rows, top, left, cell)


def render_ramp(px, cols: int, rows: int, ramp: str = DEFAULT_RAMP,
                top=None, left=None) -> str:
    """Classic ASCII: one character per cell, picked by brightness."""
    stride = cols * 3
    top_index = len(ramp) - 1

    def cell(x, y):
        i = y * stride + x * 3
        r, g, b = px[i], px[i + 1], px[i + 2]
        lum = (r * 299 + g * 587 + b * 114) // 1000
        return ramp[(lum * top_index) // 255], (r, g, b), None

    return _render(px, cols, rows, top, left, cell)


def fit_grid(term_cols: int, term_rows: int, aspect: float,
             cell_aspect: float = 0.5):
    """Largest cols x rows block that fits, with the picture undistorted.

    cols * cell_aspect / rows == aspect   ->   cols = aspect * rows / cell_aspect
    """
    avail_cols = max(4, term_cols)
    avail_rows = max(2, term_rows - 1)                 # one row left for the status line
    rows = int(avail_cols * cell_aspect / aspect)
    rows = max(2, min(rows, avail_rows))
    cols = int(round(aspect * rows / cell_aspect))
    cols = max(4, min(cols, avail_cols))
    return cols, rows


def fit_in_box(box_cols: int, box_rows: int, aspect: float,
               cell_aspect: float = 0.5):
    """Largest undistorted picture that fits inside a fixed box, centred later."""
    rows = min(box_rows, max(2, int(box_cols * cell_aspect / aspect)))
    cols = min(box_cols, max(4, int(round(aspect * rows / cell_aspect))))
    # the integer rounding can leave a column or two unused; take them back
    rows = min(box_rows, max(2, int(round(cols * cell_aspect / aspect))))
    return cols, rows


def pane_origin(term_cols: int, term_rows: int, pane_cols: int, pane_rows: int,
                corner: str, border: bool):
    """Top row and left column (1-based) for a box pinned to one corner."""
    vertical, horizontal = CORNERS[corner]
    frame_w = pane_cols + (2 if border else 0)
    frame_h = pane_rows + (2 if border else 0)
    frame_w = min(frame_w, max(1, term_cols - 1))
    frame_h = min(frame_h, max(1, term_rows - 1))
    # leave one cell of air against the edge: a frame drawn in the very last
    # column or row gets clipped by some terminals
    top = 2 if vertical == "top" else max(1, term_rows - frame_h)
    left = 2 if horizontal == "left" else max(1, term_cols - frame_w)
    if border:
        return top + 1, left + 1                     # inside the frame
    return top, left


def draw_border(pane_top: int, pane_left: int, pane_cols: int, pane_rows: int,
                label: str = "") -> str:
    """A dim single-line box drawn once; the frames only ever touch the inside."""
    top, left = pane_top - 1, pane_left - 1
    width = pane_cols + 2
    dim = "\x1b[38;2;90;90;110m"
    out = [dim]
    out.append("\x1b[%d;%dH" % (top, left))
    out.append("\u250c" + "\u2500" * pane_cols + "\u2510")
    for y in range(pane_rows):
        out.append("\x1b[%d;%dH\u2502\x1b[%d;%dH\u2502"
                   % (top + 1 + y, left, top + 1 + y, left + width - 1))
    out.append("\x1b[%d;%dH" % (top + pane_rows + 1, left))
    if label:
        text = " " + label + " "
        if len(text) > pane_cols:
            text = text[:pane_cols]
        pad = pane_cols - len(text)
        left_pad = pad // 2
        out.append("\u2514" + "\u2500" * left_pad + text
                   + "\u2500" * (pad - left_pad) + "\u2518")
    else:
        out.append("\u2514" + "\u2500" * pane_cols + "\u2518")
    out.append(RESET)
    return "".join(out)


# --------------------------------------------------------------------------
# one clip
# --------------------------------------------------------------------------

class Player:
    """Everything one run needs: where the pane is, how to draw, and the clock."""

    def __init__(self, args, ffmpeg, ffprobe):
        self.args = args
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.out = sys.stdout
        self.keyboard = Keyboard()
        self.pane = None
        if args.pane:
            width, height = args.pane.lower().split("x")
            self.pane = (max(8, int(width)), max(4, int(height)))
        self.mode = "ramp" if args.ramp else args.mode
        self.sub_x, self.sub_y = MODE_GRID[self.mode]
        self.shown = 0
        self.dropped = 0
        self.rendered_time = 0.0
        self.payload = ""
        self.last_size = term_size()
        self.prev_last_paint = None      # when the last frame of the last clip went out
        self.first_paint = None
        self.last_paint = None
        self.switch_gap_ms = None
        self.clip_seconds = 0.0

    def layout(self, aspect):
        """Where the picture goes, for a clip of this shape."""
        if self.pane:
            term_cols, term_rows = term_size()
            # --pane WxH is a maximum: the picture keeps its own shape and the
            # frame hugs it, so a portrait clip in a wide box does not leave a
            # band of dead space on either side.
            cols, rows = fit_in_box(self.pane[0], self.pane[1], aspect,
                                    self.args.cell_aspect)
            cols = min(cols, max(4, term_cols - 2))
            rows = min(rows, max(2, term_rows - 2))
            top, left = pane_origin(term_cols, term_rows, cols, rows,
                                    self.args.corner, self.args.border)
            return cols, rows, top, left
        term_cols, term_rows = term_size()
        if self.args.width:
            term_cols = self.args.width
        if self.args.height:
            term_rows = self.args.height
        cols, rows = fit_grid(term_cols, term_rows, aspect, self.args.cell_aspect)
        return cols, rows, 1, 1

    def renderer(self, cols, rows, top, left):
        at = (top, left) if self.pane else (None, None)
        ramp = self.args.ramp
        if self.mode == "ramp":
            return lambda px: render_ramp(px, cols, rows, ramp, at[0], at[1])
        if self.mode == "quad":
            return lambda px: render_quad(px, cols, rows, at[0], at[1])
        if self.mode == "braille":
            return lambda px: render_braille(px, cols, rows, at[0], at[1])
        return lambda px: render_halfblock(px, cols, rows, at[0], at[1])

    def prepare(self, path, info):
        """Spawn a decoder for a clip and pull its first frame, before it is due.

        This is what keeps the switch between clips free of a visible gap: by
        the time the current clip ends, the next one is already decoded and
        waiting with a frame in hand.
        """
        aspect = video_aspect(info)
        source_fps = video_fps(info)
        fps = self.args.fps or source_fps
        rate = fps if fps < source_fps - 0.01 else None
        cols, rows, top, left = self.layout(aspect)
        decoder = Decoder(self.ffmpeg, path, cols * self.sub_x,
                          rows * self.sub_y, loop=False, rate=rate)
        first = decoder.read()
        if first is None:
            decoder.close()
            raise RuntimeError("no decodable frames")
        return {"path": path, "aspect": aspect, "fps": fps, "rate": rate,
                "cols": cols, "rows": rows, "top": top, "left": left,
                "decoder": decoder, "first": first}

    def play_stream(self, prepared, loop=False):
        """Play one clip to its end. Returns 'ended', 'quit' or 'budget'."""
        cols, rows = prepared["cols"], prepared["rows"]
        top, left = prepared["top"], prepared["left"]
        decoder = prepared["decoder"]
        frame = prepared["first"]
        fps = prepared["fps"]
        frame_dur = 1.0 / fps
        render = self.renderer(cols, rows, top, left)
        if self.pane and self.args.border:
            self.out.write(draw_border(top, left, cols, rows, self.args.label))
            self.out.flush()

        started = time.perf_counter()
        index = 0
        try:
            while True:
                key = self.keyboard.key()
                if key and key.lower() in ("q", "\x03"):
                    return "quit"

                now = time.perf_counter()
                target = started + index * frame_dur
                if now > target + frame_dur:                 # late: skip ahead
                    skip = min(int((now - target) / frame_dur), 120)
                    for _ in range(skip):
                        if decoder.read() is None:
                            return "ended"
                        index += 1
                        self.dropped += 1

                t0 = time.perf_counter()
                self.payload = render(frame)
                self.out.write(self.payload)
                self.out.flush()
                painted = time.perf_counter()
                self.rendered_time += painted - t0
                self.shown += 1
                index += 1
                if index == 1:
                    self.first_paint = painted
                    # the honest gap: from the last frame of the previous clip to
                    # the first frame of this one, minus one normal frame
                    if self.prev_last_paint is None:
                        self.switch_gap_ms = None
                    else:
                        self.switch_gap_ms = int(
                            (painted - self.prev_last_paint - frame_dur) * 1000)
                self.last_paint = painted

                if self.args.max_frames and self.shown >= self.args.max_frames:
                    return "budget"

                wait = started + index * frame_dur - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)

                frame = decoder.read()
                if frame is None:
                    return "ended"

                if index % 15 == 0:                          # terminal resized?
                    size = term_size()
                    if size != self.last_size:
                        self.last_size = size
                        pos = index * frame_dur
                        cols, rows, top, left = self.layout(prepared["aspect"])
                        render = self.renderer(cols, rows, top, left)
                        decoder.close()
                        decoder = Decoder(self.ffmpeg, prepared["path"],
                                          cols * self.sub_x, rows * self.sub_y,
                                          rate=prepared.get("rate"))
                        decoder.start(pos)
                        if self.pane and self.args.border:
                            self.out.write(draw_border(top, left, cols, rows,
                                                       self.args.label))
                        started = time.perf_counter() - pos
        finally:
            decoder.close()
            if self.first_paint is not None and self.last_paint is not None:
                self.clip_seconds = self.last_paint - self.first_paint
            self.prev_last_paint = self.last_paint

    def status(self, extra=""):
        elapsed = self.rendered_time
        per_frame = (elapsed / self.shown * 1000.0) if self.shown else 0.0
        sys.stderr.write(
            "frames %d shown / %d dropped  render %.1f ms/frame  %.1f KB/frame%s\n"
            % (self.shown, self.dropped, per_frame,
               (len(self.payload) / 1024.0) if self.shown else 0.0, extra))


# --------------------------------------------------------------------------
# feed mode
# --------------------------------------------------------------------------

class FeedSource:
    """A list of clips from a channel, a playlist, a single video or a file.

    yt-dlp resolves the list in flat-playlist mode: no per-video metadata, one
    cheap request, and no attempt to download anything until a clip is due.
    """

    def __init__(self, ytdlp, source, shuffle):
        self.ytdlp = ytdlp
        self.source = source
        self.shuffle = shuffle
        self.queue = []
        self.seen = set()
        self.rounds = 0
        self.delivered = 0
        self.failures = 0

    def resolve(self):
        cmd = [self.ytdlp, "--flat-playlist", "--no-warnings", "-q",
               "--print", "%(url)s"]
        # a plain file of URLs goes in through -a; anything else is the source
        if not is_url(self.source) and os.path.exists(self.source):
            cmd += ["-a", self.source]
        else:
            cmd.append(self.source)
        result = subprocess.run(cmd, capture_output=True, text=True)
        urls = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not urls and result.returncode != 0:
            log("yt-dlp could not list %s: %s\n"
                % (self.source, (result.stderr or "").strip()[:300]))
        if self.shuffle:
            random.shuffle(urls)
        return urls

    def next(self):
        if not self.queue:
            self.rounds += 1
            fresh = self.resolve()
            if not fresh:
                self.failures += 1
                return None
            unseen = [url for url in fresh if url not in self.seen]
            self.seen.update(fresh)
            # newly posted clips first, then the rest of the list again: the
            # feed never ends, and a new upload shows up on the next lap
            self.queue = unseen + [url for url in fresh if url not in set(unseen)]
        self.delivered += 1
        return self.queue.pop(0)


def trim_cache(cache_dir, limit_bytes):
    """Keep the clip cache under a size cap, oldest file first."""
    if limit_bytes <= 0:
        return
    entries = []
    for name in os.listdir(cache_dir):
        path = os.path.join(cache_dir, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        entries.append((stat.st_mtime, stat.st_size, path))
    total = sum(entry[1] for entry in entries)
    for _, size, path in sorted(entries):
        if total <= limit_bytes:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass


class Prefetcher(threading.Thread):
    """Fetch and decode the next clip while the current one is playing."""

    def __init__(self, feed, fetch, prepare, verbose):
        super().__init__(daemon=True)
        self.feed = feed
        self.fetch = fetch
        self.prepare = prepare
        self.verbose = verbose
        self.queue = queue.Queue(maxsize=1)
        self.stop_flag = threading.Event()
        self.skipped = 0

    def run(self):
        while not self.stop_flag.is_set():
            try:
                url = self.feed.next()
            except Exception as exc:                     # a listing failure
                url = None
                if self.verbose:
                    log("feed listing failed: %s\n" % exc)
            if url is None:
                # a listing that never works at all is a bad source, not a blip
                if self.feed.delivered == 0 and self.feed.failures >= 3:
                    self.stop_flag.set()
                    log("could not start a feed from %s\n" % self.feed.source)
                    break
                time.sleep(3.0)
                continue
            try:
                path = self.fetch(url)
                item = self.prepare(url, path)
            except Exception as exc:
                # one dead clip must never stop the feed
                self.skipped += 1
                if self.verbose:
                    log("skipping %s: %s\n" % (url, exc))
                continue
            item["url"] = url
            while not self.stop_flag.is_set():
                try:
                    self.queue.put(item, timeout=0.2)
                    break
                except queue.Full:
                    continue
            else:
                item["decoder"].close()

    def take(self, timeout=None):
        while True:
            try:
                return self.queue.get(timeout=timeout if timeout else 0.5)
            except queue.Empty:
                if self.stop_flag.is_set():
                    return None


# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------

def play(args) -> int:
    enable_ansi()
    ffmpeg, ffprobe = need_ffmpeg()
    player = Player(args, ffmpeg, ffprobe)
    out = player.out
    exit_code = 0

    if not args.feed:
        source = args.video
        if is_url(source):
            source = fetch_url(need_ytdlp(), source, args.cache_dir, args.no_cache)
        elif not os.path.exists(source):
            sys.stderr.write("No such file: %s\n" % source)
            return 2
        info = probe(ffprobe, source)

    out.write(HIDE_CURSOR + NO_WRAP)
    if not args.feed and args.pane and args.border:
        pass                                    # drawn per clip, once the shape is known
    out.flush()

    try:
        if args.feed:
            exit_code = play_feed(player, args)
        else:
            prepared = player.prepare(source, info)
            if args.loop:
                prepared["decoder"].close()
                cols, rows, top, left = player.layout(prepared["aspect"])
                decoder = Decoder(ffmpeg, source, cols * player.sub_x,
                                  rows * player.sub_y, loop=True,
                                  rate=prepared.get("rate"))
                prepared["decoder"] = decoder
                prepared["first"] = decoder.read()
                if prepared["first"] is None:
                    raise SystemExit("could not decode the first frame of %s" % source)
            if not args.pane:
                out.write(RESET + HOME)
                out.flush()
            player.play_stream(prepared, loop=args.loop)
    except KeyboardInterrupt:
        pass
    finally:
        player.keyboard.restore()
        out.write(RESET + WRAP + SHOW_CURSOR)
        if args.pane:
            out.write("\x1b[%d;1H\n" % (term_size()[1],))
        else:
            out.write("\n")
        out.flush()
        if args.stats or os.environ.get("BRAINROT_STATS"):
            player.status()
    return exit_code


def play_feed(player, args) -> int:
    """Play one clip after another, forever."""
    ytdlp = need_ytdlp()
    cache_dir = args.cache_dir
    os.makedirs(cache_dir, exist_ok=True)
    limit = int(args.cache_mb * 1024 * 1024)

    def fetch(url):
        path = fetch_url(ytdlp, url, cache_dir, args.no_cache)
        trim_cache(cache_dir, limit)
        return path

    def prepare(url, path):
        return player.prepare(path, probe(player.ffprobe, path))

    feed = FeedSource(ytdlp, args.feed, args.shuffle)
    prefetcher = Prefetcher(feed, fetch, prepare, verbose=True)
    prefetcher.start()

    if not args.pane:
        player.out.write(RESET + HOME)
        player.out.flush()

    clip = 0
    try:
        while True:
            item = prefetcher.take()
            if item is None:
                break
            clip += 1
            reason = player.play_stream(item)
            if args.stats or os.environ.get("BRAINROT_STATS"):
                gap = player.switch_gap_ms
                log(
                    "clip %d  %dx%d  %5.1fs  gap %s  %s\n"
                    % (clip, item["cols"], item["rows"], player.clip_seconds,
                       "first" if gap is None else "%d ms" % gap, item["url"]))
            if reason in ("quit", "budget"):
                break
    finally:
        prefetcher.stop_flag.set()
        # drain whatever the worker is holding so no ffmpeg is left running
        try:
            while True:
                item = prefetcher.queue.get_nowait()
                item["decoder"].close()
        except queue.Empty:
            pass
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Play a video as coloured ASCII art in your terminal, "
                    "or in a corner pane while you keep working.")
    parser.add_argument("video", nargs="?",
                        help="path to a video ffmpeg can read, or a URL")
    parser.add_argument("--feed", metavar="URL", default=None,
                        help="endless feed: a channel's Shorts tab, a playlist, "
                             "a single video, or a file of URLs. Plays one clip "
                             "after another, forever")
    parser.add_argument("--shuffle", action="store_true",
                        help="with --feed, play the list in random order")
    parser.add_argument("--cache-mb", type=float, default=500,
                        help="with --feed, cap the clip cache in megabytes "
                             "(default 500, 0 for no cap)")
    parser.add_argument("--loop", action="store_true",
                        help="play forever, wrapping round with no gap")
    parser.add_argument("--pane", metavar="WxH", default=None,
                        help="draw inside a fixed WxH cell box instead of the "
                             "whole terminal, like --pane 40x22")
    parser.add_argument("--corner", choices=sorted(CORNERS), default="br",
                        help="which corner the pane is pinned to (default br)")
    parser.add_argument("--border", action="store_true",
                        help="draw a box around the pane")
    parser.add_argument("--label", default="",
                        help="text to put on the bottom border line")
    parser.add_argument("--mode", choices=["half", "quad", "braille"],
                        default="quad",
                        help="how to fill a cell: quad is 2x2 sub-pixels with "
                             "two colours (default), braille is 2x4 with one, "
                             "half is the original 1x2")
    parser.add_argument("--ramp", nargs="?", const=DEFAULT_RAMP, default=None,
                        metavar="CHARS",
                        # argparse runs help text through %-formatting, so a
                        # literal % in the ramp has to be doubled.
                        help="character ramp mode instead of half blocks "
                             "(default ramp '%s')"
                             % DEFAULT_RAMP.replace("%", "%%"))
    parser.add_argument("--width", type=int, help="force output width in cells")
    parser.add_argument("--height", type=int, help="force output height in cells")
    parser.add_argument("--cell-aspect", type=float, default=0.5,
                        help="cell width / cell height (default 0.5)")
    parser.add_argument("--fps", type=float, default=None,
                        help="cap playback frame rate")
    parser.add_argument("--max-frames", type=int, default=None,
                        help="stop after N frames (handy for testing)")
    parser.add_argument("--cache-dir", default=None,
                        help="where downloaded URLs are kept "
                             "(default: a brainrot-cache folder in your temp dir)")
    parser.add_argument("--no-cache", action="store_true",
                        help="re-download the URL even if it is already cached")
    parser.add_argument("--stats", action="store_true",
                        help="print frame rate and timing when the video ends")
    args = parser.parse_args(argv)
    if args.ramp is not None and len(args.ramp) < 2:
        parser.error("--ramp needs at least 2 characters")
    if not args.video and not args.feed:
        parser.error("give a video file, a URL, or --feed URL")
    if args.video and args.feed:
        parser.error("give either a video or --feed, not both")
    if not args.cache_dir:
        args.cache_dir = os.path.join(tempfile.gettempdir(), "brainrot-cache")
    return play(args)


if __name__ == "__main__":
    raise SystemExit(main())
