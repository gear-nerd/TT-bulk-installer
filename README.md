# ttbulk: install all your Toontrack downloads at once (macOS)

Toontrack Product Manager downloads many products in one go, but then you
click through a separate installer for every expansion, MIDI pack and update.
ttbulk installs everything in your Toontrack download folder in one go, for
EZdrummer and EZkeys. It is an unofficial tool, not made or supported by
Toontrack.

## Use

1. Get ttbulk: click the green **Code** button at the top of this page and
   choose **Download ZIP**. In your Downloads folder, double-click the ZIP to
   unzip it. Or use git-clone if you're familiar with how that works. 
2. Download your products and updates with Product Manager.
3. Quit Product Manager, EZdrummer/EZkeys and your DAW.
4. In the unzipped folder, double-click **Toontrack Bulk Installer.command**,
   or run `./ttbulk.py` in Terminal. If macOS will not open it, see
   *First run* below.

ttbulk shows what it is going to do and asks before it changes anything.
Installing often unlocks new updates in Product Manager: download those and
run ttbulk again.

## Example output

```
  ACTION   FOR        PRODUCT                                    VERSION  SIZE      NOTE
  install  EZdrummer  <expansion> EZX                            1.5.5    735.0 MB
  install  EZkeys     <expansion for EZkeys> MIDI Pack           1.1.0    426.0 KB
  update   EZdrummer  <expansion> EZX Sound Library Update       1.5.8    8.6 MB    replaces 1.5.5
  update   EZdrummer  <expansion> MIDI Update                    1.5.7    5.1 MB    replaces 1.5.3

Content folders:
  EZdrummer  /Library/Application Support/EZDrummer  (set in /Users/Shared/Toontrack/Preferences/com.toontrack.superior.auezdrummer.plist)
  EZkeys     /Library/Application Support/EZkeys  (set in /Users/Shared/Toontrack/Preferences/com.toontrack.ezkeys.plist)

Needs administrator rights, so macOS will ask for your password: /Library/Application Support/EZDrummer, /Library/Application Support/EZkeys.
```

## Good to know

- **Where it installs:** in the content folder your EZdrummer or EZkeys
  already uses. If none is set yet, it uses Toontrack's default, or the folder
  you give with `--target`, and saves that setting as Toontrack's installer
  does.
- **Password:** asked only for what needs it: Toontrack's default folders in
  `/Library/Application Support`, and software installers. A content folder
  you own, for example on an external drive, installs without a password.
- **Already installed?** Skipped. Updates go on after the product they
  update. An update for something that is not installed shows as *blocked*.
- **manual:** the download uses an installer feature ttbulk does not copy.
  Install it with the Installer app inside the download.
- **Old files:** like Toontrack's installer, ttbulk removes files that an
  expansion's new version no longer has, but only from that expansion's own
  folders.
- **Stopping:** press Ctrl-C or close the window at any time, then run ttbulk
  again to finish.
- **First run:** macOS may ask whether Terminal may use your Downloads folder
  or an external drive: allow it. If macOS will not open the `.command` file
  because it was downloaded, click **Open Anyway** for it in System Settings →
  Privacy & Security, or run `./ttbulk.py` in Terminal.

## Options

| Option | What it does |
| --- | --- |
| `-n`, `--dry-run` | Show the plan, change nothing |
| `-y`, `--yes` | Do not ask before installing |
| `--downloads DIR` | Use another download folder than the one set in Product Manager |
| `--target ezdrummer=PATH` | Content folder for a product line that has none set yet (also `ezkeys=PATH`) |
| `--force` | Reinstall, even if the same or a newer version is installed |
| `--verify` | Check each disk image's checksum first (slower) |
| `--trash-installed` | Afterwards, move every download that is installed to the Trash |

## Requirements

macOS with `/usr/bin/python3`. If it is missing, macOS offers to install the
Command Line Tools the first time. Tested with EZdrummer and EZkeys
expansions, MIDI packs and their updates. Superior Drummer SDX libraries are
untested, so run `--dry-run` first.

## License and trademarks

MIT, see [LICENSE](LICENSE). Use at your own risk.

ttbulk is an independent project by gear-nerd. It is not affiliated with,
endorsed by or supported by Toontrack Music AB. Toontrack, EZdrummer, EZkeys,
Superior Drummer and related product names are trademarks or registered
trademarks of Toontrack Music AB, used here only to name the products ttbulk
works with.
