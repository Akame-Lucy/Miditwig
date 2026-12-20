# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Akame Lucy
"""The `miditwig` command: opens the editor, or runs one of the commands in HELP. Stdlib only."""
import os, shutil, subprocess, sys, time

from miditwig import CODENAME, __version__, engine, update

HERE = os.path.dirname(os.path.abspath(__file__))
FLATPAK = bool(os.environ.get("FLATPAK_ID"))
UNIT = os.path.join(os.path.dirname(os.path.dirname(engine.CONFIG)), "systemd", "user", "miditwig.service")  # headless only

HELP = f"""Usage: miditwig [command]

Without a command, opens the editor.

Commands:
  help                  show this help (also -h, --help)
  version               show the version (also -V, --version)
  update                install the newest release, or say how to get it
  update --check        only check whether a newer release exists
  update --yes          install without asking
  status                show whether the engine runs, and where its files are
  start, stop, restart  start or stop the engine
  check                 check config.json for mistakes
  reset                 release held keys, turn toggles off, go back to layer 0
  layer N               switch to layer N (0-7)
  log                   show the end of the engine log

More in `man miditwig` and at https://github.com/{update.REPO}"""


def engine_cmd():
    if FLATPAK:
        return ["miditwigd"]
    exe = shutil.which("miditwigd")
    return [exe] if exe else [sys.executable, os.path.join(HERE, "engine.py")]


def start_engine():
    if engine.running():
        return
    if FLATPAK:  # a new sandbox instance, so the engine outlives this window
        subprocess.Popen(["flatpak-spawn"] + engine_cmd())
    elif os.path.exists(UNIT):
        subprocess.run(["systemctl", "--user", "start", "miditwig"])
    else:
        subprocess.Popen(engine_cmd(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def request(path, text=""):
    """Leave a request file for the engine (see AGENTS.md: editor and engine talk through files)."""
    os.makedirs(engine.RUNTIME, mode=0o700, exist_ok=True)
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)  # whole or not at all: the engine must never read an empty layer file


def wait(want_running, seconds=3.0):
    end = time.monotonic() + seconds
    while engine.running() != want_running and time.monotonic() < end:
        time.sleep(0.1)
    return engine.running() == want_running


def cmd_help(args):
    print(HELP)
    return 0


def cmd_version(args):
    print(f"Miditwig {__version__} “{CODENAME}”")
    return 0


def cmd_status(args):
    on = engine.running()
    how = {"script": "install.sh", "flatpak": "Flatpak", "package": "a distro package", "pip": "pip or a source folder"}
    print(f"Miditwig {__version__} “{CODENAME}”, installed with {how[update.install_kind()]}")
    print(f"Engine:  {'running' if on else 'not running'}")
    print(f"Config:  {engine.CONFIG}")
    print(f"Log:     {engine.LOGFILE}")
    return 0 if on else 1


def cmd_start(args):
    if engine.running():
        print("The engine is already running.")
        return 0
    start_engine()
    if wait(True):
        print("Engine started.")
        return 0
    print("The engine did not start. See `miditwig log`.", file=sys.stderr)
    return 1


def cmd_stop(args):
    if not engine.running():
        print("The engine is not running.")
        return 0
    request(engine.STOPFILE)  # the engine releases held keys and exits within half a second
    if wait(False):
        print("Engine stopped.")
        return 0
    print("The engine did not stop.", file=sys.stderr)
    return 1


def cmd_restart(args):
    return cmd_stop(args) or cmd_start(args)


def cmd_check(args):
    return subprocess.call(engine_cmd() + ["--check"])


def cmd_reset(args):
    request(engine.RESETFILE)
    print("Reset sent." if engine.running() else "The engine is not running; the reset applies when it starts.")
    return 0


def cmd_layer(args):
    if len(args) != 1 or args[0] not in [str(n) for n in range(8)]:
        print("Usage: miditwig layer N   (N is 0-7)", file=sys.stderr)
        return 2
    if not engine.running():
        print("The engine is not running.", file=sys.stderr)
        return 1
    request(engine.LAYERFILE, args[0])
    print(f"Layer {args[0]}.")
    return 0


def cmd_log(args):
    try:
        with open(engine.LOGFILE, errors="replace") as f:
            print("".join(f.readlines()[-40:]), end="")
    except FileNotFoundError:
        print(f"No engine log yet ({engine.LOGFILE}).")
    return 0


def cmd_update(args):
    unknown = [a for a in args if a not in ("--check", "--yes")]
    if unknown:
        print(f"miditwig update: unknown option {unknown[0]}", file=sys.stderr)
        return 2
    kind = update.install_kind()
    print(f"You have Miditwig {__version__} “{CODENAME}”. Checking GitHub…", flush=True)
    release = update.latest()
    if release is None:
        print("Couldn't reach GitHub. Try again later.", file=sys.stderr)
        return 1
    if not update.newer(release.version):
        print("You have the latest version.")
        return 0
    print(f"Miditwig {release.version} is available: {release.url}")
    if kind != "script":
        print(update.how_to_update(kind))
        return 0
    if "--check" in args:
        print("Run `miditwig update` to install it.")
        return 0
    if "--yes" not in args:
        if not sys.stdin.isatty():
            print("Run `miditwig update --yes` to install it without a question.", file=sys.stderr)
            return 1
        if input(f"Install Miditwig {release.version} now? [y/N] ").strip().lower() not in ("y", "yes"):
            return 0
    code = update.install(release, "headless" if os.path.exists(UNIT) else "desktop")
    if code == 0:
        print(f"Updated to Miditwig {release.version}. If the editor is open, close and reopen it.")
    return code


COMMANDS = {"help": cmd_help, "-h": cmd_help, "--help": cmd_help, "version": cmd_version, "-V": cmd_version,
            "--version": cmd_version, "update": cmd_update, "status": cmd_status, "start": cmd_start,
            "stop": cmd_stop, "restart": cmd_restart, "check": cmd_check, "reset": cmd_reset,
            "layer": cmd_layer, "log": cmd_log}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        try:
            from miditwig import gui
        except ImportError as e:
            print(f"miditwig: the editor needs PySide6 ({e}). See `miditwig help` for the other commands.",
                  file=sys.stderr)
            return 1
        return gui.main()
    fn = COMMANDS.get(args[0])
    if fn is None:
        print(f"miditwig: unknown command '{args[0]}'. Run `miditwig help`.", file=sys.stderr)
        return 2
    try:
        return fn(args[1:])
    except (KeyboardInterrupt, EOFError):  # Ctrl-C, or Ctrl-D at the update question
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
