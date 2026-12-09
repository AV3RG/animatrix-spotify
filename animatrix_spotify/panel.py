"""Panel output: streams what is playing to an LED Arcade panel (16x16 IKEA OBEGRANSAD
on an ESP32, github.com/AV3RG/led-arcade), so the panel can show its own beat-synced
visualizer and switch to it while music plays. Over the panel's USB cable when it is
plugged into this machine (`panel_serial`, SLIP framed), else UDP over Wi-Fi.

Packets ('L' 'A', version 1, type; little endian), matching the firmware's link.h:
  1 beat: flags (bit0 playing, bit1 has beat data) | track u32 | progress u16 0-10000 | bands[9] | kick
  2 meta: track u32 | len | title | len | artist      (ASCII, each <= 48 bytes)
  3 art:  track u32 | 256 bytes, 16x16 greyscale, row-major
  4 word: track u32 | index u16 (0xFFFF = none now) | ms left u16 | len | text (ASCII, <= 24 bytes)
  5 line: track u32 | index u16 (0xFFFF = none) | word u8 (0xFF = not started) | ms until it starts u16
          | flags (bit0: after a break) | len | text (<= 120 bytes: words of font characters, one space apart)
  6 next: track u32 (playing now) | its length in s u16 | len | title | len | artist   (the track after it)
"""
import ipaddress
import re
import socket
import struct
import threading
import time
import unicodedata
import zlib

import serial

try:
    import termios
    TermiosError = termios.error  # pyserial lets tcflush/ioctl errors through unwrapped
except ImportError:  # not on Linux (tests on other systems)
    class TermiosError(Exception):
        pass

PORT_ERRORS = (OSError, ValueError, TermiosError)
from PIL import Image, ImageOps

from . import analysis, lyrics

MAX_TEXT = 48
MAX_WORD = 24
MAX_LINE = 120
LINE_EVERY = 0.5       # a line is re-sent this often even when nothing changed (the panel counts down)
FPS = 30
LEAD = 0.08            # seconds: Wi-Fi hop, one panel frame and half a send interval; sync_offset_ms
                       # (the owner's correction for the lid) and panel_offset_ms come on top
META_EVERY = 2.0       # re-sent so a panel that rebooted or lost a packet catches up
ART_EVERY = 10.0
IDLE_EVERY = 1.0
RESOLVE_EVERY = 60.0   # a hostname is looked up again this often...
RETRY_EVERY = 5.0      # ...or this soon after a failed lookup (the last good address keeps working)
SERIAL_BAUD = 115200   # the panel's log port; packets use ~2.5 KB/s of it
SERIAL_RETRY = 5.0     # the USB port is tried again this often while it can't be opened or written
READ_EVERY = 1.0       # the panel's log lines come back on the same port; its 5 s "[stats]" line
CONFIRM_WITHIN = 12.0  # says "usb 1" while our packets arrive: without that this long, reopen


def wanted(cfg):
    """Whether a panel is set up at all: a Wi-Fi address or a USB port."""
    return bool(cfg.get("panel_host") or cfg.get("panel_serial"))


def slip(packet):
    """One packet as a SLIP frame (RFC 1055), as the panel's SlipDecoder reads it."""
    return b"\xc0" + packet.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc") + b"\xc0"


def open_serial(path):
    port = serial.Serial()
    port.port, port.baudrate, port.timeout, port.write_timeout = path, SERIAL_BAUD, 0, 0.5
    port.open()
    return port


class SerialLink:
    """The panel's USB port. Opening a port raises DTR and RTS together, which the ESP32's
    auto-reset circuit ignores; they are then released RTS first: "RTS on, DTR off" would pull
    EN low and reboot the panel (and DTR on with RTS off only touches GPIO0, unused after boot).

    Writing can succeed while the panel hears nothing (a garbled line, old firmware, another
    device at the path), so the panel's own stats line is the proof: `confirmed()` only while
    it said "usb 1" within CONFIRM_WITHIN; a port that stays unconfirmed that long is reopened."""

    def __init__(self, log, opener=open_serial):
        self.log, self.opener = log, opener
        self.port = self.path = None
        self.retry_at = -1e9
        self.read_at = -1e9
        self.opened_at = self.confirmed_at = None
        self.rx = b""
        self.last_err = None

    def close(self):
        if self.port is not None:
            try:
                self.port.close()
            except PORT_ERRORS:
                pass
            self.port = None
            self.confirmed_at = None

    def confirmed(self, now):
        return self.port is not None and self.confirmed_at is not None and now - self.confirmed_at < CONFIRM_WITHIN

    def _error(self, msg):
        if msg != self.last_err:
            self.log(msg)
            self.last_err = msg

    def _read(self, now):
        self.rx = (self.rx + self.port.read(4096))[-4096:]
        *lines, self.rx = self.rx.split(b"\n")
        for line in lines:
            if line.startswith(b"[stats]") and b" usb 1" in line:
                self.confirmed_at = now
                self.last_err = None

    def send(self, path, packet, now):
        """True if the packet went down the cable (see confirmed() for whether it arrives)."""
        if path != self.path:
            self.close()
            self.path, self.retry_at = path, -1e9
        if self.port is None:
            if now < self.retry_at:
                return False
            self.retry_at = now + SERIAL_RETRY
            port = None
            try:
                port = self.opener(path)
                port.rts = False
                port.dtr = False
            except PORT_ERRORS as e:
                if port is not None:
                    try:
                        port.close()
                    except PORT_ERRORS:
                        pass
                self._error(f"panel output: cannot open {path}: {e}")
                return False
            self.port, self.opened_at, self.confirmed_at, self.rx, self.read_at = port, now, None, b"", -1e9
        try:
            if now - self.read_at >= READ_EVERY:
                self.read_at = now
                self._read(now)
            if now - (self.confirmed_at or self.opened_at) >= CONFIRM_WITHIN:
                self._error(f"panel output: the panel is not hearing {path}; reopening it")
                self.close()
                self.retry_at = now
                return False
            self.port.write(slip(packet))
            return True
        except PORT_ERRORS as e:
            self._error(f"panel output: {path} failed: {e}")
            self.close()
            self.retry_at = now + SERIAL_RETRY
            return False


def track_key(track_id):
    """Stable non-zero 32-bit id for a Spotify track id (0 means 'no track' on the panel)."""
    return zlib.crc32(str(track_id).encode()) or 1


def panel_text(s):
    """What the panel's 3x5 font can try to draw: accents folded, other scripts dropped."""
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


_NOT_FONT = re.compile(r"[^A-Za-z0-9:./%'?-]")


def font_word(s):
    """One lyric word as the panel's font draws it: accents folded, anything else dropped (a space or
    an undrawable character would split or shift the words the panel counts)."""
    return _NOT_FONT.sub("", panel_text(s))


def _clamp(v, lo, hi):
    return max(lo, min(hi, int(round(v))))


def beat_packet(playing, has_beats, track, progress, bands, kick):
    flags = (1 if playing else 0) | (2 if has_beats else 0)
    prog = _clamp(progress * 10000, 0, 10000)
    body = bytes(_clamp(v, 0, 255) for v in list(bands)[:analysis.NB])
    return b"LA\x01\x01" + struct.pack("<BIH", flags, track, prog) + body + bytes([_clamp(kick, 0, 255)])


def meta_packet(track, title, artist):
    t = panel_text(title).encode()[:MAX_TEXT]
    a = panel_text(artist).encode()[:MAX_TEXT]
    return b"LA\x01\x02" + struct.pack("<I", track) + bytes([len(t)]) + t + bytes([len(a)]) + a


def word_packet(track, index, left_ms, text):
    """The lyric word being sung (index None: nothing right now)."""
    t = panel_text(text).encode()[:MAX_WORD]
    idx = 0xFFFF if index is None else _clamp(index, 0, 0xFFFE)
    return b"LA\x01\x04" + struct.pack("<IHH", track, idx, _clamp(left_ms, 0, 0xFFFF)) + bytes([len(t)]) + t


def line_packet(track, index, word, until_ms, after_break, texts):
    """The lyric line `index` (None: no line now); `word` indexes `texts`, None before it starts."""
    tokens, w = [], 0
    for j, t in enumerate(texts if index is not None else []):
        if j == word:
            w = len(tokens) if font_word(t) else max(len(tokens) - 1, 0)
        if font_word(t):
            tokens.append(font_word(t))
    text = " ".join(tokens).encode()
    while len(text) > MAX_LINE:
        tokens.pop()
        text = " ".join(tokens).encode()
    idx = 0xFFFF if index is None else _clamp(index, 0, 0xFFFE)
    wi = 0xFF if index is None or word is None else min(w, 0xFE)
    return (b"LA" + struct.pack("<IHBHB", track, idx, wi, _clamp(until_ms, 0, 0xFFFF), 1 if after_break else 0)
            + bytes([len(text)]) + text)


def next_packet(track, duration_s, title, artist):
    """What plays after `track` (which lasts duration_s)."""
    t = panel_text(title).encode()[:MAX_TEXT]
    a = panel_text(artist).encode()[:MAX_TEXT]
    return (b"LA" + struct.pack("<IH", track, _clamp(duration_s, 0, 0xFFFF))
            + bytes([len(t)]) + t + bytes([len(a)]) + a)


def art16(img):
    """Album art (a PIL image, any size) -> 256 brightness bytes for the 16x16 panel."""
    small = ImageOps.autocontrast(img.convert("L").resize((16, 16), Image.BOX), cutoff=1)
    return small.tobytes()


def art_packet(track, pixels):
    return b"LA\x01\x03" + struct.pack("<I", track) + bytes(pixels)


class PanelSender(threading.Thread):
    """Sends the poller's state to the panel about 30 times a second: down the USB cable
    (`panel_serial`) while it works, else to `panel_host` over Wi-Fi. Independent of the
    lid, so the panel keeps working when the matrix is off or missing. Makes no Spotify calls."""

    def __init__(self, poller, log, serial_opener=open_serial):
        super().__init__(daemon=True)
        self.poller = poller
        self.log = log
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.serial = SerialLink(log, serial_opener)
        self.via = None          # "USB" or "Wi-Fi": logged when it changes
        self.cfg, self.now = {}, 0.0
        self.addr = None
        self.target = None       # (host, port) the address was resolved for
        self.resolved_at = 0.0
        self.track = None
        self.meta_at = self.art_at = self.idle_at = self.next_at = -1e9
        self.line_key, self.line_at = None, -1e9
        self.lines_of = (None, [])  # (word list, its lines): regrouped when the word list changes
        self.last_err = None

    def close(self):
        self.sock.close()
        self.serial.close()

    def run(self):
        while True:
            started = time.monotonic()
            try:
                self.step(started)
            except Exception as e:  # never take the service down
                self._error(f"panel output failed: {e}")
            time.sleep(max(0.0, 1 / FPS - (time.monotonic() - started)))

    def _error(self, msg):
        if msg != self.last_err:
            self.log(msg)
            self.last_err = msg

    def _address(self, cfg, now):
        host, port = cfg.get("panel_host") or "", int(cfg.get("panel_port") or 4210)
        if not host:
            return None
        if (host, port) != self.target:
            self.target, self.addr, self.resolved_at = (host, port), None, -1e9
        try:
            ipaddress.ip_address(host)
            self._use(host, (host, port))  # a literal address needs no lookup
            return self.addr
        except ValueError:
            pass
        if now - self.resolved_at >= (RESOLVE_EVERY if self.addr else RETRY_EVERY):
            self.resolved_at = now
            try:
                self._use(host, socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4])
            except OSError as e:
                keep = " (still sending to the last address)" if self.addr else ""
                self.resolved_at = now - RESOLVE_EVERY + RETRY_EVERY  # try again soon
                self._error(f"panel output: cannot find {host}: {e}{keep}")
        return self.addr

    def _use(self, host, addr):
        if addr != self.addr:
            self.addr = addr
            self.log(f"panel output: sending to {host} ({addr[0]}:{addr[1]})")

    def _send(self, addr, packet):
        path = self.cfg.get("panel_serial") or ""
        if path and self.serial.send(path, packet, self.now) and self.serial.confirmed(self.now):
            self._via("USB", path)
            return
        if addr is None:  # not confirmed yet and no Wi-Fi address: the cable is all there is
            return
        try:
            self.sock.sendto(packet, addr)
            self.last_err = None
            self._via("Wi-Fi", f"{addr[0]}:{addr[1]}")
        except OSError as e:
            self._error(f"panel output: send failed: {e}")

    def _via(self, how, where):
        if how != self.via:
            if self.via or self.cfg.get("panel_serial"):
                self.log(f"panel output: over {how} ({where})")
            self.via = how

    def step(self, now):
        poller = self.poller
        cfg = poller.cfg
        self.cfg, self.now = cfg, now
        if not cfg.get("panel_serial"):
            self.serial.close()
        addr = self._address(cfg, now)
        if addr is None and not cfg.get("panel_serial"):
            return
        st, scene = poller.state, poller.scene
        paused_for = now - poller.paused_since if poller.paused_since else 0
        if not st or not scene or paused_for > cfg.get("pause_timeout", 45):
            self.track = None
            if now - self.idle_at >= IDLE_EVERY:
                self.idle_at = now
                self._send(addr, beat_packet(False, False, 0, 0, [0] * analysis.NB, 0))
            return

        track = track_key(st["id"])
        if track != self.track:
            self.track = track
            self.meta_at = self.art_at = self.next_at = -1e9
        if now - self.meta_at >= META_EVERY:
            self.meta_at = now
            self._send(addr, meta_packet(track, st["title"], st["artist"]))
        nxt = getattr(poller, "next_track", None)
        if nxt and getattr(poller, "next_for", None) == st["id"] and now - self.next_at >= META_EVERY:
            self.next_at = now
            self._send(addr, next_packet(track, st["duration_ms"] / 1000, nxt["title"], nxt["artist"]))
        if scene.art is not None and now - self.art_at >= ART_EVERY:
            self.art_at = now
            self._send(addr, art_packet(track, art16(scene.art)))

        pos = poller.position(now)
        progress = pos * 1000 / st["duration_ms"] if st["duration_ms"] else 0
        bands, kick = [0] * analysis.NB, 0
        beats = poller.analyzer.get(st["id"]) if cfg.get("beat_sync", True) else None
        has_beats = False
        if beats is not None and st["playing"]:
            offset = (cfg.get("sync_offset_ms", 0) + cfg.get("panel_offset_ms", 0)) / 1000
            i = int((pos + LEAD + offset) * analysis.FPS)
            if 0 <= i < len(beats):
                row = beats[i]
                bands, kick, has_beats = row[:analysis.NB], row[analysis.NB], True
        self._send(addr, beat_packet(st["playing"], has_beats, track, progress, bands, kick))

        store = getattr(poller, "lyrics", None)
        words = store.get(st["id"]) if store else None
        if words:
            t = (pos + LEAD + (cfg.get("sync_offset_ms", 0) + cfg.get("panel_offset_ms", 0)) / 1000) * 1000
            hit = lyrics.word_at(words, t) if st["playing"] else None
            if hit:
                i, (start, end, text, *_) = hit
                self._send(addr, word_packet(track, i, end - t, text))
            else:
                self._send(addr, word_packet(track, None, 0, ""))
            self._send_line(addr, track, words, t if st["playing"] else None)

    def _send_line(self, addr, track, words, t):
        """The line for the whole-line karaoke: when it changes, else every LINE_EVERY."""
        if self.lines_of[0] is not words:
            self.lines_of = (words, lyrics.lines_of(words))
        lines = self.lines_of[1]
        if not lines:
            return  # a word list from before line numbers
        hit = lyrics.line_at(lines, t) if t is not None else None
        key = (track,) + ((hit[0], hit[1], hit[3]) if hit else (None,))
        if key == self.line_key and self.now - self.line_at < LINE_EVERY:
            return
        self.line_key, self.line_at = key, self.now
        if hit:
            i, w, until, brk = hit
            self._send(addr, line_packet(track, i, w, until, brk, [x[2] for x in lines[i]["words"]]))
        else:
            self._send(addr, line_packet(track, None, None, 0, False, []))
