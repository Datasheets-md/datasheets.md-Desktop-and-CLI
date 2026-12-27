"""`dsmd changelog`: the server's releases, in and outside a working copy."""
import json

import pytest

from datasheets_md import __version__, cli, sync
from datasheets_md.http import ApiError


class Server:
    log = {"app_version": "1.2.34", "releases": [{"version": "1.2.34", "date": "2026-12-27", "changes": ["One", "Two"]}]}

    def get(self, path, params=None):
        assert path == "/changelog/"
        self.params = params
        return self.log


def test_the_releases_are_listed_and_since_is_passed_on(tmp_path, monkeypatch, capsys):
    server = Server()
    monkeypatch.setattr(cli, "_client", lambda *_: server)
    assert cli.main(["-C", str(tmp_path), "changelog"]) == 0
    assert capsys.readouterr().out == (f"The server runs 1.2.34, this is dsmd {__version__}\n\n"
                                       "1.2.34  2026-12-27\n  - One\n  - Two\n")
    assert server.params is None
    assert cli.main(["-C", str(tmp_path), "--json", "changelog", "--since", "1.2.33"]) == 0
    assert json.loads(capsys.readouterr().out) == {**server.log, "dsmd": __version__}
    assert server.params == {"since": "1.2.33"}


def test_a_server_without_a_changelog_says_so():
    class Old:
        def get(self, *_, **__):
            raise ApiError("not found", 404)
    with pytest.raises(ApiError, match="has no changelog yet"):
        sync.changelog(Old())
