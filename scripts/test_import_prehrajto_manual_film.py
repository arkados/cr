"""Regression tests for scripts/import-prehrajto-manual-film.py (ID-less import).

Run from repo root: python3 -m pytest scripts/test_import_prehrajto_manual_film.py
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_P = Path(__file__).parent / "import-prehrajto-manual-film.py"
sys.path.insert(0, str(_P.parent))
_spec = importlib.util.spec_from_file_location("manual_film", _P)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

URL = ("https://prehraj.to/earth-fall-2763-full-movie-epic-sci-fi-adventure-"
       "complete-story-1440p-cz-dabing-mp4/5e28ce41c7887c62")
RAW = ("EARTH FALL 2763 | Full Movie | Epic Sci-Fi Adventure (Complete Story)"
       ".1440p CZ Dabing.mp4")
PAGE = f"""<meta property="og:title" content="{RAW} - online ke zhlédnutí a stažení - Přehraj.to">
<meta property="og:image" content="https://thumb.prehrajto.cz/5/e/2/8/c/e/5e28ce41c7887c62/index/1.jpg">
<meta itemprop="duration" content="01:51:25" />"""


def test_parse_url():
    assert m.parse_upload_url(URL)[1] == "5e28ce41c7887c62"
    with pytest.raises(ValueError):
        m.parse_upload_url("https://example.com/x/5e28ce41c7887c62")


def test_parse_page_and_title():
    p = m.parse_page(PAGE)
    assert p["upload_title"] == RAW
    assert p["duration_sec"] == 6685
    assert p["image_url"].endswith("/index/1.jpg")
    assert m.clean_title(RAW) == "EARTH FALL 2763"
    assert m.resolution_hint(RAW) == "1440p"
    assert m.slugify("Earth Fall 2763") == "earth-fall-2763"


def test_description_is_factual_and_mentions_no_ids():
    d = m.build_description("Earth Fall 2763", "Sci-Fi", "CZ_DUB", 6685)
    assert "českým dabingem" in d and "111 minut" in d and "Přehraj.to" in d


def test_compose_poster_is_portrait():
    from PIL import Image
    out = m.compose_poster(Image.new("RGB", (1280, 720), "red"))
    assert out.size == (780, 1170)


class FakeCur:
    """Records SQL; emulates an empty DB (no existing film)."""
    def __init__(self, existing=None):
        self.sql, self._next, self.existing = [], None, existing

    def execute(self, q, params=None):
        self.sql.append((" ".join(q.split()), params))
        q0 = " ".join(q.split())
        if "FROM film_prehrajto_uploads WHERE upload_id" in q0:
            self._next = (self.existing,) if self.existing else None
        elif q0.startswith("SELECT 1 FROM films"):
            self._next = None
        elif "INSERT INTO films" in q0:
            self._next = (777,)
        elif q0.startswith("SELECT id FROM genres"):
            self._next = (5,)
        else:
            self._next = None

    def fetchone(self):
        return self._next


def test_import_inserts_film_without_imdb_or_tmdb(monkeypatch):
    calls = []
    import video_sources_helper as h
    monkeypatch.setattr(h, "get_provider_ids", lambda cur: {"prehrajto": 2})
    monkeypatch.setattr(h, "dual_write_prehrajto_upload",
                        lambda cur, **kw: calls.append(kw))
    cur = FakeCur()
    fid, created = m.import_film(
        cur, url=URL, title="Earth Fall 2763", year=None, description="d",
        genre_slug="sci-fi", lang_class="CZ_DUB", duration_sec=6685,
        upload_title=RAW)
    assert (fid, created) == (777, True)
    ins = next(s for s in cur.sql if "INSERT INTO films" in s[0])
    assert "imdb_id" not in ins[0] and "tmdb_id" not in ins[0]
    assert ins[1][2] == "earth-fall-2763" and ins[1][5] == 111
    assert calls and calls[0]["primary_upload_id"] == "5e28ce41c7887c62"


def test_import_is_idempotent_on_upload_id(monkeypatch):
    import video_sources_helper as h
    monkeypatch.setattr(h, "get_provider_ids", lambda cur: {"prehrajto": 2})
    monkeypatch.setattr(h, "dual_write_prehrajto_upload", lambda cur, **kw: None)
    cur = FakeCur(existing=42)
    fid, created = m.import_film(
        cur, url=URL, title="X", year=None, description="d",
        genre_slug="sci-fi", lang_class="CZ_DUB", duration_sec=None,
        upload_title=RAW)
    assert (fid, created) == (42, False)
    assert not any("INSERT INTO films" in s[0] for s in cur.sql)
