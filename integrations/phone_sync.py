"""Phone sync: this computer's library for AudioCrate on a phone, over the home network.

Nothing here is specific to one person's machine: the folders come from the app's own library settings, the playlists from
its playlist tabs, every path is built with plat_paths, and the only things a person does are to switch sharing on and to
type the six digit code on the phone (or let the phone find this computer, which it does by itself). The protocol is a small
HTTP API, written down in docs/PHONE_SYNC.md, so other programs can speak it too.

* The index of the songs and videos (ported from the standalone indexer this replaces, so the phone sees the same fields),
  read with mutagen and ffprobe, kept between runs, rescanned every few seconds because only changed files are read again.
* A server on its own threads. A phone logs in with the device id and token it got when it was paired (HTTP Basic), and only
  addresses of the home network (private, loopback, link local, Tailscale) are answered at all. A file is served by the id the
  index gave it, never by a path, so nothing outside the index can be asked for.
* Pairing by a code that is shown here, lasts two minutes and is spent on first use; five wrong tries end it.
* Playlists both ways: the computer's tabs go to the phone, and the playlists a phone made come here, each kept where it
  was made (a tab on the computer for each, named after the phone).
* What a phone listened to comes here as play events.
There is no Qt in PhoneSyncCore; PhoneSync at the end wraps it for the window.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse, parse_qs

import plat_paths
from applog import log
from ffmpeg_util import ffmpeg_path
from player import AUDIO_EXTS, VIDEO_EXTS

try:
    import mutagen
    from mutagen.flac import Picture
except ImportError:          # tags are read by ffprobe then
    mutagen = None

try:
    from PIL import Image
except ImportError:
    Image = None

API_VERSION = 2
DEFAULT_PORT = 8745                      # TCP for the API (the next ones are tried when it is taken)
DISCOVERY_PORT = 8745                    # UDP, where a phone asks who is there; the answer says which TCP port to use
DISCOVERY_QUESTION = b'AUDIOCRATE-SYNC?'
PLAYABLE = {e.lower() for e in AUDIO_EXTS | VIDEO_EXTS}
COVER_STEMS = ('cover', 'folder', 'front')
COVER_EXTS = ('.jpg', '.jpeg', '.png')
ART_MAX_PX = 512
ART_QUALITY = 85
RESCAN_SECONDS = 15
CODE_SECONDS = 120
WAIT_SECONDS = 25
EMPTY_META = {'title': '', 'artist': '', 'album': '', 'albumArtist': '', 'genre': '', 'year': 0, 'trackNo': 0, 'durationMs': 0}
_ART_NAME = re.compile(r'[0-9a-f]{32}\.jpg')


def _dir() -> Path:
    return plat_paths.config_dir()


def _work() -> Path:
    return plat_paths.cache_dir() / 'phone_sync'


def _atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------------- settings

class Config:
    """phone_sync.json in the app's config folder: whether sharing is on, its port, the name shown to phones, and the
    phones that were paired (their token is kept only as a hash)."""

    def __init__(self, path: Path | None = None):
        self.path = path or _dir() / 'phone_sync.json'
        self.lock = threading.Lock()
        self.data = {'enabled': False, 'port': DEFAULT_PORT, 'name': '', 'devices': {}}
        try:
            self.data.update(json.loads(self.path.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            pass

    def save(self):
        with self.lock:
            _atomic(self.path, json.dumps(self.data, indent=1).encode('utf-8'))

    @property
    def name(self) -> str:
        return self.data.get('name') or socket.gethostname() or 'AudioCrate'


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------------------------------- the index

def _first(tags, key):
    values = tags.get(key) or []
    return str(values[0]).strip() if values else ''


def _ffprobe() -> str | None:
    ff = ffmpeg_path()
    if ff:
        sib = Path(ff).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
        if sib.exists():
            return str(sib)
    return shutil.which('ffprobe')


def _run(args, timeout, **kw):
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **kw)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _probe(path: str, meta: dict) -> bool:
    """Length and tags of a file mutagen cannot read (most video containers), by ffprobe."""
    exe = _ffprobe()
    if not exe:
        return False
    r = _run([exe, '-v', 'error', '-show_entries', 'format=duration:format_tags', '-of', 'json', path], 30, text=True)
    try:
        fmt = json.loads(r.stdout).get('format', {})
    except (AttributeError, ValueError):
        return False
    try:
        meta['durationMs'] = round(float(fmt.get('duration') or 0) * 1000)
    except ValueError:
        pass
    tags = {str(k).lower(): str(v).strip() for k, v in (fmt.get('tags') or {}).items()}
    meta.update(title=tags.get('title', ''), artist=tags.get('artist', ''), album=tags.get('album', ''),
                albumArtist=tags.get('album_artist', ''), genre=tags.get('genre', ''))
    year = re.match(r'\s*(\d{4})', tags.get('date', '') or tags.get('year', ''))
    if year:
        meta['year'] = int(year.group(1))
    return meta['durationMs'] > 0


def _video_frame(path: str, duration_ms: int) -> bytes | None:
    """A picture an eighth of the way into a video, as JPEG bytes."""
    exe = ffmpeg_path()
    if not exe:
        return None
    r = _run([exe, '-v', 'error', '-ss', '%.2f' % max(duration_ms / 8000.0, 0.0), '-i', path, '-frames:v', '1',
              '-vf', 'scale=%d:-2' % ART_MAX_PX, '-f', 'image2pipe', '-vcodec', 'mjpeg', '-'], 60)
    return (r.stdout or None) if r is not None else None


def _read_meta(path: str) -> tuple[dict, bool]:
    meta = dict(EMPTY_META)
    easy = None
    if mutagen is not None:
        try:
            easy = mutagen.File(path, easy=True)
        except Exception:
            easy = None
    if easy is None:
        return meta, _probe(path, meta)
    info = getattr(easy, 'info', None)
    if info is not None and getattr(info, 'length', 0):
        meta['durationMs'] = round(info.length * 1000)
    tags = easy.tags or {}
    meta.update(title=_first(tags, 'title'), artist=_first(tags, 'artist'), album=_first(tags, 'album'),
                albumArtist=_first(tags, 'albumartist'), genre=_first(tags, 'genre'))
    year = re.match(r'\s*(\d{4})', _first(tags, 'date'))
    if year:
        meta['year'] = int(year.group(1))
    track = _first(tags, 'tracknumber').split('/')[0].strip()
    if track.isdigit():
        meta['trackNo'] = int(track)
    if not meta['durationMs']:
        _probe(path, dict(meta))
    return meta, True


def _embedded_cover(path: str) -> bytes | None:
    if mutagen is None:
        return None
    try:
        audio = mutagen.File(path)
    except Exception:
        return None
    if audio is None:
        return None
    tags = audio.tags or {}
    found = [p.data for p in getattr(audio, 'pictures', [])]
    found += [tags[k].data for k in tags.keys() if str(k).startswith('APIC')]
    found += [bytes(c) for c in tags.get('covr', [])]
    for raw in tags.get('metadata_block_picture', []):
        try:
            found.append(Picture(base64.b64decode(raw)).data)
        except Exception:
            continue
    return found[0] if found else None


def _jpeg(data: bytes) -> bytes | None:
    if Image is None:
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert('RGB')
            im.thumbnail((ART_MAX_PX, ART_MAX_PX))
            out = io.BytesIO()
            im.save(out, 'JPEG', quality=ART_QUALITY)
            return out.getvalue()
    except Exception:
        return None


class Index:
    """The files this computer shares and what is known of each. scan() brings it up to date and returns a Snapshot."""

    def __init__(self, work: Path | None = None, library_json: Path | None = None, playlists_json: Path | None = None):
        self.work = work or _work()
        self.art = self.work / 'art'
        self.state_file = self.work / 'state.json'
        self.library_json = library_json or _dir() / 'library.json'
        self.playlists_json = playlists_json or _dir() / 'playlists.json'
        self.live: list[dict] | None = None              # the window's own tabs, when it provides them (see PhoneSync)
        self.state = {'files': {}, 'covers': {}}
        try:
            self.state.update(json.loads(self.state_file.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            pass

    # what to share
    def folders(self) -> list[Path]:
        try:
            data = json.loads(self.library_json.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        return [Path(p) for p in data.get('folders', []) if isinstance(p, str) and Path(p).is_dir()]

    def playlists(self) -> list[dict]:
        """The computer's playlist tabs: [{'name', 'sort', 'paths'}]. Tabs a phone made are not among them."""
        if self.live is not None:
            return [t for t in self.live if t['name']]
        try:
            data = json.loads(self.playlists_json.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        out = []
        for tab in data.get('tabs', []):
            name = str(tab.get('name', '')).strip()
            if tab.get('phone'):
                continue
            paths = [p for p in tab.get('paths', []) if isinstance(p, str)]
            sort = tab.get('sort')
            # only a plain ascending sort on one column can be shown as it is on the phone
            key = str(sort[0][0]) if (isinstance(sort, list) and len(sort) == 1 and isinstance(sort[0], list)
                                      and len(sort[0]) == 2 and sort[0][1] is False) else None
            if name:
                out.append({'name': name, 'sort': key, 'paths': paths})
        return out

    @staticmethod
    def _walk(folder: Path):
        for dirpath, dirnames, filenames in os.walk(str(folder)):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.') and not os.path.islink(os.path.join(dirpath, d)))
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if not name.startswith('.') and not os.path.islink(full) and os.path.splitext(name)[1].lower() in PLAYABLE:
                    yield full

    # reading
    def _entry(self, full: str, size: int, mtime: int) -> dict:
        meta, ok = _read_meta(full)
        cover = _embedded_cover(full)
        if cover is None and os.path.splitext(full)[1].lower() in {e.lower() for e in VIDEO_EXTS}:
            cover = _video_frame(full, meta['durationMs'])
        return {'size': size, 'mtime': mtime, 'meta': meta, 'ok': ok, 'art': self._store(cover) if cover else None}

    def _store(self, data: bytes) -> str | None:
        jpeg = _jpeg(data)
        if jpeg is None:
            return None
        name = hashlib.sha256(jpeg).hexdigest()[:32] + '.jpg'
        target = self.art / name
        if not target.is_file():
            _atomic(target, jpeg)
        return name

    def _present(self, name) -> bool:
        return name is None or (self.art / name).is_file()

    def _folder_cover(self, directory: str, memo: dict, covers: dict) -> str | None:
        if directory in memo:
            return memo[directory]
        result = None
        try:
            names = {n.lower(): n for n in os.listdir(directory)}
        except OSError:
            names = {}
        cover = next((os.path.join(directory, names[s + e]) for s in COVER_STEMS for e in COVER_EXTS if s + e in names), None)
        if cover:
            try:
                st = os.stat(cover)
                cached = self.state['covers'].get(directory)
                if cached and cached['file'] == cover and cached['size'] == st.st_size and cached['mtime'] == int(st.st_mtime) \
                        and self._present(cached['art']):
                    result = cached['art']
                else:
                    with open(cover, 'rb') as f:
                        result = self._store(f.read())
                covers[directory] = {'file': cover, 'size': st.st_size, 'mtime': int(st.st_mtime), 'art': result}
            except OSError:
                result = None
        memo[directory] = result
        return result

    def scan(self, cancel: threading.Event | None = None) -> 'Snapshot':
        folders = self.folders()
        playlists = self.playlists()
        wanted: list[str] = []
        seen = set()
        for folder in folders:
            for full in self._walk(folder):
                if full not in seen:
                    seen.add(full)
                    wanted.append(full)
        for tab in playlists:                          # what the tabs use from outside the library folders
            for p in tab['paths']:
                if p not in seen and os.path.isfile(p) and not os.path.islink(p) and os.path.splitext(p)[1].lower() in PLAYABLE:
                    seen.add(p)
                    wanted.append(p)
        old = self.state['files']
        files, covers, memo, tracks, by_id = {}, {}, {}, [], {}
        reads = 0
        for full in wanted:
            if cancel is not None and cancel.is_set():
                break
            try:
                st = os.stat(full)
            except OSError:
                continue
            entry = old.get(full)
            if not (entry and entry['size'] == st.st_size and entry['mtime'] == int(st.st_mtime) and self._present(entry['art'])):
                entry = self._entry(full, st.st_size, int(st.st_mtime))
                reads += 1
            files[full] = entry
            tid = hashlib.sha256(full.encode('utf-8')).hexdigest()[:16]
            meta = entry['meta']
            art = entry['art'] or self._folder_cover(os.path.dirname(full), memo, covers)
            tracks.append({
                'id': tid, 'path': '/files/%s/%s' % (tid, quote(os.path.basename(full))),
                'title': meta['title'] or Path(full).stem, 'artist': meta['artist'], 'album': meta['album'],
                'albumArtist': meta['albumArtist'], 'genre': meta['genre'], 'year': meta['year'], 'trackNo': meta['trackNo'],
                'durationMs': meta['durationMs'], 'format': Path(full).suffix[1:].lower(), 'size': entry['size'],
                'mtime': entry['mtime'], 'art': ('/art/' + art) if art else None})
            by_id[tid] = full
        tracks.sort(key=lambda t: t['id'])
        rows = []
        for tab in playlists:
            ids = [hashlib.sha256(p.encode('utf-8')).hexdigest()[:16] for p in tab['paths'] if p in files]
            rows.append({'name': tab['name'], 'sort': tab['sort'], 'origin': 'computer', 'tracks': ids})
        keep = {t['art'].rsplit('/', 1)[-1] for t in tracks if t['art']}
        if self.art.is_dir() and not (cancel is not None and cancel.is_set()):
            for p in self.art.iterdir():
                if _ART_NAME.fullmatch(p.name) and p.name not in keep:
                    p.unlink(missing_ok=True)
        self.state = {'files': files, 'covers': covers}
        if reads:
            _atomic(self.state_file, json.dumps(self.state).encode('utf-8'))
        return Snapshot(tracks, rows, by_id, reads)


@dataclass
class Snapshot:
    tracks: list
    playlists: list
    by_id: dict
    reads: int = 0
    digest: str = ''
    index_json: bytes = b''
    playlists_json: bytes = b''
    stamp: float = field(default_factory=time.time)

    def seal(self, generation: int, name: str) -> 'Snapshot':
        self.digest = hashlib.sha256(json.dumps([self.tracks, self.playlists], sort_keys=True).encode('utf-8')).hexdigest()
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.index_json = json.dumps({'version': API_VERSION, 'generated': now, 'generation': generation, 'name': name,
                                      'tracks': self.tracks}, ensure_ascii=False).encode('utf-8')
        self.playlists_json = json.dumps({'version': API_VERSION, 'generated': now, 'generation': generation,
                                          'playlists': self.playlists}, ensure_ascii=False).encode('utf-8')
        return self


# ---------------------------------------------------------------------------------------------------- the core

def lan_addresses() -> list[str]:
    """This computer's addresses on the networks it is on, the first being the one it would use to reach the internet."""
    found = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('192.0.2.1', 9))               # nothing is sent: this only picks the interface
        found.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found and not ip.startswith('127.'):
                found.append(ip)
    except OSError:
        pass
    return found


def private_address(ip: str) -> bool:
    """Is this a home network address (or this computer, or a Tailscale one)? Anything else is not answered."""
    try:
        a = ipaddress.ip_address(ip.split('%')[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_private or a.is_loopback or a.is_link_local or (a.version == 4 and a in ipaddress.ip_network('100.64.0.0/10'))


class PhoneSyncCore:
    """The index, the server, the pairing and the finder. start() and stop() are all a caller needs. Callbacks (called on
    server threads): on_change() when the index or playlists changed, on_playlists(device name, [{'name', 'paths'}]) when a
    phone sent its playlists, on_plays(device name, [event dicts]) when a phone sent what it played."""

    def __init__(self, config: Config | None = None, index: Index | None = None):
        self.config = config or Config()
        self.index = index or Index()
        self.snap = Snapshot([], [], {}).seal(0, self.config.name)
        self.generation = 0
        self.cond = threading.Condition()
        self.stop_event = threading.Event()
        self.wake = threading.Event()                  # set to look at the files and playlists now
        self.server: ThreadingHTTPServer | None = None
        self.threads: list[threading.Thread] = []
        self.udp: socket.socket | None = None
        self.code = ''
        self.code_until = 0.0
        self.code_tries = 0
        self.seen: dict[str, float] = {}
        self.scanned = False
        self.error = ''
        self.on_change = self.on_playlists = self.on_plays = lambda *a: None

    # ---- running
    @property
    def running(self) -> bool:
        return self.server is not None

    def start(self) -> bool:
        if self.running:
            return True
        self.error = ''
        self.stop_event.clear()
        self.wake.clear()
        first = int(self.config.data.get('port') or DEFAULT_PORT)
        handler = type('Handler', (_Handler,), {'core': self})
        err = None
        for port in range(first, first + 10):         # another program may have the port: the next free one does as well
            try:
                self.server = ThreadingHTTPServer(('', port), handler)
                self.server.daemon_threads = True
                break
            except OSError as e:
                err = e
        if self.server is None:
            self.error = "No port from %d to %d is free (%s)." % (first, first + 9, err.strerror or err)
            log.warning("phone sync: %s", self.error)
            return False
        self.config.data['port'] = port
        self._thread(self.server.serve_forever, 'phone-sync-http')
        self._thread(self._rescan_loop, 'phone-sync-scan')
        self._thread(self._discovery_loop, 'phone-sync-find')
        log.info("phone sync listening on %d", port)
        return True

    def _thread(self, fn, name):
        t = threading.Thread(target=fn, name=name, daemon=True)
        t.start()
        self.threads.append(t)

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        server, self.server = self.server, None
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()
            try:
                server.server_close()
            except OSError:
                pass
        if self.udp is not None:
            try:
                self.udp.close()
            except OSError:
                pass
            self.udp = None
        with self.cond:
            self.cond.notify_all()
        self.threads.clear()

    # ---- the index
    def refresh(self):
        """Look at the files and playlists once, now."""
        snap = self.index.scan(self.stop_event)
        digest = hashlib.sha256(json.dumps([snap.tracks, snap.playlists], sort_keys=True).encode('utf-8')).hexdigest()
        changed = False
        with self.cond:
            if digest != self.snap.digest or not self.scanned:
                self.generation += 1
                self.snap = snap.seal(self.generation, self.config.name)
                changed = True
            self.scanned = True
            if changed:
                self.cond.notify_all()
        if changed:
            try:
                self.on_change()
            except Exception:
                log.exception("phone sync on_change")

    def _rescan_loop(self):
        while not self.stop_event.is_set():
            try:
                self.refresh()
            except Exception:
                log.exception("phone sync scan")
            self.wake.wait(RESCAN_SECONDS)
            self.wake.clear()

    def wait_change(self, since: int, seconds: float = WAIT_SECONDS) -> int:
        end = time.monotonic() + seconds
        with self.cond:
            while self.generation <= since and not self.stop_event.is_set():
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            return self.generation

    # ---- finding this computer
    def _discovery_loop(self):
        port = DISCOVERY_PORT
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('', port))
            s.settimeout(1.0)
            self.udp = s
        except OSError as e:
            log.warning("phone sync: cannot listen for phones looking for this computer: %s", e)
            return
        while not self.stop_event.is_set():
            try:
                data, addr = s.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                return
            if data.strip() == DISCOVERY_QUESTION and private_address(addr[0]):
                reply = json.dumps({'app': 'audiocrate-sync', 'version': API_VERSION, 'name': self.config.name,
                                    'port': int(self.config.data['port'])}).encode('utf-8')
                try:
                    s.sendto(reply, addr)
                except OSError:
                    pass

    # ---- pairing
    def new_code(self) -> str:
        self.code = '%06d' % secrets.randbelow(1_000_000)
        self.code_until = time.monotonic() + CODE_SECONDS
        self.code_tries = 0
        return self.code

    def code_left(self) -> int:
        return max(0, int(self.code_until - time.monotonic())) if self.code else 0

    def pair(self, code: str, device_name: str) -> tuple[str, str] | None:
        """A device id and token for the right code, None for a wrong or spent one."""
        if not self.code or time.monotonic() > self.code_until or self.code_tries >= 5:
            self.code = ''
            return None
        if not hmac.compare_digest(code.strip(), self.code):
            self.code_tries += 1
            if self.code_tries >= 5:
                self.code = ''
            return None
        self.code = ''
        device_id = secrets.token_hex(6)
        token = secrets.token_urlsafe(24)
        with self.config.lock:
            self.config.data.setdefault('devices', {})[device_id] = {
                'name': (device_name or 'Phone')[:60], 'hash': token_hash(token), 'created': int(time.time()), 'seen': 0}
        self.config.save()
        return device_id, token

    def authorise(self, header: str) -> str | None:
        """The device id a Basic header belongs to, None when it is not a paired phone."""
        if not header.startswith('Basic '):
            return None
        try:
            user, _, token = base64.b64decode(header[6:]).decode('utf-8').partition(':')
        except (ValueError, UnicodeDecodeError):
            return None
        dev = self.config.data.get('devices', {}).get(user)
        if dev and hmac.compare_digest(dev['hash'], token_hash(token)):
            self.seen[user] = time.time()
            return user
        return None

    def forget(self, device_id: str):
        with self.config.lock:
            self.config.data.get('devices', {}).pop(device_id, None)
        self.config.save()
        shutil.rmtree(self._device_dir(device_id), ignore_errors=True)
        try:
            self.on_playlists(device_id, None)
        except Exception:
            log.exception("phone sync forget")

    def devices(self) -> list[dict]:
        out = []
        for i, d in self.config.data.get('devices', {}).items():
            out.append({'id': i, 'name': d['name'], 'created': d['created'], 'seen': max(d.get('seen', 0), int(self.seen.get(i, 0)))})
        return sorted(out, key=lambda d: d['name'].lower())

    def flush_seen(self):
        with self.config.lock:
            for i, t in self.seen.items():
                if i in self.config.data.get('devices', {}):
                    self.config.data['devices'][i]['seen'] = int(t)
        self.config.save()

    # ---- what phones send
    def _device_dir(self, device_id: str) -> Path:
        return _work() / 'devices' / re.sub(r'[^0-9a-f]', '', device_id)

    def put_playlists(self, device_id: str, body: dict) -> int:
        """Keep the playlists a phone sent (each {'id', 'name', 'tracks': [ids from the index]}) and tell the window.
        Tracks that are not in the index any more are left out. Returns how many playlists were kept."""
        lists = []
        for p in body.get('playlists', [])[:500]:
            name = str(p.get('name', '')).strip()[:120]
            ids = [str(t) for t in p.get('tracks', [])[:20000]]
            paths = [self.snap.by_id[i] for i in ids if i in self.snap.by_id]
            if name:
                lists.append({'id': str(p.get('id', ''))[:64], 'name': name, 'paths': paths, 'count': len(ids)})
        d = self._device_dir(device_id)
        d.mkdir(parents=True, exist_ok=True)
        _atomic(d / 'playlists.json', json.dumps(lists).encode('utf-8'))
        name = self.config.data['devices'][device_id]['name']
        try:
            self.on_playlists(name, lists)
        except Exception:
            log.exception("phone sync on_playlists")
        return len(lists)

    def phone_playlists(self) -> dict[str, list]:
        """{device name: playlists} from what was kept, for the window to show again after a restart."""
        out = {}
        for i, dev in self.config.data.get('devices', {}).items():
            try:
                out[dev['name']] = json.loads((self._device_dir(i) / 'playlists.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
        return out

    def put_plays(self, device_id: str, body: dict) -> int:
        events = []
        for e in body.get('plays', [])[:5000]:
            tid = str(e.get('id', ''))
            if tid in self.snap.by_id:
                events.append({'path': self.snap.by_id[tid], 'at': int(e.get('at', 0)), 'listenedMs': int(e.get('listenedMs', 0)),
                               'counted': bool(e.get('counted', True))})
        if events:
            try:
                self.on_plays(self.config.data['devices'][device_id]['name'], events)
            except Exception:
                log.exception("phone sync on_plays")
        return len(events)

    def status(self) -> dict:
        port = int(self.config.data.get('port') or DEFAULT_PORT)
        return {'running': self.running, 'port': port, 'name': self.config.name, 'tracks': len(self.snap.tracks),
                'addresses': ['%s:%d' % (a, port) for a in lan_addresses()], 'scanned': self.scanned, 'error': self.error,
                'devices': self.devices(), 'code': self.code if self.code_left() else '', 'codeLeft': self.code_left()}


# ---------------------------------------------------------------------------------------------------- the server

class _Handler(BaseHTTPRequestHandler):
    core: PhoneSyncCore
    protocol_version = 'HTTP/1.1'
    server_version = 'AudioCrateSync/%d' % API_VERSION

    def log_message(self, fmt, *args):
        pass

    # ---- plumbing
    def _send(self, code: int, body: bytes = b'', ctype: str = 'application/json', extra: dict | None = None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode('utf-8'))

    def _body(self) -> dict:
        n = int(self.headers.get('Content-Length') or 0)
        if n > 8 << 20:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _device(self) -> str | None:
        who = self.core.authorise(self.headers.get('Authorization', ''))
        if who is None:
            self._send(401, b'{"error":"not paired"}', extra={'WWW-Authenticate': 'Basic realm="AudioCrate"'})
        return who

    def _cached(self, body: bytes, stamp: float) -> bool:
        """Answer 304 when the phone has this version already. Returns True when it did."""
        since = self.headers.get('If-Modified-Since')
        if since:
            try:
                if int(stamp) <= int(parsedate_to_datetime(since).timestamp()):
                    self._send(304, extra={'Last-Modified': formatdate(stamp, usegmt=True)})
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _remote(self) -> bool:
        """True for a request that came through a tunnel or proxy (it says so in its headers), so from the internet and not
        from the network. Such a request can use a login but cannot pair: the code is for a phone next to the computer."""
        return any(self.headers.get(h) for h in ('Cf-Connecting-Ip', 'X-Forwarded-For', 'Forwarded', 'X-Real-Ip'))

    def end_headers(self):
        if self._remote():
            self.send_header('Cache-Control', 'private, no-store')      # a proxy in the way must not keep a song or a list
        super().end_headers()

    def handle_one_request(self):
        try:
            if not private_address(self.client_address[0]):
                self.close_connection = True
                return
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    # ---- routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        core = self.core
        if path == '/health':
            return self._json({'app': 'audiocrate-sync', 'version': API_VERSION, 'name': core.config.name,
                               'tracks': len(core.snap.tracks), 'generation': core.generation,
                               'away': core.config.data.get('away', '')})
        if (who := self._device()) is None:
            return
        if path == '/index.json':
            snap = core.snap
            if self._cached(snap.index_json, snap.stamp):
                return
            return self._send(200, snap.index_json, extra={'Last-Modified': formatdate(snap.stamp, usegmt=True)})
        if path == '/playlists.json':
            snap = core.snap
            if self._cached(snap.playlists_json, snap.stamp):
                return
            return self._send(200, snap.playlists_json, extra={'Last-Modified': formatdate(snap.stamp, usegmt=True)})
        if path == '/wait':
            since = int((parse_qs(url.query).get('generation') or ['0'])[0] or 0)
            return self._json({'generation': core.wait_change(since)})
        if path.startswith('/art/'):
            name = unquote(path[5:])
            if not _ART_NAME.fullmatch(name):
                return self._send(404)
            return self._file(core.index.art / name, 'image/jpeg')
        if path.startswith('/files/'):
            parts = path[7:].split('/', 1)
            full = core.snap.by_id.get(parts[0])
            if not full:
                return self._send(404)
            ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
            return self._file(Path(full), ctype)
        self._send(404)

    def do_POST(self):
        path = urlparse(self.path).path
        core = self.core
        if path == '/pair':
            if self._remote():
                return self._json({'error': 'pair on the home network'}, 403)
            body = self._body()
            got = core.pair(str(body.get('code', '')), str(body.get('device', '')))
            if got is None:
                return self._json({'error': 'wrong or expired code'}, 403)
            return self._json({'deviceId': got[0], 'token': got[1], 'name': core.config.name, 'version': API_VERSION})
        if (who := self._device()) is None:
            return
        if path == '/device/plays':
            return self._json({'kept': core.put_plays(who, self._body())})
        self._send(404)

    def do_PUT(self):
        path = urlparse(self.path).path
        if (who := self._device()) is None:
            return
        if path == '/device/playlists':
            return self._json({'kept': self.core.put_playlists(who, self._body())})
        self._send(404)

    def _file(self, path: Path, ctype: str):
        try:
            size = path.stat().st_size
            f = open(path, 'rb')
        except OSError:
            return self._send(404)
        with f:
            start, end, code = 0, size - 1, 200
            rng = self.headers.get('Range')
            m = re.fullmatch(r'bytes=(\d*)-(\d*)', rng or '')
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:                                           # the last n bytes
                    start = max(size - int(m.group(2)), 0)
                if start >= size or start > end:
                    return self._send(416, extra={'Content-Range': 'bytes */%d' % size})
                code = 206
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(end - start + 1))
            if code == 206:
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
            self.end_headers()
            if self.command == 'HEAD':
                return
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 18, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


# ---------------------------------------------------------------------------------------------------- for the window

try:
    from PySide6.QtCore import QObject, Signal
except ImportError:                                  # the core can be used without Qt
    QObject = object
    Signal = None


if Signal is not None:
    class PhoneSync(QObject):
        """PhoneSyncCore for the window: its callbacks arrive as signals, which Qt delivers on the GUI thread."""
        changed = Signal()                           # the index or the playlists changed, or sharing was switched
        phone_playlists = Signal(str, object)        # device name, [{'id','name','paths'}] (None: forgotten)
        plays = Signal(str, object)                  # device name, [{'path','at','listenedMs','counted'}]

        def __init__(self, parent=None):
            super().__init__(parent)
            self.core = PhoneSyncCore()
            self.core.on_change = lambda: self.changed.emit()
            self.core.on_playlists = lambda name, lists: self.phone_playlists.emit(name, lists)
            self.core.on_plays = lambda name, events: self.plays.emit(name, events)

        def provide_playlists(self, fn, seconds: float = 4.0):
            """fn() returns the computer's own playlist tabs ([{'name','sort','paths'}]); it is asked every few seconds on
            the GUI thread and the phones hear of a change soon after it."""
            from PySide6.QtCore import QTimer
            self._provider = fn
            self._timer = QTimer(self)
            self._timer.setInterval(int(seconds * 1000))
            self._timer.timeout.connect(self._poll_playlists)
            self._timer.start()

        def _poll_playlists(self):
            if not self.core.running:
                return
            try:
                tabs = self._provider()
            except Exception:
                log.exception("phone sync playlists")
                return
            if tabs != self.core.index.live:
                self.core.index.live = tabs
                self.core.wake.set()

        def start_if_enabled(self):
            if self.core.config.data.get('enabled'):
                self.core.start()

        def set_enabled(self, on: bool) -> bool:
            self.core.config.data['enabled'] = bool(on)
            self.core.config.save()
            ok = self.core.start() if on else (self.core.stop() or True)
            if not ok:
                self.core.config.data['enabled'] = False
                self.core.config.save()
            self.changed.emit()
            return ok

        def shutdown(self):
            if self.core.running:
                self.core.flush_seen()
            self.core.stop()
