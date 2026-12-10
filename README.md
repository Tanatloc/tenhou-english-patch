# Tenhou English Patch

An unofficial English translation for the **Tenhou Windows client** (天鳳 Windows版, v1.3).
It translates the game itself, not an overlay on top of it:

- welcome screen, lobby, tabs, buttons, drop-down lists and statistics
- all menus and pop-up messages
- the full settings window (all 8 tabs, including the sound and music lists)
- the news and info panels in the lobby
- the table: call buttons (Chii, Pon, Kan, Riichi, Ron, Tsumo, Pass), toggles (Auto-win, Tsumogiri, No calls, Auto-sort),
  rule labels, round indicator, yaku names, han/fu, draws and announcements

## Screenshots

![Table with English call buttons, toggles and rule labels](docs/table.png)

| Lobby | Menu |
|---|---|
| ![Lobby](docs/lobby.png) | ![Menu](docs/menu.png) |

| Settings | Sound settings |
|---|---|
| ![Settings](docs/settings_other.png) | ![Sound settings](docs/settings_sound.png) |

![Exhaustive draw screen](docs/draw.png)

## Requirements

- Windows with the Tenhou Windows client installed (it lives in `%LOCALAPPDATA%\C-EGG\tenhou\130`).
  Start Tenhou once before installing so the game files are downloaded.
- [Python 3](https://www.python.org/downloads/) (tick "Add python.exe to PATH" during setup).

## Install

1. Download the latest ZIP from [Releases](https://github.com/Tanatloc/tenhou-english-patch/releases) (or the green **Code** button → **Download ZIP**) and unzip it.
2. Double-click **`install.bat`**.
3. Start Tenhou as usual. It is now in English.

To remove it, double-click **`uninstall.bat`** and restart Tenhou.

If Tenhou updates itself, run `install.bat` again.

## How it works

- `patch\msacm32.dll` is a small proxy DLL that Tenhou loads from its own folder. It forwards every call to the real
  Windows `msacm32.dll` and hooks the text functions the game uses (window text, menus, dialogs, list views,
  GDI/GDI+ drawing and the embedded web panels) to replace Japanese text with English from `tenhou_en.tsv`.
- The table labels are pictures inside the game's `_res2.dat`. `make_res2_en.py` redraws them in English from
  **your own copy** of that file and saves the result as `_res2_en.dat`. The DLL hands that file to the game only when
  it loads its pictures, so the game's own file check keeps working. No game files are changed or redistributed.
- The patch only changes text. It does not read or change any game data.

## Missing a translation?

The patch writes Japanese text it could not translate to `tenhou_untranslated.log` in the game folder.
Add a line to `woorden.txt` (`Japanese = English`, optionally `Japanese = Long English|Short`), then run
`python install.py --rebuild`. Pull requests with new translations are welcome.

## Building the DLL

Built with [zig](https://ziglang.org/) 0.13 (no Visual Studio needed):

```
cd patch
zig cc -target x86-windows-gnu -shared -O2 -o msacm32.dll tenhou_en.c proxy_msacm32.c exports.def -luser32 -lgdi32 -lcomctl32 -loleaut32
```

`test_translate.c` is a small command-line test for the translation engine.

## Disclaimer

This is a fan project. It is not affiliated with or endorsed by C-EGG or Tenhou. Modifying the client may be
against Tenhou's terms; use it at your own risk. Tenhou, its name and its artwork belong to their owners.

## License

MIT, see [LICENSE](LICENSE). The license covers this patch only, not Tenhou itself.
