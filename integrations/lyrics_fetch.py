"""Online lyrics lookup. No source needs an account or a key.

Every source is asked at once and the best answer wins: lyrics timed word by word, then timed line by line, then plain
text, and among equals the source that comes first in SOURCES. A slow or dead source costs at most DEADLINE_S, and once a
timed answer is in hand the others get only a moment more. fetch() gives LRC text, with the name of the source on the
first line as [by:name]. Hits are cached on disk, timed ones for good and plain ones for a few days. The calls block on
the network, so run them off the GUI thread.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import plat_paths
import safe_write

_CACHE_DIR = plat_paths.config_dir() / "lyrics"
_UA = "Mozilla/5.0 AudioCrate/1.0"
_TIMEOUT = 6.0
DEADLINE_S = 5.0
_PLAIN_DAYS = 3


class _NotFound(Exception):
    """The source answered that it does not have the song."""


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


_ctx = None
_ctx_lock = threading.Lock()


def _ssl_context() -> ssl.SSLContext:
    """One context for every source. Building one per request reads the Windows certificate store each time, and eight
    sources doing that at once crashed the Wine build."""
    global _ctx
    with _ctx_lock:
        if _ctx is None:
            _ctx = ssl.create_default_context()
        return _ctx


def _http(url: str, form: str | None = None, referer: str = "https://music.163.com", timeout: float = _TIMEOUT) -> str:
    """GET, or a form POST when `form` is given. A 404 is "not there", any other failure is raised as a network failure."""
    req = urllib.request.Request(url, headers={"User-Agent": _UA}, data=form.encode("utf-8") if form is not None else None)
    if referer:
        req.add_header("Referer", referer)
    if form is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
            return r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise _NotFound() from None
        raise


def _json(url: str, form: str | None = None, referer: str = "https://music.163.com"):
    return json.loads(_http(url, form, referer))


def _lines(text: str) -> int:
    return sum(1 for ln in text.splitlines() if ln.strip())


def _same(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    return a in b or b in a


def _stamp(ms: int, open_: str, close: str) -> str:
    ms = max(0, int(ms))
    return f"{open_}{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}{close}"


# LRCLIB

def _lookup(artist: str, title: str, album: str, dur: int) -> str:
    api = "https://lrclib.net"

    def best(rec) -> str:
        return ((rec.get("syncedLyrics") or rec.get("plainLyrics") or "").strip()) if isinstance(rec, dict) else ""

    # the exact lookup first, it is the one that can match on duration
    q = {"track_name": title, "artist_name": artist}
    if album:
        q["album_name"] = album
    if dur:
        q["duration"] = int(dur)
    try:
        lrc = best(_json(f"{api}/api/get?" + urllib.parse.urlencode(q), referer=""))
    except Exception:
        lrc = ""
    if not lrc:
        sq = urllib.parse.urlencode({"track_name": title, "artist_name": artist})
        found = _json(f"{api}/api/search?" + sq, referer="")
        if isinstance(found, list):
            synced = next((r for r in found if r.get("syncedLyrics")), None)
            lrc = best(synced or (found[0] if found else {}))
    return lrc


def _lrclib(artist: str, title: str, album: str, dur: int, also) -> str:
    for who in dict.fromkeys([artist, *filter(None, also)]):
        lrc = _lookup(who, title, album, dur)
        if lrc:
            return lrc
    return ""


# NetEase Cloud Music: timed lyrics for much that LRCLIB lacks, Japanese and Chinese songs especially

def _netease(artist: str, title: str, album: str, dur: int, also) -> str:
    body = "s=" + urllib.parse.quote_plus(f"{title} {artist}".strip()) + "&type=1&limit=10&offset=0"
    songs = ((_json("https://music.163.com/api/search/get/", body).get("result") or {}).get("songs")) or []
    pick, pick_gap = None, 10 ** 9
    for s in songs:
        if not _same(s.get("name", ""), title):
            continue
        gap = abs(int(s.get("duration", 0)) // 1000 - dur) if dur > 0 else 0       # the nearest in length, one far off is another recording
        if gap <= 8 and gap < pick_gap:
            pick, pick_gap = s["id"], gap
    if pick is None:
        return ""
    lrc = ((_json(f"https://music.163.com/api/song/lyric?id={pick}&lv=-1&kv=-1&tv=-1").get("lrc") or {}).get("lyric") or "").strip()
    return lrc if _lines(lrc) >= 3 else ""          # "no lyrics yet" and "pure music" come back as one timed line


# Kugou: timed lyrics for much Western pop as well as Chinese songs

def _kugou(artist: str, title: str, album: str, dur: int, also) -> str:
    kw = _q(f"{artist} {title}".strip())
    url = f"https://lyrics.kugou.com/search?ver=1&man=yes&client=pc&keyword={kw}" + (f"&duration={dur * 1000}" if dur > 0 else "")
    best, best_gap = None, 10 ** 9
    for c in _json(url).get("candidates") or []:
        gap = abs(int(c.get("duration", 0)) // 1000 - dur) if dur > 0 else 0
        if gap <= 8 and gap < best_gap:
            best, best_gap = c, gap
    if best is None:
        return ""
    got = _json(f"https://lyrics.kugou.com/download?ver=1&client=pc&id={best['id']}&accesskey={best['accesskey']}&fmt=lrc&charset=utf8")
    body = got.get("content") or ""
    if not body:
        return ""
    lrc = base64.b64decode(body).decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    return lrc if _lines(lrc) >= 8 else ""


# QQ Music: a big timed catalogue, found by name and singer, then the song's lyric by its id

def _qq(artist: str, title: str, album: str, dur: int, also) -> str:
    ref = "https://y.qq.com/"
    items = ((((_json("https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg?format=json&key=" + _q(f"{artist} {title}".strip()), referer=ref)
                .get("data") or {}).get("song") or {}).get("itemlist")) or [])
    who = re.split(r"[;,&]", artist)[0].strip()
    for it in items:
        if not _same(it.get("name", ""), title):
            continue
        if who and not _same(it.get("singer", ""), who):            # the same name by someone else is another song
            continue
        raw = _json(f"https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?songmid={it['mid']}&g_tk=5381&format=json&nobase64=1", referer=ref).get("lyric") or ""
        lrc = html.unescape(raw).strip()                            # QQ writes quotes, ampersands and spaces as entities
        if _lines(lrc) >= 8:
            return lrc
    return ""


# lyrics.ovh: plain text with no times, the last resort

def _ovh(artist: str, title: str, album: str, dur: int, also) -> str:
    for who in dict.fromkeys(filter(None, [artist, *also])):
        try:
            text = (_json(f"https://api.lyrics.ovh/v1/{_q(who)}/{_q(title)}", referer="").get("lyrics") or "").strip()
        except _NotFound:
            continue
        if text:
            return text
    return ""


# Unison: lyrics people submit, often timed word by word, as TTML or plain LRC

def _unison(artist: str, title: str, album: str, dur: int, also) -> str:
    url = f"https://unison.boidu.dev/lyrics?song={_q(title)}&artist={_q(artist)}" + (f"&duration={dur}" if dur > 0 else "")
    root = _json(url, referer="")
    d = root.get("data") if root.get("success") else None
    if not d:
        return ""
    raw = d.get("lyrics") or ""
    lrc = _ttml_to_lrc(raw) if str(d.get("format", "")).lower() == "ttml" or raw.lstrip().startswith("<") else raw
    return lrc if _lines(lrc) >= 4 else ""


# Binimum's index of lrc.red: lyrics timed word by word

def _binimum(artist: str, title: str, album: str, dur: int, also) -> str:
    ref = "https://lyrics-api.binimum.org/"
    found = _json(f"https://lyrics-api.binimum.org/getLyrics?track={_q(title)}&artist={_q(artist)}", referer=ref).get("results") or []
    best, best_score = None, 10 ** 9
    for r in found:
        kind = r.get("timing_type")
        if kind not in ("word", "line") or not _same(r.get("track_name", ""), title):
            continue
        gap = abs(int(r.get("duration", 0)) - dur) if dur > 0 else 0
        if gap > 6:
            continue
        score = gap + (0 if kind == "word" else 100)
        if score < best_score:
            best, best_score = r, score
    if not best or not best.get("lyricsUrl"):
        return ""
    lrc = _ttml_to_lrc(_http(best["lyricsUrl"], referer=ref))
    return lrc if _lines(lrc) >= 8 else ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _secs(t) -> int | None:
    if not t or not t.strip():
        return None
    total = 0.0
    try:
        for part in t.strip().removesuffix("s").split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return None
    return int(total * 1000)


def _ttml_to_lrc(ttml: str) -> str:
    """TTML (what Apple-style lyrics come as) to LRC with a time before every word. Translations and romanisations are left out."""
    out = []
    for p in ET.fromstring(ttml).iter():
        if _local(p.tag) != "p":
            continue
        begin = _secs(p.get("begin"))
        if begin is None:
            continue
        words: list[list] = []              # [from, to, text]
        plain: list[str] = []

        def emit(text, span):
            if not text:
                return
            if not text.strip():
                if words and not words[-1][2].endswith(" "):
                    words[-1][2] += " "
            elif span:
                words.append([span[0], span[1] if span[1] is not None else span[0], text.strip()])
            else:
                plain.append(text)

        def walk(el, span):
            emit(el.text, span)
            for c in el:
                if _local(c.tag) == "span":
                    role = next((v for k, v in c.attrib.items() if k.endswith("role")), "")
                    if role not in ("x-translation", "x-roman"):
                        b = _secs(c.get("begin"))
                        walk(c, (b, _secs(c.get("end"))) if b is not None else span)
                else:
                    walk(c, span)
                emit(c.tail, span)

        walk(p, None)
        if words:
            out.append(_stamp(begin, "[", "]") + "".join(_stamp(w[0], "<", ">") + w[2] for w in words)
                       + _stamp(max(words[-1][1], words[-1][0]), "<", ">"))
        elif "".join(plain).strip():
            out.append(_stamp(begin, "[", "]") + "".join(plain).strip())
    return "\n".join(out) + ("\n" if out else "")


# YouLyPlus: the community LyricsPlus servers. They come and go, so all are asked at once and the first answer wins.

_YOULY = ("https://lyricsplus.prjktla.my.id", "https://lyricsplus.atomix.one", "https://lyricsplus.binimum.org",
          "https://lyricsplus-seven.vercel.app", "https://lyrics-plus-backend.vercel.app")


def _youly_read(url: str) -> str:
    """One server's answer as LRC with a time before each word, or an exception when it has nothing."""
    lines = _json(url, referer="").get("lyrics")
    if not lines:
        raise _NotFound()
    # some answers carry the words with every time at 0: that is plain text, not timed lyrics
    if len({int(ln.get("time") or 0) for ln in lines if int(ln.get("time") or 0) > 0}) < 4:
        plain = [ln.get("text", "").strip() for ln in lines if ln.get("text", "").strip()]
        if len(plain) < 8:
            raise _NotFound()
        return "\n".join(plain)
    out = []
    for ln in lines:
        at = ln.get("time")
        if at is None or at < 0 or not ln.get("text", "").strip():
            continue
        syl = [w for w in ln.get("syllabus") or [] if not w.get("isBackground") and "time" in w]     # singers behind the lead would overlap it
        row = _stamp(at, "[", "]")
        if syl:
            row += "".join(_stamp(w["time"], "<", ">") + w.get("text", "") for w in syl) + _stamp(syl[-1]["time"] + int(syl[-1].get("duration") or 0), "<", ">")
        else:
            row += ln["text"].strip()
        out.append(row)
    if len(out) < 8:
        raise _NotFound()
    return "\n".join(out) + "\n"


def _youly(artist: str, title: str, album: str, dur: int, also) -> str:
    q = f"v2/lyrics/get?title={_q(title)}&artist={_q(artist)}" + (f"&duration={dur}" if dur > 0 else "") + (f"&album={_q(album)}" if album else "")
    box: list[str] = []
    left = [len(_YOULY)]
    done = threading.Event()

    def ask(base):
        try:
            got = _youly_read(f"{base}/{q}")
            if got and not box:
                box.append(got)
        except Exception:
            pass
        left[0] -= 1
        if box or left[0] == 0:
            done.set()

    for base in _YOULY:
        threading.Thread(target=ask, args=(base,), daemon=True).start()
    done.wait(4.0)
    return box[0] if box else ""


# in the order they win a tie
SOURCES = (
    ("Binimum", _binimum), ("YouLyPlus", _youly), ("Unison", _unison), ("LRCLIB", _lrclib),
    ("NetEase", _netease), ("Kugou", _kugou), ("QQ Music", _qq), ("lyrics.ovh", _ovh),
)

_WORD_TIMED = re.compile(r"<\d{1,3}:\d{2}[.:]\d+>")
_LINE_STAMP = re.compile(r"(?m)^\s*(\[\d{1,3}:\d{2}[.:]?\d*\])")
_LAST_STAMP = re.compile(r"(?m)^\s*\[(\d{1,3}):(\d{2})")


def _is_timed(lrc: str) -> bool:
    return len(set(_LINE_STAMP.findall(lrc))) >= 3


def _fits(lrc: str, dur: int) -> bool:
    """A timed answer whose last line is later than the song ends is from a longer recording, and would run late all the way."""
    if dur <= 0:
        return True
    last = max((int(m) * 60 + int(s) for m, s in _LAST_STAMP.findall(lrc)), default=None)
    return last is None or last <= dur + 4


def _cache_files(artist: str, title: str, album: str, dur: int) -> tuple[Path, Path]:
    raw = f"{artist}\x1f{title}\x1f{album}\x1f{dur}".lower()
    key = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return _CACHE_DIR / f"{key}.chain2.lrc", _CACHE_DIR / f"{key}.plain2.lrc"


def _ask_all(artist: str, title: str, album: str, dur: int, also) -> tuple[str, str | None]:
    # a title with "(feat. x)" or "[Remastered]" on it is often listed without
    clean = re.sub(r"\s*[(\[][^)\]]*[)\]]\s*", " ", title)
    clean = re.sub(r"\s+-\s+(remaster|live|instrumental).*", "", clean, flags=re.IGNORECASE).strip()
    names = list(dict.fromkeys(t for t in (title, clean) if t))
    n = len(SOURCES)
    results: list = [None] * n          # (lrc, error) once a source has answered

    def run(i: int):
        last = ("", None)
        for t in names:
            try:
                got = (SOURCES[i][1](artist, t, album, dur, also) or "", None)
            except Exception:
                got = ("", "network")
            if got[0] or got[1]:
                results[i] = got
                return
            last = got
        results[i] = last

    for i in range(n):
        threading.Thread(target=run, args=(i,), daemon=True).start()

    t0 = time.monotonic()
    deadline = DEADLINE_S
    best, best_rank, best_at = "", -2, n
    seen, failed, answered = [False] * n, 0, 0
    # Answers are taken as they come. Each one shortens the wait: a word-timed one from the first source ends it,
    # any other leaves a short moment for a better one to turn up.
    while time.monotonic() - t0 < deadline and not all(seen):
        for i in range(n):
            if seen[i] or results[i] is None:
                continue
            seen[i] = True
            answered += 1
            lrc, err = results[i]
            failed += err is not None
            if not lrc:
                continue
            now = time.monotonic() - t0
            if _WORD_TIMED.search(lrc) and _fits(lrc, dur):
                rank = 3
            elif _is_timed(lrc):
                rank = 2 if _fits(lrc, dur) else -1
            else:
                rank = 0
            if rank > best_rank or (rank == best_rank and i < best_at):
                best, best_rank, best_at = f"[by:{SOURCES[i][0]}]\n{lrc}", rank, i
            if rank == 3:
                if i == 0:
                    deadline = 0.0
                else:
                    deadline = min(deadline, now + 0.4)
            elif rank == 2:
                deadline = min(deadline, now + (0.5 if i == 0 else 0.8))
            elif rank == 0 and best_rank == 0:
                deadline = min(deadline, now + 1.2)
        time.sleep(0.015)
    if best:
        return best, None
    # "could not reach" only when what answered all failed on the network, or nothing answered in time
    return "", ("network" if answered == 0 or failed == answered else None)


def fetch(artist: str, title: str, album: str = "", duration: int = 0, also=(), fresh: bool = False) -> tuple[str, str | None]:
    """(LRC text, error) for a track. Text is "" when nothing was found, and begins with a [by:source] line when there is
    some. error is None on a definitive answer and "network" when no source could be reached, so the UI can tell "no
    lyrics exist" from "offline". `artist` is the name as the file's tag has it, which also keys the cache; each of `also`
    (other ways to name the artists) is tried when that finds nothing. `fresh` skips the cache and replaces what it has."""
    if not title:
        return "", None
    dur = int(duration or 0)
    timed, plain = _cache_files(artist, title, album, dur)
    if fresh:
        for f in (timed, plain):
            try:
                f.unlink()
            except OSError:
                pass
    else:
        try:
            if timed.exists():
                return timed.read_text(encoding="utf-8"), None
            if plain.exists() and time.time() - plain.stat().st_mtime < _PLAIN_DAYS * 86400:
                return plain.read_text(encoding="utf-8"), None
        except Exception:
            pass

    lrc, err = _ask_all(artist, title, album, dur, tuple(a for a in also if a))
    if lrc:
        body = lrc.split("\n", 1)[1] if lrc.startswith("[by:") else lrc
        try:
            _CACHE_DIR.mkdir(parents=True, exist_ok=True)
            safe_write.write_text(timed if (_WORD_TIMED.search(body) or _is_timed(body)) and _fits(body, dur) else plain, lrc)
        except Exception:
            from applog import log
            log.warning("could not save fetched lyrics", exc_info=True)
    return lrc, err
