"""Packet layouts must match the panel firmware byte for byte (led-arcade lib/core/src/music/link.h)."""
import socket
import struct
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from animatrix_spotify import panel


class Packets(unittest.TestCase):
    def test_beat_layout(self):
        p = panel.beat_packet(True, True, 0xA1B2C3D4, 0.5, [255, 10, 20, 30, 40, 50, 60, 70, 80], 77)
        self.assertEqual(21, len(p))
        self.assertEqual(b"LA\x01\x01", p[:4])
        self.assertEqual(3, p[4])
        self.assertEqual(0xA1B2C3D4, struct.unpack("<I", p[5:9])[0])
        self.assertEqual(5000, struct.unpack("<H", p[9:11])[0])
        self.assertEqual(bytes([255, 10, 20, 30, 40, 50, 60, 70, 80]), p[11:20])
        self.assertEqual(77, p[20])

    def test_beat_clamps(self):
        p = panel.beat_packet(False, False, 1, 1.7, [300, -5] + [0] * 7, 999)
        self.assertEqual(0, p[4])
        self.assertEqual(10000, struct.unpack("<H", p[9:11])[0])
        self.assertEqual(255, p[11])
        self.assertEqual(0, p[12])
        self.assertEqual(255, p[20])
        self.assertEqual(0, struct.unpack("<H", panel.beat_packet(True, True, 1, -0.2, [0] * 9, 0)[9:11])[0])

    def test_meta_layout_and_text(self):
        p = panel.meta_packet(7, "Midnight City", "M83")
        self.assertEqual(b"LA\x01\x02" + struct.pack("<I", 7) + b"\x0dMidnight City\x03M83", p)
        # accents folded to ASCII, other scripts dropped, long text cut to 48 bytes
        self.assertEqual("Cafe del Mar", panel.panel_text("Café del Mar"))
        self.assertEqual("Bjork", panel.panel_text("Björk"))
        self.assertEqual("", panel.panel_text("東京"))
        long = panel.meta_packet(1, "x" * 80, "y")
        self.assertEqual(48, long[8])
        self.assertEqual(4 + 4 + 1 + 48 + 1 + 1, len(long))

    def test_art_layout(self):
        img = Image.linear_gradient("L").resize((124, 124))
        pixels = panel.art16(img)
        self.assertEqual(256, len(pixels))
        self.assertLess(pixels[0], pixels[255])  # top dark, bottom bright, row-major
        p = panel.art_packet(9, pixels)
        self.assertEqual(b"LA\x01\x03" + struct.pack("<I", 9) + pixels, p)

    def test_word_layout(self):
        p = panel.word_packet(7, 3, 450, "Midnight")
        self.assertEqual(b"LA\x01\x04" + struct.pack("<IHH", 7, 3, 450) + b"\x08Midnight", p)
        none = panel.word_packet(7, None, 0, "")
        self.assertEqual(0xFFFF, struct.unpack("<H", none[8:10])[0])
        self.assertEqual(0, none[12])
        self.assertEqual(24, panel.word_packet(1, 0, 99999, "x" * 40)[12])  # cut to 24 bytes
        self.assertEqual(65535, struct.unpack("<H", panel.word_packet(1, 0, 99999, "x")[10:12])[0])
        self.assertEqual(b"Cafe", panel.word_packet(1, 0, 1, "Café")[13:])

    def test_font_word(self):
        self.assertEqual("rockroll", panel.font_word("rock&roll"))
        self.assertEqual("Cafe", panel.font_word("Caf\u00e9"))
        self.assertEqual("don't", panel.font_word("don't"))
        self.assertEqual("", panel.font_word("\u266a"))

    def test_line_layout(self):
        p = panel.line_packet(7, 2, 1, 1500, True, ["Lights", "on", "the", "wall"])
        self.assertEqual(b"LA\x01\x05" + struct.pack("<IHBHB", 7, 2, 1, 1500, 1) + b"\x12Lights on the wall", p)
        none = panel.line_packet(7, None, None, 0, False, [])
        self.assertEqual(b"LA\x01\x05" + struct.pack("<IHBHB", 7, 0xFFFF, 0xFF, 0, 0) + b"\x00", none)
        self.assertEqual(65535, struct.unpack("<H", panel.line_packet(1, 0, None, 99999, False, ["a"])[11:13])[0])

    def test_line_text_only_font_characters(self):
        # characters the panel can't draw would split or shift its words: dropped, the word index follows
        p = panel.line_packet(1, 0, 3, 0, False, ["rock&roll", "\u266a", "all", "night"])
        self.assertEqual(b"rockroll all night", p[15:])
        self.assertEqual(2, p[10])
        self.assertEqual(0, panel.line_packet(1, 0, 1, 0, False, ["rock&roll", "\u266a", "all"])[10])
        long = panel.line_packet(1, 0, 0, 0, False, ["word"] * 40)
        self.assertLessEqual(len(long) - 15, panel.MAX_LINE)
        self.assertEqual(long[14], len(long) - 15)
        self.assertFalse(long[15:].endswith(b" "))

    def test_next_layout(self):
        p = panel.next_packet(7, 215.6, "Night Drive", "Demo Band")
        self.assertEqual(b"LA\x01\x06" + struct.pack("<IH", 7, 216) + b"\x0bNight Drive\x09Demo Band", p)

    def test_track_key(self):
        a = panel.track_key("spotify:track:abc")
        self.assertEqual(a, panel.track_key("spotify:track:abc"))
        self.assertNotEqual(a, panel.track_key("spotify:track:abd"))
        self.assertNotEqual(0, panel.track_key(""))


class FakeAnalyzer:
    def __init__(self, beats):
        self.beats = beats

    def get(self, track_id):
        return self.beats


class FakeScene:
    def __init__(self, art):
        self.art = art


class FakeLyrics:
    def __init__(self, words):
        self.words = words

    def get(self, track_id):
        return self.words


class FakePoller:
    def __init__(self, cfg, state, art=None, beats=None, words=None):
        self.cfg = cfg
        self.state = state
        self.scene = FakeScene(art) if state else None
        self.analyzer = FakeAnalyzer(beats)
        self.lyrics = FakeLyrics(words)
        self.paused_since = None
        self.pos = 60.0
        self.next_track = self.next_for = None

    def position(self, now):
        return self.pos


class UdpRx(unittest.TestCase):
    """A local socket standing in for the panel's Wi-Fi side."""

    def setUp(self):
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(1)
        self.cfg = {"panel_host": "127.0.0.1", "panel_port": self.rx.getsockname()[1], "panel_offset_ms": 0,
                    "beat_sync": True, "pause_timeout": 45}

    def tearDown(self):
        self.rx.close()

    def packets(self):
        out = []
        self.rx.settimeout(0.3)
        try:
            while True:
                out.append(self.rx.recv(2048))
        except socket.timeout:
            pass
        return out


class Sender(UdpRx):
    def sender(self, poller):
        s = panel.PanelSender(poller, lambda *a: None)
        self.addCleanup(s.close)
        return s

    def test_new_track_sends_meta_art_and_beat(self):
        beats = np.zeros((100 * 50, 10), dtype=np.uint8)
        beats[:, 0] = 200
        beats[:, 9] = 99
        state = {"id": "spotify:track:abc", "title": "Song", "artist": "Band", "playing": True,
                 "duration_ms": 240000, "progress_ms": 60000}
        poller = FakePoller(self.cfg, state, Image.new("L", (124, 124), 180), beats)
        s = self.sender(poller)
        s.step(1000.0)
        got = {p[3]: p for p in self.packets()}
        self.assertEqual({1, 2, 3}, set(got))
        beat = got[1]
        self.assertEqual(3, beat[4])                  # playing, has beats
        self.assertEqual(200, beat[11])
        self.assertEqual(99, beat[20])
        self.assertEqual(2500, struct.unpack("<H", beat[9:11])[0])  # 60 s of 240 s
        self.assertIn(b"Song", got[2])
        self.assertEqual(180, got[3][8])
        # the next step only sends the beat; meta again after 2 s
        s.step(1000.04)
        self.assertEqual([1], [p[3] for p in self.packets()])
        s.step(1002.1)
        self.assertEqual({1, 2}, {p[3] for p in self.packets()})

    def test_nothing_playing_sends_idle_beat_once_a_second(self):
        s = self.sender(FakePoller(self.cfg, None))
        s.step(10.0)
        s.step(10.5)
        s.step(11.1)
        got = self.packets()
        self.assertEqual(2, len(got))
        self.assertTrue(all(p[3] == 1 and p[4] == 0 for p in got))

    def test_timing_matches_the_lid(self):
        # the panel uses the lid's lead and the owner's sync_offset_ms, plus its own panel_offset_ms
        beats = np.zeros((100 * 50, 10), dtype=np.uint8)
        beats[:, 0] = np.arange(len(beats)) % 256
        state = {"id": "t", "title": "T", "artist": "", "playing": True, "duration_ms": 240000, "progress_ms": 0}
        for sync, extra in ((0, 0), (50, 0), (50, -40)):
            cfg = dict(self.cfg, sync_offset_ms=sync, panel_offset_ms=extra)
            s = self.sender(FakePoller(cfg, state, None, beats))
            s.step(1.0)
            beat = [p for p in self.packets() if p[3] == 1][0]
            want = int((60.0 + panel.LEAD + (sync + extra) / 1000) * 50) % 256
            self.assertEqual(want, beat[11], (sync, extra))
        self.assertGreaterEqual(panel.LEAD, 0.08)

    def test_without_beats_says_so(self):
        state = {"id": "x", "title": "Pod", "artist": "", "playing": True, "duration_ms": 0, "progress_ms": 0}
        s = self.sender(FakePoller(self.cfg, state))
        s.step(5.0)
        beat = [p for p in self.packets() if p[3] == 1][0]
        self.assertEqual(1, beat[4])   # playing, no beat data
        self.assertEqual(0, struct.unpack("<H", beat[9:11])[0])

    def test_long_pause_counts_as_stopped(self):
        state = {"id": "x", "title": "T", "artist": "", "playing": False, "duration_ms": 1000, "progress_ms": 0}
        poller = FakePoller(self.cfg, state)
        poller.paused_since = 100.0
        s = self.sender(poller)
        s.step(200.0)  # paused 100 s, past the 45 s timeout
        got = self.packets()
        self.assertEqual([1], [p[3] for p in got])
        self.assertEqual(0, got[0][4])

    def test_literal_ip_needs_no_lookup(self):
        s = self.sender(FakePoller(self.cfg, None))
        with mock.patch("socket.getaddrinfo", side_effect=OSError("no dns")):
            s.step(1.0)
            s.step(100.0)
        self.assertEqual(2, len(self.packets()))

    def test_failed_lookup_keeps_last_address(self):
        cfg = dict(self.cfg, panel_host="panel.local")
        good = [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.1", self.cfg["panel_port"]))]
        logs = []
        s = panel.PanelSender(FakePoller(cfg, None), logs.append)
        self.addCleanup(s.close)
        with mock.patch("socket.getaddrinfo", return_value=good):
            s.step(1.0)
            s.step(70.0)  # re-resolved, same address: not logged again
        with mock.patch("socket.getaddrinfo", side_effect=OSError("mdns hiccup")):
            s.step(140.0)
            s.step(141.0)
        self.assertEqual(4, len(self.packets()))  # never went quiet
        self.assertEqual(1, sum(m.startswith("panel output: sending to") for m in logs))

    def test_sends_the_word_being_sung(self):
        # position is 60 s; the sender looks LEAD ahead
        t = int((60.0 + panel.LEAD) * 1000)
        words = [[0, 1000, "intro"], [t - 100, t + 400, "Waiting"], [t + 400, t + 900, "in"]]
        state = {"id": "w", "title": "T", "artist": "", "playing": True, "duration_ms": 240000, "progress_ms": 0}
        s = self.sender(FakePoller(self.cfg, state, None, None, words))
        s.step(1.0)
        word = [p for p in self.packets() if p[3] == 4][0]
        self.assertEqual(1, struct.unpack("<H", word[8:10])[0])
        self.assertAlmostEqual(400, struct.unpack("<H", word[10:12])[0], delta=2)
        self.assertEqual(b"Waiting", word[13:])

    def test_sends_the_line_on_change_and_twice_a_second(self):
        t = int((60.0 + panel.LEAD) * 1000)
        words = [[t - 100, t + 400, "Waiting", 0], [t + 400, t + 900, "in", 0], [t + 900, t + 1500, "car", 0]]
        state = {"id": "w", "title": "T", "artist": "", "playing": True, "duration_ms": 240000, "progress_ms": 0}
        poller = FakePoller(self.cfg, state, None, None, words)
        s = self.sender(poller)
        lines = lambda: [p for p in self.packets() if p[3] == 5]
        s.step(1.0)
        got = lines()
        self.assertEqual(1, len(got))
        self.assertEqual(0, struct.unpack("<H", got[0][8:10])[0])
        self.assertEqual(0, got[0][10])
        self.assertEqual(b"Waiting in car", got[0][15:])
        s.step(1.1)  # same word: not again yet
        self.assertEqual([], lines())
        poller.pos = 60.5  # the next word
        s.step(1.2)
        got = lines()
        self.assertEqual(1, len(got))
        self.assertEqual(1, got[0][10])
        s.step(1.75)  # nothing changed for half a second: again
        self.assertEqual(1, len(lines()))

    def test_old_words_send_no_lines(self):
        t = int((60.0 + panel.LEAD) * 1000)
        state = {"id": "w", "title": "T", "artist": "", "playing": True, "duration_ms": 240000, "progress_ms": 0}
        s = self.sender(FakePoller(self.cfg, state, None, None, [[t - 100, t + 400, "Waiting"]]))
        s.step(1.0)
        self.assertEqual([], [p for p in self.packets() if p[3] == 5])

    def test_sends_up_next_when_known(self):
        state = {"id": "w", "title": "T", "artist": "", "playing": True, "duration_ms": 215000, "progress_ms": 0}
        poller = FakePoller(self.cfg, state)
        poller.next_track, poller.next_for = {"title": "Night Drive", "artist": "Demo Band"}, "w"
        s = self.sender(poller)
        nexts = lambda: [p for p in self.packets() if p[3] == 6]
        s.step(1.0)
        got = nexts()
        self.assertEqual(1, len(got))
        self.assertEqual(215, struct.unpack("<H", got[0][8:10])[0])
        self.assertIn(b"Night Drive", got[0])
        s.step(2.0)
        self.assertEqual([], nexts())  # every 2 s
        s.step(3.1)
        self.assertEqual(1, len(nexts()))
        poller.next_for = "an earlier track"
        s.step(6.0)
        self.assertEqual([], nexts())

    def test_paused_sends_no_word(self):
        words = [[0, 999999, "held"]]
        state = {"id": "w", "title": "T", "artist": "", "playing": False, "duration_ms": 240000, "progress_ms": 0}
        s = self.sender(FakePoller(self.cfg, state, None, None, words))
        s.step(1.0)
        word = [p for p in self.packets() if p[3] == 4][0]
        self.assertEqual(0xFFFF, struct.unpack("<H", word[8:10])[0])

    def test_no_lyrics_sends_no_word_packets(self):
        state = {"id": "w", "title": "T", "artist": "", "playing": True, "duration_ms": 240000, "progress_ms": 0}
        for words in (None, []):
            s = self.sender(FakePoller(self.cfg, state, None, None, words))
            s.step(1.0)
            self.assertEqual([], [p for p in self.packets() if p[3] == 4])

    def test_disabled_without_host(self):
        cfg = dict(self.cfg, panel_host="")
        s = self.sender(FakePoller(cfg, None))
        s.step(1.0)
        self.assertEqual([], self.packets())


def unslip(data):
    """Frames out of a SLIP byte stream (the panel's SlipDecoder, in Python)."""
    out = []
    for raw in data.split(b"\xc0"):
        if raw:
            out.append(raw.replace(b"\xdb\xdc", b"\xc0").replace(b"\xdb\xdd", b"\xdb"))
    return out


USB1 = b"[stats] up 12s heap 137488 refresh 317Hz maxTick 623us stack 5940 clients 0 subs 0 usb 1 ip 192.168.1.27\r\n"  # the panel's 5 s stats line: USB packets are arriving


class FakePort:
    def __init__(self, fail_writes=False, incoming=b""):
        self.written = bytearray()
        self.incoming = bytearray(incoming)  # what the panel prints
        self.fail_reads = False
        self.lines = []            # ("rts"|"dtr", value) in the order they were set
        self.fail_writes = fail_writes
        self.closed = False
        self.reads = 0

    @property
    def rts(self):
        return None

    @rts.setter
    def rts(self, v):
        self.lines.append(("rts", v))

    @property
    def dtr(self):
        return None

    @dtr.setter
    def dtr(self, v):
        self.lines.append(("dtr", v))

    def write(self, data):
        if self.fail_writes:
            raise OSError(5, "Input/output error")  # cable pulled
        self.written += data
        return len(data)

    def read(self, n):
        self.reads += 1
        if self.fail_reads:
            raise panel.TermiosError(5, "Input/output error")  # tcflush/ioctl after the cable is pulled
        out = bytes(self.incoming[:n])
        del self.incoming[:n]
        return out

    def close(self):
        self.closed = True


class SerialOut(UdpRx):
    """Over the USB cable: same packets, SLIP framed, Wi-Fi only while the port is unusable."""

    def setUp(self):
        super().setUp()
        self.cfg["panel_serial"] = "/dev/led-arcade"
        self.ports, self.opened, self.logs = [], [], []
        self.open_error = None
        self.answer = USB1         # what each newly opened port has waiting from the panel

    def opener(self, path):
        self.opened.append(path)
        if self.open_error:
            raise self.open_error
        port = FakePort(incoming=self.answer)
        self.ports.append(port)
        return port

    def sender(self, poller):
        s = panel.PanelSender(poller, self.logs.append, serial_opener=self.opener)
        self.addCleanup(s.close)
        return s

    def playing(self, cfg=None):
        state = {"id": "spotify:track:abc", "title": "Song", "artist": "Band", "playing": True,
                 "duration_ms": 240000, "progress_ms": 60000}
        return FakePoller(cfg or self.cfg, state, Image.new("L", (124, 124), 0xC0))

    def test_slip_escapes(self):
        self.assertEqual(b"\xc0\x01\xdb\xdc\x02\xdb\xdd\x03\xc0", panel.slip(b"\x01\xc0\x02\xdb\x03"))
        p = panel.art_packet(0xC0DBC0DB, bytes([0xC0, 0xDB] * 128))
        self.assertEqual([p], unslip(panel.slip(p)))

    def test_serial_preferred_over_udp(self):
        s = self.sender(self.playing())
        s.step(1000.0)
        self.assertEqual(["/dev/led-arcade"], self.opened)
        frames = unslip(bytes(self.ports[0].written))
        self.assertEqual({1, 2, 3}, {f[3] for f in frames})
        self.assertIn(panel.meta_packet(panel.track_key("spotify:track:abc"), "Song", "Band"), frames)
        self.assertEqual([], self.packets())  # nothing over Wi-Fi
        self.assertTrue(any("USB" in m for m in self.logs))

    def test_serial_opens_without_reset(self):
        # RTS (EN on the auto-reset circuit) released before DTR: never "RTS on, DTR off", which resets
        self.sender(self.playing()).step(1.0)
        self.assertEqual([("rts", False), ("dtr", False)], self.ports[0].lines)

    def test_serial_write_error_falls_back_to_udp(self):
        s = self.sender(self.playing())
        s.step(1000.0)
        self.ports[0].fail_writes = True
        s.step(1000.04)
        self.assertTrue(self.ports[0].closed)
        self.assertEqual([1], [p[3] for p in self.packets()])  # the failed frame went over Wi-Fi
        s.step(1002.0)  # too soon to try the cable again
        self.assertEqual(1, len(self.opened))
        self.assertTrue(self.packets())
        s.step(1005.1)  # plugged back in
        self.assertEqual(2, len(self.opened))
        self.assertTrue(unslip(bytes(self.ports[1].written)))
        self.assertEqual([], self.packets())
        self.assertTrue(any("Wi-Fi" in m for m in self.logs))

    def test_serial_open_failure_uses_udp(self):
        self.open_error = OSError(13, "Permission denied: '/dev/led-arcade'")
        s = self.sender(self.playing())
        s.step(1.0)
        s.step(1.04)
        self.assertEqual(1, len(self.opened))  # retried every 5 s, not every frame
        self.assertTrue(self.packets())
        self.assertEqual(1, sum("Permission denied" in m for m in self.logs))

    def test_serial_only_config_sends(self):
        cfg = dict(self.cfg, panel_host="")
        self.assertTrue(panel.wanted(cfg))
        self.assertFalse(panel.wanted(dict(cfg, panel_serial="")))
        s = self.sender(self.playing(cfg))
        s.step(1.0)
        self.assertTrue(unslip(bytes(self.ports[0].written)))

    def test_reads_the_panel_once_a_second(self):
        s = self.sender(self.playing())
        s.step(1.0)
        s.step(1.04)
        s.step(2.1)
        self.assertEqual(2, self.ports[0].reads)

    def test_unconfirmed_usb_also_sends_wifi(self):
        # until the panel's stats line says USB packets arrive, Wi-Fi keeps it fed
        self.answer = b"[stats] up 3s heap 1 refresh 317Hz usb 0 ip 192.168.1.27\r\n[music] listen"
        s = self.sender(self.playing())
        s.step(1.0)
        self.assertTrue(unslip(bytes(self.ports[0].written)))
        self.assertTrue(self.packets())
        self.ports[0].incoming += b"ing on udp 4210\r\n" + USB1
        s.step(2.1)
        s.step(2.14)
        self.assertEqual([], self.packets())
        self.assertTrue(any("over USB" in m for m in self.logs))

    def test_silent_panel_is_reopened(self):
        # the port opened but the panel never confirms (garbled line, old firmware, wrong device)
        self.answer = b""
        s = self.sender(self.playing())
        s.step(1.0)
        s.step(12.9)
        self.assertFalse(self.ports[0].closed)
        s.step(13.1)
        self.assertTrue(self.ports[0].closed)
        self.packets()
        s.step(13.14)
        self.assertEqual(2, len(self.opened))
        s.step(25.2)
        s.step(37.3)
        self.assertEqual(1, sum("not hearing" in m for m in self.logs))  # said once, not every 12 s

    def test_lapsed_confirmation_reopens(self):
        s = self.sender(self.playing())
        s.step(1.0)
        self.packets()
        s.step(12.9)
        self.assertEqual([], self.packets())
        s.step(13.1)  # 12 s without a stats line saying usb 1
        self.assertTrue(self.ports[0].closed)
        self.assertTrue(self.packets())

    def test_read_error_falls_back_to_udp(self):
        s = self.sender(self.playing())
        s.step(1.0)
        self.packets()
        self.ports[0].fail_reads = True
        s.step(2.1)
        self.assertTrue(self.ports[0].closed)
        self.assertTrue(self.packets())

if __name__ == "__main__":
    unittest.main()
