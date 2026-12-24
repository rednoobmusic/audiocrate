from __future__ import annotations
import json
import re
import threading
from bisect import bisect_right
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QLabel, QScrollArea, QSizePolicy,
    QMenu, QSlider, QWidgetAction, QHBoxLayout, QToolButton,
)
from PySide6.QtCore import (
    Qt, QTimer, Signal, QPropertyAnimation, QEasingCurve, QRect,
)
from PySide6.QtGui  import QFont, QColor, QPainter, QFontMetrics

import plat_paths
import safe_write
from player import Player
from steady_label import SteadyLabel

try:
    from shiboken6 import isValid as _qt_valid
except ImportError:
    def _qt_valid(obj) -> bool:
        return obj is not None


_TS_RE   = re.compile(r'\[(\d{1,3}):(\d{2})(?:[.:](\d+))?\]')
_META_RE = re.compile(r'^\[(?:ar|ti|al|by|offset|length|re|ve)\s*:', re.IGNORECASE)
_WORD_RE = re.compile(r'<\d{1,3}:\d{2}(?:[.:]\d+)?>')      # the time before each word of word-timed lyrics
_BY_RE   = re.compile(r'^\[by:([^\]]*)\]\r?\n')              # fetch() names its source on the first line
_STEP_MS = 100
_OFFSET_MAX = 5000
_CREDIT = re.compile(
    r"^\s*(lyrics?|words?|music|composed|composers?|composition|written|writers?|songwriters?|lyricists?|produced|producers?|"
    r"production|executive producer|arranged|arrangements?|arrangers?|mixed|mixing|mastered|mastering|engineer(ed)?|recorded|"
    r"recording|publish(er|ing)|label|vocals?|backing vocals?|guitars?|bass|drums|keys|keyboards?|programm(ed|ing)|strings|"
    r"translat(ed|ion)|original|cover|isrc|op|sp|作词|作曲|编曲|制作人?|监制|混音|母带|录音|吉他|贝斯|鼓|和声|歌词|词|曲)"
    r"\s*(by)?\s*[:：]", re.IGNORECASE)


def _without_credits(lines: list[tuple[int, str]], title: str) -> list[tuple[int, str]]:
    """Drops the credits that come in the lyrics themselves: "Title - Artist" first, then "Lyrics by: ...", "Composed by: ...",
    and the same at the end. They are timed like lyrics and would be taken for the line being sung."""
    if len(lines) < 6:
        return lines

    def head(i: int) -> bool:
        t = lines[i][1]
        return bool(_CREDIT.search(t)) or (i == 0 and bool(title) and title.lower() in t.lower() and " - " in t)
    a = 0
    while a < len(lines) - 3 and head(a):
        a += 1
    b = len(lines)
    while b > a + 3 and _CREDIT.search(lines[b - 1][1]):
        b -= 1
    return lines[a:b]


def _say(text: str) -> str:
    """How a line in another script is said, in Latin letters ("" when it already is, or unidecode is not installed)."""
    if not any(c.isalpha() and ord(c) > 0x24F for c in text):
        return ""
    try:
        from unidecode import unidecode
    except ImportError:
        return ""
    out = unidecode(text).strip()
    return "" if out.lower() == text.lower() else out


def _can_romanize() -> bool:
    try:
        import unidecode  # noqa: F401
        return True
    except ImportError:
        return False


_PREFS = plat_paths.config_dir() / "lyrics_prefs.json"


def _load_prefs() -> dict:
    try:
        d = json.loads(_PREFS.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_prefs(d: dict) -> None:
    try:
        _PREFS.parent.mkdir(parents=True, exist_ok=True)
        safe_write.write_text(_PREFS, json.dumps(d))
    except Exception:
        from applog import log
        log.warning("could not save the lyrics settings", exc_info=True)


def _parse_lrc(text: str) -> list[tuple[int, str]]:
    lines = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw or _META_RE.match(raw):
            continue
        timestamps: list[int] = []
        last_end = 0
        for m in _TS_RE.finditer(raw):
            mm      = int(m.group(1))
            ss      = int(m.group(2))
            frac    = m.group(3) or "0"
            frac_ms = int(frac.ljust(3, "0")[:3])
            timestamps.append((mm * 60 + ss) * 1000 + frac_ms)
            last_end = m.end()
        if not timestamps:
            continue
        lyric = _WORD_RE.sub("", raw[last_end:]).strip()
        if lyric:
            for ms in timestamps:
                lines.append((ms, lyric))
    return sorted(lines, key=lambda x: x[0])


def _try_lrc_file(path: Path) -> list[tuple[int, str]]:
    lrc_path = path.with_suffix(".lrc")
    if not lrc_path.exists():
        return []
    try:
        raw    = lrc_path.read_text(encoding="utf-8-sig", errors="replace")
        parsed = _parse_lrc(raw)
        if parsed:
            return parsed
        stripped = raw.strip()
        if stripped:
            return [(0, stripped)]
    except Exception:
        pass
    return []


def _extract_lyrics(path: Path) -> list[tuple[int, str]]:
    lrc = _try_lrc_file(path)
    if lrc:
        return lrc
    try:
        from mutagen import File as MFile
        f = MFile(str(path))
        if f is None or f.tags is None:
            return []
        tags = f.tags

        for key in tags.keys():
            if key.startswith("SYLT"):
                synced = getattr(tags[key], "text", None)
                if synced and isinstance(synced, (list, tuple)):
                    try:
                        pairs = [(ms, txt) for txt, ms in synced
                                 if isinstance(txt, str) and isinstance(ms, int) and txt.strip()]
                        if pairs:
                            return sorted(pairs, key=lambda x: x[0])
                    except (TypeError, ValueError):
                        pass

        for key in tags.keys():
            if key.startswith("USLT"):
                raw = getattr(tags[key], "text", None)
                if raw and raw.strip():
                    parsed = _parse_lrc(raw)
                    if parsed:
                        return parsed
                    return [(0, raw.strip())]

        for lrc_key in ("©lyr", "lyrics", "LYRICS"):
            if lrc_key in tags:
                val = tags[lrc_key]
                raw = str(val[0]) if isinstance(val, list) else str(val)
                if raw.strip():
                    parsed = _parse_lrc(raw)
                    if parsed:
                        return parsed
                    return [(0, raw.strip())]

    except Exception:
        pass
    return []


def _active_idx(lines: list[tuple[int, str]], pos_ms: int) -> int:
    idx = -1
    for i, (ms, _) in enumerate(lines):
        if ms <= pos_ms:
            idx = i
        else:
            break
    return idx


_PADDING_H = 28
_PADDING_V = 16
_LINE_GAP  = 14


def _lerp_color(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        int(a.red()   + (b.red()   - a.red())   * t),
        int(a.green() + (b.green() - a.green()) * t),
        int(a.blue()  + (b.blue()  - a.blue())  * t),
    )


def _target_color(dist: int, palette, synced: bool) -> QColor:
    if not synced or dist == 0:
        return palette.text().color()
    # Lerp from the text colour toward the window colour. Kept fully opaque so
    # far lines never fade into the backdrop.
    fg  = palette.text().color()
    bg  = palette.window().color()
    # blend factors per distance: 1=30%, 2=50%, 3=65%, 4+=75% toward bg
    blends = [0.30, 0.50, 0.65, 0.75]
    t = blends[min(dist - 1, len(blends) - 1)]
    return QColor(
        int(fg.red()   + (bg.red()   - fg.red())   * t),
        int(fg.green() + (bg.green() - fg.green()) * t),
        int(fg.blue()  + (bg.blue()  - fg.blue())  * t),
    )


def _target_size(dist: int, base_size: int, synced: bool) -> float:
    if not synced or dist == 0:
        return float(base_size + 4)
    return float(base_size)


class _AnimState:
    def __init__(self):
        self.color_t: float = 0.0
        self.size_t:  float = 0.0
        self.from_color: QColor | None = None
        self.to_color:   QColor | None = None
        self.from_size:  float = 0.0
        self.to_size:    float = 0.0
        self.cur_color:  QColor | None = None
        self.cur_size:   float = 0.0


class _LyricsCanvas(QWidget):
    line_clicked = Signal(int)          # a click on a line of synced lyrics: its index

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lines:      list[str]       = []
        self._said:       list[str]       = []
        self._active:     int             = -1
        self._prev_active: int            = -1
        self._font_size:  int             = 18
        self._synced:     bool            = False
        self._row_tops:   list[int]       = []
        self._row_heights: list[int]      = []
        self._anim_states: list[_AnimState] = []
        self._anim_t:     float           = 0.0
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumWidth(100)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._anim_tick)

    def set_lines(self, lines: list[str], synced: bool, said: list[str] | None = None):
        self._lines      = lines
        self._said       = said or [""] * len(lines)
        self._synced     = synced
        self._active     = -1
        self._prev_active = -1
        self._anim_states = [_AnimState() for _ in lines]
        self._anim_timer.stop()
        if synced:
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()
        self._relayout()

    def set_active(self, idx: int):
        if idx == self._active:
            return
        self._prev_active = self._active
        self._active      = idx
        self._start_anim()
        self._relayout()

    def set_font_size(self, pt: int):
        self._font_size = pt
        self._anim_states = [_AnimState() for _ in self._lines]
        self._relayout()

    def _active_font_size(self) -> float:
        return float(self._font_size + 4)

    def _norm_font_size(self) -> float:
        return float(self._font_size)

    def _make_font(self, size_pt: float, bold: bool) -> QFont:
        f = QFont()
        f.setPointSizeF(max(1.0, size_pt))
        f.setBold(bold)
        return f

    def _text_height(self, text: str, font: QFont, avail_w: int) -> int:
        fm = QFontMetrics(font)
        r  = fm.boundingRect(QRect(0, 0, max(1, avail_w), 9999),
                              Qt.TextWordWrap | Qt.AlignLeft, text)
        return r.height()

    def _start_anim(self):
        pal = self.palette()
        for i, st in enumerate(self._anim_states):
            new_dist  = abs(i - self._active) if (self._synced and self._active >= 0) else 0
            prev_dist = abs(i - self._prev_active) if (self._synced and self._prev_active >= 0) else 0

            st.from_color = st.cur_color if st.cur_color else _target_color(prev_dist, pal, self._synced)
            st.to_color   = _target_color(new_dist, pal, self._synced)
            st.from_size  = st.cur_size if st.cur_size > 0 else _target_size(prev_dist, self._font_size, self._synced)
            st.to_size    = _target_size(new_dist, self._font_size, self._synced)
            st.color_t    = 0.0
            st.size_t     = 0.0

        self._anim_timer.start()

    def _anim_tick(self):
        speed = 0.09
        all_done = True
        for st in self._anim_states:
            st.color_t = min(1.0, st.color_t + speed)
            st.size_t  = min(1.0, st.size_t  + speed)
            if st.color_t < 1.0 or st.size_t < 1.0:
                all_done = False
            if st.from_color and st.to_color:
                st.cur_color = _lerp_color(st.from_color, st.to_color, st.color_t)
            else:
                st.cur_color = st.to_color
            if st.from_size > 0:
                st.cur_size = st.from_size + (st.to_size - st.from_size) * st.size_t
            else:
                st.cur_size = st.to_size
        if all_done:
            self._anim_timer.stop()
        self._relayout()

    def _relayout(self):
        w     = max(1, self.width())
        avail = max(1, w - _PADDING_H * 2)
        tops  = []
        heights = []
        y     = _PADDING_V

        for i, txt in enumerate(self._lines):
            tops.append(y)
            size = self._cur_size(i)
            bold = (not self._synced) or (i == self._active)
            font = self._make_font(size, bold)
            heights.append(self._text_height(txt, font, avail) + self._said_height(i, size, avail))
            y   += heights[-1] + _LINE_GAP

        self._row_tops = tops
        self._row_heights = heights
        self.setMinimumHeight(y + _PADDING_V)
        self.update()

    def _said_font(self, size: float) -> QFont:
        return self._make_font(size * 0.7, False)

    def _said_height(self, i: int, size: float, avail: int) -> int:
        """The romanized line under line i, with the space above it, or 0."""
        return self._text_height(self._said[i], self._said_font(size), avail) + 2 if i < len(self._said) and self._said[i] else 0

    def _cur_size(self, i: int) -> float:
        if i < len(self._anim_states) and self._anim_states[i].cur_size > 0:
            return self._anim_states[i].cur_size
        dist = abs(i - self._active) if (self._synced and self._active >= 0) else 0
        return _target_size(dist, self._font_size, self._synced)

    def _cur_color(self, i: int) -> QColor:
        if i < len(self._anim_states) and self._anim_states[i].cur_color:
            return self._anim_states[i].cur_color
        pal  = self.palette()
        dist = abs(i - self._active) if (self._synced and self._active >= 0) else 0
        return _target_color(dist, pal, self._synced)

    def resizeEvent(self, e):
        self._relayout()
        super().resizeEvent(e)

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton or not self._synced:
            return super().mousePressEvent(e)
        y = int(e.position().y())
        i = bisect_right(self._row_tops, y) - 1             # the gap under a line counts as the line
        if 0 <= i < len(self._lines) and y < self._row_tops[i] + self._row_heights[i] + _LINE_GAP:
            self.line_clicked.emit(i)

    def paintEvent(self, _):
        if not self._lines:
            return
        p     = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing)
        w     = self.width()
        avail = max(1, w - _PADDING_H * 2)

        for i, txt in enumerate(self._lines):
            if i >= len(self._row_tops):
                break
            size  = self._cur_size(i)
            bold  = (not self._synced) or (i == self._active)
            font  = self._make_font(size, bold)
            color = self._cur_color(i)
            h     = self._text_height(txt, font, avail)
            p.setFont(font)
            p.setPen(color)
            p.drawText(QRect(_PADDING_H, self._row_tops[i], avail, h),
                       Qt.TextWordWrap | Qt.AlignLeft, txt)
            if i < len(self._said) and self._said[i]:
                dim = QColor(color)
                dim.setAlphaF(0.7)
                p.setFont(self._said_font(size))
                p.setPen(dim)
                p.drawText(QRect(_PADDING_H, self._row_tops[i] + h + 2, avail, self._row_heights[i] - h - 2),
                           Qt.TextWordWrap | Qt.AlignLeft, self._said[i])

        p.end()

    def row_center_y(self, idx: int) -> int:
        if not self._row_tops or not (0 <= idx < len(self._row_tops)):
            return 0
        return self._row_tops[idx] + self._row_heights[idx] // 2


class LyricsWidget(QWidget):
    _lyrics_ready = Signal(list, object, str)   # (lines, error-string-or-None, name of the source)

    def __init__(self, player: Player, parent=None):
        super().__init__(parent)
        self._player    = player
        self._lines:    list[tuple[int, str]] = []
        self._cur_idx   = -2
        self._synced    = False
        self._font_size = 18
        self._source    = ""
        self._prefs     = _load_prefs()
        self._roman     = bool(self._prefs.get("roman")) and _can_romanize()
        self._offset_ms = 0                 # this song: positive lights the lines sooner
        self._build()

        self._lyrics_ready.connect(self._apply_lyrics)
        player.track_changed.connect(self._on_track_changed)
        player.position_changed.connect(self._on_position_changed)
        self._canvas.line_clicked.connect(self._on_line_clicked)

    def _on_line_clicked(self, idx: int):
        dur = self._player.duration_ms
        if dur <= 0:
            return
        ms = max(0, min(self._lines[idx][0] - self._offset_ms + 20, dur))      # a hair into the line, so the seek cannot land before it and light the line above
        self._player.seek(ms / dur)
        self._on_position_changed(0.0, ms, dur)             # also moves the highlight while paused

    def _on_track_changed(self, track):
        self._cur_idx = -2
        self._cur_path = track.path
        self._offset_ms = int(self._prefs.get("offsets", {}).get(str(track.path), 0))
        # clear the old track's lyrics right away and show an in-flight state, so
        # a slow fetch doesn't masquerade as "this song has no lyrics"
        self._scroll.hide()
        self._no_lyr.setText("Searching for lyrics…")
        self._no_lyr.show()
        threading.Thread(target=self._load, args=(track.path,), daemon=True).start()

    def _on_position_changed(self, frac: float, pos_ms: int, dur_ms: int):
        if not self._lines or not self._synced:
            return
        idx = _active_idx(self._lines, pos_ms + self._offset_ms)
        if idx == self._cur_idx:
            return
        self._cur_idx = idx
        self._canvas.set_active(idx)
        if idx >= 0:
            self._scroll_to(idx)

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._no_lyr = SteadyLabel()          # its text changes with the search, which must not change the panel's size
        self._no_lyr.setText("No lyrics")
        self._no_lyr.setAlignment(Qt.AlignCenter)
        self._no_lyr.setStyleSheet("font-style: italic;")
        root.addWidget(self._no_lyr, 1)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        self._canvas = _LyricsCanvas()
        self._scroll.setWidget(self._canvas)
        self._scroll.hide()
        root.addWidget(self._scroll, 1)

        self._scroll_anim = QPropertyAnimation(self._scroll.verticalScrollBar(), b"value", self)
        self._scroll_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._scroll_anim.setDuration(380)

        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._ctx_menu)

    def _ctx_menu(self, pos):
        m = QMenu(self)
        if self._source:
            m.addAction(f"Lyrics from {self._source}").setEnabled(False)
        m.addAction("Search again", self.retry_search)
        m.addSeparator()

        row = QWidget()
        hl  = QHBoxLayout(row)
        hl.setContentsMargins(12, 6, 12, 6)
        lbl = QLabel(f"Font size: {self._font_size}pt")
        lbl.setStyleSheet("min-width: 110px;")
        sl  = QSlider(Qt.Horizontal)
        sl.setRange(10, 36)
        sl.setValue(self._font_size)
        sl.setFixedWidth(130)
        sl.valueChanged.connect(lambda v: (lbl.setText(f"Font size: {v}pt"), self._set_font_size(v)))
        hl.addWidget(lbl)
        hl.addWidget(sl)
        wa = QWidgetAction(m)
        wa.setDefaultWidget(row)
        m.addAction(wa)

        if _can_romanize():
            rom = m.addAction("Romanization")
            rom.setCheckable(True)
            rom.setChecked(self._roman)
            rom.setToolTip("Show romanized text under each line")
            rom.toggled.connect(self._set_roman)

        trow = QWidget()
        tl   = QHBoxLayout(trow)
        tl.setContentsMargins(12, 6, 12, 6)
        name = QLabel("Timing")
        name.setStyleSheet("min-width: 110px;")
        val  = QToolButton()
        val.setAutoRaise(True)
        val.setFixedWidth(84)
        val.setToolTip("Click to reset. Plus lights the lines sooner, minus later, for this song only.")

        def show():
            val.setText(f"{'+' if self._offset_ms > 0 else ''}{self._offset_ms} ms")
        show()

        def nudge(d: int):
            self._set_offset(0 if d == 0 else self._offset_ms + d)
            show()
        less, more = QToolButton(), QToolButton()
        less.setText("\u2212")
        more.setText("+")
        less.clicked.connect(lambda: nudge(-_STEP_MS))
        more.clicked.connect(lambda: nudge(_STEP_MS))
        val.clicked.connect(lambda: nudge(0))
        for w in (name, less, val, more):
            tl.addWidget(w)
        ta = QWidgetAction(m)
        ta.setDefaultWidget(trow)
        m.addAction(ta)
        m.exec(self.mapToGlobal(pos))

    def _set_roman(self, on: bool):
        self._roman = bool(on)
        self._prefs["roman"] = self._roman
        _save_prefs(self._prefs)
        if self._lines:
            self._show_lines()

    def _set_offset(self, ms: int):
        self._offset_ms = max(-_OFFSET_MAX, min(_OFFSET_MAX, int(ms)))
        offs = self._prefs.setdefault("offsets", {})
        key = str(getattr(self, "_cur_path", ""))
        offs.pop(key, None)
        if self._offset_ms:
            offs[key] = self._offset_ms                     # most recent last, so the oldest go first
            while len(offs) > 500:
                offs.pop(next(iter(offs)))
        _save_prefs(self._prefs)
        self._cur_idx = -2
        self._on_position_changed(0.0, self._player.position_ms, self._player.duration_ms)

    def set_font_size(self, pt: int):
        self._font_size = pt
        self._canvas.set_font_size(pt)
        if self._cur_idx >= 0:
            self._scroll_to(self._cur_idx, animate=False)

    def _set_font_size(self, pt: int):
        self.set_font_size(pt)

    def _load(self, path: Path, fresh: bool = False):
        result, err, source = ([], None, "") if fresh else (_extract_lyrics(path), None, "")
        title = path.stem
        if not result:
            result, err, source, title = self._fetch_online(path, fresh)
        # drop stale results: a slow fetch for a track the user already skipped
        if _qt_valid(self) and path == getattr(self, "_cur_path", path):
            self._lyrics_ready.emit(_without_credits(result, title), err, source)

    def _fetch_online(self, path: Path, fresh: bool = False):
        """Ask the online sources when there are no local or embedded lyrics (cached, runs on this worker).
        Returns (lines, error, source, title) so offline reads differently from 'no lyrics'."""
        title = path.stem
        try:
            import library_cache, lyrics_fetch
            t = library_cache.get_tags(path)
            raw = t.get("raw") or [""]
            title = t.get("title", "") or title
            lrc, err = lyrics_fetch.fetch(raw[0], title, t.get("album", ""), int(t.get("duration", 0) or 0),
                                          also=(t.get("artist", ""), *t.get("artists", [])[:1]), fresh=fresh)
            if lrc:
                by = _BY_RE.match(lrc)
                if by:
                    lrc = lrc[by.end():]
                parsed = _parse_lrc(lrc)
                return (parsed if parsed else [(0, lrc.strip())]), None, (by.group(1) if by else ""), title
            return [], err, "", title
        except Exception:
            return [], None, "", title

    def retry_search(self):
        """Look the current track up again, for example after the network came back. The cache is skipped."""
        p = getattr(self, "_cur_path", None)
        if p is None:
            return
        self._scroll.hide()
        self._no_lyr.setText("Searching for lyrics…")
        self._no_lyr.show()
        threading.Thread(target=self._load, args=(p, True), daemon=True).start()

    def _apply_lyrics(self, lines: list, err=None, source: str = ""):
        self._lines   = lines
        self._source  = source
        self._cur_idx = -2

        if not lines:
            self._scroll.hide()
            self._no_lyr.setText(
                "Couldn't reach the lyrics sources. Check your connection.\n(right-click, then Search again)"
                if err == "network" else "No lyrics found")
            self._no_lyr.show()
            return

        self._synced = len(lines) > 1 or lines[0][0] > 0      # one line at 0:00 is plain text, but a first line at 0:00 is just a title line
        self._show_lines()
        self._scroll.verticalScrollBar().setValue(0)

        if self._synced:
            idx = _active_idx(lines, self._player.position_ms + self._offset_ms)
            self._cur_idx = idx
            self._canvas.set_active(idx)
            if idx >= 0:
                self._scroll_to(idx, animate=False)

    def _show_lines(self):
        """Put the lines on the canvas, with their romanization under them when that is on."""
        texts = [txt for _, txt in self._lines]
        said = [_say(t) for t in texts] if self._roman else None
        self._canvas.set_font_size(self._font_size)
        self._canvas.set_lines(texts, self._synced, said)
        self._no_lyr.hide()
        self._scroll.show()
        if self._cur_idx >= 0:
            self._canvas.set_active(self._cur_idx)
            self._scroll_to(self._cur_idx, animate=False)

    def _scroll_to(self, idx: int, animate: bool = True):
        self._canvas.set_active(idx)
        center_y   = self._canvas.row_center_y(idx)
        viewport_h = self._scroll.viewport().height()
        target     = max(0, center_y - viewport_h // 2)
        target     = min(target, self._scroll.verticalScrollBar().maximum())
        if animate:
            self._scroll_anim.stop()
            self._scroll_anim.setStartValue(self._scroll.verticalScrollBar().value())
            self._scroll_anim.setEndValue(target)
            self._scroll_anim.start()
        else:
            self._scroll.verticalScrollBar().setValue(target)
