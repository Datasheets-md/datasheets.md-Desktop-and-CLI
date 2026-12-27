"""library/ while a CAD tool has it open (staged.py): Windows refuses to replace a file another
program holds; on other systems the refusal is put in by the test."""
import os
import sqlite3
import sys

import pytest

from datasheets_md import library, staged, sync
from datasheets_md.gui import model
from datasheets_md.repo import Repo
from test_altium import CAPS, DIODE, AltiumServer
from test_cad_library import KicadServer
from test_cadence import CadenceServer

WINDOWS = sys.platform == "win32"


def component(pn, value="1"):
    return {"part_number": pn, "category": "Parts", "description": "", "manufacturer": "", "package": "",
            "value": value, "parameters": []}


class held:
    """`path` open in another program: on Windows for real (Python shares no delete), else simulated."""

    def __init__(self, path, monkeypatch):
        self.path, self.monkeypatch = str(path), monkeypatch

    def __enter__(self):
        self.handle, real = open(self.path, "rb"), os.replace

        def replace(source, target):
            if os.path.abspath(target) == os.path.abspath(self.path) and not self.handle.closed:
                raise PermissionError(13, "in use", self.path)
            real(source, target)
        if not WINDOWS:
            self.monkeypatch.setattr(os, "replace", replace)
        return self

    def __exit__(self, *_):
        self.handle.close()


def contents(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def built(tmp_path, monkeypatch):
    monkeypatch.setattr(staged, "WAIT", 0.3)
    server, out = AltiumServer(CAPS), tmp_path / "library"

    def build(*components):
        return library.build(server, str(out), components=components, formats=("altium",),
                             cache_dir=str(tmp_path / "cache"), say=lambda _: None)
    build(component(CAPS[0]))
    return server, out, build


def grow(server):
    server.parts = [*AltiumServer((*CAPS, DIODE)).parts]
    server.files.update(AltiumServer((DIODE,)).files)


def test_the_database_is_updated_under_an_open_connection(built):
    _, out, build = built
    reader = sqlite3.connect(out / library.SQLITE)
    assert reader.execute("SELECT Value FROM Parts").fetchall() == [("1",)]
    build(component(CAPS[0], "2"), component(CAPS[1], "3"))
    assert reader.execute("SELECT Value FROM Parts ORDER BY Value").fetchall() == [("2",), ("3",)]
    reader.close()


def test_what_did_not_change_is_not_touched(built):
    _, out, build = built
    before = {p: p.stat().st_mtime_ns for p in out.iterdir()}
    build(component(CAPS[0]))
    assert {p: p.stat().st_mtime_ns for p in out.iterdir()} == before


def test_a_database_being_read_leaves_the_library_as_it_was(built, tmp_path):
    server, out, build = built
    before = contents(out)
    reader = sqlite3.connect(out / library.SQLITE, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM Parts").fetchall()        # holds the read lock
    grow(server)
    with pytest.raises(staged.LibraryInUse, match="datasheets.sqlite is in use"):
        build(component(DIODE))
    reader.execute("COMMIT")
    assert contents(out) == before
    server.downloads.clear()
    assert library.staging(str(out), str(tmp_path / "cache")).swap()
    assert reader.execute("SELECT IPN FROM Parts").fetchall() == [(DIODE,)]
    assert contents(out)["datasheets.SchLib"] != before["datasheets.SchLib"] and server.downloads == []
    reader.close()


def kicad():
    server = KicadServer()
    symbol = '(kicad_symbol_lib (version 20231120) (symbol "R1" (property "Value" "%s")))'
    server.parts[0]["kicad_sym"] = symbol % "1"

    def change():
        server.parts[0].update(kicad_sym=symbol % "2", manifest={"realization_hash": "h2"},
                               kicad_mod=server.parts[0]["kicad_mod"].replace("(model", "(attr smd)\n(model"))
    return server, change


def altium():
    server = AltiumServer(CAPS)
    return server, lambda: grow(server)


def concept_hdl():
    server = CadenceServer()
    server.add("RC-1", "res", "R0402", key="k1")

    def change():
        server.parts.clear(), server.rows.clear()
        server.add("RC-2", "res", "R0402", key="k2")
        server.parts[0]["manifest"]["realization_hash"] = "h-2"
    return server, change


# every format of library.OUTPUTS: a workspace, and the files that change in it
FORMATS = {
    "kicad": (kicad, ("datasheets.kicad_sym", "datasheets.pretty/R0805.kicad_mod")),
    "altium": (altium, library.ALTIUM_FILES),
    "concept_hdl": (concept_hdl, ("cadence/datasheets.ptf", "cadence/footprints/r0402.dra")),
}


def test_every_format_is_tested_here():
    assert set(FORMATS) == set(library.CAD_FORMATS)


@pytest.mark.parametrize("fmt, name", [(fmt, name) for fmt, (_, names) in FORMATS.items() for name in names])
def test_a_held_file_leaves_the_library_as_it_was(tmp_path, monkeypatch, fmt, name):
    monkeypatch.setattr(staged, "WAIT", 0.3)
    (server, change), out, cache = FORMATS[fmt][0](), tmp_path / "library", tmp_path / "cache"

    def build(value):
        library.build(server, str(out), components=(component("P", value),), formats=(fmt,), cache_dir=str(cache),
                      say=lambda _: None)

    def values():
        conn = sqlite3.connect(out / library.SQLITE)
        rows = conn.execute("SELECT * FROM " + conn.execute("SELECT name FROM sqlite_master").fetchone()[0]).fetchall()
        conn.close()
        return rows
    build("1")
    before, rows = contents(out), values()
    before.pop(library.SQLITE)
    change()
    with held(out / name, monkeypatch):
        with pytest.raises(staged.LibraryInUse, match=f"{name} is in use"):
            build("2")
        after = contents(out)
        after.pop(library.SQLITE)
        assert after == before and values() == rows
    server.downloads.clear()
    stage = library.staging(str(out), str(cache))
    assert stage.swap() and not stage.swap() and server.downloads == []
    assert contents(out)[name] != before[name] and values() != rows


def test_a_build_writes_only_listed_outputs(tmp_path):
    stage = library.staging(str(tmp_path / "library"), str(tmp_path / "cache"))
    stage.reset()
    with pytest.raises(ValueError, match="datasheets.OLB is not a listed output"):
        stage.put("datasheets.OLB", b"")


def test_an_open_tools_lock_file_stays(tmp_path):
    (server, _), out = concept_hdl(), tmp_path / "library"
    lock, stale = (out / "cadence/footprints" / name for name in ("r0402.dra.lck", "old.dra"))
    lock.parent.mkdir(parents=True)
    lock.touch(), stale.touch()
    library.build(server, str(out), formats=("concept_hdl",), cache_dir=str(tmp_path / "cache"), say=lambda _: None)
    assert lock.exists() and not stale.exists()


def test_a_file_that_is_no_database_is_replaced(built):
    _, out, build = built
    (out / library.SQLITE).write_bytes(b"not a database, but long enough to be read as one" * 40)
    build(component(CAPS[0], "7"))
    conn = sqlite3.connect(out / library.SQLITE)
    assert conn.execute("SELECT Value FROM Parts").fetchall() == [("7",)]
    conn.close()


def test_a_waiting_library_goes_in_without_the_server(server, tmp_path, monkeypatch):
    monkeypatch.setattr(staged, "WAIT", 0.3)
    sync.clone(server, "7", tmp_path / "wc")
    repo = Repo.find(tmp_path / "wc")
    database = repo.working("library") / library.SQLITE
    (repo.dot / "cache").mkdir(exist_ok=True)
    reader = sqlite3.connect(database, isolation_level=None)
    reader.execute("CREATE TABLE extra (a)")                # so that the next build differs
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM extra").fetchall()
    report = sync.pull(repo, server, rebuild_library=True)
    assert "library/ was not updated: datasheets.sqlite is in use" in report["library_error"]
    status = sync.status(repo)
    assert status["library_waiting"] == library.SQLITE and "is in use" in model.notices(status)[0]
    with pytest.raises(staged.LibraryInUse):
        sync.finish_library(repo)
    reader.execute("COMMIT")
    assert sync.finish_library(repo) and not sync.finish_library(repo)
    status = sync.status(repo)
    assert not status["library_waiting"] and not status["library_missing"] and status["generated_edited"] == []
    assert reader.execute("SELECT name FROM sqlite_master WHERE name = 'extra'").fetchall() == []
    reader.close()
