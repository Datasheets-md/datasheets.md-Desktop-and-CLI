"""packaging/check_release.py: a release never points users at a development server."""
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
AUTH = 'DEFAULT_SERVER = "https://api.datasheets.md"\n'


def check(*paths):
    return subprocess.run([sys.executable, str(ROOT / "packaging" / "check_release.py"), *map(str, paths)],
                          capture_output=True, text=True)


def test_this_source_is_clean():
    result = check(ROOT / "src", ROOT / "packaging", ROOT / "README.md", ROOT / "gui-package")
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("auth, clean", [
    (AUTH, True),
    (AUTH + "host = parts.netloc\n", True),
    ('DEFAULT_SERVER = "https://datasheets-dev-3.tail0.ts.net"\n', False),
    (AUTH + 'OTHER = "https://api-dev.datasheets.md"\n', False),
    ('DEFAULT_SERVER = "http://localhost:8100"\n', False),
])
def test_a_wheel_with_a_development_address_is_refused(tmp_path, auth, clean):
    wheel = tmp_path / "datasheets_md-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr("datasheets_md/auth.py", auth)
    assert (check(wheel).returncode == 0) is clean
