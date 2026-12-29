"""Refuse a release that would send users to a development server.

  python packaging/check_release.py PATH...     folders, wheels, sdists, plain files

Fails on a development address in any file, and on a wheel or folder whose
auth.py does not default to production.
"""
import re
import sys
import tarfile
import zipfile
from pathlib import Path

PRODUCTION = b'DEFAULT_SERVER = "https://api.datasheets.md"'
DEVELOPMENT = re.compile(rb"[\w.-]*(?:\.ts\.net\b|datasheets-dev|\bdev\d*\.datasheets\.md)[\w.-]*", re.I)
SKIP = {"__pycache__", "tests", "Output"}


def files(path):
    """(name, content) of every file in a folder, a wheel or an sdist, or of the one file."""
    path = Path(path)
    if path.is_dir():
        for p in sorted(path.rglob("*")):
            if p.is_file() and not SKIP & set(p.relative_to(path).parts):
                yield str(p), p.read_bytes()
    elif path.suffix == ".whl":
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                yield f"{path.name}:{name}", z.read(name)
    elif path.name.endswith(".tar.gz"):
        with tarfile.open(path) as t:
            for m in t.getmembers():
                if m.isfile() and not SKIP & set(Path(m.name).parts):
                    yield f"{path.name}:{m.name}", t.extractfile(m).read()
    else:
        yield str(path), path.read_bytes()


def problems(path):
    found = []
    for name, content in files(path):
        if Path(name).name == Path(__file__).name:
            continue                            # its own patterns
        found += [f"{name}: development address {m.group().decode()}" for m in DEVELOPMENT.finditer(content)]
        if name.endswith("datasheets_md/auth.py") and PRODUCTION not in content:
            found.append(f"{name}: does not default to {PRODUCTION.decode()}")
    return found


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("nothing to check")
    bad = [p for path in sys.argv[1:] for p in problems(path)]
    print("\n".join(bad) or f"No development address in {', '.join(sys.argv[1:])}")
    sys.exit(bool(bad))
