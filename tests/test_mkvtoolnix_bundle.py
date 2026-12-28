import hashlib
from io import BytesIO

import pytest

from scripts import setup_mkvtoolnix as setup


def test_export_tool_is_packaged():
    assert "mkvmerge.exe" in setup.TOOLS and "mkvmerge.exe" in setup.FILES


def test_download_and_recheck_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "CACHE", tmp_path)
    data = b"mock source"
    url, _ = setup.ARCHIVES[setup.SOURCE]
    monkeypatch.setitem(setup.ARCHIVES, setup.SOURCE, (url, hashlib.sha256(data).hexdigest()))
    requests = []

    def download(request, **kwargs):
        requests.append(request.full_url)
        return BytesIO(data)

    monkeypatch.setattr(setup.urllib.request, "urlopen", download)
    path = setup.fetch(setup.SOURCE)
    assert path.read_bytes() == data
    assert setup.fetch(setup.SOURCE) == path
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        setup.fetch(setup.SOURCE)
    assert requests == [url]


def test_corrupt_download_is_not_staged(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "CACHE", tmp_path)
    monkeypatch.setattr(setup.urllib.request, "urlopen", lambda *a, **kw: BytesIO(b"bad"))
    with pytest.raises(ValueError, match="SHA-256"):
        setup.stage(tmp_path / "distribution")
    assert not list(tmp_path.iterdir())
