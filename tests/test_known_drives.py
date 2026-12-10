"""Search and the reports must see the drives the sidebar shows.

Reported from a second Mac: the app had just indexed the home folder (the
sidebar listed it), yet `drive_xray.py find ...` answered "no drives to
search". The app lists the .db files in the db folder; find, compose,
cross-dedupe and single-copy used the registry alone -- and a drive indexed
from the app is never registered, because the app passes --db. On a machine
whose registry is empty, every search found nothing.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import dx_py

import drive_xray as dx

REPO = Path(__file__).resolve().parent.parent


def _index(root: Path, db: Path, label: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "notes.txt").write_bytes(b"x" * 100)
    r = dx_py("index", str(root), "--db", str(db), "--label", label)
    assert r.returncode == 0, r.stderr


@pytest.fixture()
def machine(tmp_path, monkeypatch):
    """A fresh machine: a config pointing at a db folder, an empty registry."""
    db_dir = tmp_path / "indexes"
    db_dir.mkdir()
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"db_dir": str(db_dir)}), encoding="utf-8")
    monkeypatch.setattr(dx, "CONFIG_PATH", cfg)
    monkeypatch.setattr(dx, "REGISTRY_PATH", tmp_path / "registry.json")
    monkeypatch.delenv("DRIVE_XRAY_NO_REGISTRY", raising=False)
    return db_dir


def test_a_drive_in_the_db_folder_is_known_without_being_registered(
        machine, tmp_path):
    _index(tmp_path / "home", machine / "Grey2017.db", "Grey2017")
    assert dx.registry_list() == []
    assert [label for _db, label in dx.known_drives()] == ["Grey2017"]


def test_a_registered_drive_kept_elsewhere_is_known_too(machine, tmp_path):
    elsewhere = tmp_path / "other" / "Ext.db"
    elsewhere.parent.mkdir()
    _index(tmp_path / "ext", elsewhere, "Ext")
    dx.registry_register(elsewhere, "Ext", tmp_path / "ext")
    _index(tmp_path / "home", machine / "Grey2017.db", "Grey2017")
    assert [l for _d, l in dx.known_drives()] == ["Ext", "Grey2017"]


def test_a_drive_both_in_the_folder_and_registered_is_listed_once(
        machine, tmp_path):
    db = machine / "Grey2017.db"
    _index(tmp_path / "home", db, "Grey2017")
    dx.registry_register(db, "Grey2017", tmp_path / "home")
    assert len(dx.known_drives()) == 1


def test_a_file_that_is_not_a_drive_index_is_skipped(machine, tmp_path):
    (machine / "junk.db").write_bytes(b"not a database" * 50)
    other = sqlite3.connect(machine / "other.db")
    other.execute("CREATE TABLE t (x)")
    other.close()
    _index(tmp_path / "home", machine / "Grey2017.db", "Grey2017")
    assert [l for _d, l in dx.known_drives()] == ["Grey2017"]


def test_find_without_db_searches_the_db_folder(tmp_path):
    """The user's case, end to end through the CLI: a fresh HOME, a config
    pointing at the db folder, nothing in the registry."""
    home = tmp_path / "home"
    cfg_dir = home / ".config" / "drive-xray"
    cfg_dir.mkdir(parents=True)
    db_dir = tmp_path / "OneDrive" / "indexes"
    db_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps({"db_dir": str(db_dir)}), encoding="utf-8")
    _index(tmp_path / "mac", db_dir / "Grey2017.db", "Grey2017")

    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    env.pop("DRIVE_XRAY_NO_REGISTRY", None)
    out = subprocess.run(
        [sys.executable, str(REPO / "drive_xray.py"), "find",
         "drive:Grey2017 notes"],
        capture_output=True, text=True, env=env, cwd=str(REPO))
    assert out.returncode == 0, out.stderr
    assert "notes.txt" in out.stdout, out.stdout


def test_the_app_search_tab_uses_known_drives():
    src = (REPO / "app.py").read_text(encoding="utf-8")
    assert "_find_reg = known_drives()" in src
