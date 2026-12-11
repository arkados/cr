#!/usr/bin/env python3
"""Import ONE prehraj.to upload as a film that has NO IMDb / TMDB id.

Every other importer keys films on `imdb_id` or `tmdb_id`. Obscure uploads
(fan films, AI-generated features, regional productions) have neither, so they
could never reach the site. This script is the manual, ID-less path:

  * metadata comes from the prehraj.to page itself (title, duration, thumbnail)
    plus optional CLI overrides (--title, --year, --description, --genre ...);
  * the film row is inserted with imdb_id = NULL and tmdb_id = NULL
    (both columns are nullable, the unique indexes are partial);
  * idempotency key is the prehraj.to upload id — re-running re-attaches the
    upload to the SAME film instead of creating a duplicate;
  * the upload is written to `film_prehrajto_uploads` and `video_sources`
    (dual-write); DB triggers recompute the rollup columns on `films`;
  * the 16:9 thumbnail is composed onto a blurred 2:3 poster and pushed to R2;
  * `added_at = now()` so the film lands at the top of "recently added".

Never DELETEs, never UPDATEs unrelated films. --dry-run rolls back.

Usage (on the VPS, env from /opt/cr/.env):
  python3 scripts/import-prehrajto-manual-film.py \\
      --url https://prehraj.to/<slug>/<upload_id> \\
      --title "Earth Fall 2763" --genre sci-fi --lang-class CZ_DUB \\
      --covers-dir /app/data/movies/covers-webp [--dry-run]
"""

from __future__ import annotations

import argparse
import html
import io
import logging
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))

_UPLOAD_URL_RE = re.compile(
    r"^https?://(?:www\.)?prehraj\.to/([^/?#]+)/([a-f0-9]{13,16})/?(?:[?#].*)?$")
_DURATION_RE = re.compile(r'itemprop="duration"\s+content="(\d+):(\d{2}):(\d{2})"')
_OG_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_OG_IMAGE_RE = re.compile(r'<meta property="og:image" content="([^"]*)"')
_PAGE_TITLE_SUFFIX_RE = re.compile(r"\s*-\s*online ke zhlédnutí a stažení.*$", re.I)
_FILE_EXT_RE = re.compile(r"\.(mp4|mkv|avi|webm|mov)$", re.I)
_QUALITY_RE = re.compile(r"\b(2160|1440|1080|720|480)p\b", re.I)

LANG_CLASSES = ("CZ_DUB", "CZ_NATIVE", "CZ_SUB", "SK_DUB", "SK_SUB", "EN", "UNKNOWN")

log = logging.getLogger("prehrajto-manual-film")


def parse_upload_url(url: str) -> tuple[str, str]:
    """Return (url_slug, upload_id) or raise ValueError."""
    m = _UPLOAD_URL_RE.match(url.strip())
    if not m:
        raise ValueError(f"not a prehraj.to upload URL: {url!r}")
    return m.group(1), m.group(2)


def slugify(text: str) -> str:
    """ASCII-folded slug — same rules as the other importers."""
    s = unicodedata.normalize("NFKD", text or "")
    s = s.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def parse_page(page_html: str) -> dict:
    """Extract raw upload title, duration (s) and thumbnail from the page."""
    title = None
    m = _OG_TITLE_RE.search(page_html)
    if m:
        title = _PAGE_TITLE_SUFFIX_RE.sub("", html.unescape(m.group(1))).strip()
    duration = None
    m = _DURATION_RE.search(page_html)
    if m:
        h, mi, s = (int(x) for x in m.groups())
        duration = h * 3600 + mi * 60 + s
    image = None
    m = _OG_IMAGE_RE.search(page_html)
    if m:
        image = html.unescape(m.group(1))
    return {"upload_title": title, "duration_sec": duration, "image_url": image}


def clean_title(upload_title: str) -> str:
    """Best-effort human title from a raw upload name.

    "EARTH FALL 2763 | Full Movie | Epic ... .1440p CZ Dabing.mp4" -> "EARTH FALL 2763".
    Only the part before the first '|' is kept; extension is dropped.
    """
    t = _FILE_EXT_RE.sub("", upload_title or "").strip()
    t = t.split("|")[0].strip()
    return t or (upload_title or "").strip()


def resolution_hint(upload_title: str) -> Optional[str]:
    m = _QUALITY_RE.search(upload_title or "")
    return f"{m.group(1)}p" if m else None


def compose_poster(img, size=(780, 1170)):
    """Fit a landscape frame onto a blurred 2:3 poster canvas (Pillow image in/out)."""
    from PIL import Image, ImageFilter

    w, h = size
    img = img.convert("RGB")
    bg = img.copy()
    scale = max(w / bg.width, h / bg.height)
    bg = bg.resize((max(w, round(bg.width * scale)), max(h, round(bg.height * scale))),
                   Image.LANCZOS)
    left, top = (bg.width - w) // 2, (bg.height - h) // 2
    bg = bg.crop((left, top, left + w, top + h)).filter(ImageFilter.GaussianBlur(24))
    fg = img.copy()
    fg.thumbnail((w, h), Image.LANCZOS)
    bg.paste(fg, ((w - fg.width) // 2, (h - fg.height) // 2))
    return bg


def build_description(title: str, genre_label: str, lang_class: str,
                      duration_sec: Optional[int]) -> str:
    """Neutral factual description — never invents a plot."""
    lang = {"CZ_DUB": "s českým dabingem", "CZ_NATIVE": "v češtině",
            "CZ_SUB": "s českými titulky", "SK_DUB": "se slovenským dabingem",
            "SK_SUB": "se slovenskými titulky", "EN": "v angličtině"}.get(lang_class, "")
    parts = [f"{title} je film ({genre_label}) ke zhlédnutí online"
             + (f" {lang}" if lang else "") + "."]
    if duration_sec:
        parts.append(f"Délka filmu je přibližně {duration_sec // 60} minut.")
    parts.append("Film nemá záznam v databázích IMDb ani TMDB; "
                 "přehrávání zajišťuje zdroj Přehraj.to.")
    return " ".join(parts)


def _slug_taken(cur, slug: str) -> bool:
    cur.execute("SELECT 1 FROM films WHERE slug = %s UNION ALL "
                "SELECT 1 FROM genres WHERE slug = %s LIMIT 1", (slug, slug))
    return cur.fetchone() is not None


def unique_slug(cur, base: str, year: Optional[int]) -> str:
    base = base or "film"
    if not _slug_taken(cur, base):
        return base
    if year and not _slug_taken(cur, f"{base}-{year}"):
        return f"{base}-{year}"
    n = 2
    while _slug_taken(cur, f"{base}-{n}"):
        n += 1
    return f"{base}-{n}"


def find_existing_film(cur, upload_id: str) -> Optional[int]:
    cur.execute("SELECT film_id FROM film_prehrajto_uploads WHERE upload_id = %s "
                "UNION SELECT film_id FROM video_sources "
                "WHERE external_id = %s AND film_id IS NOT NULL LIMIT 1",
                (upload_id, upload_id))
    row = cur.fetchone()
    return row[0] if row else None


def import_film(cur, *, url: str, title: str, year: Optional[int],
                description: str, genre_slug: str, lang_class: str,
                duration_sec: Optional[int], upload_title: str,
                original_title: Optional[str] = None) -> tuple[int, bool]:
    """Insert (or re-attach to) the film. Returns (film_id, created)."""
    from video_sources_helper import dual_write_prehrajto_upload, get_provider_ids

    _, upload_id = parse_upload_url(url)
    film_id = find_existing_film(cur, upload_id)
    created = film_id is None
    if created:
        slug = unique_slug(cur, slugify(title), year)
        runtime = round(duration_sec / 60) if duration_sec else None
        cur.execute(
            """INSERT INTO films (title, original_title, slug, year, description,
                                  runtime_min, added_at)
               VALUES (%s, %s, %s, %s, %s, %s, now()) RETURNING id""",
            (title, original_title, slug, year, description, runtime))
        film_id = cur.fetchone()[0]
        cur.execute("SELECT id FROM genres WHERE slug = %s", (genre_slug,))
        g = cur.fetchone()
        if g:
            cur.execute("INSERT INTO film_genres (film_id, genre_id) VALUES (%s, %s) "
                        "ON CONFLICT DO NOTHING", (film_id, g[0]))
        else:
            log.warning("genre %r not found — film has no genre", genre_slug)

    hint = resolution_hint(upload_title)
    cur.execute(
        """INSERT INTO film_prehrajto_uploads
               (film_id, upload_id, url, title, duration_sec, lang_class,
                resolution_hint, last_seen_at, is_alive)
           VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), TRUE)
           ON CONFLICT (upload_id) DO UPDATE SET
               last_seen_at = NOW(), is_alive = TRUE
           WHERE film_prehrajto_uploads.film_id = EXCLUDED.film_id""",
        (film_id, upload_id, url, upload_title, duration_sec, lang_class, hint))
    dual_write_prehrajto_upload(
        cur, providers=get_provider_ids(cur), film_id=film_id,
        upload_row={"upload_id": upload_id, "url": url, "title": upload_title,
                    "duration_sec": duration_sec, "lang_class": lang_class,
                    "resolution_hint": hint, "is_alive": True},
        primary_upload_id=upload_id)
    return film_id, created


def make_cover(image_url: Optional[str], film_id: int, covers_dir: Path,
               image_file: Optional[str] = None) -> bool:
    import requests
    from PIL import Image
    from auto_import.cover_downloader import _cover_paths, _push_cover_to_r2

    if image_file:
        data = Path(image_file).read_bytes()
    else:
        r = requests.get(image_url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200 or len(r.content) < 500:
            log.warning("thumbnail fetch failed (HTTP %s)", r.status_code)
            return False
        data = r.content
    poster = compose_poster(Image.open(io.BytesIO(data)))
    small_path, large_path = _cover_paths(covers_dir, film_id)
    poster.save(large_path, "WEBP", quality=85, method=6)
    small = poster.copy()
    small.thumbnail((200, 300), Image.LANCZOS)
    small.save(small_path, "WEBP", quality=85, method=6)
    _push_cover_to_r2(covers_dir, film_id)
    return True


def fetch_page(url: str) -> str:
    import requests
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return r.text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--title")
    ap.add_argument("--original-title")
    ap.add_argument("--year", type=int)
    ap.add_argument("--description")
    ap.add_argument("--genre", default="sci-fi", help="genres.slug")
    ap.add_argument("--genre-label", default="Sci-Fi")
    ap.add_argument("--lang-class", default="UNKNOWN", choices=LANG_CLASSES)
    ap.add_argument("--covers-dir", default="data/movies/covers-webp")
    ap.add_argument("--page-file", help="saved prehraj.to page HTML (use when the "
                    "server IP is blocked by prehraj.to)")
    ap.add_argument("--image-file", help="local thumbnail instead of downloading")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    import psycopg2
    parse_upload_url(args.url)
    page = parse_page(Path(args.page_file).read_text(encoding="utf-8")
                      if args.page_file else fetch_page(args.url))
    upload_title = page["upload_title"] or args.title or args.url
    title = args.title or clean_title(upload_title)
    description = args.description or build_description(
        title, args.genre_label, args.lang_class, page["duration_sec"])

    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        with conn, conn.cursor() as cur:
            film_id, created = import_film(
                cur, url=args.url, title=title, year=args.year,
                description=description, genre_slug=args.genre,
                lang_class=args.lang_class, duration_sec=page["duration_sec"],
                upload_title=upload_title, original_title=args.original_title)
            cur.execute("SELECT slug FROM films WHERE id = %s", (film_id,))
            slug = cur.fetchone()[0]
            log.info("film id=%d slug=%s created=%s", film_id, slug, created)
            if args.dry_run:
                conn.rollback()
                log.info("dry-run: rolled back")
                return 0
        if page["image_url"] or args.image_file:
            make_cover(page["image_url"], film_id, Path(args.covers_dir),
                       args.image_file)
        print(f"https://ceskarepublika.wiki/filmy-online/{slug}/")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
