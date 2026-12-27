"""library/ is replaced while a CAD tool has it open: a build writes its files to a
staging folder (in .dsmd/), then `swap` puts the changed ones in place, all of them or none.

Windows neither deletes nor replaces a file another program holds. The SQLite database is
held for as long as the CAD tool runs, so its content is replaced inside the file (SQLite's
backup, one transaction). The other files are read and closed: a held one is retried for WAIT
seconds. When one stays held the previous library is put back and the staged one is kept, so
`swap` can be called again without asking the server.
"""
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import time

from .http import ApiError

WAIT = 10       # seconds a file in use is retried
PLAN = "staged.json"


class LibraryInUse(ApiError):
    def __init__(self, name):
        super().__init__(f"{name} is in use by another program, such as your CAD tool")
        self.name = name
        self.files = {}     # what library.build() would have returned as "files"


def _retry(action, name, until):
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= until:
                raise LibraryInUse(name) from None
            time.sleep(0.2)


def _copy_database(source, target, name, until):
    """The content of the database `source` into `target`, in place and in one transaction."""
    def waited(*_):
        if time.monotonic() >= until:
            raise LibraryInUse(name)

    with (contextlib.closing(sqlite3.connect(source)) as src,
          contextlib.closing(sqlite3.connect(target, timeout=0)) as dst):
        src.backup(dst, progress=lambda status, *_: status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and waited(),
                   sleep=0.1)


def _dump(path, wait):
    with contextlib.closing(sqlite3.connect(path, timeout=wait)) as conn:
        return list(conn.iterdump())


class Staged:
    def __init__(self, out_dir, folder, kept, outputs):
        """`outputs`: the files and folders ("/") of library/ a build may write, and removes when
        it no longer writes them; `kept`: files it may write and never removes."""
        self.out_dir, self.folder, self.kept, self.outputs = out_dir, folder, kept, outputs
        self.new, self.old = os.path.join(folder, "new"), os.path.join(folder, "old")
        self.wanted = set()

    def reset(self):
        shutil.rmtree(self.folder, ignore_errors=True)
        os.makedirs(self.new, exist_ok=True)

    def put(self, rel, data):
        """Stage a file, unless library/ has it with this content. Returns its sha256."""
        try:
            with open(os.path.join(self.out_dir, rel), "rb") as fh:
                same = fh.read() == data
        except OSError:
            same = False
        path = self.path(rel)
        if not same:
            with open(path, "wb") as fh:
                fh.write(data)
        elif os.path.exists(path):      # staged before with other content: the last one counts
            os.remove(path)
        return hashlib.sha256(data).hexdigest()

    def path(self, rel):
        """Where to write the staged `rel`."""
        if rel not in self.kept and not any(rel == name or name.endswith("/") and rel.startswith(name)
                                            for name in self.outputs):
            raise ValueError(f"{rel} is not a listed output of the library")
        self.wanted.add(rel.casefold())     # Windows: another case is the same file
        path = os.path.join(self.new, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def seal(self):
        """The build is complete; the outputs in library/ that were not staged go."""
        found = []
        for name in self.outputs:
            top = os.path.join(self.out_dir, name)
            if name.endswith("/"):
                found += [os.path.relpath(os.path.join(base, file), self.out_dir).replace(os.sep, "/")
                          for base, _, files in os.walk(top) for file in files
                          if not file.lower().endswith("lck")]      # an open tool's own lock file
            elif os.path.exists(top):
                found.append(name)
        with open(os.path.join(self.folder, PLAN), "w", encoding="utf-8") as fh:
            json.dump({"stale": sorted(rel for rel in found if rel.casefold() not in self.wanted)}, fh)

    def swap(self, wait=None):
        """Put the staged library in place. False when none is staged; LibraryInUse when a file
        stays held, with library/ as it was."""
        try:
            with open(os.path.join(self.folder, PLAN), encoding="utf-8") as fh:
                stale = json.load(fh)["stale"]
        except FileNotFoundError:
            return False
        until = time.monotonic() + (WAIT if wait is None else wait)
        shutil.rmtree(self.old, ignore_errors=True)
        names = [os.path.relpath(os.path.join(base, name), self.new).replace(os.sep, "/")
                 for base, _, files in os.walk(self.new) for name in files]
        done = []
        try:
            for rel in sorted(names, key=lambda rel: (not rel.endswith(".sqlite"), rel)):
                if self._place(rel, until):
                    done.append(rel)
        except BaseException:
            for rel in reversed(done):
                with contextlib.suppress(OSError, sqlite3.Error, LibraryInUse):
                    self._undo(rel, time.monotonic() + WAIT)
            raise
        for rel in stale:               # one that is still held goes with the next build
            path = os.path.join(self.out_dir, rel)
            with contextlib.suppress(OSError):
                os.remove(path)
                while (path := os.path.dirname(path)) != self.out_dir:
                    os.rmdir(path)      # refuses a folder that is not empty
        shutil.rmtree(self.folder, ignore_errors=True)
        return True

    def _place(self, rel, until):
        """Returns whether library/ changed."""
        new, old, target = (os.path.join(top, rel) for top in (self.new, self.old, self.out_dir))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.makedirs(os.path.dirname(old), exist_ok=True)
        if rel.endswith(".sqlite") and os.path.exists(target):
            try:
                if _dump(target, max(until - time.monotonic(), 0)) == _dump(new, 0):
                    return False
                _copy_database(target, old, rel, until)
                _copy_database(new, target, rel, until)
                return True
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise LibraryInUse(rel) from None
                raise
            except sqlite3.DatabaseError:
                pass                    # not a database (any more): replaced as a file
        if os.path.exists(target):
            _retry(lambda: shutil.copy2(target, old), rel, until)
        _retry(lambda: os.replace(new, target), rel, until)
        return True

    def _undo(self, rel, until):
        new, old, target = (os.path.join(top, rel) for top in (self.new, self.old, self.out_dir))
        if os.path.exists(new):         # a database: copied, not moved
            _copy_database(old, target, rel, until)
            return
        _retry(lambda: shutil.copy2(target, new), rel, until)
        _retry(lambda: os.replace(old, target) if os.path.exists(old) else os.remove(target), rel, until)
