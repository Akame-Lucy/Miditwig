# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""Device panel: 2.5D renders of MIDI controllers.

Drawn with QPainter, not images, so every control sits exactly where it is clicked, moves live and
stays sharp at any size. Static parts (body, print, slots) are cached in one pixmap per size; a MIDI
event repaints only the control that moved.

Layouts come from profiles (built-in or JSON files, see profiles/README.md) or, for any other
controller, are built from the controls you touch.
"""
import glob, json, math, os, sys
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QFont, QImage, QLinearGradient, QPainter, QPen, QPixmap,
                           QRadialGradient)
from PySide6.QtWidgets import QWidget

from miditwig import engine

NOTES = "C C# D D# E F F# G G# A A# B".split()
KIND_NAMES = {"cc": "CC", "note": "Note", "pc": "Program", "pb": "Pitch bend", "at": "Aftertouch"}
WHITE_KEYS = (0, 2, 4, 5, 7, 9, 11)
SHAPES = ["knob", "fader", "button", "pad"]  # what a generic control can be drawn as
KINDS = SHAPES + ["encoder", "wheel", "strip", "keys"]  # what a profile can use
HERE = os.path.dirname(os.path.abspath(__file__))
USER_PROFILES = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "miditwig", "profiles")

# Hardware finishes. Dark UI shows the light (white) edition, light UI the dark (black) one, so the
# device always stands out from the window around it.
FINISHES = {
    "dark": dict(top=("#2d2e31", "#202123", "#18181a"), edge=("#121317", "#060607"), shadow=120, ink="#ecedef",
                 cap=("#4a4e56", "#2a2d32", "#1a1c20"), key=("#41454d", "#2b2e34", "#1f2125"), key_side="#040405",
                 knob=("#555a63", "#26292e", "#0f1012"), knob_side=("#1b1c20", "#0a0a0c", "#040405"),
                 pointer="#f6f6f4", slot=("#000000", "#0b0c0e"), pad=("#3a3d44", "#24262b"), sheen=34),
    "light": dict(top=("#fafaf8", "#ececea", "#dcdcd8"), edge=("#c4c4bf", "#a3a39e"), shadow=70, ink="#1c1c1e",
                  cap=("#ffffff", "#e4e4e1", "#c9c9c5"), key=("#ffffff", "#ededea", "#d9d9d5"), key_side="#a8a8a3",
                  knob=("#ffffff", "#dededa", "#a7a7a2"), knob_side=("#d0d0cb", "#b5b5b0", "#8f8f8a"),
                  pointer="#1c1c1e", slot=("#7d7d78", "#9a9a95"), pad=("#f2f2ef", "#d8d8d4"), sheen=60),
}


def describe(key):
    kind, ch, num = key
    if kind == "note":
        return f"Note {NOTES[num % 12]}{num // 12 - 1} ({num}) · ch {ch + 1}"
    if kind in ("pb", "at"):
        return f"{KIND_NAMES[kind]} · ch {ch + 1}"
    return f"{KIND_NAMES[kind]} {num} · ch {ch + 1}"


def C(name, alpha=None):
    c = QColor(name)
    if alpha is not None:
        c.setAlpha(int(alpha))
    return c


def grad(a, b, *stops):
    g = QLinearGradient(a, b)
    for pos, col in stops:
        g.setColorAt(pos, C(col) if isinstance(col, str) else col)
    return g


def soft_shadow(p, rect, radius, dx, dy, spread, alpha, layers=6):
    """Cheap blur: stacked translucent rounded rects, darkest in the middle."""
    p.setPen(Qt.NoPen)
    for i in range(layers):
        g = spread * (i + 1) / layers
        p.setBrush(C("#000000", alpha / layers))
        p.drawRoundedRect(rect.translated(dx, dy).adjusted(-g, -g, g, g), radius + g, radius + g)


_NOISE = []


def noise():
    """Matte-plastic grain: one 128 px tile, made once."""
    if not _NOISE:
        n, raw, buf = 128, os.urandom(128 * 128), bytearray(128 * 128 * 4)
        for i, b in enumerate(raw):
            a = 10 if b & 1 else 6
            v = a if b & 2 else 0  # premultiplied: light or dark speck
            buf[i * 4:i * 4 + 4] = bytes((v, v, v, a))
        _NOISE.append(QPixmap.fromImage(QImage(bytes(buf), n, n, QImage.Format_ARGB32_Premultiplied).copy()))
    return _NOISE[0]


# ---------------------------------------------------------------- layouts and profiles
@dataclass
class Ctl:
    kind: str  # knob, fader, button, pad, white, black
    key: tuple  # (type, ch, num)
    name: str
    glyph: str
    rect: QRectF
    led: dict = None  # {type, ch, num, on, off} when the profile says the hardware has an LED here


@dataclass
class Layout:
    w: float
    h: float
    controls: list
    labels: list = field(default_factory=list)  # (text, x, y, align)
    lines: list = field(default_factory=list)  # (x1, y1, x2, y2)
    led: str = "#ff3b2f"  # the hardware's LED colour
    maker: str = ""
    screens: list = field(default_factory=list)  # (x, y, w, h) displays printed on the panel
    decor: list = field(default_factory=list)  # Ctl drawn but sending no MIDI (octave buttons, shift…)
    ignore: set = field(default_factory=set)  # messages sent but not drawn: 14-bit LSBs, jog touch…
    led_colors: dict = field(default_factory=dict)  # {"Red": 5, …}: LED values by name, for RGB pads
    led_init: list = field(default_factory=list)  # ["F0 … F7"]: mode switch LED feedback needs


def _led(raw, key, where):
    """A control's profile "led" -> {type, ch, num, on, off}, checked like a mapping's; None (with a message) if bad."""
    if raw is None:
        return None
    m = {"device": "profile", "type": key[0], "ch": key[1], "num": key[2], "led": raw}
    try:
        engine.check_led(m)
    except ValueError as e:
        print(f"miditwig: {where}: skipping led: {e}", file=sys.stderr)
        return None
    return m["led"]


def _shift(led, by, where):
    """The LED of a repeated control's copy: its num keeps the first copy's offset."""
    if led is None:
        return None
    if not 0 <= led["num"] + by <= 127:
        print(f"miditwig: {where}: skipping led: num {led['num'] + by} out of range", file=sys.stderr)
        return None
    return {**led, "num": led["num"] + by}


def keyboard(ch, first, count, x, y, w, h, led=None):
    """Piano keys: white keys first, black keys after, so they draw (and hit-test) on top."""
    notes = range(first, first + count)
    whites = [n for n in notes if n % 12 in WHITE_KEYS]
    kw = w / len(whites)
    out = [Ctl("white", ("note", ch, n), describe(("note", ch, n)), "", QRectF(x + i * kw, y, kw, h),
               _shift(led, n - first, f"key {n}"))
           for i, n in enumerate(whites)]
    for i, n in enumerate(whites):
        if (n + 1) % 12 not in WHITE_KEYS and n + 1 in notes:
            out.append(Ctl("black", ("note", ch, n + 1), describe(("note", ch, n + 1)), "",
                           QRectF(x + (i + 1) * kw - kw * 0.31, y, kw * 0.62, h * 0.62),
                           _shift(led, n + 1 - first, f"key {n + 1}")))
    return out


def from_json(d):
    """Profile file -> Layout. "count" (or a "nums" list) repeats a control: num += step, x += dx, y += dy,
    and {n} in name/glyph counts 1, 2, …"""
    ctls = []
    for c in d["controls"]:
        if c["kind"] not in KINDS:
            raise ValueError(f"unknown kind {c['kind']!r}")
        where = f"{d.get('name', 'profile')}: {c.get('name', c['kind'])}"
        if c["kind"] == "keys":
            led = _led(c.get("led"), ("note", c.get("ch", 0), c["first"]), where)
            ctls += keyboard(c.get("ch", 0), c["first"], c["count"], c["x"], c["y"], c["w"], c["h"], led)
            continue
        nums = c.get("nums") or [c.get("num", 0) + i * c.get("step", 1) for i in range(c.get("count", 1))]
        led = _led(c.get("led"), (c.get("type", "cc"), c.get("ch", 0), nums[0]), where) if nums else None
        for i, num in enumerate(nums):
            ctls.append(Ctl(c["kind"], (c.get("type", "cc"), c.get("ch", 0), num),
                            c.get("name", "Control {n}").format(n=i + 1, num=num), c.get("glyph", "").format(n=i + 1),
                            QRectF(c["x"] + i * c.get("dx", 0), c["y"] + i * c.get("dy", 0), c["w"], c["h"]),
                            _shift(led, num - nums[0], where)))
    decor = []
    for c in d.get("decor", []):
        if c["kind"] not in KINDS or c["kind"] == "keys":
            raise ValueError(f"unknown decor kind {c['kind']!r}")
        decor.append(Ctl(c["kind"], None, c.get("name", ""), c.get("glyph", ""), QRectF(c["x"], c["y"], c["w"], c["h"])))
    colors, init = d.get("led_colors", {}), d.get("led_init", [])
    if not isinstance(colors, dict) or not isinstance(init, list):
        print(f"miditwig: {d.get('name', 'profile')}: skipping led_colors/led_init: wrong type", file=sys.stderr)
        colors, init = {}, []
    good_colors = {k: v for k, v in colors.items() if isinstance(k, str) and type(v) is int and 0 <= v <= 127}
    good_init = [s for s in init if engine.sysex_bytes(s)]
    if len(good_colors) < len(colors) or len(good_init) < len(init):
        print(f"miditwig: {d.get('name', 'profile')}: skipping bad led_colors/led_init entries", file=sys.stderr)
    align = {"left": Qt.AlignLeft, "center": Qt.AlignHCenter}
    return Layout(d["size"][0], d["size"][1], ctls, [(t, x, y, align[a]) for t, x, y, a in d.get("labels", [])],
                  [tuple(l) for l in d.get("lines", [])], d.get("led", "#ff3b2f"), d.get("maker", ""),
                  [QRectF(*r) for r in d.get("screens", [])], decor, {tuple(k) for k in d.get("ignore", [])},
                  good_colors, good_init)


def nanokontrol2():
    """Korg nanoKONTROL2, factory scene (CC mode, channel 1)."""
    c = []

    def btn(num, name, glyph, x, y, w=1.05, h=0.72):
        # LEDs (External LED mode): transport, cycle and S/M/R; track and marker buttons (58-62) have none
        led = None if 58 <= num <= 62 else {"type": "cc", "ch": 0, "num": num, "on": 127, "off": 0}
        c.append(Ctl("button", ("cc", 0, num), name, glyph, QRectF(x, y, w, h), led))

    btn(58, "Track ◀", "◀", 0.8, 1.75), btn(59, "Track ▶", "▶", 2.05, 1.75)
    btn(46, "Cycle", "CYCLE", 0.8, 3.55, 1.4), btn(60, "Marker set", "SET", 2.75, 3.55, 1.0)
    btn(61, "Marker ◀", "◀", 3.95, 3.55, 1.0), btn(62, "Marker ▶", "▶", 5.15, 3.55, 1.0)
    for i, (num, name, glyph) in enumerate([(43, "Rewind", "◀◀"), (44, "Fast forward", "▶▶"), (42, "Stop", "■"),
                                            (41, "Play", "▶"), (45, "Record", "●")]):
        btn(num, name, glyph, 0.8 + i * 1.12, 6.45, 0.92, 0.92)
    for i in range(8):
        x = 7.3 + i * 2.05
        c.append(Ctl("knob", ("cc", 0, 16 + i), f"Knob {i + 1}", "", QRectF(x + 0.4, 0.7, 1.35, 1.35)))
        for j, (base, name) in enumerate([(32, "Solo"), (48, "Mute"), (64, "Rec")]):
            btn(base + i, f"{name} {i + 1}", name[0], x + 0.12, 3.0 + j * 1.6, 0.72, 0.72)
        c.append(Ctl("fader", ("cc", 0, i), f"Fader {i + 1}", "", QRectF(x + 1.12, 2.7, 0.66, 5.25)))
    labels = [("TRACK", 0.8, 1.45, Qt.AlignLeft), ("MARKER", 2.75, 3.25, Qt.AlignLeft),
              ("TRANSPORT", 0.8, 6.15, Qt.AlignLeft)]
    labels += [(str(i + 1), 7.3 + i * 2.05 + 1.0, 8.4, Qt.AlignHCenter) for i in range(8)]
    labels += [(t, 7.3 + i * 2.05 + 0.48, 2.65 + j * 1.6, Qt.AlignHCenter)
               for i in range(8) for j, t in enumerate(("SOLO", "MUTE", "REC"))]
    lines = [(7.12 + i * 2.05, 0.55, 7.12 + i * 2.05, 8.55) for i in range(9)]
    return Layout(23.9, 9.0, c, labels, lines, maker="Korg")


def profiles():
    """{lowercase name fragment: layout factory}, longest first so 'nanokontrol2' beats 'nanokontrol'."""
    found = {"nanokontrol2": nanokontrol2}
    for path in sorted(glob.glob(os.path.join(HERE, "profiles", "*.json"))) + \
            sorted(glob.glob(os.path.join(USER_PROFILES, "*.json"))):  # user files override built-ins
        try:
            with open(path) as f:
                data = json.load(f)
            from_json(data)  # validate now, not when the device shows up
            for m in data["match"]:
                found[m.lower()] = lambda data=data: from_json(data)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as e:  # bad {n.x} names too
            print(f"miditwig: skipping profile {path}: {e!r}", file=sys.stderr)
    return dict(sorted(found.items(), key=lambda kv: -len(kv[0])))


# ---------------------------------------------------------------- the widget
class Surface(QWidget):
    picked = Signal(tuple)
    grew = Signal()  # a generic device learned a control: the editor saves the layout

    def __init__(self):
        super().__init__()
        self.setMinimumSize(640, 300)
        self.setMouseTracking(True)
        self.device, self.layout_, self.values, self.mapped, self.selected = "", None, {}, set(), None
        self.learned, self.cont, self.kinds, self._ctls, self._bg, self._bg_key = [], set(), {}, None, None, None
        self.profiles = profiles()
        self.set_theme("dark")

    # ---- model
    def set_theme(self, theme):
        self.theme = theme
        self.f = FINISHES["light" if theme == "dark" else "dark"]
        self.invalidate()

    def set_device(self, name, learned=(), kinds=None):
        self.device, self.values, self.selected = name, {}, None
        prof = next((f for m, f in self.profiles.items() if m in name.lower()), None) if name else None
        self.layout_ = prof() if prof else None
        self.learned, self.kinds = [], dict(kinds or {})
        for k in learned:
            self.learn(k)
        self.invalidate()

    def invalidate(self):
        self._ctls, self._bg = None, None
        self.update()

    def learn(self, key):
        lay = self.layout_
        if key in self.learned or (lay and (key in lay.ignore or any(c.key == key for c in lay.controls))):
            return False
        self.learned.append(key)
        self._ctls = self._bg = None
        return True

    def set_kind(self, key, kind):
        if kind:
            self.kinds[key] = kind
        else:
            self.kinds.pop(key, None)
        self.invalidate()
        self.grew.emit()

    def set_value(self, key, val):
        grew = self.learn(key)
        if 0 < val < 127 and key[0] == "cc" and key not in self.cont and key in self.learned:
            self.cont.add(key)  # it sends in-between values: a knob or fader, not a button
            self._ctls = self._bg = None
            grew = True
        self.values[key] = val
        if key[0] == "pc" and val:  # program change has no release: flash like a button press
            QTimer.singleShot(160, lambda: self.values.get(key) and self.set_value(key, 0))
        if grew:
            self.grew.emit()
            return self.update()
        self.fit()
        for c in self.controls():
            if c.key == key:
                return self.update(self.px(c.rect).adjusted(-self.s, -self.s, self.s, self.s).toRect())

    def select(self, key):
        self.selected = key
        self.update()

    def shape(self, key):
        """How a generic control is drawn: the user's choice, else a guess from what it sends."""
        if key in self.kinds:
            return self.kinds[key]
        if key[0] in ("note", "pc"):
            return "pad"
        return "fader" if key[0] in ("pb", "at") else "knob" if key in self.cont else "button"

    def has_keys(self):
        n = self.device.lower()
        return not self.layout_ and "pad" not in n and ("key" in n or any(k[0] == "note" and k not in self.kinds for k in self.learned))

    def controls(self):
        if self._ctls is None:
            self._ctls, self._size = self.build()
        return self._ctls

    def size_units(self):
        self.controls()
        return self._size

    def build(self):
        lay = self.layout_
        (w, y), out = (lay.w, lay.h + 0.6) if lay else (21.4, 1.4), []
        piano = self.has_keys()
        notes = [k for k in self.learned if k[0] == "note" and k not in self.kinds]
        kch = notes[0][1] if notes else 0
        rest = [k for k in self.learned if not (piano and k[0] == "note" and k[1] == kch and k not in self.kinds)]
        # one row group per shape, like a real control surface: knobs, faders, buttons, pads, then keys
        for shape, pitch, size, row_h in (("knob", 2.05, (1.45, 1.45), 2.4), ("fader", 1.7, (0.66, 4.0), 5.0),
                                         ("button", 2.05, (1.4, 0.8), 1.7), ("pad", 2.6, (2.0, 2.0), 2.6)):
            keys = [k for k in rest if self.shape(k) == shape]
            per_row = max(1, int((w - 0.8 - size[0] - (pitch - size[0]) / 2) / pitch) + 1)
            for i, k in enumerate(keys):
                x = 0.8 + (i % per_row) * pitch + (pitch - size[0]) / 2
                out.append(Ctl(shape, k, describe(k), "", QRectF(x, y + (i // per_row) * row_h, *size)))
            y += row_h * ((len(keys) + per_row - 1) // per_row)
        if piano:
            nums = [k[2] for k in notes if k[1] == kch] or [48, 72]
            lo = min(nums + [48 if "key" in self.device.lower() else 127])
            hi = max(nums + [59])
            lo, hi = lo - lo % 12, hi + 11 - hi % 12  # whole octaves
            whites = sum(1 for n in range(lo, hi + 1) if n % 12 in WHITE_KEYS)
            kh = min(4.4, (w - 1.6) / whites * 6)
            out += keyboard(kch, lo, hi - lo + 1, 0.8, y + 0.2, w - 1.6, kh)
            y += kh + 0.5
        if lay:
            return lay.controls + out, (w, y + 0.2 if out else lay.h)
        return out, (w, max(4.2, y + 0.5))

    # ---- geometry: layouts are in abstract units, scaled to fit
    def fit(self):
        w, h = self.size_units()
        self.s = min((self.width() - 48) / w, (self.height() - 48) / (h + 0.5))
        self.ox, self.oy = (self.width() - w * self.s) / 2, (self.height() - (h + 0.4) * self.s) / 2

    def px(self, r):
        return QRectF(self.ox + r.x() * self.s, self.oy + r.y() * self.s, r.width() * self.s, r.height() * self.s)

    def hit(self, pos):
        self.fit()
        return next((c for c in reversed(self.controls()) if self.px(c.rect).adjusted(-3, -3, 3, 3).contains(pos)), None)

    def mousePressEvent(self, e):
        c = self.hit(e.position())
        if c:
            self.select(c.key)
            self.picked.emit(c.key)

    def mouseMoveEvent(self, e):
        self.setCursor(Qt.PointingHandCursor if self.hit(e.position()) else Qt.ArrowCursor)

    def resizeEvent(self, e):
        self._bg = None
        super().resizeEvent(e)

    # ---- painting
    def font_px(self, size, bold=True, spacing=0.0):
        f = QFont(self.font())
        f.setPixelSize(max(7, int(size)))
        f.setBold(bold)
        if spacing:
            f.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
        return f

    def paintEvent(self, e):
        self.fit()
        dpr = self.devicePixelRatioF()
        key = (self.width(), self.height(), dpr, self.theme)
        if self._bg is None or self._bg_key != key:
            self._bg, self._bg_key = self.render_static(dpr), key
        p = QPainter(self)
        p.drawPixmap(0, 0, self._bg)
        p.setRenderHint(QPainter.Antialiasing)
        s, clip, ink = self.s, QRectF(e.rect()), self.f["ink"]
        for c in self.controls():
            r = self.px(c.rect)
            if not r.adjusted(-s, -s, s, s).intersects(clip):
                continue
            getattr(self, "draw_" + c.kind)(p, r, self.values.get(c.key, 0), c)
            if c.key in self.mapped:  # small status LED: "assigned"
                at = QPointF(r.right() - s * 0.02, r.top() + s * 0.02)
                g = QRadialGradient(at, s * 0.22)
                g.setColorAt(0, C(ink, 120)), g.setColorAt(1, C(ink, 0))
                p.setPen(Qt.NoPen)
                p.setBrush(g)
                p.drawEllipse(at, s * 0.22, s * 0.22)
                p.setBrush(C(ink))
                p.drawEllipse(at, s * 0.075, s * 0.075)
            if c.key == self.selected:
                ring = r.adjusted(-s * 0.13, -s * 0.13, s * 0.13, s * 0.13)
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(C(ink, 50), s * 0.18))
                p.drawRoundedRect(ring, s * 0.22, s * 0.22)
                p.setPen(QPen(C(ink), max(1.5, s * 0.05)))
                p.drawRoundedRect(ring, s * 0.22, s * 0.22)

    def render_static(self, dpr):
        pm = QPixmap(int(self.width() * dpr), int(self.height() * dpr))
        pm.setDevicePixelRatio(dpr)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        w, h, s, f = self.width(), self.height(), self.s, self.f
        backdrop = QRadialGradient(QPointF(w / 2, -h * 0.25), max(w, h) * 1.05)  # studio sweep
        for pos, col in ((0, "#ffffff"), (0.55, "#e9e9e9"), (1, "#cfcfcf")) if self.theme == "light" else \
                ((0, "#2c2c2e"), (0.55, "#171718"), (1, "#0b0b0c")):
            backdrop.setColorAt(pos, C(col))
        p.fillRect(QRectF(0, 0, w, h), backdrop)

        uw, uh = self.size_units()
        body, rad, depth = self.px(QRectF(0.1, 0.1, uw - 0.2, uh - 0.2)), s * 0.42, s * 0.3
        soft_shadow(p, body, rad, 0, depth + s * 0.35, s * 0.9, f["shadow"], 10)  # on the desk
        p.setPen(Qt.NoPen)
        p.setBrush(grad(body.topLeft(), body.bottomLeft(), (0, f["edge"][0]), (1, f["edge"][1])))
        p.drawRoundedRect(body.translated(0, depth), rad, rad)  # front edge of the slab
        t = f["top"]
        p.setBrush(grad(body.topLeft(), body.bottomRight(), (0, t[0]), (0.5, t[1]), (1, t[2])))
        p.drawRoundedRect(body, rad, rad)
        p.setBrush(QBrush(noise()))
        p.drawRoundedRect(body, rad, rad)
        p.setBrush(Qt.NoBrush)  # top-left light catches the bevel
        p.setPen(QPen(QBrush(grad(body.topLeft(), body.bottomRight(), (0, C("#ffffff", 80)), (0.35, C("#ffffff", 14)),
                                  (1, C("#ffffff", 4)))), max(1.0, s * 0.04)))
        p.drawRoundedRect(body.adjusted(1, 1, -1, -1), rad, rad)

        ink = f["ink"]
        p.setPen(C(ink, 220))
        p.setFont(self.font_px(s * 0.34, True, s * 0.02))
        p.drawText(self.px(QRectF(0.75, 0.2, 12, 0.7)), Qt.AlignLeft | Qt.AlignVCenter, self.device or "No device connected")
        lay = self.layout_
        if lay:
            p.setPen(QPen(C(ink, 28), 1))
            for x1, y1, x2, y2 in lay.lines:
                p.drawLine(self.px(QRectF(x1, y1, 0, 0)).topLeft(), self.px(QRectF(x2, y2, 0, 0)).topLeft())
            p.setPen(C(ink, 180))
            p.setFont(self.font_px(s * 0.2, True, s * 0.015))
            for text, x, y, align in lay.labels:
                box = QRectF(x - 1.5, y - 0.22, 3, 0.44) if align == Qt.AlignHCenter else QRectF(x, y - 0.22, 5, 0.44)
                p.drawText(self.px(box), align | Qt.AlignVCenter, text)
            for r in lay.screens:
                self.draw_screen(p, self.px(r))
            if len(self.controls()) > len(lay.controls):  # controls the profile doesn't know, below a rule
                y = self.px(QRectF(0, lay.h, 0, 0)).top()
                p.setPen(QPen(C(ink, 50), 1, Qt.DashLine))
                p.drawLine(QPointF(body.left() + s * 0.5, y), QPointF(body.right() - s * 0.5, y))
                p.setPen(C(ink, 150))
                p.setFont(self.font_px(s * 0.18, True, s * 0.015))
                p.drawText(self.px(QRectF(0.8, lay.h + 0.05, 10, 0.4)), Qt.AlignLeft | Qt.AlignVCenter, "NOT IN THIS PROFILE")
        elif not self.learned:
            p.setPen(C(ink, 150))
            p.setFont(self.font_px(s * 0.32, False))
            p.drawText(body, Qt.AlignCenter, "Move a knob, fader, key or pad on the device to add it here")
        p.setPen(C(ink, 160))
        p.setFont(self.font_px(s * 0.2, True, s * 0.01))
        for c in self.controls():
            if c.kind in SHAPES and c.key in self.learned:
                r = self.px(c.rect)
                p.drawText(QRectF(r.center().x() - s, r.bottom() + s * 0.12, s * 2, s * 0.4),
                           Qt.AlignCenter, c.name.split(" · ")[0].upper())
        for c in self.controls() + (lay.decor if lay else []):
            r = self.px(c.rect)
            if c.kind == "knob":  # printed scale around the knob
                cen, rad = r.center(), min(r.width(), r.height()) / 2
                p.setPen(Qt.NoPen)
                p.setBrush(C(ink, 150))
                for i in range(11):
                    a = math.radians(225 - 27 * i)
                    p.drawEllipse(cen + QPointF(math.cos(a), -math.sin(a)) * rad * 1.08, s * 0.025, s * 0.025)
            elif c.kind == "fader":
                self.sideways(p, r, self.draw_slot)
        for c in (lay.decor if lay else []):  # hardware without MIDI: part of the static print
            getattr(self, "draw_" + c.kind)(p, self.px(c.rect), 0, c)
        p.end()
        return pm

    def draw_screen(self, p, r):
        """A display window: black bezel, dark glass, one diagonal reflection."""
        rad = min(r.width(), r.height()) * 0.08
        p.setPen(QPen(C("#000000", 200), 1))
        p.setBrush(C("#050506"))
        p.drawRoundedRect(r, rad, rad)
        glass = r.adjusted(r.height() * 0.08, r.height() * 0.08, -r.height() * 0.08, -r.height() * 0.08)
        p.setPen(Qt.NoPen)
        p.setBrush(grad(glass.topLeft(), glass.bottomLeft(), (0, "#16181c"), (1, "#0b0c0e")))
        p.drawRect(glass)
        p.setBrush(grad(glass.topLeft(), glass.bottomRight(), (0, C("#ffffff", 22)), (0.45, C("#ffffff", 6)),
                        (0.46, C("#ffffff", 0)), (1, C("#ffffff", 0))))
        p.drawRect(glass)

    # ---- controls
    def led(self):
        return C(self.layout_.led if self.layout_ else self.f["ink"])

    def draw_knob(self, p, r, v, ctl):
        c, R, f = r.center(), min(r.width(), r.height()) / 2, self.f
        k, depth = R * 0.76, R * 0.17
        jog = R > self.s * 1.6  # a platter, not a knob
        if v and ctl.kind != "encoder":  # editor overlay: value arc printed just inside the scale (endless: no arc)
            arc = QRectF(c.x() - R * 0.94, c.y() - R * 0.94, R * 1.88, R * 1.88)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(C(f["ink"], 220), R * 0.07, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(arc, 225 * 16, int(-270 * 16 * v / 127))
        sh = QRadialGradient(c + QPointF(R * 0.12, R * 0.3), k * 1.25)
        sh.setColorAt(0.55, C("#000000", 150)), sh.setColorAt(1, C("#000000", 0))
        p.setPen(Qt.NoPen)
        p.setBrush(sh)
        p.drawEllipse(c + QPointF(R * 0.12, R * 0.3), k * 1.25, k * 1.25)
        ks = f["knob_side"]
        p.setBrush(grad(QPointF(c.x() - k, 0), QPointF(c.x() + k, 0), (0, ks[0]), (0.4, ks[1]), (1, ks[2])))
        p.drawEllipse(c + QPointF(0, depth), k, k)  # the cylinder's side
        p.drawRect(QRectF(c.x() - k, c.y(), 2 * k, depth))
        top = QRadialGradient(c - QPointF(k * 0.4, k * 0.5), k * 1.6)
        for pos, col in zip((0, 0.45, 1), f["knob"]):
            top.setColorAt(pos, C(col))
        p.setPen(QPen(C("#000000", 160), 1))
        p.setBrush(top)
        p.drawEllipse(c, k, k)
        for i in range(48):  # knurled grip
            a = 2 * math.pi * i / 48
            d = QPointF(math.cos(a), math.sin(a))
            p.setPen(QPen(C("#ffffff", 30) if i % 2 else C("#000000", 70), max(1.0, k * 0.035)))
            p.drawLine(c + d * k * 0.84, c + d * k * 0.98)
        sheen = QConicalGradient(c, 60)
        for pos, a in ((0, f["sheen"]), (0.12, 0), (0.5, f["sheen"] * 0.65), (0.62, 0), (1, f["sheen"])):
            sheen.setColorAt(pos, C("#ffffff", a))
        p.setPen(Qt.NoPen)
        p.setBrush(sheen)
        p.drawEllipse(c, k * 0.8, k * 0.8)
        a = math.radians(225 - 270 * v / 127)
        d = QPointF(math.cos(a), -math.sin(a))
        if jog:  # flat centre with pressed grooves, a short marker at the rim
            p.setBrush(Qt.NoBrush)
            for i in range(1, 6):
                p.setPen(QPen(C("#000000", 45), 1))
                p.drawEllipse(c, k * 0.13 * i, k * 0.13 * i)
                p.setPen(QPen(C("#ffffff", 14), 1))
                p.drawEllipse(c, k * 0.13 * i + 1, k * 0.13 * i + 1)
            p.setPen(QPen(C(f["pointer"]), max(1.5, k * 0.035), Qt.SolidLine, Qt.RoundCap))
            p.drawLine(c + d * k * 0.7, c + d * k * 0.8)
            return
        p.setPen(QPen(C(f["pointer"]), max(1.5, k * 0.1), Qt.SolidLine, Qt.RoundCap))
        p.drawLine(c + d * k * 0.35, c + d * k * 0.78)

    draw_encoder = draw_knob  # endless: same cap, no printed scale

    def draw_wheel(self, p, r, v, _c):
        """Pitch / mod wheel: a ribbed cylinder in a well; the ribs roll with the value."""
        f, w, h = self.f, r.width(), r.height()
        p.setPen(Qt.NoPen)
        p.setBrush(grad(r.topLeft(), r.bottomLeft(), (0, "#000000"), (1, f["slot"][1])))
        p.drawRoundedRect(r, w * 0.22, w * 0.22)
        body = r.adjusted(w * 0.14, h * 0.035, -w * 0.14, -h * 0.035)
        k = f["knob"]
        p.setBrush(grad(body.topLeft(), body.bottomLeft(), (0, "#000000"), (0.14, k[2]), (0.5, k[0]),
                        (0.86, k[2]), (1, "#000000")))
        p.drawRoundedRect(body, w * 0.1, w * 0.1)
        turn = (v - 64) / 64 * 0.7  # radians off centre
        for i in range(-12, 13):  # grip ribs, foreshortened towards the edges
            a = turn + i * math.pi / 16
            if abs(a) < math.pi / 2 - 0.05:
                y = body.center().y() + math.sin(a) * body.height() / 2
                p.setPen(QPen(C("#000000", int(30 + 70 * math.cos(a))), max(1.0, h * 0.007)))
                p.drawLine(QPointF(body.left() + 1, y), QPointF(body.right() - 1, y))
        if abs(turn) < math.pi / 2:  # the centre mark
            y = body.center().y() + math.sin(turn) * body.height() / 2
            p.setPen(QPen(C(f["pointer"]), max(1.5, h * 0.02)))
            p.drawLine(QPointF(body.left() + w * 0.08, y), QPointF(body.right() - w * 0.08, y))

    def draw_strip(self, p, r, v, _c):
        """Touch strip: flat glossy inlay; a touch shows as a glow at the value."""
        f, vert = self.f, r.height() >= r.width()
        rad = min(r.width(), r.height()) * 0.35
        p.setPen(QPen(C("#000000", 150), 1))
        p.setBrush(grad(r.topLeft(), r.topRight() if vert else r.bottomLeft(), (0, f["slot"][0]), (1, f["slot"][1])))
        p.drawRoundedRect(r, rad, rad)
        p.setPen(QPen(C("#ffffff", 35), 1))
        p.drawRoundedRect(r.adjusted(1, 1, -1, -1), rad, rad)
        if v:
            t, size = v / 127, min(r.width(), r.height()) * 1.2
            at = QPointF(r.center().x(), r.bottom() - t * r.height()) if vert else QPointF(r.left() + t * r.width(), r.center().y())
            g = QRadialGradient(at, size)
            g.setColorAt(0, C(self.led().name(), 230)), g.setColorAt(1, C(self.led().name(), 0))
            p.save()
            p.setClipRect(r)
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            p.drawEllipse(at, size, size)
            p.restore()

    def sideways(self, p, r, draw, *args):
        """Faders are drawn upright; a wide one (crossfader) is the same drawing turned 90°, max to the right."""
        if r.width() <= r.height():
            return draw(p, r, *args)
        p.save()
        p.translate(r.center())
        p.rotate(90)
        draw(p, QRectF(-r.height() / 2, -r.width() / 2, r.height(), r.width()), *args)
        p.restore()

    def draw_slot(self, p, r):
        """Recessed fader slot with a printed scale (part of the static picture)."""
        s, f, ink = self.s, self.f, self.f["ink"]
        slot = QRectF(r.center().x() - r.width() * 0.09, r.top() + s * 0.1, r.width() * 0.18, r.height() - s * 0.2)
        p.setPen(Qt.NoPen)
        p.setBrush(grad(slot.topLeft(), slot.topRight(), (0, f["slot"][0]), (1, f["slot"][1])))
        p.drawRoundedRect(slot, slot.width() / 2, slot.width() / 2)
        p.setPen(QPen(C("#ffffff", 40), 1))
        p.drawLine(slot.bottomLeft() + QPointF(slot.width() * 0.3, 0), slot.bottomRight() - QPointF(slot.width() * 0.3, 0))
        p.setPen(QPen(C(ink, 120), 1))
        for i in range(11):
            y = r.top() + r.width() * 0.3 + (r.height() - r.width() * 0.6) * i / 10
            p.drawLine(QPointF(r.left() - s * 0.08, y), QPointF(r.left() - s * (0.2 if i % 5 == 0 else 0.14), y))

    def draw_fader(self, p, r, v, c):
        if r.width() > r.height():
            return self.sideways(p, r, self.draw_fader, v, c)
        w, f = r.width(), self.f
        cap_h = w * 0.62
        y = r.top() + (1 - v / 127) * (r.height() - cap_h)
        if v:  # value glow inside the slot, below the cap
            g = QRectF(r.center().x() - w * 0.04, y + cap_h / 2, w * 0.08, r.bottom() - self.s * 0.1 - y - cap_h / 2)
            p.setPen(Qt.NoPen)
            p.setBrush(C(f["ink"], 200))
            p.drawRoundedRect(g, g.width() / 2, g.width() / 2)
        cap = QRectF(r.left(), y, w, cap_h * 0.8)
        soft_shadow(p, cap, w * 0.1, w * 0.06, cap_h * 0.45, w * 0.12, 130, 4)
        p.setPen(Qt.NoPen)
        p.setBrush(C(f["key_side"]))
        p.drawRoundedRect(cap.translated(0, cap_h * 0.2), w * 0.1, w * 0.1)  # front face
        p.setBrush(grad(cap.topLeft(), cap.bottomLeft(), (0, f["cap"][0]), (0.5, f["cap"][1]), (1, f["cap"][2])))
        p.setPen(QPen(C("#000000", 160), 1))
        p.drawRoundedRect(cap, w * 0.1, w * 0.1)
        for i in (-2, -1, 1, 2):  # grip ridges
            yy = cap.center().y() + i * cap.height() * 0.16
            p.setPen(QPen(C("#000000", 90), 1))
            p.drawLine(QPointF(cap.left() + w * 0.12, yy), QPointF(cap.right() - w * 0.12, yy))
            p.setPen(QPen(C("#ffffff", 40), 1))
            p.drawLine(QPointF(cap.left() + w * 0.12, yy + 1), QPointF(cap.right() - w * 0.12, yy + 1))
        p.setPen(QPen(C(f["pointer"]), max(1.5, cap.height() * 0.09)))
        p.drawLine(QPointF(cap.left() + w * 0.06, cap.center().y()), QPointF(cap.right() - w * 0.06, cap.center().y()))

    def draw_button(self, p, r, v, c):
        lit, led, f = v > 0, self.led(), self.f
        d, rad = r.height() * 0.16, r.height() * 0.17
        top = r.translated(0, d * 0.6 if lit else 0)  # pressed in
        if lit:  # LED light spilling onto the panel
            halo = QRadialGradient(top.center(), max(r.width(), r.height()) * 0.95)
            halo.setColorAt(0.3, C(led.name(), 110)), halo.setColorAt(1, C(led.name(), 0))
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(top.center(), r.width() * 0.95, r.height() * 1.1)
        soft_shadow(p, r, rad, d * 0.3, d * 1.3, d * 0.9, 110, 3)
        p.setPen(Qt.NoPen)
        p.setBrush(C(f["key_side"]))
        p.drawRoundedRect(r.translated(0, d), rad, rad)  # keycap side
        if lit:
            face = grad(top.topLeft(), top.bottomLeft(), (0, led.lighter(150)), (0.55, led), (1, led.darker(140)))
        else:
            face = grad(top.topLeft(), top.bottomLeft(), (0, f["key"][0]), (0.5, f["key"][1]), (1, f["key"][2]))
        p.setPen(QPen(C("#000000", 160), 1))
        p.setBrush(face)
        p.drawRoundedRect(top, rad, rad)
        p.setPen(QPen(C("#ffffff", 90 if lit else 50), 1))
        p.drawLine(top.topLeft() + QPointF(rad, 1.2), top.topRight() + QPointF(-rad, 1.2))
        if c.glyph:
            p.setFont(self.font_px(min(top.height() * 0.34, top.width() * 0.8 / max(1.0, len(c.glyph) * 0.72))))
            p.setPen(C("#140504") if lit and led.lightness() > 100 else C(f["ink"], 225))
            p.drawText(top, Qt.AlignCenter, c.glyph)

    def draw_pad(self, p, r, v, _c):
        d, rad, f = r.height() * 0.06, r.height() * 0.12, self.f
        top = r.translated(0, d * 0.8 if v else 0)
        soft_shadow(p, r, rad, 0, d * 2, d * 2, 110, 3)
        p.setPen(Qt.NoPen)
        p.setBrush(C(f["key_side"]))
        p.drawRoundedRect(r.translated(0, d), rad, rad)
        p.setPen(QPen(C("#000000", 150), 1))
        p.setBrush(grad(top.topLeft(), top.bottomLeft(), (0, f["pad"][0]), (1, f["pad"][1])))
        p.drawRoundedRect(top, rad, rad)
        if v:  # backlit rubber, brighter the harder you hit
            led = self.led()
            g = QRadialGradient(top.center(), top.width() * 0.75)
            g.setColorAt(0, C(led.name(), 60 + v)), g.setColorAt(1, C(led.name(), 15))
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            p.drawRoundedRect(top, rad, rad)
        p.setPen(QPen(C("#ffffff", 40), 1))
        p.drawLine(top.topLeft() + QPointF(rad, 1.2), top.topRight() + QPointF(-rad, 1.2))

    def draw_white(self, p, r, v, _c):
        lip = r.height() * 0.05
        top = QRectF(r.left() + 0.5, r.top(), r.width() - 1, r.height() - lip)
        p.setPen(Qt.NoPen)
        p.setBrush(C("#8d8d88"))
        p.drawRoundedRect(QRectF(top.left(), r.top(), top.width(), r.height()), 2, 2)  # front lip
        if not v:
            p.setBrush(grad(top.topLeft(), top.bottomLeft(), (0, "#d6d6d1"), (0.08, "#f4f4f1"), (1, "#e6e6e2")))
            p.drawRoundedRect(top, 2, 2)
        else:  # dipped: the front goes down over the lip, the back falls into shadow
            top = top.adjusted(0, 0, 0, lip * 0.9)
            p.setBrush(grad(top.topLeft(), top.bottomLeft(), (0, "#8e8e89"), (0.2, "#dcdcd8"), (1, "#e9e9e5")))
            p.drawRoundedRect(top, 2, 2)
            edge = max(1.0, top.width() * 0.07)
            for x0, x1 in ((top.left(), top.left() + edge), (top.right(), top.right() - edge)):  # neighbours' walls
                p.setBrush(grad(QPointF(x0, 0), QPointF(x1, 0), (0, C("#000000", 85)), (1, C("#000000", 0))))
                p.drawRect(QRectF(min(x0, x1), top.top(), edge, top.height()))
        p.setPen(QPen(C("#5d5d58"), 1))
        p.drawLine(QPointF(r.left(), r.top()), QPointF(r.left(), r.bottom()))

    def draw_black(self, p, r, v, _c):
        lift = 0.45 if v else 1.0  # a pressed key sits lower: smaller shadow, less front showing
        soft_shadow(p, r, 2, r.width() * 0.15 * lift, r.width() * 0.25 * lift, r.width() * 0.2, 140, 3)
        p.setPen(Qt.NoPen)
        p.setBrush(C("#050506"))
        p.drawRoundedRect(r, 2, 2)
        top = r.adjusted(r.width() * 0.1, 0, -r.width() * 0.1, -r.height() * (0.03 if v else 0.1))
        p.setBrush(grad(top.topLeft(), top.bottomLeft(), (0, "#0d0d10" if v else "#1c1d21"), (0.85, "#2e3036" if v else "#34363c"),
                        (1, "#3a3d43" if v else "#4a4d54")))
        p.drawRoundedRect(top, 2, 2)
