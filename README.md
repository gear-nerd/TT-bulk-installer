# ttbulk: bulk installer for Toontrack downloads (macOS)

Toontrack Product Manager can download many products at once, but then every
library, expansion, MIDI pack and update has to be installed by clicking
through its own installer. ttbulk installs everything in your Toontrack
download folder in one go, for EZkeys and EZdrummer.

## Use

Double-click **Toontrack Bulk Installer.command**, or run it in Terminal:

```bash
./ttbulk.py --dry-run      # show the plan, change nothing
./ttbulk.py                # show the plan, ask, then install
```

ttbulk finds the download folder you set in Product Manager (Settings →
Download Location). It shows a plan like this and asks before it changes
anything:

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
```

Writing to `/Library/Application Support` needs administrator rights, so
macOS asks for your password once (Touch ID works if you enabled it for sudo).

Installing a product often unlocks new updates for it. Open Product Manager
afterwards, download what it offers, and run ttbulk again.

### Options

| Option | What it does |
| --- | --- |
| `-n`, `--dry-run` | Show the plan and change nothing |
| `-y`, `--yes` | Do not ask for confirmation |
| `--downloads DIR` | Use another download folder |
| `--target LINE=PATH` | Content folder for a product line that has none set yet, e.g. `--target ezdrummer=/Volumes/SSD/EZDrummer` |
| `--force` | Reinstall even if the same or a newer version is installed |
| `--verify` | Check each disk image's checksum first (slower) |
| `--trash-installed` | Afterwards, move every download that is now installed to the Trash |
| `--prefs-dir DIR` | Read and save content folder settings somewhere else (for testing) |

## Where things are installed

Each product line keeps its content folder in a setting. Toontrack's
installers and the EZkeys/EZdrummer plug-ins read it from
`/Users/Shared/Toontrack/Preferences/<domain>.plist`:

| Product line | Settings file | Key | Toontrack default |
| --- | --- | --- | --- |
| EZdrummer | `com.toontrack.superior.auezdrummer.plist` | `SourcePath` | `/Library/Application Support/EZDrummer` |
| EZkeys | `com.toontrack.ezkeys.plist` | `SoundPath` | `/Library/Application Support/EZkeys` |

ttbulk uses that setting, then `~/Library/Preferences/<domain>.plist`, then
Toontrack's default. When nothing is set yet, ttbulk saves the folder it
installed to, as Toontrack's installer does. Only that one key is changed.
These files also hold your serial numbers and authorization keys. ttbulk
reads only the folder key and never prints the files.

`--target` is for a product line with no setting yet. If a setting exists
and `--target` points elsewhere, ttbulk blocks those items rather than
splitting your library across two folders. To move a library, use Product
Manager or the plug-in's own settings, then run ttbulk.

## How it works

Every Toontrack library download (`.dmg`, or a folder Product Manager
unpacked) contains `Contents/InstallConfig`, the script Toontrack's own
Installer/Updater app follows. It names:

- the setting that holds the content folder, and a default;
- the folders and files to copy. `Folder` rules copy a folder with all its
  subfolders, and `File` rules copy single files;
- for updates, a file that must already be installed (`FileCheck`).

ttbulk mounts each disk image read-only and out of sight, reads that script,
and copies the files. Updates are full-file replacements, so no patching is
involved.

**Versions.** Each part of a product has its own `Aversion` file: the sound
library (for example `EZX_Percussion/Aversion`) and its MIDI
(`Midi/07@EZX_Aversion`). ttbulk compares the download's
version of the main part with what is installed, and skips what is current.
MIDI packs without a version file (EZkeys MIDI) are compared file by file.

**Order.**

1. Software installers.
2. Full installs: expansions and MIDI packs, newest first, so an older full
   download of the same product is skipped.
3. Updates, oldest first, so they stack.

An update goes on only if its product is installed, or is being installed
earlier in the same run. Otherwise it is reported as blocked.

### Safety

- Each file is copied under a temporary name and renamed into place, and the
  `Aversion` and key files are written last. An interrupted run never leaves
  a half-written file or a product that looks complete when it is not. Run
  again to finish.
- Nothing is deleted. Toontrack's installer empties some folders before
  installing (`purgeclean`). ttbulk does not, and lists any older files it
  left in place.
- Shared MIDI folder headers directly under `Midi/`, such as the file
  `000400@_MIDI_LIBRARIES` or the folder `03@_EZX_LIBRARIES`, are created
  when missing and never overwritten.
- A download whose `InstallConfig` uses anything ttbulk does not know, such as
  several install options or `WriteConfig`, is marked **manual**. Install
  those with the Installer/Updater app inside the download.
- `.pkg` software installers are run with Apple's `installer` only if they are
  signed with Toontrack's Developer ID.
- New files get the owner of the content folder (root:admin by default) and
  mode 644, as Toontrack's installer leaves them.

### Limits

- Tested with EZkeys 2 downloads (Core Library, its updates, EKX expansions,
  an EZkeys MIDI pack) and EZdrummer downloads (EZX expansions in three
  formats, EZX library and MIDI updates, a drum MIDI pack). Superior Drummer
  SDX libraries use their own installer and have not been tried. Run
  `--dry-run` to see what ttbulk makes of them.
- The `.pkg` software path has not been run against a real Toontrack software
  download yet.
- Minimum software version checks (`MinVersion`) are not enforced. Keep the
  EZkeys/EZdrummer software itself up to date via Product Manager.

Requires macOS with `/usr/bin/python3` (it comes with the Xcode Command Line
Tools). Not affiliated with Toontrack. Use at your own risk.
