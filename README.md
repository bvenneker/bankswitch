<p align="center">
  <img src="bankswitch.png" width="128" alt="Bankswitch icon">
</p>

<h1 align="center">Bankswitch</h1>

<p align="center">
  A dark-themed Linux IDE for 6502 and Z80 assembly, and the ESP32 sketches that go with them.
</p>

---
**But first:** I made this software for me. If anyone else finds it useful, go ahead. No guaranties.
I use this software to edit and compile Assembly code for 8 bit computers. 
---
Bankswitch is a small, focused editor for retro programming on Linux. It colours
**KickAssembler** (6502) and **SjASMPlus** (Z80) source, shows every label in a side
panel, and builds your code by running *your own* Python script, with the output
right below the editor.

Many retro projects today talk to modern hardware such as an ESP32 on a cartridge or
expansion port. That's why Bankswitch also edits **Arduino sketches** (`.ino`, C/C++),
so you can work on both sides of the project in one window.

It is a single Python file. No project files, no plugins, no board manager.

## Features
**Editing**
- Syntax colouring for KickAssembler, SjASMPlus and C/C++ (Arduino), detected per file
  and changeable from the *Syntax* menu
- Dark theme throughout; asks the window manager for a dark title bar (X11)
- Line numbers, current-line highlight, highlighting of the word under the cursor
- Tabs; files you had open are restored on the next start
- Split view for wide screens: **Shift+click** a tab to show it next to the current one.
  The label panel, Find, Build and the other commands follow the pane you work in
- Find and replace; the match is clearly highlighted and centred when the view has to scroll
- Toggle comment, go to line, smart Home, auto-indent
- Tabs are always converted to 4 spaces

**Navigation**
- Label panel: every label, constant, macro and function, with SjASMPlus local labels
  and C++ methods nested under their parent. Click to jump, type to filter, sort A–Z.
- Ctrl+click or F12 on a name jumps to its definition, also in other open files and
  other source files in the same folder. Alt+Left jumps back.

**Build and Program**
- Two buttons, **Build** and **Program**, each running a script you choose per source file
- Scripts can live anywhere, so your source folders stay clean
- Live output in the bottom panel, including ANSI colours
- Click an error such as `main.asm(12)` or `sketch.ino:40:5` to jump to it;
  error lines are marked in the editor

**Arduino sketches**
- Opening an `.ino` file opens the whole sketch: the main `.ino` first, then the other
  `.ino` files, then the `.h` files
- The side panel lists functions, classes, structs, enums and `#define`s

## Requirements

- Linux (developed on Linux Mint with Cinnamon)
- Python 3.9 or newer
- PySide6 (Qt 6)

## Installation

Install PySide6 in a virtual environment. This keeps it apart from the Python your
desktop uses:

```sh
python3 -m venv ~/bankswitch-venv
~/bankswitch-venv/bin/pip install PySide6
~/bankswitch-venv/bin/python bankswitch.py
```

> On Debian, Ubuntu or Mint, `sudo apt install python3-venv` may be needed first.
> If Qt complains that it *could not load the Qt platform plugin "xcb"*, install
> `libxcb-cursor0`.

Open files directly from the command line:

```sh
bankswitch.py main.asm
bankswitch.py ~/Arduino/MySketch/MySketch.ino
```

### AppImage

`build-appimage.sh` builds a single `Bankswitch-x86_64.AppImage` that contains Python
and Qt, so the machine that runs it needs neither. Put `bankswitch.py`,
`bankswitch.png` and the script in one folder and run:

```sh
./build-appimage.sh
```

It uses a private virtual environment and downloads `appimagetool`; it does not
install anything on your system.

## Build and Program scripts

The first time you press **Build** (F5) or **Program** (F6) for a file, Bankswitch asks
which script to run. You can change this later with *Build → Scripts for This File*
(Ctrl+Shift+B).

For each action you set:

| Setting   | Meaning |
|-----------|---------|
| Script    | Any `.py` file (run with `python3`) or any executable |
| Arguments | Passed to the script; may contain the placeholders below |
| Run in    | The folder of the source file, or the folder of the script |

| Placeholder | Becomes |
|-------------|---------|
| `{file}`    | full path of the source file |
| `{dir}`     | folder of the source file |
| `{name}`    | file name, e.g. `main.asm` |
| `{base}`    | file name without extension, e.g. `main` |

The script also receives `BANKSWITCH_FILE`, `BANKSWITCH_DIR`, `BANKSWITCH_NAME` and
`BANKSWITCH_ACTION` (`build` or `program`) as environment variables. `FORCE_COLOR=1`
is set, so tools that support it keep their colours.

For a new file in a folder that already has settings, the dialog is pre-filled with the
same scripts, so included files and multi-file sketches only need a click on OK.

### Example: KickAssembler build script

```python
#!/usr/bin/env python3
import subprocess, sys
src = sys.argv[1]                       # Arguments: {file}
sys.exit(subprocess.call(["java", "-jar", "/opt/kickass/KickAss.jar", src]))
```

### Example: compile and upload an ESP32 sketch

```python
#!/usr/bin/env python3
import subprocess, sys
sketch = sys.argv[1]                    # Arguments: {dir}
port = "/dev/ttyUSB0"
sys.exit(subprocess.call(["arduino-cli", "compile", "--fqbn", "esp32:esp32:esp32",
                          "--upload", "--port", port, sketch]))
```

## Keyboard shortcuts

| Action | Keys |
|--------|------|
| Build | F5 / Ctrl+B |
| Program | F6 / Ctrl+U |
| Stop | Shift+F5 |
| Scripts for this file | Ctrl+Shift+B |
| Find / Replace | Ctrl+F / Ctrl+H |
| Find next / previous | F3 / Shift+F3 |
| Go to line | Ctrl+G |
| Go to definition / back | F12 or Ctrl+click / Alt+Left |
| Toggle comment | Ctrl+/ |
| Indent / unindent selection | Tab / Shift+Tab |
| Zoom | Ctrl+= / Ctrl+- / Ctrl+0, or Ctrl+mouse wheel |
| Show/hide label panel | Ctrl+L |
| Show/hide output panel | Ctrl+J |

## Where settings are stored

- `~/.config/bankswitch/scripts.json`: the Build and Program scripts per source file
- `~/.config/bankswitch/bankswitch.conf`: window layout, font size, recent files

Bankswitch never writes settings into your source folders.

## License

This is free and unencumbered software released into the public domain.
See [LICENSE](LICENSE) or <https://unlicense.org>.
