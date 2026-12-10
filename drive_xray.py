#!/usr/bin/env python3
"""drive-xray — index drives and find duplicate files/folders.

Subcommands:
  index <root> [--db PATH] [--label NAME] [--full]
      Walk <root>, record size/mtime/partial-hash of every file. Stores a
      SQLite "x-ray" of the drive. With --full also computes the full BLAKE2b
      hash of every file (slow, but needed for offline cross-drive compare).

  dedupe <db> [--min-size BYTES] [--dirs-only|--files-only]
      Find duplicates inside one indexed drive. Computes full hashes lazily
      on candidates, then folds duplicate files into duplicate folders via a
      Merkle hash. Requires the drive to still be mounted at its root.

  compare <db_a> <db_b> [--min-size BYTES]
      Cross-drive comparison from the stored x-rays. Matches files by
      (size, partial-hash); if both sides have full_hash, confirms exactly.

Hashing strategy: BLAKE2b (stdlib). Partial-hash = first 64 KiB + last 64 KiB
of the file plus its size — extremely unlikely to collide for unrelated files
of the same size, and ~constant time regardless of file size.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import struct
import sys
import time
import unicodedata
from collections import defaultdict
from pathlib import Path, PureWindowsPath

import yaml

PARTIAL_CHUNK = 64 * 1024
READ_CHUNK = 1024 * 1024
# Bump when partial_hash() algorithm changes. Stored per drive in `drive.hash_version`.
# v1 = head + tail; v2 = head + middle + tail (defends against bio formats like
# BAM/VCF where header/footer are stable but body varies).
HASH_VERSION = 2
DX_VERSION = "1.6.5"

# First dx release whose Rust engine understands SCHEMA_VERSION. The two move
# independently -- Python migrates a .db the moment the app runs, while the
# Rust binary is downloaded separately and can sit unchanged for months. v7
# landed ten days AFTER the 1.4.1 release, so every published binary before
# 1.5.0 reads a schema it was never built for.
MIN_DX_VERSION = "1.5.0"
SCHEMA_VERSION = 7  # see _migrate_to_v7 / SCHEMA constant below.
# Was left at 6 when v7 landed; `dx --version` reported a schema it no
# longer wrote, which is the same class of staleness that let an
# incompatible Rust binary pass unnoticed.
SKIP_DIR_NAMES = {
    ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
    ".DocumentRevisions-V100", ".PKInstallSandboxManager",
    ".PKInstallSandboxManager-SystemSoftware", ".HFS+ Private Directory Data",
    ".vol", "System Volume Information", "$RECYCLE.BIN",
}

# Folder names owned by the OS / package managers, offered as a one-click
# exclusion set in the UI ("ignore system folders"). Unlike SKIP_DIR_NAMES
# these are NOT skipped unconditionally — a user may genuinely want them —
# they are just seeded into the drive's exclusion list on request, where the
# exclusions engine matches bare names at any depth. Indexing a whole system
# disk (C:\, /) without these easily doubles or triples the file count.
SYSTEM_EXCLUDE_DIRS = [
    "Windows", "Program Files", "Program Files (x86)", "ProgramData",
    "AppData", "node_modules", "PerfLogs", "Recovery", "$WinREAgent",
]

# Cloud sync folder patterns. Matched case-insensitively against directory
# names; `startswith` so variants like "OneDrive - Acme Corp" also match.
CLOUD_DIR_PREFIXES = (
    "cloudstorage",        # ~/Library/CloudStorage/* (macOS Monterey+ hub)
    "mobile documents",    # ~/Library/Mobile Documents (iCloud Drive)
    "icloud drive",
    "onedrive",            # also OneDrive - <Tenant>
    "google drive",
    "googledrive",
    "dropbox",
    "pclouddrive",
    "box sync", "box-box",
    "creative cloud files",
    "mega", "megasync",
    "tresorit",
    "proton drive", "protondrive",
)


def is_cloud_dir(name: str) -> bool:
    n = name.lower()
    return any(n.startswith(p) for p in CLOUD_DIR_PREFIXES)


def nfc(s: str) -> str:
    """Fold a rel_path to Unicode NFC for cross-OS *comparison* only.

    macOS returns filenames decomposed (NFD: 'ç' = 'c' + combining cedilla),
    Windows and Linux use composed forms (NFC). The same file therefore has
    different rel_path *bytes* depending on the OS that indexed it, which
    silently broke every rel_path-keyed comparison across a Mac↔Windows sync:
    refresh re-hashed every accented file (reuse-cache miss), snapshot diff
    showed phantom delete+add pairs, and resolve_root's fingerprint could fail.

    We deliberately do NOT change what is stored: rel_path keeps the exact
    on-disk bytes the walk read, so any path reconstructed for I/O
    (root/rel_path) still matches the real file even on normalization-
    sensitive filesystems (exFAT/FAT), where an NFC lookup of an NFD on-disk
    name would fail. Only the in-memory comparisons below fold through nfc()."""
    return unicodedata.normalize("NFC", s)


# ---------- local staging for cloud-synced .db files ----------
#
# When the .db lives inside a cloud-synced folder (OneDrive / Google Drive /
# Dropbox — the recommended multi-machine setup), the sync client re-uploads
# the ever-changing .db/-wal continuously WHILE an index/refresh writes it,
# stealing disk and network bandwidth from the operation itself. Instead:
# copy the db to a local (non-synced) staging dir, let the indexer write
# there, and move the finished file back — one single upload at the end.

STAGING_DIR = Path.home() / ".drive-xray-staging"


def _path_in_cloud_dir(p: Path) -> bool:
    try:
        return any(is_cloud_dir(part) for part in Path(p).resolve().parts)
    except OSError:
        return False


def _wal_checkpoint_file(db: Path) -> None:
    """Fold -wal into the .db so a plain file copy/move carries every commit."""
    try:
        conn = sqlite3.connect(db, isolation_level=None)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    except Exception:
        pass


def _drop_db_sidecars(db: Path) -> None:
    for ext in ("-wal", "-shm", "-journal"):
        Path(str(db) + ext).unlink(missing_ok=True)


def stage_for_write(db: Path) -> tuple[Path, bool]:
    """Return (path_the_indexer_should_write, staged?). Staging only kicks in
    for dbs inside a cloud-synced folder; set DRIVE_XRAY_NO_STAGING=1 to
    disable. A staged copy left behind by an interrupted run is reused so the
    incremental checkpointing can resume instead of starting over."""
    if os.environ.get("DRIVE_XRAY_NO_STAGING", "").lower() in {"1", "true", "yes"}:
        return db, False
    if not _path_in_cloud_dir(db):
        return db, False
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    staged = STAGING_DIR / db.name
    try:
        if staged.exists() and (not db.exists()
                                or staged.stat().st_mtime >= db.stat().st_mtime):
            pass  # leftover from an interrupted run — resume from it
        elif db.exists():
            _wal_checkpoint_file(db)
            _drop_db_sidecars(staged)
            shutil.copy2(db, staged)
        else:
            staged.unlink(missing_ok=True)
            _drop_db_sidecars(staged)
    except OSError:
        return db, False   # staging unavailable — write in place as before
    return staged, True


def finalize_staged(staged: Path, db: Path) -> str:
    """Publish the finished staged db back into the cloud folder.

    When the destination exists this goes THROUGH SQLite instead of moving the
    file, and the difference is not cosmetic.

    shutil.move replaces the directory entry, so the destination gets a new
    inode and any connection another process holds is left on the old,
    unlinked one. In media-catalog that surfaced as "attempt to write a
    readonly database" on every write. Here it is quieter and worse: the write
    SUCCEEDS, against a file nothing can ever read again. Verified — a table
    created through such a connection commits without error and is absent from
    the file on disk.

    Connection.backup() copies page by page into the existing file, so it keeps
    its identity and SQLite's locking decides when the write is safe: a reader
    mid-query blocks rather than being torn away, and a writer holding the file
    makes this fail loudly instead of losing data in silence.

    Retries — sync clients briefly lock files they are scanning.
    """
    _wal_checkpoint_file(staged)
    _drop_db_sidecars(staged)

    if not db.exists():
        # nothing can hold a file that is not there; a move is cheaper and
        # there is no identity to preserve
        try:
            db.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged), str(db))
            return f"moved to {db}"
        except OSError as e:
            return f"could not publish ({e}) — db kept at {staged}"

    last_err = ""
    for attempt in range(5):
        err: Exception | None = None
        src = dst = None
        try:
            src = sqlite3.connect(staged)
            dst = sqlite3.connect(db)
            dst.execute("PRAGMA busy_timeout=30000")
            src.backup(dst)
            dst.commit()
        except sqlite3.Error as e:
            err = e
        finally:
            for c in (src, dst):
                if c is not None:
                    try:
                        c.close()
                    except sqlite3.Error:
                        pass

        # Every filesystem operation below happens AFTER those handles are
        # closed. Windows refuses to delete or move a file that any process
        # still has open (WinError 32), so doing this inside the try -- with
        # `src` still attached to `staged` -- left the staged copy behind and
        # turned the corrupt-destination path into a silent no-op.
        if err is None:
            staged.unlink(missing_ok=True)
            return f"published into {db}"

        # The destination is not a readable database — a truncated sync, a
        # failed download, a corrupt file. There is no identity worth
        # preserving in rubble, and refusing to publish would strand the
        # finished work in the staging dir.
        msg = str(err).lower()
        if isinstance(err, sqlite3.DatabaseError) and (
                "not a database" in msg or "malformed" in msg):
            try:
                _drop_db_sidecars(db)
                shutil.move(str(staged), str(db))
                return f"replaced an unreadable {db.name}"
            except OSError as move_err:
                return f"could not publish ({move_err}) — db kept at {staged}"

        last_err = str(err)
        time.sleep(2 * (attempt + 1))

    # Deliberately does NOT fall back to a move here. Reaching this means the
    # destination is a real database that is locked or busy, i.e. something
    # else is using it right now -- which is precisely the case a move would
    # damage. Better to keep the work and say so.
    return f"could not publish ({last_err}) — db kept at {staged}"


@contextlib.contextmanager
def staged_db(db: Path):
    """Run a write against a local copy, then move the finished file back.

    Yields the path to write to. Outside a cloud-synced folder it yields `db`
    unchanged and does nothing, so it is safe to wrap every writer.

    It is also safe to NEST: the inner call sees a path inside STAGING_DIR,
    which is not a cloud folder, so it becomes a no-op. That is what lets the
    app stage before spawning a subprocess while the subprocess also stages
    internally, without two copies fighting over the same file.

    There is deliberately no try/finally. On an exception the staged copy is
    left where it is and the cloud db is not touched: an interrupted index can
    resume from the staged file next time, and a half-written database never
    reaches the folder other machines sync from. Adding `finally` here would
    publish exactly the corrupt state this exists to prevent.
    """
    target, staged = stage_for_write(Path(db))
    yield target
    if staged:
        finalize_staged(target, Path(db))


# ---------------------------------------------------------------------------
# Auto-tag rules — map sets of file extensions to a human label.
#
# The built-in defaults below apply unless the user's editable file at
# AUTO_TAGS_YAML_PATH (~/.config/drive-xray/auto_tags.yaml) says otherwise,
# category by category -- see get_auto_tag_rules. Format:
# <tag>: [ext1, ext2, ...].
# Compound extensions (fastq.gz, vcf.gz, tar.gz …) are handled by _file_ext().
# Rules apply in order; a folder can receive multiple tags.
# ---------------------------------------------------------------------------
DEFAULT_AUTO_TAG_RULES: list[tuple[frozenset, str]] = [
    # Genomics — sequencing technology / data type
    (frozenset({"pod5", "fast5", "blow5"}),
        "nanopore"),
    (frozenset({"fastq", "fq", "fastq.gz", "fq.gz",
                "bam", "bai", "cram", "crai", "sam"}),
        "NGS"),
    (frozenset({"vcf", "bcf", "gvcf", "vcf.gz", "gvcf.gz", "bcf.gz"}),
        "variantes"),
    (frozenset({"bed", "bedgraph", "bigwig", "bw", "bigbed", "bb",
                "gtf", "gff", "gff3", "gff2",
                "fasta", "fa", "fna", "faa", "ffn"}),
        "genómica"),
    # Medical imaging
    (frozenset({"dcm", "dicom"}),
        "imagiologia"),
    # Documents
    (frozenset({"pdf"}),
        "PDF"),
    (frozenset({"docx", "doc", "odt", "rtf", "pages", "tex"}),
        "documentos"),
    (frozenset({"xlsx", "xls", "ods", "csv", "tsv"}),
        "tabelas"),
    (frozenset({"pptx", "ppt", "odp", "key"}),
        "apresentações"),
    # Email, by what each program leaves on disk:
    #   Outlook, Windows  pst (archive), ost (cache), nst (group mail), msg
    #   Outlook, Mac      olm (export); olk14*/olk15* in the profile's Data:
    #                     Message (headers), MsgSource (full MIME message),
    #                     MsgAttach (attachments)
    #   Apple Mail        emlx / partial.emlx per message, emlxpart for an
    #                     attachment kept apart, .mbox (a folder: found by its
    #                     name in a search)
    #   Thunderbird       msf (the index beside each mailbox)
    #   Windows Mail      hxd (HxStore.hxd, the Windows 10/11 Mail app)
    #   Eudora, Windows   mbx
    #   other             eml, dbx (Outlook Express), nsf (Lotus Notes)
    # Thunderbird's mailboxes, Eudora for Mac's and the "mbox" inside an
    # Apple Mail export have NO extension; EXTENSIONLESS_KINDS recognises
    # them by where they live.
    (frozenset({"pst", "ost", "nst", "msg", "olm",
                "olk14message", "olk15message", "olk14msgsource",
                "olk15msgsource", "olk14msgattach", "olk15msgattach",
                "emlx", "emlxpart", "eml", "mbox", "msf", "mbx", "dbx",
                "nsf", "hxd"}),
        "email"),
    # Media
    (frozenset({"mp3", "flac", "wav", "ogg", "aac", "m4a",
                "opus", "wma", "alac", "aiff"}),
        "música"),
    (frozenset({"avi", "mp4", "mkv", "mov", "wmv", "webm",
                "m4v", "mpg", "mpeg", "mts", "ts", "vob"}),
        "vídeo"),
    (frozenset({"jpg", "jpeg", "png", "gif", "tiff", "tif",
                "heic", "heif", "raw", "cr2", "nef", "arw",
                "dng", "orf", "rw2", "bmp", "webp"}),
        "imagens"),
    # Code / scripts
    (frozenset({"py", "r", "rmd", "qmd", "ipynb", "jl", "m", "scala"}),
        "código"),
    (frozenset({"sh", "bash", "zsh", "fish", "ps1", "cmd", "bat", "nf"}),
        "scripts"),
    # Archives / databases
    (frozenset({"zip", "tar", "gz", "bz2", "xz", "7z", "rar",
                "tar.gz", "tar.bz2", "tar.xz"}),
        "arquivo"),
    (frozenset({"db", "sqlite", "sqlite3"}),
        "base de dados"),
    # Games — disc images and cartridge dumps that stand for a whole title
    (frozenset({"iso", "nsp", "xci", "nsz", "xcz", "wbfs", "rvz", "wad",
                "cso", "chd", "pkg", "gb", "gba", "gbc", "nds", "3ds",
                "z64", "n64", "v64", "nes", "sfc", "smc", "gcm", "rpx",
                "wux"}),
        "jogos"),
]

# Back-compat alias (older code / tests referenced AUTO_TAG_RULES directly).
AUTO_TAG_RULES = DEFAULT_AUTO_TAG_RULES

# Kept in sync with CONFIG_PATH's directory (defined later in the file); set
# directly here to avoid a load-order dependency on that later definition.
AUTO_TAGS_YAML_PATH = Path.home() / ".config" / "drive-xray" / "auto_tags.yaml"


def _rules_to_ordered_dict(rules: list[tuple[frozenset, str]]) -> dict:
    """{tag: [ext, ...]} preserving rule order, for YAML round-tripping.
    Extensions are sorted for stable output."""
    return {tag: sorted(exts) for exts, tag in rules}


# Files with NO extension that still belong to a category, recognised by the
# folders they sit in. Each entry: (category, regex on the rel_path, coarse
# SQL LIKE patterns on LOWER(full_path) that every match satisfies).
#
# Mail is the case that needs it: Thunderbird (and Postbox / SeaMonkey, built
# on it) keeps each folder as an mbox file named just "Inbox", "Sent" ...;
# Eudora for Mac named its mailboxes "In", "Out", "Trash"; an Apple Mail
# export puts the messages in a file called "mbox" inside the .mbox folder.
# An extension rule cannot see any of them.
EXTENSIONLESS_KINDS: list[tuple[str, "re.Pattern[str]", tuple[str, ...]]] = [
    ("email",
     re.compile(r"(?:^|/)(?:\.?thunderbird|postbox|seamonkey|icedove)/"
                r"(?:profiles/)?[^/]+/(?:mail|imapmail)/"
                r"|(?:^|/)eudora folder/mail folder/"
                r"|\.mbox/mbox$", re.IGNORECASE),
     ("%/mail/%", "%/imapmail/%", "%eudora folder/mail folder/%",
      "%.mbox/mbox")),
]


def extensionless_kind(rel_path: str) -> str | None:
    """The category of a file that has no extension, from where it lives;
    None for anything else (including every file that has an extension)."""
    rel = str(rel_path or "").replace("\\", "/")
    if _file_ext(rel.rsplit("/", 1)[-1]):
        return None
    for kind, rx, _likes in EXTENSIONLESS_KINDS:
        if rx.search(rel):
            return kind
    return None


def get_auto_tag_rules() -> list[tuple[frozenset, str]]:
    """The active auto-tag rules: the user's file merged over the defaults.

    The file used to replace the defaults entirely, and `dx auto-tags --init`
    writes it as a full copy of them. So the taxonomy froze on the day the
    file was made: a user whose file predated `jogos` and `email` saw
    neither, `kind:email` failed with "unknown kind", and nothing said why.

    Now the file decides, per category:
      * a category it lists uses the file's extensions (its order first);
      * a category it lists with an empty list ([] or nothing) is turned off;
      * a built-in category it does not mention keeps its built-in rule,
        minus any extension the file has already given to another category,
        so moving `iso` from jogos to arquivo still moves it.
    Names are compared ignoring case. Never raises: an unreadable file falls
    back to the defaults.
    """
    if not AUTO_TAGS_YAML_PATH.exists():
        return DEFAULT_AUTO_TAG_RULES
    try:
        data = yaml.safe_load(AUTO_TAGS_YAML_PATH.read_text(encoding="utf-8"))
    except Exception:
        return DEFAULT_AUTO_TAG_RULES
    if not isinstance(data, dict) or not data:
        return DEFAULT_AUTO_TAG_RULES

    rules: list[tuple[frozenset, str]] = []
    named: set[str] = set()
    claimed: set[str] = set()
    try:
        for tag, exts in data.items():
            named.add(str(tag).casefold())
            clean = frozenset(
                str(e).lower().lstrip(".").strip()
                for e in (exts or []) if str(e).strip()
            )
            if clean:
                rules.append((clean, str(tag)))
                claimed |= clean
    except Exception:
        return DEFAULT_AUTO_TAG_RULES
    for exts, tag in DEFAULT_AUTO_TAG_RULES:
        if tag.casefold() in named:
            continue
        left = frozenset(exts - claimed)
        if left:
            rules.append((left, tag))
    return rules or DEFAULT_AUTO_TAG_RULES


def _active_compounds(rules: list[tuple[frozenset, str]]) -> tuple[str, ...]:
    """Compound extensions (those containing a dot, e.g. fastq.gz) present in
    the active rules — longest first so `_file_ext` matches greedily."""
    compounds = {e for exts, _ in rules for e in exts if "." in e}
    return tuple(sorted(compounds, key=lambda c: (-c.count("."), -len(c), c)))


def write_default_auto_tag_rules(overwrite: bool = False) -> Path:
    """Write the built-in defaults to AUTO_TAGS_YAML_PATH as an editable
    template and return the path. If the file already exists and overwrite is
    False, leaves it untouched (still returns the path)."""
    if AUTO_TAGS_YAML_PATH.exists() and not overwrite:
        return AUTO_TAGS_YAML_PATH
    AUTO_TAGS_YAML_PATH.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# drive-xray auto-tag rules — edit freely.\n"
        "# Format:  <tag>: [ext1, ext2, ...]\n"
        "# Extensions are case-insensitive; compound extensions like\n"
        "# fastq.gz / vcf.gz / tar.gz work. A folder gets a tag when it\n"
        "# contains at least one file with a matching extension.\n"
        "# A built-in category this file does not mention still applies,\n"
        "# so new ones in later versions appear on their own; list one\n"
        "# with [] to turn it off.\n"
        "# Delete this file to restore the built-in defaults.\n\n"
    )
    body = yaml.safe_dump(
        _rules_to_ordered_dict(DEFAULT_AUTO_TAG_RULES),
        default_flow_style=None, sort_keys=False, allow_unicode=True,
    )
    AUTO_TAGS_YAML_PATH.write_text(header + body, encoding="utf-8")
    return AUTO_TAGS_YAML_PATH


def _file_ext(name: str, compounds: tuple[str, ...] | None = None) -> str:
    """Return the meaningful extension of a filename.
    Handles compound extensions (fastq.gz, vcf.gz, tar.gz …). `compounds`
    should be longest-first; when None, a built-in default set is used."""
    if compounds is None:
        compounds = ("fastq.gz", "fq.gz", "vcf.gz", "gvcf.gz", "bcf.gz",
                     "tar.gz", "tar.bz2", "tar.xz")
    low = name.lower()
    for compound in compounds:
        if low.endswith("." + compound):
            return compound
    dot = low.rfind(".")
    return low[dot + 1:] if dot >= 0 else ""


def compute_auto_tags(db_path: "Path") -> dict[str, list[str]]:
    """Derive tags per folder from file extensions in the latest snapshot.
    Uses the active rules (user YAML override or built-in defaults). Returns
    {rel_path: [tag, ...]}. Result is not persisted — callers should cache it
    (e.g. in st.session_state keyed by db mtime)."""
    if not db_path.exists():
        return {}
    try:
        conn = sqlite3.connect(db_path)
        rows = conn.execute("""
            SELECT e.rel_path
            FROM entries e
            WHERE e.snapshot_id = (SELECT MAX(id) FROM snapshots)
              AND e.is_dir = 0
              AND e.error IS NULL
        """).fetchall()
        conn.close()
    except Exception:
        return {}

    rules = get_auto_tag_rules()
    compounds = _active_compounds(rules)

    from collections import defaultdict
    folder_exts: dict[str, set] = defaultdict(set)
    for (rp,) in rows:
        slash = rp.rfind("/")
        parent = rp[:slash] if slash >= 0 else "."
        name = rp[slash + 1:] if slash >= 0 else rp
        ext = _file_ext(name, compounds)
        if ext:
            folder_exts[parent].add(ext)

    result: dict[str, list[str]] = {}
    for folder, exts in folder_exts.items():
        tags = [tag for rule_exts, tag in rules if exts & rule_exts]
        if tags:
            result[folder] = tags
    return result


_INT64_MAX = 0x7FFFFFFFFFFFFFFF
_UINT64_MOD = 0x10000000000000000


def _i64(n: int | None) -> int | None:
    """SQLite INTEGER is signed 64-bit. macOS reports st_ino / st_dev as
    Python ints that may exceed 2^63-1 on exFAT/NTFS/some APFS volumes
    (raises OverflowError on insert). Wrap to signed range while preserving
    uniqueness (a→a-2^64 is a bijection)."""
    if n is None:
        return None
    if n > _INT64_MAX:
        return n - _UINT64_MOD
    return n


# ---------- hashing ----------

def partial_hash(path: Path, size: int) -> bytes | None:
    """v2: BLAKE2b of size + first 64KB + middle 64KB + last 64KB.

    Returns 16 raw bytes, or None on OSError. Empty files get a deterministic
    digest of just the size header so they all compare equal.
    """
    h = hashlib.blake2b(digest_size=16)
    h.update(size.to_bytes(8, "little"))
    if size == 0:
        return h.digest()
    try:
        with path.open("rb") as f:
            if size <= 3 * PARTIAL_CHUNK:
                h.update(f.read())
            else:
                h.update(f.read(PARTIAL_CHUNK))                   # head
                f.seek(size // 2 - PARTIAL_CHUNK // 2)            # middle
                h.update(f.read(PARTIAL_CHUNK))
                f.seek(-PARTIAL_CHUNK, os.SEEK_END)               # tail
                h.update(f.read(PARTIAL_CHUNK))
    except OSError:
        return None
    return h.digest()


def full_hash(path: Path) -> bytes | None:
    """BLAKE2b of the full file. Returns 32 raw bytes, or None on OSError."""
    h = hashlib.blake2b(digest_size=32)
    try:
        with path.open("rb") as f:
            while chunk := f.read(READ_CHUNK):
                h.update(chunk)
    except OSError:
        return None
    return h.digest()


# ---------- db schema ----------

# Schema v5 — path interning ("Tier 3"):
#   * new `paths(id, parent_id, segment)` table — each unique directory or
#     file name lives once. Common prefixes ("Users/rleite/...") shared.
#   * `entries.path_id` references `paths(id)`. `rel_path` stayed as a
#     denormalized cache column so existing queries kept working unchanged,
#     but the heavy `UNIQUE INDEX (snapshot_id, rel_path)` is replaced by
#     `UNIQUE INDEX (snapshot_id, path_id)` — int+int rather than int+text.
#     On a 770k-file db this typically cuts ~20–25% off the total .db size.
#   * `paths` is **global** across snapshots: same string ⇒ same path_id,
#     which also makes `diff` cleaner (path_id equality is a fast int join).
#
# Schema v7 — de-duplicated paths ("Snapshots V2", phase 1):
#   v5 left `rel_path` on every entries row, so the full path text was stored
#   once *per snapshot per file* even though `paths` already held one row per
#   distinct path. With weekly snapshots and the default retention (~22 kept)
#   that is the single largest source of waste in the file — measured at 36%
#   of the whole entries footprint on realistic 80-char paths.
#   v7 stores the path text exactly once:
#   * `paths.full_path` materializes the path (so reads stay a plain int join
#     instead of a recursive CTE — `parent_id`/`segment` remain the interning
#     key), and
#   * the physical table becomes `entries_core`, WITHOUT `rel_path`, while a
#     VIEW named `entries` re-exposes the original 14 columns in the original
#     order. Every read query therefore keeps working untouched; only the
#     write paths (INSERT/UPDATE/DELETE) target `entries_core` directly.
SCHEMA = """
CREATE TABLE IF NOT EXISTS drive (
    id INTEGER PRIMARY KEY,
    label TEXT,
    root_path TEXT NOT NULL,
    indexed_at TEXT NOT NULL,
    total_files INTEGER,
    total_dirs INTEGER,
    total_size INTEGER,
    hash_version INTEGER,
    opt_one_fs INTEGER,
    opt_skip_cloud INTEGER
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    taken_at TEXT NOT NULL,
    label TEXT,
    total_files INTEGER,
    total_dirs INTEGER,
    total_size INTEGER,
    hash_version INTEGER,
    opt_one_fs INTEGER,
    opt_skip_cloud INTEGER
);
CREATE TABLE IF NOT EXISTS paths (
    id INTEGER PRIMARY KEY,
    parent_id INTEGER REFERENCES paths(id),
    segment TEXT NOT NULL,
    full_path TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_paths_parent_seg
    ON paths(parent_id, segment);
CREATE TABLE IF NOT EXISTS entries_core (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    path_id INTEGER REFERENCES paths(id),
    parent_id INTEGER REFERENCES entries_core(id),
    is_dir INTEGER NOT NULL,
    size INTEGER,
    mtime REAL,
    partial_hash BLOB,
    full_hash BLOB,
    is_symlink INTEGER DEFAULT 0,
    error TEXT,
    inode INTEGER,
    device INTEGER
);
-- Compatibility view: same 14 columns, same order as the pre-v7 `entries`
-- table, with rel_path served from `paths`. Reads are unchanged; writes go
-- to `entries_core` (see _core_writes / the INSERT in index_drive).
CREATE VIEW IF NOT EXISTS entries AS
    SELECT c.id, c.snapshot_id, p.full_path AS rel_path, c.path_id,
           c.parent_id, c.is_dir, c.size, c.mtime, c.partial_hash,
           c.full_hash, c.is_symlink, c.error, c.inode, c.device
    FROM entries_core c LEFT JOIN paths p ON p.id = c.path_id;
CREATE UNIQUE INDEX IF NOT EXISTS idx_snap_path_id
    ON entries_core(snapshot_id, path_id);
CREATE INDEX IF NOT EXISTS idx_snap_parent
    ON entries_core(snapshot_id, parent_id);
CREATE INDEX IF NOT EXISTS idx_snap_size_partial
    ON entries_core(snapshot_id, size, partial_hash) WHERE is_dir=0;
CREATE INDEX IF NOT EXISTS idx_full ON entries_core(full_hash);
CREATE INDEX IF NOT EXISTS idx_snap_inode
    ON entries_core(snapshot_id, inode, device);
CREATE TABLE IF NOT EXISTS folder_meta (
    rel_path TEXT PRIMARY KEY,
    tags     TEXT NOT NULL DEFAULT '[]',
    note     TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS exclusions (rel_path TEXT PRIMARY KEY);
"""


def get_exclusions(db_path) -> list[str]:
    """User-configured folder exclusions (rel_path prefixes) for this drive."""
    try:
        conn = sqlite3.connect(db_path)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "exclusions" not in tables:
            conn.close()
            return []
        rows = [r[0] for r in conn.execute(
            "SELECT rel_path FROM exclusions ORDER BY rel_path")]
        conn.close()
        return rows
    except Exception:
        return []


def set_exclusions(db_path, rel_paths: list[str]) -> None:
    """Replace the exclusion list. Paths are drive-root-relative; forward
    slashes; no leading/trailing slash."""
    clean = sorted({p.strip().strip("/").replace("\\", "/")
                    for p in rel_paths if p.strip().strip("/")})
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS exclusions (rel_path TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM exclusions")
    conn.executemany("INSERT OR IGNORE INTO exclusions (rel_path) VALUES (?)",
                     [(p,) for p in clean])
    conn.commit()
    conn.close()


def _migrate_to_v3(conn: sqlite3.Connection) -> bool:
    """If `entries` is still v2 (has `name`/`parent_path` columns, hex hashes),
    rebuild it to v3. Returns True if a migration ran."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
    needs_migration = ("name" in cols) or ("parent_path" in cols)
    if not needs_migration:
        return False

    # empty-file partial hash: blake2b(size=0). Used to convert "EMPTY" strings.
    _eh = hashlib.blake2b(digest_size=16)
    _eh.update((0).to_bytes(8, "little"))
    empty_blob = _eh.digest()

    def hex_to_blob(s):
        if s is None:
            return None
        if s == "EMPTY":
            return empty_blob
        if s.startswith("ERR:"):
            return None  # store as NULL; original error string is lost
        try:
            return bytes.fromhex(s)
        except (ValueError, AttributeError):
            return None

    print("  migrating .db schema to v3 (compact paths + BLOB hashes)...",
          file=sys.stderr)
    t0 = time.time()

    # ensure v2-era columns are present so the SELECT below doesn't fail
    if "inode" not in cols:
        conn.execute("ALTER TABLE entries ADD COLUMN inode INTEGER")
    if "device" not in cols:
        conn.execute("ALTER TABLE entries ADD COLUMN device INTEGER")

    conn.executescript("""
        DROP TABLE IF EXISTS entries_v3_new;
        CREATE TABLE entries_v3_new (
            id INTEGER PRIMARY KEY,
            rel_path TEXT NOT NULL UNIQUE,
            parent_id INTEGER REFERENCES entries_v3_new(id),
            is_dir INTEGER NOT NULL,
            size INTEGER,
            mtime REAL,
            partial_hash BLOB,
            full_hash BLOB,
            is_symlink INTEGER DEFAULT 0,
            error TEXT,
            inode INTEGER,
            device INTEGER
        );
    """)

    # Pass 1: copy rows with parent_id=NULL (preserving ids), in batches
    BATCH = 10000
    batch = []
    n = 0
    for row in conn.execute(
        "SELECT id, rel_path, is_dir, size, mtime, partial_hash, full_hash,"
        " is_symlink, error, inode, device FROM entries"
    ):
        (oid, rp, isdir, sz, mt, ph, fh, sl, er, ino, dev) = row
        batch.append((oid, rp, isdir, sz, mt,
                      hex_to_blob(ph), hex_to_blob(fh),
                      sl or 0, er, ino, dev))
        if len(batch) >= BATCH:
            conn.executemany(
                "INSERT INTO entries_v3_new (id, rel_path, parent_id, is_dir,"
                " size, mtime, partial_hash, full_hash, is_symlink, error,"
                " inode, device) VALUES (?,?,NULL,?,?,?,?,?,?,?,?,?)",
                batch,
            )
            n += len(batch); batch.clear()
            print(f"\r    copied {n} rows", end="", file=sys.stderr)
    if batch:
        conn.executemany(
            "INSERT INTO entries_v3_new (id, rel_path, parent_id, is_dir,"
            " size, mtime, partial_hash, full_hash, is_symlink, error,"
            " inode, device) VALUES (?,?,NULL,?,?,?,?,?,?,?,?,?)",
            batch,
        )
        n += len(batch)

    # Pass 2: link parents. parent_path was the rel_path of the parent dir
    # (literal "." for root's children); look up by rel_path → id.
    rel_to_id = {rp: rid for rp, rid in
                 conn.execute("SELECT rel_path, id FROM entries_v3_new")}
    updates = []
    for oid, pp in conn.execute(
        "SELECT id, parent_path FROM entries WHERE parent_path IS NOT NULL"
    ):
        pid = rel_to_id.get(pp)
        if pid is not None:
            updates.append((pid, oid))
    if updates:
        conn.executemany(
            "UPDATE entries_v3_new SET parent_id=? WHERE id=?", updates
        )

    conn.executescript("""
        DROP TABLE entries;
        ALTER TABLE entries_v3_new RENAME TO entries;
        CREATE INDEX IF NOT EXISTS idx_size_partial ON entries(size, partial_hash) WHERE is_dir=0;
        CREATE INDEX IF NOT EXISTS idx_full ON entries(full_hash);
        CREATE INDEX IF NOT EXISTS idx_parent ON entries(parent_id);
        CREATE INDEX IF NOT EXISTS idx_inode ON entries(inode, device);
    """)
    conn.commit()
    print(f"\r    migrated {n} rows in {time.time()-t0:.1f}s",
          file=sys.stderr)
    return True


def _migrate_to_v4(conn: sqlite3.Connection) -> bool:
    """If `entries` is still v3 (no `snapshot_id`), add the `snapshots`
    table, seed one initial snapshot from the `drive` row, and rebuild
    `entries` with `snapshot_id` + composite UNIQUE(snapshot_id, rel_path)."""
    ent_cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
    if not ent_cols:
        return False  # fresh db — SCHEMA will create v4 directly
    if "snapshot_id" in ent_cols:
        return False  # already v4
    # ensure v4 snapshots table exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY,
            taken_at TEXT NOT NULL,
            label TEXT,
            total_files INTEGER,
            total_dirs INTEGER,
            total_size INTEGER,
            hash_version INTEGER,
            opt_one_fs INTEGER,
            opt_skip_cloud INTEGER
        )
    """)
    # seed initial snapshot from drive row (if there is one)
    drv = conn.execute(
        "SELECT label, indexed_at, total_files, total_dirs, total_size,"
        " hash_version, opt_one_fs, opt_skip_cloud FROM drive LIMIT 1"
    ).fetchone()
    if drv is None:
        # weird state — entries exist without a drive row. Make a synthetic
        # snapshot so the FK doesn't dangle.
        conn.execute(
            "INSERT INTO snapshots (taken_at, label, hash_version)"
            " VALUES (?, ?, ?)",
            (time.strftime("%Y-%m-%dT%H:%M:%S"), "(unknown)", 1),
        )
    else:
        conn.execute(
            "INSERT INTO snapshots (taken_at, label, total_files, total_dirs,"
            " total_size, hash_version, opt_one_fs, opt_skip_cloud)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (drv[1], drv[0], drv[2], drv[3], drv[4],
             drv[5], drv[6], drv[7]),
        )
    initial_sid = conn.execute(
        "SELECT id FROM snapshots ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]

    print(f"  migrating .db schema to v4 (snapshot support, initial sid={initial_sid})...",
          file=sys.stderr)
    t0 = time.time()
    conn.executescript("""
        DROP TABLE IF EXISTS entries_v4_new;
        CREATE TABLE entries_v4_new (
            id INTEGER PRIMARY KEY,
            snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
            rel_path TEXT NOT NULL,
            parent_id INTEGER REFERENCES entries_v4_new(id),
            is_dir INTEGER NOT NULL,
            size INTEGER,
            mtime REAL,
            partial_hash BLOB,
            full_hash BLOB,
            is_symlink INTEGER DEFAULT 0,
            error TEXT,
            inode INTEGER,
            device INTEGER
        );
    """)
    # copy with snapshot_id = initial_sid, preserving ids and parent_id
    n = conn.execute(
        "INSERT INTO entries_v4_new (id, snapshot_id, rel_path, parent_id,"
        " is_dir, size, mtime, partial_hash, full_hash, is_symlink, error,"
        " inode, device)"
        " SELECT id, ?, rel_path, parent_id, is_dir, size, mtime,"
        " partial_hash, full_hash, is_symlink, error, inode, device"
        " FROM entries",
        (initial_sid,),
    ).rowcount
    conn.executescript("""
        DROP TABLE entries;
        ALTER TABLE entries_v4_new RENAME TO entries;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_snap_path ON entries(snapshot_id, rel_path);
        CREATE INDEX IF NOT EXISTS idx_snap_parent ON entries(snapshot_id, parent_id);
        CREATE INDEX IF NOT EXISTS idx_snap_size_partial ON entries(snapshot_id, size, partial_hash) WHERE is_dir=0;
        CREATE INDEX IF NOT EXISTS idx_full ON entries(full_hash);
        CREATE INDEX IF NOT EXISTS idx_snap_inode ON entries(snapshot_id, inode, device);
    """)
    conn.commit()
    print(f"    migrated {n} rows in {time.time()-t0:.1f}s", file=sys.stderr)
    return True


def _migrate_to_v5(conn: sqlite3.Connection) -> bool:
    """If `entries` is at v4 (no `path_id` column or the heavy
    `idx_snap_path` UNIQUE index still around), upgrade to v5 path-interning:
        * build the `paths` table from existing `rel_path` strings,
        * populate `entries.path_id`,
        * replace `idx_snap_path` (UNIQUE on text) with `idx_snap_path_id`
          (UNIQUE on int) — the actual space win.

    Idempotent: if `path_id` already populated and `idx_snap_path` is gone,
    returns False without doing work.
    """
    ent_cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
    if not ent_cols:
        return False  # fresh db — SCHEMA will create v5 directly
    if "snapshot_id" not in ent_cols:
        return False  # not v4 yet; v4 migration must run first
    has_path_id = "path_id" in ent_cols
    has_old_idx = any(r[1] == "idx_snap_path" for r in
                       conn.execute("PRAGMA index_list(entries)"))
    if has_path_id and not has_old_idx:
        return False  # already v5

    print("  migrating .db schema to v5 (path interning)...", file=sys.stderr)
    t0 = time.time()

    conn.execute(
        "CREATE TABLE IF NOT EXISTS paths ("
        "id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES paths(id),"
        " segment TEXT NOT NULL, full_path TEXT)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_paths_parent_seg"
        " ON paths(parent_id, segment)"
    )
    if not has_path_id:
        conn.execute("ALTER TABLE entries ADD COLUMN path_id INTEGER")

    # Build cache rel_path → path_id, inserting as needed.
    # cache[""] is the root path_id (segment=".", parent=NULL).
    cache: dict[str, int] = {}
    cur = conn.cursor()

    def intern(rel_path: str) -> int:
        if rel_path in cache:
            return cache[rel_path]
        if rel_path in (".", ""):
            cur.execute(
                "INSERT INTO paths (parent_id, segment) VALUES (NULL, '.')"
            )
            pid = cur.lastrowid
            cache["."] = pid
            cache[""] = pid
            return pid
        parts = rel_path.split("/")
        parent_id = intern(".")
        for i, seg in enumerate(parts):
            key = "/".join(parts[: i + 1])
            if key in cache:
                parent_id = cache[key]
                continue
            cur.execute(
                "INSERT INTO paths (parent_id, segment) VALUES (?, ?)",
                (parent_id, seg),
            )
            parent_id = cur.lastrowid
            cache[key] = parent_id
        return parent_id

    # Walk every entry exactly once across all snapshots; intern its rel_path.
    n = 0
    for row in conn.execute(
        "SELECT id, rel_path FROM entries WHERE path_id IS NULL"
    ):
        eid, rp = row
        pid = intern(rp)
        cur.execute("UPDATE entries SET path_id=? WHERE id=?", (pid, eid))
        n += 1

    # Now we can safely swap the indexes.
    conn.execute("DROP INDEX IF EXISTS idx_snap_path")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_snap_path_id"
        " ON entries(snapshot_id, path_id)"
    )
    conn.commit()
    print(f"    interned {n} entries in {time.time()-t0:.1f}s",
          file=sys.stderr)
    return True


QUARANTINE_DIR = Path.home() / ".drive-xray-quarantine"
AUDIT_LOG = Path.home() / ".config" / "drive-xray" / "audit.jsonl"


def _append_audit(record: dict) -> None:
    """Append one JSON line to the persistent audit log; silently ignored on error."""
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a", encoding="utf-8") as _f:
            _f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def verify_file(root_path: Path, rel_path: str, expected_size: int) -> dict:
    """Check a file still exists on disk with the expected size.

    Returns {"ok": bool, "full_path": str, "reason": str | None}.
    `reason` is None on success; otherwise "not_found" or "size_mismatch …".
    """
    full = root_path / rel_path
    try:
        st_result = full.stat()
    except FileNotFoundError:
        return {"ok": False, "full_path": str(full), "reason": "not_found"}
    except Exception as exc:
        return {"ok": False, "full_path": str(full), "reason": str(exc)}
    if st_result.st_size != expected_size:
        return {
            "ok": False,
            "full_path": str(full),
            "reason": (
                f"size_mismatch (db={expected_size}, disk={st_result.st_size})"
            ),
        }
    return {"ok": True, "full_path": str(full), "reason": None}


def execute_file_action(
    full_path: str,
    action: str,
    root_path: Path | None = None,
    db_path: str = "",
    quarantine_dir: Path | str | None = None,
    dest_name: str | None = None,
) -> dict:
    """Move a file to quarantine or delete it permanently.

    action: "quarantine" | "delete"
    root_path: when supplied, the target must be inside this directory (path
               containment check prevents acting on files outside the drive).
    quarantine_dir / dest_name: override the destination, so a cleanup plan
               lands in the same per-run folder and under the same names its
               generated script would have used. Default to the flat
               QUARANTINE_DIR and the file's own name.
    Returns {"ok": bool, "full_path": str, "dest": str | None, "error": str | None}.
    Every completed action (ok or error) is appended to AUDIT_LOG.
    """
    # Use the original path for all file operations (do NOT resolve — symlinks in
    # /Volumes/... on macOS resolve to internal paths that break the containment check
    # and would operate on the symlink *target* instead of the entry itself).
    p = Path(full_path)

    # Containment check — os.path.abspath normalises without following symlinks,
    # so /Volumes/DriveName/file stays under /Volumes/DriveName even on macOS.
    if root_path is not None:
        p_abs   = Path(os.path.abspath(full_path))
        root_abs = Path(os.path.abspath(str(root_path)))
        try:
            p_abs.relative_to(root_abs)
        except ValueError:
            result = {
                "ok": False, "full_path": full_path, "dest": None,
                "error": f"path_outside_root: {full_path!r} not under {root_path!r}",
            }
            _append_audit({
                "ts": datetime.datetime.now().isoformat(),
                "action": action, "src": full_path, "dest": None,
                "db": db_path, **{k: result[k] for k in ("ok", "error")},
            })
            return result

    if not p.exists() and not p.is_symlink():
        result = {"ok": False, "full_path": full_path, "dest": None,
                  "error": "not_found"}
        _append_audit({
            "ts": datetime.datetime.now().isoformat(),
            "action": action, "src": full_path, "dest": None,
            "db": db_path, "ok": False, "error": "not_found",
        })
        return result

    try:
        if action == "quarantine":
            qdir = Path(quarantine_dir) if quarantine_dir else QUARANTINE_DIR
            qdir.mkdir(parents=True, exist_ok=True)
            dest = qdir / (dest_name or p.name)
            if dest.exists():
                dest = qdir / f"{dest.stem}_{int(time.time())}{dest.suffix}"
            shutil.move(str(p), str(dest))
            result = {"ok": True, "full_path": full_path, "dest": str(dest), "error": None}
        else:
            p.unlink()
            result = {"ok": True, "full_path": full_path, "dest": None, "error": None}
    except Exception as exc:
        result = {"ok": False, "full_path": full_path, "dest": None, "error": str(exc)}

    _append_audit({
        "ts": datetime.datetime.now().isoformat(),
        "action": action,
        "src": full_path,
        "dest": result.get("dest"),
        "db": db_path,
        "ok": result["ok"],
        "error": result["error"],
    })
    return result


# ---------- central registry ----------

REGISTRY_PATH = Path.home() / ".config" / "drive-xray" / "registry.json"
CONFIG_PATH = Path.home() / ".config" / "drive-xray" / "config.json"
_DEFAULT_DB_DIR = Path.home() / "tools" / "drive-xray"


def _registry_load() -> dict:
    if REGISTRY_PATH.exists():
        try:
            return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": 1, "drives": {}}


def _registry_save(data: dict) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _registry_disabled() -> bool:
    return os.environ.get("DRIVE_XRAY_NO_REGISTRY", "").lower() in {"1", "true", "yes"}


def registry_register(db_path: Path, label: str, root: Path) -> None:
    """Record a drive db in the central registry."""
    if _registry_disabled():
        return
    data = _registry_load()
    data["drives"][str(db_path.resolve())] = {
        "label": label,
        "root": str(root),
        "last_indexed": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _registry_save(data)


def registry_list() -> list[dict]:
    """Return all registered drives (sorted by label). Each dict has:
    db (Path), label, root, last_indexed, exists (bool)."""
    data = _registry_load()
    result = []
    for db_str, meta in data.get("drives", {}).items():
        db = Path(db_str)
        result.append({
            "db": db,
            "label": meta.get("label", db.stem),
            "root": meta.get("root", ""),
            "last_indexed": meta.get("last_indexed", ""),
            "exists": db.exists(),
        })
    result.sort(key=lambda x: x["label"].lower())
    return result


def registry_remove(db_path: Path) -> None:
    """Remove a drive from the registry (called on delete)."""
    data = _registry_load()
    key = str(db_path.resolve())
    if key in data.get("drives", {}):
        del data["drives"][key]
        _registry_save(data)


# ---------- folder tags + notes ----------
# Primary store: folder_meta table inside the .db file (portable).
# Secondary store: registry JSON (index for cross-drive search without
# opening every .db; kept in sync by tags_set / embed_meta_in_db).

def _db_meta_write(db_path: Path, rel_path: str,
                   tags: list[str], note: str) -> None:
    """Write one folder_meta row directly to the .db (no open_db overhead)."""
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS folder_meta ("
                     "rel_path TEXT PRIMARY KEY, tags TEXT NOT NULL DEFAULT '[]',"
                     " note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')")
        now = datetime.datetime.now().isoformat(timespec="seconds")
        if tags or note.strip():
            conn.execute(
                "INSERT OR REPLACE INTO folder_meta (rel_path, tags, note, updated_at)"
                " VALUES (?,?,?,?)",
                (rel_path, json.dumps(tags), note.strip(), now),
            )
        else:
            conn.execute("DELETE FROM folder_meta WHERE rel_path=?", (rel_path,))
        conn.commit()
        conn.close()
    except Exception:
        pass


def tags_get(db_path: Path) -> dict[str, list[str]]:
    """Return {rel_path: [tag, ...]} for all tagged folders.
    Prefers .db (portable); falls back to registry."""
    if db_path.exists():
        try:
            conn = sqlite3.connect(db_path)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "folder_meta" in tables:
                rows = conn.execute(
                    "SELECT rel_path, tags FROM folder_meta"
                    " WHERE tags IS NOT NULL AND tags != '[]'"
                ).fetchall()
                conn.close()
                if rows:
                    return {rp: json.loads(tgs) for rp, tgs in rows}
            conn.close()
        except Exception:
            pass
    # fall back to registry
    data = _registry_load()
    key = str(db_path.resolve())
    return dict(data.get("drives", {}).get(key, {}).get("folder_tags", {}))


def notes_get(db_path: Path, rel_path: str) -> str:
    """Return the note for one folder (empty string if none)."""
    if db_path.exists():
        try:
            conn = sqlite3.connect(db_path)
            row = conn.execute(
                "SELECT note FROM folder_meta WHERE rel_path=?", (rel_path,)
            ).fetchone()
            conn.close()
            if row:
                return row[0] or ""
        except Exception:
            pass
    data = _registry_load()
    key = str(db_path.resolve())
    return data.get("drives", {}).get(key, {}).get("folder_notes", {}).get(rel_path, "")


def notes_get_all(db_path: Path) -> dict[str, str]:
    """Return {rel_path: note} for every noted folder in one query. The UI
    renders one treemap cell per folder and used to call notes_get() (a fresh
    sqlite connection) for each — hundreds of connect/query/close per rerun on
    a large drive. Fetch them all at once and look up in memory instead."""
    if db_path.exists():
        try:
            conn = sqlite3.connect(db_path)
            rows = conn.execute(
                "SELECT rel_path, note FROM folder_meta"
                " WHERE note IS NOT NULL AND note != ''"
            ).fetchall()
            conn.close()
            if rows:
                return {rp: (nt or "") for rp, nt in rows}
        except Exception:
            pass
    data = _registry_load()
    key = str(db_path.resolve())
    return dict(data.get("drives", {}).get(key, {}).get("folder_notes", {}))


def tags_set(db_path: Path, rel_path: str, tags: list[str],
             note: str | None = None) -> None:
    """Set tags (and optionally note) for a folder. Empty tags+note removes entry.
    Writes to both .db (primary) and registry (index for cross-drive search)."""
    clean_tags = [t.strip() for t in tags if t.strip()]

    # --- .db (primary) ---
    if note is None:
        note = notes_get(db_path, rel_path)  # preserve existing note
    _db_meta_write(db_path, rel_path, clean_tags, note)

    # --- registry (search index) ---
    data = _registry_load()
    key = str(db_path.resolve())
    drive = data.setdefault("drives", {}).setdefault(key, {})
    ft = drive.setdefault("folder_tags", {})
    fn = drive.setdefault("folder_notes", {})
    if clean_tags:
        ft[rel_path] = clean_tags
    else:
        ft.pop(rel_path, None)
    if not ft:
        drive.pop("folder_tags", None)
    if note and note.strip():
        fn[rel_path] = note.strip()
    else:
        fn.pop(rel_path, None)
    if not fn:
        drive.pop("folder_notes", None)
    _registry_save(data)


def notes_set(db_path: Path, rel_path: str, note: str) -> None:
    """Update the note for a folder (preserves existing tags)."""
    existing_tags = tags_get(db_path).get(rel_path, [])
    tags_set(db_path, rel_path, existing_tags, note=note)


def embed_meta_in_db(db_path: Path) -> int:
    """Copy all registry tags+notes for this db into its folder_meta table.
    Called at end of refresh/index so the .db becomes self-contained.
    Returns number of rows written."""
    data = _registry_load()
    key = str(db_path.resolve())
    meta = data.get("drives", {}).get(key, {})
    folder_tags = meta.get("folder_tags", {})
    folder_notes = meta.get("folder_notes", {})
    all_paths = set(folder_tags) | set(folder_notes)
    if not all_paths:
        return 0
    written = 0
    now = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS folder_meta ("
                     "rel_path TEXT PRIMARY KEY, tags TEXT NOT NULL DEFAULT '[]',"
                     " note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')")
        for rp in all_paths:
            tgs = folder_tags.get(rp, [])
            nt = folder_notes.get(rp, "")
            conn.execute(
                "INSERT OR REPLACE INTO folder_meta (rel_path, tags, note, updated_at)"
                " VALUES (?,?,?,?)",
                (rp, json.dumps(tgs), nt, now),
            )
            written += 1
        conn.commit()
        conn.close()
    except Exception:
        pass
    return written


def tags_search(query: str) -> list[dict]:
    """Search tagged/noted folders across all registered drives.
    Matches query against tag names, folder paths, and notes.
    Returns list of {label, db, rel_path, tags, note} sorted by drive, path.
    """
    q = query.strip().lower()
    data = _registry_load()
    results = []
    for db_str, meta in data.get("drives", {}).items():
        label = meta.get("label", Path(db_str).stem)
        folder_tags = meta.get("folder_tags", {})
        folder_notes = meta.get("folder_notes", {})
        all_paths = set(folder_tags) | set(folder_notes)
        for rel_path in all_paths:
            tgs = folder_tags.get(rel_path, [])
            nt = folder_notes.get(rel_path, "")
            if not q or (
                q in rel_path.lower()
                or any(q in tag.lower() for tag in tgs)
                or q in nt.lower()
            ):
                results.append({
                    "label": label,
                    "db": Path(db_str),
                    "rel_path": rel_path,
                    "tags": tgs,
                    "note": nt,
                })
    results.sort(key=lambda r: (r["label"].lower(), r["rel_path"]))
    return results


# ---------- config ----------

def read_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def write_config(data: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def get_db_dir() -> Path:
    """Return the configured .db directory, falling back to the default."""
    raw = read_config().get("db_dir")
    if raw:
        p = Path(raw).expanduser()
        if p.is_dir() or not p.exists():
            return p
    return _DEFAULT_DB_DIR


def known_drives() -> list[tuple[Path, str]]:
    """Every drive index this machine knows about, as (db, label) pairs.

    The .db files in the configured db folder, plus whatever the registry
    lists (dbs kept elsewhere), each once. This is what the app's sidebar
    has always shown; the search and report commands used the registry
    alone -- and a drive indexed from the app is never registered, because
    the app passes --db. On a new machine the registry is empty, so
    `find` answered "no drives to search" with the index right there.

    Labels come from the db itself (drive.label), else the registry, else
    the file name. A file that is not a drive index is skipped.
    """
    reg = {e["db"].resolve(): e for e in registry_list() if e["exists"]}
    paths: dict[Path, None] = {}
    try:
        for p in sorted(get_db_dir().glob("*.db")):
            paths[p.resolve()] = None
    except OSError:
        pass
    for p in reg:
        paths[p] = None
    out: list[tuple[Path, str]] = []
    for db in paths:
        label = None
        try:
            with contextlib.closing(open_db_readonly(db)) as c:
                row = c.execute("SELECT label FROM drive LIMIT 1").fetchone()
            label = row[0] if row else None
        except sqlite3.Error:
            if db not in reg:
                continue            # not a drive index
        if not label:
            label = reg[db]["label"] if db in reg else db.stem
        out.append((db, label))
    out.sort(key=lambda x: x[1].lower())
    return out


def import_folder(folder: Path) -> list[dict]:
    """Scan `folder` for .db files and register each in the central registry.

    Returns list of {db, label, root, already_registered} for every valid
    .db found. Files that can't be opened (corrupt, wrong format) are skipped.
    """
    folder = folder.expanduser().resolve()
    if not folder.is_dir():
        return []
    existing = {e["db"].resolve() for e in registry_list()}
    results = []
    for db_file in sorted(folder.glob("*.db")):
        db_file = db_file.resolve()
        already = db_file in existing
        try:
            # read-only: importing must not rewrite every db in the folder
            conn = open_db_readonly(db_file)
            row = conn.execute(
                "SELECT label, root_path FROM drive LIMIT 1"
            ).fetchone()
            conn.close()
        except Exception:
            continue
        if not row:
            continue
        label, root = row[0], Path(row[1])
        if not already:
            registry_register(db_file, label, root)
        results.append({
            "db": db_file,
            "label": label,
            "root": root,
            "already_registered": already,
        })
    return results


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    """Add folder_meta table if absent (v6). Idempotent — SCHEMA already has
    CREATE TABLE IF NOT EXISTS, but calling it explicitly here makes the chain
    clear and allows future migrations to key off user_version."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    if "folder_meta" not in tables:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS folder_meta (
                rel_path   TEXT PRIMARY KEY,
                tags       TEXT NOT NULL DEFAULT '[]',
                note       TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
        """)
        conn.commit()


def _migrate_to_v7(conn: sqlite3.Connection) -> bool:
    """v6 → v7: stop storing `rel_path` once per snapshot per file.

    `paths` already holds exactly one row per distinct path (v5 interning),
    so the text is moved there (`paths.full_path`) and dropped from the
    per-snapshot rows. The physical table becomes `entries_core`; a VIEW named
    `entries` re-exposes the original columns so every read query is unchanged.

    Idempotent: returns False once `entries` is already the view.
    """
    obj = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='entries'"
    ).fetchone()
    if obj is None:
        return False           # fresh db — SCHEMA creates v7 directly
    if obj[0] == "view":
        return False           # already migrated
    ent_cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
    if "path_id" not in ent_cols:
        return False           # v5 must run first

    print("  migrating .db schema to v7 (de-duplicated paths)...",
          file=sys.stderr)
    t0 = time.time()

    path_cols = {r[1] for r in conn.execute("PRAGMA table_info(paths)")}
    if "full_path" not in path_cols:
        conn.execute("ALTER TABLE paths ADD COLUMN full_path TEXT")

    # 1. Any row the v5 pass left un-interned would lose its path text when
    #    rel_path goes away — intern those first.
    cache: dict[str, int] = {}
    for eid, rp in conn.execute(
        "SELECT id, rel_path FROM entries WHERE path_id IS NULL"
    ).fetchall():
        conn.execute("UPDATE entries SET path_id=? WHERE id=?",
                     (intern_path(conn, rp, cache), eid))

    # 2. Move the text: take it from the rows that still carry it. This is the
    #    source of truth existing queries used, so behaviour is preserved
    #    byte-for-byte (including any odd characters in names).
    conn.execute(
        "UPDATE paths SET full_path = ("
        "  SELECT e.rel_path FROM entries e"
        "  WHERE e.path_id = paths.id LIMIT 1)"
        " WHERE full_path IS NULL"
    )
    # 3. Paths not referenced by any entry (orphans from pruned snapshots)
    #    keep working by reconstructing from the parent/segment chain.
    conn.execute("""
        WITH RECURSIVE chain(id, path) AS (
            SELECT id, '.' FROM paths WHERE parent_id IS NULL
            UNION ALL
            SELECT p.id,
                   CASE WHEN chain.path = '.' THEN p.segment
                        ELSE chain.path || '/' || p.segment END
            FROM paths p JOIN chain ON p.parent_id = chain.id
        )
        UPDATE paths SET full_path = (SELECT path FROM chain WHERE chain.id = paths.id)
        WHERE full_path IS NULL
    """)

    # 4. Rebuild the row store without rel_path, then swap in the view.
    conn.executescript("""
        DROP TABLE IF EXISTS entries_core;
        CREATE TABLE entries_core (
            id INTEGER PRIMARY KEY,
            snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
            path_id INTEGER REFERENCES paths(id),
            parent_id INTEGER REFERENCES entries_core(id),
            is_dir INTEGER NOT NULL,
            size INTEGER,
            mtime REAL,
            partial_hash BLOB,
            full_hash BLOB,
            is_symlink INTEGER DEFAULT 0,
            error TEXT,
            inode INTEGER,
            device INTEGER
        );
        INSERT INTO entries_core (id, snapshot_id, path_id, parent_id, is_dir,
                                  size, mtime, partial_hash, full_hash,
                                  is_symlink, error, inode, device)
            SELECT id, snapshot_id, path_id, parent_id, is_dir, size, mtime,
                   partial_hash, full_hash, is_symlink, error, inode, device
            FROM entries;
        DROP TABLE entries;
    """)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM entries_core").fetchone()[0]
    print(f"    moved {n} rows off rel_path in {time.time()-t0:.1f}s"
          " — run `dx compact` to reclaim the space",
          file=sys.stderr)
    return True


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}


def strip_verbatim(p: str) -> str:
    """`\\\\?\\E:\\Films` → `E:\\Films`; `\\\\?\\UNC\\srv\\share` → `\\\\srv\\share`.

    Rust's canonicalize returns Windows paths in this "verbatim" form, and dx
    < 1.6.1 stored it as drive.root_path: shown in the app, different from
    the `E:\\` this engine stores for the same drive, and not recognised as a
    Windows root by _migrate_windows_seps. A verbatim path also opts out of
    Win32 path normalisation, which every f"{root}/{rel}" built from it
    relied on.

    Left unchanged whenever dropping the prefix could change what the path
    means: other verbatim forms (`\\\\?\\Volume{…}`), anything over MAX_PATH,
    and names only reachable verbatim (reserved device names, a trailing dot
    or space). Plain paths pass through untouched. Mirrors
    util::strip_verbatim in the Rust engine."""
    if not isinstance(p, str) or not p.startswith("\\\\?\\"):
        return p
    rest = p[4:]
    if rest[:4].upper() == "UNC\\":
        unc = rest[4:].split("\\")
        if len(unc) < 2 or not unc[0] or not unc[1]:
            return p                             # not \\server\share
        out = "\\\\" + rest[4:]
        tail = unc[2:]                           # below \\server\share
    elif len(rest) >= 2 and rest[0].isascii() and rest[0].isalpha() \
            and rest[1] == ":" and (len(rest) == 2 or rest[2] == "\\"):
        out = rest if len(rest) > 2 else rest + "\\"   # "E:" alone = cwd on E
        tail = rest[3:].split("\\")
    else:
        return p
    if len(out.encode("utf-16-le")) // 2 >= 260 or "/" in out:
        return p
    for part in tail:
        if not part:
            continue
        if part in (".", "..") or part[-1] in ". ":
            return p
        if part.split(".")[0].rstrip(" ").upper() in _WIN_RESERVED:
            return p
    return out


def _migrate_verbatim_root(conn: sqlite3.Connection) -> None:
    """Rewrite a `\\\\?\\E:\\` root recorded by dx < 1.6.1 on Windows as
    `E:\\`. Runs before _migrate_windows_seps, which only recognises a root
    that starts with a drive letter."""
    row = conn.execute("SELECT root_path FROM drive LIMIT 1").fetchone()
    if not row or not row[0]:
        return
    fixed = strip_verbatim(row[0])
    if fixed != row[0]:
        conn.execute("UPDATE drive SET root_path=? WHERE root_path=?",
                     (fixed, row[0]))
        conn.commit()


def _migrate_windows_seps(conn: sqlite3.Connection) -> None:
    """Older Python-on-Windows indexes stored rel_path with '\\' while the
    Rust engine (and current Python) always store '/'. Normalize in place —
    but ONLY when the drive root is a Windows path (X:\\...), where '\\'
    cannot legally be part of a filename. On POSIX roots a backslash may be
    a real character in a name, so those are left untouched."""
    row = conn.execute("SELECT root_path FROM drive LIMIT 1").fetchone()
    r = row[0] if row and row[0] else ""
    if not (len(r) >= 2 and r[1] == ":" and r[0].isalpha()):
        return
    n = conn.execute(
        "SELECT COUNT(*) FROM entries WHERE rel_path LIKE '%\\%'"
    ).fetchone()[0]
    if not n:
        return
    # since v7 the path text lives in `paths` (the `entries` view reads it
    # from there), so rewrite it at the single place it is stored
    conn.execute("UPDATE paths SET full_path = REPLACE(full_path, '\\', '/'),"
                 "                 segment   = REPLACE(segment,   '\\', '/')"
                 " WHERE full_path LIKE '%\\%'")
    conn.execute("UPDATE OR IGNORE folder_meta"
                 " SET rel_path = REPLACE(rel_path, '\\', '/')"
                 " WHERE rel_path LIKE '%\\%'")
    conn.execute("UPDATE OR IGNORE exclusions"
                 " SET rel_path = REPLACE(rel_path, '\\', '/')"
                 " WHERE rel_path LIKE '%\\%'")
    conn.commit()


def open_db_readonly(db_path: Path) -> sqlite3.Connection:
    """Open a db without migrating it.

    open_db() runs every migration and then executescript(SCHEMA) — it is a
    WRITE, even when the caller only wants to read one column. That matters
    for a db inside a cloud-synced folder: peeking at a drive's label to build
    a picker was enough to rewrite the file and trigger an upload, and
    `dx import-folder` on a synced folder did it to every db at once.

    Every caller of this only needs `drive.label` / `drive.root_path`, which
    have existed in the `drive` table since v1, so no migration is required to
    read them. Raises sqlite3.OperationalError if the file does not exist —
    mode=ro will not create one, which is the point.
    """
    return sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    # Existing tables may be v1/v2/v3/v4/v5; migrate forward in sequence.
    _migrate_to_v3(conn)
    _migrate_to_v4(conn)
    _migrate_to_v5(conn)
    _migrate_to_v6(conn)
    # v7 must run BEFORE the SCHEMA script: that script's `CREATE VIEW IF NOT
    # EXISTS entries` would be skipped while a table of that name still exists.
    _migrate_to_v7(conn)
    conn.executescript(SCHEMA)
    _migrate_verbatim_root(conn)
    _migrate_windows_seps(conn)
    # in case `drive` was created without these (very old .db)
    drv_cols = {r[1] for r in conn.execute("PRAGMA table_info(drive)")}
    for col in ("hash_version", "opt_one_fs", "opt_skip_cloud"):
        if col not in drv_cols:
            conn.execute(f"ALTER TABLE drive ADD COLUMN {col} INTEGER")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Streamlit may issue concurrent reads while a `dx index` subprocess
    # holds the writer. With WAL, readers don't block writers, but a
    # second writer (e.g. cancelling and re-launching `index`) needs to
    # wait. 5 s covers normal contention; longer locks indicate a bug.
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def intern_path(conn: sqlite3.Connection, rel_path: str,
                cache: dict[str, int]) -> int:
    """Return the path_id for `rel_path`, inserting any missing ancestors.
    `cache` is a session-local dict (rel_path → path_id) — share it across
    a single walk to avoid repeated lookups.

    Since v7 each row also materializes `full_path`: it is the single place
    the path text is stored, and the `entries` view serves rel_path from it."""
    if rel_path in cache:
        return cache[rel_path]
    cur = conn.cursor()
    if rel_path in (".", ""):
        row = conn.execute(
            "SELECT id FROM paths WHERE parent_id IS NULL AND segment='.'"
        ).fetchone()
        if row:
            pid = row[0]
        else:
            cur.execute(
                "INSERT INTO paths (parent_id, segment, full_path)"
                " VALUES (NULL, '.', '.')"
            )
            pid = cur.lastrowid
        cache["."] = pid
        cache[""] = pid
        return pid
    parts = rel_path.split("/")
    parent_id = intern_path(conn, ".", cache)
    for i, seg in enumerate(parts):
        key = "/".join(parts[: i + 1])
        if key in cache:
            parent_id = cache[key]
            continue
        # Try INSERT; on conflict the UNIQUE index returns the existing row.
        try:
            cur.execute(
                "INSERT INTO paths (parent_id, segment, full_path)"
                " VALUES (?, ?, ?)",
                (parent_id, seg, key),
            )
            parent_id = cur.lastrowid
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM paths WHERE parent_id=? AND segment=?",
                (parent_id, seg),
            ).fetchone()
            parent_id = row[0]
        cache[key] = parent_id
    return parent_id


# ---------- snapshot helpers ----------

def latest_snapshot_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT MAX(id) FROM snapshots").fetchone()
    return row[0] if row else None


def list_snapshots(conn: sqlite3.Connection) -> list[dict]:
    cols = ("id", "taken_at", "label", "total_files",
            "total_dirs", "total_size")
    return [dict(zip(cols, r)) for r in conn.execute(
        f"SELECT {','.join(cols)} FROM snapshots ORDER BY id DESC"
    )]


# ---------- cross-platform root resolution ----------
#
# `drive.root_path` is stored as it was at index time: "/Volumes/MyDisk" on
# macOS, "E:\\" on Windows, "/media/<user>/MyDisk" on Linux. The same physical
# disk plugged into another machine (or OS) mounts somewhere else, so a
# literal Path(root_path).is_dir() would report a perfectly good drive as
# "not mounted". resolve_root() finds where the volume lives NOW: it scans
# the platform's mount points and accepts a candidate only when the top-level
# entries recorded in the latest snapshot actually exist under it (a content
# fingerprint — volume labels are not trusted: exFAT uppercases them, users
# rename them, and Windows drive letters carry no name at all).

_POSIX_MOUNT_BASES = ("/Volumes", "/media", "/run/media", "/mnt")


def _mount_candidates() -> list[Path]:
    """Every mount point where an external volume can appear on this OS."""
    cands: list[Path] = []
    if os.name == "nt":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            p = Path(f"{letter}:\\")
            try:
                if p.is_dir():
                    cands.append(p)
            except OSError:
                pass
        return cands
    for base in _POSIX_MOUNT_BASES:
        b = Path(base)
        try:
            children = [c for c in b.iterdir() if c.is_dir()]
        except OSError:
            continue
        cands.extend(children)
        if base in ("/media", "/run/media"):
            # modern layout adds a per-user level: /media/<user>/<volume>
            for c in children:
                try:
                    cands.extend(x for x in c.iterdir() if x.is_dir())
                except OSError:
                    pass
    return cands


def _stored_subpaths(stored_root: str) -> list[str]:
    """If the indexed root was a folder INSIDE the volume (e.g.
    "/Volumes/X/Backups" or "E:\\Backups"), return the possible parts below
    the mount point ("Backups") so they can be re-applied under the new
    mount. Empty list when the root was the volume itself or the mount
    layout isn't recognized."""
    s = stored_root.replace("\\", "/").rstrip("/")
    if len(s) >= 3 and s[1:3] == ":/" and s[0].isalpha():
        return [s[3:]] if len(s) > 3 else []
    subs: list[str] = []
    for base, depth in (("/Volumes/", 1), ("/mnt/", 1),
                        ("/media/", 1), ("/run/media/", 2)):
        if not s.startswith(base):
            continue
        parts = s[len(base):].split("/")
        # `depth` path components name the volume; the rest is the subpath.
        # /media is ambiguous (with or without the per-user level) so both
        # interpretations are tried — the fingerprint check picks the right one.
        depths = (1, 2) if base == "/media/" else (depth,)
        for d in depths:
            if len(parts) > d:
                subs.append("/".join(parts[d:]))
    return subs


def _root_fingerprint(conn: sqlite3.Connection, k_names: int = 12,
                      k_files: int = 8) -> tuple[list[str], list[tuple[str, int]]]:
    """(top_level_names, file_samples) from the latest snapshot, used to
    recognize the volume's content under a different mount point.
    top_level_names: names directly under the root (dirs first, largest
    first). file_samples: (rel_path, size) of the largest regular files —
    an exact rel_path + byte-size match is a far stronger signal than a
    name, so generic folder names ("Photos", "Backup") can't cause a
    false positive on their own."""
    sid = latest_snapshot_id(conn)
    if sid is None:
        return [], []
    names = [r[0] for r in conn.execute(
        "SELECT rel_path FROM entries"
        " WHERE snapshot_id=? AND rel_path NOT LIKE '%/%'"
        "   AND rel_path NOT LIKE '%\\%' AND rel_path <> '.'"
        " ORDER BY is_dir DESC, size DESC LIMIT ?", (sid, k_names))]
    files = [(r[0].replace("\\", "/"), r[1]) for r in conn.execute(
        "SELECT rel_path, size FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND is_symlink=0"
        "   AND error IS NULL AND size > 0"
        " ORDER BY size DESC LIMIT ?", (sid, k_files))]
    return names, files


def _score_base(base: Path, names: list[str],
                files: list[tuple[str, int]]) -> tuple[int, int]:
    """(name_hits, file_hits) for a candidate mount point. A file only
    counts when it exists at the sampled rel_path with the exact size.

    A rel_path stored on one OS (NFD on macOS) is probed against a volume now
    mounted on another (NFC on disk): we try the exact stored bytes first,
    then the NFC-folded form, so the sample matches whether the live
    filesystem is normalization-insensitive (APFS/HFS+) or -sensitive
    (exFAT/NTFS). Without this, a genuinely-present volume with accented
    top-level names fails the fingerprint and is reported 'not mounted'."""
    def _exists(rel: str) -> bool:
        for cand in (rel, nfc(rel)):
            try:
                if (base / cand).exists():
                    return True
            except OSError:
                pass
        return False

    def _size_of(rel: str) -> int | None:
        for cand in (rel, nfc(rel)):
            try:
                return (base / cand).stat().st_size
            except OSError:
                continue
        return None

    name_hits = sum(1 for n in names if _exists(n))
    file_hits = sum(1 for rp, sz in files if _size_of(rp) == sz)
    return name_hits, file_hits


def _fingerprint_passes(name_hits: int, file_hits: int,
                        names: list[str], files: list[tuple[str, int]]) -> bool:
    """Acceptance rule: a majority of top-level names (min 2 when there are
    2+), AND at least one exact rel_path+size file match whenever the
    snapshot has files to sample. Conservative on purpose — a wrong match
    feeds verify/dedupe/cleanup, so 'not found' must beat 'maybe'."""
    if not names and not files:
        return False
    if names:
        need = 1 if len(names) == 1 else max(2, (len(names) + 1) // 2)
        if name_hits < need:
            return False
    if files and file_hits < 1:
        return False
    return (name_hits + file_hits) > 0


def resolve_root(conn: sqlite3.Connection, stored_root,
                 candidates: list[Path] | None = None) -> Path:
    """Map a stored root_path to wherever that volume is mounted right now.

    The stored path is preferred when it exists and its content matches the
    snapshot fingerprint (same machine, same mount). If it exists but does
    NOT match (e.g. a different disk now occupies E:\\ or /Volumes/Name),
    the scan below may find the real volume elsewhere; with no confident
    match anywhere, the stored path is returned unchanged — behaviour then
    degrades to exactly what it was before this feature existed.
    `candidates` overrides the scanned mount points (used by tests)."""
    # a db opened read-only never ran _migrate_verbatim_root
    stored_root = strip_verbatim(str(stored_root))
    root = Path(stored_root)
    names, files = _root_fingerprint(conn)
    try:
        root_exists = root.is_dir()
    except OSError:
        root_exists = False
    if root_exists:
        if not names and not files:
            return root          # nothing to compare against — trust it
        nh, fh = _score_base(root, names, files)
        if _fingerprint_passes(nh, fh, names, files):
            return root
    if not names and not files:
        return root
    subs = _stored_subpaths(str(stored_root))
    stored_name = root.name.lower()
    best: tuple[tuple[int, bool], Path] | None = None
    for cand in (candidates if candidates is not None else _mount_candidates()):
        for base in [cand, *(cand / s for s in subs)]:
            try:
                if not base.is_dir():
                    continue
            except OSError:
                continue
            nh, fh = _score_base(base, names, files)
            if not _fingerprint_passes(nh, fh, names, files):
                continue
            key = (nh + fh, base.name.lower() == stored_name)
            if best is None or key > best[0]:
                best = (key, base)
    return best[1] if best else root


def insert_snapshot(conn: sqlite3.Connection, label: str | None,
                    hash_version: int, one_fs: bool, skip_cloud: bool) -> int:
    cur = conn.execute(
        "INSERT INTO snapshots (taken_at, label, hash_version, opt_one_fs,"
        " opt_skip_cloud) VALUES (?,?,?,?,?)",
        (time.strftime("%Y-%m-%dT%H:%M:%S"), label,
         hash_version, int(one_fs), int(skip_cloud)),
    )
    return cur.lastrowid


def update_snapshot_totals(conn: sqlite3.Connection, sid: int,
                           total_files: int, total_dirs: int,
                           total_size: int) -> None:
    conn.execute(
        "UPDATE snapshots SET total_files=?, total_dirs=?, total_size=?"
        " WHERE id=?",
        (total_files, total_dirs, total_size, sid),
    )


def get_hash_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT hash_version FROM drive LIMIT 1").fetchone()
    return row[0] if row and row[0] else 1


# ---------- indexing ----------

def _mtimes_equivalent(a: float, b: float) -> bool:
    """True when two mtimes should be treated as "unchanged" for hash reuse.

    ≤2s covers FAT/exFAT timestamp granularity and HFS+ (1s) vs APFS (1ns).
    exFAT additionally stores LOCAL time: the same untouched file can appear
    shifted by whole hours when the drive moves between OSes/timezones/DST
    interpretations, which silently disabled all hash reuse on cross-OS
    refreshes. A difference within ±26h that is a whole-hour multiple (±2s)
    is therefore also treated as unchanged — the same pragmatic trade-off as
    rsync's --modify-window on FAT drives. Size must still match exactly.
    Must stay identical to `mtimes_equivalent` in rust/src/index.rs."""
    dt = abs(a - b)
    if dt <= 2.0:
        return True
    if dt > 26 * 3600 + 2:
        return False
    r = dt % 3600.0
    return r <= 2.0 or r >= 3598.0


def index_drive(root: Path, db_path: Path, label: str | None, do_full: bool,
                one_fs: bool = False, skip_cloud: bool = False,
                reuse_old: dict | None = None,
                mode: str = "fresh", target_snapshot_id: int | None = None) -> None:
    """Index `root` into `db_path`, writing to a local copy first when the db
    lives in a cloud-synced folder. See staged_db()."""
    with staged_db(db_path) as _target:
        _index_drive(root, _target, label, do_full, one_fs=one_fs,
                     skip_cloud=skip_cloud, reuse_old=reuse_old, mode=mode,
                     target_snapshot_id=target_snapshot_id)


def _index_drive(root: Path, db_path: Path, label: str | None, do_full: bool,
                 one_fs: bool = False, skip_cloud: bool = False,
                 reuse_old: dict | None = None,
                 mode: str = "fresh",
                 target_snapshot_id: int | None = None) -> None:
    """Index `root` into `db_path`.

    mode:
      "fresh"      — wipe everything (entries, snapshots, drive) and start
                     over. Creates snapshot id=1.
      "snapshot"   — preserve existing snapshots; create a new one and write
                     entries into it. Used by snapshot_drive().
      "refresh"    — overwrite the latest snapshot in place. Uses
                     `target_snapshot_id` if given, otherwise the most recent.

    `reuse_old` carries forward partial_hash/full_hash for files matched by
    (size, mtime). Used by both snapshot and refresh paths.
    """
    root = root.resolve()
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")
    conn = open_db(db_path)

    if mode == "fresh":
        conn.execute("DELETE FROM entries_core")
        conn.execute("DELETE FROM snapshots")
        conn.execute("DELETE FROM drive")
        snap_id = insert_snapshot(conn, label, HASH_VERSION,
                                  one_fs, skip_cloud)
    elif mode == "snapshot":
        snap_id = insert_snapshot(conn, label, HASH_VERSION,
                                  one_fs, skip_cloud)
    elif mode == "refresh":
        snap_id = target_snapshot_id or latest_snapshot_id(conn)
        if snap_id is None:
            # nothing to refresh → fall back to fresh
            conn.execute("DELETE FROM entries_core")
            conn.execute("DELETE FROM drive")
            snap_id = insert_snapshot(conn, label, HASH_VERSION,
                                      one_fs, skip_cloud)
        else:
            conn.execute("DELETE FROM entries_core WHERE snapshot_id=?", (snap_id,))
            conn.execute(
                "UPDATE snapshots SET taken_at=?, label=?, hash_version=?,"
                " opt_one_fs=?, opt_skip_cloud=? WHERE id=?",
                (time.strftime("%Y-%m-%dT%H:%M:%S"), label, HASH_VERSION,
                 int(one_fs), int(skip_cloud), snap_id),
            )
    else:
        sys.exit(f"unknown index mode: {mode}")

    cur = conn.cursor()

    # user folder exclusions, split by kind: a path (contains '/') matches from
    # the drive root; a bare name matches that folder anywhere in the tree; a
    # name with '*' is a glob matched against the folder name at any depth.
    _exclusions = get_exclusions(db_path)
    _excl_paths = [e for e in _exclusions if "/" in e]           # root-relative
    _excl_names = {e.lower() for e in _exclusions                # name anywhere
                   if "/" not in e and "*" not in e}
    _excl_globs = [e.lower() for e in _exclusions               # glob anywhere
                   if "/" not in e and "*" in e]
    excluded_skipped = 0
    root_dev = root.stat().st_dev if one_fs else None
    # Track visited directory (inode, device) pairs to detect APFS firmlinks.
    # macOS firmlinks expose the same directory tree under two paths
    # (e.g. /Users/… and /System/Volumes/Data/Users/…) with identical
    # st_dev, so --one-filesystem cannot stop the double-count. Tracking
    # inodes catches this regardless of whether -x is active.
    _root_stat = root.stat()
    _visited_dir_inodes: set[tuple[int, int]] = {
        (_root_stat.st_ino, _root_stat.st_dev)
    }
    firmlinks_skipped = 0
    crossed = 0   # count of pruned subtrees on other filesystems
    cloud_skipped = 0  # count of pruned cloud-sync subtrees
    reused = 0    # files whose hashes were carried over from reuse_old

    total_files = total_dirs = total_size = 0
    t0 = time.time()
    last_print = t0

    # parent_id_by_rel maps rel_path-of-a-dir → its row id, so children can
    # cheaply set parent_id without a SELECT.
    parent_id_by_rel: dict[str, int] = {}
    # path interning cache: rel_path → path_id (in the global `paths` table).
    path_id_cache: dict[str, int] = {}

    def insert(rel_path: str, parent_id: int | None, is_dir: bool,
               size: int | None, mtime: float | None,
               partial: bytes | None, full: bytes | None,
               is_symlink: bool, error: str | None,
               inode: int | None = None, device: int | None = None) -> int:
        # since v7 the path text is stored once, by intern_path, in
        # `paths.full_path` — the row itself only carries the path_id
        path_id = intern_path(conn, rel_path, path_id_cache)
        cur.execute(
            "INSERT OR REPLACE INTO entries_core"
            " (snapshot_id, path_id, parent_id, is_dir, size, mtime,"
            "  partial_hash, full_hash, is_symlink, error, inode, device)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (snap_id, path_id, parent_id, int(is_dir), size, mtime,
             partial, full, int(is_symlink), error,
             _i64(inode), _i64(device)),
        )
        return cur.lastrowid

    # root entry
    root_id = insert(".", None, True, None, None, None, None, False, None)
    parent_id_by_rel["."] = root_id

    # Folders the walk could not open. They used to vanish without a word:
    # on macOS ~/Library/Mail needs Full Disk Access, so a Mac's own mailbox
    # was missing from its index and `kind:email` simply found nothing there.
    unreadable: list[str] = []
    # Folders this drive's exclusion list pruned, so the run can say which:
    # an AppData inside a Windows backup holds that machine's mail.
    excluded_paths: list[str] = []

    def _unreadable(e: OSError) -> None:
        try:
            unreadable.append(Path(e.filename).relative_to(root).as_posix())
        except (TypeError, ValueError):
            unreadable.append(str(e.filename))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_unreadable):
        # prune skip dirs in-place
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        # prune user-excluded folders: by name (anywhere), glob, or root-path
        if _exclusions:
            _dp0 = Path(dirpath)
            _kept = []
            for d in dirnames:
                _rel = str((_dp0 / d).relative_to(root)).replace("\\", "/")
                if (d.lower() in _excl_names
                        or any(fnmatch.fnmatchcase(d.lower(), g) for g in _excl_globs)
                        or any(_rel == e or _rel.startswith(e + "/")
                               for e in _excl_paths)):
                    excluded_skipped += 1
                    excluded_paths.append(_rel)
                else:
                    _kept.append(d)
            dirnames[:] = _kept
        # prune cloud-sync folders
        if skip_cloud:
            before = len(dirnames)
            dirnames[:] = [d for d in dirnames if not is_cloud_dir(d)]
            cloud_skipped += before - len(dirnames)
        dp = Path(dirpath)
        # prune entries on other filesystems (mount points)
        if one_fs:
            kept = []
            for d in dirnames:
                try:
                    if (dp / d).lstat().st_dev == root_dev:
                        kept.append(d)
                    else:
                        crossed += 1
                except OSError:
                    pass
            dirnames[:] = kept
        # prune APFS firmlinks: skip any subdir whose (inode, device) was
        # already visited — these are the same physical directory reachable
        # via two paths (e.g. /Users and /System/Volumes/Data/Users).
        # Skipped on Windows: st_dev is 0 for all NTFS entries, making the
        # (inode, device) key unreliable and causing false positives.
        if os.name != 'nt':
            kept2 = []
            for d in dirnames:
                try:
                    _dstat = (dp / d).lstat()
                    _dkey = (_dstat.st_ino, _dstat.st_dev)
                    if _dkey in _visited_dir_inodes:
                        firmlinks_skipped += 1
                    else:
                        _visited_dir_inodes.add(_dkey)
                        kept2.append(d)
                except OSError:
                    kept2.append(d)
            dirnames[:] = kept2
        # rel paths are ALWAYS stored with '/' — the .db must be portable
        # across OSes and match the Rust engine's rel_path values. Only
        # Windows needs the fix-up ('\' is the separator there); on POSIX a
        # '\' is a legal filename character and must be left alone.
        def _rel(p: Path) -> str:
            s = str(p.relative_to(root))
            return s.replace("\\", "/") if os.name == "nt" else s

        rel_dir = _rel(dp) if dp != root else "."
        parent_id = parent_id_by_rel.get(rel_dir)

        for d in dirnames:
            full_p = dp / d
            rel = _rel(full_p)
            try:
                st = full_p.lstat()
                # Path.is_symlink() detects NTFS junctions on Windows;
                # stat.S_ISLNK() misses them on Python < 3.12.
                is_link = full_p.is_symlink()
                sub_id = insert(rel, parent_id, True, None, st.st_mtime,
                                None, None, is_link, None,
                                st.st_ino, st.st_dev)
                parent_id_by_rel[rel] = sub_id
                total_dirs += 1
            except OSError as e:
                insert(rel, parent_id, True, None, None, None, None,
                       False, str(e))

        for fn in filenames:
            full_p = dp / fn
            rel = _rel(full_p)
            try:
                st = full_p.lstat()
            except OSError as e:
                insert(rel, parent_id, False, None, None, None, None,
                       False, str(e))
                continue
            is_link = full_p.is_symlink()  # handles NTFS junctions on Windows
            if is_link:
                insert(rel, parent_id, False, 0, st.st_mtime, None, None,
                       True, None, st.st_ino, st.st_dev)
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            size = st.st_size
            partial = full = None
            if reuse_old is not None:
                # fold to NFC so a file indexed on one OS (e.g. NFD on macOS)
                # matches the same file re-walked on another (NFC on Windows)
                cached = reuse_old.get(nfc(rel))
                if cached:
                    old_size, old_mtime, old_partial, old_full = cached
                    # tolerant compare — see _mtimes_equivalent (FAT granularity
                    # + exFAT local-time hour shifts between OSes)
                    if old_size == size and old_mtime is not None and _mtimes_equivalent(old_mtime, st.st_mtime):
                        partial = old_partial
                        full = old_full
                        reused += 1
            if partial is None:
                partial = partial_hash(full_p, size)
            if do_full and not full:
                full = full_hash(full_p)
            insert(rel, parent_id, False, size, st.st_mtime, partial, full,
                   False, None, st.st_ino, st.st_dev)
            total_files += 1
            total_size += size

            now = time.time()
            if now - last_print > 1.0:
                rate = total_files / (now - t0) if now > t0 else 0
                print(f"\r  {total_files:>8} files  {total_size/1e9:7.2f} GB  ({rate:.0f}/s)", end="", file=sys.stderr)
                last_print = now
                conn.commit()

    update_snapshot_totals(conn, snap_id, total_files, total_dirs, total_size)
    if mode == "fresh":
        conn.execute(
            "INSERT INTO drive (label, root_path, indexed_at, total_files,"
            " total_dirs, total_size, hash_version, opt_one_fs, opt_skip_cloud)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (label or root.name, str(root), time.strftime("%Y-%m-%dT%H:%M:%S"),
             total_files, total_dirs, total_size, HASH_VERSION,
             int(one_fs), int(skip_cloud)),
        )
    else:
        # snapshot / refresh: update drive's "current" totals + indexed_at
        conn.execute(
            "UPDATE drive SET indexed_at=?, total_files=?, total_dirs=?,"
            " total_size=?, hash_version=?, opt_one_fs=?, opt_skip_cloud=?",
            (time.strftime("%Y-%m-%dT%H:%M:%S"), total_files, total_dirs,
             total_size, HASH_VERSION, int(one_fs), int(skip_cloud)),
        )
    conn.commit()
    conn.execute("PRAGMA optimize")  # refresh query-planner statistics after bulk inserts
    conn.close()
    elapsed = time.time() - t0
    extras = []
    if one_fs:
        extras.append(f"pruned {crossed} cross-fs subtrees")
    if firmlinks_skipped:
        extras.append(f"skipped {firmlinks_skipped} firmlink subtrees")
    if skip_cloud:
        extras.append(f"skipped {cloud_skipped} cloud subtrees")
    if reuse_old is not None:
        extras.append(f"reused {reused}/{total_files} cached hashes")
    extra = f" [{'; '.join(extras)}]" if extras else ""
    print(f"\r  indexed {total_files} files / {total_dirs} dirs / {total_size/1e9:.2f} GB in {elapsed:.1f}s{extra}", file=sys.stderr)
    if unreadable:
        print(unreadable_warning(unreadable), file=sys.stderr)
    if excluded_paths:
        print(excluded_note(excluded_paths), file=sys.stderr)


def excluded_note(rels: list[str]) -> str:
    """The note printed when this drive's exclusion list pruned folders.

    The exclusions are applied silently by design, which is right for
    C:\\Windows and wrong for the AppData inside a backup of an old laptop:
    that is where Outlook, Thunderbird and Windows Mail kept their mail, and
    a search for it then finds nothing without saying why."""
    shown = ", ".join(sorted(rels)[:5]) + (", ..." if len(rels) > 5 else "")
    msg = (f"  note: {len(rels)} folder(s) skipped by this drive's exclusion"
           f" list: {shown}. Remove them from the list and index again to"
           f" include them.")
    if any(r.rsplit("/", 1)[-1].casefold() == "appdata" for r in rels):
        msg += ("\n  AppData holds programs' own data, including Outlook"
                " (.ost/.pst), Thunderbird and Windows Mail. On the disk you"
                " are running Windows from it is mostly noise; inside a backup"
                " of another computer it is usually where the mail is.")
    return msg


def system_excludes_for(root, platform: str | None = None,
                        system_drive: str | None = None) -> list[str]:
    """The system folders to exclude when indexing `root`.

    They used to be added to every index started with "ignore system
    folders" ticked (the default) -- and matched by name anywhere, so the
    AppData inside a backup of an old laptop was skipped along with the live
    system's. That AppData is where Outlook, Thunderbird and Windows Mail
    kept their mail. The Windows names now apply only to the drive Windows
    is running from; elsewhere only node_modules is skipped.
    """
    platform = platform or os.name
    if platform == "nt":
        sysdrive = (system_drive or os.environ.get("SystemDrive") or "C:")
        drive = PureWindowsPath(str(root)).drive
        if drive and drive.rstrip("\\").upper() == sysdrive.rstrip("\\").upper():
            return list(SYSTEM_EXCLUDE_DIRS)
    return ["node_modules"]


def unreadable_warning(rels: list[str], platform: str | None = None) -> str:
    """The note printed when the walk could not open some folders. Their
    contents are not in the index, and a search will not find them."""
    platform = platform or sys.platform
    shown = ", ".join(sorted(rels)[:5]) + (", ..." if len(rels) > 5 else "")
    msg = (f"  WARNING: {len(rels)} folder(s) could not be read; their contents"
           f" are not in the index: {shown}")
    if platform == "darwin":
        msg += ("\n  On macOS, folders such as ~/Library/Mail need Full Disk"
                " Access: System Settings > Privacy & Security > Full Disk"
                " Access, add the app that ran this (Terminal, or Python /"
                " Streamlit), then index again.")
    return msg


# ---------- dedupe ----------

def fill_full_hashes(conn: sqlite3.Connection, root: Path, min_size: int,
                     snapshot_id: int | None = None,
                     workers: int | None = None) -> int:
    """For files sharing (size, partial_hash) within one snapshot, compute
    full_hash using parallel I/O threads.

    workers: thread count (default: min(4, cpu_count)).  HDD users can pass
             workers=1 to avoid seek contention; NVMe users can go higher.
    """
    sid = snapshot_id if snapshot_id is not None else latest_snapshot_id(conn)
    if sid is None:
        return 0
    rows = conn.execute(
        "SELECT size, partial_hash FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND error IS NULL"
        "   AND size >= ? AND partial_hash IS NOT NULL"
        " GROUP BY size, partial_hash HAVING COUNT(*) > 1",
        (sid, min_size),
    ).fetchall()
    if not rows:
        return 0
    cur = conn.cursor()
    todo: list[tuple[int, str]] = []
    for size, partial in rows:
        for (rid, rel) in conn.execute(
            "SELECT id, rel_path FROM entries"
            " WHERE snapshot_id=? AND is_dir=0 AND size=? AND partial_hash=?"
            "   AND full_hash IS NULL",
            (sid, size, partial),
        ):
            todo.append((rid, rel))
    if not todo:
        return 0

    n = workers if workers is not None else min(4, os.cpu_count() or 1)
    print(
        f"  computing full hashes for {len(todo)} candidate files "
        f"({n} thread{'s' if n != 1 else ''})...",
        file=sys.stderr,
    )
    t0 = time.time()
    done = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        # GIL is released during file read() — threads overlap I/O wait
        future_to_rid = {pool.submit(full_hash, root / rel): rid
                         for rid, rel in todo}
        for fut in concurrent.futures.as_completed(future_to_rid):
            rid = future_to_rid[fut]
            try:
                h = fut.result()
            except Exception:
                h = None
            cur.execute("UPDATE entries_core SET full_hash=? WHERE id=?", (h, rid))
            done += 1
            if done % 50 == 0:
                conn.commit()
                print(f"\r    {done}/{len(todo)}  ({time.time()-t0:.0f}s)",
                      end="", file=sys.stderr)

    conn.commit()
    conn.execute("PRAGMA optimize")  # full_hash updates shift index statistics significantly
    print(f"\r    done {len(todo)} hashes in {time.time()-t0:.1f}s", file=sys.stderr)
    return len(todo)


def compute_dir_hashes(conn: sqlite3.Connection,
                       snapshot_id: int | None = None) -> None:
    """Bottom-up Merkle hash for directories within one snapshot.
    Defaults to the latest snapshot."""
    sid = snapshot_id if snapshot_id is not None else latest_snapshot_id(conn)
    if sid is None:
        return
    children: dict[int, list[tuple[str, int, bytes | None, int]]] = defaultdict(list)
    for rid, rel, parent_id, is_dir, fh in conn.execute(
        "SELECT id, rel_path, parent_id, is_dir, full_hash FROM entries"
        " WHERE snapshot_id=?",
        (sid,),
    ):
        if parent_id is None:
            continue
        name = os.path.basename(rel) or rel
        children[parent_id].append((name, is_dir, fh, rid))

    dir_ids = [r[0] for r in conn.execute(
        "SELECT id FROM entries WHERE snapshot_id=? AND is_dir=1"
        " ORDER BY length(rel_path) DESC",
        (sid,),
    )]
    cur = conn.cursor()
    resolved: dict[int, bytes | None] = {}

    def hash_for(dir_id: int) -> bytes | None:
        if dir_id in resolved:
            return resolved[dir_id]
        kids = sorted(children.get(dir_id, []), key=lambda x: x[0])
        if not kids:
            resolved[dir_id] = None
            return None
        h = hashlib.blake2b(digest_size=32)
        for name, is_dir, fh, kid_id in kids:
            if is_dir:
                sub = hash_for(kid_id)
                if sub is None:
                    resolved[dir_id] = None
                    return None
                h.update(b"D")
                h.update(name.encode("utf-8", "replace"))
                h.update(sub)
            else:
                if fh is None:
                    resolved[dir_id] = None
                    return None
                h.update(b"F")
                h.update(name.encode("utf-8", "replace"))
                h.update(fh)
        digest = h.digest()
        resolved[dir_id] = digest
        return digest

    for did in dir_ids:
        h = hash_for(did)
        cur.execute("UPDATE entries_core SET full_hash=? WHERE id=?", (h, did))
    conn.commit()



def reload_if_stale(module):
    """Re-import `module` when its file on disk changed since it was loaded.

    Streamlit re-executes the app script on every rerun, but `import` returns
    whatever is already in memory. After an update with the app still running,
    that means new code paths run against old module state -- names that only
    exist in the new version raise ImportError, and data that only exists in
    the new version (a translation key, a constant) silently reads as missing.

    The second failure is the nastier one: nothing raises, so the app keeps
    working while showing raw keys or falling back to defaults.
    """
    import importlib
    try:
        mtime = os.path.getmtime(module.__file__)
    except (AttributeError, OSError):
        return module
    if getattr(module, "_loaded_mtime", None) != mtime:
        module = importlib.reload(module)
        module._loaded_mtime = mtime
    return module



def _version_tuple(v: str) -> tuple:
    """'1.4.1' -> (1, 4, 1). Unparsable text sorts lowest, so anything we
    cannot read is treated as too old rather than assumed fine."""
    parts = []
    for chunk in str(v or "").strip().lstrip("v").split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break                      # stop at 1.5.0-rc1 style suffixes
        parts.append(int(digits) if digits else 0)
    return tuple(parts) if parts else (0,)


def dx_supports_schema(binary_version: str) -> bool:
    """Whether a dx binary of this version can be trusted with the current
    schema.

    This exists because the previous check compared the binary's version to
    DX_VERSION for EQUALITY, and neither was bumped when the schema changed --
    so a binary predating v7 matched exactly, raised no warning, and quietly
    produced wrong answers on migrated databases. A version label nobody
    increments is not a compatibility check.
    """
    return _version_tuple(binary_version) >= _version_tuple(MIN_DX_VERSION)


def pick_newest_dx(found: list[tuple[str, str]]) -> tuple[str, str] | None:
    """From (path, version) pairs that all passed the --version probe, the
    newest; on a tie, the first one listed (the search order's preference).

    The app used to take the FIRST working dx in a fixed order -- builds in
    the checkout, then a dx next to app.py, then Homebrew. Each of those is a
    copy someone put there once and forgot, so `brew upgrade` installed 1.6.2
    while the app kept running a hand-copied 1.6.0, and the sidebar warned
    the engine was behind with no way to tell which file was to blame.
    """
    best: tuple[str, str] | None = None
    for path, ver in found:
        if best is None or _version_tuple(ver) > _version_tuple(best[1]):
            best = (path, ver)
    return best


def engine_status(is_rust: bool, bin_version: str,
                  incompatible: list[tuple[str, str]],
                  ) -> tuple[str, str, dict] | None:
    """What, if anything, to tell the user about the engine in use.

    Returns (severity, translation key, format arguments), or None when there
    is nothing worth saying.

    `incompatible` holds the (path, version) candidates the probe refused for
    predating the schema. Finding one is NOT the same as falling back: the
    probe walks half a dozen locations, so an old dx left behind in one of
    them is routinely skipped while a good one is found further down the list.
    Announcing "the app is using the Python engine" in that case is simply
    false -- and a warning that fires when nothing is wrong is how people
    learn to scroll past the one that matters.
    """
    if incompatible and not is_rust:
        _path, ver = incompatible[0]
        return ("warning", "engine_too_old",
                {"have": ver, "want": MIN_DX_VERSION, "schema": SCHEMA_VERSION})
    if incompatible:
        # a good engine IS in use; the stale copy is only worth mentioning so
        # it can be deleted before it is ever found first
        path, ver = incompatible[0]
        return ("caption", "engine_stale_skipped", {"have": ver, "path": path})
    if is_rust and bin_version and \
            _version_tuple(bin_version) < _version_tuple(DX_VERSION):
        return ("info", "engine_behind",
                {"have": bin_version, "want": DX_VERSION})
    return None


# ── APFS clones ──────────────────────────────────────────────────────────────
#
# `cp -c`, Finder's Duplicate and several backup tools create APFS clones: a
# second file with its own inode and its own path, sharing the original's data
# blocks. Deleting one frees nothing until the last reference goes.
#
# Nothing in stat() distinguishes a clone from a real copy. Measured on APFS,
# a 10 MB original, its clone and a genuine copy all report size=10485760 and
# blocks=20480, and `du` says 10M to all three. Deleting the clone moved df's
# "available" column by exactly zero bytes.
#
# So the duplicate accounting -- size × (copies − 1), corrected only for
# hardlinks -- counts a clone as a full duplicate and promises space that
# deleting it cannot free. The error is 2× on a cloned pair, and in the
# dangerous direction: the cleanup plan is the one number a user acts on.
#
# The only available signal is where the bytes physically live.
# fcntl(F_LOG2PHYS_EXT) maps a logical offset within a file to a byte offset
# on the device; two files whose byte 0 lands on the same device offset are
# sharing extents.
#
# The struct is PACKED -- 20 bytes, not the 24 that natural alignment gives.
# Getting that wrong does not raise: it returns fields read from the wrong
# offsets, which look like plausible large numbers. Verified against a live
# APFS volume, where the kernel wrote l2p_contigbytes at byte 4, not byte 8.

_F_LOG2PHYS_EXT = 65
_LOG2PHYS_FMT = "=IQQ"      # uint32 l2p_flags, off_t l2p_contigbytes,
                            # off_t l2p_devoffset -- packed, 20 bytes


def physical_offset(path: str | Path) -> int | None:
    """Device byte offset of a file's first data block, or None.

    None means "cannot tell" -- not macOS, a filesystem without the fcntl, no
    read permission, an empty or sparse file, an unmounted drive. Callers must
    treat it as unknown rather than as "not a clone": assuming independence is
    exactly the assumption that overstates reclaimable space.
    """
    if sys.platform != "darwin":
        return None
    try:
        import fcntl
    except ImportError:                                   # pragma: no cover
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return None
    try:
        buf = struct.pack(_LOG2PHYS_FMT, 0, 4096, 0)
        out = fcntl.fcntl(fd, _F_LOG2PHYS_EXT, buf)
        _flags, _contig, devoffset = struct.unpack(_LOG2PHYS_FMT, out)
        return devoffset if devoffset > 0 else None
    except (OSError, struct.error, ValueError):
        return None
    finally:
        os.close(fd)


def reclaimable_bytes(size: int, offsets: list[int | None]) -> int | None:
    """How much deleting all but one of these copies actually frees.

    `offsets` are physical offsets, one per copy, in the order they appear;
    None where the probe failed. All copies are assumed byte-identical, which
    is the caller's job to establish.

    Copies sharing an offset share their blocks, so the group occupies
    size × (distinct offsets) on disk and collapses to size × 1. Returns None
    if any offset is unknown -- a partial answer here is worse than none,
    because it would be reported as fact.
    """
    if not offsets or any(o is None for o in offsets):
        return None
    return size * (len(set(offsets)) - 1)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def dedupe(db_path: Path, min_size: int, mode: str,
           workers: int | None = None) -> None:
    """Confirm duplicate candidates by full hash — the longest write in the
    tool, since it reads every candidate end to end. Staged, so a cloud folder
    sees one upload at the end rather than continuous churn throughout."""
    with staged_db(db_path) as _target:
        _dedupe(_target, min_size, mode, workers=workers)


def _dedupe(db_path: Path, min_size: int, mode: str,
            workers: int | None = None) -> None:
    conn = open_db(db_path)
    drive = conn.execute("SELECT root_path, label FROM drive LIMIT 1").fetchone()
    if not drive:
        sys.exit("db has no drive record — re-run `index` first")
    root = resolve_root(conn, drive[0])
    sid = latest_snapshot_id(conn)
    if sid is None:
        sys.exit("no snapshots — run `index` first")
    if mode != "dirs-only":
        if not root.exists():
            print(f"  warning: root {root} not mounted — using existing full_hash only", file=sys.stderr)
        else:
            fill_full_hashes(conn, root, min_size, snapshot_id=sid, workers=workers)

    if mode in ("both", "dirs-only"):
        compute_dir_hashes(conn, snapshot_id=sid)

    print(f"\n=== Duplicate files (drive: {drive[1]}, snapshot {sid}) ===")
    if mode != "dirs-only":
        groups = conn.execute(
            "SELECT full_hash, COUNT(*) c, SUM(size) s FROM entries"
            " WHERE snapshot_id=? AND is_dir=0 AND full_hash IS NOT NULL"
            "   AND size >= ?"
            " GROUP BY full_hash HAVING c > 1 ORDER BY s DESC",
            (sid, min_size),
        ).fetchall()
        total_wasted = 0
        total_hardlinks = 0
        for fh, count, _total in groups:
            rows = conn.execute(
                "SELECT rel_path, size, inode, device FROM entries"
                " WHERE snapshot_id=? AND full_hash=? AND is_dir=0",
                (sid, fh),
            ).fetchall()
            size = rows[0][1]
            inodes = {(ino, dev) for _, _, ino, dev in rows
                      if ino is not None and dev is not None}
            # if any inode info is missing, fall back to counting all rows
            distinct = len(inodes) if inodes else count
            wasted = size * (distinct - 1)
            hardlinks_here = count - distinct if inodes else 0
            total_wasted += wasted
            total_hardlinks += hardlinks_here
            tag = f"  ({hardlinks_here} hardlink{'s' if hardlinks_here != 1 else ''})" if hardlinks_here else ""
            print(f"\n[{count}× {human(size)}] wasted={human(wasted)}{tag}  hash={fh.hex()[:12]}")
            seen_inodes: dict[tuple, str] = {}
            for rel, _, ino, dev in rows:
                key = (ino, dev) if ino is not None else None
                if key and key in seen_inodes:
                    print(f"    {rel}  [↳ hardlink to {seen_inodes[key]}]")
                else:
                    if key:
                        seen_inodes[key] = rel
                    print(f"    {rel}")
        print(f"\ntotal wasted by duplicate files: {human(total_wasted)}"
              + (f"  (excluding {total_hardlinks} hardlinks)" if total_hardlinks else ""))

    if mode in ("both", "dirs-only"):
        print(f"\n=== Duplicate folders (drive: {drive[1]}, snapshot {sid}) ===")
        dir_groups = conn.execute(
            "SELECT full_hash, COUNT(*) c FROM entries"
            " WHERE snapshot_id=? AND is_dir=1 AND full_hash IS NOT NULL"
            " GROUP BY full_hash HAVING c > 1 ORDER BY c DESC",
            (sid,),
        ).fetchall()
        for fh, count in dir_groups:
            paths = [r for (r,) in conn.execute(
                "SELECT rel_path FROM entries"
                " WHERE snapshot_id=? AND full_hash=? AND is_dir=1",
                (sid, fh),
            )]
            print(f"\n[{count}× identical folder]  hash={fh.hex()[:12]}")
            for p in paths:
                print(f"    {p}/")
    conn.close()


# ---------- refresh (incremental) ----------

def _read_drive_and_cache(db_path: Path) -> tuple[Path, str, bool, bool, dict, int | None]:
    """Common setup for refresh and snapshot: read drive metadata + build
    the (size, mtime) → hash cache from the latest snapshot."""
    conn = open_db(db_path)
    drv = conn.execute(
        "SELECT root_path, label, opt_one_fs, opt_skip_cloud FROM drive LIMIT 1"
    ).fetchone()
    if not drv:
        sys.exit("db has no drive record — run `index` first")
    root_path, label, opt_one_fs, opt_skip_cloud = drv
    root = resolve_root(conn, root_path)
    if not root.is_dir():
        sys.exit(f"root {root} not mounted or not a directory")
    # Default one_fs=True on macOS/Linux (meaningful); False on Windows where
    # st_dev is 0 for all NTFS entries and the check would cross or block all mounts.
    one_fs = bool(opt_one_fs) if opt_one_fs is not None else (os.name != 'nt')
    skip_cloud = bool(opt_skip_cloud) if opt_skip_cloud is not None else True
    latest_sid = latest_snapshot_id(conn)
    old: dict[str, tuple] = {}
    if latest_sid is not None:
        for r in conn.execute(
            "SELECT rel_path, size, mtime, partial_hash, full_hash FROM entries"
            " WHERE snapshot_id=? AND is_dir=0 AND error IS NULL"
            "       AND is_symlink=0 AND partial_hash IS NOT NULL",
            (latest_sid,),
        ):
            # key by NFC so a drive first indexed on macOS (NFD paths, older
            # builds) still matches the NFC keys the walk produces now — the
            # hash reuse survives the one-time upgrade instead of re-hashing
            # every accented file
            old[nfc(r[0])] = (r[1], r[2], r[3], r[4])
    conn.close()
    return root, label, one_fs, skip_cloud, old, latest_sid


def refresh_drive(db_path: Path, do_full: bool = False) -> None:
    """Re-walk the original root and overwrite the latest snapshot in place.
    Reuses partial/full hashes for files unchanged by (size, mtime).
    Historical snapshots are preserved untouched.

    Staged: the inner index_drive() stages too, but by then the path already
    points inside STAGING_DIR, so that one is a no-op."""
    with staged_db(db_path) as _target:
        _refresh_drive(_target, do_full=do_full)


def _refresh_drive(db_path: Path, do_full: bool = False) -> None:
    root, label, one_fs, skip_cloud, old, sid = _read_drive_and_cache(db_path)
    print(f"  refresh: reusing {len(old)} cached entries from snapshot {sid}",
          file=sys.stderr)
    index_drive(root, db_path, label, do_full,
                one_fs=one_fs, skip_cloud=skip_cloud, reuse_old=old,
                mode="refresh", target_snapshot_id=sid)
    n = embed_meta_in_db(db_path)
    if n:
        print(f"  embedded {n} folder annotations into .db", file=sys.stderr)


def snapshot_drive(db_path: Path, do_full: bool = False,
                   auto_prune: bool = True,
                   keep_last: int = 10, keep_monthly: int = 12) -> int:
    """Take a snapshot, writing locally first when the db is in a cloud folder.

    A snapshot both appends a whole new set of rows and (with auto_prune)
    deletes old ones, so it is one of the heaviest writes here — and the one
    most likely to be running unattended while a sync client watches. See
    staged_db()."""
    with staged_db(db_path) as _target:
        return _snapshot_drive(_target, do_full=do_full, auto_prune=auto_prune,
                               keep_last=keep_last, keep_monthly=keep_monthly)


def _snapshot_drive(db_path: Path, do_full: bool = False,
                    auto_prune: bool = True,
                    keep_last: int = 10, keep_monthly: int = 12) -> int:
    """Re-walk the original root and create a *new* snapshot (preserving
    previous ones). Reuses hashes from the latest snapshot for files
    unchanged by (size, mtime). Returns the new snapshot id.

    If auto_prune is True, runs prune_snapshots() after with the given
    retention policy."""
    root, label, one_fs, skip_cloud, old, prev_sid = _read_drive_and_cache(db_path)
    print(f"  snapshot: reusing {len(old)} cached entries from snapshot {prev_sid}",
          file=sys.stderr)
    index_drive(root, db_path, label, do_full,
                one_fs=one_fs, skip_cloud=skip_cloud, reuse_old=old,
                mode="snapshot")
    # the snapshot just created is the new latest
    conn = open_db(db_path)
    new_sid = latest_snapshot_id(conn)
    if auto_prune:
        pruned = prune_snapshots(conn, keep_last=keep_last,
                                 keep_monthly=keep_monthly)
        if pruned:
            print(f"  prune: dropped {len(pruned)} old snapshot(s) "
                  f"({pruned})", file=sys.stderr)
    conn.commit()
    conn.close()
    return new_sid


# ---------- snapshot retention + diff ----------

def prune_snapshots(conn: sqlite3.Connection,
                    keep_last: int = 10,
                    keep_monthly: int = 12) -> list[int]:
    """Apply the retention policy: keep the `keep_last` most recent snapshots
    plus one per calendar month for the last `keep_monthly` months. Returns
    the list of pruned snapshot ids."""
    from datetime import datetime, timedelta, timezone
    snaps = list(conn.execute(
        "SELECT id, taken_at FROM snapshots ORDER BY taken_at DESC, id DESC"
    ))
    if not snaps:
        return []
    keep: set[int] = set()
    for sid, _ in snaps[:keep_last]:
        keep.add(sid)
    seen_months: set[tuple[int, int]] = set()
    cutoff = datetime.now() - timedelta(days=31 * keep_monthly)
    for sid, ts in snaps[keep_last:]:
        try:
            dt = datetime.fromisoformat(ts)
        except ValueError:
            keep.add(sid)  # unparseable → keep (defensive)
            continue
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        if dt < cutoff:
            continue
        month = (dt.year, dt.month)
        if month not in seen_months:
            seen_months.add(month)
            keep.add(sid)
    to_delete = [sid for sid, _ in snaps if sid not in keep]
    if to_delete:
        placeholders = ",".join("?" * len(to_delete))
        conn.execute(
            f"DELETE FROM entries_core WHERE snapshot_id IN ({placeholders})",
            to_delete,
        )
        conn.execute(
            f"DELETE FROM snapshots WHERE id IN ({placeholders})",
            to_delete,
        )
    return to_delete


def diff_snapshots(db_path: Path, from_id: int | None = None,
                   to_id: int | None = None, top_n: int = 10) -> dict:
    """Diff two snapshots by file. If ids are None, defaults to
    (previous, latest). Returns counts and per-folder rollups."""
    conn = open_db(db_path)
    snaps = list_snapshots(conn)
    if not snaps:
        sys.exit("no snapshots in db")
    if to_id is None:
        to_id = snaps[0]["id"]
    if from_id is None:
        if len(snaps) < 2:
            sys.exit("need at least 2 snapshots to diff (only 1 found)")
        from_id = snaps[1]["id"]
    if from_id == to_id:
        sys.exit("from and to are the same snapshot")
    a, b = from_id, to_id

    # v5 schema: path_id is a global int per unique path — same path across
    # snapshots has the same path_id. Use it for faster int joins instead of
    # text comparisons on rel_path.
    added = conn.execute(
        "SELECT b.rel_path, b.size FROM entries b"
        " WHERE b.snapshot_id=? AND b.is_dir=0"
        "   AND NOT EXISTS ("
        "     SELECT 1 FROM entries a WHERE a.snapshot_id=? AND a.path_id=b.path_id AND a.is_dir=0"
        "   )",
        (b, a),
    ).fetchall()
    removed = conn.execute(
        "SELECT a.rel_path, a.size FROM entries a"
        " WHERE a.snapshot_id=? AND a.is_dir=0"
        "   AND NOT EXISTS ("
        "     SELECT 1 FROM entries b WHERE b.snapshot_id=? AND b.path_id=a.path_id AND b.is_dir=0"
        "   )",
        (a, b),
    ).fetchall()
    modified = conn.execute(
        "SELECT b.rel_path, a.size, b.size FROM entries b"
        " JOIN entries a ON a.path_id=b.path_id"
        " WHERE b.snapshot_id=? AND a.snapshot_id=? AND b.is_dir=0 AND a.is_dir=0"
        "   AND (b.size != a.size OR b.partial_hash IS NOT a.partial_hash)",
        (b, a),
    ).fetchall()

    # The path_id join above is byte-exact, so the SAME file snapshotted on
    # two OSes (NFD on macOS, NFC on Windows — common when the .db is synced
    # via OneDrive and refreshed from both) has two path_ids and shows up as a
    # phantom removed+added pair. Reconcile by NFC: an added path whose NFC
    # form matches a removed path is the same file — drop both (or fold into
    # modified when the size changed) instead of double-counting it.
    _removed_by_nfc = {nfc(rp): (rp, sz) for rp, sz in removed}
    if _removed_by_nfc:
        _added_keep, _reconciled_add = [], set()
        for rp, sz in added:
            key = nfc(rp)
            match = _removed_by_nfc.get(key)
            if match is None:
                _added_keep.append((rp, sz))
            else:
                _reconciled_add.add(key)
                old_sz = match[1]
                if (old_sz or 0) != (sz or 0):
                    modified.append((rp, old_sz, sz))
        added = _added_keep
        removed = [(rp, sz) for rp, sz in removed
                   if nfc(rp) not in _reconciled_add]

    def top_folder_key(rel: str, depth: int = 2) -> str:
        parts = rel.split("/")
        return "/".join(parts[:depth]) if len(parts) > depth else parts[0]

    growth: dict[str, int] = defaultdict(int)
    addcount: dict[str, int] = defaultdict(int)
    for rp, sz in added:
        k = top_folder_key(rp)
        growth[k] += sz or 0
        addcount[k] += 1
    for rp, sz in removed:
        k = top_folder_key(rp)
        growth[k] -= sz or 0
        addcount[k] -= 1
    for rp, old_sz, new_sz in modified:
        k = top_folder_key(rp)
        growth[k] += (new_sz or 0) - (old_sz or 0)

    snap_a = next(s for s in snaps if s["id"] == a)
    snap_b = next(s for s in snaps if s["id"] == b)
    conn.close()

    return {
        "from": snap_a,
        "to": snap_b,
        "added_count": len(added),
        "added_bytes": sum(sz or 0 for _, sz in added),
        "removed_count": len(removed),
        "removed_bytes": sum(sz or 0 for _, sz in removed),
        "modified_count": len(modified),
        "modified_delta_bytes": sum((nsz or 0) - (osz or 0)
                                    for _, osz, nsz in modified),
        "top_growth": sorted(growth.items(), key=lambda kv: -kv[1])[:top_n],
        "top_shrink": sorted(growth.items(), key=lambda kv: kv[1])[:top_n],
        "top_count": sorted(addcount.items(), key=lambda kv: -kv[1])[:top_n],
    }


def print_diff(d: dict) -> None:
    fa = d["from"]; tb = d["to"]
    print(f"\n=== diff: snapshot #{fa['id']} ({fa['taken_at']}) "
          f"→ #{tb['id']} ({tb['taken_at']}) ===\n")
    print(f"  + {d['added_count']:>8,} files  +{human(d['added_bytes'])}")
    print(f"  − {d['removed_count']:>8,} files  −{human(d['removed_bytes'])}")
    delta = d['modified_delta_bytes']
    print(f"  ~ {d['modified_count']:>8,} modified  (size Δ "
          f"{'+' if delta >= 0 else ''}{human(abs(delta))})")
    net = d['added_bytes'] - d['removed_bytes'] + d['modified_delta_bytes']
    print(f"  ─────────────────────────────────")
    print(f"  net size change: {'+' if net >= 0 else '−'}{human(abs(net))}")
    print(f"\nTop folders by growth:")
    for k, v in d["top_growth"]:
        if v <= 0: break
        print(f"  +{human(v):>8}   {k}/")
    if any(v < 0 for _, v in d["top_shrink"]):
        print(f"\nTop folders by shrink:")
        for k, v in d["top_shrink"]:
            if v >= 0: break
            print(f"  −{human(-v):>8}   {k}/")


# ---------- export ----------

def _duplicate_rows(conn: sqlite3.Connection, min_size: int,
                    snapshot_id: int | None = None) -> list[dict]:
    """Flat row representation of duplicate file groups for export.
    Single JOIN query instead of N+1 (one query per group)."""
    sid = snapshot_id if snapshot_id is not None else latest_snapshot_id(conn)
    if sid is None:
        return []
    # Single JOIN: fetch all members of all duplicate groups at once.
    all_rows = conn.execute(
        "SELECT e.full_hash, g.cnt, e.rel_path, e.size, e.inode, e.device"
        " FROM entries e"
        " JOIN ("
        "   SELECT full_hash, COUNT(*) cnt FROM entries"
        "   WHERE snapshot_id=? AND is_dir=0 AND full_hash IS NOT NULL AND size>=?"
        "   GROUP BY full_hash HAVING cnt > 1"
        " ) g ON e.full_hash = g.full_hash"
        " WHERE e.snapshot_id=? AND e.is_dir=0"
        " ORDER BY e.full_hash, e.rel_path",
        (sid, min_size, sid),
    ).fetchall()

    # Group in Python (already ordered by full_hash)
    by_hash: dict[bytes, list] = defaultdict(list)
    for fh, cnt, rel, size, ino, dev in all_rows:
        by_hash[bytes(fh)].append((cnt, rel, size, ino, dev))

    rows: list[dict] = []
    for group_id, (fh, members) in enumerate(by_hash.items(), 1):
        count = members[0][0]
        size = members[0][2]
        hash_hex = fh.hex()
        distinct = {(ino, dev) for _, _, _, ino, dev in members if ino is not None}
        d = len(distinct) if distinct else count
        wasted = size * (d - 1)
        seen: set[tuple] = set()
        for _, rel, _, ino, dev in members:
            key = (ino, dev) if ino is not None else None
            is_hl = key is not None and key in seen
            if key is not None:
                seen.add(key)
            rows.append({
                "group_id": group_id,
                "hash": hash_hex,
                "size_bytes": size,
                "size_human": human(size),
                "group_count": count,
                "distinct_inodes": d,
                "wasted_bytes": wasted,
                "wasted_human": human(wasted),
                "path": rel,
                "is_hardlink": int(is_hl),
            })
    # sort: largest waste first, then alphabetical within group
    rows.sort(key=lambda r: (-r["wasted_bytes"], r["group_id"], r["path"]))
    return rows


def export_duplicates(db_path: Path, out_path: Path, fmt: str,
                      min_size: int, workers: int | None = None) -> None:
    conn = open_db(db_path)
    drv = conn.execute("SELECT root_path FROM drive LIMIT 1").fetchone()
    if drv:
        root = resolve_root(conn, drv[0])
        if root.is_dir():
            fill_full_hashes(conn, root, min_size, workers=workers)
        else:
            print(f"  warning: root {root} not mounted — using existing"
                  " full_hash only", file=sys.stderr)
    rows = _duplicate_rows(conn, min_size)
    conn.close()
    if not rows:
        print("  no duplicate groups found above min-size — nothing to export",
              file=sys.stderr)
        return

    if fmt == "csv":
        import csv
        with out_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    elif fmt == "xlsx":
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill
        except ImportError:
            sys.exit("openpyxl not installed. Install with: pip install openpyxl")
        wb = Workbook()
        ws = wb.active
        ws.title = "Duplicates"
        headers = list(rows[0].keys())
        ws.append(headers)
        bold = Font(bold=True)
        fill = PatternFill("solid", fgColor="EEEEEE")
        for cell in ws[1]:
            cell.font = bold
            cell.fill = fill
        for r in rows:
            ws.append([r[h] for h in headers])
        # column widths
        widths = {"path": 60, "hash": 28, "size_human": 12, "wasted_human": 14}
        for i, h in enumerate(headers, 1):
            ws.column_dimensions[chr(64 + i) if i <= 26 else "A"].width = widths.get(h, 14)
        ws.freeze_panes = "A2"
        wb.save(out_path)
    else:
        sys.exit(f"unknown export format: {fmt}")
    print(f"  wrote {len(rows)} rows to {out_path}", file=sys.stderr)


# ---------- folder size aggregation (treemap) ----------

def compute_folder_sizes(entries: list[tuple]) -> dict[int, int]:
    """Given iterable of (id, parent_id, is_dir, size), return id → cumulative
    size dict. Folder size = sum of all descendant file sizes. Iterative DFS
    so it handles deep trees without recursion-limit issues."""
    children: dict[int, list[int]] = defaultdict(list)
    is_dir_of: dict[int, bool] = {}
    file_size: dict[int, int] = {}
    roots: list[int] = []
    for eid, pid, isdir, sz in entries:
        is_dir_of[eid] = bool(isdir)
        if pid is None:
            roots.append(eid)
        else:
            children[pid].append(eid)
        if not isdir:
            file_size[eid] = sz or 0

    sizes: dict[int, int] = dict(file_size)
    for root in roots:
        # post-order iterative DFS
        stack: list[tuple[int, bool]] = [(root, False)]
        while stack:
            nid, visited = stack.pop()
            if visited:
                if nid not in sizes:
                    sizes[nid] = sum(sizes.get(c, 0) for c in children[nid])
            else:
                stack.append((nid, True))
                for c in children[nid]:
                    if c not in sizes:
                        stack.append((c, False))
    return sizes


# ---------- assisted cleanup ----------

CLEANUP_STRATEGIES = ("shortest", "oldest", "newest", "alphabetical")
CLEANUP_ACTIONS = ("delete", "quarantine")


def build_cleanup_plan(db_path: Path, min_size: int,
                       strategy: str = "shortest",
                       action: str = "quarantine") -> dict:
    """Decide what a cleanup would do, as structured data.

    This is the single source of truth for cleanup: `generate_cleanup_script`
    renders it to bash and `execute_cleanup_plan` performs it, so the script
    you preview and the actions the app runs can never drift apart.

    Strategies pick which copy to KEEP:
      shortest      — shortest rel_path (likely the "main" location)
      oldest        — smallest mtime (the original)
      newest        — largest mtime
      alphabetical  — sorted ascending

    Hardlink safety, preserved from the original script generator:
      * copies are grouped by (inode, device), so one physical file reachable
        through several paths counts once;
      * a group whose paths all share a single inode is skipped entirely —
        deleting them frees nothing;
      * hardlink siblings of an acted-on copy are recorded for display only
        and are never themselves acted on.
    Group numbers count skipped groups too, so they match the .db's grouping.
    """
    if strategy not in CLEANUP_STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")
    if action not in CLEANUP_ACTIONS:
        raise ValueError(f"unknown action: {action}")

    conn = open_db(db_path)
    drv = conn.execute(
        "SELECT label, root_path FROM drive LIMIT 1"
    ).fetchone()
    if not drv:
        sys.exit("db has no drive record")
    label, root_path = drv
    root_path = str(resolve_root(conn, root_path))
    sid = latest_snapshot_id(conn)
    if sid is None:
        sys.exit("no snapshots")

    groups = conn.execute(
        "SELECT full_hash, COUNT(*) c FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND full_hash IS NOT NULL"
        "   AND size >= ?"
        " GROUP BY full_hash HAVING c > 1",
        (sid, min_size),
    ).fetchall()

    stamp = time.strftime("%Y%m%dT%H%M%S")
    plan_groups: list[dict] = []
    total_freeable = 0
    total_logical = 0
    n_actions = 0
    n_hardlink_notes = 0
    n_clone_actions = 0
    n_clone_unknown = 0

    for gnum, (fh, _count) in enumerate(groups, 1):
        members = conn.execute(
            "SELECT rel_path, size, mtime, inode, device FROM entries"
            " WHERE snapshot_id=? AND full_hash=? AND is_dir=0",
            (sid, fh),
        ).fetchall()
        # group by (inode, device) so each physical file is represented once
        by_inode: dict[tuple, list[tuple]] = defaultdict(list)
        for rp, sz, mt, ino, dev in members:
            key = (ino, dev) if ino is not None else (rp, dev)
            by_inode[key].append((rp, sz, mt))

        if len(by_inode) < 2:
            # all paths point to a single physical file (just hardlinks) →
            # no real duplication, skip
            continue

        # one "representative" path per inode (first by rel_path) +
        # mtime + size + the list of hardlink siblings
        reps: list[tuple] = []
        for key, paths in by_inode.items():
            paths_sorted = sorted(paths, key=lambda x: x[0])
            rp0, sz0, mt0 = paths_sorted[0]
            siblings = [p for p in paths_sorted[1:]]
            reps.append((key, rp0, sz0, mt0, siblings))

        # choose keeper
        if strategy == "shortest":
            keeper_idx = min(range(len(reps)), key=lambda i: len(reps[i][1]))
        elif strategy == "oldest":
            keeper_idx = min(range(len(reps)),
                             key=lambda i: reps[i][3] or float("inf"))
        elif strategy == "newest":
            keeper_idx = max(range(len(reps)),
                             key=lambda i: reps[i][3] or 0)
        else:  # alphabetical
            keeper_idx = min(range(len(reps)), key=lambda i: reps[i][1])

        size = reps[0][2]
        keeper_rp = reps[keeper_idx][1]
        keeper_hardlinks = [sib_rp for sib_rp, _, _ in reps[keeper_idx][4]]
        n_hardlink_notes += len(keeper_hardlinks)

        # Which of these copies are APFS clones of each other. Only the
        # already-confirmed duplicates get probed -- a handful of files with
        # the drive mounted, not a pass over the index.
        offsets = {rp: physical_offset(f"{root_path}/{rp}")
                   for _k, rp, _s, _m, _sib in reps}
        clones_known = all(o is not None for o in offsets.values())
        if not clones_known:
            n_clone_unknown += 1
        # the keeper survives, so its extent is never released
        held: dict[int, str] = {}
        keeper_off = offsets[keeper_rp]
        if keeper_off is not None:
            held[keeper_off] = keeper_rp

        actions: list[dict] = []
        for i, (key, rp, sz, mt, siblings) in enumerate(reps):
            if i == keeper_idx:
                continue
            safe = rp.replace("/", "__").replace(" ", "_")
            sib_rels = [sib_rp for sib_rp, _, _ in siblings]
            off = offsets[rp]
            # A clone of something we are keeping frees nothing. Say so per
            # action rather than only in the total, because the per-file list
            # is what the user reads before running the script.
            if clones_known and off in held:
                frees, clone_of = 0, held[off]
                n_clone_actions += 1
            else:
                frees, clone_of = sz, None
                if off is not None:
                    held[off] = rp
            actions.append({
                "rel_path": rp,
                "full_path": f"{root_path}/{rp}",
                "size": sz,
                "mtime": mt,
                # only meaningful for action="quarantine"
                "dest_name": f"g{gnum:04d}_i{i}__{safe}",
                "hardlinks": sib_rels,
                # bytes this action actually returns to the filesystem;
                # differs from size only for APFS clones
                "frees_bytes": frees,
                "clone_of": clone_of,
            })
            n_actions += 1
            total_freeable += frees
            total_logical += sz
            n_hardlink_notes += len(sib_rels)

        plan_groups.append({
            "group": gnum,
            "hash_hex": fh.hex(),
            "size": size,
            "n_copies": len(by_inode),
            "keeper": keeper_rp,
            "keeper_full_path": f"{root_path}/{keeper_rp}",
            "keeper_hardlinks": keeper_hardlinks,
            "actions": actions,
        })

    # Why the plan can be empty while the Duplicates tab is full.
    #
    # That list groups by (size, partial_hash) — the cheap filter — and shows
    # unconfirmed matches as '≈'. Cleanup deliberately refuses to act on those:
    # two files sharing a size and their first/last 64 KiB are *probably*
    # identical, and "probably" is not a basis for deleting anything. So it
    # requires a stored full_hash, which an index made without --full does not
    # have until the confirm step runs.
    #
    # Left unsaid, that produced a plan of 0 actions on a drive with tens of
    # gigabytes of duplicates, which reads as "nothing to clean". Count what
    # was held back so the caller can say so instead.
    unconfirmed = conn.execute(
        "SELECT size, COUNT(*) c FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND size >= ?"
        "   AND partial_hash IS NOT NULL AND full_hash IS NULL"
        " GROUP BY size, partial_hash HAVING c > 1",
        (sid, min_size),
    ).fetchall()
    n_unconfirmed_groups = len(unconfirmed)
    unconfirmed_bytes = sum(sz * (c - 1) for sz, c in unconfirmed)

    conn.close()
    return {
        "label": label,
        "root_path": root_path,
        "strategy": strategy,
        "action": action,
        "min_size": min_size,
        "stamp": stamp,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        # quarantine target, matching the script's "$HOME/..." expression
        "quarantine_dir": str(QUARANTINE_DIR / f"{label}-{stamp}"),
        "groups": plan_groups,
        "n_actions": n_actions,
        "n_hardlink_notes": n_hardlink_notes,
        # what deleting actually returns to the filesystem
        "total_freeable": total_freeable,
        # what the old size × (copies − 1) arithmetic would have promised;
        # equal to total_freeable unless APFS clones were found
        "total_logical": total_logical,
        "n_clone_actions": n_clone_actions,
        # groups where at least one copy could not be probed — their figures
        # are the logical upper bound, not a measurement
        "n_clone_unknown": n_clone_unknown,
        # candidates excluded for want of a confirmed full hash
        "n_unconfirmed_groups": n_unconfirmed_groups,
        "unconfirmed_bytes": unconfirmed_bytes,
    }


def generate_cleanup_script(db_path: Path, min_size: int,
                            strategy: str = "shortest",
                            action: str = "quarantine",
                            flavor: str | None = None) -> str:
    """Build a plan and render it as a script (CLI entry point).

    flavor defaults to the platform's, so `dx cleanup` on Windows writes
    PowerShell without the user having to ask.
    """
    return render_cleanup_script(
        build_cleanup_plan(db_path, min_size, strategy=strategy, action=action),
        flavor=flavor)


CLEANUP_FLAVORS = ("bash", "powershell")


def default_script_flavor() -> str:
    """Which dialect to render for. Follows the platform we are running on,
    not the one that indexed the drive: a plan's paths are resolved for *this*
    machine, so a .ps1 full of /Volumes/... paths — or a .sh full of E:\\... —
    could never be run anywhere."""
    return "powershell" if os.name == "nt" else "bash"


def cleanup_script_suffix(flavor: str) -> str:
    return ".ps1" if flavor == "powershell" else ".sh"


def render_cleanup_script(plan: dict, flavor: str | None = None) -> str:
    """Render a plan from `build_cleanup_plan` as a script the user reviews
    and runs by hand. The in-app "run plan" button executes this very same
    plan object, so the script and the app can never disagree.

    Both dialects are emitted from one walk over the plan, so they cannot come
    to cover different actions either.

    The PowerShell flavour uses -LiteralPath throughout. This is not a style
    choice: Remove-Item/Move-Item treat [ ] in -Path as a wildcard character
    class, so `Remove-Item 'IMG[1].jpg'` matches nothing and silently leaves
    the duplicate behind — and names of that shape are everywhere in photo
    collections. -LiteralPath takes the name exactly as written.
    """
    flavor = flavor or default_script_flavor()
    if flavor not in CLEANUP_FLAVORS:
        raise ValueError(f"unknown flavor {flavor!r}")
    ps = flavor == "powershell"

    label, root_path = plan["label"], plan["root_path"]
    strategy, action = plan["strategy"], plan["action"]
    min_size = plan["min_size"]
    q = _ps_quote if ps else _shell_quote
    sep = "\\" if ps else "/"
    # keep the PowerShell flavour's own furniture ASCII: Windows PowerShell
    # 5.1 is still the default shell and only reads UTF-8 reliably via the BOM
    # we prepend below. File names may well be accented and must survive, but
    # there is no reason to spend that risk on decoration too.
    hl, rule, dot = ("->", "-" * 48, "*") if ps else ("↳", "─" * 48, "·")

    out: list[str] = []
    if ps:
        out += [
            "# drive-xray cleanup plan",
        ]
    else:
        out += [
            "#!/usr/bin/env bash",
            f"# drive-xray cleanup plan",
        ]
    out += [
        f"# Drive label : {label}",
        f"# Drive root  : {root_path}",
        f"# Generated   : {plan['generated_at']}",
        f"# Strategy    : keep '{strategy}'   (action: {action})",
        f"# Min size    : {human(min_size)} ({min_size} bytes)",
        "#",
        "# Review every line. Comment out (#) anything you want to keep.",
        "# Hardlinks share storage with another path; lines pointing at",
        "# hardlinked-but-already-kept inodes are commented out.",
        "#",
    ]
    if ps:
        out += [
            "# Paths are passed as -LiteralPath, so names containing [ ] are",
            "# taken literally instead of as wildcards.",
            "#",
            "# After review, run with:",
            "#   Unblock-File <this-file>   # clears the downloaded-file block",
            "#   powershell -ExecutionPolicy Bypass -File <this-file>",
            "",
            "$ErrorActionPreference = 'Stop'",
            "",
        ]
    else:
        out += [
            "# After review, run with:  bash <this-file>",
            "",
            "set -euo pipefail",
            "",
        ]

    if action == "quarantine":
        qrel = f".drive-xray-quarantine{sep}{label}-{plan['stamp']}"
        if ps:
            out += [
                f"$QUARANTINE = Join-Path $HOME {_ps_quote(qrel)}",
                "New-Item -ItemType Directory -Force -Path $QUARANTINE | Out-Null",
                'Write-Host "moving copies to: $QUARANTINE"',
                "",
            ]
        else:
            out += [
                f'QUARANTINE="$HOME/{qrel}"',
                'mkdir -p "$QUARANTINE"',
                'echo "moving copies to: $QUARANTINE"',
                "",
            ]

    for g in plan["groups"]:
        out.append(f"# === Group {g['group']}: {g['n_copies']} distinct copies"
                   f" of {human(g['size'])}  {dot}  hash={g['hash_hex'][:12]} ===")
        out.append(f"#   KEEP   : {g['keeper']}")
        for sib_rp in g["keeper_hardlinks"]:
            out.append(f'#   keep{hl}hl: {sib_rp}  (hardlink to KEEP)')
        for a in g["actions"]:
            full = q(a["full_path"])
            if action == "delete":
                out.append(
                    f"Remove-Item -LiteralPath {full}  # {human(a['size'])}"
                    if ps else
                    f"rm   {full}  # {human(a['size'])}")
            else:
                dst_name = q(a["dest_name"])
                out.append(
                    f"Move-Item -LiteralPath {full} -Destination "
                    f"(Join-Path $QUARANTINE {dst_name})  # {human(a['size'])}"
                    if ps else
                    f'mv   {full}  "$QUARANTINE"/{dst_name}  # {human(a["size"])}')
            if a.get("clone_of"):
                out.append(f"#    {hl} APFS clone of {a['clone_of']} — shares "
                           f"its blocks, so this frees 0 bytes")
            for sib_rp in a["hardlinks"]:
                sib_full = q(f"{root_path}{sep}{sib_rp.replace('/', sep)}"
                             if ps else f"{root_path}/{sib_rp}")
                out.append(f"#    {hl} hardlink (same inode, no extra space): "
                           f"{sib_full}")
        out.append("")

    out += [
        f"# -- Summary {rule[:38]}" if ps else
        f"# ── Summary ──────────────────────────────────────",
        f"# Actions     : {plan['n_actions']}",
        f"# Hardlink notes: {plan['n_hardlink_notes']}",
        f"# Reclaimable : ~{human(plan['total_freeable'])}"
        f" ({plan['total_freeable']} bytes)",
    ]
    # Only say it when it happened: on every other filesystem these two are
    # equal and the extra lines would be noise.
    if plan.get("n_clone_actions"):
        out.append(
            f"# APFS clones : {plan['n_clone_actions']} of the files above "
            f"share blocks with a copy being kept and free nothing "
            f"(logical total would be {human(plan.get('total_logical', 0))})")
    if plan.get("n_clone_unknown"):
        out.append(
            f"# NOTE        : {plan['n_clone_unknown']} group(s) could not be "
            f"probed for clones — their share of the figure above is an upper "
            f"bound, not a measurement")
    text = "\n".join(out) + "\n"
    # UTF-8 BOM: without it Windows PowerShell 5.1 decodes the file as the
    # ANSI code page and mangles every accented file name in it.
    return "\ufeff" + text if ps else text


def execute_cleanup_plan(plan: dict, progress_cb=None,
                         db_path: str = "") -> dict:
    """Carry out a plan from `build_cleanup_plan` — the in-app equivalent of
    running its generated script by hand.

    Safety, in order:
      * refuses outright if the drive root is not currently mounted, so a
        stale index can never be applied to the wrong filesystem;
      * for quarantine, the destination folder is created up-front — if the
        disk is full or unwritable we fail before touching a single file;
      * every file is re-checked against the index (`verify_file`) immediately
        before its action: anything missing, resized, or otherwise changed
        since indexing is SKIPPED, not acted on;
      * `execute_file_action` re-checks that the target is inside the drive
        root and appends every outcome to the audit log.

    Hardlink siblings recorded in the plan are never acted on — they are the
    same physical file as a copy that is being kept or moved.

    progress_cb(done, total, rel_path) is called before each action so a UI
    can show progress. Returns a summary dict; nothing is raised for
    per-file problems, they are reported in `skipped` / `errors`.
    """
    root = Path(plan["root_path"])
    action = plan["action"]
    result: dict = {
        "ok": 0, "freed_bytes": 0, "skipped": [], "errors": [],
        "quarantine_dir": plan["quarantine_dir"] if action == "quarantine" else None,
        "aborted": None,
    }

    if not root.is_dir():
        result["aborted"] = f"drive root not mounted: {root}"
        return result

    qdir = None
    if action == "quarantine":
        qdir = Path(plan["quarantine_dir"])
        try:
            qdir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            result["aborted"] = f"cannot create quarantine folder: {exc}"
            return result

    todo = [(g, a) for g in plan["groups"] for a in g["actions"]]
    total = len(todo)
    for i, (grp, act) in enumerate(todo):
        if progress_cb:
            progress_cb(i, total, act["rel_path"])
        # re-verify against the index right before acting: the drive may have
        # changed since it was walked
        check = verify_file(root, act["rel_path"], act["size"])
        if not check["ok"]:
            result["skipped"].append({
                "rel_path": act["rel_path"], "reason": check["reason"],
            })
            continue
        r = execute_file_action(
            check["full_path"], action, root_path=root, db_path=db_path,
            quarantine_dir=qdir, dest_name=act["dest_name"],
        )
        if r["ok"]:
            result["ok"] += 1
            result["freed_bytes"] += act["size"]
        else:
            result["errors"].append({
                "rel_path": act["rel_path"], "error": r["error"],
            })
    if progress_cb:
        progress_cb(total, total, "")
    return result


def _shell_quote(s: str) -> str:
    """Conservative single-quote shell escape."""
    return "'" + s.replace("'", "'\\''") + "'"


def _ps_quote(s: str) -> str:
    """PowerShell single-quoted literal.

    Inside '...' PowerShell expands nothing — not $, not the backtick — and
    the only escape is a doubled quote. That makes this safe for Windows
    paths, whose backslashes would need doubling in a "..." string.
    """
    return "'" + s.replace("'", "''") + "'"


# ---------- compact ----------

def compact_db(db_path: Path) -> None:
    """VACUUM + WAL checkpoint to physically shrink the .db file.

    Staged. A VACUUM rewrites the entire database, so run against a cloud
    folder it is the worst case of all: every byte changes, and the sync
    client uploads the whole file while the rewrite is still in progress."""
    with staged_db(db_path) as _target:
        _compact_db(_target)


def _compact_db(db_path: Path) -> None:
    """VACUUM + WAL checkpoint to physically shrink the .db file. Also runs
    the v2→v3 migration via open_db if it hasn't happened yet."""
    before = db_path.stat().st_size if db_path.exists() else 0
    wal = Path(str(db_path) + "-wal")
    before_wal = wal.stat().st_size if wal.exists() else 0
    # Step 1: open & migrate. Commit and close cleanly so no locks remain.
    conn = open_db(db_path)
    conn.commit()
    conn.close()
    # Step 2: fresh autocommit connection for checkpoint + VACUUM + checkpoint.
    # VACUUM in WAL mode writes a new copy through the WAL, so we need a
    # second checkpoint after VACUUM to fold it back in and truncate the WAL.
    print("  checkpoint + vacuum + checkpoint...", file=sys.stderr)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # fold VACUUM output back in
    conn.close()
    after = db_path.stat().st_size
    after_wal = wal.stat().st_size if wal.exists() else 0
    print(f"  {human(before)} + {human(before_wal)} (wal)"
          f" → {human(after)} + {human(after_wal)} (wal)"
          f"  [-{human(before + before_wal - after - after_wal)}]",
          file=sys.stderr)


# ---------- compare ----------

def compare(db_a: Path, db_b: Path, min_size: int) -> None:
    # use open_db so older .db files migrate to v4 on the fly
    ca = open_db(db_a)
    cb = open_db(db_b)
    da = ca.execute("SELECT label, root_path FROM drive LIMIT 1").fetchone()
    db = cb.execute("SELECT label, root_path FROM drive LIMIT 1").fetchone()
    va = get_hash_version(ca)
    vb = get_hash_version(cb)
    sid_a = latest_snapshot_id(ca)
    sid_b = latest_snapshot_id(cb)
    print(f"A = {da[0]} ({da[1]})  [hash v{va}, snapshot {sid_a}]")
    print(f"B = {db[0]} ({db[1]})  [hash v{vb}, snapshot {sid_b}]")
    if va != vb:
        print(f"\nWARNING: partial-hash versions differ. Matches will be unreliable.\n"
              f"Re-index both drives with the current version (v{HASH_VERSION}).\n",
              file=sys.stderr)
    print()

    # index B by (size, partial)
    b_index: dict[tuple[int, str], list[tuple[str, str | None]]] = defaultdict(list)
    for size, partial, rel, fh in cb.execute(
        "SELECT size, partial_hash, rel_path, full_hash FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND size >= ? AND partial_hash IS NOT NULL",
        (sid_b, min_size),
    ):
        b_index[(size, partial)].append((rel, fh))

    matches = 0
    matched_size = 0
    confirmed = 0
    only_a = 0
    for size, partial, rel_a, fh_a in ca.execute(
        "SELECT size, partial_hash, rel_path, full_hash FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND size >= ? AND partial_hash IS NOT NULL",
        (sid_a, min_size),
    ):
        hits = b_index.get((size, partial))
        if not hits:
            only_a += 1
            continue
        for rel_b, fh_b in hits:
            tag = "≈"  # likely match
            if fh_a and fh_b:
                if fh_a == fh_b:
                    tag = "="
                    confirmed += 1
                else:
                    continue  # full hashes differ → not a match
            matches += 1
            matched_size += size
            print(f"  {tag} {human(size):>8}  A:{rel_a}\n           B:{rel_b}")
    print(f"\nmatches: {matches} ({human(matched_size)})  confirmed-by-full-hash: {confirmed}")
    print(f"only in A: {only_a} files")
    ca.close(); cb.close()


# ---------- cross-drive dedupe ----------

def cross_dedupe(
    db_labels: list[tuple[Path, str]],
    min_size: int = 1024 * 1024,
) -> list[dict]:
    """Find files duplicated across multiple drives.

    db_labels — list of (db_path, drive_label).
    Returns groups sorted by wasted_bytes desc. Each group:
      {"size": int, "confirmed": bool, "wasted_bytes": int,
       "copies": [{"drive": str, "path": str}, ...]}
    Drives that are not mounted / have no snapshot are silently skipped.
    """
    # (size, partial_hash) → [(rel_path, full_hash_or_None, drive_label)]
    index: dict[tuple[int, bytes], list] = defaultdict(list)

    for db_path, label in db_labels:
        try:
            conn = open_db(db_path)
        except Exception:
            continue
        sid = latest_snapshot_id(conn)
        if sid is None:
            conn.close()
            continue
        # deduplicate by (inode, device) within the same db so APFS firmlinks
        # (e.g. /Users/… == /System/Volumes/Data/Users/…, same inode+dev)
        # don't create false cross-drive duplicates.
        _seen_inodes: set[tuple[int, int]] = set()
        for size, partial, rel, fh, ino, dev in conn.execute(
            "SELECT size, partial_hash, rel_path, full_hash, inode, device"
            " FROM entries"
            " WHERE snapshot_id=? AND is_dir=0 AND size>=? AND partial_hash IS NOT NULL",
            (sid, min_size),
        ):
            if ino is not None and dev is not None:
                key = (int(ino), int(dev))
                if key in _seen_inodes:
                    continue
                _seen_inodes.add(key)
            index[(size, partial)].append((rel, fh, label))
        conn.close()

    groups: list[dict] = []
    for (size, _partial), copies in index.items():
        # skip groups entirely within one drive
        if len({c[2] for c in copies}) < 2:
            continue

        all_have_fh = all(c[1] is not None for c in copies)
        if all_have_fh:
            # group further by exact full_hash
            by_fh: dict[bytes, list] = defaultdict(list)
            for rel, fh, lbl in copies:
                by_fh[fh].append({"drive": lbl, "path": rel})
            for sub in by_fh.values():
                if len({c["drive"] for c in sub}) < 2:
                    continue
                _drive_counts: dict[str, int] = {}
                for _c in sub:
                    _drive_counts[_c["drive"]] = _drive_counts.get(_c["drive"], 0) + 1
                groups.append({
                    "size": size,
                    "confirmed": True,
                    "wasted_bytes": size * (len(sub) - 1),
                    "copies": sub,
                    # drives that appear >1× in same group → likely firmlink
                    "intra_drives": [d for d, n in _drive_counts.items() if n > 1],
                })
        else:
            _drive_counts2: dict[str, int] = {}
            for _c in copies:
                _drive_counts2[_c[2]] = _drive_counts2.get(_c[2], 0) + 1
            groups.append({
                "size": size,
                "confirmed": False,
                "wasted_bytes": size * (len(copies) - 1),
                "copies": [{"drive": c[2], "path": c[0]} for c in copies],
                "intra_drives": [d for d, n in _drive_counts2.items() if n > 1],
            })

    groups.sort(key=lambda g: -g["wasted_bytes"])
    return groups


def single_copy_files(
    db_labels: list[tuple[Path, str]],
    min_size: int = 1024 * 1024,
    target_label: str | None = None,
    max_files: int = 10000,
) -> dict:
    """Find files whose content exists on only ONE drive — i.e. no backup.

    The inverse of `cross_dedupe`: instead of "what is duplicated", answers
    "what would I lose if a single drive died". A file is *at risk* when no
    OTHER indexed drive holds identical content (matched by size + partial
    hash, confirmed by full hash when both sides have it).

    Internal copies within the *same* physical drive are NOT a backup — if
    the disk dies, every internal copy dies with it — so content confined to
    one drive is flagged even when duplicated inside that drive. Such internal
    duplicates are collapsed to a single at-risk entry (bytes counted once)
    with `internal_copies` recording how many paths hold it.

    Note: files without a partial hash (unhashable / errored at index time)
    are skipped, mirroring `cross_dedupe`. Drives need not be mounted — this
    reads the .db snapshots directly.

    Args:
        db_labels: list of (db_path, drive_label).
        min_size: ignore files smaller than this (bytes).
        target_label: if given, report only at-risk files on that drive;
            otherwise report across every drive.
        max_files: cap on the returned `at_risk` list (largest first). Totals
            always reflect the full set; `truncated` flags when the cap hits.

    Returns:
        {
          "drives": [labels actually read],
          "target": target_label or None,
          "at_risk": [{"drive","path","size","internal_copies"}, ...]  size desc,
          "at_risk_bytes": int,   # unique content, each counted once
          "at_risk_count": int,   # number of at-risk content items
          "truncated": bool,
          "by_folder": [{"drive","folder","bytes","count"}, ...]  top 40 by bytes,
          "per_drive": {label: {"bytes": int, "count": int}},
        }
    """
    # (size, partial) → list of {"drive", "path", "fh"}
    index: dict[tuple[int, bytes], list] = defaultdict(list)
    drives_read: list[str] = []

    for db_path, label in db_labels:
        try:
            conn = open_db(db_path)
        except Exception:
            continue
        sid = latest_snapshot_id(conn)
        if sid is None:
            conn.close()
            continue
        drives_read.append(label)
        # dedupe by (inode, device) within a db so APFS firmlinks don't look
        # like internal copies.
        _seen_inodes: set[tuple[int, int]] = set()
        for size, partial, rel, fh, ino, dev in conn.execute(
            "SELECT size, partial_hash, rel_path, full_hash, inode, device"
            " FROM entries"
            " WHERE snapshot_id=? AND is_dir=0 AND size>=? AND partial_hash IS NOT NULL",
            (sid, min_size),
        ):
            if ino is not None and dev is not None:
                ikey = (int(ino), int(dev))
                if ikey in _seen_inodes:
                    continue
                _seen_inodes.add(ikey)
            index[(size, partial)].append({"drive": label, "path": rel, "fh": fh})
        conn.close()

    # Need ≥2 drives with actual data — otherwise "single copy" is trivially
    # true for everything and the result would be dangerously misleading
    # (e.g. an empty/stub .db silently dropping out of the comparison).
    if len(drives_read) < 2:
        return {
            "drives": drives_read,
            "target": target_label,
            "at_risk": [],
            "at_risk_bytes": 0,
            "at_risk_count": 0,
            "truncated": False,
            "by_folder": [],
            "per_drive": {},
            "insufficient": True,
        }

    def _emit_at_risk(size: int, members: list) -> list[dict]:
        """Given a content sub-group confined to ONE drive, collapse to a
        single at-risk entry keyed on the shortest path."""
        drive = members[0]["drive"]
        rep = min(members, key=lambda m: (len(m["path"]), m["path"]))["path"]
        return [{
            "drive": drive,
            "path": rep,
            "size": size,
            "internal_copies": len(members),
        }]

    at_risk: list[dict] = []
    for (size, _partial), members in index.items():
        distinct_drives = {m["drive"] for m in members}
        if len(distinct_drives) >= 2:
            # present on multiple drives at the (size, partial) level.
            # Refine with full_hash where available: a full_hash sub-group
            # confined to one drive is still at risk (the cross-drive match
            # was only a partial-hash collision, not identical content).
            if all(m["fh"] is not None for m in members):
                by_fh: dict[bytes, list] = defaultdict(list)
                for m in members:
                    by_fh[m["fh"]].append(m)
                for sub in by_fh.values():
                    if len({m["drive"] for m in sub}) < 2:
                        at_risk.extend(_emit_at_risk(size, sub))
            # else: unconfirmed cross-drive match — assume backed up (do not
            # cry wolf). Partial-hash collisions on identical size are rare.
        else:
            # content confined to a single drive → at risk.
            at_risk.extend(_emit_at_risk(size, members))

    # optional per-drive focus
    if target_label is not None:
        at_risk = [r for r in at_risk if r["drive"] == target_label]

    at_risk.sort(key=lambda r: -r["size"])

    at_risk_bytes = sum(r["size"] for r in at_risk)
    at_risk_count = len(at_risk)

    # per-drive totals
    per_drive: dict[str, dict] = {}
    for r in at_risk:
        d = per_drive.setdefault(r["drive"], {"bytes": 0, "count": 0})
        d["bytes"] += r["size"]
        d["count"] += 1

    # folder rollup: aggregate by immediate parent (per drive)
    folder_agg: dict[tuple[str, str], dict] = {}
    for r in at_risk:
        slash = r["path"].rfind("/")
        folder = r["path"][:slash] if slash >= 0 else "."
        fk = (r["drive"], folder)
        fa = folder_agg.setdefault(fk, {"bytes": 0, "count": 0})
        fa["bytes"] += r["size"]
        fa["count"] += 1
    by_folder = sorted(
        ({"drive": d, "folder": f, "bytes": v["bytes"], "count": v["count"]}
         for (d, f), v in folder_agg.items()),
        key=lambda x: -x["bytes"],
    )[:40]

    truncated = at_risk_count > max_files
    return {
        "drives": drives_read,
        "target": target_label,
        "at_risk": at_risk[:max_files],
        "at_risk_bytes": at_risk_bytes,
        "at_risk_count": at_risk_count,
        "truncated": truncated,
        "by_folder": by_folder,
        "per_drive": per_drive,
        "insufficient": False,
    }


def cold_data(
    db_path: Path,
    older_than_days: int = 730,
    min_size: int = 100 * 1024 * 1024,
    max_rows: int = 1000,
) -> dict:
    """Find 'cold' folders — archive candidates whose newest file predates a
    cutoff. For each folder, the reference time is the MOST RECENT mtime among
    all files anywhere beneath it (a folder's own mtime is misleading: it does
    not change when a deep descendant is modified).

    Reports *maximal* cold folders: the highest point of each cold subtree
    (a cold folder whose parent is not cold, or whose parent is the root). This
    yields clean archive units — "this entire tree is untouched since <date>"
    — instead of every nested subfolder. Maximal candidates never nest, so
    their sizes are disjoint and sum without double-counting.

    Args:
        db_path: an indexed drive .db.
        older_than_days: a folder is cold when its newest file is older.
        min_size: ignore candidate folders smaller than this (total bytes).
        max_rows: cap the returned candidate list (largest first); `total_*`
            always reflect the full set.

    Returns:
        {
          "cutoff_iso": str, "older_than_days": int,
          "candidates": [{"folder","size","newest_iso","file_count"}, ...] size desc,
          "total_bytes": int, "total_folders": int, "truncated": bool,
        }
    """
    empty = {
        "cutoff_iso": "", "older_than_days": older_than_days,
        "candidates": [], "total_bytes": 0, "total_folders": 0,
        "truncated": False,
    }
    if not db_path.exists():
        return empty
    try:
        conn = open_db(db_path)
        sid = latest_snapshot_id(conn)
        if sid is None:
            conn.close()
            return empty
        rows = conn.execute(
            "SELECT rel_path, size, mtime FROM entries"
            " WHERE snapshot_id=? AND is_dir=0 AND error IS NULL"
            "   AND mtime IS NOT NULL",
            (sid,),
        ).fetchall()
        conn.close()
    except Exception:
        return empty

    cutoff = time.time() - older_than_days * 86400

    # Per-folder rollup over ALL descendant files: [newest_mtime, bytes, count].
    agg: dict[str, list] = {}
    for rel, size, mtime in rows:
        size = size or 0
        parts = rel.split("/")
        # ancestor folders: root plus every proper directory prefix
        ancestors = ["."]
        for k in range(1, len(parts)):
            ancestors.append("/".join(parts[:k]))
        for f in ancestors:
            a = agg.get(f)
            if a is None:
                agg[f] = [mtime, size, 1]
            else:
                if mtime > a[0]:
                    a[0] = mtime
                a[1] += size
                a[2] += 1

    cold = {f for f, (mx, _sz, _c) in agg.items() if mx < cutoff}

    def _parent(f: str) -> str | None:
        if f == ".":
            return None
        s = f.rfind("/")
        return f[:s] if s >= 0 else "."

    # maximal cold folders: break at the top of each cold subtree, and always
    # break at top-level (a cold root '.' means the whole drive is cold — we
    # still list its top folders rather than the drive itself).
    candidates = []
    for f in cold:
        if f == ".":
            continue
        par = _parent(f)
        if par not in cold or par == ".":
            mx, sz, cnt = agg[f]
            if sz >= min_size:
                candidates.append({
                    "folder": f,
                    "size": sz,
                    "newest_iso": datetime.datetime.fromtimestamp(mx)
                                          .isoformat(timespec="seconds"),
                    "file_count": cnt,
                })

    candidates.sort(key=lambda c: -c["size"])
    total_bytes = sum(c["size"] for c in candidates)
    total_folders = len(candidates)
    return {
        "cutoff_iso": datetime.datetime.fromtimestamp(cutoff)
                              .isoformat(timespec="seconds"),
        "older_than_days": older_than_days,
        "candidates": candidates[:max_rows],
        "total_bytes": total_bytes,
        "total_folders": total_folders,
        "truncated": total_folders > max_rows,
    }


def generate_backup_script(result: dict, db_labels: list, target_dir: str,
                           shell: str = "sh") -> str:
    """Turn a `single_copy_files` result into a copy script that backs up the
    at-risk files (those on only ONE drive) to `target_dir`, namespaced by
    source drive. NOT executed here — the user reviews and runs it.

    shell='sh'  → rsync with --files-from (macOS/Linux; source drives mounted).
    shell='bat' → robocopy per source drive (Windows).
    """
    roots: dict[str, str] = {}
    for db, label in db_labels:
        try:
            conn = open_db(db)
            row = conn.execute("SELECT root_path FROM drive LIMIT 1").fetchone()
            if row and row[0]:
                roots[label] = str(resolve_root(conn, row[0]))
            conn.close()
        except Exception:
            pass
    by_drive: dict[str, list[str]] = defaultdict(list)
    for r in result.get("at_risk", []):
        by_drive[r["drive"]].append(r["path"])

    if shell == "bat":
        out = ["@echo off",
               "REM drive-xray backup — copies files that exist on only ONE",
               "REM drive to your backup target. Review before running.",
               f"REM target: {target_dir}", ""]
        for label, rels in by_drive.items():
            src = roots.get(label)
            if not src:
                continue
            out.append(f"REM ==== {label}: {len(rels)} files ====")
            for rel in rels:
                w = rel.replace("/", "\\")
                sub = w.rsplit("\\", 1)[0] if "\\" in w else ""
                out.append(
                    f'robocopy "{src}\\{sub}" "{target_dir}\\{label}\\{sub}" '
                    f'"{w.rsplit(chr(92),1)[-1]}" /COPY:DAT /R:1 /W:1 /NFL /NDL')
            out.append("")
        return "\n".join(out)

    # default: rsync
    out = ["#!/usr/bin/env bash",
           "# drive-xray backup — copies files that exist on only ONE drive to",
           "# your backup target, keeping per-drive folders. Review before running.",
           "# Source drives must be mounted at their original paths.",
           f"#   target: {target_dir}",
           "set -euo pipefail", ""]
    for label, rels in by_drive.items():
        src = roots.get(label)
        if not src:
            out.append(f"# (skipped {label} — source root unknown)")
            continue
        dest = f"{target_dir.rstrip('/')}/{label}"
        out += [f'echo ">> {label}: {len(rels)} files"',
                f'mkdir -p "{dest}"',
                f'rsync -a --info=progress2 --files-from=- "{src}/" "{dest}/" <<\'FILES\'']
        out += rels
        out += ["FILES", ""]
    return "\n".join(out)


def verify_integrity(db_path: Path, full: bool = False, progress=None) -> dict:
    """Re-read every file and compare its hash to the one stored at index time —
    detects silent corruption (bit-rot): a file whose size + mtime are UNCHANGED
    but whose content hash now differs. The regular refresh trusts (size, mtime)
    and never re-reads such files, so this is the only thing that catches rot
    before a good backup gets overwritten with a corrupt copy.

    The bias is deliberate: a false alarm costs you one look at a file, a
    missed corruption costs you the file. So a mtime that moved by a whole-hour
    multiple counts as unchanged, which means an edit landing exactly an hour
    after the index does get reported as rot. Findings therefore carry both
    dates, so the answer is visible rather than taken on faith.

    Differing content is only rot when NOTHING claims to have written the file.
    A size-preserving edit — a database, a disk image, a RAW whose metadata was
    rewritten in place — changes the hash too, and is reported as `edited`
    rather than raising the alarm. mtimes are compared with the same tolerance
    the indexer uses, because exFAT stores local time and the same untouched
    drive reads hours off on another machine; comparing exactly would file real
    rot under `edited` on exactly the drives most likely to have it.

    Requires the drive mounted. `full=True` uses the whole-file BLAKE2b (only for
    files that have a stored full_hash); otherwise the fast partial hash
    (head+middle+tail) is compared — a cheap screen that catches most rot.

    Returns:
        {root_mounted, total, ok, corrupted:[{rel_path,size}],
         edited:[{rel_path,size}], size_changed, missing, unreadable, mode}
    """
    conn = open_db(db_path)
    row = conn.execute("SELECT root_path FROM drive LIMIT 1").fetchone()
    root = resolve_root(conn, row[0]) if row and row[0] else None
    sid = latest_snapshot_id(conn)
    res = {"root_mounted": bool(root and root.is_dir()), "total": 0, "ok": 0,
           "corrupted": [], "edited": [], "size_changed": 0, "missing": 0,
           "unreadable": 0, "mode": "full" if full else "partial",
           "root": str(root or "")}
    if sid is None or not res["root_mounted"]:
        conn.close()
        return res
    rows = conn.execute(
        "SELECT rel_path, size, mtime, partial_hash, full_hash FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND is_symlink=0 AND error IS NULL"
        "   AND partial_hash IS NOT NULL", (sid,),
    ).fetchall()
    conn.close()
    res["total"] = len(rows)
    for i, (rel, size, mtime, phash, fhash) in enumerate(rows):
        p = root / rel
        try:
            st = p.stat()
        except OSError:
            res["missing"] += 1
            continue
        if st.st_size != (size or 0):
            res["size_changed"] += 1        # a real edit, not rot — skip
            continue
        if full and fhash is not None:
            new, stored = full_hash(p), fhash
        else:
            new, stored = partial_hash(p, size or 0), phash
        if new is None:
            res["unreadable"] += 1
        elif new != stored:
            # The content moved. Whether that is alarming depends entirely on
            # whether anything claims to have written the file.
            item = {"rel_path": rel, "size": size,
                    "db_mtime": mtime, "disk_mtime": st.st_mtime}
            if _mtimes_equivalent(st.st_mtime, mtime or 0.0):
                res["corrupted"].append(item)
            else:
                res["edited"].append(item)
        else:
            res["ok"] += 1
        if progress and i % 500 == 0:
            progress(i + 1, len(rows), len(res["corrupted"]))
    if progress:
        progress(len(rows), len(rows), len(res["corrupted"]))
    return res



def drive_composition(db_labels: list[tuple[Path, str]],
                      min_size: int = 0) -> dict:
    """What each drive is actually made of, by content category.

    Answers the question you have to answer before reorganising anything:
    how many GB of photos, of video, of games, of genomics do I have, where
    are they now, and how much would they need if I kept one copy of each.

    Categories come from the auto-tag rules, so a category added to
    auto_tags.yaml appears here without a code change. Anything whose
    extension matches no rule is counted under "outros" rather than dropped —
    a report that silently ignores half a drive is worse than no report.

    Two totals, and the difference between them is the point:

      total   — add up every drive. What you are storing today.
      unique  — count a file present on several drives ONCE. What you would
                need if each thing existed in exactly one place.

    `total - unique` is the space a reorganisation could reclaim, and it is
    also, uncomfortably, the redundancy you would be giving up. Which of the
    two it is depends on whether those copies were deliberate.

    Runs entirely off the indexes: no drive needs to be plugged in.
    """
    # extension -> category, built once from the active rules
    ext_to_kind: dict[str, str] = {}
    kind_order: list[str] = []
    for exts, tag in get_auto_tag_rules():
        if tag not in kind_order:
            kind_order.append(tag)
        for e in exts:
            ext_to_kind.setdefault(e, tag)
    OTHER = "outros"
    compounds = tuple(sorted((e for e in ext_to_kind if "." in e),
                             key=len, reverse=True))

    per_drive: list[dict] = []
    totals: dict[str, dict] = defaultdict(lambda: {"bytes": 0, "files": 0})
    # identity -> (kind, size); a file seen on several drives lands here once
    seen: dict[tuple, tuple[str, int]] = {}
    unhashed_bytes = 0
    errors: list[str] = []

    for db_path, label in db_labels:
        info = {"label": label, "bytes": 0, "files": 0,
                "by_kind": defaultdict(lambda: {"bytes": 0, "files": 0}),
                "error": None}
        try:
            conn = open_db_readonly(Path(db_path))
            conn.execute("SELECT 1 FROM entries_core LIMIT 1")
        except Exception:
            try:
                conn = open_db(Path(db_path))
            except Exception as exc:
                info["error"] = str(exc)[:200]
                errors.append(f"{label}: {info['error']}")
                per_drive.append(info)
                continue
        try:
            sid = latest_snapshot_id(conn)
            if sid is None:
                info["error"] = "no snapshot"
                errors.append(f"{label}: no snapshot — index it first")
                per_drive.append(info)
                continue
            rows = conn.execute(
                "SELECT rel_path, size, full_hash, partial_hash FROM entries"
                " WHERE snapshot_id=? AND is_dir=0 AND size >= ?",
                (sid, min_size),
            ).fetchall()
        finally:
            conn.close()

        for rel, size, fh, ph in rows:
            size = size or 0
            name = rel.replace("\\", "/").rsplit("/", 1)[-1]
            ext = _file_ext(name, compounds)
            kind = ext_to_kind.get(ext, OTHER)
            if kind == OTHER and not ext:
                # a Thunderbird mailbox, say: no extension, known by place
                k = extensionless_kind(rel)
                kind = next((t for t in kind_order
                             if k and t.casefold() == k.casefold()), OTHER)
            info["bytes"] += size
            info["files"] += 1
            info["by_kind"][kind]["bytes"] += size
            info["by_kind"][kind]["files"] += 1
            totals[kind]["bytes"] += size
            totals[kind]["files"] += 1

            # Identity for the unique count. A full hash is proof; a partial
            # hash plus the exact size is strong enough for a planning figure.
            # With neither, the file counts as its own — overstating `unique`
            # rather than pretending two files are the same, and the caller is
            # told how much of the total that covers.
            if fh:
                key = ("f", fh)
            elif ph:
                key = ("p", ph, size)
            else:
                key = ("u", label, rel)
                unhashed_bytes += size
            seen.setdefault(key, (kind, size))

        info["by_kind"] = dict(info["by_kind"])
        per_drive.append(info)

    unique: dict[str, dict] = defaultdict(lambda: {"bytes": 0, "files": 0})
    for kind, size in seen.values():
        unique[kind]["bytes"] += size
        unique[kind]["files"] += 1

    kinds = [k for k in kind_order if k in totals]
    if OTHER in totals:
        kinds.append(OTHER)

    return {
        "drives": per_drive,
        "kinds": kinds,
        "totals": {k: dict(totals[k]) for k in kinds},
        "unique": {k: dict(unique[k]) for k in kinds},
        "total_bytes": sum(v["bytes"] for v in totals.values()),
        "unique_bytes": sum(v["bytes"] for v in unique.values()),
        "unhashed_bytes": unhashed_bytes,
        "errors": errors,
    }


def print_composition(rep: dict) -> None:
    """Render drive_composition() as a table you can plan against."""
    kinds = rep["kinds"]
    drives = [d for d in rep["drives"] if not d["error"]]
    if not kinds or not drives:
        for e in rep["errors"]:
            print(f"  ! {e}", file=sys.stderr)
        print("  nothing to report")
        return

    wl = max(9, max(len(d["label"]) for d in drives))
    wk = max(8, max(len(k) for k in kinds))
    print(f"\n  {'drive':<{wl}}  " + "  ".join(f"{k:>{wk}}" for k in kinds)
          + f"  {'TOTAL':>{wk}}")
    print("  " + "-" * (wl + (wk + 2) * (len(kinds) + 1)))
    for d in sorted(drives, key=lambda x: -x["bytes"]):
        cells = []
        for k in kinds:
            b = d["by_kind"].get(k, {}).get("bytes", 0)
            cells.append(f"{human(b) if b else '·':>{wk}}")
        print(f"  {d['label']:<{wl}}  " + "  ".join(cells)
              + f"  {human(d['bytes']):>{wk}}")

    print("  " + "-" * (wl + (wk + 2) * (len(kinds) + 1)))
    print(f"  {'stored':<{wl}}  " + "  ".join(
        f"{human(rep['totals'][k]['bytes']):>{wk}}" for k in kinds)
        + f"  {human(rep['total_bytes']):>{wk}}")
    print(f"  {'one copy':<{wl}}  " + "  ".join(
        f"{human(rep['unique'][k]['bytes']):>{wk}}" for k in kinds)
        + f"  {human(rep['unique_bytes']):>{wk}}")

    saved = rep["total_bytes"] - rep["unique_bytes"]
    print(f"\n  'stored' is what you hold today; 'one copy' is what the same "
          f"content\n  would occupy with no file in two places — a difference "
          f"of {human(saved)}.")
    print("  That difference is either waste to reclaim or redundancy to "
          "keep.\n  Which one it is is a decision, not a measurement.")
    if rep["unhashed_bytes"]:
        print(f"\n  Note: {human(rep['unhashed_bytes'])} could not be matched "
              f"across drives\n  (no hash stored), so 'one copy' counts it "
              f"once per drive and is an OVER-estimate.\n  Re-index those "
              f"drives with --full for an exact figure.")
    for e in rep["errors"]:
        print(f"  ! {e}", file=sys.stderr)


def dedupe_readiness(db_labels: list[tuple[Path, str]],
                     min_size: int = 1024 * 1024) -> dict:
    """Explain why a cross-drive search would find nothing.

    cross_dedupe() drops a drive silently when its .db will not open or has no
    snapshot, and it compares partial hashes without checking they were made by
    the same algorithm. Each of those produces an empty result that looks
    identical to "you have no duplicates" -- so this reports what was actually
    readable, and what would stop a match even when everything reads fine.

    Nothing here is expensive: one COUNT per drive, no hashing, no file reads.
    """
    per_drive, versions = [], set()
    for db_path, label in db_labels:
        info = {"label": label, "db": str(db_path), "readable": False,
                "has_snapshot": False, "hash_version": None,
                "files": 0, "eligible": 0, "comparable": 0,
                "db_label": None, "root": None, "error": None}
        # Read-only first. This runs for EVERY registered drive each time the
        # cross-dedupe panel is opened, so using open_db() here meant merely
        # looking at the panel rewrote every db in the user's synced folder.
        # Fall back to open_db for a database still on an older schema, where
        # the tables this reads do not exist yet and migrating is the only way
        # to answer at all.
        try:
            conn = open_db_readonly(Path(db_path))
            conn.execute("SELECT 1 FROM entries_core LIMIT 1")
        except Exception:
            try:
                conn = open_db(Path(db_path))
            except Exception as exc:
                info["error"] = str(exc)[:200]
                per_drive.append(info)
                continue
        try:
            info["readable"] = True
            sid = latest_snapshot_id(conn)
            if sid is None:
                per_drive.append(info)
                continue
            info["has_snapshot"] = True
            try:
                info["hash_version"] = get_hash_version(conn)
                versions.add(info["hash_version"])
            except Exception:
                pass
            try:
                row = conn.execute(
                    "SELECT label, root_path FROM drive LIMIT 1").fetchone()
                if row:
                    info["db_label"], info["root"] = row[0], row[1]
            except Exception:
                pass
            info["files"] = conn.execute(
                "SELECT COUNT(*) FROM entries_core"
                " WHERE snapshot_id=? AND is_dir=0", (sid,)).fetchone()[0]
            # exactly the rows cross_dedupe will consider
            info["eligible"] = conn.execute(
                "SELECT COUNT(*) FROM entries_core WHERE snapshot_id=?"
                " AND is_dir=0 AND size>=? AND partial_hash IS NOT NULL",
                (sid, min_size)).fetchone()[0]
            # ...and how many survive its (inode, device) de-duplication.
            # That guard exists for APFS firmlinks, but a filesystem that
            # reports the same inode for every file -- 0 is the usual value on
            # some Windows and FAT/exFAT paths -- collapses the whole drive to
            # a single comparable file. The search then completes normally and
            # finds nothing, with a healthy-looking eligible count.
            info["comparable"] = conn.execute(
                "SELECT COUNT(*) FROM ("
                "  SELECT DISTINCT inode, device FROM entries_core"
                "   WHERE snapshot_id=? AND is_dir=0 AND size>=?"
                "     AND partial_hash IS NOT NULL"
                "     AND inode IS NOT NULL AND device IS NOT NULL"
                ") ", (sid, min_size)).fetchone()[0] + conn.execute(
                "SELECT COUNT(*) FROM entries_core"
                " WHERE snapshot_id=? AND is_dir=0 AND size>=?"
                "   AND partial_hash IS NOT NULL"
                "   AND (inode IS NULL OR device IS NULL)",
                (sid, min_size)).fetchone()[0]
        finally:
            conn.close()
        per_drive.append(info)

    usable = [d for d in per_drive if d["eligible"] > 0]
    reasons = []
    for d in per_drive:
        if d["error"]:
            reasons.append(f"{d['label']}: the .db could not be opened "
                           f"({d['error']})")
        elif not d["has_snapshot"]:
            reasons.append(f"{d['label']}: the index has no snapshot — "
                           f"it was never completed")
        elif d["eligible"] == 0:
            reasons.append(
                f"{d['label']}: no file at or above the size threshold carries "
                f"a hash ({d['files']:,} files indexed)")
    if len(usable) < 2:
        reasons.append(
            f"only {len(usable)} drive(s) contributed anything — a cross-drive "
            f"comparison needs at least 2")
    if len(versions) > 1:
        # THE silent one: hashes made by different algorithms never match, so
        # the search completes normally and finds nothing. Name the drives --
        # "versions differ" without saying which is not actionable.
        newest = max(versions)
        behind = sorted(d["label"] for d in per_drive
                        if d["hash_version"] not in (None, newest))
        reasons.append(
            f"partial-hash versions differ, so those hashes can never match. "
            f"Re-index with the current version (v{newest}): "
            + ", ".join(f"{lbl} (v{d})" for lbl, d in
                        sorted((d["label"], d["hash_version"])
                               for d in per_drive
                               if d["hash_version"] not in (None, newest)))
            or ", ".join(behind))
    # Two indexes of the SAME physical drive are correctly collapsed into one:
    # the same file seen twice is not wasted space, and deleting one copy frees
    # nothing. But collapsing them silently looks exactly like a broken search,
    # so say it.
    by_identity: dict[tuple, list[str]] = {}
    for d in per_drive:
        if not d["has_snapshot"]:
            continue
        key = (d["db_label"], d["files"])
        if key[0] is None:
            continue
        by_identity.setdefault(key, []).append(d["label"])
    for (dbl, nfiles), labels in by_identity.items():
        if len(labels) > 1:
            reasons.append(
                f"{' and '.join(labels)} are two indexes of the same drive "
                f"(both say '{dbl}', both {nfiles:,} files), so they count as "
                f"one — the same file seen twice is not a duplicate. Remove "
                f"the stale index to compare the rest.")

    # A drive whose files nearly all share one inode contributes almost
    # nothing, however healthy its counts look.
    for d in per_drive:
        if d["eligible"] > 10 and d["comparable"] <= max(2, d["eligible"] // 50):
            reasons.append(
                f"{d['label']}: only {d['comparable']:,} of {d['eligible']:,} "
                f"files are actually comparable — this filesystem reports the "
                f"same inode for many files, so they collapse into one. "
                f"Re-index it from a machine that reports real inodes.")
    return {"drives": per_drive, "usable": len(usable),
            "hash_versions": sorted(versions), "reasons": reasons,
            "can_compare": len(usable) >= 2 and len(versions) <= 1}

def read_drive_index_opts(db_labels: list[tuple[Path, str]]) -> dict[str, dict]:
    """Return {label: {"one_fs": bool, "skip_cloud": bool}} from each db's
    drive table. Drives that can't be read are omitted."""
    result: dict[str, dict] = {}
    for db_path, label in db_labels:
        try:
            conn = open_db(db_path)
            row = conn.execute(
                "SELECT opt_one_fs, opt_skip_cloud FROM drive LIMIT 1"
            ).fetchone()
            conn.close()
            if row:
                result[label] = {
                    "one_fs": bool(row[0]),
                    "skip_cloud": bool(row[1]),
                }
        except Exception:
            pass
    return result




def doctor_db(db_path: Path) -> dict:
    """Validate a drive-xray DB without mutating it.

    This deliberately opens the DB read-only and avoids `open_db()`, because
    migrations and CREATE INDEX IF NOT EXISTS would hide exactly the problems
    doctor is meant to report.
    """
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    if not db_path.exists():
        add("file", False, "database file is missing")
        return {"ok": False, "checks": checks}

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except Exception as exc:
        add("open", False, f"cannot open database: {exc}")
        return {"ok": False, "checks": checks}

    try:
        # since v7 `entries` is a VIEW over `entries_core`, so views must be
        # included here or every healthy v7 db reports "missing entries table"
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        has_paths = "paths" in tables
        has_entries = "entries" in tables
        has_snapshots = "snapshots" in tables
        if has_paths and has_entries:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
            is_v7 = "entries_core" in tables
            add("schema", "path_id" in cols,
                ("v7 de-duplicated paths" if is_v7 else "v5/v6 path interning")
                if "path_id" in cols else "entries.path_id missing")
        else:
            add("schema", False, "missing paths or entries table")

        try:
            row = conn.execute("SELECT label, root_path, hash_version FROM drive LIMIT 1").fetchone()
        except Exception:
            row = None
        if row:
            label, root, hv = row
            add("drive", True, f"label={label!r} root={root!r}")
            add("hash_version", hv == HASH_VERSION,
                f"v{hv} in DB; expected v{HASH_VERSION}")
        else:
            add("drive", False, "no row in drive table")

        snap_count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] if has_snapshots else 0
        add("snapshots", snap_count > 0, f"{snap_count} snapshot(s)")

        expected = {
            "idx_snap_parent", "idx_snap_size_partial", "idx_full",
            "idx_snap_inode", "idx_snap_path_id",
        }
        found = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        missing = sorted(expected - found)
        add("indexes", not missing,
            f"{len(found)} indexes present" if not missing else "missing: " + ", ".join(missing))

        if has_paths and has_entries:
            orphans = conn.execute(
                "SELECT COUNT(*) FROM entries WHERE path_id IS NOT NULL "
                "AND path_id NOT IN (SELECT id FROM paths)"
            ).fetchone()[0]
            add("orphan_entries", orphans == 0,
                "none" if orphans == 0 else f"{orphans} entries with missing path_id")

        if snap_count > 0 and has_entries:
            for sid, meta_files, meta_dirs in conn.execute(
                    "SELECT id, COALESCE(total_files,-1), COALESCE(total_dirs,-1) "
                    "FROM snapshots ORDER BY id"):
                actual_files = conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE snapshot_id=? AND is_dir=0 "
                    "AND COALESCE(is_symlink,0)=0", (sid,)
                ).fetchone()[0]
                actual_dirs = conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE snapshot_id=? AND is_dir=1", (sid,)
                ).fetchone()[0]
                symlinks = conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE snapshot_id=? AND is_symlink=1", (sid,)
                ).fetchone()[0]
                entries_total = actual_files + actual_dirs + symlinks
                detail = (f"snapshot #{sid}: {actual_files} files / {actual_dirs} dirs / "
                          f"{symlinks} symlinks (metadata: {meta_files}/{meta_dirs})")
                if entries_total == 0 and (meta_files > 0 or meta_dirs > 0):
                    add("entry_counts", False, "empty latest entries but snapshot metadata is non-zero — re-index required")
                    continue
                dirs_ok = meta_dirs < 0 or abs(actual_dirs - meta_dirs) <= 1
                files_ok = meta_files < 0 or meta_files == 0 or abs(actual_files - meta_files) / max(meta_files, 1) <= 0.05
                add("entry_counts", files_ok and dirs_ok, detail if files_ok and dirs_ok else "mismatch — " + detail)

                hashed = conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE snapshot_id=? AND is_dir=0 "
                    "AND partial_hash IS NOT NULL", (sid,)
                ).fetchone()[0]
                pct = 100 if actual_files == 0 else int(hashed * 100 / actual_files)
                add("hash_coverage", pct >= 95,
                    f"snapshot #{sid}: {hashed}/{actual_files} files have partial_hash ({pct}%)")

        wal = Path(str(db_path) + "-wal")
        if wal.exists():
            sz = wal.stat().st_size
            add("wal", sz < 10_000_000,
                f"WAL present ({sz / 1_000_000:.1f} MB)" if sz >= 10_000_000 else f"WAL present but small ({sz} bytes)")
        else:
            add("wal", True, "no WAL file (clean)")
    finally:
        conn.close()

    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def print_doctor(result: dict, db_path: Path) -> None:
    checks = result.get("checks", [])
    width = max([len(c["name"]) for c in checks] or [10])
    print(f"\ndx doctor  {db_path}")
    print("─" * 60)
    for c in checks:
        mark = "✓" if c["ok"] else "✗"
        print(f"  {mark}  {c['name']:<{width}}  {c['detail']}")
    print("─" * 60)
    if result.get("ok"):
        print("  all checks passed\n")
    else:
        n = sum(1 for c in checks if not c["ok"])
        print(f"  {n} check(s) failed\n")

# ---------- cli ----------

def _force_utf8_output() -> None:
    """Make stdout/stderr able to carry the box-drawing and arrow characters
    this CLI prints.

    On Windows the console encoding defaults to the ANSI code page (cp1252),
    which has no '↳', '→', '−', '─' or '⚠'. Printing one raises
    UnicodeEncodeError and kills the command outright — `dedupe` died on its
    first hardlink note, and `diff`/`doctor` on their summary rules. Switch the
    streams to UTF-8, and fall back to replacing anything still unencodable so
    output can never be the thing that fails a run.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass   # not a reconfigurable TextIO (redirected/captured) — fine




# ── verification ────────────────────────────────────────────────────────────
# Everything else here trusts what indexing recorded. This is the one pass that
# goes back and asks whether the disk still agrees -- because a file can rot in
# place: same size, same mtime, different bytes. `refresh` cannot see that (it
# reuses hashes for anything unchanged by size+mtime, which is the whole point
# of it being fast), so without this the .db would keep a stale hash for ever
# and `compare` would happily match two drives on it.

def stale_drives(days: int = 180, now: float | None = None) -> list[dict]:
    """Registered drives not indexed for `days`, oldest neglect first.

    Drives that sit in a drawer are the ones that quietly die, and an index
    nobody has refreshed describes a disk as it was, not as it is.
    """
    now = time.time() if now is None else now
    out = []
    for e in registry_list():
        raw = (e.get("last_indexed") or "").strip()
        if not raw:
            continue
        try:
            when = datetime.datetime.fromisoformat(raw).timestamp()
        except ValueError:
            continue
        age = (now - when) / 86400.0
        if age >= days:
            out.append({**e, "days": int(age), "last_indexed_ts": when})
    out.sort(key=lambda d: -d["days"])
    return out


# ── search ──────────────────────────────────────────────────────────────────
# Answering "where is that thing?" from the x-rays alone: the drive can be in a
# drawer and the index still knows the path, the size and the date. Everything
# here reads only what indexing already recorded -- no file is opened.

class QueryError(ValueError):
    """A query the user can fix, phrased so the message says how."""


_SIZE_UNITS = {"": 1, "B": 1, "K": 1024, "KB": 1024, "M": 1024**2,
               "MB": 1024**2, "G": 1024**3, "GB": 1024**3, "T": 1024**4,
               "TB": 1024**4, "P": 1024**5, "PB": 1024**5}
_SIZE_RE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*([KMGTP]?B?)$", re.I)
_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$")
# a bare >20GB / <100MB, and the field:op:value forms
_BARE_CMP_RE = re.compile(r"^(>=|<=|>|<)(.+)$")
_FIELD_CMP_RE = re.compile(r"^(\w+)\s*(>=|<=|>|<|=|:)\s*(.*)$", re.S)


def known_kinds() -> list[str]:
    """Every category name the auto-tag rules define, including any the user
    added to auto_tags.yaml."""
    seen, out = set(), []
    for _exts, tag in get_auto_tag_rules():
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def _kind_extensions(name: str) -> set[str] | None:
    """Extensions belonging to a category, or None when it is not a category.
    Matched case- and accent-insensitively so `kind:genomica` finds
    `genómica` -- nobody should have to type the accent to search."""
    want = _fold(name)
    hit: set[str] = set()
    for exts, tag in get_auto_tag_rules():
        if _fold(tag) == want:
            hit |= set(exts)
    return hit or None


def _fold(text: str) -> str:
    """Lowercase and strip accents, for matching names a person typed."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower())
                   if unicodedata.category(c) != "Mn")


def parse_size(text: str) -> int:
    """'20GB' -> bytes. Binary units (1 GB = 1024 MB), matching how the rest of
    the app reports sizes."""
    m = _SIZE_RE.match(text.strip())
    if not m:
        raise QueryError(f"not a size: {text!r} (try 20GB, 500MB, 1.5TB)")
    return int(float(m.group(1).replace(",", ".")) * _SIZE_UNITS[m.group(2).upper()])


def parse_date_range(text: str) -> tuple[float, float]:
    """'2024' -> (start, end) as unix timestamps, where end is the first
    instant AFTER the period. Accepts 2024, 2024-06, 2024-06-15."""
    m = _DATE_RE.match(text.strip())
    if not m:
        raise QueryError(f"not a date: {text!r} (try 2024, 2024-06, 2024-06-15)")
    year, month, day = int(m.group(1)), m.group(2), m.group(3)
    try:
        if day:
            start = datetime.datetime(year, int(month), int(day))
            end = start + datetime.timedelta(days=1)
        elif month:
            start = datetime.datetime(year, int(month), 1)
            end = (datetime.datetime(year + (int(month) == 12),
                                     int(month) % 12 + 1, 1))
        else:
            start = datetime.datetime(year, 1, 1)
            end = datetime.datetime(year + 1, 1, 1)
    except ValueError as exc:
        raise QueryError(f"not a real date: {text!r} ({exc})") from exc
    return start.timestamp(), end.timestamp()


_OPS = (">=", "<=", ">", "<")
# a term that is nothing but an operator: "> 1GB" typed with a space
_LONE_OP_RE = re.compile(r"^(>=|<=|>|<)$")
# the fields parse_query understands; `kind: email` is only rejoined for these,
# so a name search that happens to end in a colon is left alone
_QUERY_FIELDS = {"size", "bytes", "modified", "mtime", "date", "changed",
                 "type", "drive", "path", "name", "kind", "tipo"}
# "*.mkv>1GB" — a value glued to an operator. The prefix must NOT be a bare
# word, or this would tear "modified>=2024" and "size>1GB" apart.
_GLUED_RE = re.compile(r"^(.+?)(>=|<=|>|<)(.+)$")


def _normalise_terms(tokens: list[tuple[str, bool]]) -> list[str]:
    """Repair the spellings of a comparison that people actually type.

    The splitter cuts on whitespace, so `*.mkv > 1GB` arrived as three terms
    and the last two fell through to the name filter: the search then looked
    for files whose name contains `>` AND contains `1gb`, found none, and
    reported no results. A query that silently means something else is worse
    than one that fails — it looks like an answer.

    Four spellings, all of them reasonable, and only one used to work (the
    same goes for a field and its value: `kind: email`, `kind :email`):

        *.mkv >1GB      ok before
        *.mkv > 1GB     became a name search for ">" and "1gb"
        *.mkv>1GB       became a name search for "*.mkv>1gb"
        size> 1GB       became a name search for "1gb"

    Quoted terms are left exactly as typed, so `"report > draft"` still
    searches for that name.
    """
    out: list[str] = []
    out_quoted: list[bool] = []

    def emit(text: str, quoted: bool = False) -> None:
        out.append(text)
        out_quoted.append(quoted)

    i = 0
    while i < len(tokens):
        text, quoted = tokens[i]
        if quoted:
            # A quoted phrase is a literal name, never a comparison. Without
            # this, `"report > final"` was read as a field named `report`.
            emit(f"name:{text}", True)
            i += 1
            continue

        # "> 1GB" / ">= 2024" — an operator with its value one token away.
        # Also reattach a field name left stranded in front of it, or
        # `modified >= 2024` becomes the name `modified` plus a SIZE of 2024.
        if _LONE_OP_RE.match(text) or any(
                text.endswith(op) and len(text) > len(op) for op in _OPS):
            if i + 1 >= len(tokens):
                raise QueryError(
                    f"{text!r} has nothing to compare against — try "
                    f"something like '>1GB' or 'modified>=2024'")
            joined = text + tokens[i + 1][0]
            if (_LONE_OP_RE.match(text) and out and not out_quoted[-1]
                    and re.fullmatch(r"\w+", out[-1])):
                joined = out.pop() + joined
                out_quoted.pop()
            emit(joined)
            i += 2
            continue

        # "kind: email" / "kind : email" / "kind :email" — a field and its
        # value pulled apart by a space. `kind: email` arrived as `kind:` and
        # `email`, and was rejected as `unknown kind ''`.
        field_colon = re.fullmatch(r"(\w+):", text)
        if field_colon and field_colon.group(1).lower() in _QUERY_FIELDS:
            if i + 1 >= len(tokens):
                raise QueryError(f"{text!r} needs a value after the colon")
            emit(text + tokens[i + 1][0])
            i += 2
            continue
        if (text.startswith(":") and out and not out_quoted[-1]
                and out[-1].lower() in _QUERY_FIELDS):
            field = out.pop()
            out_quoted.pop()
            if text == ":":
                if i + 1 >= len(tokens):
                    raise QueryError(f"{field + ':'!r} needs a value after the colon")
                emit(field + ":" + tokens[i + 1][0])
                i += 2
            else:
                emit(field + text)
                i += 1
            continue

        # "*.mkv>1GB" — split, unless the prefix is a field name
        m = _GLUED_RE.match(text)
        if m and not re.fullmatch(r"\w+", m.group(1)):
            emit(m.group(1))
            emit(m.group(2) + m.group(3))
            i += 1
            continue

        emit(text)
        i += 1
    return _group_alternatives(
        *_drop_connectives(*_glue_size_units(out, out_quoted)))


# ">5 MB" — the unit typed one space away from its number
_UNIT_RE = re.compile(r"^(?:[KMGTP]B?|B)$", re.I)
_SIZE_NO_UNIT_RE = re.compile(
    r"^(?:(?:size|bytes)\s*(?:>=|<=|>|<|=|:)|>=|<=|>|<)\s*\d+(?:[.,]\d+)?$",
    re.I)
# the word people type between terms because the help says "combine with AND"
_CONNECTIVES = {"E", "e", "AND", "&", "&&", "+"}


def _glue_size_units(terms: list[str], quoted: list[bool]
                     ) -> tuple[list[str], list[bool]]:
    """`>5 MB` arrived as `>5` and `MB`: a size of 5 BYTES plus a name search
    for "mb". It returned every file with "mb" in its name (number, assembly,
    Leg4Mb...) at any size, and looked like an answer. A unit standing alone
    right after a unitless size comparison belongs to that number."""
    out: list[str] = []
    out_q: list[bool] = []
    for text, q in zip(terms, quoted):
        if (not q and out and not out_q[-1] and _UNIT_RE.match(text)
                and _SIZE_NO_UNIT_RE.match(out[-1])):
            out[-1] += text
            continue
        out.append(text)
        out_q.append(q)
    return out, out_q


def _drop_connectives(terms: list[str], quoted: list[bool]
                      ) -> tuple[list[str], list[bool]]:
    """Terms already combine with AND, so an `E` / `AND` / `&` typed BETWEEN
    two terms is the user spelling that out, not a name to look for: `>5MB E
    *.txt` used to demand the letter "e" in the file name as well. Only a
    connective with a term on each side is dropped; quote it to search for it.
    Lowercase `and` is left alone -- it is a real word in file names."""
    last = len(terms) - 1
    kept = [(text, q) for i, (text, q) in enumerate(zip(terms, quoted))
            if q or not (0 < i < last and text in _CONNECTIVES)]
    return [t for t, _q in kept], [q for _t, q in kept]


# "FTM OU 15 OU 38" / "FTM OR 15" / "FTM|15|38" — any of these names
_OR_WORDS = {"OU", "OR", "|", "||"}


def _group_alternatives(terms: list[str], quoted: list[bool]) -> list:
    """Everything combined with AND, so "an Excel with FTM or 15 or 38 in the
    name" took three searches. `FTM OU 15 OU 38` (or `OR`, or `FTM|15|38`) is
    now ONE term that any of the names satisfies, and it still combines with
    AND with the rest: `*.xls* FTM OU 15` is (*.xls*) AND (FTM OR 15).

    An alternation comes back as a tuple of its names; parse_query refuses
    one that mixes in a size, a date or a field, rather than guess what
    `>5GB OU type:folder` was meant to bind to. Quote the word to search for
    it: `"ou"`."""
    # a|b|c typed without spaces: same thing as a | b | c
    flat: list[tuple[str, bool]] = []
    for text, q in zip(terms, quoted):
        parts = text.split("|")
        if (not q and len(parts) > 1 and all(parts)
                and not _BARE_CMP_RE.match(text)
                and not _FIELD_CMP_RE.match(text)):
            for n, part in enumerate(parts):
                if n:
                    flat.append(("|", False))
                flat.append((part, False))
        else:
            flat.append((text, q))

    out: list = []
    i = 0
    while i < len(flat):
        text, q = flat[i]
        is_or = (not q and text.upper() in _OR_WORDS
                 and out and i + 1 < len(flat))
        if is_or:
            prev = out.pop()
            group = prev if isinstance(prev, tuple) else (prev,)
            out.append(group + (flat[i + 1][0],))
            i += 2
            continue
        out.append(text)
        i += 1
    return out


def _split_terms(query: str) -> list[str]:
    """Split on whitespace, keeping "quoted phrases" together."""
    out: list[tuple[str, bool]] = []
    buf, quote, was_quoted = [], "", False
    for ch in query:
        if quote:
            if ch == quote:
                quote = ""
            else:
                buf.append(ch)
        elif ch in "\"'":
            quote = ch
            # Only a term that OPENS with a quote is a literal phrase.
            # `path:"ricardo/hd movies"` quotes the value of a field, and
            # treating that as a literal name broke the path filter entirely.
            if not buf:
                was_quoted = True
        elif ch.isspace():
            if buf:
                out.append(("".join(buf), was_quoted))
                buf, was_quoted = [], False
        else:
            buf.append(ch)
    if buf:
        out.append(("".join(buf), was_quoted))
    return _normalise_terms(out)


def parse_query(query: str) -> dict:
    """Turn a search string into filters.

        STP*                    name starts with STP  (glob)
        relatorio               name contains 'relatorio'
        *.mkv >20GB             glob + size
        type:folder             only folders  (also type:file)
        drive:8Tb               only that drive
        path:Ricardo/Movies     path contains this text
        modified<2024           changed before 2024 began
        modified>=2024-06       changed on or after June 2024

    Terms combine with AND. Comparisons on a period: `<2024` is before it
    started, `>2024` is after it ended, `>=2024` from its start, `<=2024`
    until its end.
    """
    f: dict = {"names": [], "any_names": [], "paths": [], "drives": [],
               "is_dir": None,
               "size_min": None, "size_max": None,
               "mtime_min": None, "mtime_max": None, "kinds": [], "exts": set()}
    if not query or not query.strip():
        raise QueryError("empty query")

    for term in _split_terms(query):
        if isinstance(term, tuple):             # FTM OU 15 OU 38
            group = []
            for alt in term:
                fm = _FIELD_CMP_RE.match(alt)
                if fm and fm.group(1).lower() == "name" and fm.group(2) == ":":
                    alt = fm.group(3)           # a quoted phrase
                elif fm or _BARE_CMP_RE.match(alt):
                    raise QueryError(
                        f"OR/OU only works between names, not {alt!r} — "
                        f"try something like '*.xlsx FTM OU 15'")
                if alt:
                    group.append(alt.lower())
            if group:
                f["any_names"].append(group)
            continue
        m = _BARE_CMP_RE.match(term)
        if m:                                   # bare >20GB / <100MB
            _apply_size(f, m.group(1), m.group(2))
            continue
        m = _FIELD_CMP_RE.match(term)
        if m:
            field, op, value = m.group(1).lower(), m.group(2), m.group(3)
            if field in ("size", "bytes"):
                _apply_size(f, ":" if op == ":" else op, value)
            elif field in ("modified", "mtime", "date", "changed"):
                _apply_date(f, op, value)
            elif field == "type":
                v = value.lower()
                if v in ("folder", "dir", "directory", "pasta"):
                    f["is_dir"] = 1
                elif v in ("file", "ficheiro"):
                    f["is_dir"] = 0
                else:
                    raise QueryError(f"type must be file or folder, not {value!r}")
            elif field == "drive":
                f["drives"].append(value.lower())
            elif field == "path":
                f["paths"].append(value.lower())
            elif field == "name":
                f["names"].append(value.lower())
            elif field in ("kind", "tipo"):
                # Reuses the auto-tag taxonomy rather than inventing a second
                # one, so a category the user added to auto_tags.yaml is
                # searchable here the moment they add it.
                exts = _kind_extensions(value)
                if exts is None:
                    raise QueryError(
                        f"unknown kind {value!r} — known kinds: "
                        + ", ".join(known_kinds()))
                f["kinds"].append(value.lower())
                f["exts"] |= exts
            else:
                raise QueryError(
                    f"unknown field {field!r} — try name, path, type, drive,"
                    f" size or modified")
            continue
        f["names"].append(term.lower())         # bare word: match the name

    if not any((f["names"], f["any_names"], f["paths"], f["drives"],
                f["is_dir"] is not None,
                f["size_min"], f["size_max"], f["mtime_min"], f["mtime_max"],
                f["kinds"])):
        raise QueryError("nothing to search for")
    return f


def describe_filters(f: dict) -> str:
    """One line saying how a query was read, in notation rather than prose so
    it needs no translation: `name *.txt · size ≥ 5.0 MB`."""
    day = lambda ts: time.strftime("%Y-%m-%d", time.localtime(ts))
    parts = [f"name `{n}`" for n in f["names"]]
    parts += ["name " + " OR ".join(f"`{n}`" for n in g)
              for g in f.get("any_names", [])]
    parts += [f"path `{p}`" for p in f["paths"]]
    parts += [f"drive `{d}`" for d in f["drives"]]
    parts += [f"kind `{k}`" for k in f["kinds"]]
    if f["is_dir"] is not None:
        parts.append("type `folder`" if f["is_dir"] else "type `file`")
    if f["size_min"] is not None and f["size_min"] == f["size_max"]:
        parts.append(f"size = {human(f['size_min'])}")
    else:
        if f["size_min"] is not None:
            parts.append(f"size ≥ {human(f['size_min'])}")
        if f["size_max"] is not None:
            parts.append(f"size ≤ {human(f['size_max'])}")
    if f["mtime_min"] is not None:
        parts.append(f"modified ≥ {day(f['mtime_min'])}")
    if f["mtime_max"] is not None:
        parts.append(f"modified ≤ {day(f['mtime_max'])}")
    return " · ".join(parts)


def _apply_size(f: dict, op: str, value: str) -> None:
    n = parse_size(value)
    if op == ">":
        f["size_min"] = max(n + 1, f["size_min"] or 0)
    elif op == ">=":
        f["size_min"] = max(n, f["size_min"] or 0)
    elif op == "<":
        f["size_max"] = n - 1 if f["size_max"] is None else min(f["size_max"], n - 1)
    elif op == "<=":
        f["size_max"] = n if f["size_max"] is None else min(f["size_max"], n)
    else:                                        # size:20GB — exactly that
        f["size_min"] = f["size_max"] = n


def _apply_date(f: dict, op: str, value: str) -> None:
    start, end = parse_date_range(value)
    if op == "<":                                # before the period began
        f["mtime_max"] = start if f["mtime_max"] is None else min(f["mtime_max"], start)
    elif op == "<=":                             # until the period ended
        f["mtime_max"] = end if f["mtime_max"] is None else min(f["mtime_max"], end)
    elif op == ">":                              # after the period ended
        f["mtime_min"] = max(end, f["mtime_min"] or 0)
    elif op == ">=":                             # from the period's start
        f["mtime_min"] = max(start, f["mtime_min"] or 0)
    else:                                        # modified:2024 — during it
        f["mtime_min"] = max(start, f["mtime_min"] or 0)
        f["mtime_max"] = end if f["mtime_max"] is None else min(f["mtime_max"], end)


def _name_matches(segment: str, patterns: list[str]) -> bool:
    """A pattern with * or ? is a glob; anything else is a substring. Both are
    case-insensitive, which matters for accented names."""
    low = (segment or "").lower()
    for pat in patterns:
        if "*" in pat or "?" in pat or "[" in pat:
            if not fnmatch.fnmatch(low, pat):
                return False
        elif pat not in low:
            return False
    return True


def _selected_path_kinds(f: dict) -> set[str]:
    """The EXTENSIONLESS_KINDS categories this query asked for by kind:."""
    asked = {_fold(k) for k in f.get("kinds", [])}
    return {kind for kind, _rx, _l in EXTENSIONLESS_KINDS if _fold(kind) in asked}


def _sql_prefilter(f: dict) -> tuple[str, list]:
    """The part of the query SQLite can do cheaply. Name globs are refined in
    Python afterwards -- LIKE cannot express them, and its case rules do not
    cover accented characters."""
    where, params = ["c.snapshot_id = ?"], []
    if f["is_dir"] is not None:
        where.append("c.is_dir = ?"); params.append(f["is_dir"])
    if f["size_min"] is not None:
        where.append("c.size >= ?"); params.append(f["size_min"])
    if f["size_max"] is not None:
        where.append("c.size <= ?"); params.append(f["size_max"])
    if f["mtime_min"] is not None:
        where.append("c.mtime >= ?"); params.append(f["mtime_min"])
    if f["mtime_max"] is not None:
        where.append("c.mtime <= ?"); params.append(f["mtime_max"])
    for sub in f["paths"]:
        where.append("LOWER(p.full_path) LIKE ?"); params.append(f"%{sub}%")
    # A leading literal in a glob is a free prefix filter for SQLite.
    if f["exts"]:
        # one LIKE per extension is still far cheaper than reading every row
        ors = [" OR ".join("LOWER(p.segment) LIKE ?" for _ in f["exts"])]
        params.extend(f"%.{e}" for e in sorted(f["exts"]))
        # extensionless mailboxes etc.: files with no dot in the name under
        # one of the folders EXTENSIONLESS_KINDS knows; refined in Python
        likes = [lk for kind, _rx, pats in EXTENSIONLESS_KINDS
                 if kind in _selected_path_kinds(f) for lk in pats]
        if likes:
            ors.append("(c.is_dir = 0 AND p.segment NOT LIKE '%.%' AND ("
                       + " OR ".join("LOWER(p.full_path) LIKE ?" for _ in likes)
                       + "))")
            params.extend(likes)
        where.append("(" + " OR ".join(ors) + ")")
    for pat in f["names"]:
        head = re.split(r"[*?\[]", pat, 1)[0]
        if head:
            where.append("LOWER(p.segment) LIKE ?")
            params.append(f"{head}%" if pat.startswith(head) and
                          ("*" in pat or "?" in pat or "[" in pat) else f"%{head}%")
    # FTM OU 15 OU 38: one OR of LIKEs, but only when EVERY alternative has a
    # plain-ASCII literal to anchor on -- one that does not would have to
    # match rows the others rule out, so the whole group is left to Python.
    for group in f.get("any_names", []):
        likes = []
        for pat in group:
            head = re.split(r"[*?\[]", pat, 1)[0]
            if not head or not head.isascii():
                likes = []
                break
            likes.append(f"{head}%" if ("*" in pat or "?" in pat or "[" in pat)
                         else f"%{head}%")
        if likes:
            where.append("(" + " OR ".join(
                "LOWER(p.segment) LIKE ?" for _ in likes) + ")")
            params.extend(likes)
    return " AND ".join(where), params


def search_drives(db_labels, query: str, limit: int = 500,
                  check_mounted: bool = True) -> dict:
    """Run a query across indexed drives.

    db_labels: [(db_path, label)] -- the same shape cross_dedupe takes.
    Returns {"query", "filters", "hits", "total", "truncated", "drives",
    "errors"}, where each hit carries the drive, the path inside it, size,
    mtime, and -- when the volume is plugged in right now -- the absolute
    path you can actually open.
    """
    f = parse_query(query)
    wanted = set(f["drives"])
    hits: list[dict] = []
    total = 0
    drives_read: list[str] = []
    errors: list[str] = []

    for db_path, label in db_labels:
        if wanted and label.lower() not in wanted:
            continue
        try:
            conn = open_db(Path(db_path))
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            continue
        try:
            sid = latest_snapshot_id(conn)
            if sid is None:
                continue
            drives_read.append(label)
            where, params = _sql_prefilter(f)
            rows = conn.execute(
                "SELECT p.full_path, p.segment, c.is_dir, c.size, c.mtime"
                " FROM entries_core c JOIN paths p ON p.id = c.path_id"
                f" WHERE {where}", [sid, *params])

            mount = None
            if check_mounted:
                try:
                    row = conn.execute(
                        "SELECT root_path FROM drive LIMIT 1").fetchone()
                    if row:
                        cand = resolve_root(conn, row[0])
                        mount = str(cand) if Path(cand).is_dir() else None
                except Exception:
                    mount = None

            for full_path, segment, is_dir, size, mtime in rows:
                if f["names"] and not _name_matches(segment, f["names"]):
                    continue
                if any(not any(_name_matches(segment, [alt]) for alt in g)
                       for g in f["any_names"]):
                    continue
                if f["exts"] and _file_ext(segment or "") not in f["exts"] and not (
                        not is_dir
                        and extensionless_kind(full_path) in _selected_path_kinds(f)):
                    continue
                total += 1
                if len(hits) >= limit:
                    continue
                hit = {"drive": label, "path": full_path, "is_dir": bool(is_dir),
                       "size": size or 0, "mtime": mtime,
                       "mounted": mount is not None}
                if mount:
                    hit["abs_path"] = str(Path(mount) / str(full_path or ""))
                hits.append(hit)
        finally:
            conn.close()

    hits.sort(key=lambda h: (-(h["size"] or 0), h["drive"], h["path"]))
    return {"query": query, "filters": f, "hits": hits, "total": total,
            "truncated": total > len(hits), "drives": drives_read,
            "errors": errors}


def main():
    _force_utf8_output()
    p = argparse.ArgumentParser(prog="drive-xray")
    p.add_argument(
        "--version", action="version",
        version=f"drive-xray {DX_VERSION} "
                f"(schema v{SCHEMA_VERSION} · hash v{HASH_VERSION})",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("index", help="x-ray a drive into a sqlite db")
    pi.add_argument("root", type=Path)
    pi.add_argument("--db", type=Path, help="output .db path (default: ~/tools/drive-xray/<label>.db)")
    pi.add_argument("--label", help="human label for this drive")
    pi.add_argument("--full", action="store_true", help="also compute full BLAKE2b of every file (slow)")
    pi.add_argument("-x", "--one-filesystem", action="store_true",
                    help="don't cross mount points (skips /Volumes/* and APFS firmlinks)")
    pi.add_argument("--skip-cloud", action="store_true",
                    help="skip cloud-sync folders (iCloud, OneDrive, Google Drive, Dropbox, Box, MEGA, ...)")

    pd = sub.add_parser("dedupe", help="find duplicates within an indexed drive")
    pd.add_argument("db", type=Path)
    pd.add_argument("--min-size", type=int, default=1024, help="ignore files smaller than this (bytes)")
    pd.add_argument("--workers", type=int, default=None, metavar="N",
                    help="I/O threads for full hashing (default: min(4, cpu_count))")
    grp = pd.add_mutually_exclusive_group()
    grp.add_argument("--files-only", dest="mode", action="store_const", const="files-only")
    grp.add_argument("--dirs-only", dest="mode", action="store_const", const="dirs-only")
    pd.set_defaults(mode="both")

    pc = sub.add_parser("compare", help="compare two indexed drives")
    pc.add_argument("db_a", type=Path)
    pc.add_argument("db_b", type=Path)
    pc.add_argument("--min-size", type=int, default=1024)

    pr = sub.add_parser("refresh",
                        help="re-index, overwriting the latest snapshot in"
                             " place (reuses hashes of unchanged files)")
    pr.add_argument("db", type=Path)
    pr.add_argument("--full", action="store_true",
                    help="also compute full BLAKE2b for newly hashed files")

    ps = sub.add_parser("snapshot",
                        help="create a new snapshot, preserving previous ones")
    ps_sub = ps.add_subparsers(dest="snap_cmd")
    ps_take = ps_sub.add_parser("take",
                                 help="take a new snapshot (default action)")
    ps_take.add_argument("db", type=Path)
    ps_take.add_argument("--full", action="store_true")
    ps_take.add_argument("--no-prune", action="store_true",
                         help="skip auto-prune after the snapshot")
    ps_take.add_argument("--keep-last", type=int, default=10)
    ps_take.add_argument("--keep-monthly", type=int, default=12)
    ps_list = ps_sub.add_parser("list", help="list snapshots in the db")
    ps_list.add_argument("db", type=Path)
    # default if no subcommand: take
    ps.add_argument("db_default", nargs="?", type=Path,
                    help=argparse.SUPPRESS)

    ppr = sub.add_parser("prune",
                         help="apply retention policy to old snapshots")
    ppr.add_argument("db", type=Path)
    ppr.add_argument("--keep-last", type=int, default=10)
    ppr.add_argument("--keep-monthly", type=int, default=12)

    pdf = sub.add_parser("diff",
                         help="diff two snapshots (default: previous → latest)")
    pdf.add_argument("db", type=Path)
    pdf.add_argument("--from", dest="from_id", type=int)
    pdf.add_argument("--to", dest="to_id", type=int)
    pdf.add_argument("--top", type=int, default=10,
                     help="show top N folders by growth (default 10)")

    pk = sub.add_parser("compact",
                        help="VACUUM + WAL checkpoint to shrink the .db file"
                             " (also runs schema migration if needed)")
    pk.add_argument("db", type=Path)

    pcl = sub.add_parser("cleanup",
                         help="generate a shell script proposing deletes/moves"
                              " for duplicate files (review before running)")
    pcl.add_argument("db", type=Path)
    pcl.add_argument("--strategy", default="shortest",
                     choices=list(CLEANUP_STRATEGIES),
                     help="which copy to KEEP (default: shortest path)")
    pcl.add_argument("--action", default="quarantine",
                     choices=list(CLEANUP_ACTIONS),
                     help="what to do with copies (default: quarantine)")
    pcl.add_argument("--min-size", type=int, default=1048576,
                     help="ignore groups smaller than this (bytes, default 1 MB)")
    pcl.add_argument("-o", "--out", type=Path,
                     help="write to this file (default: stdout)")

    pe = sub.add_parser("export", help="export duplicate groups as CSV or XLSX")
    pe.add_argument("db", type=Path)
    pe.add_argument("out", type=Path, help="output file (.csv or .xlsx)")
    pe.add_argument("--min-size", type=int, default=1024)
    pe.add_argument("--format", choices=("csv", "xlsx"),
                    help="override format (default: inferred from extension)")
    pe.add_argument("--workers", type=int, default=None, metavar="N",
                    help="I/O threads for full hashing (default: min(4, cpu_count))")

    pdrv = sub.add_parser("drives",
                          help="list all drives registered in the central index")
    pdrv.add_argument("--stale-days", type=int, default=180,
                      help="warn about drives not indexed for this long (default 180)")

    pcomp = sub.add_parser(
        "compose",
        help="what each drive is made of, by content category")
    pcomp.add_argument("dbs", nargs="*", type=Path,
                       help="databases to include (default: every registered drive)")
    pcomp.add_argument("--min-size", type=parse_size, default=0,
                       help="ignore files below this (e.g. 1MB)")
    pcomp.add_argument("--json", action="store_true", help="emit as JSON")

    pfind = sub.add_parser(
        "find", help="search every x-ray by name, size and date")
    pfind.add_argument("query", nargs="+",
                       help='e.g. "STP* type:folder"  |  "*.mkv >20GB"  '
                            '|  "*.bam modified<2024 drive:8Tb"')
    pfind.add_argument("--db", type=Path, action="append", dest="dbs",
                       help="search these .db files (default: every registered drive)")
    pfind.add_argument("--limit", type=int, default=200,
                       help="max rows to print (default 200)")

    pif = sub.add_parser(
        "import-folder",
        help="scan a folder for .db files and register them in the central index",
    )
    pif.add_argument("folder", type=Path, help="folder to scan")

    pcfg = sub.add_parser("config", help="manage drive-xray configuration")
    pcfg_sub = pcfg.add_subparsers(dest="cfg_cmd")
    pcfg_sub.add_parser("show", help="show current configuration")
    pcfg_set = pcfg_sub.add_parser("set-db-dir",
                                   help="set the folder where .db files are saved")
    pcfg_set.add_argument("path", type=Path, help="new db folder path")

    pat = sub.add_parser(
        "auto-tags",
        help="show or initialise the editable auto-tag rules (YAML)",
    )
    pat.add_argument("--init", action="store_true",
                     help="write the default rules as an editable YAML template")
    pat.add_argument("--force", action="store_true",
                     help="with --init, overwrite an existing file")

    pxd = sub.add_parser(
        "cross-dedupe",
        help="find duplicate files across multiple drives (works offline)",
    )
    pxd.add_argument(
        "dbs", nargs="*", type=Path,
        help="db files to compare (default: all registered drives)",
    )
    pxd.add_argument("--all", dest="use_all", action="store_true",
                     help="use all drives from the central registry")
    pxd.add_argument("--min-size", type=int, default=1024 * 1024,
                     metavar="BYTES", help="ignore files smaller than this (default 1 MB)")

    psc = sub.add_parser(
        "single-copy",
        help="find files that exist on only ONE drive (no backup; works offline)",
    )
    psc.add_argument(
        "dbs", nargs="*", type=Path,
        help="db files to compare (default: all registered drives)",
    )
    psc.add_argument("--all", dest="use_all", action="store_true",
                     help="use all drives from the central registry")
    psc.add_argument("--min-size", type=int, default=1024 * 1024,
                     metavar="BYTES", help="ignore files smaller than this (default 1 MB)")
    psc.add_argument("--drive", dest="target", metavar="LABEL", default=None,
                     help="only report at-risk files on this drive")
    psc.add_argument("--json", action="store_true",
                     help="emit the full result as JSON")

    pco = sub.add_parser(
        "cold",
        help="find cold folders (archive candidates) not touched in N years",
    )
    pco.add_argument("db", type=Path)
    pco.add_argument("--years", type=float, default=2.0,
                     help="cold if newest file is older than this (default 2)")
    pco.add_argument("--days", type=int, default=None,
                     help="cold cutoff in days (overrides --years)")
    pco.add_argument("--min-size", type=int, default=100 * 1024 * 1024,
                     metavar="BYTES",
                     help="ignore folders smaller than this (default 100 MB)")
    pco.add_argument("--json", action="store_true",
                     help="emit the full result as JSON")

    pv = sub.add_parser(
        "verify",
        help="detect bit-rot: re-hash files and compare to the stored hash",
    )
    pv.add_argument("db", type=Path)
    pv.add_argument("--full", action="store_true",
                    help="compare whole-file hashes (slower, thorough) instead"
                         " of the fast partial hash")
    pv.add_argument("--json", action="store_true", help="emit result as JSON")

    pdoc = sub.add_parser(
        "doctor",
        help="validate a .db index file and report structural problems",
    )
    pdoc.add_argument("db", type=Path)
    pdoc.add_argument("--json", action="store_true", help="emit result as JSON")

    args = p.parse_args()

    if args.cmd == "index":
        label = args.label or args.root.name
        db = args.db or get_db_dir() / f"{label}.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        opts = []
        if args.one_filesystem: opts.append("one-filesystem")
        if args.skip_cloud: opts.append("skip-cloud")
        suffix = f" ({', '.join(opts)})" if opts else ""
        print(f"indexing {args.root} → {db}{suffix}", file=sys.stderr)
        index_drive(args.root, db, label, args.full,
                    one_fs=args.one_filesystem, skip_cloud=args.skip_cloud)
        # Only auto-register when --db was NOT specified explicitly (i.e. the
        # app chose the path inside DB_DIR). An explicit --db path is managed
        # by the caller (tests, scripts) and must not pollute the registry.
        if args.db is None:
            registry_register(db, label, args.root)
    elif args.cmd == "dedupe":
        dedupe(args.db, args.min_size, args.mode, workers=args.workers)
    elif args.cmd == "compare":
        compare(args.db_a, args.db_b, args.min_size)
    elif args.cmd == "refresh":
        print(f"refreshing {args.db}", file=sys.stderr)
        refresh_drive(args.db, do_full=args.full)
        # update last_indexed in registry (read label/root from db)
        with contextlib.closing(open_db_readonly(args.db)) as _c:
            _drv = _c.execute(
                "SELECT label, root_path FROM drive LIMIT 1").fetchone()
        if _drv:
            registry_register(args.db, _drv[0], Path(_drv[1]))
    elif args.cmd == "snapshot":
        # support both "dx snapshot <db>" and "dx snapshot take <db>"
        snap_cmd = getattr(args, "snap_cmd", None) or "take"
        if snap_cmd == "list":
            conn = open_db(args.db)
            snaps = list_snapshots(conn)
            conn.close()
            print(f"  {len(snaps)} snapshot(s) in {args.db.name}:")
            for s in snaps:
                size = human(s["total_size"] or 0)
                print(f"  #{s['id']:>3}  {s['taken_at']}   "
                      f"{(s['total_files'] or 0):>10,} files   {size:>10}"
                      f"   {s.get('label') or ''}")
        else:  # take
            db = args.db if args.db else args.db_default
            if db is None:
                sys.exit("usage: dx snapshot [take|list] <db>")
            print(f"taking snapshot of {db}", file=sys.stderr)
            sid = snapshot_drive(db, do_full=args.full,
                                  auto_prune=not args.no_prune,
                                  keep_last=args.keep_last,
                                  keep_monthly=args.keep_monthly)
            print(f"  new snapshot id: {sid}", file=sys.stderr)
    elif args.cmd == "prune":
        # deletes whole snapshots — a large write, and the only CLI writer
        # that was still going straight into the cloud folder
        with staged_db(args.db) as _target:
            conn = open_db(_target)
            pruned = prune_snapshots(conn, keep_last=args.keep_last,
                                     keep_monthly=args.keep_monthly)
            conn.commit()
            conn.close()
        if pruned:
            print(f"  pruned {len(pruned)} snapshot(s): {pruned}")
        else:
            print("  no snapshots to prune")
    elif args.cmd == "diff":
        d = diff_snapshots(args.db, args.from_id, args.to_id, top_n=args.top)
        print_diff(d)
    elif args.cmd == "compact":
        print(f"compacting {args.db}", file=sys.stderr)
        compact_db(args.db)
    elif args.cmd == "cleanup":
        script = generate_cleanup_script(
            args.db, args.min_size, args.strategy, args.action,
        )
        if args.out:
            args.out.write_text(script, encoding="utf-8")
            print(f"  wrote cleanup script to {args.out}", file=sys.stderr)
        else:
            sys.stdout.write(script)
    elif args.cmd == "export":
        fmt = args.format or args.out.suffix.lstrip(".").lower()
        if fmt not in ("csv", "xlsx"):
            sys.exit(f"cannot infer format from extension {args.out.suffix!r}; use --format")
        export_duplicates(args.db, args.out, fmt, args.min_size,
                          workers=args.workers)
    elif args.cmd == "import-folder":
        results = import_folder(args.folder)
        new = [r for r in results if not r["already_registered"]]
        already = [r for r in results if r["already_registered"]]
        if not results:
            print(f"  no valid .db files found in {args.folder}")
        else:
            if new:
                print(f"  registered {len(new)} new drive(s):")
                for r in new:
                    print(f"    {r['label']:<20}  {r['db']}")
            if already:
                print(f"  {len(already)} already registered (skipped):")
                for r in already:
                    print(f"    {r['label']:<20}  {r['db']}")
    elif args.cmd == "config":
        cfg_cmd = getattr(args, "cfg_cmd", None) or "show"
        cfg = read_config()
        if cfg_cmd == "show":
            print(f"  db_dir: {cfg.get('db_dir', f'{_DEFAULT_DB_DIR}  (default)')}")
        elif cfg_cmd == "set-db-dir":
            p = args.path.expanduser().resolve()
            p.mkdir(parents=True, exist_ok=True)
            cfg["db_dir"] = str(p)
            write_config(cfg)
            print(f"  db_dir set to: {p}")
    elif args.cmd == "auto-tags":
        if args.init:
            existed = AUTO_TAGS_YAML_PATH.exists()
            path = write_default_auto_tag_rules(overwrite=args.force)
            if existed and not args.force:
                print(f"  already exists (use --force to overwrite): {path}")
            else:
                print(f"  wrote editable auto-tag rules → {path}")
        else:
            src = ("YAML override" if AUTO_TAGS_YAML_PATH.exists()
                   else "built-in defaults")
            rules = get_auto_tag_rules()
            print(f"  source: {src}")
            print(f"  file:   {AUTO_TAGS_YAML_PATH}"
                  f"{'' if AUTO_TAGS_YAML_PATH.exists() else '  (not present)'}")
            print(f"  {len(rules)} rules:")
            for exts, tag in rules:
                print(f"    {tag:<16}  {', '.join(sorted(exts))}")
            if src == "built-in defaults":
                print("\n  run `dx auto-tags --init` to create an editable copy")
    elif args.cmd == "compose":
        if args.dbs:
            pairs = []
            for db in args.dbs:
                try:
                    with contextlib.closing(open_db_readonly(db)) as _c:
                        row = _c.execute(
                            "SELECT label FROM drive LIMIT 1").fetchone()
                    pairs.append((db, row[0] if row else db.stem))
                except Exception:
                    pairs.append((db, db.stem))
        else:
            pairs = known_drives()
        if not pairs:
            sys.exit("no indexed drives — run `dx index` first")

        rep = drive_composition(pairs, min_size=args.min_size)
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print_composition(rep)

    elif args.cmd == "drives":
        entries = registry_list()
        if not entries:
            print("  no drives registered yet — run `dx index` to add one")
        else:
            print(f"  {'LABEL':<20}  {'LAST INDEXED':<20}  {'ROOT':<40}  DB")
            print(f"  {'-'*20}  {'-'*20}  {'-'*40}  {'-'*30}")
            for e in entries:
                status = "" if e["exists"] else " [MISSING]"
                print(
                    f"  {e['label']:<20}  {e['last_indexed']:<20}"
                    f"  {e['root']:<40}  {e['db']}{status}"
                )
            stale = stale_drives(args.stale_days)
            if stale:
                print(f"\n  Not indexed for over {args.stale_days} days — an"
                      f" index this old describes the disk as it WAS:")
                for d in stale:
                    months = d["days"] // 30
                    print(f"    {d['label']:<20}  {d['days']:,} days"
                          f"  (~{months} month{'s' if months != 1 else ''})")
    elif args.cmd == "find":
        if args.dbs:
            db_labels = []
            for db in args.dbs:
                try:
                    conn = open_db_readonly(db)
                    row = conn.execute("SELECT label FROM drive LIMIT 1").fetchone()
                    conn.close()
                    db_labels.append((db, row[0] if row else db.stem))
                except Exception as exc:
                    print(f"  skip {db}: {exc}", file=sys.stderr)
        else:
            db_labels = known_drives()
        if not db_labels:
            sys.exit("no drives to search — run `dx index` first, or pass --db")
        try:
            res = search_drives(db_labels, " ".join(args.query), limit=args.limit)
        except QueryError as exc:
            sys.exit(f"bad query: {exc}")
        for err in res["errors"]:
            print(f"  skip {err}", file=sys.stderr)
        if not res["hits"]:
            print(f"  nothing matches {res['query']!r} on "
                  f"{len(res['drives'])} drive(s)")
        else:
            print(f"  {'DRIVE':<14}  {'SIZE':>10}  {'MODIFIED':<16}  PATH")
            print(f"  {'-'*14}  {'-'*10}  {'-'*16}  {'-'*40}")
            for h in res["hits"]:
                when = (datetime.datetime.fromtimestamp(h["mtime"])
                        .strftime("%Y-%m-%d %H:%M") if h["mtime"] else "")
                size = "<dir>" if h["is_dir"] else human(h["size"])
                mark = "" if h["mounted"] else "  [drive offline]"
                print(f"  {h['drive']:<14}  {size:>10}  {when:<16}  "
                      f"{h['path']}{mark}")
            shown, total = len(res["hits"]), res["total"]
            if res["truncated"]:
                print(f"\n  showing {shown} of {total} matches "
                      f"— narrow the query or raise --limit")
            else:
                print(f"\n  {total} match(es) across {len(res['drives'])} drive(s)")
    elif args.cmd == "cross-dedupe":
        if args.use_all or not args.dbs:
            db_labels = known_drives()
        else:
            db_labels = []
            for db in args.dbs:
                try:
                    conn = open_db_readonly(db)
                    row = conn.execute(
                        "SELECT label FROM drive LIMIT 1"
                    ).fetchone()
                    conn.close()
                    db_labels.append((db, row[0] if row else db.stem))
                except Exception as exc:
                    print(f"  skip {db}: {exc}", file=sys.stderr)
        if len(db_labels) < 2:
            sys.exit("cross-dedupe needs at least 2 drives. Use --all or pass db files.")
        labels_str = ", ".join(f"{lbl}({db.name})" for db, lbl in db_labels)
        print(f"cross-dedupe across {len(db_labels)} drives: {labels_str}", file=sys.stderr)
        groups = cross_dedupe(db_labels, min_size=args.min_size)
        if not groups:
            print("  no cross-drive duplicates found.")
            # An empty result looks the same whether you have no duplicates or
            # the search never compared anything. Say which.
            _ready = dedupe_readiness(db_labels, min_size=args.min_size)
            if _ready["reasons"]:
                print("\n  ...though the search could not compare everything:")
                for _why in _ready["reasons"]:
                    print(f"    - {_why}")
            else:
                print(f"  ({_ready['usable']} drives compared, "
                      f"nothing in common above {human(args.min_size)})")
        else:
            total_wasted = sum(g["wasted_bytes"] for g in groups)
            print(f"  {len(groups)} groups · {human(total_wasted)} wasted\n")
            for i, g in enumerate(groups, 1):
                tag = "=" if g["confirmed"] else "≈"
                print(f"  [{i}] {tag} {human(g['size'])}")
                for c in g["copies"]:
                    print(f"       {c['drive']:<20}  {c['path']}")
                if i >= 200:
                    print(f"  … {len(groups)-200} more groups not shown")
                    break

    elif args.cmd == "single-copy":
        if args.use_all or not args.dbs:
            db_labels = known_drives()
        else:
            db_labels = []
            for db in args.dbs:
                try:
                    conn = open_db_readonly(db)
                    row = conn.execute(
                        "SELECT label FROM drive LIMIT 1"
                    ).fetchone()
                    conn.close()
                    db_labels.append((db, row[0] if row else db.stem))
                except Exception as exc:
                    print(f"  skip {db}: {exc}", file=sys.stderr)
        if len(db_labels) < 2:
            sys.exit("single-copy needs at least 2 drives to compare. "
                     "Use --all or pass db files.")
        result = single_copy_files(db_labels, min_size=args.min_size,
                                   target_label=args.target)
        if args.json:
            print(json.dumps(result))
        elif result.get("insufficient"):
            got = ", ".join(result["drives"]) or "none"
            sys.exit(f"single-copy needs ≥2 drives WITH data; only {got} had a "
                     f"snapshot. Re-index the empty/stub drives first.")
        else:
            scope = f" on {result['target']}" if result["target"] else ""
            print(f"single-copy across {len(result['drives'])} drives{scope}: "
                  f"{result['at_risk_count']} at-risk items · "
                  f"{human(result['at_risk_bytes'])} with no backup\n",
                  file=sys.stderr)
            for lbl, d in sorted(result["per_drive"].items(),
                                 key=lambda kv: -kv[1]["bytes"]):
                print(f"  {lbl:<20}  {human(d['bytes']):>10}  ({d['count']} items)")
            if result["by_folder"]:
                print("\n  top folders with no backup:")
                for f in result["by_folder"][:20]:
                    print(f"    {human(f['bytes']):>10}  [{f['drive']}]  {f['folder']}/")
            if result["truncated"]:
                print(f"\n  (file list capped; {result['at_risk_count']:,} items total)",
                      file=sys.stderr)

    elif args.cmd == "cold":
        days = args.days if args.days is not None else int(args.years * 365)
        result = cold_data(args.db, older_than_days=days, min_size=args.min_size)
        if args.json:
            print(json.dumps(result))
        else:
            yrs = days / 365
            print(f"cold folders older than {yrs:.1f}y (before {result['cutoff_iso']}): "
                  f"{result['total_folders']} folders · "
                  f"{human(result['total_bytes'])} archivable\n", file=sys.stderr)
            for c in result["candidates"][:40]:
                print(f"  {human(c['size']):>10}  {c['newest_iso'][:10]}  "
                      f"{c['folder']}/  ({c['file_count']} files)")
            if result["truncated"]:
                print(f"\n  (list capped; {result['total_folders']:,} folders total)",
                      file=sys.stderr)

    elif args.cmd == "verify":
        def _prog(i, n, c):
            print(f"\r  verifying {i}/{n} ({c} corrupted)…", end="", file=sys.stderr)
        r = verify_integrity(args.db, full=args.full,
                             progress=None if args.json else _prog)
        if args.json:
            print(json.dumps(r))
        else:
            print(file=sys.stderr)
            if not r["root_mounted"]:
                sys.exit(f"drive not mounted at {r['root']} — cannot verify.")
            print(f"verify ({r['mode']}) of {r['total']} files: {r['ok']} ok · "
                  f"{len(r['corrupted'])} CORRUPTED · {len(r['edited'])} edited · "
                  f"{r['size_changed']} changed · "
                  f"{r['missing']} missing · {r['unreadable']} unreadable")
            if r["edited"]:
                # Content differs but something wrote the file, so this is a
                # save, not rot. Listed because a surprise here is worth a look.
                print(f"\n  {len(r['edited'])} file(s) edited in place "
                      f"(content and date both moved):")
                for e in r["edited"][:10]:
                    print(f"     {human(e['size'] or 0):>10}  {e['rel_path']}")
                if len(r["edited"]) > 10:
                    print(f"     … +{len(r['edited'])-10} more")
            if r["corrupted"]:
                print("\n  ⚠️  BIT-ROT — content changed with same size+mtime:")
                print("     (both dates shown: if they differ by a whole hour,"
                      " this may be an edit on an exFAT drive)")
                for c in r["corrupted"][:100]:
                    def _d(v):
                        return (datetime.datetime.fromtimestamp(v)
                                .strftime("%Y-%m-%d %H:%M") if v else "?")
                    print(f"     {human(c['size'] or 0):>10}  {c['rel_path']}"
                          f"\n       indexed {_d(c.get('db_mtime'))}"
                          f"  ·  on disk {_d(c.get('disk_mtime'))}")
                if len(r["corrupted"]) > 100:
                    print(f"     … +{len(r['corrupted'])-100} more")
                sys.exit(1)

    elif args.cmd == "doctor":
        result = doctor_db(args.db)
        if args.json:
            print(json.dumps(result))
        else:
            print_doctor(result, args.db)
        if not result.get("ok"):
            sys.exit(1)


if __name__ == "__main__":
    main()
