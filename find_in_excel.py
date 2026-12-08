#!/usr/bin/env python3
"""Search INSIDE the Excel files of an indexed drive (drive-xray only knows
names and paths).

    python find_in_excel.py --db 6Tb.db --root /Volumes/6Tb FTM --any 15 38

The list of .xls/.xlsx/.xlsm/.xlsb files comes from the drive-xray index, so
the drive is not walked; --root is where that drive is mounted right now
(D:\\ on Windows, /Volumes/... on a Mac). Read-only. Standard library only.

A file is a hit when it contains EVERY positional word (case-insensitive, not
glued to other letters: FTM matches "FTM", "Ftm 15", "FTM_38", not "softmax").
--any words are then looked for in the hits and reported next to them.

.xlsx/.xlsm are read properly (shared strings, sheet names, cell values).
.xls is the old binary format: its text is scanned as bytes (8-bit and
UTF-16), which finds words reliably but cannot see NUMERIC cells -- so for an
.xls the --any column only reflects numbers that appear inside text.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import zipfile
from pathlib import Path

EXTS = ("xls", "xlsx", "xlsm", "xlsb")


def word_re(word: str) -> re.Pattern:
    """Case-insensitive, not glued to a letter (or to a digit, for a number)."""
    glue = r"0-9" if word.isdigit() else r"A-Za-z"
    return re.compile(rf"(?<![{glue}]){re.escape(word)}(?![{glue}])", re.I)


def utf16_re(word: str) -> re.Pattern:
    glue = rb"0-9" if word.isdigit() else rb"A-Za-z"
    body = b"".join(re.escape(bytes([c])) + b"\\x00" for c in word.encode("ascii"))
    return re.compile(rb"(?<![" + glue + rb"]\x00)" + body
                      + rb"(?![" + glue + rb"]\x00)", re.I)


def snippet(text: str, m: re.Match, width: int = 40) -> str:
    s = text[max(0, m.start() - width): m.end() + width]
    s = re.sub(r"^[^<>]*>|<[^<>]*$", " ", s)      # tags cut by the window
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)).strip()


def scan_xlsx(path: Path, must: list[str], anyof: list[str]):
    """-> (found: {word: snippet}, any_found: set) ; raises on a broken file."""
    found: dict[str, str] = {}
    any_found: set[str] = set()
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        strings = [n for n in names if n.startswith("xl/sharedStrings")]
        book = [n for n in names if n == "xl/workbook.xml"]
        sheets = [n for n in names if n.startswith("xl/worksheets/sheet")]
        binary = any(n.endswith(".bin") for n in strings + sheets)

        def text_of(name: str) -> str:
            raw = z.read(name)
            if name.endswith(".bin"):           # .xlsb: UTF-16 inside records
                return raw.decode("utf-16-le", "ignore")
            return raw.decode("utf-8", "ignore")

        texts = [text_of(n) for n in strings + book]
        # A workbook written by a script often has no shared strings at all:
        # the text sits inline in the sheets, so those have to be read too.
        inline = not strings or binary
        if inline:
            texts += [text_of(n) for n in sheets]
        for w in must:
            rx = word_re(w)
            for t in texts:
                m = rx.search(t)
                if m:
                    found[w] = snippet(t, m)
                    break
        if len(found) < len(must):
            return found, any_found

        if anyof:
            if not inline:
                texts += [text_of(n) for n in sheets]
            for w in anyof:
                # as a word inside text, or as a whole numeric cell value
                rx = word_re(w)
                cell = re.compile(rf"<v>{re.escape(w)}(?:\.0+)?</v>")
                if any(rx.search(re.sub(r"<[^>]+>", " ", t)) for t in texts[:len(strings + book)]) \
                        or any(cell.search(t) for t in texts):
                    any_found.add(w)
    return found, any_found


def scan_xls(path: Path, must: list[str], anyof: list[str]):
    data = path.read_bytes()
    found: dict[str, str] = {}
    any_found: set[str] = set()

    def look(word: str):
        m = re.compile(word_re(word).pattern.encode(), re.I).search(data)
        if m:
            ctx = data[max(0, m.start() - 40): m.end() + 40]
            return "".join(chr(b) if 32 <= b < 127 else " " for b in ctx)
        m = utf16_re(word).search(data)
        if m:
            ctx = data[max(0, m.start() - 80): m.end() + 80]
            return ctx.decode("utf-16-le", "ignore")
        return None

    for w in must:
        s = look(w)
        if s is None:
            return found, any_found
        found[w] = re.sub(r"\s+", " ", "".join(
            c if c.isprintable() else " " for c in s)).strip()
    for w in anyof:
        if look(w) is not None:
            any_found.add(w)
    return found, any_found


def excel_paths(db: Path) -> list[tuple[str, int]]:
    import drive_xray as dx
    conn = dx.open_db_readonly(db)
    try:
        sid = dx.latest_snapshot_id(conn)
        rows = conn.execute(
            "SELECT p.full_path, c.size FROM entries_core c"
            " JOIN paths p ON p.id = c.path_id"
            " WHERE c.snapshot_id = ? AND c.is_dir = 0 AND ("
            + " OR ".join("LOWER(p.segment) LIKE ?" for _ in EXTS) + ")",
            [sid, *[f"%.{e}" for e in EXTS]]).fetchall()
    finally:
        conn.close()
    return [(p, s or 0) for p, s in rows
            if not p.replace("\\", "/").rsplit("/", 1)[-1].startswith(("._", "~$"))]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("words", nargs="+", help="every one of these must be inside")
    ap.add_argument("--any", nargs="*", default=[], metavar="WORD",
                    help="reported for each hit: which of these it also has")
    ap.add_argument("--db", type=Path, required=True, help="the drive's .db")
    ap.add_argument("--root", type=Path, required=True,
                    help="where the drive is mounted now")
    ap.add_argument("--under", default="", help="only paths containing this")
    ap.add_argument("--max-mb", type=float, default=200,
                    help="skip files bigger than this (default 200)")
    ap.add_argument("--csv", type=Path, help="also write the hits here")
    a = ap.parse_args()

    if not a.root.is_dir():
        print(f"not mounted: {a.root}", file=sys.stderr)
        return 2
    files = [(p, s) for p, s in excel_paths(a.db)
             if a.under.lower() in p.lower()]
    print(f"{len(files)} Excel files in the index", file=sys.stderr)

    hits, missing, broken, skipped = [], 0, 0, 0
    for n, (rel, size) in enumerate(sorted(files), 1):
        if n % 500 == 0:
            print(f"  {n}/{len(files)}  hits={len(hits)}", file=sys.stderr)
        if size > a.max_mb * 1024**2:
            skipped += 1
            continue
        path = a.root / rel.replace("\\", "/").lstrip("/")
        if not path.is_file():
            missing += 1
            continue
        try:
            scan = scan_xls if rel.lower().endswith(".xls") else scan_xlsx
            try:
                found, anyf = scan(path, a.words, a.any)
            except zipfile.BadZipFile:          # an .xls saved as .xlsx
                found, anyf = scan_xls(path, a.words, a.any)
        except Exception:
            broken += 1
            continue
        if len(found) == len(a.words):
            hits.append((rel, size, sorted(anyf), found))
            also = f"  [+{','.join(sorted(anyf))}]" if anyf else ""
            print(f"{rel}{also}\n      … {next(iter(found.values()))[:110]}")

    print(f"\n{len(hits)} hit(s) · {missing} no longer there · "
          f"{broken} unreadable · {skipped} over {a.max_mb:g} MB",
          file=sys.stderr)
    if a.csv:
        with a.csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["path", "bytes", "also", "context"])
            for rel, size, anyf, found in hits:
                w.writerow([rel, size, " ".join(anyf), " | ".join(found.values())])
    return 0


if __name__ == "__main__":
    sys.exit(main())
