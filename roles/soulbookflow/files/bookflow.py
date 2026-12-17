#!/usr/bin/env python3
"""bookflow: finish what Shelfmark starts, so new books need no hands.

Every cycle it presses the two buttons that otherwise wait for a person:

1. Grimmory -> Bookdrop -> Finalize. Each file is traced back to the Shelfmark
   request that downloaded it (Shelfmark records the file's MD5; arrival time is
   the fallback), and imported with Hardcover's metadata for that request -- the
   book Heather actually asked for -- instead of a provider search on the file's
   own, often junk, tags. Imported books are then locked.
   Before importing, the file's contents are checked against the request. A file
   that looks like a different book, a box set, or a book already in the library
   stays in Bookdrop for a person to look at.
2. Audiobookshelf -> Match (Audible) on newly added items that have no ASIN, carry
   a title that differs from the request, or were matched to another language.
   bookflow searches Audible through ABS with the clean Hardcover title from the
   Shelfmark request, picks the edition itself (ABS_LANGUAGE, same narrator,
   closest running time) and matches by that ASIN. Whether matched data overrides
   existing details follows ABS's "Prefer matched metadata" setting.

`--backfill` applies the same Hardcover metadata to unlocked books already in the
Grimmory library (dry run unless `--apply`).

BookBridge then pairs the clean titles on its own scan. Standard library only.
"""

import argparse
import hashlib
import html
import json
import os
import posixpath
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

GRIMMORY_URL = os.environ.get("GRIMMORY_URL", "http://grimmory:6060").rstrip("/")
GRIMMORY_USERNAME = os.environ.get("GRIMMORY_USERNAME", "")
GRIMMORY_PASSWORD = os.environ.get("GRIMMORY_PASSWORD", "")
GRIMMORY_LIBRARY_ID = int(os.environ.get("GRIMMORY_LIBRARY_ID", "0") or 0)
GRIMMORY_PATH_ID = int(os.environ.get("GRIMMORY_PATH_ID", "0") or 0)
GRIMMORY_LOCK = os.environ.get("GRIMMORY_LOCK", "true").lower() in ("1", "true", "yes")
MATCH_WINDOW_SECONDS = float(os.environ.get("MATCH_WINDOW_SECONDS", "300"))

ABS_URL = os.environ.get("ABS_URL", "http://audiobookshelf:80").rstrip("/")
ABS_API_KEY = os.environ.get("ABS_API_KEY", "")
ABS_LIBRARY_ID = os.environ.get("ABS_LIBRARY_ID", "")
ABS_NEW_DAYS = float(os.environ.get("ABS_NEW_DAYS", "14"))
ABS_MAX_ATTEMPTS = int(os.environ.get("ABS_MAX_ATTEMPTS", "3"))
ABS_RETRY_HOURS = float(os.environ.get("ABS_RETRY_HOURS", "24"))
ABS_LANGUAGE = os.environ.get("ABS_LANGUAGE", "English")

SHELFMARK_DB = os.environ.get("SHELFMARK_DB", "/shelfmark/users.db")
HARDCOVER_URL = "https://api.hardcover.app/v1/graphql"
STATE_FILE = os.environ.get("STATE_FILE", "/app/state.json")
INTERVAL_MINUTES = float(os.environ.get("INTERVAL_MINUTES", "30"))
HC_PING_URL = os.environ.get("HC_PING_URL", "").rstrip("/")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() in ("1", "true", "yes")


def log(msg):
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def http(method, url, *, token=None, body=None, timeout=60, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "bookflow")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def parse_ts(value):
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --- text matching ----------------------------------------------------------

BUNDLE_RE = re.compile(
    r"\b(box(ed)? ?set|collection|omnibus|anthology|trilogy|quartet|select editions|"
    r"complete (series|saga|novels)|books? \d+ ?(-|to|and) ?\d+|\d+ ?books? in ?1|\d+-book)\b"
)


def _words(text):
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ").replace("'", "")
    return re.findall(r"[a-z0-9]+", text)


def _latin(text):
    """True when every letter is Latin script (accents are fine)."""
    return all(unicodedata.name(ch, "").startswith("LATIN") for ch in str(text or "") if ch.isalpha())


def _phrase(text):
    w = _words(text)
    while w and w[0] in ("the", "a", "an"):
        w = w[1:]
    return w


def _contains(hay, needle):
    n = len(needle)
    return n > 0 and any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def main_title(req):
    title, sub = req["title"].strip(), req["subtitle"].strip()
    if sub and title != sub and title.endswith(sub):
        title = title[: -len(sub)].rstrip(" :-") or title
    return title


def title_phrases(req):
    """The request's title in the forms a file might carry it, longest first."""
    t = main_title(req)
    forms = {t, t.split(":")[0], re.split(r",? or ", t)[0], re.split(r"\s[\(\[]", t)[0]}
    phrases = {tuple(_phrase(f)) for f in forms}
    return sorted((list(p) for p in phrases if p), key=len, reverse=True)


def surname(author):
    author = str(author or "")
    if "," in author:  # "Todd, Anna" / "Slaughter,Karin"
        author = author.split(",")[0]
    w = _words(author)
    return w[-1] if w else ""


SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into", "nor", "of",
               "on", "or", "over", "the", "to", "upon", "vs", "with"}
# only these get lowered when a provider capitalized them; prepositions can be
# part of the phrase ("Dream On", "When You Wish Upon a Star")
LOWER_WORDS = {"a", "an", "and", "the", "of", "or", "nor"}


def title_case(title):
    """Fix provider casing ("The wedding", "The Blood Of Olympus") without touching
    deliberate capitals (words with inner caps stay as they are)."""
    out, start = [], True
    for word in title.split(" "):
        core = word.lstrip("\"'(“‘")
        if core:
            low = core.lower()
            if not start and low in LOWER_WORDS and core[:1].isupper() and (len(core) == 1 or core[1:].islower()):
                word = word[: len(word) - len(core)] + low
            elif core.islower() and (start or low not in SMALL_WORDS):
                word = word[: len(word) - len(core)] + core[:1].upper() + core[1:]
        out.append(word)
        start = word.endswith(":") or word.endswith("—")
    return " ".join(out)


def tidy_author(name):
    """One spelling per author: "P. C. Cast" and "P.C. Cast" -> "P.C. Cast"."""
    name = " ".join(str(name).split())
    return re.sub(r"\b([A-Z])\.\s+(?=[A-Z]\.)", r"\1.", name)


def pick_title(hc_title, other_title):
    """Hardcover sometimes folds a subtitle or alternative title into the title
    ("It's a Prank: A Sweet YA Romance", "The Hobbit, or There and Back Again").
    When the other source agrees on the short form, use that."""
    if not other_title:
        return hc_title
    others = {tuple(_phrase(v)) for v in (other_title, re.split(r"\s[\(\[]", other_title)[0])}
    for head in (hc_title.split(":")[0], re.split(r",? or ", hc_title)[0]):
        head = head.strip()
        if head != hc_title and _phrase(head) and tuple(_phrase(head)) in others:
            return head
    return hc_title


def _in_title(candidate_words, phrase):
    """Phrase appears in a title candidate, also with spaces ignored
    ("The Girl WithThe Make-Believe Husband")."""
    if _contains(candidate_words, phrase):
        return True
    joined = "".join(phrase)
    return (len(phrase) >= 2 or len(joined) >= 6) and joined in "".join(candidate_words)


# --- file contents ----------------------------------------------------------


def _strip_html(raw):
    raw = re.sub(r"(?is)<(head|style|script)\b.*?</\1>", " ", raw)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def _attrs(tag):
    return dict(re.findall(r'([\w:-]+)\s*=\s*"([^"]*)"', tag))


def epub_evidence(path, trust_opf):
    """What an EPUB says about itself: title candidates and its opening text.

    trust_opf=False for files already in the library, where Grimmory has written
    its own metadata back into the OPF.
    """
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return None
    with z:
        names = set(z.namelist())

        def read(name):
            try:
                return z.read(name).decode("utf-8", "ignore")
            except KeyError:
                return ""

        m = re.search(r'full-path="([^"]+)"', read("META-INF/container.xml"))
        opf_path = m.group(1) if m else next((n for n in names if n.endswith(".opf")), "")
        opf = read(opf_path)
        base = posixpath.dirname(opf_path)
        ev = {"toc": [], "tags": [], "creators": "", "front": []}
        if trust_opf:
            ev["tags"] += [_strip_html(t) for t in re.findall(r"(?is)<dc:title[^>]*>(.*?)</dc:title>", opf)]
            ev["creators"] = " ".join(_strip_html(c) for c in re.findall(r"(?is)<dc:creator[^>]*>(.*?)</dc:creator>", opf))

        manifest = {}
        nav_href = ncx_href = None
        for tag in re.findall(r"(?is)<item\b[^>]*>", opf):
            a = _attrs(tag)
            href = posixpath.normpath(posixpath.join(base, urllib.request.url2pathname(a.get("href", ""))))
            manifest[a.get("id")] = href
            if "nav" in a.get("properties", "").split():
                nav_href = href
            if a.get("media-type") == "application/x-dtbncx+xml":
                ncx_href = href
        if ncx_href:
            labels = re.findall(r"(?is)<text>(.*?)</text>", read(ncx_href))
        elif nav_href:
            labels = re.findall(r"(?is)<a\b[^>]*>(.*?)</a>", read(nav_href))
        else:
            labels = []
        ev["toc"] += [t for t in (_strip_html(x) for x in labels[:3]) if t]

        text = ""
        for idref in re.findall(r'(?is)<itemref\b[^>]*idref="([^"]+)"', opf):
            href = manifest.get(idref)
            if href:
                text += " " + _strip_html(read(href))
            if len(text) > 30000:
                break
        ev["front"] = _words(text[:30000])
        return ev


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_contents(req, ev, reqs, extra_titles=(), series=None):
    """(ok, reason, other): does the file look like the requested book?

    other is the request the file looks like instead, when it clearly names one.
    The series name is ignored as a title candidate (Crush's contents start "Crave").
    """
    own = title_phrases(req)
    if not own:
        return True, "request has no usable title, so only the download record links it", None
    own_key = tuple(own[0])
    series_p = _phrase(series) if series else None
    others = []
    for r in reqs:
        if r["id"] == req["id"] or (r["hc_id"] and r["hc_id"] == req["hc_id"]):
            continue
        for p in title_phrases(r):
            if tuple(p) != own_key and not _contains(own[0], p):
                others.append((p, r))
    # The contents page is the file's own structure; OPF tags and the Bookdrop
    # "original" title are often retagged by uploaders. So: a contents page naming
    # another requested book wins, then any title matching the request, then the tags.
    toc = [t for t in (ev["toc"] if ev else []) if t]
    tags = [t for t in list(extra_titles) + (ev["tags"] if ev else []) if t]

    def judge(t):
        """(own match length, other request it names instead or None)"""
        tw = _words(t)
        if series_p and _phrase(t) == series_p:
            return 0, None
        own_len = max((len(p) for p in own if _in_title(tw, p)), default=0)
        other = max(((len(p), p, r) for p, r in others if _in_title(tw, p)), default=None, key=lambda x: x[0])
        if other and other[0] > own_len and (other[0] >= 2 or other[1] == _phrase(t)):
            return own_len, other[2]
        return own_len, None

    for t in toc:
        _, other = judge(t)
        if other:
            return False, f"the file's contents page says '{t}', which looks like '{main_title(other)}'", other
    matched = False
    for t in toc + tags:
        own_len, _ = judge(t)
        if own_len:
            matched = True
            if BUNDLE_RE.search(" ".join(_words(t))) and not BUNDLE_RE.search(" ".join(_words(req["title"]))):
                return False, f"the file looks like a box set or collection ('{t}')", None
    if not matched:
        for t in tags:
            _, other = judge(t)
            if other:
                return False, f"the file says it is '{t}', which looks like '{main_title(other)}'", other
    if matched:
        return True, "title matches", None
    if ev is None:
        return True, "not an EPUB, so only the download record links it to the request", None
    sn = surname(req["author"])
    author_seen = not sn or sn in ev["front"] or sn in _words(ev["creators"])
    for p in own:
        # a one-word title needs the author nearby, or to sit right at the start
        if _contains(ev["front"], p) and (len(p) >= 2 or author_seen or _contains(ev["front"][:300], p)):
            return True, "title found in the opening pages", None
    return False, f"couldn't find '{main_title(req)}' by {req['author']} in the file", None


# --- Shelfmark and Hardcover ------------------------------------------------


def download_md5(task_id, path):
    """The MD5 of the file a Shelfmark download fetched, from its history row.

    Grimmory uploads are recorded as booklore://<task id>. The task id is the bare
    MD5 for Anna's Archive, but libgen:<md5> for Shelfmark's own Libgen search."""
    ref = path[len("booklore://"):] if (path or "").startswith("booklore://") else task_id
    return (ref or "").lower().removeprefix("libgen:")


def shelfmark_ebook_requests():
    """Shelfmark's ebook requests with the Hardcover book each one asked for."""
    con = sqlite3.connect(f"file:{SHELFMARK_DB}?mode=ro", uri=True, timeout=10)
    try:
        reqs = {}
        for rid, status, book_data in con.execute(
            "SELECT id, status, book_data FROM download_requests WHERE content_type = 'ebook'"
        ):
            try:
                bd = json.loads(book_data or "{}")
            except ValueError:
                continue
            reqs[rid] = {
                "id": rid,
                "status": status,
                "title": bd.get("title") or "",
                "subtitle": bd.get("subtitle") or "",
                "author": bd.get("author") or "",
                "hc_id": str(bd["provider_id"]) if bd.get("provider") == "hardcover" and bd.get("provider_id") else None,
                "downloads": [],
            }
        for rid, task_id, path, terminal in con.execute(
            "SELECT request_id, task_id, download_path, terminal_at FROM download_history "
            "WHERE final_status = 'complete' AND request_id IS NOT NULL"
        ):
            if rid in reqs:
                reqs[rid]["downloads"].append({"md5": download_md5(task_id, path), "at": parse_ts(terminal)})
        # A direct download from Shelfmark's search has no request, typically a
        # replacement for a bad file (seen: Sword of Destiny's fan translation).
        # Attach it to the one request with the same author and title; the
        # contents check still decides whether the file is that book.
        direct = con.execute(
            "SELECT task_id, download_path, terminal_at, title, author, content_type FROM download_history "
            "WHERE final_status = 'complete' AND request_id IS NULL"
        ).fetchall()
    finally:
        con.close()
    usable = [r for r in reqs.values() if r["title"]]
    for task_id, path, terminal, title, author, ctype in direct:
        if "audio" in str(ctype or "").lower():
            continue
        md5 = download_md5(task_id, path)
        req = request_for_direct_download(title, author, usable)
        if req and md5:
            req["downloads"].append({"md5": md5, "at": parse_ts(terminal), "direct": True})
    return usable


def request_for_direct_download(title, author, reqs):
    """The single request a direct download's title and author point to, or None."""
    words, by = _phrase(title), set(_words(author))
    best, best_len = [], 0
    for r in reqs:
        if not surname(r["author"]) or surname(r["author"]) not in by:
            continue
        hit = max((len(p) for p in title_phrases(r) if _contains(words, p)), default=0)
        if hit > best_len:
            best, best_len = [r], hit
        elif hit and hit == best_len:
            best.append(r)
    return best[0] if len(best) == 1 else None


def hardcover_token():
    token = os.environ.get("HARDCOVER_TOKEN", "")
    if not token:
        try:
            with open(os.path.join(os.path.dirname(SHELFMARK_DB), "plugins", "hardcover.json")) as f:
                token = json.load(f).get("HARDCOVER_API_KEY", "")
        except (OSError, ValueError):
            token = ""
    token = token.strip()
    return token if token.lower().startswith("bearer ") else (f"Bearer {token}" if token else "")


HC_QUERY = """query($id: Int!) { books_by_pk(id: $id) {
  id slug title subtitle description release_date pages
  contributions { contribution author { name } }
  book_series { position featured series { name } }
  image { url }
  default_ebook_edition { isbn_13 isbn_10 }
  default_physical_edition { isbn_13 isbn_10 }
} }"""


def hardcover_book(hc_id, cache):
    if hc_id in cache:
        return cache[hc_id]
    token = hardcover_token()
    if not token:
        raise RuntimeError("no Hardcover token (set HARDCOVER_TOKEN or connect Hardcover in Shelfmark)")
    time.sleep(1.1)  # Hardcover allows 60 requests a minute
    resp = http("POST", HARDCOVER_URL, body={"query": HC_QUERY, "variables": {"id": int(hc_id)}},
                headers={"Authorization": token}, timeout=30) or {}
    if resp.get("errors"):
        raise RuntimeError(f"Hardcover: {resp['errors'][0].get('message')}")
    book = (resp.get("data") or {}).get("books_by_pk")
    if not book:
        raise RuntimeError(f"Hardcover has no book {hc_id}")
    cache[hc_id] = book
    return book


def hardcover_metadata(hc):
    """Grimmory metadata fields from a Hardcover book."""
    contribs = hc.get("contributions") or []
    authors = [c["author"]["name"] for c in contribs
               if c.get("author") and (c.get("contribution") or "Author") == "Author"]
    if not authors:
        authors = [c["author"]["name"] for c in contribs if c.get("author")]
    # A translated edition's series can be the featured one (seen: Alchemised in
    # "Вигнанець"), so names in other scripts are ignored.
    series = sorted(
        (s for s in hc.get("book_series") or []
         if (s.get("series") or {}).get("name") and _latin(s["series"]["name"])),
        key=lambda s: (not s.get("featured"), s.get("position") is None),
    )
    ebook = hc.get("default_ebook_edition") or {}
    paper = hc.get("default_physical_edition") or {}
    # Hardcover's book-level subtitle is crowd-edited and often belongs to some
    # other edition ("Ates Kilici", "The Illustrated Edition", "Read a free sample
    # now"), so it is never used, and existing subtitles are dropped.
    meta = {
        "title": " ".join((hc.get("title") or "").split()),
        "authors": list(dict.fromkeys(tidy_author(a) for a in authors)),
        "description": hc.get("description"),
        "seriesName": series[0]["series"]["name"] if series else None,
        "seriesNumber": series[0].get("position") if series else None,
        "publishedDate": hc.get("release_date"),
        "pageCount": hc.get("pages"),
        "isbn13": ebook.get("isbn_13") or paper.get("isbn_13"),
        "isbn10": ebook.get("isbn_10") or paper.get("isbn_10"),
        "hardcoverId": hc.get("slug"),
        "hardcoverBookId": hc.get("id"),
        "thumbnailUrl": (hc.get("image") or {}).get("url"),
    }
    return {k: v for k, v in meta.items() if v not in (None, "", [])}


def request_metadata(req, cache, other_title=None):
    """Metadata for the requested book. other_title is what the file or library
    currently calls it, used only to drop a subtitle Hardcover folded into the title."""
    if req["hc_id"]:
        meta = hardcover_metadata(hardcover_book(req["hc_id"], cache))
    else:
        meta = {"title": main_title(req), "authors": [tidy_author(req["author"])] if req["author"] else []}
    if meta.get("title"):
        meta["title"] = title_case(pick_title(meta["title"], other_title))
    return meta


# --- Grimmory ---------------------------------------------------------------


def grimmory_login():
    if not (GRIMMORY_USERNAME and GRIMMORY_PASSWORD and GRIMMORY_LIBRARY_ID and GRIMMORY_PATH_ID):
        return None
    login = http("POST", f"{GRIMMORY_URL}/api/v1/auth/login",
                 body={"username": GRIMMORY_USERNAME, "password": GRIMMORY_PASSWORD})
    token = (login or {}).get("accessToken")
    if not token:
        raise RuntimeError("grimmory login returned no access token")
    return token


def library_books(token):
    books = http("GET", f"{GRIMMORY_URL}/api/v1/books?withDescription=false", token=token, timeout=120) or []
    return [b for b in books if b.get("libraryId") == GRIMMORY_LIBRARY_ID]


def book_detail(token, book_id):
    """Full metadata for one book. The list endpoint reports allMetadataLocked=false
    even for fully locked books, so lock checks must use this."""
    return http("GET", f"{GRIMMORY_URL}/api/v1/books/{book_id}", token=token) or {}


def is_locked(detail):
    m = detail.get("metadata") or {}
    return bool(m.get("allMetadataLocked") or m.get("titleLocked") or m.get("authorsLocked"))


def lock_books(token, ids):
    ids = sorted(set(ids))
    for i in range(0, len(ids), 100):
        http("PUT", f"{GRIMMORY_URL}/api/v1/books/metadata/toggle-all-lock", token=token,
             body={"bookIds": ids[i:i + 100], "lock": "LOCK"}, timeout=120)


def _same_book(meta, book):
    m = book.get("metadata") or {}
    if meta.get("hardcoverBookId") and m.get("hardcoverBookId") == meta["hardcoverBookId"]:
        return True
    return (_phrase(m.get("title")) == _phrase(meta.get("title"))
            and bool({surname(a) for a in m.get("authors") or []} & {surname(a) for a in meta.get("authors") or []}))


def match_bookdrop_file(f, reqs):
    """Shelfmark requests that may have produced this Bookdrop file, best first,
    and how we know: an exact MD5 match, or requests that finished downloading
    around the time the file arrived (several can finish within seconds)."""
    path = f.get("filePath") or ""
    try:
        md5 = file_md5(path)
    except OSError:
        md5 = None
    if md5:
        for r in reqs:
            if any(d["md5"] == md5 for d in r["downloads"]):
                return [r], "md5"
    created = parse_ts(f.get("createdAt"))
    near = {}
    if created:
        for r in reqs:
            for d in r["downloads"]:
                if d["at"]:
                    delta = abs((created - d["at"]).total_seconds())
                    if delta <= MATCH_WINDOW_SECONDS and delta < near.get(r["id"], (1e9,))[0]:
                        near[r["id"]] = (delta, r)
    original = (f.get("originalMetadata") or {}).get("title") or f.get("fileName") or ""
    ow = _words(original)
    ranked = sorted(near.values(), key=lambda x: (
        -max((len(p) for p in title_phrases(x[1]) if _contains(ow, p)), default=0), x[0]))
    return [r for _, r in ranked], "time"


MEMO_FIELDS = ("title", "authors", "seriesName", "seriesNumber", "hardcoverBookId")


def remember_library(state, books, token=None):
    """Remember what each library book is called and return the ones since deleted.

    Deleting a broken book and dropping a better copy into Bookdrop is how the
    user replaces a file (seen: a Sea of Monsters missing chapter 1). The new
    copy has no Shelfmark request, so the deleted book stands in for one.
    """
    mem = state.setdefault("library", {})
    if not mem:
        # first run: the pre-backfill snapshot knows books deleted before this existed
        folder = os.path.dirname(STATE_FILE) or "."
        for name in sorted(os.listdir(folder)):
            if name.startswith("backfill-snapshot-") and name.endswith(".json"):
                try:
                    with open(os.path.join(folder, name)) as f:
                        snap = json.load(f)
                except (OSError, ValueError):
                    continue
                for k, b in (snap.items() if isinstance(snap, dict) else []):
                    m = (b or {}).get("metadata") or {}
                    if m.get("title"):
                        # its Hardcover ids predate the backfill (#829 was another book)
                        mem[str(k)] = {x: m.get(x) for x in MEMO_FIELDS if x != "hardcoverBookId"}
    live = {str(b["id"]) for b in books}
    for b in books:
        m = b.get("metadata") or {}
        if not m.get("title"):
            continue
        prev = mem.get(str(b["id"])) or {}
        entry = {x: m.get(x) for x in MEMO_FIELDS}
        # the list endpoint leaves out hardcoverBookId: look it up once per book,
        # and again if the book is retitled
        if not entry.get("hardcoverBookId"):
            if prev.get("hc_checked") and prev.get("title") == entry["title"]:
                entry["hardcoverBookId"] = prev.get("hardcoverBookId")
            elif token:
                entry["hardcoverBookId"] = (book_detail(token, b["id"]).get("metadata") or {}).get("hardcoverBookId")
            entry["hc_checked"] = bool(token) or bool(prev.get("hc_checked"))
        mem[str(b["id"])] = entry
    gone = {}
    for k in [k for k in mem if k not in live]:
        if any(_same_book(mem[k], b) for b in books):
            del mem[k]  # already replaced
        else:
            gone[k] = mem[k]
    return [{"id": f"deleted #{k}", "status": "deleted", "title": m["title"], "subtitle": "",
             "author": (m.get("authors") or [""])[0],
             "hc_id": str(m["hardcoverBookId"]) if m.get("hardcoverBookId") else None,
             "downloads": [], "memo": m}
            for k, m in gone.items()]


def replacement_for(f, gone):
    """The single deleted book a Bookdrop file's names point to, or None."""
    original, fetched = f.get("originalMetadata") or {}, f.get("fetchedMetadata") or {}
    stem = os.path.splitext(f.get("fileName") or "")[0]
    title = " ".join(t for t in (original.get("title"), fetched.get("title"), stem) if t)
    author = " ".join(list(original.get("authors") or []) + list(fetched.get("authors") or []) + [stem])
    return request_for_direct_download(title, author, gone)


def source_label(req):
    return f"replacing deleted book {req['id'].split(' ', 1)[1]}" if req.get("memo") else f"request #{req['id']}"


def grimmory_finalize(state):
    token = grimmory_login()
    if not token:
        log("grimmory: not configured, skipping")
        return "grimmory skipped"
    page = http("GET", f"{GRIMMORY_URL}/api/v1/bookdrop/files?status=PENDING_REVIEW&size=500", token=token)
    files = (page or {}).get("content", [])
    books = library_books(token)
    gone = remember_library(state, books, token)  # every cycle, so no deletion is missed
    if not files:
        state["held"] = {}
        return "grimmory: 0 imported"

    reqs = shelfmark_ebook_requests()
    cache = state.setdefault("hardcover", {})
    held_before = state.get("held", {})
    held, ready, waiting = {}, [], 0

    def hold(f, reason):
        held[str(f["id"])] = reason
        if held_before.get(str(f["id"])) != reason:
            log(f"grimmory: holding '{f.get('fileName')}' in Bookdrop: {reason}")

    for f in files:
        candidates, how = match_bookdrop_file(f, reqs)
        if not candidates:
            replaced = replacement_for(f, gone)
            if not replaced:
                hold(f, "no Shelfmark request or deleted library book matches this file")
                continue
            candidates, how = [replaced], "replacement"
        original = f.get("originalMetadata") or {}
        seen_title = (f.get("fetchedMetadata") or {}).get("title") or original.get("title")
        ev = epub_evidence(f.get("filePath") or "", trust_opf=True) if (f.get("fileName") or "").lower().endswith(".epub") else None
        try:
            verdicts = []
            for cand in candidates[:5]:
                meta = request_metadata(cand, cache, seen_title)
                if cand.get("memo"):
                    # the deleted book's metadata was reviewed and locked; it wins
                    meta.update({k: v for k, v in cand["memo"].items() if k in MEMO_FIELDS and v not in (None, "", [])})
                ok, why, other = check_contents(cand, ev, reqs, [original.get("title")], meta.get("seriesName"))
                verdicts.append((cand, meta, ok, why, other))
                if ok:
                    break
            req, meta, ok, why, other = next((v for v in verdicts if v[2]), verdicts[0])
            how = {"md5": "download record (MD5)", "time": "download time"}.get(how, "file name")
            if not ok and other:
                # Shelfmark grabbed another book Heather also asked for; file it as that one.
                why = f"{why}, so filed as request #{other['id']}"
                req, meta, ok = other, request_metadata(other, cache, original.get("title")), True
            elif not ok and how.endswith("(MD5)") and why.startswith("couldn't find"):
                # The exact file Shelfmark fetched for this request, and nothing in it
                # names another book (seen: a Lost Symbol whose text never prints its title).
                why, ok = f"{why}; imported on the download record", True
        except (urllib.error.URLError, OSError, RuntimeError, ValueError) as e:
            waiting += 1
            log(f"grimmory: waiting on Hardcover for '{f.get('fileName')}' ({e})")
            continue
        if not ok:
            hold(f, why)
            continue
        dupe = next((b for b in books if _same_book(meta, b)), None)
        if dupe:
            hold(f, f"'{meta.get('title')}' is already in the library (book #{dupe['id']}); "
                    "delete that book if this file replaces it")
            continue
        # Keep what Grimmory found that Hardcover lacks (language, categories, ...);
        # Hardcover decides who and what the book is.
        base = dict(f.get("fetchedMetadata") or original)
        base.pop("subtitle", None)  # provider subtitles share Hardcover's problem
        base.update(meta)
        ready.append({"file": f, "req": req, "how": how, "why": why,
                      "body": {"fileId": f["id"], "libraryId": GRIMMORY_LIBRARY_ID,
                               "pathId": GRIMMORY_PATH_ID, "metadata": base}})
    state["held"] = held

    for r in ready:
        m = r["body"]["metadata"]
        series = f", {m['seriesName']} #{m.get('seriesNumber', '?')}" if m.get("seriesName") else ""
        log(f"grimmory: {'would import' if DRY_RUN else 'importing'} '{r['file'].get('fileName')}' as "
            f"'{m.get('title')}' by {', '.join(m.get('authors') or [])}{series} "
            f"({source_label(r['req'])} via {r['how']}; {r['why']})")
    summary = f"{len(held)} held" + (f", {waiting} waiting on Hardcover" if waiting else "")
    if not ready:
        return f"grimmory: 0 imported, {summary}"
    if DRY_RUN:
        return f"grimmory: {len(ready)} would import, {summary}"

    result = http("POST", f"{GRIMMORY_URL}/api/v1/bookdrop/imports/finalize", token=token, timeout=600, body={
        "selectAll": False,
        "files": [r["body"] for r in ready],
        "defaultLibraryId": GRIMMORY_LIBRARY_ID,
        "defaultPathId": GRIMMORY_PATH_ID,
    }) or {}
    ok, failed = result.get("successfullyImported", 0), result.get("failed", 0)
    log(f"grimmory: finalize imported {ok}, failed {failed}")
    if GRIMMORY_LOCK and ok:
        wanted = [r["body"]["metadata"] for r in ready]
        ids = [b["id"] for b in library_books(token) if any(_same_book(m, b) for m in wanted)]
        if ids:
            lock_books(token, ids)
            log(f"grimmory: locked {len(ids)} imported book(s)")
    if failed:
        raise RuntimeError(f"grimmory: {failed} bookdrop file(s) failed to import")
    return f"grimmory: {ok} imported, {summary}"


def find_request_for_book(book, ev, reqs):
    m = book.get("metadata") or {}
    hc_book = str(m.get("hardcoverBookId") or "")
    if hc_book:
        for r in reqs:
            if r["hc_id"] == hc_book:
                return r, "Hardcover id"
    names = {surname(a) for a in m.get("authors") or []}
    t = m.get("title") or ""
    variants = [p for p in {tuple(_phrase(v)) for v in (t, t.split(":")[0], re.split(r"\s[\(\[]", t)[0])} if p]
    for tp in sorted(variants, key=len, reverse=True):
        for r in reqs:
            if list(tp) in title_phrases(r) and (not names or surname(r["author"]) in names):
                return r, "title"
    for t in [m.get("title")] + (ev["toc"] if ev else []):
        tw = _words(t)
        best = max(((max(len(p) for p in title_phrases(r) if _contains(tw, p)), r) for r in reqs
                    if any(_contains(tw, p) for p in title_phrases(r))
                    and (surname(r["author"]) in names or (ev and surname(r["author"]) in ev["front"]))),
                   default=None, key=lambda x: x[0])
        if best and best[0] >= 2:
            return best[1], "title in the file"
    if ev:
        hits = [r for r in reqs
                if surname(r["author"]) in ev["front"]
                and any(len(p) >= 2 and _contains(ev["front"], p) for p in title_phrases(r))]
        if len(hits) == 1:
            return hits[0], "opening pages"
    return None, None


def _diff(book, meta):
    m = book.get("metadata") or {}
    out = []
    if (m.get("title") or "") != meta.get("title", m.get("title") or ""):
        out.append(f"title '{m.get('title')}' -> '{meta['title']}'")
    if meta.get("authors") and list(m.get("authors") or []) != meta["authors"]:
        out.append(f"authors {m.get('authors')} -> {meta['authors']}")
    def num(v):
        return f"{float(v):g}" if v not in (None, "") else "?"
    if meta.get("seriesName"):
        old_s = f"{m.get('seriesName')} #{num(m.get('seriesNumber'))}" if m.get("seriesName") else "none"
        new_s = f"{meta['seriesName']} #{num(meta.get('seriesNumber'))}"
        if old_s != new_s:
            out.append(f"series {old_s} -> {new_s}")
    if meta.get("thumbnailUrl"):
        out.append("cover from Hardcover")
    if m.get("subtitle"):
        out.append(f"subtitle '{m['subtitle']}' removed")
    return out


def backfill(apply):
    """Give unlocked library books Hardcover's metadata for the request they came from."""
    token = grimmory_login()
    if not token:
        raise SystemExit("grimmory is not configured")
    state = load_state()
    cache = state.setdefault("hardcover", {})
    reqs = shelfmark_ebook_requests()
    # Edits through the API are user edits, which override field locks, so locked
    # books must be skipped here rather than relying on Grimmory to protect them.
    listed = library_books(token)
    books = []
    for b in listed:
        detail = book_detail(token, b["id"])
        if not is_locked(detail):
            books.append({**b, "metadata": detail.get("metadata") or b.get("metadata") or {}})
    log(f"backfill: {len(books)} unlocked of {len(listed)} books in library {GRIMMORY_LIBRARY_ID}, "
        f"{len(reqs)} Shelfmark ebook requests")

    plans, unmatched, mismatched, claimed = [], [], [], {}
    for b in sorted(books, key=lambda b: b["id"]):
        pf = b.get("primaryFile") or {}
        path = pf.get("filePath") or ""
        ev = epub_evidence(path, trust_opf=False) if path.lower().endswith(".epub") else None
        label = f"#{b['id']} '{(b.get('metadata') or {}).get('title')}'"
        req, how = find_request_for_book(b, ev, reqs)
        if not req:
            unmatched.append(label)
            continue
        try:
            series = request_metadata(req, cache).get("seriesName")
        except (urllib.error.URLError, OSError, RuntimeError, ValueError):
            series = None
        ok, why, other = check_contents(req, ev, reqs, series=series)
        if not ok and other:
            how = f"contents ({why})"
            req, ok = other, True
        if not ok:
            mismatched.append(f"{label} (request '{main_title(req)}'): {why}")
            continue
        claimed.setdefault(req["id"], []).append(b)
        plans.append((b, req, how))

    dupes = {rid: bs for rid, bs in claimed.items() if len(bs) > 1}
    updates, unchanged, lock_ids, failures = 0, 0, [], 0
    for b, req, how in plans:
        label = f"#{b['id']} '{(b.get('metadata') or {}).get('title')}'"
        if req["id"] in dupes:
            continue
        current = b.get("metadata") or {}
        try:
            meta = request_metadata(req, cache, current.get("title"))
        except (urllib.error.URLError, OSError, RuntimeError, ValueError) as e:
            log(f"backfill: {label}: Hardcover lookup failed ({e}); skipped")
            failures += 1
            continue
        # Keep a series Hardcover doesn't know, and a number it lacks for the same series.
        if meta.get("seriesName") and meta.get("seriesNumber") is None and current.get("seriesNumber") is not None \
                and _phrase(meta["seriesName"]) == _phrase(current.get("seriesName")):
            meta["seriesNumber"] = current["seriesNumber"]
        # Only replace the cover when the book itself changed (e.g. #829 was really
        # A Feast for Crows); otherwise keep the cover Grimmory already has.
        cur_t = current.get("title") or ""
        same_book = any(_phrase(v) == _phrase(meta.get("title")) for v in (
            cur_t, cur_t.split(":")[0], re.split(r"\s[\(\[]", cur_t)[0]))
        if same_book:
            meta.pop("thumbnailUrl", None)
        changes = _diff(b, meta)
        clear = {"subtitle": True} if current.get("subtitle") else {}
        if changes:
            updates += 1
            log(f"backfill: {label} (request #{req['id']} via {how}): " + "; ".join(changes))
        else:
            unchanged += 1
        if apply:
            http("PUT", f"{GRIMMORY_URL}/api/v1/books/{b['id']}/metadata?replaceMode=REPLACE_WHEN_PROVIDED",
                 token=token, body={"metadata": meta, "clearFlags": clear}, timeout=120)
        lock_ids.append(b["id"])

    for rid, bs in dupes.items():
        log(f"backfill: two books look like request #{rid}: " + ", ".join(
            f"#{b['id']} '{(b.get('metadata') or {}).get('title')}'" for b in bs) + "; left alone")
    for x in mismatched:
        log(f"backfill: contents don't match, left alone: {x}")
    for x in unmatched:
        log(f"backfill: no Shelfmark request found, left alone: {x}")
    if apply and GRIMMORY_LOCK and lock_ids:
        lock_books(token, lock_ids)
    save_state(state)  # the Hardcover cache is worth keeping either way
    verb = "updated" if apply else "would update"
    log(f"backfill: {verb} {updates}, {unchanged} already right"
        + (f", locked {len(lock_ids)}" if apply and GRIMMORY_LOCK else f", would lock {len(lock_ids)}")
        + f"; left alone: {len(mismatched)} contents mismatch, {sum(len(v) for v in dupes.values())} duplicates, "
        f"{len(unmatched)} no request, {failures} Hardcover errors")


# --- Audiobookshelf ---------------------------------------------------------


def shelfmark_titles():
    """Map audiobook folder -> (title, author) from Shelfmark's own requests."""
    if not os.path.exists(SHELFMARK_DB):
        return {}
    try:
        con = sqlite3.connect(f"file:{SHELFMARK_DB}?mode=ro", uri=True, timeout=10)
        rows = con.execute(
            "SELECT h.download_path, r.book_data FROM download_history h "
            "JOIN download_requests r ON r.id = h.request_id "
            "WHERE h.content_type = 'audiobook' AND h.final_status = 'complete' "
            "AND h.download_path IS NOT NULL"
        ).fetchall()
        con.close()
    except sqlite3.Error as e:
        log(f"abs: could not read Shelfmark's database ({e}); matching on ABS's own title")
        return {}
    out = {}
    for path, book_data in rows:
        try:
            bd = json.loads(book_data)
        except ValueError:
            continue
        if bd.get("title"):
            title = main_title({"title": bd["title"], "subtitle": bd.get("subtitle") or ""})
            hc_id = str(bd["provider_id"]) if bd.get("provider") == "hardcover" and bd.get("provider_id") else None
            out[os.path.dirname(path)] = (title, bd.get("author") or "", hc_id)
            out[path] = out[os.path.dirname(path)]
    return out


def _is_language(value):
    return not value or str(value).strip().lower() in {ABS_LANGUAGE.lower(), ABS_LANGUAGE[:2].lower(), ABS_LANGUAGE[:3].lower()}


def audible_pick(title, author, item):
    """Choose the Audible edition ourselves instead of trusting the first search hit
    (seen: The Hobbit quick-matched to the Catalan edition). Searches the title and
    its short forms; keeps results in ABS_LANGUAGE whose title matches; prefers the
    same narrator and the closest running time."""
    meta = (item.get("media") or {}).get("metadata") or {}
    narrator = set(_words(meta.get("narratorName"))) - {"and"}
    duration = (item.get("media") or {}).get("duration") or 0
    forms = [title, title.split(":")[0], re.split(r",? or ", title)[0], re.split(r"\s[\(\[]", title)[0]]
    for form in dict.fromkeys(f.strip() for f in forms if f.strip()):
        phrase = _phrase(form)
        q = urllib.parse.urlencode({"provider": "audible", "title": form, "author": author or ""})
        results = http("GET", f"{ABS_URL}/api/search/books?{q}", token=ABS_API_KEY, timeout=120) or []
        good = [r for r in results if r.get("asin") and _is_language(r.get("language"))
                and _contains(_words(r.get("title")), phrase)]
        if good:
            def score(pair):
                # exact title beats "...: Booktrack Edition" / "(HBO Tie-in Edition)"
                i, r = pair
                exact = _phrase(r.get("title")) == phrase
                same_narrator = len(narrator & set(_words(r.get("narrator")))) if narrator else 0
                gap = abs((r.get("duration") or 0) * 60 - duration) if duration and r.get("duration") else 1e9
                return (not exact, -same_narrator, gap, i)
            return min(enumerate(good), key=score)[1]
    return None


def _overlap(a, b):
    wa, wb = set(_phrase(a)), set(_phrase(b))
    return len(wa & wb) / max(len(wb), 1)


def abs_retitle(item_id, current, wanted, label):
    """Give the audiobook the same clean title the ebook gets, so BookBridge's
    exact-title pairing works ("Message in a Bottle: Booktrack Edition")."""
    if not wanted or current == wanted:
        return False
    if DRY_RUN:
        log(f"abs: would retitle {label} to '{wanted}'")
        return True
    http("PATCH", f"{ABS_URL}/api/items/{item_id}/media", token=ABS_API_KEY,
         body={"metadata": {"title": wanted}}, timeout=60)
    log(f"abs: retitled {label} to '{wanted}'")
    return True


def _extra_author(abs_author, wanted):
    """True when ABS's author has names the requested author doesn't (a narrator
    or translator folded in). Initials are ignored ("R. R." vs "R.R.")."""
    if not (abs_author and wanted):
        return False
    long_words = lambda t: {w for w in _words(t) if len(w) > 2}
    return bool(long_words(abs_author) - long_words(wanted))


def abs_match(state):
    if not (ABS_API_KEY and ABS_LIBRARY_ID):
        log("abs: not configured, skipping")
        return "abs skipped"
    data = http(
        "GET",
        f"{ABS_URL}/api/libraries/{ABS_LIBRARY_ID}/items?sort=addedAt&desc=1&limit=100&minified=1",
        token=ABS_API_KEY,
    ) or {}
    attempts = state.setdefault("abs_attempts", {})
    now = time.time()
    cutoff_ms = (now - ABS_NEW_DAYS * 86400) * 1000
    clean = shelfmark_titles()
    candidates = []
    for item in data.get("results", []):
        if (item.get("addedAt") or 0) < cutoff_ms:
            continue
        meta = (item.get("media") or {}).get("metadata") or {}
        a = attempts.get(item["id"], {"n": 0, "last": 0})
        hint = clean.get(item.get("path", ""))
        if a["n"] >= ABS_MAX_ATTEMPTS or now - a["last"] < ABS_RETRY_HOURS * 3600:
            continue
        if meta.get("asin") and _is_language(meta.get("language")):
            # Tags carried an ASIN, but the title can still be the file's
            # ("... (Unabridged)", "(HBO Tie-in Edition)") or the narrator can be
            # in the author ("Saskia Maarleveld SenLinYu"), which stops
            # BookBridge's match. Re-match once when either differs from what
            # Shelfmark asked for. A title that is only the requested one plus
            # ": subtitle" is already right.
            if a.get("checked") or not hint:
                continue
            current = meta.get("title") or ""
            title_ok = (_phrase(current) == _phrase(hint[0])
                        or (":" in current and _phrase(current.split(":", 1)[0]) == _phrase(hint[0])))
            if title_ok and not _extra_author(meta.get("authorName"), hint[1]):
                continue
        a = {**a, "checked": True}
        candidates.append((item, meta, a, hint))

    if not candidates:
        return "abs: 0 to match"

    matched = 0
    cache = state.setdefault("hardcover", {})
    for item, meta, a, hint in candidates:
        title, author = hint[:2] if hint else (meta.get("title") or "", meta.get("authorName") or "")
        # the clean title the ebook side gets, from the same Hardcover book
        display = title
        if hint and hint[2]:
            try:
                display = hardcover_metadata(hardcover_book(hint[2], cache)).get("title") or title
            except (urllib.error.URLError, OSError, RuntimeError, ValueError):
                pass
        label = f"'{meta.get('title')}' ({meta.get('authorName') or 'no author'})"
        pick = audible_pick(title, author, item)
        if not DRY_RUN:
            attempts[item["id"]] = {"n": a["n"] + 1, "last": now, "checked": True}
        if not pick:
            log(f"abs: no {ABS_LANGUAGE} Audible match for {label} searching '{title}'; attempt {a['n'] + 1}/{ABS_MAX_ATTEMPTS}")
            # Still give it the clean title when the existing one is mostly the same
            # ("The Tower of Swallows"), but never rename a different book
            # (seen: "Time-Travel and Harry Potter" downloaded for The Cursed Child).
            if hint and _overlap(meta.get("title"), title) >= 0.6:
                abs_retitle(item["id"], meta.get("title"), title_case(pick_title(display, meta.get("title"))), label)
            continue
        what = f"'{pick.get('title')}' narrated by {pick.get('narrator') or '?'} ({pick['asin']})"
        new_title = meta.get("title")
        if DRY_RUN:
            log(f"abs: would match {label} to {what}")
            new_title = pick.get("title")
        else:
            result = http("POST", f"{ABS_URL}/api/items/{item['id']}/match", token=ABS_API_KEY, timeout=120,
                          body={"provider": "audible", "asin": pick["asin"], "title": pick.get("title"), "author": author}) or {}
            new_title = (((result.get("libraryItem") or {}).get("media") or {}).get("metadata") or {}).get("title") or new_title
            if result.get("updated"):
                matched += 1
                log(f"abs: matched {label} to {what}")
            else:
                log(f"abs: matching {label} to {what} changed nothing ({result.get('warning') or 'no change'})")
        if hint:
            abs_retitle(item["id"], new_title, title_case(pick_title(display, new_title)), label)
    if DRY_RUN:
        return f"abs: {len(candidates)} checked"
    return f"abs: {matched}/{len(candidates)} matched"


# --- main -------------------------------------------------------------------


def ping(suffix, text):
    if not HC_PING_URL:
        return
    try:
        req = urllib.request.Request(f"{HC_PING_URL}{suffix}", data=text.encode()[:10000], method="POST")
        urllib.request.urlopen(req, timeout=10).read()
    except (urllib.error.URLError, OSError) as e:
        log(f"healthchecks ping failed: {e}")


def cycle():
    state = load_state()
    notes, errors = [], []
    for name, step in (("grimmory", lambda: grimmory_finalize(state)), ("abs", lambda: abs_match(state))):
        try:
            notes.append(step())
        except urllib.error.HTTPError as e:
            errors.append(f"{name}: HTTP {e.code} {e.reason}")
        except Exception as e:  # noqa: BLE001 - one app failing must not stop the other
            errors.append(f"{name}: {e}")
    if not DRY_RUN:
        save_state(state)
    summary = "; ".join(notes + errors)
    log(("FAILED " if errors else "ok ") + summary)
    ping("/fail" if errors else "", summary)
    return not errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--backfill", action="store_true",
                        help="apply Hardcover metadata to unlocked books already in Grimmory, then exit")
    parser.add_argument("--apply", action="store_true", help="with --backfill: write changes (default is a dry run)")
    args = parser.parse_args()
    if args.backfill:
        backfill(apply=args.apply and not DRY_RUN)
        return
    log(f"bookflow starting (dry run: {DRY_RUN}, every {INTERVAL_MINUTES:g} min)")
    if args.once:
        sys.exit(0 if cycle() else 1)
    while True:
        cycle()
        time.sleep(INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    main()
