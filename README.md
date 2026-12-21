<p align="center"><img src="miditwig/assets/miditwig.svg" width="96" alt=""></p>

# Miditwig

By [Akame Lucy](https://github.com/Akame-Lucy).

Miditwig is free. Official downloads are only on [GitHub Releases](https://github.com/Akame-Lucy/Miditwig/releases). If someone sold you Miditwig itself, ask for a refund and [tell us](https://github.com/Akame-Lucy/Miditwig/discussions).

Editor and mapping engine for USB-MIDI controllers on Linux. Your controller appears as a 2.5D
model you can click: knobs turn, faders slide and buttons light up as you play. Every control can be
mapped to:

| Assign type | What it does |
|---|---|
| Keystroke | Holds a key combo while the button or pad is held (`ctrl+shift+m`, `f13`–`f24`, `playpause`), or a mouse button, wheel or pointer move |
| Knob / fader → keys | One key or mouse step per notch up or down, for absolute knobs and endless encoders |
| Command | Runs a shell command; `{value}` (0–127) / `{pct}` (0–100) make it follow the control. Presets included |
| MIDI out | Remaps to a CC, note or program change on the ALSA port **Miditwig Out**, momentary or toggle |
| Layer switch | Goes to layer 0–7, or the next or previous layer, in **Hold** or **Latch** mode |
| Macro | Runs up to 32 steps **On press**, **On release** or **On long press**: key tap, command, MIDI, OSC or wait (up to 5000 ms) |
| OSC | Sends one float over UDP to an IP address, port and path, momentary or toggle |

Keystrokes and mouse actions go through `/dev/uinput`, so they work on KDE Plasma and GNOME under
Wayland as well as on X11.

![Editor, dark theme](data/screenshots/editor-dark.png)

## Features

- **Layers (0–7):** switch from the layer bar in the editor (double-click to rename), with **Layer switch**
  buttons, with `miditwig layer N`, or by writing `0`–`7` to `$XDG_RUNTIME_DIR/miditwig.layer`.
- **LED feedback:** mappings tied to a device can light the controller's LEDs over the private
  **Miditwig Feedback** port. On controls whose profile lists an LED, a new mapping starts with LED
  feedback on; RGB pads offer colour names. If the controller needs a mode switch for its LEDs, the
  editor asks once before sending it.
- **Device init SysEx:** hex SysEx (`F0 … F7`) from `devices.<name>.init` in `config.json` is sent
  whenever that device connects.
- **Value shaping:** **Min value** and **Max value** (min above max inverts), **Curve** (Linear, Soft,
  Hard) and **Pickup (soft takeover)** for Command, MIDI out and OSC.
- **MIDI thru:** forwards the controls you haven't mapped (note, CC, program change, pitch bend, channel
  aftertouch) to **Miditwig Out**, with transpose (±24 semitones) and a velocity curve.
- **nanoKONTROL2 LED mode:** **Set nanoKONTROL2 LEDs to External…** backs up the current scene to
  `~/.config/miditwig/nanoKONTROL2-backup.syx`, then switches the LEDs to External so Miditwig can
  drive them.

## Controllers

Built-in profiles draw each controller from its real layout and factory MIDI assignments:

| Maker | Profiles |
|---|---|
| Korg | nanoKONTROL2, Keystage-49, Keystage-61, microKEY-25, microKEY-37, microKEY-61, microKEY2-37, microKEY2-49, microKEY2-61, nanoKEY Fold, nanoKEY Studio, nanoKEY2, nanoKONTROL Studio, nanoKONTROL, nanoPAD2, padKONTROL |
| Novation | FLkey 37, FLkey 49, FLkey 61, FLkey Mini, Launch Control XL 3, Launch Control XL, Launch Control, Launchkey Mini MK2, Launchkey Mini MK3, Launchkey Mini 25 MK4, Launchkey Mini 37 MK4, Launchkey 25 MK3, Launchkey 37 MK3, Launchkey 49 MK3, Launchkey 61 MK3, Launchkey 25 MK4, Launchkey 37 MK4, Launchkey 49 MK4, Launchkey 61 MK4, Launchkey 88 MK4, Launchpad Mini MK3, Launchpad MK2, Launchpad Pro MK3, Launchpad X |
| Akai | APC Key 25 mk2, APC mini mk2, APC mini, APC40 mkII, Fire, LPD8 mk2, LPD8, LPK25, MIDImix, MPD218, MPD226, MPD232, MPK mini IV, MPK mini mk2, MPK mini mk3, MPK mini Play mk3, MPK mini Plus, MPK225, MPK249, MPK261 |
| Arturia | BeatStep Pro, BeatStep, KeyLab 49 mk3, KeyLab 49 mkII, KeyLab 61 mk3, KeyLab 61 mkII, KeyLab 88 mk3, KeyLab 88 mkII, KeyLab Essential 49 mk3, KeyLab Essential 49, KeyLab Essential 61 mk3, KeyLab Essential 61, KeyLab Essential 88, KeyStep 37, KeyStep Pro, KeyStep, MiniLab 3, MiniLab mkII |
| Native Instruments | Komplete Kontrol A25, Komplete Kontrol M32 |
| Behringer | BCF2000, BCR2000, X-TOUCH COMPACT, X-TOUCH MINI |
| M-Audio | Keystation 49 MK3, Keystation 61 MK3, Keystation 88 MK3, Keystation Mini 32 MK3, Oxygen Pro 49, Oxygen Pro 61 |
| Roland | A-49 |
| Nektar | Impact GX49, Impact GX61, Impact LX25+, Impact LX49+, Impact LX61+, Impact LX88+, SE49 |
| DJ controllers | Hercules DJControl Starlight, Numark Mixtrack Pro FX, Pioneer DJ DDJ-200 |
| Others | Ableton Push 2, Alesis Q49 MKII, Faderfox EC4, iCON Platform M+, Keith McMillen QuNexus, midiplus AKM320 |

- **Any other class-compliant controller from any maker:** move its controls and Miditwig builds a
  model with knobs, faders, buttons, pads and a keyboard. You choose how each control is drawn
  (**Shown as**), and the model is saved per device. **Edit → Export device layout as profile…**
  turns it into a profile you can share. The format is described in
  [miditwig/profiles/README.md](miditwig/profiles/README.md).
- The dark theme shows the light edition of a controller and the light theme the dark one, so the
  device always stands out from the window.

No driver is needed: Linux runs USB-MIDI devices with the built-in `snd-usb-audio` driver.
Miditwig reads MIDI with `aseqdump` (from `alsa-utils`).

## Install

Miditwig is published on GitHub only for now. Clone it, or download the source of the
[latest release](https://github.com/Akame-Lucy/Miditwig/releases/latest), then:

```bash
git clone https://github.com/Akame-Lucy/Miditwig.git
cd Miditwig
./install.sh               # desktop: editor + engine that starts at login
./install.sh --headless    # dedicated machine without a screen: engine only
./install.sh --uninstall   # remove (your mappings stay)
```

`install.sh` needs `python3` and `alsa-utils`, and offers to fetch PySide6 if your distro doesn't
have it. It sets up keystroke access itself.

Version numbers: a new major version (1.x, 2.x) gets a name, a minor one adds features, a patch
one fixes bugs. Miditwig 1 is called **Cake**.

Each release also carries a Python wheel and source package with `SHA256SUMS`; check a download with
`sha256sum -c SHA256SUMS --ignore-missing`.

## Use

- **Devices:** connected MIDI devices with port, driver, USB ID and connection.
- **Editor:** pick a layer, click a control or just move it, then pick an assign type on the right.
  Changes reach the engine within half a second. While the editor has focus the engine pauses its
  actions, so a mapped key can't edit the editor itself.
- **Monitor:** live MIDI events, with pause and clear.
- **Setup:** engine status, start at login, permission checks, headless setup and MIDI thru.
- **View → Theme:** follow the system, or force light or dark.

Mappings are stored in `~/.config/miditwig/config.json`. After editing it by hand, check it with
`miditwig check`.

### Commands

`miditwig` on its own opens the editor. It also takes commands, handy in a terminal or over ssh:

| Command | What it does |
|---|---|
| `miditwig help` | Lists the commands; `man miditwig` has more |
| `miditwig version` | Shows the version |
| `miditwig update` | Installs the newest release, or says how to get it |
| `miditwig status` | Shows whether the engine runs, and where its files are |
| `miditwig start`, `stop`, `restart` | Starts or stops the engine |
| `miditwig check` | Checks `config.json` for mistakes |
| `miditwig reset` | Releases held keys, turns toggles off and goes back to layer 0 |
| `miditwig layer N` | Switches to layer N (0–7) |
| `miditwig log` | Shows the end of the engine log |

### Updates

When a new release is out, the editor says so in a popup. **Close** hides it until the next day,
**Remind me in a week** for seven days. **Help → Check for updates…** checks right away.

`miditwig update` downloads the new release, checks it against the release's `SHA256SUMS`, asks,
and installs it with its own `install.sh`. This works for installs made with `install.sh`; Flatpak
and distro packages update through your software centre or package manager, as usual.

### With Amaterasu (live visuals)

Amaterasu takes OSC on `127.0.0.1:7000` and knows many controllers. Select your controller in the
editor, pick a layer and press **Amaterasu preset** (or **Edit → Map this device to Amaterasu…**).
Miditwig asks Amaterasu how it uses that controller, then maps each control to do the same thing
over OSC. Only those controls change, and a backup is saved first. Each one is an ordinary OSC
assignment you can change afterwards. If Amaterasu doesn't know the controller, map controls one at
a time: choose OSC, then **Insert an Amaterasu target…**.

Both apps can listen to the same controller. While the Miditwig engine runs, a control mapped in
Miditwig on the current layer (or on layer 0) acts in Miditwig only; Amaterasu handles the rest and
keeps lighting the controller. Miditwig never listens to Amaterasu's own MIDI ports. The preset
needs Amaterasu installed outside a sandbox; the Miditwig Flatpak can't reach it.

### Saving, backups and reset

The editor saves changes automatically. Every file is written whole or not at all, so a crash or
power cut leaves the old version or the new one, never half of one.

**File → Back up now…** saves your mappings and your own device profiles in one JSON file.
**File → Restore backup…** lists the automatic backups and can also restore a file from elsewhere.
Restoring replaces the mappings and adds or overwrites the profiles in the backup; other profiles
stay. Only restore files you trust, since mappings can run shell commands.

Miditwig keeps the ten newest automatic backups, made before the first save of each editor session
and before every import, restore or clear. A backup identical to the newest one is skipped.

**Edit → Clear all assignments of this device** clears the selected device on the current layer.
**Edit → Clear all mappings** clears every device and layer, and keeps layouts, layer names,
device setup and MIDI thru.

Toggles and the latched layer survive edits and reconnects, and with **Edit → Remember toggles
and layer after restart** (on by default) also restarts. Restoring them only updates the LEDs; it
never replays an action. **Edit → Reset toggles and layer** turns every toggle off and goes back to
layer 0.

Files under `$XDG_STATE_HOME/miditwig/` (normally `~/.local/state/miditwig/`; Flatpak keeps its own
under `~/.var/app/`):

- `state.json`: toggles and layer;
- `backups/`: the automatic backups;
- `engine.log`: engine messages, trimmed to the last 32 KB when it passes 64 KB.

### Dedicated machine (no screen)

`./install.sh --headless` installs only the engine as a systemd user service that starts at boot.
Build the mapping on your desktop, then `scp ~/.config/miditwig/config.json box:.config/miditwig/`.
The engine picks it up by itself. Over ssh, `miditwig status` and `miditwig update` work there too.

## Limits

- Scenes are not written into the controller's memory; remapping happens in software, on
  **Miditwig Out**. The one exception is the nanoKONTROL2 LED mode switch, which backs up the scene first.
- LED feedback works on controllers whose LEDs listen to CC or note messages.
- Pitch bend is reduced to 7 bits, like every other value.
- SysEx and MIDI clock don't pass through MIDI thru.
- OSC needs a numeric IP address, not a host name.

## Privacy and security

Miditwig reads MIDI through `aseqdump` and sends synthetic keystrokes and mouse actions through
`/dev/uinput`. The engine never reads your keyboard; the editor sees keys only while you record a
shortcut in its window.

No telemetry or accounts, and nothing installs itself. Miditwig's own network traffic is the OSC
messages you set up, and the update check: at most once a day the editor asks `api.github.com` whether a
newer release exists. It sends only the app version (in the User-Agent); GitHub sees your IP address,
as with any website. Turn it off under **Help → Check for updates automatically**. It is off from the
start in the Flatpak and in distro packages, which update through your software centre.

The udev rule gives the logged-in user access to `/dev/uinput` (headless installs: members of the
`miditwig` group), much like Steam's controller rule.
This means any program running as that user can create virtual keyboards and mice.

Mappings can run shell commands. Check commands and macros before using someone else's configuration.
Device profiles describe the hardware only and contain no actions.

See [SECURITY.md](SECURITY.md) to report a vulnerability privately.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for controller profiles, code rules and bug reports, and
[CONTRIBUTORS.md](CONTRIBUTORS.md) for credits.

## Support Miditwig

Donations aren't open yet. You can help by starring the repository or contributing a device
profile for your controller.

## License

Copyright (C) 2026 [Akame Lucy](https://github.com/Akame-Lucy).

GPL-3.0-or-later, see [LICENSE](LICENSE). Free to use, change, share and package.

Not affiliated with The MIDI Association/AMEI, any controller maker or any music software company. Product names belong to
their owners. For use of the Miditwig™ name and logo, see [TRADEMARKS.md](TRADEMARKS.md).
