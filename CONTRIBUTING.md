# Contributing to Miditwig

Thanks for helping. Contributions are accepted under GPL-3.0-or-later (see [LICENSE](LICENSE)).

## Add a controller profile

1. Read the format in [miditwig/profiles/README.md](miditwig/profiles/README.md).
2. Add a JSON file under `miditwig/profiles/` with the controller's factory MIDI assignments.
   **Edit → Export device layout as profile…** in the editor gives you a starting point.
3. Open the editor with the controller connected, check the drawing in both themes, and move every
   control: each one should light up on the panel, not below it. Controls must stay inside `size`
   and must not overlap.

Profiles describe layout and MIDI only. Don't add vendor logos or copied vendor artwork; Miditwig
draws the panel itself.

## Code rules

- `miditwig/engine.py` stays Python stdlib only and small (target < 20 MB RSS). Nothing heavy in the
  event path. MIDI input stays on `aseqdump`.
- Editor and engine talk through files in `$XDG_RUNTIME_DIR`, never PIDs or signals, so Flatpak keeps working.
- Never listen to Miditwig's own ports, `Midi Through` or `aseqdump`. "Any device" mappings match
  hardware clients only, so a DAW echoing **Miditwig Out** back can't loop.
- Release held keys on reload, pause, unplug and exit. A stuck modifier is the worst bug this app can have.
- The UI stays monochrome; only hardware LEDs keep their colour.
- `config.json` is the user's own file: validate it, skip bad mappings, never crash the daemon.

## Bug reports

Open an issue at <https://github.com/Akame-Lucy/Miditwig/issues> with:

- the output of `miditwigd --check` and `aseqdump -l`;
- your distro, desktop (Wayland or X11) and how you installed Miditwig.
