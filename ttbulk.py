#!/usr/bin/env python3
# Copyright (c) 2026 gear-nerd. MIT license, see LICENSE.
# Not affiliated with or endorsed by Toontrack Music AB. Toontrack, EZdrummer,
# EZkeys and Superior Drummer are trademarks of Toontrack Music AB.
"""ttbulk: install every Toontrack download in one go (macOS).

Toontrack Product Manager downloads many products at once, but each one then
has to be installed by clicking through its own installer. Every download
carries the script that installer follows, Contents/InstallConfig. ttbulk
reads those scripts and does the copying itself: full installs first, then
updates, skipping whatever is already installed.

Run with --dry-run first to see the plan.
"""
from __future__ import annotations

import argparse
import contextlib
import filecmp
import hashlib
import json
import os
import plistlib
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NamedTuple

__version__ = "0.3.0"

# Each product line keeps its content folder in a plist named after its
# preference domain (MacRegLoc in InstallConfig), under its MacKeyVar key.
# Toontrack's installers and plug-ins look here first.
SHARED_PREFS = Path("/Users/Shared/Toontrack/Preferences")

# Product lines seen so far: display name and Toontrack's default content folder.
PRODUCT_LINES = {
    "com.toontrack.ezkeys": ("EZkeys", "/Library/Application Support/EZkeys"),
    "com.toontrack.superior.auezdrummer": ("EZdrummer", "/Library/Application Support/EZDrummer"),
}
LINE_ALIASES = {"ezkeys": "com.toontrack.ezkeys", "ezdrummer": "com.toontrack.superior.auezdrummer"}

# InstallConfig settings ttbulk understands. A download that uses anything else
# is marked "manual" and left for Toontrack's installer rather than guessed at.
# Version requirements, Delay and FileSize only affect that installer's dialogs.
TOP_KEYS = {
    "Name", "Description", "Subtitle", "DontShowVersion", "Delay",
    "WinRegLoc", "MacRegLoc", "WinKeyVar", "MacKeyVar", "DefaultWinLoc", "DefaultMacLoc",
    "VersionMissingErrorText", "VersionMissingErrorTextWarn", "VersionErrorText",
    "VersionErrorTextWarn", "MinVersionWinRegLoc", "MinVersionMacRegLoc", "MinVersion",
    "WriteConfig", "Option",
}
OPTION_KEYS = {"Name", "Description", "RadioMode", "Folder", "File", "FileCheck", "ErrorText"}
FILE_KEYS = {"FileName", "KeyFile", "FileSize"}

# MIDI browser headers directly under Midi/, a file ("000400@_MIDI_LIBRARIES")
# or a folder ("03@_EZX_LIBRARIES"), are shared by every product of a line.
# ttbulk creates them when missing but never overwrites or empties them.
# Inside a pack, names like "24@_" belong to that pack.
SHARED_HEADER = re.compile(r"^\d+@_")

ADMIN_GID = 80                   # "admin", the group of Toontrack's content folders
PARTIAL_SUFFIX = ".ttbulk-partial"
COPY_BUFFER_SIZE = 8 << 20
FSYNC_MIN_SIZE = 1_000_000       # flush files this big to disk before renaming them
SPACE_MARGIN = 500_000_000       # free space to keep on top of what installing needs


class ConfigError(Exception):
    pass


class MountError(Exception):
    pass


# --------------------------------------------------------------------------
# helpers


def run(cmd, binary=False):
    return subprocess.run(cmd, capture_output=True, text=not binary)


def vkey(version):
    """Sortable form of a version: "1.5.10" -> (1, 5, 10)."""
    return tuple(int(x) for x in re.findall(r"\d+", version or ""))


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def duration(seconds):
    m, s = divmod(int(seconds), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def real_user():
    """The person running ttbulk, also when it runs under sudo."""
    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user:
        return pwd.getpwnam(sudo_user)
    return pwd.getpwuid(os.getuid())


def as_user(cmd):
    """cmd, run as the real user when ttbulk itself runs as root."""
    user = real_user()
    return ["sudo", "-u", user.pw_name] + cmd if os.geteuid() == 0 and user.pw_uid else cmd


def read_default(domain, key):
    """A macOS user default, such as Product Manager's download folder."""
    r = run(as_user(["defaults", "read", domain, key]))
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def plist_string(path, key):
    """A string value from a plist file, or None. Never raises."""
    try:
        data = plistlib.loads(Path(path).read_bytes())
    except Exception:
        return None
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def read_aversion(path):
    """The version in an Aversion file: "1.0.1\\nminreq EZK 2.0.1" -> "1.0.1"."""
    try:
        words = Path(path).read_text(errors="replace").split()
    except OSError:
        return None
    return words[0] if words else None


def nearest_existing(path):
    p = Path(path)
    while not p.exists():
        p = p.parent
    return p


def safe_rel(rel):
    """True for a relative path that stays inside the folder it is relative to."""
    p = PurePosixPath(rel)
    return bool(p.parts) and not p.is_absolute() and ".." not in p.parts


def is_midi(rel):
    parts = PurePosixPath(rel).parts
    return bool(parts) and parts[0].lower() == "midi"


def is_shared_header(rel):
    parts = PurePosixPath(rel).parts
    return len(parts) >= 2 and parts[0].lower() == "midi" and bool(SHARED_HEADER.match(parts[1]))


def same_path(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return str(a).rstrip("/").casefold() == str(b).rstrip("/").casefold()


def line_name(domain):
    return PRODUCT_LINES.get(domain, (domain or "-",))[0]


def fold(rel):
    """A path as macOS compares names: ignoring case and Unicode normalization."""
    return unicodedata.normalize("NFD", rel).casefold()


def write_atomically(dst, write, mode, owner=None):
    """Write dst through a temporary file that is renamed into place.

    Readers see the old file or the complete new one, never half a file.
    """
    tmp = dst.with_name(dst.name + PARTIAL_SUFFIX)
    try:
        with open(tmp, "wb") as f:
            write(f)
            f.flush()
            if f.tell() >= FSYNC_MIN_SIZE:
                os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if owner:
            os.chown(tmp, *owner)
        os.replace(tmp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


# --------------------------------------------------------------------------
# content folder settings


class Settings:
    """Content folder settings, kept where Toontrack's installer keeps them.

    The same plists hold serial numbers and authorization keys. ttbulk only
    reads and writes the content folder key and never prints the files.
    """

    def __init__(self, prefs_dir=SHARED_PREFS):
        self.prefs_dir = Path(prefs_dir)
        self.isolated = self.prefs_dir != SHARED_PREFS  # for tests: ignore ~/Library
        self._found = {}

    def location(self, domain, key):
        """(content folder, file it is set in), or (None, None) when unset."""
        if not (domain and key):
            return None, None
        if (domain, key) not in self._found:
            files = [self.prefs_dir / f"{domain}.plist"]
            if not self.isolated:
                files.append(Path(real_user().pw_dir, "Library", "Preferences", f"{domain}.plist"))
            found = (None, None)
            for f in files:
                value = plist_string(f, key)
                if value:
                    found = (value, str(f))
                    break
            self._found[(domain, key)] = found
        return self._found[(domain, key)]

    def save(self, domain, key, folder):
        """Set a content folder, changing nothing else in the file."""
        path = self.prefs_dir / f"{domain}.plist"
        data, fmt, mode, owner = {}, plistlib.FMT_XML, 0o666, (0, ADMIN_GID)
        if path.exists():
            raw = path.read_bytes()
            data = plistlib.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"unexpected contents in {path}")
            fmt = plistlib.FMT_BINARY if raw.startswith(b"bplist") else plistlib.FMT_XML
            st = path.stat()
            mode, owner = st.st_mode & 0o7777, (st.st_uid, st.st_gid)
        if data.get(key) == folder:
            return
        data[key] = folder
        is_root = os.geteuid() == 0
        if not self.prefs_dir.exists():
            self.prefs_dir.mkdir(parents=True)
            os.chmod(self.prefs_dir, 0o777)  # as Toontrack makes it: shared by all users
            if is_root:
                os.chown(self.prefs_dir, 0, ADMIN_GID)
        write_atomically(path, lambda f: plistlib.dump(data, f, fmt=fmt), mode,
                         owner if is_root else None)
        self._found[(domain, key)] = (folder, str(path))


# --------------------------------------------------------------------------
# reading downloads: InstallConfig


@dataclass
class Node:
    key: str
    args: list
    children: list = field(default_factory=list)


TOKEN = re.compile(r'"([^"]*)"|\'([^\']*)\'|([{}])|([^\s{}"\']+)')


def parse_config(text):
    """Parse InstallConfig into a tree of Nodes, plus its header comments."""
    root = Node("<root>", [])
    stack = [root]
    meta = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            body = stripped[1:].strip()
            m = re.match(r"(?i)version:?\s*(\d\S*)", body)
            if m:
                meta.setdefault("version", m.group(1))
            else:
                meta.setdefault("header", body)
            continue
        stmt = []
        for m in TOKEN.finditer(line):
            dq, sq, brace, bare = m.groups()
            if brace == "{":
                if not stmt:
                    raise ConfigError(f"line {lineno}: '{{' without a name")
                node = Node(stmt[0], stmt[1:])
                stack[-1].children.append(node)
                stack.append(node)
                stmt = []
            elif brace == "}":
                if stmt:
                    stack[-1].children.append(Node(stmt[0], stmt[1:]))
                    stmt = []
                if len(stack) == 1:
                    raise ConfigError(f"line {lineno}: unbalanced '}}'")
                stack.pop()
            elif bare is not None and bare.startswith("#"):
                break
            else:
                stmt.append(next(g for g in (dq, sq, bare) if g is not None))
        if stmt:
            stack[-1].children.append(Node(stmt[0], stmt[1:]))
    if len(stack) != 1:
        raise ConfigError("unbalanced '{'")
    return root, meta


@dataclass
class CopyOp:
    src: Path
    rel: str
    size: int
    shared_header: bool = False  # create when missing, never overwrite
    rank: int = 0                # copy order: 0 data, 1 key file, 2 Aversion, 3 the final Aversion


@dataclass(eq=False)  # each download is one item, compared by identity
class Package:
    """A library, expansion, MIDI pack or update that is installed by copying files."""
    source: Path                # the .dmg or folder in the download folder
    root: Path                  # where its files are: mount point or that folder
    kind: str = "install"       # or "update"
    description: str = ""
    subtitle: str = ""
    version: str = ""
    domain: str = ""            # MacRegLoc: preference domain holding the content folder
    pref_key: str = ""          # MacKeyVar: the key holding it
    default_root: str = ""      # DefaultMacLoc
    dirs: list = field(default_factory=list)         # folders to create
    purge_dirs: list = field(default_factory=list)   # folders to empty first (purgeclean)
    file_checks: list = field(default_factory=list)  # files an update needs in place
    key_files: list = field(default_factory=list)
    ops: list = field(default_factory=list)          # CopyOps, in copy order
    # Folders with their own Aversion file, e.g. "EZX2_Dance" and
    # "Midi/1939@EZX_DANCE", with the version this download brings.
    components: dict = field(default_factory=dict)
    primary: str | None = None  # the component whose Aversion says it is installed
    problems: list = field(default_factory=list)
    # set by planning
    target: Path | None = None
    target_why: str = ""
    save_location: bool = False
    action: str = ""
    note: str = ""

    @property
    def contents(self):
        return self.root / "Contents"

    @property
    def name(self):
        parts = [p for p in (self.description, self.subtitle) if p and p != "-"]
        return " ".join(parts) or self.source.name

    @property
    def size(self):
        return sum(op.size for op in self.ops)


def load_package(source, root):
    pkg = Package(source=source, root=root)
    try:
        tree, meta = parse_config((pkg.contents / "InstallConfig").read_text(errors="replace"))
    except (OSError, ConfigError) as e:
        pkg.problems.append(f"cannot read its InstallConfig ({e})")
        return pkg
    options = _read_settings(pkg, tree)
    if len(options) == 1:
        folders, files = _read_rules(pkg, options[0])
        if not pkg.problems:
            _list_files(pkg, folders, files)
    else:
        pkg.problems.append(f"has {len(options)} install options (ttbulk handles exactly one)")
    if not pkg.domain and not pkg.default_root:
        pkg.problems.append("does not say where it installs")
    if not pkg.problems and not pkg.ops:
        pkg.problems.append("installs no files")
    _find_components(pkg)

    updater = (root / "Updater.app").exists() or "updater" in meta.get("header", "").lower()
    pkg.kind = "update" if updater or pkg.file_checks else "install"
    pkg.version = meta.get("version") or pkg.components.get(pkg.primary, "")
    return pkg


def _read_settings(pkg, tree):
    """Read the top-level settings; return the Option blocks."""
    options = []
    for node in tree.children:
        key, args = node.key, node.args
        first = args[0] if args else ""
        if key not in TOP_KEYS:
            pkg.problems.append(f"uses the setting '{key}'")
        elif key == "Option":
            options.append(node)
        elif key == "Description":
            pkg.description = first
        elif key == "Subtitle":
            pkg.subtitle = first
        elif key == "MacRegLoc":
            pkg.domain = first
        elif key == "MacKeyVar":
            pkg.pref_key = first
        elif key == "DefaultMacLoc":
            if len(args) >= 2 and args[0] == "-" and args[1].startswith("/"):
                pkg.default_root = args[1]
            else:
                pkg.problems.append(f"has a default location ttbulk does not understand ({' '.join(args)})")
        elif key == "WriteConfig" and args != ["0"]:
            pkg.problems.append("asks the installer to record its location (WriteConfig)")
    return options


def _read_rules(pkg, option):
    """Read an Option block; return its (folder, copy contents) and (file, key file) rules."""
    folders, files = [], []
    for node in option.children:
        key, args = node.key, node.args
        if key not in OPTION_KEYS:
            pkg.problems.append(f"uses the rule '{key}'")
        elif key == "Folder":
            # Folder "path" "*" <size hint> [purgeclean]: copy the folder with
            # everything in it; "/None/" instead of "*" only creates it.
            # purgeclean: the folder loses whatever this version does not include.
            purge = "purgeclean" in args[3:]
            if (len(args) < 3 or args[1] not in ("*", "/None/") or not args[2].isdigit()
                    or any(a != "purgeclean" for a in args[3:])):
                pkg.problems.append(f"has a folder rule ttbulk does not understand ({' '.join(args)})")
            elif not safe_rel(args[0]):
                pkg.problems.append(f"has an unsafe path ({args[0]})")
            elif purge and args[0].strip("/").lower() == "midi":
                pkg.problems.append("would empty the whole Midi folder")
            else:
                folders.append((args[0], args[1] == "*"))
                pkg.dirs.append(args[0])
                if purge and not is_shared_header(args[0]):
                    pkg.purge_dirs.append(args[0])
        elif key in ("File", "FileCheck"):
            names = [c.args[0] for c in node.children if c.key == "FileName" and c.args]
            if any(c.key not in FILE_KEYS for c in node.children) or len(names) != 1:
                pkg.problems.append(f"has a {key} rule ttbulk does not understand")
            elif not safe_rel(names[0]):
                pkg.problems.append(f"has an unsafe path ({names[0]})")
            elif key == "FileCheck":
                pkg.file_checks.append(names[0])
            else:
                key_file = any(c.key == "KeyFile" for c in node.children)
                files.append((names[0], key_file))
                if key_file:
                    pkg.key_files.append(names[0])
    return folders, files


def _list_files(pkg, folders, files):
    """Turn the rules into CopyOps. Key files and Aversion files go last, so
    an interrupted install never looks complete."""
    ops = {}

    def add(rel, key_file=False):
        rank = 2 if PurePosixPath(rel).name == "Aversion" else 1 if key_file else 0
        if rel in ops:
            ops[rel].rank = max(ops[rel].rank, rank)
        else:
            src = pkg.contents / rel
            ops[rel] = CopyOp(src, rel, src.stat().st_size, is_shared_header(rel), rank)

    for rel, copy_contents in folders:
        top = pkg.contents / rel
        if not copy_contents:
            continue
        if top.is_symlink() or not top.is_dir():
            pkg.problems.append(f"is missing the folder {rel}")
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            here = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in dirnames:
                if (here / name).is_symlink():
                    pkg.problems.append(f"contains a link ({(here / name).relative_to(pkg.contents)})")
            for name in sorted(n for n in filenames if not n.startswith(".")):
                path = here / name
                if path.is_symlink() or not path.is_file():
                    pkg.problems.append(f"contains something that is not a plain file ({path.relative_to(pkg.contents)})")
                else:
                    add(path.relative_to(pkg.contents).as_posix())
    for rel, key_file in files:
        src = pkg.contents / rel
        if src.is_symlink() or src.is_dir():
            pkg.problems.append(f"lists something that is not a plain file ({rel})")
        elif not src.is_file():
            pkg.problems.append(f"is missing the file {rel}")
        else:
            add(rel, key_file)
    pkg.ops = list(ops.values())


def _find_components(pkg):
    """Find the folders with their own Aversion file. The main one, the sound
    library if there is one, decides whether the package is installed; its
    Aversion is written very last."""
    for op in pkg.ops:
        p = PurePosixPath(op.rel)
        if p.name == "Aversion" and len(p.parts) == (3 if is_midi(op.rel) else 2):
            pkg.components[str(p.parent)] = read_aversion(op.src) or ""
    sounds = [c for c in pkg.components if not is_midi(c)]
    pkg.primary = (sounds or list(pkg.components) or [None])[0]
    for op in pkg.ops:
        if op.rel == f"{pkg.primary}/Aversion":
            op.rank = 3
    pkg.ops.sort(key=lambda op: op.rank)


# --------------------------------------------------------------------------
# reading downloads: software installers (.pkg)


@dataclass(eq=False)
class SoftwarePkg:
    """A signed macOS installer package, such as an EZkeys software update."""
    source: Path
    path: Path
    name: str = ""
    refs: list = field(default_factory=list)  # (package id, version)
    problems: list = field(default_factory=list)
    # the same fields as Package, so both can be listed and installed alike
    kind: str = "software"
    domain: str = ""
    components: dict = field(default_factory=dict)
    target: Path | None = None
    target_why: str = ""
    save_location: bool = False
    action: str = ""
    note: str = ""

    @property
    def version(self):
        return max((v for _, v in self.refs), key=vkey, default="")

    @property
    def size(self):
        return self.path.stat().st_size if self.path.is_file() else 0


def load_software(source, path):
    sw = SoftwarePkg(source=source, path=path, name=path.stem)
    if not path.is_file():
        sw.problems.append("is not a flat installer package")
        return sw
    sig = run(["pkgutil", "--check-signature", str(path)])
    if sig.returncode != 0 or "Developer ID Installer: Toontrack" not in sig.stdout:
        sw.problems.append("is not signed by Toontrack")
        return sw
    with tempfile.TemporaryDirectory(prefix="ttbulk-pkg-") as tmp:
        for member in ("Distribution", "PackageInfo"):
            run(["xar", "-xf", str(path), "-C", tmp, member])
            try:
                xml = ET.parse(Path(tmp) / member).getroot()
            except (OSError, ET.ParseError):
                continue
            title = (xml.findtext("title") or "").strip()
            if title and not title.isupper():
                sw.name = title
            if xml.tag == "pkg-info" and xml.get("identifier") and xml.get("version"):
                sw.refs.append((xml.get("identifier"), xml.get("version")))
            sw.refs += [(r.get("id"), r.get("version")) for r in xml.iter("pkg-ref")
                        if r.get("id") and r.get("version")]
            break
    sw.refs = list(dict.fromkeys(sw.refs))
    return sw


def installed_pkg_version(pkg_id):
    r = run(["pkgutil", "--pkg-info-plist", pkg_id], binary=True)
    try:
        return plistlib.loads(r.stdout).get("pkg-version") if r.returncode == 0 else None
    except Exception:
        return None


# --------------------------------------------------------------------------
# reading downloads: the download folder


class Mounter:
    """Mounts disk images read-only and out of sight; detaches what it mounted."""

    def __init__(self, verify=False):
        self.verify = verify
        self.base = Path(tempfile.mkdtemp(prefix="ttbulk-"))
        self.mounted = []
        self._attached = None  # (device, inode) of an image file -> its mount point

    def _already_attached(self, dmg):
        if self._attached is None:
            self._attached = {}
            try:
                images = plistlib.loads(run(["hdiutil", "info", "-plist"], binary=True).stdout)["images"]
            except Exception:
                images = []
            for img in images:
                points = [e["mount-point"] for e in img.get("system-entities", []) if e.get("mount-point")]
                with contextlib.suppress(OSError):
                    st = os.stat(img.get("image-path", ""))
                    if points:
                        self._attached[(st.st_dev, st.st_ino)] = Path(points[0])
        try:
            st = dmg.stat()
        except OSError:
            return None
        return self._attached.get((st.st_dev, st.st_ino))

    def mount(self, dmg):
        existing = self._already_attached(dmg)
        if existing:
            return existing
        mount_point = self.base / dmg.stem
        mount_point.mkdir()
        cmd = ["hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-plist",
               "-mountpoint", str(mount_point), str(dmg)]
        if not self.verify:
            cmd.insert(2, "-noverify")
        r = run(cmd, binary=True)
        if r.returncode != 0:
            mount_point.rmdir()
            err = r.stderr.decode(errors="replace").strip().splitlines()
            raise MountError(err[-1] if err else f"hdiutil exited with {r.returncode}")
        with contextlib.suppress(Exception):
            out = plistlib.loads(r.stdout[r.stdout.find(b"<?xml"):])
            mount_point = next(Path(e["mount-point"]) for e in out["system-entities"] if e.get("mount-point"))
        self.mounted.append(mount_point)
        return mount_point

    def close(self):
        for mount_point in reversed(self.mounted):
            if run(["hdiutil", "detach", str(mount_point), "-quiet"]).returncode != 0:
                run(["hdiutil", "detach", str(mount_point), "-force", "-quiet"])
        self.mounted.clear()
        # Remove only empty folders here, never anything with content.
        for d in [*self.base.glob("*"), self.base]:
            with contextlib.suppress(OSError):
                d.rmdir()


class Downloads(NamedTuple):
    packages: list
    software: list
    unknown: list  # folders and images that are not Toontrack installers
    broken: list   # (image, error) for images that would not open


def scan(folder, mounter, quiet=False):
    found = Downloads([], [], [], [])
    entries = sorted((e for e in folder.iterdir() if not e.name.startswith(".")),
                     key=lambda e: e.name.lower())
    images = [e for e in entries if e.is_file() and e.suffix.lower() == ".dmg"]
    if images and not quiet:
        print(f"Opening {len(images)} disk image(s)...")
    for entry in entries:
        if entry.is_file() and entry.suffix.lower() == ".pkg":
            found.software.append(load_software(entry, entry))
            continue
        if entry in images:
            try:
                root = mounter.mount(entry)
            except MountError as e:
                found.broken.append((entry, str(e)))
                continue
        elif entry.is_dir():
            root = entry
        else:
            continue  # zips, partial downloads and other stray files
        installers = sorted(p for p in root.glob("*.pkg") if not p.name.startswith("."))
        if (root / "Contents" / "InstallConfig").is_file():
            found.packages.append(load_package(entry, root))
        elif installers:
            found.software += [load_software(entry, p) for p in installers]
        else:
            found.unknown.append(entry)
    return found


# --------------------------------------------------------------------------
# planning


def identical(pkg, target, planned):
    """True when every file of pkg is already in place, byte for byte."""
    for op in pkg.ops:
        dst = target / op.rel
        if dst in planned or not dst.exists():
            return False
        if op.shared_header:
            continue
        try:
            if dst.stat().st_size != op.size or not filecmp.cmp(op.src, dst, shallow=False):
                return False
        except OSError:
            return False
    return True


class Planner:
    """Decides what to do with each download, in install order.

    Order: software, then full installs (newest first, so an older download of
    the same product is skipped), then updates (oldest first, so they stack).
    The planner remembers what the plan installs, so an update can go on top
    of a product installed earlier in the same run.
    """

    def __init__(self, settings, overrides, force):
        self.settings = settings
        self.overrides = overrides  # preference domain -> content folder (--target)
        self.force = force
        self.packages = []
        self.versions = {}          # (content folder, component) -> version after the plan so far
        self.planned = set()        # files and folders the plan so far creates

    def plan(self, packages, software):
        self.packages = packages
        software = sorted(software, key=lambda s: (s.name.lower(), vkey(s.version)))
        for sw in software:
            sw.action, sw.note = self._software_verdict(sw)

        def by_name(items, newest_first):
            items = sorted(items, key=lambda p: vkey(p.version), reverse=newest_first)
            return sorted(items, key=lambda p: p.name.lower())

        installs = by_name([p for p in packages if p.kind == "install"], newest_first=True)
        updates = by_name([p for p in packages if p.kind == "update"], newest_first=False)
        for pkg in installs + updates:
            pkg.action, pkg.note = self._verdict(pkg)
            if pkg.action in ("install", "update"):
                self._remember(pkg)
        return software + installs + updates

    def _software_verdict(self, sw):
        if sw.problems:
            return "manual", "; ".join(sw.problems)
        have = [installed_pkg_version(pkg_id) for pkg_id, _ in sw.refs]
        if sw.refs and not self.force and all(h and vkey(h) >= vkey(v) for h, (_, v) in zip(have, sw.refs)):
            return "skip", f"installed: {max(have, key=vkey)}"
        return "install", "runs Toontrack's signed installer package"

    def _verdict(self, pkg):
        if pkg.problems:
            return "manual", "; ".join(pkg.problems)
        target, why, stored = self._content_folder(pkg)
        if target is None:
            return "blocked", f"unknown content folder; pass --target {pkg.domain}=PATH"
        pkg.target, pkg.target_why = target, why
        pkg.save_location = stored is None and bool(pkg.pref_key)
        if stored and not same_path(stored, target):
            return "blocked", (f"{line_name(pkg.domain)} is set to use {stored}; installing "
                               f"to {target} would split your library")
        anchor = nearest_existing(target)
        if str(target).startswith("/Volumes/") and anchor in (Path("/Volumes"), Path("/")):
            return "blocked", f"drive not connected ({target})"
        if os.statvfs(anchor).f_flag & os.ST_RDONLY:
            return "blocked", f"the disk is read-only ({target})"
        if pkg.kind == "update" and not all(self._will_exist(target, rel) for rel in self._prerequisites(pkg)):
            return "blocked", "the product it updates is not installed"
        wanted = pkg.components.get(pkg.primary)
        if wanted:
            current = self.versions.get((target, pkg.primary)) or read_aversion(target / pkg.primary / "Aversion")
            if current and not self.force and vkey(current) >= vkey(wanted):
                return "skip", f"installed: {current}"
            return pkg.kind, f"replaces {current}" if current else ""
        if not self.force and identical(pkg, target, self.planned):
            return "skip", "already installed (identical files)"
        return pkg.kind, ""

    def _content_folder(self, pkg):
        """(content folder, why, folder already set for this product line)."""
        stored, where = self.settings.location(pkg.domain, pkg.pref_key)
        if pkg.domain in self.overrides:
            return Path(self.overrides[pkg.domain]), "--target", stored
        if stored:
            return Path(stored), f"set in {where}", stored
        defaults = [pkg.default_root] + [p.default_root for p in self.packages if p.domain == pkg.domain]
        defaults.append(PRODUCT_LINES.get(pkg.domain, ("", ""))[1])
        default = next((d for d in defaults if d), None)
        return (Path(default) if default else None), "Toontrack default, nothing set yet", None

    @staticmethod
    def _prerequisites(pkg):
        """What an update needs in place: its FileChecks, else its main folder,
        else its key files."""
        if pkg.file_checks:
            return pkg.file_checks
        if pkg.primary:
            return [pkg.primary]
        return [rel for rel in pkg.key_files if not is_shared_header(rel)]

    def _will_exist(self, target, rel):
        path = target / rel
        return path.exists() or path in self.planned

    def _remember(self, pkg):
        for component, version in pkg.components.items():
            self.versions[(pkg.target, component)] = version
        for op in pkg.ops:
            path = pkg.target / op.rel
            while path != pkg.target and path not in self.planned:
                self.planned.add(path)
                path = path.parent


def space_problems(todo):
    """Check free space: what the new files add, plus room for the biggest one,
    since each file is copied in full before it replaces the old one. Old files
    are removed only afterwards, so they are not counted as freed."""
    need = {}  # device -> [bytes, a folder on it, biggest file]
    for pkg in todo:
        if not isinstance(pkg, Package):
            continue
        anchor = nearest_existing(pkg.target)
        entry = need.setdefault(anchor.stat().st_dev, [0, anchor, 0])
        for op in pkg.ops:
            dst = pkg.target / op.rel
            if op.shared_header and dst.exists():
                continue
            entry[0] += op.size - (dst.stat().st_size if dst.is_file() else 0)
            entry[2] = max(entry[2], op.size)
    problems = []
    for total, anchor, biggest in need.values():
        required = max(total, 0) + biggest + SPACE_MARGIN
        free = shutil.disk_usage(anchor).free
        if required > free:
            problems.append(f"{anchor}: needs about {human(required)}, {human(free)} free")
    return problems


def folders_written(pkg):
    """The existing folders that installing pkg creates, replaces or removes things in."""
    target = pkg.target
    paths = {target / rel for rel in pkg.purge_dirs}
    paths |= {(target / op.rel).parent for op in pkg.ops
              if not (op.shared_header and (target / op.rel).exists())}
    paths |= {p for p in [target, *(target / rel for rel in pkg.dirs)] if not p.exists()}
    return {nearest_existing(p) for p in paths}


def admin_steps(todo):
    """The steps that need administrator rights; everything else is installed as you.

    Those are software installers, and products whose content folder (or a
    part of it) you cannot write to, such as Toontrack's default folders in
    /Library/Application Support. A content folder you own, for example on an
    external disk, needs no password. A product's install and its updates
    stay together, so they keep their order.
    """
    if os.geteuid() == 0:
        return []  # started with sudo: everything already runs as administrator
    admin = {i for i in todo if isinstance(i, SoftwarePkg)
             or not all(os.access(folder, os.W_OK) for folder in folders_written(i))}
    parts = {(i.target, c) for i in admin for c in i.components}
    admin |= {i for i in todo if any((i.target, c) in parts for c in i.components)}
    return [i for i in todo if i in admin]


def step_id(item):
    """Names a planned step, so the administrator run does exactly what you confirmed."""
    text = f"{item.action}|{item.source}|{item.name}|{item.version}|{item.target}"
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def print_plan(plan, found):
    header = ("ACTION", "FOR", "PRODUCT", "VERSION", "SIZE", "NOTE")
    rows = [(i.action, line_name(i.domain), i.name, i.version or "-",
             human(i.size) if i.size else "-", i.note) for i in plan]
    print()
    if rows:
        widths = [max(len(r[c]) for r in rows + [header]) for c in range(5)]
        for r in [header] + rows:
            print("  " + "  ".join(v.ljust(w) for v, w in zip(r, widths)) + "  " + r[5])
    else:
        print("  No Toontrack downloads found.")

    folders = {}
    for i in plan:
        if i.target is not None and i.action in ("install", "update", "skip"):
            folders.setdefault((line_name(i.domain), str(i.target)), i.target_why)
    if folders:
        print("\nContent folders:")
        width = max(len(name) for name, _ in folders)
        for (name, path), why in folders.items():
            print(f"  {name.ljust(width)}  {path}  ({why})")
    if found.broken:
        print("\nCould not open (incomplete or damaged download?):")
        for path, err in found.broken:
            print(f"  {path.name}: {err}")
    if found.unknown:
        print("\nNot recognised, left alone:")
        for path in found.unknown:
            print(f"  {path.name}")
    if any(i.action == "manual" for i in plan):
        print("\n'manual' items use installer features ttbulk does not reproduce;"
              " install those with the Installer/Updater app inside the download.")


# --------------------------------------------------------------------------
# installing


class Progress:
    """One status line, rewritten in place while files are copied."""

    def __init__(self, total):
        self.total = max(total, 1)
        self.done = 0
        self.start = self.last = time.monotonic()
        self.tty = sys.stdout.isatty()
        self.label = ""

    def advance(self, n):
        self.done += n
        now = time.monotonic()
        if self.tty and now - self.last > 0.25:
            self.last = now
            rate = self.done / max(now - self.start, 1e-6)
            line = (f"    {self.label}   {self.done * 100 / self.total:5.1f}%  "
                    f"{human(self.done)} of {human(self.total)}  {human(rate)}/s")
            width = shutil.get_terminal_size().columns - 1
            sys.stdout.write("\r" + line[:width].ljust(width))
            sys.stdout.flush()

    def clear(self):
        if self.tty:
            sys.stdout.write("\r" + " " * (shutil.get_terminal_size().columns - 1) + "\r")
            sys.stdout.flush()


def owner_for(target):
    """Owner for new files: that of the content folder, as Toontrack's installer does."""
    if os.geteuid() != 0:
        return None
    if target.exists():
        st = target.stat()
        return st.st_uid, st.st_gid
    st = nearest_existing(target).stat()
    return st.st_uid, ADMIN_GID if st.st_uid == 0 else st.st_gid


class Installer:
    def __init__(self, settings):
        self.settings = settings
        self.buffer = bytearray(COPY_BUFFER_SIZE)  # one buffer for every file
        self.view = memoryview(self.buffer)
        self.made_dirs = set()
        self.progress = Progress(0)

    def run(self, todo):
        """Install everything in todo; return [(item, succeeded)]."""
        self.progress = Progress(sum(
            op.size for item in todo if isinstance(item, Package) for op in item.ops
            if not (op.shared_header and (item.target / op.rel).exists())))
        results, failed = [], set()  # failed: (content folder, component)
        for n, item in enumerate(todo, 1):
            print(f"\n[{n}/{len(todo)}] {item.action}: {item.name} {item.version}")
            parts = {(item.target, c) for c in item.components}
            if parts & failed:
                print("    skipped: an earlier step for this product failed")
                results.append((item, False))
                continue
            started = time.monotonic()
            removed, stuck = 0, []
            try:
                if isinstance(item, SoftwarePkg):
                    self.install_software(item)
                else:
                    removed, stuck = self.install_package(item)
            except KeyboardInterrupt:
                self.progress.clear()
                raise
            except (OSError, RuntimeError, ValueError) as e:
                self.progress.clear()
                print(f"    FAILED: {e}")
                failed |= parts
                results.append((item, False))
                continue
            self.progress.clear()
            print(f"    done: {human(item.size)} in {duration(time.monotonic() - started)}")
            if removed:
                print(f"    removed {removed} old file(s) this version no longer includes")
            if stuck:
                shown = ", ".join(str(p) for p in stuck[:3]) + (", ..." if len(stuck) > 3 else "")
                print(f"    note: could not remove {len(stuck)} old file(s): {shown}")
            if item.save_location:
                self._save_location(item)
            results.append((item, True))
        return results

    def install_package(self, pkg):
        """Copy pkg into its content folder; return (old files removed, old
        files that could not be removed).

        The data files go first. Then comes the cleanup Toontrack's installer
        does: its "purgeclean" folders lose whatever this version does not
        include. The key files and Aversion files go last, because they mark
        the package as installed, so an interrupted install never looks done.
        """
        target, owner = pkg.target, owner_for(pkg.target)
        self.made_dirs.clear()
        for folder in [target, *(target / rel for rel in pkg.dirs)]:
            self._make_dir(folder, owner)
        for op in pkg.ops:
            if op.rank == 0:
                self._copy(op, target, owner)
        removed, stuck = self._purge(pkg)
        for op in pkg.ops:
            if op.rank > 0:
                self._copy(op, target, owner)
        for component, version in pkg.components.items():
            found = read_aversion(target / component / "Aversion")
            if found != version:
                raise RuntimeError(f"version check failed for {component}: found {found}, expected {version}")
        return removed, stuck

    @staticmethod
    def _purge(pkg):
        """Remove from pkg's purgeclean folders everything it does not install."""
        keep_files = {fold(op.rel) for op in pkg.ops}
        keep_dirs = {fold(rel) for rel in pkg.dirs}
        for rel in [*pkg.dirs, *(op.rel for op in pkg.ops)]:
            keep_dirs.update(fold(str(parent)) for parent in PurePosixPath(rel).parents)
        removed, stuck = 0, []
        for rel in pkg.purge_dirs:
            top = pkg.target / rel
            # Bottom up, so emptied folders can go too. Links are removed, never followed.
            for dirpath, dirnames, filenames in os.walk(top, topdown=False):
                here = Path(dirpath)
                links = [d for d in dirnames if (here / d).is_symlink()]
                for name in filenames + links:
                    path = here / name
                    if fold(path.relative_to(pkg.target).as_posix()) not in keep_files:
                        try:
                            path.unlink()
                            removed += 1
                        except OSError:
                            stuck.append(path)
                if here != top and fold(here.relative_to(pkg.target).as_posix()) not in keep_dirs:
                    with contextlib.suppress(OSError):
                        here.rmdir()  # only succeeds when it is empty
        return removed, stuck

    def _copy(self, op, target, owner):
        dst = target / op.rel
        if op.shared_header and dst.exists():
            return
        self._make_dir(dst.parent, owner)
        self.progress.label = op.rel

        def write(out):
            with open(op.src, "rb") as f:
                while True:
                    n = f.readinto(self.buffer)
                    if not n:
                        break
                    out.write(self.view[:n])
                    self.progress.advance(n)

        write_atomically(dst, write, 0o644, owner)

    def _make_dir(self, path, owner):
        if path in self.made_dirs:
            return
        missing = []
        p = path
        while not p.exists():
            missing.append(p)
            p = p.parent
        for d in reversed(missing):
            d.mkdir()
            os.chmod(d, 0o755)
            if owner:
                os.chown(d, *owner)
        self.made_dirs.add(path)

    @staticmethod
    def install_software(sw):
        r = subprocess.run(["installer", "-pkg", str(sw.path), "-target", "/"])
        if r.returncode != 0:
            raise RuntimeError(f"installer exited with {r.returncode}")

    def _save_location(self, pkg):
        """Record the content folder when none was set, as Toontrack's installer does."""
        if self.settings.location(pkg.domain, pkg.pref_key)[0]:
            return
        try:
            self.settings.save(pkg.domain, pkg.pref_key, str(pkg.target))
            print(f"    saved {pkg.target} as the {line_name(pkg.domain)} content folder")
        except Exception as e:
            print(f"    note: could not save the {line_name(pkg.domain)} content folder setting: {e}")


def move_to_trash(paths):
    trash = shutil.which("trash")
    for p in paths:
        if trash and run(as_user([trash, str(p)])).returncode == 0:
            print(f"  {p.name}")
            continue
        dest_dir = Path(real_user().pw_dir, ".Trash")
        dest, k = dest_dir / p.name, 1
        while dest.exists():
            dest, k = dest_dir / f"{p.stem} {k}{p.suffix}", k + 1
        try:
            shutil.move(str(p), str(dest))
            print(f"  {p.name}")
        except OSError as e:
            print(f"  could not move {p.name} to the Trash: {e}")


# --------------------------------------------------------------------------
# main


def parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="ttbulk",
        description="Install every Toontrack download in your download folder in one go: "
                    "full installs first, then updates, skipping what is already installed.")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="show what would be installed and change nothing")
    ap.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("--downloads", metavar="DIR",
                    help="Toontrack download folder (default: the one set in Product Manager)")
    ap.add_argument("--target", action="append", default=[], metavar="LINE=PATH",
                    help="content folder for a product line (ezkeys, ezdrummer, or a preference "
                         "domain) that has none set yet; can be repeated")
    ap.add_argument("--force", action="store_true",
                    help="reinstall even when the same or a newer version is installed")
    ap.add_argument("--verify", action="store_true",
                    help="verify each disk image's checksum before using it (slower)")
    ap.add_argument("--trash-installed", action="store_true",
                    help="afterwards, move every download that is now installed to the Trash")
    ap.add_argument("--version", action="version", version=f"ttbulk {__version__}")
    # For tests: keep content folder settings somewhere else, ignoring ~/Library.
    ap.add_argument("--prefs-dir", default=str(SHARED_PREFS), help=argparse.SUPPRESS)
    # Used when ttbulk runs its administrator part under sudo: the steps you
    # confirmed, and the file to report back which of them were installed.
    ap.add_argument("--confirmed", help=argparse.SUPPRESS)
    ap.add_argument("--report", help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def download_folder(args):
    if args.downloads:
        return Path(args.downloads).expanduser()
    configured = read_default("com.toontrack.productmanager", "DownloadLocation")
    return Path(configured) if configured else Path(real_user().pw_dir, "Downloads", "Toontrack")


def parse_targets(specs):
    overrides = {}
    for spec in specs:
        line, sep, path = spec.partition("=")
        if not (sep and line and path):
            sys.exit(f"--target needs LINE=PATH, got: {spec}")
        overrides[LINE_ALIASES.get(line.lower(), line)] = str(Path(path).expanduser().absolute())
    return overrides


def print_rights(todo, admin):
    if os.geteuid() == 0:
        return
    if not admin:
        print("\nNo administrator password needed: everything is installed as you.")
        return
    where = sorted({"software installers" if isinstance(i, SoftwarePkg) else str(i.target) for i in admin})
    print(f"\nNeeds administrator rights, so macOS will ask for your password: {', '.join(where)}.")
    if len(admin) < len(todo):
        print("Everything else is installed as you.")


def confirm(todo):
    if not sys.stdin.isatty():
        print("\nNot running in a terminal: pass --yes to install without asking.")
        return False
    print("\nQuit Product Manager, EZkeys/EZdrummer/Superior Drummer and your DAW first.")
    answer = input(f"Install {len(todo)} item(s), {human(sum(i.size for i in todo))}? [y/N] ")
    return answer.strip().lower() in ("y", "yes")


def run_as_admin(steps, args, downloads, settings, overrides):
    """Install steps in a second ttbulk run under sudo; return [(step, succeeded)]."""
    print(f"\nInstalling {len(steps)} item(s) as administrator.")
    fd, report = tempfile.mkstemp(prefix="ttbulk-", suffix=".json")
    os.close(fd)
    cmd = ["sudo", sys.executable, os.path.abspath(__file__),
           "--downloads", str(downloads.absolute()), "--prefs-dir", str(settings.prefs_dir.absolute()),
           "--confirmed", ",".join(step_id(i) for i in steps), "--report", report]
    cmd += [f"--target={line}={path}" for line, path in overrides.items()]
    if args.force:
        cmd.append("--force")
    sys.stdout.flush()  # keep the order right when output goes to a file or pipe
    try:
        child = subprocess.Popen(cmd)
        interrupted = False
        while child.returncode is None:
            try:
                child.wait()
            except KeyboardInterrupt:
                interrupted = True  # the same Ctrl-C reached the administrator run; let it stop cleanly
        if interrupted:
            raise KeyboardInterrupt
        text = Path(report).read_text()  # stays empty when that run never got to installing
    finally:
        with contextlib.suppress(OSError):
            os.unlink(report)
    if not text:
        print("    The administrator part did not run, so those item(s) were not installed.")
    installed = set(json.loads(text or "[]"))
    return [(i, step_id(i) in installed) for i in steps]


def install_confirmed(todo, wanted, report, settings):
    """The administrator part of a run: install exactly the steps you confirmed."""
    steps = [i for i in todo if step_id(i) in wanted]
    if {step_id(i) for i in steps} != set(wanted):
        sys.exit("The downloads changed since you confirmed; run ttbulk again.")
    results = Installer(settings).run(steps)
    if report:
        Path(report).write_text(json.dumps([step_id(i) for i, ok in results if ok]))
    return 0 if all(ok for _, ok in results) else 1


def finish(plan, results, trash):
    ok = [i for i, good in results if good]
    failed = [i for i, good in results if not good]
    if results:
        print(f"\nFinished: {len(ok)} installed, {len(failed)} failed.")
        print("Open Product Manager to see whether new updates are now offered;"
              " download them and run ttbulk again.")
    if trash:
        failed_sources = {i.source for i in failed}
        done = [i.source for i in plan if i.action == "skip"] + [i.source for i in ok]
        done = [s for s in dict.fromkeys(done) if s not in failed_sources and s.exists()]
        if done:
            print("\nMoved to the Trash:")
            move_to_trash(done)
    return 1 if failed else 0


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if sys.platform != "darwin":
        sys.exit("ttbulk only runs on macOS.")
    # Closing the Terminal window or a kill should still clean up after itself.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda signum, _frame: sys.exit(128 + signum))

    downloads = download_folder(args)
    if not downloads.is_dir():
        sys.exit(f"Download folder not found: {downloads}")
    settings = Settings(Path(args.prefs_dir).expanduser())
    overrides = parse_targets(args.target)
    admin_part = args.confirmed is not None  # this is the sudo run that ttbulk started
    if os.geteuid() == 0 and not admin_part:
        print("Tip: ttbulk does not need sudo. Run it as yourself, and it asks for "
              "administrator rights only for what needs them.")
    mounter = Mounter(verify=args.verify)
    plan, results = [], []
    try:
        if not admin_part:
            print(f"Toontrack downloads: {downloads}")
        found = scan(downloads, mounter, quiet=admin_part)
        plan = Planner(settings, overrides, args.force).plan(found.packages, found.software)
        todo = [i for i in plan if i.action in ("install", "update")]
        if admin_part:
            return install_confirmed(todo, args.confirmed.split(","), args.report, settings)
        print_plan(plan, found)
        admin = admin_steps(todo)
        if not todo:
            print("\nNothing to install.")
        else:
            print_rights(todo, admin)
            if args.dry_run:
                print("\nDry run: nothing was changed.")
            else:
                problems = space_problems(todo)
                if problems:
                    sys.exit("\nNot enough free disk space:\n  " + "\n  ".join(problems))
                if not (args.yes or confirm(todo)):
                    print("Cancelled.")
                    return 0
                # The administrator part goes first, so the password prompt comes now
                # rather than after a long copy.
                if admin:
                    results += run_as_admin(admin, args, downloads, settings, overrides)
                mine = [i for i in todo if i not in admin]
                if mine:
                    if admin:
                        print(f"\nInstalling {len(mine)} item(s) as you.")
                    results += Installer(settings).run(mine)
    except KeyboardInterrupt:
        print("\nInterrupted. No file was left half-copied; run ttbulk again to finish.")
        return 130
    finally:
        mounter.close()
    return finish(plan, results, trash=args.trash_installed and not args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
