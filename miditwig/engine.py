#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""Miditwig engine: MIDI in (aseqdump) -> keystrokes (uinput) / shell commands / remapped MIDI out.

Python stdlib only; runs all the time as a systemd user service. SIGHUP reloads the config.
"""
import ctypes, fcntl, heapq, json, os, re, select, shutil, signal, socket, struct, subprocess, sys, time

CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "miditwig", "config.json")
# Editor <-> engine talk through files, not PIDs/signals: that also works between Flatpak sandboxes,
# which share only $XDG_RUNTIME_DIR/app/$FLATPAK_ID.
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/miditwig-{os.getuid()}"
if os.environ.get("FLATPAK_ID"):
    RUNTIME = os.path.join(RUNTIME, "app", os.environ["FLATPAK_ID"])
LOCKFILE, PAUSEFILE, STOPFILE, RESETFILE, LAYERFILE = (
    os.path.join(RUNTIME, f"miditwig.{x}") for x in ("lock", "pause", "stop", "reset", "layer"))
CLAIMSFILE = os.path.join(RUNTIME, "miditwig.claims")  # the controls acting here now, for Amaterasu
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "miditwig")
STATEFILE = os.path.join(STATE_DIR, "state.json")
LOGFILE = os.path.join(STATE_DIR, "engine.log")
IGNORED = {"System", "Midi Through", "Miditwig", "aseqdump"}  # listening to these would loop


def ignored(client):
    """Also Amaterasu's ports: its pad-light output would replay the lights as presses."""
    return client in IGNORED or client.lower().startswith("amaterasu")

ACTIONS = {"key": ("keys",), "knob": ("up", "down"), "cmd": ("cmd",), "midi": ("to_type", "to_ch", "to_num"),
           "layer": ("layer_to",), "macro": (), "osc": ("host", "port", "path")}
TYPES = ("cc", "note", "pc", "pb", "at")  # at = channel aftertouch

# Key names -> Linux evdev codes (linux/input-event-codes.h). The compositor applies the user's layout.
KEYS = {
    **{c: i for i, c in enumerate("1234567890", 2)}, **{c: i for i, c in enumerate("qwertyuiop", 16)},
    **{c: i for i, c in enumerate("asdfghjkl", 30)}, **{c: i for i, c in enumerate("zxcvbnm", 44)},
    **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88, **{f"f{i}": 170 + i for i in range(13, 25)},
    "esc": 1, "minus": 12, "equal": 13, "backspace": 14, "tab": 15, "leftbrace": 26, "rightbrace": 27,
    "enter": 28, "ctrl": 29, "semicolon": 39, "apostrophe": 40, "grave": 41, "shift": 42, "backslash": 43,
    "comma": 51, "dot": 52, "slash": 53, "rshift": 54, "alt": 56, "space": 57, "capslock": 58,
    "rctrl": 97, "altgr": 100, "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106,
    "end": 107, "down": 108, "pagedown": 109, "insert": 110, "delete": 111, "print": 99, "pause": 119,
    "super": 125, "mute": 113, "volumedown": 114, "volumeup": 115, "next": 163, "playpause": 164,
    "prev": 165, "stop": 166, "record": 167, "brightnessdown": 224, "brightnessup": 225, "micmute": 248,
}


MOUSE = {
    "btnleft": 272, "btnright": 273, "btnmiddle": 274,
    "wheelup": ("rel", 8, 1), "wheeldown": ("rel", 8, -1),
    "wheelleft": ("rel", 6, -1), "wheelright": ("rel", 6, 1),
    "pointerup": ("rel", 1, -10), "pointerdown": ("rel", 1, 10),
    "pointerleft": ("rel", 0, -10), "pointerright": ("rel", 0, 10),
}


def sync_dir(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, data, *, durable=True):
    path = os.fspath(path)
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    # Replace a stale temporary entry without following a symlink.
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, allow_nan=False)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        os.replace(tmp, path)
        if durable:
            sync_dir(folder)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(f"miditwig: {msg}", file=sys.stderr, flush=True)
    try:  # the editor shows this file; rare writes, capped at ~64 KB
        if os.path.getsize(LOGFILE) > 65536:
            with open(LOGFILE) as f:
                keep = f.read()[-32768:]
            with open(LOGFILE, "w") as f:
                f.write(keep)
    except OSError:
        pass
    try:
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def parse_keys(text):
    """'ctrl+shift+m' -> [29, 42, 50]. Raises ValueError on an unknown key name."""
    codes = [KEYS.get(k.strip().lower(), MOUSE.get(k.strip().lower())) for k in str(text).split("+")]
    if None in codes:
        raise ValueError(f"unknown key in {text!r}")
    return codes


def list_ports():
    """[(addr, client, port)] for every readable sequencer port, from `aseqdump -l`."""
    try:
        out = subprocess.run(["aseqdump", "-l"], capture_output=True, text=True, errors="replace", timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    # aseqdump prints "%3d:%-3d  %-32.32s %s": fixed columns, so names may contain spaces.
    return [(l[:7].strip(), l[9:41].strip(), l[42:].strip()) for l in out.splitlines()[1:] if l.strip()]


def sources():
    return [p for p in list_ports() if not ignored(p[1])]


_EV = re.compile(r"\s*(\d+:\d+)\s+(\S.*?)\s{2,}(.*)")


def parse_line(line):
    """One aseqdump line -> (addr, kind, ch, num, value 0-127), (port, 'port', 0, 0, exited) on hotplug, or None."""
    m = _EV.match(line)
    if not m:
        return None
    addr, name, data = m.groups()
    if name == "System exclusive":
        return None
    n = [int(x) for x in re.findall(r"-?\d+", data)]
    if name in ("Port start", "Port exit"):  # addr = the port that came or went; value 1 = it left
        return data.strip(), "port", 0, 0, int(name == "Port exit")
    if name == "Note on" and len(n) >= 3:
        return addr, "note", n[0], n[1], n[2]
    if name == "Note off" and len(n) >= 2:
        return addr, "note", n[0], n[1], 0
    if name == "Control change" and len(n) >= 3:
        return addr, "cc", n[0], n[1], n[2]
    if name == "Program change" and len(n) >= 2:
        return addr, "pc", n[0], n[1], 127
    if name == "Channel aftertouch" and len(n) >= 2:
        return addr, "at", n[0], 0, n[1]
    if name == "Pitch bend" and len(n) >= 2:
        # shortcut: pitch bend is cut to 7 bits like every other value; keep 14 bits if someone needs it.
        return addr, "pb", n[0], 0, max(0, min(127, (n[1] + 8192) >> 7))
    return None


def sysex_bytes(text):
    """A complete frame, with no embedded status bytes."""
    if not isinstance(text, str):
        return None
    try:
        data = bytes.fromhex(text)
    except ValueError:
        return None
    return data if _frame(data) else None


def _frame(data):
    return (isinstance(data, bytes) and len(data) >= 3 and data[0] == 240
            and data[-1] == 247 and max(data[1:-1]) < 128)


def osc_message(path, value):
    address = path.encode("ascii")
    return address + bytes(4 - len(address) % 4) + b",f\0\0" + struct.pack(">f", value)


_udp = {}


def _ip(host):
    if not isinstance(host, str) or not host.isascii() or "\0" in host:
        raise ValueError("expected a numeric IP address")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        return family, socket.inet_ntop(family, socket.inet_pton(family, host))
    except OSError as e:
        raise ValueError("expected a numeric IP address") from e


def send_osc(host, port, path, value):
    try:
        family, host = _ip(host)
        if family not in _udp:
            sock = socket.socket(family, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK)
            _udp[family] = sock
        _udp[family].sendto(osc_message(path, value), (host, port))
    except (OSError, ValueError, OverflowError, TypeError, AttributeError, struct.error):
        pass


def check_osc(m):
    if not isinstance(m, dict):
        raise ValueError("OSC mapping must be an object")
    port, path = m.get("port"), m.get("path")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("OSC port must be an integer 1-65535")
    if not isinstance(path, str) or not re.fullmatch(r"/[!-~]*", path):
        raise ValueError("expected an ASCII OSC path starting with /")
    m["host"] = _ip(m.get("host"))[1]


def check_led(m):
    if not isinstance(m, dict):
        raise ValueError("mapping must be an object")
    if "led" not in m:
        return
    device, spec = m.get("device"), m["led"]
    if not isinstance(device, str) or not device.strip() or ignored(device):
        raise ValueError("led needs a named hardware device")
    if spec is True:
        spec = {}
    if not isinstance(spec, dict):
        raise ValueError("led must be true or an object")
    led = {k: m.get(k) for k in ("type", "ch", "num")}
    led.update(on=127, off=0)
    led.update(spec)
    if led["type"] not in ("cc", "note"):
        raise ValueError("LED output must be cc or note")
    for k in ("ch", "num", "on", "off"):
        hi = 15 if k == "ch" else 127
        if type(led[k]) is not int or not 0 <= led[k] <= hi:
            raise ValueError(f"led.{k} must be an integer 0-{hi}")
    m["led"] = led


def check_devices(obj):
    result = {}
    if not isinstance(obj, dict):
        log("skipping devices: expected an object")
        return result
    for name, options in obj.items():
        init = options.get("init", []) if isinstance(options, dict) else None
        if (not isinstance(name, str) or not name.strip() or ignored(name)
                or not isinstance(init, list)):
            log("skipping invalid device or init list")
            continue
        messages = result[name] = []
        for item in init:
            data = sysex_bytes(item)
            if data is None:
                log(f"skipping invalid init SysEx for {name!a}")
            else:
                messages.append(data)
    return result


def _hardware(addr):
    if isinstance(addr, str) and re.fullmatch(r"[0-9]{1,3}:[0-9]{1,3}", addr):
        client, port = map(int, addr.split(":"))
        if 0 < client < 128 and port < 253 and client != 14:
            return client, port
    return None


CURVES = {"linear": list(range(128)),  # value / velocity curves, looked up per event
          "soft": [round(127 * (v / 127) ** 0.5) for v in range(128)],  # light touch, big result
          "hard": [round(127 * (v / 127) ** 2) for v in range(128)]}


def _int(v, lo, hi):
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def check_layer(m):
    """layer 0-7 (default 0); a layer switch needs layer_to 0-7, "next" or "prev"."""
    m.setdefault("layer", 0)
    if not _int(m["layer"], 0, 7):
        raise ValueError("layer must be a whole number 0-7")
    if m["action"] == "layer" and m["layer_to"] not in ("next", "prev") and not _int(m["layer_to"], 0, 7):
        raise ValueError('layer_to must be 0-7, "next" or "prev"')


def check_shape(m):
    if m.get("curve", "linear") not in CURVES:
        raise ValueError(f"curve must be one of {', '.join(CURVES)}")
    for k in ("pickup", "toggle", "relative"):
        if k in m and not isinstance(m[k], bool):
            raise ValueError(f"{k} must be true or false")


def check_macro(m):
    """press / release / long: lists of at most 32 steps; long_ms 100-5000 (default 500)."""
    if not any(m.get(k) for k in ("press", "release", "long")):
        raise ValueError("a macro needs steps")
    m.setdefault("long_ms", 500)
    if not _int(m["long_ms"], 100, 5000):
        raise ValueError("long_ms must be 100-5000")
    for k in ("press", "release", "long"):
        steps = m.setdefault(k, [])
        if not isinstance(steps, list) or len(steps) > 32:
            raise ValueError(f"{k} must be a list of at most 32 steps")
        for st in steps:
            if not isinstance(st, dict):
                raise ValueError("a macro step must be an object")
            if "wait" in st:
                if not _int(st["wait"], 0, 5000):
                    raise ValueError("wait must be 0-5000 ms")
                continue
            a = st.get("action")
            if a == "key":
                st["_keys"] = parse_keys(st["keys"])
            elif a == "cmd":
                if not isinstance(st.get("cmd"), str) or not st["cmd"]:
                    raise ValueError("a command step needs cmd text")
            elif a in ("midi", "osc"):
                if not _int(st.setdefault("value", 127), 0, 127):
                    raise ValueError("value must be 0-127")
                if a == "osc":
                    check_osc(st)
                elif st.get("to_type") not in ("cc", "note", "pc") or not _int(st.get("to_ch"), 0, 15) \
                        or not _int(st.get("to_num"), 0, 127):
                    raise ValueError("a MIDI step needs to_type cc/note/pc, to_ch 0-15, to_num 0-127")
            else:
                raise ValueError(f"unknown macro step {a!r} (key, cmd, midi, osc or wait)")


def check_thru(t):
    """{"devices": [...], "types": [...], "transpose": -24..24, "curve": ...} -> ready dict; {} when off or bad."""
    if not t:
        return {}
    try:
        devs, types = t.get("devices", []), t.get("types", list(TYPES))
        if not isinstance(devs, list) or not all(isinstance(d, str) for d in devs):
            raise ValueError("devices must be a list of names")
        if not isinstance(types, list) or not set(types) <= set(TYPES):
            raise ValueError(f"types must be a list of {', '.join(TYPES)}")
        if not _int(t.get("transpose", 0), -24, 24) or t.get("curve", "linear") not in CURVES:
            raise ValueError("transpose must be -24..24 and curve one of " + ", ".join(CURVES))
        return {"devices": set(devs), "types": set(types), "transpose": t.get("transpose", 0),
                "curve": CURVES[t.get("curve", "linear")]}
    except (AttributeError, TypeError, ValueError) as e:
        log(f"MIDI thru off: {e}")
        return {}


def running():
    """True while an engine holds the lock; the kernel drops it even if the engine is killed."""
    try:
        with open(LOCKFILE) as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def paused():
    """The editor touches PAUSEFILE every 2 s while it has focus; a crashed editor unpauses in 3 s."""
    try:
        return time.time() - os.stat(PAUSEFILE).st_mtime < 3
    except OSError:
        return False


class Keyboard:
    """Virtual keyboard on /dev/uinput: works on Wayland and X11 alike."""

    def __init__(self):
        self.fd = self._device(b"Miditwig Virtual Keyboard", set(KEYS.values()))
        self.mouse = None
        self.held = {}

    @staticmethod
    def _device(name, keys, axes=()):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, 0x40045564, 1)  # UI_SET_EVBIT EV_KEY
            for code in keys:
                fcntl.ioctl(fd, 0x40045565, code)  # UI_SET_KEYBIT
            if axes:
                fcntl.ioctl(fd, 0x40045564, 2)  # EV_REL
                for axis in axes:
                    fcntl.ioctl(fd, 0x40045566, axis)  # UI_SET_RELBIT
            fcntl.ioctl(fd, 0x405C5503, struct.pack("4H80sI", 6, 0, 0, 1, name, 0))
            fcntl.ioctl(fd, 0x5501)  # UI_DEV_CREATE
            return fd
        except BaseException:
            os.close(fd)
            raise

    def prepare(self, tokens):
        if any(isinstance(t, tuple) or 272 <= t <= 274 for t in tokens) and self.mouse is None:
            try:
                self.mouse = self._device(b"Miditwig Virtual Mouse", (272, 273, 274), (0, 1, 8, 6))
            except OSError as e:
                log(f"mouse mappings disabled: {e}")

    def emit(self, codes, down):
        # input_event: native timeval, type, code, signed value. End each with SYN_REPORT.
        for c in codes:
            if isinstance(c, tuple):
                _, axis, amount = c
                fd, event = self.mouse, (2, axis, amount)
            else:
                fd = self.mouse if 272 <= c <= 274 else self.fd
                event = (1, c, int(down))
            os.write(fd, struct.pack("llHHi", 0, 0, *event) + bytes(struct.calcsize("llHHi")))

    def press(self, codes, down):
        if any(isinstance(c, tuple) or 272 <= c <= 274 for c in codes) and self.mouse is None:
            return
        changed = []
        for c in (codes if down else reversed(codes)):
            if isinstance(c, tuple):
                if down:
                    changed.append(c)
                continue
            n = self.held.get(c, 0) + (1 if down else -1)
            if n <= 0:
                self.held.pop(c, None)
            else:
                self.held[c] = n
            if (down and n == 1) or (not down and n == 0):
                changed.append(c)
        if changed:
            self.emit(changed, down)

    def release_all(self):
        if self.held:
            self.emit(list(reversed(self.held)), False)
            self.held.clear()

    def tap(self, codes):
        self.press(codes, True)
        self.press(codes, False)


class MidiOut:
    def __init__(self, public=True):
        self.lib, self.seq = ctypes.CDLL("libasound.so.2"), ctypes.c_void_p()
        self.notes, self.connected, self.port = set(), set(), None
        if self.lib.snd_seq_open(ctypes.byref(self.seq), b"default", 1, 0) < 0:
            raise OSError("cannot open the ALSA sequencer")
        try:
            if self.lib.snd_seq_set_client_name(self.seq, b"Miditwig") < 0:
                raise OSError("cannot name ALSA client")
            create = self.lib.snd_seq_create_simple_port
            if public:
                self.port = create(self.seq, b"Miditwig Out", 0x21, 0x100002)
                if self.port < 0:
                    raise OSError("cannot create Miditwig Out")
            self.feedback = create(self.seq, b"Miditwig Feedback", 0, 0x100002)
            if self.feedback < 0:
                raise OSError("cannot create Miditwig Feedback")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _header(etype, flags, source, dest):
        # 0 type, 1 length flags, 2 tag, 3 direct queue, 4..11 unused timestamp,
        # 12 client (kernel fills), 13 source port, 14 destination client, 15 port.
        return struct.pack("4B8x4B", etype, flags, 0, 253, 0, source, *dest)

    def event(self, kind, ch, num, val, dest=None):
        if kind == "note":
            # 16..18 channel/note/velocity, 19 off velocity, 20..23 duration, 24..27 unused.
            # Feedback LEDs (e.g. Akai MIDImix) often ignore 0x80 Note Off and need Note On vel 0.
            etype, data = (6 if val or dest is not None else 7), struct.pack("3B9x", ch, num, val)
        else:
            # 16 channel, 17..19 reserved, 20..23 parameter, 24..27 signed value.
            etype = {"cc": 10, "pc": 11, "at": 12, "pb": 13}[kind]
            if kind == "pc":
                val = num
            elif kind == "pb":
                val = (val - 64) << 7
            data = struct.pack("B3xIi", ch, num if kind == "cc" else 0, val)
        if dest is None:
            return self._header(etype, 0, self.port, (254, 253)) + data
        return self._header(etype, 0, self.feedback, dest) + data

    def _output(self, event):
        rc = self.lib.snd_seq_event_output_direct(self.seq, ctypes.create_string_buffer(event, 28))
        return not isinstance(rc, int) or rc >= 0

    def send(self, kind, ch, num, val):
        if getattr(self, "port", 0) is None:
            return False
        if self._output(self.event(kind, ch, num, val)):
            if kind == "note":
                (self.notes.add if val else self.notes.discard)((ch, num))
            return True
        return False

    def release_all(self):
        for ch, num in list(self.notes):
            self.send("note", ch, num, 0)

    def _connect(self, addr):
        dest = _hardware(addr)
        if dest and addr not in self.connected:
            # seq_midi opens the rawmidi output in its port use callback.
            if self.lib.snd_seq_connect_to(self.seq, self.feedback, *dest) < 0:
                return None
            self.connected.add(addr)
        return dest

    def send_to(self, addr, kind, ch, num, val):
        dest = self._connect(addr)
        return bool(dest) and self._output(self.event(kind, ch, num, val, dest))

    def sysex(self, addr, data):
        if not _frame(data):
            return False
        dest = self._connect(addr)
        if not dest:
            return False
        payload = ctypes.create_string_buffer(data, len(data))
        # SYSEX, LENGTH_VARIABLE. Packed ext.len at 16, unaligned ext.ptr at 20.
        # Keep payload alive through the synchronous call. Pad the union on ILP32.
        ext = struct.pack("I", len(data)) + struct.pack("P", ctypes.addressof(payload))
        return self._output(self._header(130, 4, self.feedback, dest) + ext.ljust(12, b"\0"))

    def close(self):
        if self.seq is not None:
            try:
                self.release_all()
            finally:
                self.lib.snd_seq_close(self.seq)
                self.seq = None


class Engine:
    def __init__(self, kb=None, out=None, *, claims_file=None):
        # only the running daemon publishes claims; --check and the editor's checks must not overwrite them
        self.claims_file, self.published, self.claims_warned = claims_file, None, False
        self.osc_held = {}  # note buttons whose OSC 1 went out and whose 0 hasn't yet
        self.kb, self.out, self.proc, self.names, self.mtime = kb, out, None, {}, None
        self.maps, self.state, self.procs, self.pending = {}, {}, {}, {}
        self.layer, self.devices, self.thru, self.lit, self.inited, self.queue = 0, {}, {}, {}, set(), []
        self.holds, self.longs, self.seq, self.layer_mtime = {}, {}, 0, None  # held layer buttons, long-press timers
        self.picked = set()  # pickup controls that have caught up since the last layer switch

        self.toggles, self.remember = set(), None
        self.saved_state, self.next_save = (0, set()), 0

    def latched(self):
        return next(iter(self.holds.values()), self.layer)

    def reset(self, *, base=False):
        """Release transient input and retain only valid latched state."""
        self.release()
        self.layer = 0 if base else self.latched()
        self.holds.clear()
        self.state.clear()
        self.picked.clear()
        self.lit.clear()
        self.prune()
        self.publish_claims()

    def prune(self):
        if not any(key[1] == self.layer for key in self.maps):
            self.layer = 0
        self.toggles.intersection_update(key for key, m in self.maps.items()
                                         if m.get("toggle") and m["action"] != "layer")

    def restore_state(self):
        try:
            with open(STATEFILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not _int(data.get("version"), 1, 1):
                return
            if not _int(data.get("layer"), 0, 7) or not isinstance(data.get("toggles"), list):
                return
            keys = set()
            for row in data["toggles"]:
                if not (isinstance(row, list) and len(row) == 5 and isinstance(row[0], str)
                        and _int(row[1], 0, 7) and isinstance(row[2], str)
                        and _int(row[3], 0, 15) and _int(row[4], 0, 127)):
                    return
                keys.add(tuple(row))
            self.layer, self.toggles = data["layer"], keys
            self.saved_state = self.layer, keys.copy()
        except (OSError, ValueError, RecursionError):
            pass

    def save_state(self, force=False):
        if self.remember is None:
            return
        now = time.monotonic()
        if not force and now < self.next_save:
            return
        self.next_save = now + 1
        try:
            if not self.remember:
                if self.saved_state is not None:
                    try:
                        os.unlink(STATEFILE)
                    except FileNotFoundError:
                        pass
                    self.saved_state = None
                return
            layer = self.latched()
            if self.saved_state != (layer, self.toggles):
                write_json(STATEFILE, dict(version=1, layer=layer, toggles=sorted(self.toggles)), durable=False)
                self.saved_state = layer, self.toggles.copy()
        except OSError:
            pass

    def release(self):
        self.pending, self.queue, self.longs = {}, [], {}  # nothing queued runs after a pause, reload or unplug
        for m in self.osc_held.values():  # a held OSC button lets go too, like a held key
            send_osc(m["host"], m["port"], m["path"], self.shape(m, 0) / 127)
        self.osc_held = {}
        if self.kb:
            self.kb.release_all()
        if self.out:
            self.out.release_all()

    def load(self, path=None, *, persist=None):
        """Load the mappings; returns the problems found (empty when the file is fine)."""
        if persist is None:
            persist = path is None or path == CONFIG
        path = path or CONFIG
        try:
            self.mtime = os.stat(path).st_mtime
        except OSError:
            self.mtime = None
        try:
            with open(path) as f:
                cfg = json.load(f)
            maps = cfg.get("mappings", [])
            if not isinstance(maps, list):
                raise ValueError('"mappings" must be a list')
        except FileNotFoundError:
            cfg, maps = {}, []
        except (OSError, ValueError, AttributeError, RecursionError) as e:
            log(f"config not loaded, keeping the old one: {e}")
            return [str(e)]
        table, problems = {}, []
        for m in maps:
            try:
                if isinstance(m, dict):
                    for internal in ("_keys", "_up", "_down"):
                        m.pop(internal, None)
                missing = [k for k in ACTIONS[m["action"]] if m.get(k) in (None, "")]
                if missing:
                    raise ValueError(f"missing {', '.join(missing)}")
                if m["type"] not in TYPES:
                    raise ValueError(f"unknown type {m['type']!r}")
                for k, hi in (("ch", 15), ("num", 127), ("to_ch", 15), ("to_num", 127), ("min", 127), ("max", 127)):
                    if k in m and not (isinstance(m[k], int) and not isinstance(m[k], bool) and 0 <= m[k] <= hi):
                        raise ValueError(f"{k} must be a whole number 0-{hi}")
                if m["action"] == "cmd" and not isinstance(m["cmd"], str):
                    raise ValueError("cmd must be text")
                if m["action"] == "midi" and m["to_type"] not in ("cc", "note", "pc"):
                    raise ValueError(f"unknown to_type {m['to_type']!r}")
                check_layer(m)
                check_shape(m)
                if m["action"] == "macro":
                    check_macro(m)
                if m["action"] == "osc":
                    check_osc(m)
                if "led" in m:
                    if not m.get("device"):
                        raise ValueError("an LED needs a device, not 'any device'")
                    check_led(m)
                for k in ("keys", "up", "down"):
                    if m.get(k):
                        m["_" + k] = parse_keys(m[k])
                m["_key"] = (str(m.get("device", "")), m["layer"], m["type"], m["ch"], m["num"])
                table[m["_key"]] = m
            except (KeyError, ValueError, TypeError, AttributeError) as e:
                problems.append(f"skipping mapping {m}: {e}")
                log(problems[-1])
        self.release()
        if self.kb:  # the virtual mouse only exists when a mapping uses it
            for m in table.values():
                for toks in [m.get("_keys"), m.get("_up"), m.get("_down")] + \
                            [st.get("_keys") for k in ("press", "release", "long") for st in (m.get(k, ()) if m["action"] == "macro" else ())]:
                    if toks:
                        self.kb.prepare(toks)
        self.maps, self.state, self.procs, self.pending = table, {}, {}, {}
        self.layer, self.holds = self.latched(), {}
        self.picked.clear()
        if persist:
            first = self.remember is None
            self.remember = cfg.get("remember_state", True) is not False
            if first and self.remember:
                self.restore_state()
            elif not self.remember:
                self.save_state(force=True)
        self.prune()
        self.devices, self.thru = check_devices(cfg.get("devices", {})), check_thru(cfg.get("thru"))
        try:  # only layer requests written after this load count
            self.layer_mtime = os.stat(LAYERFILE).st_mtime
        except OSError:
            self.layer_mtime = None
        self.publish_claims()
        log(f"{len(table)} mappings loaded")
        self.show_leds()
        return problems

    def publish_claims(self):
        """Tell Amaterasu which controls act here now: this layer's and the base layer's (lookup falls back)."""
        if not self.claims_file:
            return
        controls = [dict(device=d, type=k, ch=c, num=n) for d, k, c, n in
                    sorted({(d, k, c, n) for d, layer, k, c, n in self.maps if layer in (self.layer, 0)})]
        if controls == self.published:
            return
        try:
            write_json(self.claims_file, dict(version=1, controls=controls), durable=False)
            self.published = controls
        except OSError as e:
            if not self.claims_warned:
                log(f"cannot write MIDI claims: {e}")
                self.claims_warned = True

    def lookup(self, addr, kind, ch, num):
        """This device before "any device", the current layer before the base layer."""
        dev, hw = self.names.get(addr, ""), int(addr.split(":")[0]) < 128  # "any" = hardware only: no DAW loops
        for layer in dict.fromkeys((self.layer, 0)):
            m = self.maps.get((dev, layer, kind, ch, num)) or (hw and self.maps.get(("", layer, kind, ch, num)))
            if m:
                return m
        return None

    def handle(self, addr, kind, ch, num, val):
        if self.echoed(addr, kind, ch, num, val):  # our own LED message coming back
            return
        ctl = (addr, kind, ch, num)
        last = self.state.get(ctl)
        self.state[ctl] = val
        on = (lambda v: v >= 64) if kind in ("cc", "pb", "at") else (lambda v: v > 0)
        pressed = on(val)
        edge = pressed != (last is not None and on(last))
        if kind == "pc":  # no release ever comes: every program change is one press
            edge = pressed = True
        if ctl in self.holds and edge and not pressed:  # a held layer button let go: back, even when paused
            order = list(self.holds)
            index = order.index(ctl)
            previous = self.holds.pop(ctl)
            if index + 1 < len(order):
                self.holds[order[index + 1]] = previous
                return
            return self.switch_layer(previous)
        m = self.lookup(addr, kind, ch, num)
        if paused():  # the editor has focus: a mapped key must not edit the editor
            return self.release()
        if not m:
            return self.forward(addr, kind, ch, num, val)
        a, k = m["action"], m["_key"]
        if m.get("toggle") and edge and pressed and a != "layer":
            self.toggles.symmetric_difference_update((k,))
        if a == "layer":
            if edge and pressed:
                self.layer_button(m, ctl, kind)
        elif a in ("key", "knob", "macro") and not self.kb:
            pass
        elif a == "key":
            if kind == "pc":
                self.kb.tap(m["_keys"])
            elif edge:
                self.kb.press(m["_keys"], pressed)  # held while the pad/button is held
        elif a == "knob":
            if m.get("relative"):  # two's-complement encoders: 1..63 up, 65..127 down; faster turn, more taps
                n = val if val < 64 else 128 - val
                for _ in range(n if n <= 8 else 1):  # big numbers: another encoding, one step
                    if val != 64:
                        self.kb.tap(m["_up"] if 0 < val < 64 else m["_down"])
            elif last is not None and val != last:
                self.kb.tap(m["_up"] if val > last else m["_down"])
        elif a == "cmd":
            if "{value}" in m["cmd"] or "{pct}" in m["cmd"]:
                v = self.follow(m, val, kind)
                if v is not None:
                    self.run(m, v)
            elif edge and pressed:
                self.run(m, val)
        elif a == "midi" and self.out:
            to = m["to_type"]
            if m.get("toggle") or to == "pc":
                v = self.shape(m, 127 if to == "pc" or k in self.toggles else 0) if edge and pressed else None
            elif to == "note":
                v = (self.shape(m, val) if pressed else 0) if edge or (pressed and kind == "note") else None
            else:
                v = self.follow(m, val, kind)
            if v is not None:
                self.out.send(to, m["to_ch"], m["to_num"], v)
        elif a == "osc":
            if m.get("toggle"):
                v = self.shape(m, 127 if k in self.toggles else 0) if edge and pressed else None
            elif kind in ("note", "pc"):  # a button: 1 / 0
                v = self.shape(m, 127 if pressed else 0) if edge else None
                if kind == "note" and edge:  # shortcut: a CC button can't be told from a fader, so only notes
                    if pressed:
                        self.osc_held[k] = m
                    else:
                        self.osc_held.pop(k, None)
            else:
                v = self.follow(m, val, kind)
            if v is not None:
                send_osc(m["host"], m["port"], m["path"], v / 127)
        elif a == "macro" and edge:
            self.macro(m, pressed, val)
        if "led" in m and edge:  # momentary LEDs follow the button, toggles and layers their state
            self.led(m, addr, self.led_state(m, pressed))

    def shape(self, m, val):
        """Curve, then range: min above max inverts."""
        lo, hi = m.get("min", 0), m.get("max", 127)
        return lo + round((hi - lo) * CURVES[m.get("curve", "linear")][val] / 127)

    def follow(self, m, val, kind):
        """Shaped value of a moving control, or None while pickup waits for it to reach the last sent value."""
        k, v = id(m), self.shape(m, val)
        if m.get("pickup") and kind in ("cc", "pb", "at") and k not in self.picked:
            sent, prev = self.state.get((k, "sent")), self.state.get((k, "pos"))
            self.state[(k, "pos")] = v
            if sent is not None and abs(v - sent) > 2 and not (prev is not None and (prev - sent) * (v - sent) < 0):
                return None  # not there yet (a fast move that jumps over it counts as reaching it)
            self.picked.add(k)
        self.state[(k, "sent")] = v
        return v

    def layer_button(self, m, ctl, kind):
        to = m["layer_to"]
        if to in ("next", "prev"):  # cycle through the layers that have mappings
            used = sorted({key[1] for key in self.maps} | {0})
            i = used.index(self.layer) if self.layer in used else 0
            n = used[(i + (1 if to == "next" else -1)) % len(used)]
        elif m.get("toggle") or kind == "pc":  # latch: press again to go back to the base layer
            n = 0 if self.layer == to else to
        else:  # hold: back to where we were on release
            self.holds[ctl] = self.layer
            n = to
        self.switch_layer(n)

    def macro(self, m, pressed, val):
        k = id(m)
        if pressed:
            if m["long"]:  # wait: a long press runs "long" instead of "press", never both
                self.longs[k] = True
                self.seq += 1
                heapq.heappush(self.queue, (time.monotonic() + m["long_ms"] / 1000, self.seq, {"_long": m}, val))
            else:
                self.schedule(m["press"], val)
        else:
            if self.longs.pop(k, False):  # let go before the long press fired: a short press
                self.schedule(m["press"], val)
            self.schedule(m["release"], val)

    def schedule(self, steps, val):
        t = time.monotonic()
        for st in steps:
            if "wait" in st:
                t += st["wait"] / 1000
            else:
                self.seq += 1
                heapq.heappush(self.queue, (t, self.seq, st, val))
        self.due()

    def step(self, st, val):
        """One macro step. Keys are tapped (down and up together) so nothing is held during a wait."""
        if "_long" in st:
            m = st["_long"]
            if self.longs.get(id(m)):
                self.longs[id(m)] = False
                self.schedule(m["long"], val)
            return
        a = st["action"]
        if a == "key" and self.kb:
            self.kb.tap(st["_keys"])
        elif a == "cmd":
            self.run(st, val)
        elif a == "midi" and self.out:
            self.out.send(st["to_type"], st["to_ch"], st["to_num"], st["value"])
            if st["to_type"] == "note" and st["value"]:
                self.out.send("note", st["to_ch"], st["to_num"], 0)
        elif a == "osc":
            send_osc(st["host"], st["port"], st["path"], st["value"] / 127)

    # ---- LEDs (Codex)
    def led(self, m, addr, on):
        if not self.out or "led" not in m or not _hardware(addr):
            return
        spec = m["led"]
        key = (addr, spec["type"], spec["ch"], spec["num"])
        self._light(key, spec["on" if on else "off"], spec["off"])

    def _light(self, key, value, off):
        previous = self.lit.get(key)
        if previous and previous[0] == value:
            self.lit[key] = value, previous[1], off
        elif self.out.send_to(*key, value) is not False:
            self.lit[key] = value, time.monotonic(), off

    def show_leds(self):
        if not self.out:
            return
        active = {}
        for layer in dict.fromkeys((0, self.layer)):
            for (name, bank, kind, ch, num), m in self.maps.items():
                if bank == layer:
                    active[name, kind, ch, num] = m
        targets = {}
        for addr, name in self.names.items():
            if not _hardware(addr):
                continue
            for (device, *_), m in active.items():
                if name == device and "led" in m:
                    s = m["led"]
                    key = addr, s["type"], s["ch"], s["num"]
                    if key not in targets or m.get("layer", 0) == self.layer:
                        targets[key] = m
        for key, (_, _, off) in list(self.lit.items()):
            if key not in targets and key[0] in self.names:
                self._light(key, off, off)
        for key, m in targets.items():
            self.led(m, key[0], self.led_state(m))

    def leds_off(self):
        if self.out:
            for key, (_, _, off) in list(self.lit.items()):
                if key[0] in self.names:
                    self._light(key, off, off)

    def echoed(self, addr, kind, ch, num, val):
        if val < (64 if kind in ("cc", "pb", "at") else 1):
            return False
        last = self.lit.get((addr, kind, ch, num))
        return bool(last and val == last[0] and time.monotonic() - last[1] < 0.05)

    # ---- runtime (Claude)
    def led_state(self, m, pressed=False):
        """Should m's LED be lit: its layer is active, it is toggled on, or (momentary) it is held."""
        if m["action"] == "layer" and m["layer_to"] not in ("next", "prev"):
            return self.layer == m["layer_to"]
        if m.get("toggle"):
            return m["_key"] in self.toggles
        return pressed

    def switch_layer(self, n):
        """Release everything held (keys, notes, macros), then make layer n current and show its LEDs."""
        self.release()
        self.picked.clear()  # faders may have moved for the other layer: pick up again
        if n != self.layer:
            log(f"layer {n}")
        self.layer = n
        self.publish_claims()
        self.show_leds()

    def due(self):
        """Run the macro steps whose time has come; a pause drops the rest."""
        if not self.queue:
            return
        if paused():
            return self.release()
        now = time.monotonic()
        while self.queue and self.queue[0][0] <= now:
            _, _, st, val = heapq.heappop(self.queue)
            self.step(st, val)

    def forward(self, addr, kind, ch, num, val):
        """MIDI thru: an unmapped event from a listed hardware device goes out on Miditwig Out."""
        t = self.thru
        if not t or not self.out or kind not in t["types"] or int(addr.split(":")[0]) >= 128 \
                or self.names.get(addr) not in t["devices"]:
            return
        if kind == "note":
            num += t["transpose"]
            if not 0 <= num <= 127:
                return
            if val:
                val = max(1, t["curve"][val])
        self.out.send(kind, ch, num, val)

    def run(self, m, val):
        live = "{value}" in m["cmd"] or "{pct}" in m["cmd"]
        p = self.procs.get(id(m))
        if live and p and p.poll() is None:
            self.pending[id(m)] = (m, val)  # still busy: only the newest value runs next, so faders never lag
            return
        self.pending.pop(id(m), None)
        cmd = m["cmd"].replace("{value}", str(val)).replace("{pct}", str(val * 100 // 127))
        try:
            self.procs[id(m)] = subprocess.Popen(cmd, shell=True, start_new_session=True, stdin=subprocess.DEVNULL)
        except (OSError, ValueError) as e:  # ValueError: a NUL byte in the command
            log(f"command failed: {e}")

    def flush(self):
        for k, (m, val) in list(self.pending.items()):
            if k not in self.procs or self.procs[k].poll() is not None:
                del self.pending[k]
                self.run(m, val)

    def spawn(self):
        ports = sources()
        current = {a: c for a, c, _ in ports}
        same = {a for a in current if current[a] == self.names.get(a)}
        self.inited.intersection_update(same)
        self.lit = {k: v for k, v in self.lit.items() if k[0] in same}
        if isinstance(self.out, MidiOut):
            self.out.connected.intersection_update(same)
        self.names = current
        # 0:1 is System:Announce, so hotplug shows up in the same stream.
        self.proc = subprocess.Popen(["aseqdump", "-p", ",".join(["0:1", *self.names])], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})
        log("listening to " + (", ".join(f"{c} [{a}]" for a, c, _ in ports) or "nothing yet, plug in a device"))
        if {a: c for a, c, _ in sources()} != current:
            self.stop()
            return
        if self.out:
            for addr, name in current.items():
                if _hardware(addr) and addr not in self.inited and name in self.devices:
                    self.inited.add(addr)
                    for data in self.devices[name]:
                        if self.out.sysex(addr, data) is False:
                            log(f"init failed for {addr}")
                            break

    def loop(self):
        buf = b""
        while True:
            if not self.proc:
                while not self.proc:
                    self.spawn()
                self.show_leds()
            fd = self.proc.stdout.fileno()
            wait = max(0.0, min(0.5, self.queue[0][0] - time.monotonic())) if self.queue else 0.02 if self.pending else 0.5
            if select.select([fd], [], [], wait)[0]:
                chunk = os.read(fd, 65536)
                if not chunk:  # aseqdump died (device vanished mid-connect): retry
                    self.reset()
                    self.proc.wait()
                    self.proc, buf = None, b""
                    time.sleep(0.5)
                    continue
                *lines, buf = (buf + chunk).split(b"\n")
                for line in lines:
                    ev = parse_line(line.decode(errors="replace"))
                    if not ev:
                        continue
                    if ev[1] != "port":
                        self.handle(*ev)
                    elif (ev[4] and ev[0] in self.names) or {a for a, _, _ in sources()} != set(self.names):
                        if ev[4]:  # it left: if the same address comes back, connect and init it again
                            self.inited.discard(ev[0])
                            if isinstance(self.out, MidiOut):
                                self.out.connected.discard(ev[0])
                        self.reset()  # a device came or went, maybe while a key was held
                        self.stop()
                        buf = b""
                        break
            self.tick()
            self.flush()
            self.due()

    def tick(self):
        """Process file requests and coalesce state changes."""
        if os.path.exists(STOPFILE):
            os.unlink(STOPFILE)
            sys.exit(0)
        try:
            mtime = os.stat(CONFIG).st_mtime
        except OSError:
            mtime = None
        if mtime != self.mtime:
            self.load()
        try:  # a script (or a future window watcher) asks for a layer by writing its number
            lm = os.stat(LAYERFILE).st_mtime
        except OSError:
            lm = None
        if lm != self.layer_mtime:
            self.layer_mtime = lm
            try:
                with open(LAYERFILE) as f:
                    n = int(f.read().strip())
                if 0 <= n <= 7 and n != self.layer:
                    self.switch_layer(n)
            except (OSError, ValueError):
                pass
        if os.path.exists(RESETFILE):
            try:
                os.unlink(RESETFILE)
            except OSError:
                pass
            else:
                self.reset(base=True)
                self.toggles.clear()
                self.show_leds()
        if paused():
            self.release()
        self.save_state()

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait()
            self.proc = None


def main():
    if "--check" in sys.argv:  # validate the config, e.g. after editing it over ssh
        problems = Engine().load(persist=False)
        print("config OK" if not problems else f"{len(problems)} problem(s), see above")
        sys.exit(1 if problems else 0)
    if not shutil.which("aseqdump"):
        sys.exit("miditwig: aseqdump not found, install alsa-utils")
    os.makedirs(RUNTIME, mode=0o700, exist_ok=True)
    lock = open(LOCKFILE, "a+")
    for attempt in range(10):  # the editor, `miditwig status` and Amaterasu probe it with a brief shared lock
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held for life: single instance + "running" flag
            break
        except BlockingIOError:
            if attempt == 9:
                sys.exit("miditwig: engine already running")
            time.sleep(0.05)
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()
    if os.path.exists(STOPFILE):
        os.unlink(STOPFILE)  # stale request from before this start
    try:
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    except OSError as e:
        print(f"miditwig: {e}", file=sys.stderr)
    kb = out = None
    try:
        kb = Keyboard()
    except OSError as e:
        log(f"keystrokes disabled, /dev/uinput: {e.strerror or e} (run install.sh to fix permissions)")
    try:
        out = MidiOut()
    except OSError as e:
        log(f"MIDI out disabled: {e}")
    eng = Engine(kb, out, claims_file=CLAIMSFILE)
    signal.signal(signal.SIGHUP, lambda *_: setattr(eng, "mtime", -1))  # systemctl reload: next tick reloads
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        eng.load()
        eng.loop()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            eng.release()
            eng.save_state(force=True)
        finally:
            try:
                eng.leds_off()
            finally:
                try:
                    if out:
                        out.close()
                finally:
                    try:
                        os.unlink(CLAIMSFILE)  # tidy only: Amaterasu also checks our lock, so a crash is fine too
                    except OSError:
                        pass
                    eng.stop()


if __name__ == "__main__":
    main()
