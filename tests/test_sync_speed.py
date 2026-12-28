"""Redmine #1353: a file many parts share is downloaded once, and a sparse copy's library
reads its own parts only."""
import hashlib
import io
import sqlite3
import zipfile

from conftest import PART

from datasheets_md import library, sync

MODEL = b"ISO-10303-21;"


class SharedModel:
    """Parts R1..Rn on one footprint, each its own realization of the same STEP file."""
    server = "https://api.test"

    def __init__(self, count, sha=True):
        self.downloads, self.calls = [], []
        self.parts = [{"uuid": f"u{n}", "part_number": f"R{n}", "symbol_name": f"R{n}", "kicad_sym": "",
                       "kicad_mod": '(footprint "R0805")\n', "footprint_ref": "datasheets:R0805",
                       "manifest": {"realization_hash": f"h{n}", **({"outputs": [
                           {"name": "R0805.step", "sha256": hashlib.sha256(MODEL).hexdigest()}]} if sha else {})},
                       "files": [{"name": "R0805.step", "url": f"/f/{n}/R0805.step"}]} for n in range(1, count + 1)]

    rows_by_uuid = True

    def get(self, path, params=None, raw=False, **_):
        if raw:
            self.downloads.append(path)
            return type("R", (), {"content": MODEL})()
        self.calls.append((path.rsplit("/", 2)[1], (params or {}).get("parts")))
        named = params.get("parts") if path.endswith("files/") or self.rows_by_uuid else None
        parts = [p for p in self.parts if not named or p["uuid"] in named.split(",")]
        if path.endswith("files/"):
            return {"parts": parts, "has_next": False}
        return {"mapping": None, "has_next": False, "parts": [
            {"uuid": p["uuid"], "part_number": p["part_number"], "description": "", "manufacturer": "", "package": "",
             "table": "Resistors", "value": "", "values": {}} for p in parts]}


def build(server, tmp_path, **kw):
    return library.build(server, str(tmp_path / "library"), cache_dir=str(tmp_path / "cache"), say=lambda _: None, **kw)


def numbers(tmp_path):
    conn = sqlite3.connect(tmp_path / "library" / library.SQLITE)
    return [r[0] for r in conn.execute("SELECT IPN FROM Resistors ORDER BY IPN")]


def test_a_model_many_parts_share_is_downloaded_once(tmp_path):
    server = SharedModel(5)
    build(server, tmp_path)
    assert len(server.downloads) == 1
    assert (tmp_path / "library" / "datasheets.pretty" / "R0805.step").read_bytes() == MODEL
    server.parts[0]["manifest"]["realization_hash"] = "moved"      # its symbol changed, the model did not
    build(server, tmp_path)
    assert len(server.downloads) == 1


def test_a_server_that_names_no_sha_is_cached_by_realization(tmp_path):
    server = SharedModel(3, sha=False)
    build(server, tmp_path)
    build(server, tmp_path)
    assert len(server.downloads) == 3


def test_a_cache_of_an_older_dsmd_is_taken_over(tmp_path):
    build(SharedModel(3, sha=False), tmp_path)                     # the layout up to 3.0.7
    server = SharedModel(3)
    build(server, tmp_path)
    build(server, tmp_path)
    assert server.downloads == []
    assert len(list((tmp_path / "cache" / "kicad").iterdir())) == 1


def test_a_sparse_library_reads_and_holds_only_its_own_parts(tmp_path):
    server = SharedModel(5)
    delta = {"epoch": "e1", "changed": [], "gone": []}
    build(server, tmp_path, delta=delta)                           # the whole workspace, as dsmd up to 3.0.7 built it
    server.calls.clear()
    build(server, tmp_path, delta={**delta, "changed": ["u2", "u5"], "only": ["u2", "u4"]})
    assert server.calls == [("database", "u2,u4"), ("files", "u2")]
    assert numbers(tmp_path) == ["R2", "R4"]
    server.calls.clear()
    build(server, tmp_path, delta={**delta, "changed": None, "only": ["u2", "u4"]})
    assert server.calls[1] == ("files", "u2,u4")


def test_a_server_that_cannot_name_rows_still_gives_a_sparse_library_its_own(tmp_path):
    server = SharedModel(5)
    server.rows_by_uuid = False
    build(server, tmp_path, delta={"epoch": "e1", "changed": [], "gone": [], "only": ["u3"]})
    assert numbers(tmp_path) == ["R3"]


def test_a_sparse_copy_re_reads_only_what_moved(tmp_path, server, monkeypatch):
    server.incremental, built = True, []
    monkeypatch.setattr(library, "build", lambda client, out, **kw: built.append(kw["delta"]) or
                        {"files": {}, "components": 0, "tables": 0, "symbols": 0, "footprints": 0})
    repo = sync.Repo.find(sync.clone(server, "7", tmp_path / "wc", parts=[PART])["root"])
    server.touch(PART)
    sync.pull(repo, server)
    assert [d["only"] for d in built] == [[PART], [PART]]
    assert built[1]["changed"] == [PART]
    sync.pull(repo, server, rebuild_library=False)          # (the stub leaves no library/, so it builds again)
    assert built[-1]["changed"] == []


def test_a_server_without_revisions_has_a_sparse_copy_read_all_its_parts(tmp_path, server, monkeypatch):
    built, get = [], server.get

    def without_revisions(path, **kw):
        out = get(path, **kw)
        for part in out["parts"] if path.endswith("/manifest/") else []:
            part["revision"] = None
        return out
    monkeypatch.setattr(server, "get", without_revisions)
    monkeypatch.setattr(library, "build", lambda client, out, **kw: built.append(kw["delta"]) or
                        {"files": {}, "components": 0, "tables": 0, "symbols": 0, "footprints": 0})
    repo = sync.Repo.find(sync.clone(server, "7", tmp_path / "wc", parts=[PART])["root"])
    sync.pull(repo, server, rebuild_library=True)
    assert built[-1]["changed"] is None and built[-1]["only"] == [PART]


def test_many_missing_files_come_in_archives(tmp_path):
    class Archives:
        server = "https://api.test"

        def __init__(self):
            self.archives, self.single = [], []

        def get(self, path, params=None, raw=False, **_):
            if (params or {}).get("archive"):
                uuids = params["parts"].split(",")
                self.archives.append(len(uuids))
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    for uuid in uuids:
                        archive.writestr(f"{uuid}/{uuid}.SchLib", b"stale" if uuid == "u007" else uuid.encode())
                return type("R", (), {"content": buffer.getvalue()})()
            self.single.append(path)
            return type("R", (), {"content": path.rsplit("/", 1)[1].split(".")[0].encode()})()

    def part(n):
        uuid = f"u{n:03}"
        return {"uuid": uuid, "manifest": {"realization_hash": f"h{n}", "outputs": [
            {"name": f"{uuid}.SchLib", "sha256": hashlib.sha256(uuid.encode()).hexdigest()}]},
            "files": [{"name": f"{uuid}.SchLib", "url": f"/f/{uuid}.SchLib"}]}
    parts, server = [part(n) for n in range(120)], Archives()

    def files(some):
        return library._cached_files(server, some, (".schlib",), str(tmp_path / "altium"), ecad="altium")
    got, fresh, kept = files(parts)
    assert [named[f"{p['uuid']}.SchLib"] for named, p in zip(got, parts)] == [p["uuid"].encode() for p in parts]
    assert sorted(server.archives) == [20, 50, 50] and (fresh, kept) == (120, 0)
    assert server.single == ["https://api.test/f/u007.SchLib"]          # its sha256 did not match
    assert files(parts)[1:] == (0, 120) and len(server.archives) == 3
    assert files([*parts, part(200)])[1:] == (1, 120)                    # a few are downloaded one by one
    assert len(server.archives) == 3 and server.single[-1].endswith("u200.SchLib")


def test_downloads_run_ahead_in_order_but_only_a_few():
    asked = []

    def call(n):
        asked.append(n)
        return n * 10
    got = sync._ahead(call, range(20))
    assert next(got) == 0 and len(asked) <= sync.PARALLEL
    assert list(got) == [n * 10 for n in range(1, 20)] and sorted(asked) == list(range(20))
