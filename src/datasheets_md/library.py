"""library/: the workspace's KiCad, Altium and Cadence libraries, regenerated on pull (Spec 27a 3.7).

A port of dBsync 1.4.0's run_sync without the document mirrors: one SQLite
database (a table per category), the KiCad database-library descriptor that
points at it, the merged symbol library, the footprint folder and the project
lib-tables. The SQLite rows come from `workspace/cad-library/database/`, built by the
server under the workspace's CAD mapping (its categories, its columns, price
and stock); the parts come from `workspace/cad-library/files/`.
Everything here is generated, and put in place by `staged.py`, so a CAD tool can have it open.

The Altium library is `datasheets.SchLib` + `datasheets.PcbLib`, joined (`altium.py`)
from each part's own files, which `cad-library/files?ecad=altium` links. They are kept in
a cache by content, so a pull downloads only the files that changed, and one that many parts
share (a 3D model) once. The Cadence
library (`cadence.py`) is built the same way, in library/cadence/.
"""
import hashlib
import io
import json
import os
import platform
import re
import shutil
import sqlite3
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor

import yaml

from . import altium, cadence
from .http import ApiError
from .progress import Steps
from .staged import LibraryInUse, Staged

LIB = "datasheets"
SQLITE = f"{LIB}.sqlite"
ALTIUM_SQLITE = f"{LIB}-altium.sqlite"   # only while Altium's mapping is not KiCad's
DBL = f"{LIB}.kicad_dbl"
ALTIUM_FILES = (f"{LIB}.SchLib", f"{LIB}.PcbLib")
DBLIB = f"{LIB}.DbLib"
# Altium's own link columns, filled when the Altium library is built (KiCad keeps Symbols/Footprints).
ALTIUM_COLUMNS = ["Library Ref", "Library Path", "Footprint Ref", "Footprint Path"]
# The pair Altium lists under a component's Links.
ALTIUM_LINK_COLUMNS = ["ComponentLink1Description", "ComponentLink1URL"]
# What build() can make, in build order, and the files and folders ("/") each writes to library/.
# A build writes only through `Staged`, which refuses a file that is not listed here.
OUTPUTS = {
    "kicad": (DBL, f"{LIB}.kicad_sym", "sym-lib-table", "fp-lib-table", f"{LIB}.pretty/"),
    "altium": (*ALTIUM_FILES, DBLIB, ALTIUM_SQLITE),
    "concept_hdl": (f"{cadence.FOLDER}/",),
}
CAD_FORMATS = tuple(OUTPUTS)
_LABELS = {"altium": "Altium ", "concept_hdl": "Cadence "}
NO_CADENCE = "this server does not export Cadence libraries; set cad in dsmd.toml to another format"
DOWNLOADS = 8
ARCHIVE_PARTS = 50      # parts per archive when many files are missing
ARCHIVE_FROM = 16       # missing files from which the archive is asked for
KEY_COLUMN = "IPN"
CAD_PAGE = 100
STANDARD_COLUMNS = ["IPN", "Value", "Description", "Symbols", "Footprints", "Manufacturer", "MPN", "Package",
                    "Category", "Datasheet", "ComponentUrl"]
LIBRARY_PAGE = 500
ROW_PARTS = 200     # the most part uuids cad-library/database takes
# parameters.jsonl sections that are not parameters: the CAD review and the package block
_NON_PARAM_SECTIONS = {"cad_review", "package_dimensions", "package_drawing", "land_pattern"}
_PACKAGE_KEYS = {"package", "package/case", "case", "package / case"}
_DESCRIPTION_KEYS = {"description"}
_SAFE = re.compile(r"[^A-Za-z0-9_.+-]")


# ----- fetching ----------------------------------------------------------------------

def _row_value(row):
    value = row.get("value") or row.get("typ") or row.get("max") or row.get("min")
    if value in (None, ""):
        return ""
    unit = row.get("unit")
    return f"{value} {unit}".strip() if unit else str(value)


def _pick(params, keys):
    return next((p["value"] for p in params if p["key"].strip().lower() in keys), "")


def _quiet(*_args, **_kw):
    pass


def fetch_cad(client, say=print, ecad="kicad", uuids=None):
    """Every part's CAD (or only `uuids`'), CAD_PAGE parts per call. A server without paging
    answers everything at once."""
    if uuids is not None:
        uuids = sorted(uuids)
        parts, steps = [], Steps(say, f"library/ {_LABELS.get(ecad, '')}CAD", len(uuids))
        for start in range(0, len(uuids), CAD_PAGE):
            parts += _cad_pages(client, _quiet, ecad, {"parts": ",".join(uuids[start:start + CAD_PAGE])})
            steps(min(start + CAD_PAGE, len(uuids)))
        return parts
    return _cad_pages(client, say, ecad, {})


def _cad_pages(client, say, ecad, extra):
    parts, page, steps = [], 1, Steps(say, f"library/ {_LABELS.get(ecad, '')}CAD", 0)
    while True:
        params = {"limit": CAD_PAGE, "page": page, **({"ecad": ecad} if ecad != "kicad" else {}), **extra}
        payload = client.get("/workspace/cad-library/files/", params=params, retry_timeouts=False) or {}
        parts += payload.get("parts") or []
        if "total_count" in payload:
            steps.total = payload["total_count"]
            steps(len(parts))
        if not payload.get("has_next"):
            return parts
        page += 1


def read_component(part_yaml, parameters):
    """A part shaped for the SQLite builder, from its pulled part.yaml and parameters.jsonl
    (the server's version: the part's revision says when they changed, so nothing is fetched)."""
    meta = yaml.safe_load(part_yaml or "") or {}
    rows = []
    for line in (parameters or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    params = [{"key": r["name"], "value": _row_value(r)} for r in rows
              if r.get("section") not in _NON_PARAM_SECTIONS and r.get("name")]
    promoted = _PACKAGE_KEYS | _DESCRIPTION_KEYS
    return {
        "part_number": str(meta.get("part_number") or ""),
        "description": meta.get("description") or _pick(params, _DESCRIPTION_KEYS),
        "manufacturer": meta.get("manufacturer") or "",
        "package": _pick(params, _PACKAGE_KEYS),
        "category": meta.get("category") or "",
        "parameters": [p for p in params if p["key"].strip().lower() not in promoted],
    }


def fetch_rows(client, ecad, say=print, limit=LIBRARY_PAGE, only=None):
    """The library rows the server builds under the workspace mapping for `ecad`'s export
    (`workspace/cad-library/database/`: its categories are the tables, its exported rules the columns,
    distributor price and stock included), shaped like read_component, and the mapping's
    {"id", "name", "tables": {table: [column, ...]}} (None without one). None from a server
    without the endpoint, which leaves the part files to build from. `only`: the part uuids to
    keep; asked for by uuid when they fit, which a server that cannot do so ignores."""
    components, page = [], 1
    only = None if only is None else set(only)
    named = {"parts": ",".join(sorted(only))} if only and len(only) <= ROW_PARTS else {}
    while True:
        try:
            payload = client.get("/workspace/cad-library/database/", params={"ecad": ecad, "page": page, "limit": limit,
                                                                                   **named})
        except ApiError as e:
            if e.status == 404:
                return None
            if e.status == 400 and ecad == "concept_hdl":
                raise ApiError(NO_CADENCE, status=400) from e
            raise
        components += [{"part_number": r["part_number"], "description": r["description"],
                        "manufacturer": r["manufacturer"], "package": r["package"], "category": r["table"],
                        "value": r["value"], "datasheet": r.get("datasheet"), "parameters": [{"key": k, "value": v} for k, v in r["values"].items()]}
                       for r in payload["parts"] if only is None or r["uuid"] in only]
        say(f"  library/ rows {len(components)}")
        if not payload.get("has_next"):
            mapping = payload.get("mapping")
            return components, mapping and {**mapping, "tables": payload.get("tables") or {}}
        page += 1


def cad_entries(client, cache_dir, ecad, delta=None, say=print):
    """Every part's cad-library/files entry for `ecad`, in part-number order (Redmine #1240).

    The entries are kept one file per part in `cache_dir/entries/<ecad>/`. `delta`
    ({"epoch", "changed", "gone"}, from the sync manifest) re-reads only the `changed`
    parts and drops the `gone` ones; every part is read again when there is no delta,
    when `changed` is None, or when the entries were kept under another `epoch` (a style,
    mapping or writer change on the server). `delta["only"]` (a sparse copy) names the parts
    the library holds: no other is read or kept."""
    folder = os.path.join(cache_dir, "entries", ecad)
    epoch, only = (delta or {}).get("epoch"), (delta or {}).get("only")
    try:
        with open(os.path.join(folder, "epoch"), encoding="utf-8") as fh:
            kept = fh.read()
    except OSError:
        kept = None
    entries = {}
    if delta is None or delta.get("changed") is None or not epoch or kept != epoch:
        shutil.rmtree(folder, ignore_errors=True)
        fresh, gone = fetch_cad(client, say, ecad, uuids=only), set()
    else:
        for name in os.listdir(folder):
            if name.endswith(".json"):
                with open(os.path.join(folder, name), encoding="utf-8") as fh:
                    entries[name[:-5]] = json.load(fh)
        changed = set(delta["changed"])
        gone = set(delta.get("gone") or ()) | changed     # a changed part the export no longer lists is gone too
        if only is not None:
            changed, gone = changed & set(only), gone | (entries.keys() - set(only))
        fresh = fetch_cad(client, say, ecad, uuids=changed) if changed else []
        say(f"  library/ {_LABELS.get(ecad, '')}CAD: {len(fresh)} changed, "
            f"{len(entries.keys() - gone)} unchanged")
    os.makedirs(folder, exist_ok=True)
    for uuid in gone:
        entries.pop(uuid, None)
        if os.path.exists(os.path.join(folder, f"{uuid}.json")):
            os.remove(os.path.join(folder, f"{uuid}.json"))
    for part in fresh:
        entries[part["uuid"]] = part
        with open(os.path.join(folder, f"{part['uuid']}.json"), "w", encoding="utf-8") as fh:
            json.dump(part, fh)
    with open(os.path.join(folder, "epoch"), "w", encoding="utf-8") as fh:
        fh.write(epoch or "")
    return sorted(entries.values(), key=lambda p: (p.get("part_number") or "", p["uuid"]))


# ----- SQLite ------------------------------------------------------------------------

def sanitize_column(name):
    name = unicodedata.normalize("NFKC", name).replace('"', "").replace("'", "")
    return re.sub(r"\s+", " ", name).strip()


def sanitize_table(name):
    if "→" in name:
        name = name.split("→")[-1].strip()
    elif "/" in name:
        name = name.split("/")[-1].strip()
    for old, new in (("\\", "_"), (" ", "_"), ("-", "_"), (".", "_"), (",", "_"), ("\n", "_"), ("\t", "_")):
        name = name.replace(old, new)
    for gone in '()[]{}"\'\r':
        name = name.replace(gone, "")
    while "__" in name:
        name = name.replace("__", "_")
    return name.strip("_")


def _dedup(columns):
    seen, out = set(), []
    for column in columns:
        if column.lower() not in seen:
            seen.add(column.lower())
            out.append(column)
    return out


def param_columns(components, mapping=None):
    """Every parameter column, in the mapping's order (its tables' rule order) when there is
    one, else alphabetical."""
    standard = {c.lower() for c in STANDARD_COLUMNS}
    seen = {}
    for comp in components:
        for p in comp["parameters"]:
            column = sanitize_column(p["key"])
            if column and column.lower() not in standard:
                seen.setdefault(column.lower(), column)
    order = {sanitize_column(c).lower(): n for n, c in
             enumerate(_dedup(c for columns in ((mapping or {}).get("tables") or {}).values() for c in columns))}
    return sorted(seen.values(), key=lambda c: (order.get(c.lower(), len(order)), c))


def _row(comp, columns, delivered):
    refs = delivered.get(comp["part_number"]) or {}
    row = {"IPN": comp["part_number"], "Value": comp.get("value") or comp["part_number"],
           "Description": comp["description"],
           "Symbols": refs.get("symbol") or "", "Footprints": refs.get("footprint") or "",
           "Manufacturer": comp["manufacturer"], "MPN": comp["part_number"], "Package": comp["package"],
           "Category": comp["category"], "Datasheet": comp.get("datasheet") or ""}
    if row["Datasheet"]:
        row.update(zip(ALTIUM_LINK_COLUMNS, ("Datasheet", row["Datasheet"])))
    if refs.get("altium_symbol"):
        row.update({"Library Ref": refs["altium_symbol"], "Library Path": ALTIUM_FILES[0]})
    if refs.get("altium_footprint"):
        row.update({"Footprint Ref": refs["altium_footprint"], "Footprint Path": ALTIUM_FILES[1]})
    for p in comp["parameters"]:
        column = sanitize_column(p["key"])
        if column in columns and column not in row:
            row[column] = p["value"]
    return row


def write_sqlite(path, components, columns, delivered, altium=False):
    """Write a new database: one table per category keyed by IPN, with Altium's link columns
    when `altium`. A table gets only the `columns` its own parts fill. Returns {table: those columns}."""
    tables = {}
    for comp in components:
        if comp["part_number"]:
            name = sanitize_table(comp["category"] or "") or "Uncategorized"
            tables.setdefault(name, []).append(_row(comp, set(columns), delivered))
    if os.path.exists(path):
        os.remove(path)
    conn, out = sqlite3.connect(path), {}
    try:
        cur = conn.cursor()
        for table, rows in sorted(tables.items()):
            out[table] = [c for c in columns if any(row.get(c) for row in rows)]
            all_columns = _dedup(STANDARD_COLUMNS + (ALTIUM_COLUMNS + ALTIUM_LINK_COLUMNS if altium else []) + out[table])
            definition = ", ".join(f'"{c}" TEXT' for c in all_columns)
            placeholders = ", ".join("?" for _ in all_columns)
            names = ", ".join(f'"{c}"' for c in all_columns)
            cur.execute(f'CREATE TABLE "{table}" ({definition}, PRIMARY KEY("{KEY_COLUMN}"))')
            cur.executemany(f'INSERT OR REPLACE INTO "{table}" ({names}) VALUES ({placeholders})',
                            [[row.get(c, "") for c in all_columns] for row in rows])
        conn.commit()
    finally:
        conn.close()
    return out


# ----- KiCad database library -----------------------------------------------------------

_COMMON_FIELDS = [
    ("Value", True, True, False), ("Manufacturer", False, True, True), ("MPN", False, True, True),
    ("Package", False, True, True), ("Category", False, True, True), ("Datasheet", False, False, False),
    ("ComponentUrl", False, False, False),
]


def _odbc_connection():
    system = platform.system()
    if system == "Darwin":
        driver = next((p for p in ("/opt/homebrew/lib/libsqlite3odbc.dylib", "/usr/local/lib/libsqlite3odbc.dylib")
                       if os.path.exists(p)), "SQLite3")
        return f"Driver={{{driver}}};Database=${{CWD}}/{SQLITE}"
    if system == "Windows":
        return f"Driver={{SQLite3 ODBC Driver}};Database=${{CWD}}/{SQLITE}"
    return f"Driver={{SQLite3}};Database=${{CWD}}/{SQLITE}"


def dbl_document(tables):
    """`tables`: {table: its parameter columns}, as write_sqlite returns."""
    libraries = []
    for table, columns in tables.items():
        fields = []
        for column, on_add, in_chooser, show_name in _COMMON_FIELDS:
            entry = {"column": column, "name": column, "visible_on_add": on_add, "visible_in_chooser": in_chooser}
            if show_name:
                entry["show_name"] = True
            fields.append(entry)
        fields += [{"column": c, "name": c.replace("_", " "), "visible_on_add": False,
                    "visible_in_chooser": False, "show_name": True} for c in columns]
        libraries.append({"name": table, "table": table, "key": KEY_COLUMN, "symbols": "Symbols",
                          "footprints": "Footprints", "fields": fields, "properties": {"description": "Description"}})
    return {"meta": {"version": 0}, "name": "datasheets.md library",
            "description": "Components synced from your datasheets.md workspace",
            "source": {"type": "odbc", "dsn": "", "username": "", "password": "", "timeout_seconds": 2,
                       "connection_string": _odbc_connection()},
            "globally_unique_keys": True, "libraries": libraries}


# ----- Altium database library -----------------------------------------------------------

def dblib_document(tables, sqlite_path):
    """datasheets.DbLib: Altium's INI-style database library over the SQLite file, through
    the SQLite3 ODBC driver. Each table is looked up by IPN; the Library/Footprint Ref and
    Path columns name the component in datasheets.SchLib and its footprint in datasheets.PcbLib.
    `tables`: {table: its parameter columns}, as write_sqlite returns."""
    lines = ["[OutputDatabaseLinkFile]", "Version=1.1", "[DatabaseLinks]",
             "ConnectionString=Provider=MSDASQL.1;Persist Security Info=False;"
             f'Extended Properties="DRIVER=SQLite3 ODBC Driver;Database={sqlite_path};"',
             "AddMode=3", "RemoveMode=1", "UpdateMode=2", "ViewMode=0", "LeftQuote=[", "RightQuote=]",
             "QuoteTableNames=1", "UseTableSchemaName=0", "DefaultColumnType=VARCHAR(255)",
             "LibraryDatabaseType=", "LibraryDatabasePath=", "DatabasePathRelative=0", "TopPanelCollapsed=0",
             "LibrarySearchPath=", "OrcadMultiValueDelimiter=,", "SearchSubDirectories=0", "SchemaName=",
             f"LastFocusedTable={next(iter(tables), '')}"]
    for n, table in enumerate(tables, 1):
        lines += [f"[Table{n}]", "SchemaName=", f"TableName={table}", "Enabled=True", "UserWhere=0",
                  f"UserWhereText=[{KEY_COLUMN}] = '{{{KEY_COLUMN}}}'"]
    # (column, Altium parameter, visible on add); [..] names are Altium's own component fields
    common = [(KEY_COLUMN, KEY_COLUMN, False), ("Description", "[Description]", False),
              *[(c, f"[{c}]", False) for c in ALTIUM_COLUMNS],
              *[(c, c, on_add) for c, on_add, _, _ in _COMMON_FIELDS],
              *[(c, c, False) for c in ALTIUM_LINK_COLUMNS]]
    n = 0
    for table, columns in tables.items():
        for column, parameter, on_add in common + [(c, c.replace("_", " "), False) for c in columns]:
            n += 1
            lines += [f"[FieldMap{n}]",
                      f"Options=FieldName={table}.{column}|TableNameOnly={table}|FieldNameOnly={column}"
                      f"|FieldType={0 if column == KEY_COLUMN else 1}|ParameterName={parameter}"
                      f"|VisibleOnAdd={on_add}|AddMode=0|RemoveMode=0|UpdateMode=0"]
    return "\r\n".join(lines) + "\r\n"


# ----- symbols and footprints -------------------------------------------------------------

def _symbol_blocks(text):
    """Each top-level `(symbol "..." ...)` s-expression, string-literal aware."""
    i, n = 0, len(text)
    while True:
        start = text.find("(symbol ", i)
        if start == -1:
            return
        depth, in_str, escaped, end = 0, False, False, None
        for j in range(start, n):
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    end = j + 1
                    break
        if end is None:
            return
        yield text[start:end]
        i = end


_SYMBOL_NAME = re.compile(r'\(symbol\s+"((?:[^"\\]|\\.)*)"')


def merge_symbols(parts):
    """One KiCad symbol library; a glyph shared by many parts (and its extends chain) is written once."""
    blocks, seen = [], set()
    for part in parts:
        for block in _symbol_blocks(part.get("kicad_sym") or ""):
            match = _SYMBOL_NAME.match(block)
            if match and match.group(1) not in seen:
                seen.add(match.group(1))
                blocks.append("  " + block)
    return ('(kicad_symbol_lib\n  (version 20241209)\n  (generator "datasheets.md")\n'
            '  (generator_version "9.0")\n' + "\n".join(blocks) + "\n)\n")


def _footprint_name(ref):
    return _SAFE.sub("_", ref.split(":", 1)[1]) if ref and ":" in ref else None


def ref_map(parts):
    """part_number -> {symbol, footprint} as `datasheets:<name>` refs, for the delivered parts."""
    out = {}
    for part in parts:
        if not part.get("part_number"):
            continue
        entry = {}
        if part.get("symbol_name"):
            entry["symbol"] = f"{LIB}:{part['symbol_name']}"
        footprint = _footprint_name(part.get("footprint_ref") or "")
        if footprint and part.get("kicad_mod"):
            entry["footprint"] = f"{LIB}:{footprint}"
        out[part["part_number"]] = entry
    return out


def _lib_tables():
    sym = ('(sym_lib_table\n  (version 7)\n'
           f'  (lib (name "{LIB}")(type "KiCad")(uri "${{KIPRJMOD}}/{LIB}.kicad_sym")(options "")'
           '(descr "datasheets.md generated symbols"))\n)\n')
    fp = ('(fp_lib_table\n  (version 7)\n'
          f'  (lib (name "{LIB}")(type "KiCad")(uri "${{KIPRJMOD}}/{LIB}.pretty")(options "")'
          '(descr "datasheets.md footprints"))\n)\n')
    return {"sym-lib-table": sym, "fp-lib-table": fp}


# ----- build ---------------------------------------------------------------------------------

def _archived(client, ecad, items, steps):
    """{target: bytes} of the missing `items`, from the export's archives of their parts: a file
    each would be a request each. What an archive does not bring is left to be downloaded."""
    targets, out = {}, {}
    for target, _, digest, entry, uuid in items:
        targets[f"{uuid}/{entry['name']}"] = target, digest
    uuids = sorted({item[4] for item in items})

    def fetch(some):
        try:
            data = client.get("/workspace/cad-library/files/", raw=True, retry_timeouts=False,
                              params={"ecad": ecad, "parts": ",".join(some), "archive": "zip"}).content
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return {name: archive.read(name) for name in archive.namelist() if name in targets}
        except (ApiError, zipfile.BadZipFile):
            return {}
    with ThreadPoolExecutor(2) as pool:
        for got in pool.map(fetch, [uuids[n:n + ARCHIVE_PARTS] for n in range(0, len(uuids), ARCHIVE_PARTS)]):
            for name, data in got.items():
                target, digest = targets[name]
                if hashlib.sha256(data).hexdigest() == digest:
                    out[target] = data
            steps(len(out))
    return out


def _cached_files(client, parts, suffixes, cache_dir, ecad=None, say=_quiet, label=""):
    """[{name: bytes}] per part: its `files` ending in `suffixes`, from the cache or the server.
    A file is kept, and downloaded, once by its sha256 (the manifest's `outputs`), or by the
    part's realization from a server that names none. The cache keeps only what this build used.
    With `ecad`, many missing files come in archives of their parts. Returns (files, how many
    were downloaded, how many were in the cache)."""
    def path(digest, name):
        return os.path.join(cache_dir, digest or "nohash", name)

    def on_disk(item):
        target, realization, digest, entry, _ = item
        return [p for p in (target, path(realization, entry["name"])) if os.path.exists(p)] if digest else []

    def load(item):
        target, _, _, entry, _ = item
        kept = on_disk(item)
        if kept:                    # the second: where dsmd up to 3.0.7 kept it
            with open(kept[0], "rb") as fh:
                data = fh.read()
        else:
            data = archived.get(target) or client.get(f"{client.server}{entry['url']}", raw=True).content
        if target not in kept:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(f"{target}.part", "wb") as fh:
                fh.write(data)
            os.replace(f"{target}.part", target)      # a stopped build leaves no half file to be taken for the whole
        return data, not kept

    wanted = []
    for part in parts:
        manifest = part.get("manifest") or {}
        realization = manifest.get("realization_hash") or ""
        sha = {output["name"]: output.get("sha256") for output in manifest.get("outputs") or []}
        wanted.append([(path(digest, entry["name"]), realization, digest, entry, part["uuid"])
                       for entry in part.get("files") or [] if entry["name"].lower().endswith(suffixes)
                       for digest in [sha.get(entry["name"]) or realization]])
    files = {item[0]: item for items in wanted for item in items}
    missing = [item for item in files.values() if not on_disk(item)]
    steps = Steps(say, f"library/ {label}", len(missing), every=10)
    archived = _archived(client, ecad, missing, steps) if ecad and len(missing) >= ARCHIVE_FROM else {}
    with ThreadPoolExecutor(DOWNLOADS) as pool:
        loaded, done = {}, len(archived)
        for target, got in zip(files, pool.map(load, files.values())):
            loaded[target] = got
            if got[1] and target not in archived:
                done += 1
                steps(done)
    keep = {os.path.dirname(p) for p in loaded}
    for name in os.listdir(cache_dir) if os.path.isdir(cache_dir) else []:
        if os.path.join(cache_dir, name) not in keep:
            shutil.rmtree(os.path.join(cache_dir, name), ignore_errors=True)
    fresh = sum(new for _, new in loaded.values())
    return [{item[3]["name"]: loaded[item[0]][0] for item in items} for items in wanted], fresh, len(loaded) - fresh


def _altium_files(client, parts, cache_dir, say):
    """[(schlib bytes or None, pcblib bytes or None)] per part."""
    files, fresh, kept = _cached_files(client, parts, (".schlib", ".pcblib"), cache_dir, ecad="altium", say=say,
                                       label="Altium files")
    if parts and not any(files):
        raise ApiError("the server sent no Altium files; it may not support Altium export yet")
    say(f"  library/ Altium files: {fresh} downloaded, {kept} unchanged")
    out = []
    for named in files:
        by_ext = {name.rsplit(".", 1)[1]: data for name, data in named.items()}
        out.append((by_ext.get("SchLib"), by_ext.get("PcbLib")))
    return out


def build_cadence(client, stage, cache_dir, components, say=print, delta=None):
    """library/cadence/ (`cadence.assemble`). Returns ({relpath: sha256}, symbols, footprints);
    the cells' many files are not in the hashes."""
    try:
        entries = cad_entries(client, cache_dir, "concept_hdl", delta, say)
    except ApiError as e:
        if e.status == 400:
            raise ApiError(NO_CADENCE, status=400) from e
        raise
    files, fresh, kept = _cached_files(client, entries, (".zip", ".step", ".stp"), os.path.join(cache_dir, "concept_hdl"),
                                       say=say, label="Cadence files")
    say(f"  library/ Cadence files: {fresh} downloaded, {kept} unchanged")
    rows = {c["part_number"]: {"VALUE": c.get("value") or c["part_number"], "DESCRIPTION": c["description"],
                               "MANUFACTURER": c["manufacturer"], "PACKAGE": c["package"], "CATEGORY": c["category"],
                               **{p["key"]: p["value"] for p in c["parameters"]}} for c in components}
    wanted, symbols, footprints, notes = cadence.assemble(entries, files, rows)
    for note in notes:
        say(f"  library/ {note}")
    hashes = {}
    for path, data in wanted.items():
        digest = stage.put(f"{cadence.FOLDER}/{path}", data)
        if not path.startswith(f"{cadence.LIB}/"):
            hashes[f"{cadence.FOLDER}/{path}"] = digest
    return hashes, symbols, footprints


def build_altium(client, stage, cache_dir, say=print, delta=None):
    # cache_dir: the build's cache; the Altium files are kept in its altium/, the entries in entries/
    """datasheets.SchLib + datasheets.PcbLib. Returns ({relpath: sha256}, symbols, footprints,
    {part_number: {altium_symbol, altium_footprint}})."""
    parts = cad_entries(client, cache_dir, "altium", delta, say)
    files = _altium_files(client, parts, os.path.join(cache_dir, "altium"), say)
    if not any(sch or pcb for sch, pcb in files):
        return {}, 0, 0, {}
    schlib, pcblib, notes, links = altium.merge(files)
    delivered = {part["part_number"]: {"altium_symbol": symbol, "altium_footprint": footprint}
                 for part, (symbol, footprint) in zip(parts, links) if part.get("part_number")}
    for note in notes:
        say(f"  library/ {note}")
    hashes = {name: stage.put(name, data) for name, data in zip(ALTIUM_FILES, (schlib, pcblib)) if data}
    return (hashes, sum(1 for sch, _ in files if sch), len(altium.footprint_names(pcblib)) if pcblib else 0,
            delivered)


def staging(out_dir, cache_dir):
    return Staged(out_dir, os.path.join(cache_dir, "staged"), (SQLITE,),
                  [name for names in OUTPUTS.values() for name in names])


def build(client, out_dir, *, components=(), formats=("kicad",), sqlite=True, cache_dir=None, delta=None,
          say=print):
    """Regenerate out_dir with the CAD `formats` (of CAD_FORMATS) and, with `sqlite`, the
    parameter database of `components` (read_component); a format not asked for is removed. `delta` (cad_entries) re-reads
    only the changed parts' CAD. Returns {"files": {relpath: sha256}, "components", "tables",
    "symbols", "footprints"} -- the hashes of the outputs, so `status` can tell when one was
    edited by hand. Raises LibraryInUse, with library/ as it was and the new one staged, when a
    program holds a file (`staging(...).swap()` tries again)."""
    kicad, altium, allegro = "kicad" in formats, "altium" in formats, "concept_hdl" in formats
    cache_dir = cache_dir or os.path.join(out_dir, ".cad-cache")
    for name, wanted in (("kicad", kicad), ("altium", altium), ("concept_hdl", allegro)):
        if not wanted:              # entries not kept up to date while a format is off
            shutil.rmtree(os.path.join(cache_dir, "entries", name), ignore_errors=True)
    stage = staging(out_dir, cache_dir)
    stage.reset()
    if not (kicad or altium or allegro or sqlite):
        stage.seal()
        stage.swap()
        return {"files": {}, "components": 0, "tables": 0, "symbols": 0, "footprints": 0}
    os.makedirs(out_dir, exist_ok=True)
    say("Building library/...")
    # the server's rows under the CAD mapping; the pulled part files on a server without them
    main = "kicad" if kicad or not (altium or allegro) else "altium" if altium else "concept_hdl"
    only = (delta or {}).get("only")
    fetched = fetch_rows(client, main, say, only=only)
    components, mapping = fetched if fetched is not None else (list(components), None)
    alt_components, alt_mapping, alt_sqlite = components, mapping, SQLITE
    if fetched is not None and kicad and altium:
        head = client.get("/workspace/cad-library/database/", params={"ecad": "altium", "limit": 1}).get("mapping")
        if (head or {}).get("id") != (mapping or {}).get("id"):
            (alt_components, alt_mapping), alt_sqlite = fetch_rows(client, "altium", say, only=only), ALTIUM_SQLITE
    parts = cad_entries(client, cache_dir, "kicad", delta, say) if kicad else []
    delivered = ref_map(parts) if kicad else {}
    columns = param_columns(components, mapping)
    hashes, symbols, footprints = {}, 0, 0

    def put(rel, text):
        return stage.put(rel, text.encode("utf-8"))

    if altium:
        written, altium_symbols, altium_footprints, links = build_altium(client, stage, cache_dir, say, delta)
        hashes.update(written)
        for part_number, entry in links.items():
            delivered.setdefault(part_number, {}).update(entry)
        say(f"library/ Altium: {altium_symbols} symbols in {ALTIUM_FILES[0]}, "
            f"{altium_footprints} footprints in {ALTIUM_FILES[1]}")
    tables = write_sqlite(stage.path(SQLITE), components, columns, delivered, altium=altium)
    alt_tables = tables if alt_sqlite == SQLITE else write_sqlite(
        stage.path(alt_sqlite), alt_components, param_columns(alt_components, alt_mapping), delivered,
        altium=True)
    if altium and hashes and sqlite:
        hashes[DBLIB] = put(DBLIB, dblib_document(alt_tables, os.path.abspath(os.path.join(out_dir, alt_sqlite))))
    if kicad:
        hashes[DBL] = put(DBL, json.dumps(dbl_document(tables), indent=4))
        if parts:
            hashes[f"{LIB}.kicad_sym"] = put(f"{LIB}.kicad_sym", merge_symbols(parts))
            symbols = sum(1 for p in parts if (p.get("kicad_sym") or "").strip())
        # a footprint names its 3D model `./<name>.step`: the STEP goes next to it
        models, fresh, _ = _cached_files(client, parts, (".step", ".stp"), os.path.join(cache_dir, "kicad"),
                                         say=say, label="3D models")
        for part, named in zip(parts, models):
            name = _footprint_name(part.get("footprint_ref") or "")
            if name and part.get("kicad_mod"):
                rel = f"{LIB}.pretty/{name}.kicad_mod"
                hashes[rel] = put(rel, part["kicad_mod"])
                for model, data in named.items():
                    hashes[f"{LIB}.pretty/{model}"] = stage.put(f"{LIB}.pretty/{model}", data)
        footprints = sum(1 for key in hashes if key.endswith(".kicad_mod"))
        step = sum(1 for key in hashes if key.lower().endswith((".step", ".stp")))
        say(f"  library/ 3D models: {step} ({fresh} downloaded)")
        for name, text in _lib_tables().items():
            hashes[name] = put(name, text)
    if altium:
        symbols, footprints = symbols or altium_symbols, footprints or altium_footprints
    if allegro:
        own = fetch_rows(client, "concept_hdl", say, only=only) if fetched is not None and main != "concept_hdl" else None
        written, cells, drawings = build_cadence(client, stage, cache_dir, own[0] if own else components, say, delta)
        hashes.update(written)
        say(f"library/ Cadence: {cells} symbols, {drawings} footprints, {cadence.PTF}")
        symbols, footprints = symbols or cells, footprints or drawings
    stage.seal()
    try:
        stage.swap()
    except LibraryInUse as exc:
        exc.files = hashes
        raise
    say(f"library/: {len(components)} parts in {len(tables)} tables, {symbols} symbols, {footprints} footprints")
    return {"files": hashes, "components": len(components), "tables": len(tables),
            "symbols": symbols, "footprints": footprints}


def edited(out_dir, hashes):
    """Generated text files whose content no longer matches what build() wrote."""
    changed = []
    for rel, digest in sorted((hashes or {}).items()):
        try:
            with open(os.path.join(out_dir, rel), "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() != digest:
                    changed.append(rel)
        except FileNotFoundError:
            changed.append(rel)
    return changed
