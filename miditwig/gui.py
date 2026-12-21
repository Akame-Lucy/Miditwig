#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""Miditwig editor (PySide6). Edits ~/.config/miditwig/config.json; the engine does the mapping."""
import copy, ipaddress, json, os, re, shutil, subprocess, sys, tempfile, threading, time
from string import Template

if __package__ in (None, ""):  # run as a file: make the package importable
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QByteArray, QEventLoop, QObject, QProcess, QSettings, QStandardPaths, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QDesktopServices, QFont, QIcon, QKeySequence, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox, QStackedWidget,
                               QStyledItemDelegate, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from miditwig import APP_ID, CODENAME, __version__, backup, cli, engine, surface, update
from miditwig.surface import KIND_NAMES, Surface, describe

UPDATE_INTERVAL, UPDATE_SNOOZE = 24 * 3600, 7 * 24 * 3600  # automatic check at most daily; "Remind me in a week"
HERE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(HERE, "assets", "miditwig.svg")
SYMBOL = os.path.join(HERE, "assets", "miditwig-symbolic.svg")
FLATPAK, UNIT = cli.FLATPAK, cli.UNIT
AUTOSTART = os.path.join(os.path.dirname(os.path.dirname(engine.CONFIG)), "autostart", f"{APP_ID}.engine.desktop")
CODE2NAME = {v: k for k, v in engine.KEYS.items()}
ACTIONS = [("", "No assign"), ("key", "Keystroke"), ("knob", "Knob / fader → keys"), ("cmd", "Command"),
           ("midi", "MIDI out"), ("layer", "Layer switch"), ("macro", "Macro"), ("osc", "OSC")]
ACTION_PAYLOAD_KEYS = ("keys", "up", "down", "relative", "cmd", "to_type", "to_ch", "to_num",
                       "layer_to", "press", "release", "long", "long_ms", "host", "port", "path")
CURVES = ("linear", "soft", "hard")
THRU_TYPES = [("note", "Note"), ("cc", "CC"), ("pc", "Program change"), ("pb", "Pitch bend (7-bit)"),
              ("at", "Aftertouch")]
STEP_TYPES = [("key", "Key"), ("cmd", "Command"), ("midi", "MIDI"), ("osc", "OSC"), ("wait", "Wait")]
MAX_MACRO_STEPS = 32
PRESETS = [("Insert a preset…", ""),
           ("System volume (PipeWire/Pulse)", "pactl set-sink-volume @DEFAULT_SINK@ {pct}%"),
           ("Mute toggle", "pactl set-sink-mute @DEFAULT_SINK@ toggle"),
           ("Mic mute toggle", "pactl set-source-mute @DEFAULT_SOURCE@ toggle"),
           ("Media play / pause", "playerctl play-pause"),
           ("Media next", "playerctl next"),
           ("Media previous", "playerctl previous"),
           ("Screen brightness", "brightnessctl set {pct}%"),
           ("Launch app", "gtk-launch org.kde.konsole")]
# Amaterasu (live visuals) listens for OSC on 127.0.0.1:7000; its layers, slots and columns count from 0.
OSC_PRESETS = [("Insert an Amaterasu target…", ""),
               ("Amaterasu: master level", "/master"),
               ("Amaterasu: layer 1 opacity", "/setn/pgm/0/opacity"),
               ("Amaterasu: play clip, layer 1 slot 1", "/launch/pgm/0/0"),
               ("Amaterasu: play column 1", "/column/pgm/0"),
               ("Amaterasu: cue column 1 in preview", "/column/pvw/0"),
               ("Amaterasu: take preview to program", "/take"),
               ("Amaterasu: next cue", "/go"),
               ("Amaterasu: tap tempo", "/tap"),
               ("Amaterasu: macro 1", "/macro/0"),
               ("Amaterasu: blackout while held", "/blackout")]
def amaterasu_mapping(device, layer, kind, ch, num, path, toggle=False, pickup=False):
    """A mapping that sends a control to Amaterasu over OSC, or None when the engine would skip it."""
    m = dict(device=device, type=kind, ch=ch, num=num, action="osc", host="127.0.0.1", port=7000, path=path)
    m.update((k, v) for k, v in (("layer", layer), ("toggle", toggle), ("pickup", pickup)) if v)
    try:
        if kind not in engine.TYPES or not (engine._int(ch, 0, 15) and engine._int(num, 0, 127)):
            return None
        for check in (engine.check_layer, engine.check_shape, engine.check_osc):
            check(dict(m))  # on a copy: check_layer would add layer 0
    except (ValueError, TypeError):
        return None
    return m


def amaterasu_layouts():
    """Amaterasu's ready-made controller layouts (`amaterasu --layouts`); None if it's missing or too old."""
    # its install.sh puts it in ~/.local/bin, which a desktop session's PATH may lack
    exe = shutil.which("amaterasu", path=os.pathsep.join([os.environ.get("PATH", ""), os.path.expanduser("~/.local/bin")]))
    try:  # shortcut: the Flatpak can't run a program from outside it, so there Amaterasu counts as missing
        data = exe and json.loads(subprocess.run([exe, "--layouts"], capture_output=True, timeout=2, check=True).stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return data if isinstance(data, list) else None


def amaterasu_maps(layouts, device, layer):
    """How Amaterasu uses this controller, as Miditwig mappings; [] when Amaterasu doesn't know it."""
    for entry in layouts:  # the first match, as in Amaterasu
        ports = entry.get("ports") if isinstance(entry, dict) else None
        if isinstance(ports, list) and any(isinstance(p, str) and p.strip() and p.lower() in device.lower() for p in ports):
            raw = entry.get("mappings")
            maps = [amaterasu_mapping(device, layer, "pb" if r.get("type") == "pitch" else r.get("type"), r.get("ch"),
                                      0 if r.get("type") == "pitch" else r.get("num"), r.get("osc"),
                                      r.get("toggle"), r.get("pickup"))
                    for r in (raw if isinstance(raw, list) else ()) if isinstance(r, dict)]
            return [m for m in maps if m]
    return []


_SYSEX_START = re.compile(r"^\s*(\d+:\d+)\s+System exclusive\s+(.*)$")
_OTHER_EV = re.compile(r"^\s*\d+:\d+\s+\S")
_HEX_BYTE = re.compile(r"^[0-9A-Fa-f]{2}$")
_FALLBACK_MOUSE = ("btnleft", "btnmiddle", "btnright", "pointerdown", "pointerleft", "pointerright", "pointerup",
                   "wheeldown", "wheelleft", "wheelright", "wheelup")


def mouse_names():
    return sorted(engine.MOUSE) if engine.MOUSE else list(_FALLBACK_MOUSE)


def describe_key(key):
    if key[0] == "at":
        return f"Aftertouch · ch {key[1] + 1}"
    return describe(key)


def _int_val(val, default, lo, hi):
    if isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi:
        return val
    return default


def _is_ip(text):
    try:
        ipaddress.ip_address(text.strip())
        return True
    except ValueError:
        return False


def _style_combo(cb):
    cb.setItemDelegate(QStyledItemDelegate(cb))


# ---------------------------------------------------------------- MIDI listener (GUI side, read-only)
class Listener(QObject):
    event = Signal(str, str, int, int, int)
    sysex = Signal(str, bytes)
    ports = Signal()

    def __init__(self):
        super().__init__()
        self.names, self.proc = {}, QProcess(self)
        self._sysex, self._sysex_addr = {}, None
        self.proc.readyReadStandardOutput.connect(self.read)
        self.proc.finished.connect(lambda *_: QTimer.singleShot(300, self.start))

    def start(self):
        ports = engine.sources()
        self.names = {a: c for a, c, _ in ports}
        self._sysex.clear()
        self._sysex_addr = None
        self.proc.start("aseqdump", ["-p", ",".join(["0:1", *self.names])])
        self.ports.emit()

    def feed_sysex(self, line):
        """Join aseqdump 'System exclusive' lines per device until F7; emit sysex(addr, bytes)."""
        m = _SYSEX_START.match(line)
        if m:
            addr, rest = m.groups()
            self._sysex_addr = addr
        elif self._sysex_addr and line[:1].isspace() and not _OTHER_EV.match(line):
            addr, rest = self._sysex_addr, line
        else:
            if _OTHER_EV.match(line):
                self._sysex_addr = None
            return False
        rest = re.sub(r"^\s*\d+\s+bytes?,?\s*", "", rest)
        tokens = [t for t in rest.split() if _HEX_BYTE.match(t)]
        if not tokens:
            return True
        buf = self._sysex.get(addr)
        for t in tokens:
            b = int(t, 16)
            if b == 0xF0:
                buf = bytearray([0xF0])
                self._sysex[addr] = buf
            elif buf is not None:
                buf.append(b)
                if len(buf) > 65536:
                    self._sysex.pop(addr, None)
                    buf = None
                    continue
                if b == 0xF7:
                    self._sysex.pop(addr, None)
                    self._sysex_addr = None
                    self.sysex.emit(addr, bytes(buf))
                    buf = None
        return True

    def read(self):
        while self.proc.canReadLine():
            line = bytes(self.proc.readLine()).decode(errors="replace")
            if self.feed_sysex(line):
                continue
            ev = engine.parse_line(line)
            if not ev:
                continue
            if ev[1] != "port":
                self.event.emit(*ev)
            elif {a for a, _, _ in engine.sources()} != set(self.names):
                self.proc.kill()  # finished -> start() picks up the new port set
                return

    def close(self):
        self.proc.finished.disconnect()
        self.proc.kill()
        self.proc.waitForFinished(500)


# ---------------------------------------------------------------- parameter panel
class KeyEdit(QLineEdit):
    """Key combo field. Press ⏺ then the keys: Linux scancode = evdev code + 8, so any key works."""

    def __init__(self, placeholder):
        super().__init__()
        self._placeholder = placeholder
        self.setPlaceholderText(placeholder)
        self.rec, self.down = False, []
        self.act = self.addAction(QIcon(), QLineEdit.TrailingPosition)
        self.act.setText("⏺")
        self.act.setToolTip("Record a key combination")
        self.act.triggered.connect(self.record)
        self.textChanged.connect(self.check)

    def record(self):
        self.rec, self.down = True, []
        self.setFocus()
        self.setPlaceholderText("Press the keys…")
        self.clear()

    def check(self, text):
        try:
            ok = not text or engine.parse_keys(text)
        except ValueError:
            ok = False
        self.setProperty("bad", not ok)
        known = sorted(set(engine.KEYS) | set(mouse_names()))
        self.setToolTip("" if ok else "Unknown key or mouse name. Known: " + ", ".join(known))
        self.style().polish(self)

    def event(self, e):
        if self.rec and e.type() == e.Type.ShortcutOverride:  # ctrl+s / ctrl+q must be recorded, not run
            e.accept()
            return True
        if self.rec and e.type() in (e.Type.KeyPress, e.Type.KeyRelease):
            name = CODE2NAME.get(e.nativeScanCode() - 8)
            if e.type() == e.Type.KeyPress and not e.isAutoRepeat() and name and name not in self.down:
                self.down.append(name)
                self.setText("+".join(self.down))
            elif e.type() == e.Type.KeyRelease and not e.isAutoRepeat():
                self.rec = False
                self.setPlaceholderText(self._placeholder)
            return True
        return super().event(e)

    def focusOutEvent(self, e):
        self.rec = False
        self.setPlaceholderText(self._placeholder)
        super().focusOutEvent(e)


class MacroStepRow(QFrame):
    changed = Signal()
    move_up = Signal(object)
    move_down = Signal(object)
    remove = Signal(object)

    def __init__(self, step=None):
        super().__init__()
        self.setObjectName("step")
        self.loaded = copy.deepcopy(step) if isinstance(step, dict) else {}
        self.loading = False

        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.kind = QComboBox()
        _style_combo(self.kind)
        for key, label in STEP_TYPES:
            self.kind.addItem(label, key)
        self.up_btn, self.dn_btn, self.rm_btn = QPushButton("↑"), QPushButton("↓"), QPushButton("×")
        for b, tip, sig in ((self.up_btn, "Move step up", self.move_up),
                            (self.dn_btn, "Move step down", self.move_down),
                            (self.rm_btn, "Remove step", self.remove)):
            b.setObjectName("mini")
            b.setToolTip(tip)
            b.setFixedWidth(26)
            b.clicked.connect(lambda _=False, s=sig: s.emit(self))
        top.addWidget(self.kind, 1), top.addWidget(self.up_btn), top.addWidget(self.dn_btn), top.addWidget(self.rm_btn)
        v.addLayout(top)

        self.stack = QStackedWidget()
        # 0: key
        self.key_edit = KeyEdit("e.g. ctrl+c")
        self.stack.addWidget(self.key_edit)
        # 1: cmd
        self.cmd_edit = QLineEdit()
        self.cmd_edit.setPlaceholderText("notify-send copied")
        self.stack.addWidget(self.cmd_edit)
        # 2: midi
        midi_w = QWidget()
        mg = QGridLayout(midi_w)
        mg.setContentsMargins(0, 0, 0, 0)
        mg.setSpacing(4)
        self.to_type = QComboBox()
        _style_combo(self.to_type)
        self.to_type.addItem("CC", "cc")
        self.to_type.addItem("Note", "note")
        self.to_type.addItem("PC", "pc")
        self.to_ch, self.to_num, self.midi_val = QSpinBox(), QSpinBox(), QSpinBox()
        self.to_ch.setRange(1, 16), self.to_ch.setPrefix("ch ")
        self.to_num.setRange(0, 127), self.to_num.setPrefix("#")
        self.midi_val.setRange(0, 127), self.midi_val.setPrefix("v "), self.midi_val.setValue(127)
        mg.addWidget(self.to_type, 0, 0), mg.addWidget(self.to_ch, 0, 1)
        mg.addWidget(self.to_num, 1, 0), mg.addWidget(self.midi_val, 1, 1)
        self.stack.addWidget(midi_w)
        # 3: osc
        osc_w = QWidget()
        og = QGridLayout(osc_w)
        og.setContentsMargins(0, 0, 0, 0)
        og.setSpacing(4)
        self.osc_host = QLineEdit("127.0.0.1")
        self.osc_host.setPlaceholderText("127.0.0.1")
        self.osc_port = QSpinBox()
        self.osc_port.setRange(1, 65535), self.osc_port.setValue(8000)
        self.osc_path = QLineEdit("/miditwig/1")
        self.osc_path.setPlaceholderText("/track/1/mute")
        self.osc_val = QSpinBox()
        self.osc_val.setRange(0, 127), self.osc_val.setPrefix("v "), self.osc_val.setValue(127)
        og.addWidget(self.osc_host, 0, 0), og.addWidget(self.osc_port, 0, 1)
        og.addWidget(self.osc_path, 1, 0), og.addWidget(self.osc_val, 1, 1)
        self.stack.addWidget(osc_w)
        # 4: wait
        self.wait_ms = QSpinBox()
        self.wait_ms.setRange(0, 5000), self.wait_ms.setSuffix(" ms"), self.wait_ms.setValue(100)
        self.stack.addWidget(self.wait_ms)
        v.addWidget(self.stack)

        self.kind.currentIndexChanged.connect(self.stack.setCurrentIndex)
        self.kind.currentIndexChanged.connect(self._emit)
        self.to_type.currentIndexChanged.connect(self._emit)
        for w in (self.to_ch, self.to_num, self.midi_val, self.osc_port, self.osc_val, self.wait_ms):
            w.valueChanged.connect(self._emit)
        for w in (self.key_edit, self.cmd_edit, self.osc_host, self.osc_path):
            w.textChanged.connect(self._emit)
        self.osc_host.textChanged.connect(self._check_osc)
        self.osc_path.textChanged.connect(self._check_osc)
        self.from_dict(self.loaded)

    def _check_osc(self):
        host_ok = _is_ip(self.osc_host.text())
        self.osc_host.setProperty("bad", not host_ok)
        self.osc_host.setToolTip("" if host_ok else "Enter an IP address (no hostnames).")
        self.osc_host.style().polish(self.osc_host)
        path_ok = self.osc_path.text().strip().startswith("/")
        self.osc_path.setProperty("bad", not path_ok)
        self.osc_path.setToolTip("" if path_ok else "OSC path must start with '/'.")
        self.osc_path.style().polish(self.osc_path)

    def from_dict(self, step):
        self.loading = True
        try:
            d = step if isinstance(step, dict) else {}
            if "wait" in d and "action" not in d:
                idx = 4
                self.wait_ms.setValue(_int_val(d.get("wait"), 100, 0, 5000))
            else:
                act = d.get("action", "key")
                idx = next((i for i, (k, _) in enumerate(STEP_TYPES) if k == act), 0)
                if act == "key":
                    self.key_edit.setText(str(d.get("keys", "")))
                elif act == "cmd":
                    self.cmd_edit.setText(str(d.get("cmd", "")))
                elif act == "midi":
                    t = d.get("to_type", "cc")
                    self.to_type.setCurrentIndex(["cc", "note", "pc"].index(t) if t in ("cc", "note", "pc") else 0)
                    self.to_ch.setValue(_int_val(d.get("to_ch"), 0, 0, 15) + 1)
                    self.to_num.setValue(_int_val(d.get("to_num"), 0, 0, 127))
                    self.midi_val.setValue(_int_val(d.get("value"), 127, 0, 127))
                elif act == "osc":
                    self.osc_host.setText(str(d.get("host", "127.0.0.1")))
                    self.osc_port.setValue(_int_val(d.get("port"), 8000, 1, 65535))
                    self.osc_path.setText(str(d.get("path", "/miditwig/1")))
                    self.osc_val.setValue(_int_val(d.get("value"), 127, 0, 127))
            self.kind.setCurrentIndex(idx)
            self.stack.setCurrentIndex(idx)
            self._check_osc()
        finally:
            self.loading = False

    def to_dict(self):
        kind = self.kind.currentData()
        was_wait = "wait" in self.loaded and "action" not in self.loaded
        same = (kind == "wait" and was_wait) or (kind != "wait" and self.loaded.get("action") == kind)
        d = copy.deepcopy(self.loaded) if same else {}
        if kind == "wait":
            return {**d, "wait": self.wait_ms.value()}
        d["action"] = kind
        if kind == "key":
            d["keys"] = self.key_edit.text().strip()
        elif kind == "cmd":
            d["cmd"] = self.cmd_edit.text().strip()
        elif kind == "midi":
            d.update(to_type=self.to_type.currentData(), to_ch=self.to_ch.value() - 1,
                     to_num=self.to_num.value(), value=self.midi_val.value())
        elif kind == "osc":
            d.update(host=self.osc_host.text().strip(), port=self.osc_port.value(),
                     path=self.osc_path.text().strip(), value=self.osc_val.value())
        return d

    def _emit(self, *_):
        if not self.loading:
            self.changed.emit()


class MacroListEditor(QWidget):
    changed = Signal()

    def __init__(self, title):
        super().__init__()
        self.rows, self.loading = [], False
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 4, 0, 4)
        v.setSpacing(4)
        head = QHBoxLayout()
        lbl = QLabel(title)
        lbl.setStyleSheet("font-weight: 600;")
        self.count = QLabel(f"0 / {MAX_MACRO_STEPS}")
        self.count.setObjectName("muted")
        self.add_btn = QPushButton("+ Add")
        self.add_btn.setObjectName("mini")
        self.add_btn.clicked.connect(lambda: self.add_row({"action": "key", "keys": ""}, emit=True))
        head.addWidget(lbl), head.addStretch(), head.addWidget(self.count), head.addWidget(self.add_btn)
        v.addLayout(head)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(4)
        v.addLayout(self.body)

    def _sync(self):
        n = len(self.rows)
        self.count.setText(f"{n} / {MAX_MACRO_STEPS}")
        self.add_btn.setEnabled(n < MAX_MACRO_STEPS)
        for i, r in enumerate(self.rows):
            r.up_btn.setEnabled(i > 0)
            r.dn_btn.setEnabled(i < n - 1)

    def add_row(self, step=None, emit=False):
        if len(self.rows) >= MAX_MACRO_STEPS:
            return
        row = MacroStepRow(step)
        row.changed.connect(self._emit)
        row.move_up.connect(lambda r: self._move(r, -1))
        row.move_down.connect(lambda r: self._move(r, 1))
        row.remove.connect(self._remove)
        self.rows.append(row)
        self.body.addWidget(row)
        self._sync()
        if emit:
            self._emit()

    def _move(self, row, delta):
        i = self.rows.index(row)
        j = i + delta
        if not (0 <= j < len(self.rows)):
            return
        self.rows[i], self.rows[j] = self.rows[j], self.rows[i]
        self.body.removeWidget(row)
        self.body.insertWidget(j, row)
        self._sync()
        self._emit()

    def _remove(self, row):
        self.rows.remove(row)
        self.body.removeWidget(row)
        row.deleteLater()
        self._sync()
        self._emit()

    def set_steps(self, steps):
        self.loading = True
        try:
            for r in self.rows:
                self.body.removeWidget(r)
                r.deleteLater()
            self.rows = []
            for s in (steps if isinstance(steps, list) else [])[:MAX_MACRO_STEPS]:
                if isinstance(s, dict):
                    self.add_row(s, emit=False)
            self._sync()
        finally:
            self.loading = False

    def steps(self):
        return [r.to_dict() for r in self.rows]

    def _emit(self):
        if not self.loading:
            self.changed.emit()


class LayerButton(QPushButton):
    renamed = Signal(int)

    def __init__(self, index):
        super().__init__()
        self.index = index
        self.setObjectName("layer")
        self.setCheckable(True)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.renamed.emit(self.index)
            e.accept()
            return
        super().mouseDoubleClickEvent(e)


class Inspector(QFrame):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        self.setFixedWidth(370)
        self.key, self.device, self.layer, self.loading = None, "", 0, False
        self.loaded, self.loaded_scope, self.loaded_layer = {}, None, 0
        self.ctl_led, self.led_colors = None, {}  # the selected control's LED and colour names, from its profile

        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 16)
        self.title = QLabel("Select a control")
        self.title.setObjectName("h1")
        self.sub = QLabel("Click a control or move it on the device")
        self.sub.setObjectName("muted")
        self.sub.setWordWrap(True)
        self.meter = QProgressBar()
        self.meter.setRange(0, 127)
        self.meter.setTextVisible(False)
        self.meter.setFixedHeight(6)
        v.addWidget(self.title), v.addWidget(self.sub), v.addWidget(self.meter), v.addSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)  # the panel only ever grows downwards
        inner = QWidget()
        body = QVBoxLayout(inner)
        body.setContentsMargins(0, 0, 4, 0)
        body.setSpacing(6)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.scope = QComboBox()
        self.scope.addItems(["This device only", "Any device"])
        self.action = QComboBox()
        for _, label in ACTIONS:
            self.action.addItem(label)
        self.shape = QComboBox()
        self.shape.addItems(["Auto", "Knob", "Fader", "Button", "Pad"])
        form.addRow("Applies to", self.scope)
        form.addRow("Assign type", self.action)
        form.addRow("Shown as", self.shape)
        self.form = form
        body.addLayout(form)

        mnames = ", ".join(mouse_names())
        self.pages = QStackedWidget()
        # 0: none
        self.pages.addWidget(self.page([], "Pick an assign type to map this control."))
        # 1: key
        self.keys = KeyEdit("e.g. ctrl+shift+m")
        self.pages.addWidget(self.page([("Keys", self.keys)],
                                       "Held while the button or pad is held. F13–F24 make clash-free shortcuts for "
                                       f"OBS, DAWs and KDE. Mouse: {mnames}."))
        # 2: knob
        self.up, self.down = KeyEdit("e.g. volumeup"), KeyEdit("e.g. volumedown")
        self.relative = QCheckBox("Endless encoder (relative)")
        self.pages.addWidget(self.page([("Turn up", self.up), ("Turn down", self.down), ("", self.relative)],
                                       "One key tap per step. Swap the keys if an encoder turns the wrong way. "
                                       f"Mouse: {mnames}."))
        # 3: cmd
        self.cmd = QLineEdit()
        self.cmd.setPlaceholderText("playerctl play-pause")
        self.preset = QComboBox()
        for label, _ in PRESETS:
            self.preset.addItem(label)
        self.preset.activated.connect(self.use_preset)
        self.pages.addWidget(self.page([("Command", self.cmd), ("", self.preset)],
                                       "{value} = 0–127, {pct} = 0–100. With either, it runs on every move "
                                       "(newest value wins); without, once per press."))
        # 4: midi
        self.to_type, self.to_ch, self.to_num = QComboBox(), QSpinBox(), QSpinBox()
        self.to_type.addItems(["Control Change", "Note", "Program Change"])
        self.to_ch.setRange(1, 16)
        self.to_num.setRange(0, 127)
        self.behavior = QComboBox()
        self.behavior.addItems(["Momentary", "Toggle"])
        self.pages.addWidget(self.page([("Message", self.to_type), ("Channel", self.to_ch), ("CC / note #", self.to_num),
                                        ("Button behavior", self.behavior)],
                                       "Sent on the ALSA port “Miditwig Out”. Connect it in your DAW, OBS or any MIDI app."))
        # 5: layer
        self.layer_to = QComboBox()
        for i in range(8):
            self.layer_to.addItem(f"Layer {i}", i)
        self.layer_to.addItem("Next layer", "next")
        self.layer_to.addItem("Previous layer", "prev")
        self.layer_mode = QComboBox()
        self.layer_mode.addItems(["Hold", "Latch"])
        self.pages.addWidget(self.page([("Target layer", self.layer_to), ("Behavior", self.layer_mode)],
                                       "Hold returns to the previous layer when released. Latch switches until changed again."))
        # 6: macro
        macro_w = QWidget()
        mv = QVBoxLayout(macro_w)
        mv.setContentsMargins(0, 6, 0, 0)
        mv.setSpacing(6)
        self.macro_press = MacroListEditor("On press")
        self.macro_release = MacroListEditor("On release")
        self.macro_long = MacroListEditor("On long press")
        lp_row = QFormLayout()
        lp_row.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.long_ms = QSpinBox()
        self.long_ms.setRange(100, 5000), self.long_ms.setValue(500), self.long_ms.setSuffix(" ms")
        lp_row.addRow("Long press after", self.long_ms)
        mh = QLabel("Up to 32 steps per list, waits up to 5000 ms. Key steps tap once (nothing stays held during a wait).")
        mh.setObjectName("muted")
        mh.setWordWrap(True)
        mv.addWidget(self.macro_press), mv.addWidget(self.macro_release), mv.addWidget(self.macro_long)
        mv.addLayout(lp_row), mv.addWidget(mh)
        self.pages.addWidget(macro_w)
        # 7: osc
        self.osc_host = QLineEdit("127.0.0.1")
        self.osc_host.setPlaceholderText("127.0.0.1")
        self.osc_port = QSpinBox()
        self.osc_port.setRange(1, 65535), self.osc_port.setValue(8000)
        self.osc_path = QLineEdit("/miditwig/1")
        self.osc_path.setPlaceholderText("/track/1/volume")
        self.osc_behavior = QComboBox()
        self.osc_behavior.addItems(["Momentary", "Toggle"])
        self.osc_preset = QComboBox()
        for label, _ in OSC_PRESETS:
            self.osc_preset.addItem(label)
        self.osc_preset.activated.connect(self.use_osc_preset)
        self.pages.addWidget(self.page([("Host", self.osc_host), ("Port", self.osc_port), ("Path", self.osc_path),
                                        ("", self.osc_preset), ("Button behavior", self.osc_behavior)],
                                       "Sends one float over UDP. IP address only (no DNS). Path must start with /."))
        body.addWidget(self.pages)

        # shared Range row (cmd, midi, osc)
        self.range_box = QWidget()
        rf = QFormLayout(self.range_box)
        rf.setContentsMargins(0, 8, 0, 0)
        rf.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setObjectName("muted")
        rf.addRow(sep)
        self.lo, self.hi = QSpinBox(), QSpinBox()
        self.lo.setRange(0, 127), self.hi.setRange(0, 127), self.hi.setValue(127)
        self.curve = QComboBox()
        for c in CURVES:
            self.curve.addItem(c.capitalize(), c)
        self.pickup = QCheckBox("Pickup (soft takeover)")
        rh = QLabel("Min above Max inverts.")
        rh.setObjectName("muted")
        rh.setWordWrap(True)
        rf.addRow("Min value", self.lo)
        rf.addRow("Max value", self.hi)
        rf.addRow("Curve", self.curve)
        rf.addRow("", self.pickup)
        rf.addRow(rh)
        body.addWidget(self.range_box)

        # shared LED row (device-scoped mappings)
        self.led_box = QWidget()
        lf = QFormLayout(self.led_box)
        lf.setContentsMargins(0, 8, 0, 0)
        lf.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        lsep = QFrame()
        lsep.setFrameShape(QFrame.HLine)
        lf.addRow(lsep)
        self.led_mode = QComboBox()
        self.led_mode.addItems(["Off", "On"])
        self.led_on, self.led_off = QSpinBox(), QSpinBox()
        self.led_on.setRange(0, 127), self.led_on.setValue(127)
        self.led_off.setRange(0, 127), self.led_off.setValue(0)
        self.led_on_color, self.led_off_color = QComboBox(), QComboBox()  # instead of numbers on RGB pads
        self.led_hint = QLabel()
        self.led_hint.setObjectName("muted")
        self.led_hint.setWordWrap(True)
        self.led_form = lf
        lf.addRow("LED feedback", self.led_mode)
        lf.addRow("LED on value", self.led_on)
        lf.addRow("LED off value", self.led_off)
        lf.addRow("LED on colour", self.led_on_color)
        lf.addRow("LED off colour", self.led_off_color)
        lf.addRow(self.led_hint)
        body.addWidget(self.led_box)
        body.addStretch()

        scroll.setWidget(inner)
        v.addWidget(scroll, 1)
        self.clear_btn = QPushButton("Clear assignment")
        self.clear_btn.clicked.connect(lambda: self.action.setCurrentIndex(0))
        v.addWidget(self.clear_btn)

        self.action.currentIndexChanged.connect(self._led_default)  # before _on_combo, which saves
        for w in (self.scope, self.action, self.to_type, self.behavior, self.layer_to, self.layer_mode,
                  self.osc_behavior, self.curve, self.led_mode):
            w.currentIndexChanged.connect(self._on_combo)
        for w in (self.to_ch, self.to_num, self.lo, self.hi, self.long_ms, self.osc_port, self.led_on, self.led_off):
            w.valueChanged.connect(self.emit)
        for w in (self.led_on_color, self.led_off_color):
            w.currentIndexChanged.connect(self.emit)
        for w in (self.keys, self.up, self.down, self.cmd, self.osc_host, self.osc_path):
            w.textChanged.connect(self.emit)  # saved as you type (debounced), so clicking away never loses it
        self.osc_host.textChanged.connect(self._check_osc)
        self.osc_path.textChanged.connect(self._check_osc)
        self.relative.toggled.connect(self.emit)
        self.pickup.toggled.connect(self.emit)
        self.shape.currentIndexChanged.connect(self.emit)
        for ml in (self.macro_press, self.macro_release, self.macro_long):
            ml.changed.connect(self.emit)
        self.sync_rows()
        self.setEnabled(False)

    def _on_combo(self, *_):
        self.sync_rows()
        self.emit()

    def _led_default(self, idx):
        """A new mapping on a control whose profile says it has an LED starts with LED feedback on."""
        if idx and not self.loading and not self.loaded and self.ctl_led and self.scope.currentIndex() == 0:
            self.led_mode.blockSignals(True)
            self.led_mode.setCurrentIndex(1)
            self.led_mode.blockSignals(False)
            self._set_led_values(self.ctl_led["on"], self.ctl_led["off"])

    def _led_values(self):
        if self.led_colors:
            return self.led_on_color.currentData(), self.led_off_color.currentData()
        return self.led_on.value(), self.led_off.value()

    def _set_led_values(self, on_v, off_v):
        for w, v in ((self.led_on, on_v), (self.led_off, off_v)):
            w.blockSignals(True)
            w.setValue(v)
            w.blockSignals(False)
        for cb, v in ((self.led_on_color, on_v), (self.led_off_color, off_v)):
            cb.blockSignals(True)
            cb.clear()
            for label, val in {"Off": 0, **self.led_colors}.items():
                if cb.findData(val) < 0:
                    cb.addItem(label, val)
            if cb.findData(v) < 0:  # a saved value that isn't a named colour shows as its number and is kept
                cb.addItem(str(v), v)
            cb.setCurrentIndex(cb.findData(v))
            cb.blockSignals(False)

    def _check_osc(self):
        host_ok = _is_ip(self.osc_host.text())
        self.osc_host.setProperty("bad", not host_ok)
        self.osc_host.setToolTip("" if host_ok else "Enter an IP address (no hostnames).")
        self.osc_host.style().polish(self.osc_host)
        path_ok = self.osc_path.text().strip().startswith("/")
        self.osc_path.setProperty("bad", not path_ok)
        self.osc_path.setToolTip("" if path_ok else "OSC path must start with '/'.")
        self.osc_path.style().polish(self.osc_path)

    def set_layer_names(self, names):
        for i in range(8):
            label = names.get(str(i), "Base" if i == 0 else f"Layer {i}")
            self.layer_to.setItemText(i, f"{i} · {label}")

    def sync_rows(self):
        idx = self.action.currentIndex()
        action = ACTIONS[idx][0]
        self.pages.setCurrentIndex(idx)
        self.range_box.setVisible(action in ("cmd", "midi", "osc"))
        is_dev = self.scope.currentIndex() == 0
        self.led_box.setVisible(bool(action))
        self.led_mode.setEnabled(is_dev)
        led_active = is_dev and self.led_mode.currentIndex() == 1
        for w in (self.led_on, self.led_off, self.led_on_color, self.led_off_color):
            w.setEnabled(led_active)
            self.led_form.setRowVisible(w, (w in (self.led_on_color, self.led_off_color)) == bool(self.led_colors))
        self.led_hint.setText(
            "LED feedback requires “Applies to: This device only”." if not is_dev else
            "This control has an LED" if self.ctl_led else
            "Sent only to this device on the private feedback port. On/off are MIDI velocity or CC values."
        )

    def page(self, rows, hint):
        w = QWidget()
        f = QFormLayout(w)
        f.setContentsMargins(0, 8, 0, 0)
        f.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for label, field in rows:
            f.addRow(label, field)
        h = QLabel(hint)
        h.setObjectName("muted")
        h.setWordWrap(True)
        f.addRow(h)
        return w

    def use_preset(self, i):
        if PRESETS[i][1]:
            self.cmd.setText(PRESETS[i][1])
            self.emit()
        self.preset.setCurrentIndex(0)

    def use_osc_preset(self, i):
        if OSC_PRESETS[i][1]:
            self.osc_host.setText("127.0.0.1")
            self.osc_port.setValue(7000)
            self.osc_path.setText(OSC_PRESETS[i][1])
            self.emit()
        self.osc_preset.setCurrentIndex(0)

    def show_control(self, key, name, device, m, value, shape=None, layer=0, ctl_led=None, led_colors=None):
        """shape: the generic device's drawing choice ('' = auto), None when a profile draws the device.
        ctl_led, led_colors: the control's LED and the colour names from its profile."""
        self.loading, self.key, self.device, self.layer = True, key, device, layer
        self.ctl_led = ctl_led
        # colour menus only where the LED's own value is a colour (not on single-colour buttons of an RGB device)
        self.led_colors = dict(led_colors) if ctl_led and ctl_led["on"] in (led_colors or {}).values() else {}
        self.loaded = copy.deepcopy(m) if isinstance(m, dict) else {}
        self.loaded_scope = None if not m else m.get("device", "")  # the one entry this panel may replace
        self.loaded_layer = layer if not m else _int_val(m.get("layer"), 0, 0, 7)
        try:
            self.setEnabled(True)
            self.title.setText(name)
            self.sub.setText(f"{describe_key(key)} · {device}")
            self.meter.setValue(value)
            m = m or {}
            self.form.setRowVisible(self.shape, shape is not None)
            self.shape.setCurrentIndex(["", "knob", "fader", "button", "pad"].index(shape) if shape else 0)
            self.scope.setCurrentIndex(1 if m and not m.get("device") else 0)
            self.action.setCurrentIndex(next((i for i, (a, _) in enumerate(ACTIONS) if a == m.get("action", "")), 0))
            self.keys.setText(str(m.get("keys", ""))), self.up.setText(str(m.get("up", "")))
            self.down.setText(str(m.get("down", ""))), self.cmd.setText(str(m.get("cmd", "")))
            self.relative.setChecked(bool(m.get("relative")))
            to = m.get("to_type", "cc")
            self.to_type.setCurrentIndex(["cc", "note", "pc"].index(to) if to in ("cc", "note", "pc") else 0)
            self.to_ch.setValue(_int_val(m.get("to_ch"), key[1], 0, 15) + 1)
            self.to_num.setValue(_int_val(m.get("to_num"), key[2], 0, 127))
            self.behavior.setCurrentIndex(1 if m.get("toggle") else 0)
            lt = m.get("layer_to", 0)
            li = self.layer_to.findData(lt)
            self.layer_to.setCurrentIndex(li if li >= 0 else 0)
            self.layer_mode.setCurrentIndex(1 if m.get("toggle") else 0)
            self.macro_press.set_steps(m.get("press", []))
            self.macro_release.set_steps(m.get("release", []))
            self.macro_long.set_steps(m.get("long", []))
            self.long_ms.setValue(_int_val(m.get("long_ms"), 500, 100, 5000))
            self.osc_host.setText(str(m.get("host", "127.0.0.1")))
            self.osc_port.setValue(_int_val(m.get("port"), 8000, 1, 65535))
            self.osc_path.setText(str(m.get("path", "/miditwig/1")))
            self.osc_behavior.setCurrentIndex(1 if m.get("toggle") else 0)
            self._check_osc()
            # Range
            self.lo.setValue(_int_val(m.get("min"), 0, 0, 127))
            self.hi.setValue(_int_val(m.get("max"), 127, 0, 127))
            c = m.get("curve", "linear")
            ci = self.curve.findData(c)
            self.curve.setCurrentIndex(ci if ci >= 0 else 0)
            self.pickup.setChecked(bool(m.get("pickup")))
            # LED ({} is falsy in Python, so check type explicitly)
            led = m.get("led")
            has_led = (led is True) or isinstance(led, dict)
            self.led_mode.setCurrentIndex(1 if has_led else 0)
            if isinstance(led, dict):
                self._set_led_values(_int_val(led.get("on"), 127, 0, 127), _int_val(led.get("off"), 0, 0, 127))
            elif self.ctl_led and not has_led:
                self._set_led_values(self.ctl_led["on"], self.ctl_led["off"])
            else:
                self._set_led_values(127, 0)
            self.sync_rows()
        except (TypeError, ValueError):
            pass  # a hand-edited value the panel can't show: leave the field at its default
        finally:
            self.loading = False

    def mapping(self):
        """The mapping this panel describes, or None for 'No assign'."""
        if not self.key:
            return None
        action = ACTIONS[self.action.currentIndex()][0]
        if not action:
            return None
        kind, ch, num = self.key
        # F1: start from a copy of the loaded mapping so unshown/unknown fields survive an edit.
        m = copy.deepcopy(self.loaded) if isinstance(self.loaded, dict) else {}
        prev_action = m.get("action")
        if prev_action is not None and prev_action != action:
            for k in ACTION_PAYLOAD_KEYS:
                m.pop(k, None)
        m["device"] = self.device if self.scope.currentIndex() == 0 else ""
        if self.layer > 0 or "layer" in self.loaded:
            m["layer"] = self.layer
        m["type"], m["ch"], m["num"], m["action"] = kind, ch, num, action
        if action == "key":
            m["keys"] = self.keys.text().strip()
        elif action == "knob":
            m.update(up=self.up.text().strip(), down=self.down.text().strip(), relative=self.relative.isChecked())
        elif action == "cmd":
            m["cmd"] = self.cmd.text().strip()
            self._write_range(m, always_minmax=False)
        elif action == "midi":
            m.update(to_type=["cc", "note", "pc"][self.to_type.currentIndex()], to_ch=self.to_ch.value() - 1,
                     to_num=self.to_num.value(), toggle=self.behavior.currentIndex() == 1)
            self._write_range(m, always_minmax=True)
        elif action == "layer":
            m["layer_to"] = self.layer_to.currentData()
            m["toggle"] = self.layer_mode.currentIndex() == 1
        elif action == "macro":
            m["press"] = self.macro_press.steps()
            rel, lng = self.macro_release.steps(), self.macro_long.steps()
            if rel or "release" in self.loaded:
                m["release"] = rel
            if lng or "long" in self.loaded:
                m["long"] = lng
            if lng or "long_ms" in self.loaded:
                m["long_ms"] = self.long_ms.value()
        elif action == "osc":
            m.update(host=self.osc_host.text().strip(), port=self.osc_port.value(), path=self.osc_path.text().strip())
            if self.osc_behavior.currentIndex() == 1 or "toggle" in self.loaded:
                m["toggle"] = self.osc_behavior.currentIndex() == 1
            self._write_range(m, always_minmax=False)
        # LED row (only editable when device-scoped)
        if self.scope.currentIndex() == 0:
            if self.led_mode.currentIndex() == 1:
                on_v, off_v = self._led_values()
                prev_led = self.loaded.get("led")
                if isinstance(prev_led, dict):
                    led = copy.deepcopy(prev_led)
                    if on_v != 127 or "on" in prev_led:
                        led["on"] = on_v
                    if off_v != 0 or "off" in prev_led:
                        led["off"] = off_v
                    m["led"] = led
                elif self.ctl_led and prev_led is None:  # newly on: the profile's address, written only where it differs
                    m["led"] = {k: self.ctl_led[k] for k, v in zip(("type", "ch", "num"), self.key) if self.ctl_led[k] != v}
                    m["led"].update({k: v for k, v, d in (("on", on_v, 127), ("off", off_v, 0)) if v != d})
                elif prev_led is True and on_v == 127 and off_v == 0:
                    m["led"] = True
                elif on_v == 127 and off_v == 0:
                    m["led"] = {}
                else:
                    m["led"] = {"on": on_v, "off": off_v}
            else:
                m.pop("led", None)
        else:  # the engine skips an "any device" mapping that has an LED
            m.pop("led", None)
        return m

    def _write_range(self, m, always_minmax):
        lo, hi = self.lo.value(), self.hi.value()
        curve, pickup = self.curve.currentData(), self.pickup.isChecked()
        if always_minmax or lo != 0 or "min" in self.loaded:
            m["min"] = lo
        if always_minmax or hi != 127 or "max" in self.loaded:
            m["max"] = hi
        if curve != "linear" or "curve" in self.loaded:
            m["curve"] = curve
        if pickup or "pickup" in self.loaded:
            m["pickup"] = pickup

    def emit(self, *_):
        if not self.loading and self.key:
            self.changed.emit()


# ---------------------------------------------------------------- main window
def card_info():
    """{seq client id: (card, description, usb id)} for kernel MIDI clients."""
    info = {}
    try:
        out = subprocess.run(["aconnect", "-l"], capture_output=True, text=True, timeout=5).stdout
        with open("/proc/asound/cards") as f:
            cards = f.read()
    except (OSError, subprocess.TimeoutExpired):
        return info
    for client, card in re.findall(r"client (\d+): '.*?' \[type=kernel,card=(\d+)\]", out):
        desc = re.search(rf"^\s*{card} \[.*\]: (.*)\n\s*(.*)$", cards, re.M)
        try:
            with open(f"/proc/asound/card{card}/usbid") as f:
                usb = f.read().strip()
        except OSError:
            usb = "—"
        info[client] = (card, desc.group(2).strip() if desc else "", usb)
    return info


class Main(QMainWindow):
    update_found = Signal(object)  # (release or None, manual) from the update thread

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Miditwig")
        self.setWindowIcon(QIcon.fromTheme(APP_ID, QIcon(ICON)))
        self.resize(1280, 780)
        self.settings = QSettings("Miditwig", "Miditwig")
        self.cfg = self.read_config(engine.CONFIG)
        self.initial = copy.deepcopy(self.cfg)
        self.save_failed = False
        self.device, self.layer = "", 0
        self._loading_thru, self._nano2_busy = False, False
        self._closing = False
        self.update_found.connect(self._on_update_found)
        self._thru_dev_boxes = {}
        self.save_timer = QTimer(self, singleShot=True, interval=350, timeout=self.save)

        self.listener = Listener()
        self.surface, self.inspector = Surface(), Inspector()
        self.listener.event.connect(self.on_event)
        self.listener.ports.connect(self.refresh_devices)
        self.surface.picked.connect(self.pick)
        self.surface.grew.connect(self.keep_layout)
        self.inspector.changed.connect(self.on_edit)

        root = QWidget()
        col = QVBoxLayout(root)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(self.header())
        self.stack = QStackedWidget()
        for page in (self.devices_page(), self.editor_page(), self.monitor_page(), self.setup_page()):
            self.stack.addWidget(page)
        col.addWidget(self.stack, 1)
        self.setCentralWidget(root)
        self.menus()
        self.status = QLabel()
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().addWidget(self.status, 1)
        self.held, self.saved = QLabel(""), QLabel("")
        self.held.setObjectName("muted")
        self.statusBar().addPermanentWidget(self.held)
        self.statusBar().addPermanentWidget(self.saved)
        self.refresh_layer_bar()
        self.go(1)
        for cb in self.findChildren(QComboBox):  # plain list delegate, so the popup takes the style sheet
            _style_combo(cb)
        self.apply_theme()
        QApplication.styleHints().colorSchemeChanged.connect(lambda *_: self.apply_theme())

        QTimer(self, interval=2000, timeout=self.refresh_engine).start()
        self.refresh_engine()
        self.listener.start()
        QTimer.singleShot(5000, self, self.check_for_updates)

    # ---- config
    def read_config(self, path, startup=True):
        """The config, or None (import) when the file is unusable. A broken config is kept aside, never overwritten."""
        try:
            return backup.config(backup.read(path))
        except FileNotFoundError:
            return {"mappings": [], "layouts": {}} if startup else None
        except backup.ERRORS as e:
            if not startup:
                QMessageBox.warning(self, "Miditwig", f"Not a Miditwig mapping:\n{path}\n\n{e}")
                return None
            bad = path + ".bad"
            i = 0
            while os.path.lexists(bad):
                i += 1
                bad = f"{path}.bad.{i}"
            try:
                os.replace(path, bad)
            except OSError as move:
                QMessageBox.critical(None, "Miditwig", f"Cannot read or preserve {path}: {move}")
                raise SystemExit(1)
            QMessageBox.warning(None, "Miditwig", f"{path} could not be read ({e}).\nSaved as {bad}.")
            return {"mappings": [], "layouts": {}}

    @staticmethod
    def mkey(m):
        """(type, ch, num) of a mapping, None for entries the editor can't place (kept and written back as is)."""
        try:
            return (m["type"], m["ch"], m["num"]) if isinstance(m, dict) else None
        except KeyError:
            return None

    @staticmethod
    def mlayer(m):
        """Layer 0-7 of a mapping; missing or invalid defaults to 0."""
        if not isinstance(m, dict):
            return 0
        v = m.get("layer", 0)
        return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 7 else 0

    def find(self, key, device=None, layer=None):
        device = self.device if device is None else device
        layer = self.layer if layer is None else layer
        ms = [m for m in self.cfg["mappings"] if self.mkey(m) == tuple(key) and self.mlayer(m) == layer]
        return next((m for m in ms if m.get("device", "") == device), None) or \
            next((m for m in ms if not m.get("device")), None)

    def mapped_keys(self, device, layer=None):
        layer = self.layer if layer is None else layer
        return {self.mkey(m) for m in self.cfg["mappings"]
                if self.mkey(m) and self.mlayer(m) == layer and m.get("device", "") in ("", device)}

    def on_edit(self):
        insp = self.inspector
        key, new, layer = insp.key, insp.mapping(), self.layer
        led_turned_on = bool(new) and "led" in new and "led" not in insp.loaded
        # "This device only" adds an override and keeps the shared mapping; "Any device" replaces the shared
        # one and drops this device's override (it would shadow it); clearing removes only what was shown.
        # Scoped to the selected layer only.
        if not new:
            slots = {insp.loaded_scope} - {None}
        else:
            slots = {"", self.device} if new["device"] == "" else {new["device"]}
        self.cfg["mappings"] = [m for m in self.cfg["mappings"]
                                if not (self.mkey(m) == key and self.mlayer(m) == layer
                                        and m.get("device", "") in slots)]
        if new:
            self.cfg["mappings"].append(new)
        insp.loaded = copy.deepcopy(new) if new else {}
        insp.loaded_scope = new["device"] if new else None
        insp.loaded_layer = layer
        shape = insp.shape.currentIndex()
        if self.surface.layout_ is None and key in self.surface.learned and \
                ["", "knob", "fader", "button", "pad"][shape] != self.surface.kinds.get(key, ""):
            self.surface.set_kind(key, ["", "knob", "fader", "button", "pad"][shape])
        self.surface.mapped = self.mapped_keys(self.device, layer)
        self.surface.update()
        self.saved.setText("Writing…")
        self.save_timer.start()
        if led_turned_on:
            self.maybe_init_led(new["device"])

    def maybe_init_led(self, device):
        """Once per device: offer the mode switch its profile says LED feedback needs (config devices init)."""
        lay = self.surface.layout_
        if not lay or not lay.led_init or device != self.device:
            return
        devs = self.cfg.get("devices")
        entry = devs.get(device) if isinstance(devs, dict) else None
        if isinstance(entry, dict) and entry.get("init"):
            return
        declined = f"led_init_declined/{device}"
        if self.settings.value(declined, False, type=bool):
            return
        if QMessageBox.question(self, "Miditwig", "This controller needs a mode switch for LED feedback. "
                                "Send it now and every time it connects?") != QMessageBox.Yes:
            self.settings.setValue(declined, True)
            return
        if not isinstance(devs, dict):
            devs = self.cfg["devices"] = {}
        if not isinstance(devs.get(device), dict):
            devs[device] = {}
        devs[device]["init"] = list(lay.led_init)
        self.save_timer.start()
        self.send_led_init(device, lay.led_init)  # the engine sends init only when a device connects

    def send_led_init(self, device, frames):
        addrs = [a for a, c in self.listener.names.items() if c == device and engine._hardware(a)]
        if not addrs:
            return
        try:
            out = engine.MidiOut(public=False)
        except OSError as e:
            return QMessageBox.warning(self, "Miditwig", f"Could not send the LED mode switch to {device}:\n{e}")
        try:
            for addr in addrs:
                for text in frames:
                    out.sysex(addr, engine.sysex_bytes(text))
        finally:
            out.close()

    def keep_layout(self):
        """Generic devices remember the controls you touched and how they are drawn."""
        if self.device and self.surface.layout_ is None:
            self.cfg["layouts"][self.device] = [[*k, self.surface.kinds.get(k, "")] for k in self.surface.learned]
            self.save_timer.start()

    def export_profile(self):
        sf = self.surface
        if not sf.controls():
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export device layout as profile",
                                              os.path.join(os.path.expanduser("~"), f"{self.device or 'device'}.json"),
                                              "Miditwig profile (*.json)")
        if not path:
            return
        ctls = [c for c in sf.controls() if c.kind not in ("white", "black")]
        keys = [c for c in sf.controls() if c.kind == "white"]
        out = [{"kind": c.kind, "type": c.key[0], "ch": c.key[1], "num": c.key[2], "name": c.name.split(" · ")[0],
                "x": round(c.rect.x(), 2), "y": round(c.rect.y(), 2), "w": round(c.rect.width(), 2),
                "h": round(c.rect.height(), 2)} for c in ctls]
        if keys:
            notes = [c.key[2] for c in sf.controls() if c.kind in ("white", "black")]
            out.append({"kind": "keys", "ch": keys[0].key[1], "first": min(notes), "count": max(notes) - min(notes) + 1,
                        "x": round(keys[0].rect.x(), 2), "y": round(keys[0].rect.y(), 2),
                        "w": round(keys[-1].rect.right() - keys[0].rect.x(), 2), "h": round(keys[0].rect.height(), 2)})
        w, h = sf.size_units()
        try:
            engine.write_json(path, dict(name=self.device, maker="", match=[self.device],
                                         size=[round(w, 2), round(h, 2)], controls=out))
        except backup.ERRORS as error:
            return QMessageBox.warning(self, "Profile export failed", str(error))
        self.saved.setText(f"✓ Profile saved: {os.path.basename(path)}")

    def before_save(self):
        if self.initial is not None:
            backup.save(self.initial, surface.USER_PROFILES)
            self.initial = None

    def save(self, path=None):
        path = path or engine.CONFIG
        skipped = None
        if path == engine.CONFIG:
            try:
                self.before_save()
            except backup.ERRORS as error:  # a failed backup must not stop the user's edits from being saved
                self.initial, skipped = None, error
        try:
            engine.write_json(path, backup.config(self.cfg))
        except backup.ERRORS as error:
            if path == engine.CONFIG:
                self.save_failed = True
                self.saved.setText("Unsaved changes")
            QMessageBox.warning(self, "Save failed", str(error))
            return False
        if path == engine.CONFIG:
            self.save_failed = False
            self.saved.setText(f"✓ Saved · automatic backup failed: {skipped}" if skipped else
                               "✓ Written to engine" if engine.running() else "✓ Saved · engine off")
        return True

    def remember_changed(self, checked):
        self.cfg["remember_state"] = checked
        self.save_timer.start()

    def reset_state(self):
        try:
            os.makedirs(engine.RUNTIME, mode=0o700, exist_ok=True)
            with open(engine.RESETFILE, "a"):
                pass
        except OSError as error:
            QMessageBox.warning(self, "Reset failed", str(error))

    def backup_now(self):
        path, _ = QFileDialog.getSaveFileName(self, "Back up now", os.path.expanduser("~/miditwig-backup.json"),
                                              "Miditwig backup (*.json)")
        if path:
            try:
                backup.save(self.cfg, surface.USER_PROFILES, path)
            except backup.ERRORS as error:
                QMessageBox.warning(self, "Backup failed", str(error))

    def restore_backup(self):
        try:
            paths = backup.history()
            labels = []
            for path in paths:
                try:
                    data = backup.read(path)
                    cfg, _ = backup.validate(data)
                    labels.append(f"{data['created']} · {len(cfg['mappings'])} mappings · {path.name}")
                except backup.ERRORS:
                    labels.append(f"{path.name} · unreadable")
            labels.append("From file…")
            choice, ok = QInputDialog.getItem(self, "Restore backup", "Backup", labels, 0, False)
            if not ok:
                return
            if choice == labels[-1]:
                path, _ = QFileDialog.getOpenFileName(self, "Restore backup", "", "Miditwig backup (*.json)")
                if not path:
                    return
            else:
                path = paths[labels.index(choice)]
            cfg = backup.restore(path, self.cfg, surface.USER_PROFILES, self.before_save)
        except backup.ERRORS as error:
            return QMessageBox.warning(self, "Restore failed", str(error))
        self.surface.profiles = surface.profiles()
        self.adopt(cfg)

    def adopt(self, cfg):
        self.save_timer.stop()
        self.save_failed = False
        self.cfg = cfg
        self.remember_action.setChecked(cfg.get("remember_state", True) is not False)
        self.inspector.key = None
        self.inspector.setEnabled(False)
        self.refresh_devices()
        self.saved.setText("✓ Saved")

    def replace_config(self, cfg):
        try:
            self.before_save()
            backup.save(self.cfg, surface.USER_PROFILES)
            backup.install(cfg, {}, surface.USER_PROFILES)
        except backup.ERRORS as error:
            QMessageBox.warning(self, "Change failed", str(error))
            return False
        self.adopt(cfg)
        return True

    # ---- layers
    def layer_name(self, i):
        names = self.cfg.get("layer_names")
        custom = names.get(str(i)) if isinstance(names, dict) else None
        if isinstance(custom, str) and custom.strip():
            return custom.strip()
        return "Base" if i == 0 else f"Layer {i}"

    def refresh_layer_bar(self):
        names = {str(i): self.layer_name(i) for i in range(8)}
        for i, btn in enumerate(self.layer_btns):
            label = names[str(i)]
            btn.setText(f"{i} · {label}" if i == 0 or label != f"Layer {i}" else str(i))
            btn.setToolTip(f"Layer {i}: {label} (double-click to rename)")
            btn.blockSignals(True)
            btn.setChecked(i == self.layer)
            btn.blockSignals(False)
        self.inspector.set_layer_names(names)

    def set_layer(self, i):
        if i == self.layer:
            self.refresh_layer_bar()
            return
        self.layer = i
        self.refresh_layer_bar()
        self.surface.mapped = self.mapped_keys(self.device, self.layer)
        self.surface.update()
        if self.inspector.key:
            self.pick(self.inspector.key)
        else:
            self.inspector.layer = i

    def rename_layer(self, i):
        cur = self.layer_name(i)
        text, ok = QInputDialog.getText(self, "Rename layer", f"Name for layer {i} (empty resets to default):", text=cur)
        if not ok:
            return
        text = text.strip()
        if text:
            if not isinstance(self.cfg.get("layer_names"), dict):
                self.cfg["layer_names"] = {}
            self.cfg["layer_names"][str(i)] = text
        elif isinstance(self.cfg.get("layer_names"), dict):
            self.cfg["layer_names"].pop(str(i), None)
            if not self.cfg["layer_names"]:
                self.cfg.pop("layer_names", None)
        self.refresh_layer_bar()
        self.saved.setText("Writing…")
        self.save_timer.start()

    # ---- layout pieces
    def header(self):
        bar = QFrame()
        bar.setObjectName("header")
        h = QHBoxLayout(bar)
        h.setContentsMargins(16, 10, 16, 10)
        self.logo = QLabel()
        name = QLabel("MIDITWIG")
        name.setObjectName("brand")
        h.addWidget(self.logo), h.addSpacing(6), h.addWidget(name), h.addSpacing(28)
        self.tabs = []
        for i, label in enumerate(["Devices", "Editor", "Monitor", "Setup"]):
            b = QPushButton(label)
            b.setObjectName("tab")
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, i=i: self.go(i))
            self.tabs.append(b)
            h.addWidget(b)
        h.addStretch()
        self.led = QLabel("○")
        self.combo = QComboBox()
        self.combo.setMinimumWidth(220)
        self.combo.currentTextChanged.connect(self.set_device)
        self.engine_btn = QPushButton()
        self.engine_btn.setObjectName("pill")
        self.engine_btn.clicked.connect(self.toggle_engine)
        h.addWidget(QLabel("Device")), h.addWidget(self.led), h.addWidget(self.combo), h.addSpacing(12)
        h.addWidget(self.engine_btn)
        return bar

    def apply_theme(self):
        choice = self.settings.value("theme", "system")
        if choice == "system":
            choice = "dark" if QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark else "light"
        t = THEMES[choice]
        pal = QPalette()
        for role, key in ((QPalette.Window, "bg"), (QPalette.WindowText, "text"), (QPalette.Base, "field"),
                          (QPalette.Text, "text"), (QPalette.Button, "panel"), (QPalette.ButtonText, "text"),
                          (QPalette.Highlight, "accent"), (QPalette.HighlightedText, "on_accent"),
                          (QPalette.ToolTipBase, "panel"), (QPalette.ToolTipText, "text")):
            pal.setColor(role, QColor(t[key]))
        QApplication.setPalette(pal)
        QApplication.instance().setStyleSheet(STYLE.substitute(t, chevron=chevron(t["muted"])))
        self.logo.setPixmap(symbol(t["text"], 26))
        self.surface.set_theme(choice)

    def go(self, i):
        self.stack.setCurrentIndex(i)
        for j, b in enumerate(self.tabs):
            b.setChecked(i == j)

    def menus(self):
        mb = self.menuBar()

        def add(menu, text, fn, shortcut=None):
            a = QAction(text, self)
            a.triggered.connect(fn)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            menu.addAction(a)
            return a

        f = mb.addMenu("&File")
        add(f, "Import mapping…", self.import_cfg, "Ctrl+O")
        add(f, "Export mapping…", self.export_cfg, "Ctrl+Shift+S")
        add(f, "Back up now…", self.backup_now)
        add(f, "Restore backup…", self.restore_backup)
        f.addSeparator()
        add(f, "Quit", self.close, "Ctrl+Q")
        e = mb.addMenu("&Edit")
        add(e, "Clear selected control", lambda: self.inspector.action.setCurrentIndex(0))
        add(e, "Clear all assignments of this device", self.clear_device)
        add(e, "Map this device to Amaterasu…", self.amaterasu_preset)
        add(e, "Clear all mappings", self.clear_all)
        add(e, "Reset toggles and layer", self.reset_state)
        self.remember_action = add(e, "Remember toggles and layer after restart", self.remember_changed)
        self.remember_action.setCheckable(True)
        self.remember_action.setChecked(self.cfg.get("remember_state", True) is not False)
        e.addSeparator()
        self.nano2_act = add(e, "Set nanoKONTROL2 LEDs to External…", self.nano2_leds)
        self.nano2_act.setEnabled(False)
        e.addSeparator()
        add(e, "Export device layout as profile…", self.export_profile)
        c = mb.addMenu("E&ngine")
        add(c, "Apply now", self.save, "Ctrl+S")
        add(c, "Start", self.start_engine)
        add(c, "Stop", self.stop_engine)
        v = mb.addMenu("&View")
        for i, label in enumerate(["Devices", "Editor", "Monitor", "Setup"]):
            add(v, label, lambda _=False, i=i: self.go(i), f"Ctrl+{i + 1}")
        v.addSeparator()
        themes = v.addMenu("Theme")
        group = QActionGroup(self)
        current = self.settings.value("theme", "system")
        for key, label in (("system", "Follow system"), ("light", "Light"), ("dark", "Dark")):
            a = QAction(label, self, checkable=True, checked=key == current)
            a.triggered.connect(lambda _=False, key=key: (self.settings.setValue("theme", key), self.apply_theme()))
            group.addAction(a)
            themes.addAction(a)
        hm = mb.addMenu("&Help")
        add(hm, "Check for updates…", lambda: self.check_for_updates(manual=True))
        self.auto_update_act = add(hm, "Check for updates automatically",
                                   lambda checked: self.settings.setValue("update/auto", bool(checked)))
        self.auto_update_act.setCheckable(True)
        self.auto_update_act.setChecked(self.auto_update_enabled())
        hm.addSeparator()
        add(hm, "About Miditwig", self.about)

    def devices_page(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        t = QLabel("Connected devices")
        t.setObjectName("h1")
        note = QLabel("Linux runs class-compliant USB-MIDI controllers (nearly all of them) on the built-in <b>snd-usb-audio</b> kernel driver, so there is nothing to "
                      "install or uninstall. Miditwig lists every connected MIDI device here and adds the editor and "
                      "mapping engine on top.")
        note.setObjectName("muted")
        note.setWordWrap(True)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Device", "Port", "Port name", "Driver", "USB ID", "Connection"])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tree.itemDoubleClicked.connect(self.open_in_editor)
        self.tree.currentItemChanged.connect(lambda *_: self.update_nano2_enabled())
        row = QHBoxLayout()
        for label, fn in (("Refresh", self.refresh_devices), ("Properties", self.properties),
                          ("Open in editor", lambda: self.open_in_editor(self.tree.currentItem()))):
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        self.nano2_btn = QPushButton("Set nanoKONTROL2 LEDs to External…")
        self.nano2_btn.setEnabled(False)
        self.nano2_btn.clicked.connect(self.nano2_leds)
        row.addWidget(self.nano2_btn)
        row.addStretch()
        v.addWidget(t), v.addWidget(note), v.addSpacing(8), v.addWidget(self.tree, 1), v.addLayout(row)
        return w

    def editor_page(self):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(16, 16, 16, 16)
        h.setSpacing(16)
        left = QVBoxLayout()
        left.setSpacing(8)
        layer_bar = QHBoxLayout()
        layer_bar.setSpacing(4)
        lbl = QLabel("Layer")
        lbl.setObjectName("muted")
        layer_bar.addWidget(lbl)
        self.layer_btns = []
        for i in range(8):
            b = LayerButton(i)
            b.clicked.connect(lambda _=False, i=i: self.set_layer(i))
            b.renamed.connect(self.rename_layer)
            self.layer_btns.append(b)
            layer_bar.addWidget(b)
        layer_bar.addStretch()
        hint = QLabel("Double-click to rename")
        hint.setObjectName("muted")
        layer_bar.addWidget(hint)
        self.amaterasu_btn = QPushButton("Amaterasu preset")
        self.amaterasu_btn.setToolTip("Map this controller on this layer the way Amaterasu uses it "
                                      "(OSC to 127.0.0.1:7000). Change any assignment afterwards.")
        self.amaterasu_btn.clicked.connect(self.amaterasu_preset)
        layer_bar.addWidget(self.amaterasu_btn)
        left.addLayout(layer_bar)
        left.addWidget(self.surface, 1)
        tips = QHBoxLayout()
        self.learn = QCheckBox("Auto-select the control I touch")
        self.learn.setChecked(True)
        legend = QLabel("●  assigned      ▢  selected")
        legend.setObjectName("muted")
        tips.addWidget(self.learn), tips.addStretch(), tips.addWidget(legend)
        left.addLayout(tips)
        h.addLayout(left, 1)
        h.addWidget(self.inspector)
        return w

    def monitor_page(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        row = QHBoxLayout()
        t = QLabel("MIDI Monitor")
        t.setObjectName("h1")
        self.pause = QCheckBox("Pause")
        clear = QPushButton("Clear")
        row.addWidget(t), row.addStretch(), row.addWidget(self.pause), row.addWidget(clear)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)  # bounded memory however long it runs
        self.log.setFont(QFont("monospace"))
        clear.clicked.connect(self.log.clear)
        v.addLayout(row), v.addWidget(self.log, 1)
        return w

    def setup_page(self):
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(24, 20, 24, 20)
        g.setSpacing(16)

        desk = QFrame()
        desk.setObjectName("panel")
        d = QVBoxLayout(desk)
        d.setContentsMargins(18, 16, 18, 16)
        t = QLabel("This computer (KDE Plasma or any desktop)")
        t.setObjectName("h1")
        self.checks = QLabel()
        self.checks.setTextFormat(Qt.RichText)
        self.checks.setWordWrap(True)
        self.autostart = QCheckBox("Start the engine when I log in")
        self.autostart.toggled.connect(self.set_autostart)
        btns = QHBoxLayout()
        for label, fn in (("Start engine", self.start_engine), ("Stop engine", self.stop_engine),
                          ("Engine log", self.show_log), ("Open config folder",
                                                          lambda: subprocess.Popen(["xdg-open", os.path.dirname(engine.CONFIG)]))):
            b = QPushButton(label)
            b.clicked.connect(fn)
            btns.addWidget(b)
        d.addWidget(t), d.addWidget(self.checks), d.addWidget(self.autostart), d.addLayout(btns), d.addStretch()

        head = QFrame()
        head.setObjectName("panel")
        hv = QVBoxLayout(head)
        hv.setContentsMargins(18, 16, 18, 16)
        t2 = QLabel("Dedicated Linux machine (headless)")
        t2.setObjectName("h1")
        txt = QLabel(
            "Run the engine on a mini PC, Raspberry Pi or studio box with no screen:<br><br>"
            "1. Copy the Miditwig folder there and run <code>./install.sh --headless</code>. It installs only the "
            "engine, starts it at boot and grants MIDI + keystroke access.<br>"
            "2. Build your mapping here, then copy it over:<br>"
            "<code>scp ~/.config/miditwig/config.json user@box:.config/miditwig/</code><br>"
            "<code>ssh user@box systemctl --user reload miditwig</code>")
        txt.setTextFormat(Qt.RichText)
        txt.setWordWrap(True)
        txt.setTextInteractionFlags(Qt.TextSelectableByMouse)
        exp = QPushButton("Export mapping…")
        exp.clicked.connect(self.export_cfg)
        hv.addWidget(t2), hv.addWidget(txt), hv.addWidget(exp, 0, Qt.AlignLeft), hv.addStretch()

        thru = QFrame()
        thru.setObjectName("panel")
        tv = QVBoxLayout(thru)
        tv.setContentsMargins(18, 16, 18, 16)
        t3 = QLabel("MIDI thru (unmapped controls)")
        t3.setObjectName("h1")
        note3 = QLabel("Forward unmapped hardware MIDI events to “Miditwig Out”. "
                       "Pitch bend is reduced to 7-bit, and SysEx and clock do not pass through.")
        note3.setObjectName("muted")
        note3.setWordWrap(True)
        tg = QGridLayout()
        tg.setHorizontalSpacing(28)
        dev_lbl = QLabel("Devices")
        dev_lbl.setStyleSheet("font-weight: 600;")
        self.thru_dev_layout = QVBoxLayout()
        self.thru_dev_layout.setContentsMargins(0, 0, 0, 0)
        dev_col = QVBoxLayout()
        dev_col.addWidget(dev_lbl), dev_col.addLayout(self.thru_dev_layout), dev_col.addStretch()
        type_lbl = QLabel("Message types")
        type_lbl.setStyleSheet("font-weight: 600;")
        self.thru_type_boxes = {}
        type_col = QVBoxLayout()
        type_col.addWidget(type_lbl)
        for key, label in THRU_TYPES:
            cb = QCheckBox(label)
            cb.toggled.connect(self.on_thru_changed)
            self.thru_type_boxes[key] = cb
            type_col.addWidget(cb)
        type_col.addStretch()
        opt_form = QFormLayout()
        opt_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.thru_transpose = QSpinBox()
        self.thru_transpose.setRange(-24, 24), self.thru_transpose.setSuffix(" semitones")
        self.thru_transpose.valueChanged.connect(self.on_thru_changed)
        self.thru_curve = QComboBox()
        for c in CURVES:
            self.thru_curve.addItem(c.capitalize(), c)
        self.thru_curve.currentIndexChanged.connect(self.on_thru_changed)
        opt_form.addRow("Transpose", self.thru_transpose)
        opt_form.addRow("Velocity curve", self.thru_curve)
        tg.addLayout(dev_col, 0, 0), tg.addLayout(type_col, 0, 1), tg.addLayout(opt_form, 0, 2)
        tg.setColumnStretch(0, 1), tg.setColumnStretch(1, 1), tg.setColumnStretch(2, 1)
        tv.addWidget(t3), tv.addWidget(note3), tv.addSpacing(8), tv.addLayout(tg)

        g.addWidget(desk, 0, 0), g.addWidget(head, 0, 1), g.addWidget(thru, 1, 0, 1, 2)
        g.setRowStretch(2, 1)
        return w

    # ---- MIDI thru
    def refresh_thru_ui(self):
        self._loading_thru = True
        try:
            raw = self.cfg.get("thru")
            thru = raw if isinstance(raw, dict) else {}
            saved_devs = [d for d in thru.get("devices", []) if isinstance(d, str)]
            connected = list(dict.fromkeys(self.listener.names.values()))
            all_devs = connected + [d for d in saved_devs if d not in connected]
            if list(self._thru_dev_boxes) != all_devs:
                for cb in self._thru_dev_boxes.values():
                    self.thru_dev_layout.removeWidget(cb)
                    cb.deleteLater()
                self._thru_dev_boxes = {}
                for name in all_devs:
                    cb = QCheckBox(name)
                    cb.toggled.connect(self.on_thru_changed)
                    self._thru_dev_boxes[name] = cb
                    self.thru_dev_layout.addWidget(cb)
            for name, cb in self._thru_dev_boxes.items():
                cb.setChecked(name in saved_devs)
            types = thru.get("types", [k for k, _ in THRU_TYPES])
            types_set = set(types) if isinstance(types, list) else {k for k, _ in THRU_TYPES}
            for k, cb in self.thru_type_boxes.items():
                cb.setChecked(k in types_set)
            self.thru_transpose.setValue(_int_val(thru.get("transpose"), 0, -24, 24))
            c = thru.get("curve", "linear")
            ci = self.thru_curve.findData(c)
            self.thru_curve.setCurrentIndex(ci if ci >= 0 else 0)
        finally:
            self._loading_thru = False

    def on_thru_changed(self, *_):
        if self._loading_thru:
            return
        prev = self.cfg.get("thru")
        thru = copy.deepcopy(prev) if isinstance(prev, dict) else {}
        thru["devices"] = [name for name, cb in self._thru_dev_boxes.items() if cb.isChecked()]
        thru["types"] = [k for k, cb in self.thru_type_boxes.items() if cb.isChecked()]
        thru["transpose"] = self.thru_transpose.value()
        thru["curve"] = self.thru_curve.currentData()
        self.cfg["thru"] = thru
        self.saved.setText("Writing…")
        self.save_timer.start()

    # ---- behaviour
    def on_event(self, addr, kind, ch, num, val):
        dev, key = self.listener.names.get(addr, addr), (kind, ch, num)
        if not self.pause.isChecked():
            self.log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {dev:<24.24} {describe_key(key):<30} value {val}")
        if self.learn.isChecked() and dev != self.device and self.combo.findText(dev) >= 0:
            self.combo.setCurrentText(dev)
        if dev != self.device:
            return
        if key[0] in KIND_NAMES:
            self.surface.set_value(key, val)
        if self.learn.isChecked() and self.surface.selected != key and self.stack.currentIndex() == 1:
            self.pick(key)
        if key == self.inspector.key:
            self.inspector.meter.setValue(val)
        self.status.setText(f"{dev} · {describe_key(key)} · value {val}")

    def pick(self, key):
        sf = self.surface
        sf.select(key)
        ctl = next((c for c in sf.controls() if c.key == key), None)
        generic = sf.layout_ is None and ctl is not None and ctl.kind not in ("white", "black")
        self.inspector.show_control(key, ctl.name.split(" · ")[0] if ctl else describe_key(key), self.device,
                                    self.find(key, layer=self.layer), sf.values.get(key, 0),
                                    sf.kinds.get(key, "") if generic else None, layer=self.layer,
                                    ctl_led=ctl.led if ctl else None,
                                    led_colors=sf.layout_.led_colors if sf.layout_ else None)

    def set_device(self, name):
        if not name or name == self.device:
            return
        self.device = name
        saved = [tuple(row[:3]) for row in self.cfg["layouts"].get(name, [])]
        kinds = {tuple(row[:3]): row[3] for row in self.cfg["layouts"].get(name, []) if len(row) > 3 and row[3]}
        mapped = sorted({self.mkey(m) for m in self.cfg["mappings"]
                         if self.mkey(m) and self.mlayer(m) == self.layer and m.get("device") == name})
        self.surface.set_device(name, saved + [k for k in mapped if k not in saved], kinds)
        self.surface.mapped = self.mapped_keys(name, self.layer)
        self.inspector.key = None
        self.inspector.setEnabled(False)
        self.inspector.title.setText("Select a control")
        self.led.setText("●" if name in self.listener.names.values() else "○")
        self.led.setToolTip("connected" if name in self.listener.names.values() else "offline")
        self.update_nano2_enabled()

    def refresh_devices(self):
        names = list(dict.fromkeys(self.listener.names.values()))
        offline = sorted({m["device"] for m in self.cfg["mappings"] if isinstance(m, dict) and m.get("device")
                          and m["device"] not in names} | (set(self.cfg["layouts"]) - set(names)))
        cur = self.combo.currentText()
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItems(names + offline)
        self.combo.blockSignals(False)
        pick = cur if cur in names + offline else (names + offline + [""])[0]
        self.device = None  # force a redraw
        self.combo.setCurrentText(pick)
        self.set_device(pick)
        if not pick:
            self.surface.set_device("")
        info = card_info()
        self.tree.clear()
        for addr, client, port in engine.sources():
            card, desc, usb = info.get(addr.split(":")[0], ("", "", "—"))
            drv = "snd-usb-audio" if usb != "—" else ("kernel" if card else "software (ALSA seq)")
            item = QTreeWidgetItem([client, addr, port, drv, usb, desc or "virtual / application port"])
            item.setData(0, Qt.UserRole, (addr, client, port, card, desc, usb, drv))
            self.tree.addTopLevelItem(item)
        if self.tree.topLevelItemCount() == 0:
            self.tree.addTopLevelItem(QTreeWidgetItem(["No MIDI device connected. Plug one in and it appears here."]))
        self.refresh_layer_bar()
        self.refresh_thru_ui()
        self.update_nano2_enabled()

    def open_in_editor(self, item):
        data = item and item.data(0, Qt.UserRole)
        if data:
            self.combo.setCurrentText(data[1])
            self.go(1)

    def properties(self):
        item = self.tree.currentItem()
        data = item and item.data(0, Qt.UserRole)
        if not data:
            return
        addr, client, port, card, desc, usb, drv = data
        n = len([m for m in self.cfg["mappings"] if isinstance(m, dict) and m.get("device") == client])
        QMessageBox.information(self, f"{client} properties",
                                f"<b>{client}</b><br>Port: {port} ({addr})<br>Driver: {drv}<br>"
                                f"ALSA card: {card or '—'}<br>USB ID: {usb}<br>Connection: {desc or '—'}<br>"
                                f"Assignments: {n}")

    # ---- nanoKONTROL2 LED mode External
    @staticmethod
    def is_nano2(name):
        return bool(name) and "nanokontrol2" in name.lower()

    def _nano2_addr(self):
        item = self.tree.currentItem() if hasattr(self, "tree") else None
        data = item and item.data(0, Qt.UserRole)
        if data and self.is_nano2(data[1]):
            return data[0]
        if self.is_nano2(self.device):
            addr = next((a for a, c in self.listener.names.items() if c == self.device), None)
            if addr:
                return addr
        return next((a for a, c in self.listener.names.items() if self.is_nano2(c)), None)

    def update_nano2_enabled(self):
        item = self.tree.currentItem() if hasattr(self, "tree") else None
        data = item and item.data(0, Qt.UserRole)
        tree_nano2 = bool(data and self.is_nano2(data[1]))
        dev_nano2 = bool(self.is_nano2(self.device) and self.device in self.listener.names.values())
        on = (tree_nano2 or dev_nano2) and not self._nano2_busy
        if hasattr(self, "nano2_act"):
            self.nano2_act.setEnabled(on)
        if hasattr(self, "nano2_btn"):
            self.nano2_btn.setEnabled(on)

    def _sysex_send_wait(self, out, addr, payload, pred, timeout_ms=2000):
        found = []
        loop = QEventLoop(self)
        timer = QTimer(loop)
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)

        def on_sysex(src, data):
            if src == addr:
                res = pred(data)
                if res is not None:
                    found.append(res)
                    loop.quit()

        self.listener.sysex.connect(on_sysex)
        try:
            out.sysex(addr, payload)
            timer.start(timeout_ms)
            loop.exec()
        finally:
            timer.stop()
            try:
                self.listener.sysex.disconnect(on_sysex)
            except (RuntimeError, TypeError):
                pass
        return found[0] if found else None

    def nano2_leds(self):
        if self._nano2_busy:
            return
        addr = self._nano2_addr()
        if not addr:
            QMessageBox.warning(self, "Miditwig", "No connected Korg nanoKONTROL2 found.")
            return
        backup = os.path.join(os.path.dirname(engine.CONFIG), "nanoKONTROL2-backup.syx")
        if QMessageBox.question(
            self, "nanoKONTROL2 LED mode",
            "This reads the current scene from your nanoKONTROL2, backs it up to:\n"
            f"{backup}\n\n"
            "sets its LED mode to External so Miditwig can drive its LEDs, and writes the scene back.\n\n"
            "Continue?",
        ) != QMessageBox.Yes:
            return
        try:
            from miditwig import nano2
        except ImportError as e:
            QMessageBox.critical(self, "Miditwig", f"nanoKONTROL2 support module is unavailable:\n{e}")
            return

        self._nano2_busy = True
        self.update_nano2_enabled()
        self.hold_engine()
        out = None
        ch = 0
        try:
            out = engine.MidiOut(public=False)

            def try_decode(msg):
                try:
                    scene = nano2.decode(msg)
                    return (msg, scene) if scene is not None else None
                except (ValueError, IndexError, TypeError):
                    return None

            got = self._sysex_send_wait(out, addr, nano2.request(ch), try_decode, 2000)
            if not got:
                QMessageBox.critical(self, "Miditwig",
                                     "Timed out waiting for the nanoKONTROL2 scene dump (2 s).\nNothing was written.")
                return
            raw_msg, scene = got
            try:
                os.makedirs(os.path.dirname(backup), exist_ok=True)
                tmp = backup + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(raw_msg)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, backup)
            except OSError as e:
                QMessageBox.critical(self, "Miditwig", f"Could not save backup to {backup}:\n{e}\n\nNothing was written.")
                return

            new_scene = nano2.led_external(scene)
            def try_reply(step):
                def check(msg):
                    try:
                        return nano2.reply(msg, step)
                    except (ValueError, IndexError, TypeError):
                        return None
                return check

            # the device confirms the loaded scene first; only then may it be written to memory
            res = self._sysex_send_wait(out, addr, nano2.dump(ch, new_scene), try_reply("load"), 2000)
            if res != "ack":
                QMessageBox.critical(self, "Miditwig",
                                     "The nanoKONTROL2 did not accept the scene ("
                                     + ("rejected" if res == "nak" else "no answer in 2 s")
                                     + ").\nNothing was written to its memory.\n\n"
                                     f"Original scene backup:\n{backup}")
                return
            res = self._sysex_send_wait(out, addr, nano2.write(ch), try_reply("write"), 2000)
            if res == "ack":
                QMessageBox.information(self, "Miditwig",
                                        "nanoKONTROL2 LED mode is now set to External.\n\n"
                                        f"Backup saved to:\n{backup}")
            elif res == "nak":
                QMessageBox.critical(self, "Miditwig",
                                     "The nanoKONTROL2 rejected the write request (NAK).\n\n"
                                     f"Original scene backup:\n{backup}")
            else:
                QMessageBox.critical(self, "Miditwig",
                                     "Timed out waiting for acknowledgement from the nanoKONTROL2 (2 s).\n\n"
                                     f"Original scene backup:\n{backup}")
        except (OSError, ValueError, TypeError) as e:
            QMessageBox.critical(self, "Miditwig", f"Failed to update nanoKONTROL2 LED mode:\n{e}")
        finally:
            if out is not None:
                try:
                    out.close()
                except Exception:
                    pass
            self._nano2_busy = False
            self.update_nano2_enabled()

    def changeEvent(self, e):
        if e.type() == e.Type.ActivationChange:
            self.hold_engine()
        super().changeEvent(e)

    def hold_engine(self):
        """While this window has focus the engine fires nothing, so a mapped key can't edit the editor."""
        os.makedirs(engine.RUNTIME, mode=0o700, exist_ok=True)
        active = QApplication.activeWindow() is not None  # this window or one of its dialogs has focus
        if active:
            with open(engine.PAUSEFILE, "a"):
                os.utime(engine.PAUSEFILE)  # a 3 s lease, renewed every 2 s
        elif os.path.exists(engine.PAUSEFILE):
            os.unlink(engine.PAUSEFILE)
        self.held.setText("Engine paused while Miditwig has focus" if active and engine.running() else "")

    def autostart_on(self):
        if FLATPAK:
            return self.settings.value("autostart", False, type=bool)
        if os.path.exists(UNIT):
            return subprocess.run(["systemctl", "--user", "is-enabled", "-q", "miditwig"]).returncode == 0
        return os.path.exists(AUTOSTART)

    def refresh_engine(self):
        on = engine.running()
        if QApplication.activeWindow() is not None:
            self.hold_engine()
        self.engine_btn.setText("●  Engine on" if on else "○  Engine off")
        self.engine_btn.setProperty("on", on)
        self.engine_btn.style().polish(self.engine_btn)
        rows = [(on, "Engine running" if on else "Engine not running"),
                (os.access("/dev/snd/seq", os.R_OK | os.W_OK), "MIDI access (/dev/snd/seq)"),
                (os.access("/dev/uinput", os.W_OK), "Keystroke access (/dev/uinput)"),
                (bool(shutil.which("aseqdump")), "aseqdump (alsa-utils)"),
                (self.autostart_on(), "Starts at login")]
        self.checks.setText("<br>".join(f"{'●' if good else '○'}&nbsp;&nbsp;{text}" for good, text in rows))
        self.autostart.blockSignals(True)
        self.autostart.setChecked(rows[-1][0])
        self.autostart.blockSignals(False)

    def toggle_engine(self):
        self.stop_engine() if engine.running() else self.start_engine()

    def start_engine(self):
        cli.start_engine()
        QTimer.singleShot(700, self.refresh_engine)

    def stop_engine(self):
        cli.request(engine.STOPFILE)  # the engine exits cleanly within half a second
        QTimer.singleShot(900, self.refresh_engine)

    def set_autostart(self, on):
        if FLATPAK:
            # shortcut: Background portal call not tested inside a Flatpak yet; verify on first Flathub build.
            from PySide6.QtDBus import QDBus, QDBusConnection, QDBusMessage
            msg = QDBusMessage.createMethodCall("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                                                "org.freedesktop.portal.Background", "RequestBackground")
            msg.setArguments(["", {"reason": "Run the Miditwig engine at login", "autostart": on,
                                   "commandline": cli.engine_cmd(), "dbus-activatable": False}])
            QDBusConnection.sessionBus().call(msg, QDBus.NoBlock)
            self.settings.setValue("autostart", on)
        elif os.path.exists(UNIT):
            subprocess.run(["systemctl", "--user", "enable" if on else "disable", "miditwig"])
        elif on:
            os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
            with open(AUTOSTART, "w") as f:
                f.write("[Desktop Entry]\nType=Application\nName=Miditwig engine\nNoDisplay=true\n"
                        f"Icon={APP_ID}\nExec=" + " ".join(f'"{a}"' for a in cli.engine_cmd()) + "\n")
        elif os.path.exists(AUTOSTART):
            os.unlink(AUTOSTART)
        QTimer.singleShot(300, self.refresh_engine)

    def show_log(self):
        try:
            with open(engine.LOGFILE, encoding="utf-8", errors="replace") as f:
                out = "".join(f.readlines()[-120:])
        except OSError:
            out = ""
        box = QMessageBox(self)
        box.setWindowTitle("Engine log")
        box.setText("Latest engine messages:")
        box.setDetailedText(out or "(empty)")
        box.exec()

    def clear_device(self):
        if not self.device:
            return
        label = self.layer_name(self.layer)
        if QMessageBox.question(self, "Miditwig",
                                f"Remove every assignment of {self.device} on {label}?") == QMessageBox.Yes:
            self.clear_to([m for m in self.cfg["mappings"]
                           if not (isinstance(m, dict) and m.get("device") == self.device
                                   and self.mlayer(m) == self.layer)])

    def amaterasu_preset(self):
        """Map the controller the way Amaterasu itself uses it, each control sending OSC to Amaterasu."""
        if not self.device:
            return
        self.hold_engine()  # renew the pause first: asking Amaterasu blocks this window for up to 2 s
        layouts = amaterasu_layouts()
        new = amaterasu_maps(layouts or [], self.device, self.layer)
        if not new:
            QMessageBox.information(self, "Miditwig", (
                f"Amaterasu has no ready-made layout for {self.device}. Map its controls one by one: "
                "pick a control, choose OSC, then Insert an Amaterasu target." if layouts is not None else
                "Amaterasu wasn't found, or it's too old to share its controller layouts. "
                "Install or update it, then try again."))
            return
        if QMessageBox.question(self, "Miditwig",
                                f"Map {len(new)} controls of {self.device} on {self.layer_name(self.layer)} "
                                "the way Amaterasu uses them?\nEach one sends OSC to Amaterasu (127.0.0.1:7000). "
                                "Their assignments on this layer are replaced, a backup is saved first, "
                                "and you can change any of them afterwards.") != QMessageBox.Yes:
            return
        keys = {self.mkey(m) for m in new}
        self.clear_to([m for m in self.cfg["mappings"]
                       if not (isinstance(m, dict) and m.get("device") == self.device
                               and self.mlayer(m) == self.layer and self.mkey(m) in keys)] + new)

    def clear_all(self):
        if QMessageBox.question(self, "Miditwig", "Remove all mappings on every device and layer?") == QMessageBox.Yes:
            self.clear_to([])

    def clear_to(self, mappings):
        if self.replace_config({**self.cfg, "mappings": mappings}):
            self.saved.setText("A backup was saved. Undo with File → Restore backup.")

    def import_cfg(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import mapping", os.path.expanduser("~"), "Miditwig mapping (*.json)")
        cfg = path and self.read_config(path, startup=False)
        if cfg:
            self.replace_config(cfg)

    def export_cfg(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export mapping", os.path.expanduser("~/miditwig-mapping.json"),
                                              "Miditwig mapping (*.json)")
        if path:
            self.save(path)

    def about(self):
        QMessageBox.about(self, "About Miditwig",
                          f"<h3>Miditwig {__version__} “{CODENAME}”</h3>Editor and mapping engine for USB-MIDI controllers on Linux.<br>"
                          "MIDI in via aseqdump, keystrokes via uinput, MIDI out on “Miditwig Out”.<br><br>"
                          "© 2026 Akame Lucy · GPL-3.0-or-later<br>"
                          "<a href=\"https://github.com/Akame-Lucy/Miditwig\">github.com/Akame-Lucy/Miditwig</a><br><br>"
                          "<small>Not affiliated with any controller maker. Product names belong to their owners.</small>")

    # ---- updates
    def auto_update_enabled(self):
        return self.settings.value("update/auto", update.auto_check_default(update.install_kind()), type=bool)

    def _setting_float(self, key):
        try:
            return float(self.settings.value(key, 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _auto_update_due(self, now):
        return (self.auto_update_enabled() and now - self._setting_float("update/last_check") >= UPDATE_INTERVAL
                and now >= self._setting_float("update/snooze_until"))

    def check_for_updates(self, manual=False):
        if not manual:
            if self._closing or not self._auto_update_due(time.time()):
                return
            self.settings.setValue("update/last_check", time.time())  # at the start: closing mid-check still counts

        def run():
            release = update.latest()  # never raises
            try:
                self.update_found.emit((release, bool(manual)))
            except RuntimeError:  # the window is already gone
                pass

        threading.Thread(target=run, daemon=True).start()

    def _on_update_found(self, payload):
        if not self._closing:
            self.update_result(*payload)

    def update_result(self, release, manual=False):
        if release is None:
            if manual:
                QMessageBox.information(self, "Miditwig update", "Couldn't reach GitHub. Try again later.")
            return
        if not update.newer(release.version):
            if manual:
                QMessageBox.information(self, "Miditwig update",
                                        f"You have the latest version, Miditwig {__version__} “{CODENAME}”.")
            return
        self.show_update_popup(release)

    def show_update_popup(self, release):
        box = QMessageBox(self)
        box.setWindowTitle("Miditwig update")
        box.setText(f"Miditwig {release.version} is available. You have {__version__}.")
        box.setInformativeText(update.how_to_update(update.install_kind()))
        notes = box.addButton("Release notes", QMessageBox.ActionRole)
        snooze = box.addButton("Remind me in a week", QMessageBox.ActionRole)
        close = box.addButton("Close", QMessageBox.RejectRole)
        box.setDefaultButton(close)
        box.setEscapeButton(close)
        box.exec()
        clicked = box.clickedButton()
        if clicked == notes:
            url = QUrl(release.url)
            if url.isValid() and url.scheme() == "https":
                QDesktopServices.openUrl(url)
        elif clicked == snooze:
            self.settings.setValue("update/snooze_until", time.time() + UPDATE_SNOOZE)

    def closeEvent(self, e):
        if self.save_timer.isActive() or self.save_failed:
            self.save_timer.stop()
            if not self.save():
                e.ignore()
                return
        self._closing = True
        if os.path.exists(engine.PAUSEFILE):
            os.unlink(engine.PAUSEFILE)
        self.listener.close()
        super().closeEvent(e)


# Monochrome and flat: filled fields instead of boxes, pill tabs, soft hover instead of inverted rows.
THEMES = {
    "light": dict(bg="#f7f7f6", panel="#ffffff", field="#efefee", border="#e0e0de", line="#e9e9e7", text="#141414",
                  muted="#6e6e6e", accent="#141414", on_accent="#ffffff", hover="#e8e8e6", header="#f7f7f6"),
    "dark": dict(bg="#0e0e0f", panel="#151516", field="#1c1c1e", border="#2a2a2d", line="#1f1f21", text="#ededed",
                 muted="#8b8b90", accent="#efefef", on_accent="#0e0e0f", hover="#252528", header="#0e0e0f"),
}
STYLE = Template("""
* { font-size: 10pt; }
QMainWindow, QWidget { background: $bg; color: $text; }
#header { background: $header; border-bottom: 1px solid $line; }
#header QLabel { background: transparent; }
#brand { font-size: 12pt; font-weight: 700; letter-spacing: 5px; }
#h1 { font-size: 13pt; font-weight: 600; }
#muted { color: $muted; }
#panel { background: $panel; border: 1px solid $line; border-radius: 10px; }
#panel QWidget { background: transparent; }
#panel QScrollArea, #panel QScrollArea > QWidget > QWidget { background: transparent; border: none; }
#panel QLineEdit, #panel QComboBox, #panel QSpinBox, #panel QPlainTextEdit, #panel QPushButton { background: $field; }
#panel QLineEdit:hover, #panel QComboBox:hover, #panel QSpinBox:hover, #panel QPushButton:hover { background: $hover; }
#panel QPushButton:pressed { background: $accent; color: $on_accent; }
QFrame#step { background: $field; border: 1px solid $border; border-radius: 7px; }
QPushButton { background: $field; border: none; border-radius: 7px; padding: 7px 16px; }
QPushButton:hover { background: $hover; }
QPushButton:pressed { background: $accent; color: $on_accent; }
QPushButton:disabled { color: $muted; }
QPushButton#tab { background: transparent; border-radius: 14px; color: $muted; font-weight: 600; padding: 5px 15px; }
QPushButton#tab:hover { color: $text; background: $field; }
QPushButton#tab:checked { color: $on_accent; background: $accent; }
QPushButton#layer { background: transparent; border-radius: 12px; color: $muted; font-weight: 600; padding: 4px 12px; }
QPushButton#layer:hover { color: $text; background: $field; }
QPushButton#layer:checked { color: $on_accent; background: $accent; }
QPushButton#mini { background: $field; border-radius: 5px; padding: 2px 7px; }
QPushButton#pill { border-radius: 14px; padding: 5px 14px; color: $muted; background: transparent; border: 1px solid $border; }
QPushButton#pill[on="true"] { color: $text; border-color: $text; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTreeWidget {
  background: $field; border: 1px solid transparent; border-radius: 7px; padding: 6px 10px;
  selection-background-color: $accent; selection-color: $on_accent; }
QLineEdit:hover, QComboBox:hover, QSpinBox:hover { background: $hover; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QComboBox:on { border-color: $text; background: $field; }
QLineEdit[bad="true"] { border: 1px dashed $text; }
QComboBox { combobox-popup: 0; padding-right: 26px; }
QComboBox::drop-down { border: none; width: 24px; subcontrol-origin: padding; subcontrol-position: center right; }
QComboBox::down-arrow { image: url("$chevron"); width: 12px; height: 12px; }
QComboBox QAbstractItemView { background: $panel; border: 1px solid $border; border-radius: 8px; padding: 4px;
  outline: 0; selection-background-color: $hover; selection-color: $text; }
QComboBox QAbstractItemView::item { padding: 6px 10px; border-radius: 5px; min-height: 20px; }
QComboBox QAbstractItemView::item:hover, QComboBox QAbstractItemView::item:selected { background: $hover; color: $text; }
QSpinBox::up-button, QSpinBox::down-button { border: none; background: transparent; width: 16px; }
QTreeWidget { background: $panel; border: 1px solid $line; border-radius: 10px; padding: 4px; }
QTreeWidget::item { padding: 6px; border: none; }
QTreeWidget::item:hover { background: $field; }
QTreeWidget::item:selected { background: $hover; color: $text; }
QHeaderView::section { background: $panel; color: $muted; border: none; border-bottom: 1px solid $line; padding: 7px 6px;
  font-weight: 600; }
QProgressBar { background: $line; border: none; border-radius: 2px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
QMenuBar { background: $header; padding: 2px 6px; }
QMenuBar::item { padding: 4px 10px; border-radius: 6px; background: transparent; }
QMenuBar::item:selected { background: $field; }
QMenu { background: $panel; border: 1px solid $border; border-radius: 8px; padding: 5px; }
QMenu::item { padding: 6px 24px 6px 12px; border-radius: 5px; }
QMenu::item:selected { background: $hover; color: $text; }
QMenu::separator { height: 1px; background: $line; margin: 5px 8px; }
QStatusBar { background: $header; color: $muted; border-top: 1px solid $line; }
QStatusBar::item { border: none; }
QCheckBox::indicator { width: 14px; height: 14px; border-radius: 4px; }
QCheckBox::indicator:checked { background: $accent; border: 1px solid $accent; }
QCheckBox::indicator:unchecked { background: $field; border: 1px solid $border; }
QScrollBar:vertical, QScrollBar:horizontal { background: transparent; border: none; margin: 2px; }
QScrollBar:vertical { width: 8px; }
QScrollBar:horizontal { height: 8px; }
QScrollBar::handle { background: $border; border-radius: 3px; min-height: 24px; min-width: 24px; }
QScrollBar::handle:hover { background: $muted; }
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page { width: 0; height: 0; background: none; }
QToolTip { background: $panel; color: $text; border: 1px solid $border; border-radius: 6px; padding: 5px 8px; }
QMessageBox, QDialog { background: $bg; }
""")


def chevron(color):
    """The drop-down arrow as a file: style sheets only load images by path."""
    folder = QStandardPaths.writableLocation(QStandardPaths.CacheLocation) or tempfile.gettempdir()
    path = os.path.join(folder, f"chevron-{color.lstrip('#')}.svg")
    if not os.path.exists(path):
        os.makedirs(folder, exist_ok=True)
        with open(path, "w") as f:
            f.write('<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
                    f'<path d="M3 4.5l3 3 3-3" fill="none" stroke="{color}" stroke-width="1.6" '
                    'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    return path


def symbol(color, size):
    """The monochrome mark, tinted to the theme's text colour."""
    with open(SYMBOL) as f:
        svg = QSvgRenderer(QByteArray(f.read().replace("currentColor", color).encode()))
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    svg.render(p)
    p.end()
    pm.setDevicePixelRatio(2)
    return pm


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Miditwig")
    app.setApplicationVersion(__version__)
    app.setDesktopFileName(APP_ID)
    app.setStyle("Fusion")
    if not shutil.which("aseqdump"):
        QMessageBox.critical(None, "Miditwig", "aseqdump was not found. Install alsa-utils and start Miditwig again.")
        return 1
    win = Main()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
