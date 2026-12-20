# Controller profiles

A profile tells Miditwig what a controller looks like and which MIDI each control sends, so the
editor can draw it. Any device without a profile still works: Miditwig builds its model from the
controls you touch. **Edit → Export device layout as profile…** saves that model in this format.

Put your own profiles in `~/.config/miditwig/profiles/*.json` (they override built-ins), or send
a pull request adding one here.

```json
{
  "name": "nanoKONTROL", "maker": "Korg",
  "match": ["nanoKONTROL"],          // parts of the ALSA client name (see the Devices tab)
  "note": "Factory scene 1, channel 1.",
  "size": [23.8, 8.8],               // width, height in layout units (1 unit ≈ 1 cm works well)
  "led": "#ff3b2f",                  // colour of lit buttons/pads (optional)
  "led_colors": {"Red": 5, "Green": 21},   // LED values by name, for RGB pads (optional)
  "led_init": ["F0 ... F7"],         // SysEx mode switch LED feedback needs (optional)
  "controls": [
    {"kind": "knob", "type": "cc", "ch": 0, "num": 14, "count": 9, "dx": 2.0,
     "name": "Knob {n}", "x": 5.95, "y": 0.75, "w": 1.3, "h": 1.3},
    {"kind": "fader", "nums": [2, 3, 4, 5, 6, 8, 9, 12, 13], "dx": 2.0, "name": "Slider {n}",
     "x": 6.65, "y": 2.6, "w": 0.64, "h": 5.3},
    {"kind": "button", "type": "note", "num": 8, "count": 8, "dx": 2.0, "led": {"num": 0, "on": 1},
     "name": "Button {n}", "x": 6.0, "y": 1.0, "w": 1.0, "h": 0.8},
    {"kind": "keys", "ch": 0, "first": 48, "count": 25, "x": 3.2, "y": 1.0, "w": 20.0, "h": 4.9}
  ],
  "labels": [["TRANSPORT", 0.8, 4.85, "left"]],   // printed text: text, x, y, left|center
  "lines": [[5.5, 0.55, 5.5, 8.35]]                // printed lines
}
```

- `kind`: `knob` (with end stops), `encoder` (endless), `fader`, `button`, `pad`, `wheel`
  (pitch/mod wheel), `strip` (touch strip), or `keys` (a keyboard from note `first`, `count` keys).
- `type`: `cc` (default), `note`, `pc` or `pb`; `ch` is the MIDI channel minus one (0–15).
- `count` repeats a control `dx`/`dy` apart with `num` going up by `step` (default 1); `nums` lists
  numbers that don't run in order. `{n}` in `name` or `glyph` counts 1, 2, …
- `led` on a control (the panel-level `led` above is only the drawing colour) says the control has
  an LED Miditwig can drive. New mappings on it get LED feedback on by default.
  - `"led": true`: the same `type`, `ch` and `num` as the control, on 127, off 0.
  - `"led": {"type", "ch", "num", "on", "off"}`: any field left out comes from the control (or 127/0).
    Only `cc` and `note` LEDs work, on the same port the control sends on; LEDs that need SysEx or
    another port get no `led`.
  - In a repeated control (`count`, `nums`, `keys`) every copy's LED `num` keeps the first copy's
    offset, so `"led": true` always matches the copy's own `num`.
  - A bad `led` is skipped with a message; the control still loads.
- `led_colors`: names for the LED values of RGB pads, shown as menus instead of numbers. "Off" (0)
  is always offered, and a saved value that isn't listed shows as its number.
- `led_init`: SysEx the device needs before it accepts LED messages. The editor offers to send it
  and to store it in the config's `devices` init. It must not write the device's memory, and must
  not change what the controls send unless the profile already describes that mode.
- Only add LED data the maker's MIDI document confirms, and cite it in `note`.
- `decor`: parts that send no MIDI in the factory setup (octave buttons, shift, a volume knob),
  same fields as a control minus the MIDI ones. They are drawn but can't be selected.
- `screens`: `[x, y, w, h]` displays on the panel.
- `ignore`: `[type, ch, num]` messages the device sends that aren't controls of their own (the LSB
  half of a 14-bit fader, a jog wheel's touch note), so they don't show up as unknown controls.
- Controls must not overlap and must stay inside `size`. Keep the top-left corner (about 8 × 0.9
  units) free: the device name is printed there.
- Controls the profile doesn't list (another scene, a changed channel) still appear, below the panel.
- The built-in profiles follow each maker's factory defaults. If you changed your controller with
  its vendor editor, export your own layout instead.

(Comments above are for reading only; JSON files can't contain them.)
