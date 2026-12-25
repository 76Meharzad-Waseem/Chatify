"""Automated edge-case tests. IDs match the project's test plan.

Run from the project folder:  python -m unittest discover -s tests -v
Everything uses the loopback interface and free ports chosen by the system.
"""

import hashlib
import json
import os
import queue
import random
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                                    # noqa: E402
import protocol as p                                             # noqa: E402
from chat_core import ChatClient, LoginError                     # noqa: E402
from server import ChatServer                                    # noqa: E402
from telemetry import ReceiverStats, Telemetry, throughput_kbps  # noqa: E402


def sha(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() \
            if hasattr(hashlib, "file_digest") else \
            hashlib.sha256(handle.read()).hexdigest()


class Base(unittest.TestCase):
    udp_loss = 0.0

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.server = ChatServer("127.0.0.1", 0, 0, 0, udp_loss=self.udp_loss,
                                 verbose=False).start()
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.server.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self, name, **options):
        client = ChatClient("127.0.0.1", name, self.server.ports[0],
                            downloads=os.path.join(self.dir, "dl_" + name),
                            telemetry=False, **options)
        client.connect()
        self.clients.append(client)
        return client

    def wait(self, client, event, timeout=8, **match):
        """Return the next matching event, skipping others."""
        end = time.monotonic() + timeout
        while True:
            try:
                name, data = client.events.get(
                    timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                self.fail(f"{client.name}: no {event} {match}")
            if name == event and all(data.get(k) == v
                                     for k, v in match.items()):
                return data

    def until(self, check, timeout=8):
        end = time.monotonic() + timeout
        while not check():
            if time.monotonic() > end:
                self.fail("condition not reached in time")
            time.sleep(0.02)

    def silent(self, client, event, seconds=0.4):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                name, data = client.events.get(timeout=0.05)
            except queue.Empty:
                continue
            self.assertNotEqual(name, event, data)

    def raw(self, port=0):
        sock = socket.create_connection(("127.0.0.1", self.server.ports[port]),
                                        timeout=8)
        self.addCleanup(sock.close)
        return sock

    def raw_login(self, name):
        sock = self.raw()
        sock.sendall(p.encode(p.HELLO, {"name": name}))
        self.assertEqual(p.read_frame(sock)[0], p.WELCOME)
        return sock

    def raw_until(self, sock, wanted):
        while True:
            frame = p.read_frame(sock)
            if frame[0] == wanted:
                return frame

    def file(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path


class Presence(Base):
    def test_P1_ten_clients_at_once(self):
        for count in (3, 7):
            threads = [threading.Thread(target=self.client,
                                        args=(f"u{count}_{i}",))
                       for i in range(count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(self.clients), 10)
        self.until(lambda: all(len(c.users) == 10 for c in self.clients))
        self.assertEqual(len({tuple(c.users) for c in self.clients}), 1)

    def test_P2_no_server(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        with self.assertRaises(OSError):
            ChatClient("127.0.0.1", "A", port, telemetry=False).connect()

    def test_P3_duplicate_name(self):
        self.client("Ali")
        with self.assertRaisesRegex(LoginError, "in use"):
            self.client("ALI")

    def test_P4_name_rules(self):
        for bad in ("", "   ", "x" * 25, "a\nb", "\u200b"):
            with self.assertRaises(LoginError, msg=repr(bad)):
                self.client(bad)
        for good in ("x" * 24, "x" * 23, "\u0639\u0644\u06cc", "\U0001F600"):
            self.assertEqual(self.client(good).name, good)

    def test_P5_killed_client(self):
        a = self.client("A")
        before = threading.active_count()
        b = self.client("B")
        self.until(lambda: a.users == ["A", "B"])
        for sock in (b.sock, b.data_sock):     # abrupt reset, as when killed
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                            struct.pack(
                                "hh" if os.name == "nt" else "ii", 1, 0))
        for sock in (b.sock, b.data_sock):
            p.close_socket(sock)
        self.until(lambda: a.users == ["A"])
        self.until(lambda: threading.active_count() <= before + 1)

    def test_P6_silent_disappearance(self):
        with mock.patch.object(config, "IDLE_TIMEOUT", 1.5):
            a = self.client("A")
            self.raw_login("Ghost")            # never sends a heartbeat
            self.until(lambda: "Ghost" in a.users)
            self.until(lambda: "Ghost" not in a.users)
            self.assertTrue(a.connected)

    def test_P7_reconnect_same_name(self):
        self.client("A").close()
        self.until(lambda: not self.server.clients)
        self.assertEqual(self.client("A").name, "A")


class Rooms(Base):
    def setUp(self):
        super().setUp()
        self.a, self.b, self.c = (self.client(n) for n in "ABC")

    def test_R1_room_exists(self):
        self.a.create_room("Dev")
        self.wait(self.a, "ok", room="Dev")
        self.b.create_room("dev")
        self.assertIn("already exists", self.wait(self.b, "error")["text"])

    def test_R2_unknown_room(self):
        self.a.join_room("Nope")
        self.assertIn("does not exist", self.wait(self.a, "error")["text"])
        self.a.leave_room("Nope")
        self.wait(self.a, "error")
        self.silent(self.b, "error")

    def test_R3_join_twice(self):
        self.a.create_room("Dev")
        self.wait(self.a, "ok", room="Dev")
        for _ in range(2):
            self.b.join_room("Dev")
            self.wait(self.b, "ok", room="Dev")
        self.until(lambda: self.b.rooms.get("Dev") == ["A", "B"])
        self.a.send_room("Dev", "once")
        self.wait(self.b, "room_msg", text="once")
        self.silent(self.b, "room_msg")

    def test_R4_send_without_joining(self):
        self.a.create_room("Dev")
        self.wait(self.a, "ok", room="Dev")
        self.b.send_room("Dev", "hi")
        self.wait(self.b, "error")
        self.silent(self.a, "room_msg")

    def test_R5_last_member_leaves(self):
        self.a.create_room("Dev")
        self.until(lambda: "Dev" in self.b.rooms)
        self.a.leave_room("Dev")
        self.until(lambda: "Dev" not in self.b.rooms)
        self.a.leave_room(config.LOBBY)
        self.until(lambda: "A" not in self.b.rooms[config.LOBBY])
        self.assertIn(config.LOBBY, self.b.rooms)

    def test_R6_membership_changes_during_broadcast(self):
        def flip():
            for _ in range(100):
                self.c.leave_room(config.LOBBY)
                self.c.join_room(config.LOBBY)
        thread = threading.Thread(target=flip)
        thread.start()
        for i in range(200):
            self.a.send_room(config.LOBBY, str(i))
        thread.join()
        got = [self.wait(self.b, "room_msg")["text"] for _ in range(200)]
        self.assertEqual(got, [str(i) for i in range(200)])

    def test_R7_several_rooms(self):
        for room in ("X", "Y"):
            self.a.create_room(room)
            self.wait(self.a, "ok", room=room)
            self.b.join_room(room)
            self.wait(self.b, "ok", room=room)
        self.a.send_room("X", "to x")
        self.a.send_room("Y", "to y")
        self.assertEqual(self.wait(self.b, "room_msg")["room"], "X")
        self.assertEqual(self.wait(self.b, "room_msg")["room"], "Y")

    def test_R8_frozen_member(self):
        self.raw_login("Frozen")               # joins the Lobby, never reads
        text = "x" * config.MAX_TEXT
        worst = 0
        for _ in range(1500):
            start = time.perf_counter()
            self.a.send_room(config.LOBBY, text)
            self.wait(self.b, "room_msg")
            worst = max(worst, time.perf_counter() - start)
        self.assertLess(worst, 1.0)

    def test_R9_offline_user(self):
        self.a.send_private("Nobody", "hi")
        self.assertIn("not online", self.wait(self.a, "error")["text"])

    def test_R10_message_to_self(self):
        self.a.send_private("A", "hi")
        self.assertIn("yourself", self.wait(self.a, "error")["text"])

    def test_R11_crossing_messages(self):
        def send(src, dst):
            for i in range(100):
                src.send_private(dst, f"{src.name}{i}")
        threads = [threading.Thread(target=send, args=x)
                   for x in ((self.a, "B"), (self.b, "A"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for me, other in ((self.a, "B"), (self.b, "A")):
            got = [m["text"] for m in (self.wait(me, "private_msg")
                                       for _ in range(200))
                   if m["from"] == other]
            self.assertEqual(got, [f"{other}{i}" for i in range(100)])

    def test_R12_privacy(self):
        self.a.send_private("B", "secret")
        self.wait(self.b, "private_msg", text="secret")
        self.silent(self.c, "private_msg")

    def test_text_limits(self):
        self.a.send_room(config.LOBBY, "   ")
        self.wait(self.a, "error")
        self.a.send_room(config.LOBBY, "x" * (config.MAX_TEXT + 1))
        self.wait(self.a, "error")
        urdu = "\u0633\u0644\u0627\u0645" * 1000      # 4000 characters
        self.a.send_room(config.LOBBY, urdu)
        self.assertEqual(self.wait(self.b, "room_msg", text=urdu)["from"], "A")


class Framing(unittest.TestCase):
    def pair(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        right.settimeout(5)
        return left, right

    def test_F1_one_byte_at_a_time(self):
        left, right = self.pair()
        frame = p.encode(p.ROOM_MSG, {"text": "hello"}, b"\x00\x01", 7)
        threading.Thread(target=lambda: [left.sendall(frame[i:i + 1])
                                         for i in range(len(frame))]).start()
        self.assertEqual(p.read_frame(right),
                         (p.ROOM_MSG, {"text": "hello"}, b"\x00\x01", 7))

    def test_F2_many_frames_in_one_read(self):
        left, right = self.pair()
        left.sendall(b"".join(p.encode(p.PING, {"t": i}) for i in range(50)))
        self.assertEqual([p.read_frame(right)[1]["t"] for _ in range(50)],
                         list(range(50)))

    def test_header_layout(self):
        self.assertEqual(p.HEADER.size, 16)
        self.assertEqual(p.MEDIA.size, 24)
        self.assertEqual(p.encode(p.PING, None, b"", 1).hex(),
                         "43460104000000000000000100000000")

    def test_F10_F11_file_names(self):
        for raw, safe in {"../../etc/passwd": "passwd", "/abs/x.txt": "x.txt",
                          "C:\\win\\a.doc": "a.doc", "..": "file", "": "file",
                          "a:b?.txt": "a_b_.txt", "CON.txt": "_CON.txt",
                          "my file.txt": "my file.txt"}.items():
            self.assertEqual(p.safe_filename(raw), safe)
        for char in ("x", "\u0633"):
            long = p.safe_filename(char * 300 + ".pdf")
            self.assertTrue(long.endswith(".pdf"))
            self.assertLessEqual(len(long.encode()), config.MAX_FILENAME)


class Files(Base):
    def setUp(self):
        super().setUp()
        self.a, self.b, self.c = (self.client(n, auto_accept=True)
                                  for n in "ABC")

    def send(self, path, timeout=60):
        self.a.offer_file(path, user="B")
        done = self.wait(self.b, "file_done", timeout)
        self.assertTrue(done["ok"])
        self.assertEqual(sha(path), sha(done["path"]))
        self.assertTrue(self.wait(self.a, "file_result")["ok"])
        return done

    def test_F3_empty_file(self):
        self.assertEqual(os.path.getsize(
            self.send(self.file("empty.txt", b""))["path"]), 0)

    def test_F4_chunk_boundaries(self):
        n = config.CHUNK_SIZE
        for size in (1, n - 1, n, n + 1):
            self.send(self.file(f"s{size}.bin", os.urandom(size)))

    def test_F5_50_MB(self):
        peak = [0]

        def rss():
            with open("/proc/self/statm") as handle:
                return int(handle.read().split()[1]) * 4096
        path = self.file("video.mp4", os.urandom(50_000_000))
        base = rss() if os.path.exists("/proc/self/statm") else None
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                peak[0] = max(peak[0], rss())
                time.sleep(0.02)
        if base:
            threading.Thread(target=watch, daemon=True).start()
        self.send(path)
        stop.set()
        if base:
            self.assertLess(peak[0] - base, 40_000_000)

    def test_F6_all_four_kinds(self):
        for name, head in (("note.txt", "\u0633\u0644\u0627\u0645".encode()),
                           ("doc.pdf", b"%PDF-1.7"),
                           ("pic.png", b"\x89PNG\r\n\x1a\n"),
                           ("clip.mp4", b"\x00\x00\x00\x18ftypmp42")):
            self.send(self.file(name, head + os.urandom(200_000)))

    def test_F7_data_that_looks_like_frames(self):
        self.send(self.file("tricky.bin", p.encode(p.FILE_END, {
            "transfer": 1, "sha256": "0"}) * 5000))

    def test_F8_two_senders(self):
        paths = {"A": self.file("a.bin", os.urandom(3_000_000)),
                 "C": self.file("c.bin", os.urandom(3_000_000))}
        self.a.offer_file(paths["A"], user="B")
        self.c.offer_file(paths["C"], user="B")
        for _ in range(2):
            done = self.wait(self.b, "file_done", 20)
            self.assertEqual(sha(done["path"]), sha(paths[done["from"]]))

    def test_F9_same_name_twice(self):
        first = self.send(self.file("x.txt", b"one" * 50_000))["path"]
        second = self.send(self.file("x.txt", b"two" * 50_000))["path"]
        self.assertTrue(second.endswith("x (1).txt"))
        with open(first, "rb") as handle:
            self.assertEqual(handle.read(3), b"one")

    def test_F12_disconnect_half_way(self):
        path = self.file("big.bin", os.urandom(5_000_000))
        self.a.limit_mbps = 20                  # makes "half way" reachable
        self.a.offer_file(path, user="B")
        self.wait(self.b, "file_progress")
        self.a.close()                          # sender vanishes
        self.assertIn("disconnected", self.wait(self.b, "file_cancel")["reason"])
        self.assertEqual(os.listdir(self.b.downloads), [])
        self.c.limit_mbps = 20
        self.c.offer_file(path, user="B")
        self.wait(self.b, "file_progress")
        self.b.close()                          # receiver vanishes
        self.assertFalse(self.wait(self.c, "file_result")["ok"])
        self.assertEqual(os.listdir(self.b.downloads), [])

    def test_F13_cannot_write(self):
        with mock.patch.object(ChatClient, "_on_chunk",
                               side_effect=OSError(28, "No space left")):
            self.a.offer_file(self.file("f.bin", b"x" * 1000), user="B")
            self.assertIn("No space", self.wait(self.b, "error")["text"])
            self.assertFalse(self.wait(self.a, "file_result")["ok"])
        self.b.send_private("A", "still here")
        self.wait(self.a, "private_msg", text="still here")
        # Download folder cannot be created because a file has its name.
        self.b.downloads = self.file("blocked", b"")
        self.a.offer_file(self.file("g.bin", b"x"), user="B")
        self.assertIn("Cannot save", self.wait(self.b, "error")["text"])
        self.wait(self.a, "file_cancel")

    def test_F14_declined_and_too_large(self):
        self.b.auto_accept = False
        path = self.file("f.bin", b"x" * 1000)
        self.a.offer_file(path, user="B")
        self.b.answer_file(self.wait(self.b, "file_offer")["transfer"], False)
        self.assertIn("Nobody accepted", self.wait(self.a, "file_cancel")
                      ["reason"])
        with mock.patch.object(config, "MAX_FILE_SIZE", 999):
            with self.assertRaises(ValueError):
                self.a.offer_file(path, user="B")

    def test_room_file(self):
        path = self.file("room.bin", os.urandom(500_000))
        self.a.offer_file(path, room=config.LOBBY)
        for client in (self.b, self.c):
            self.assertEqual(sha(self.wait(client, "file_done")["path"]),
                             sha(path))

    def test_corruption_is_detected(self):
        real = p.encode

        def damage(kind, meta=None, payload=b"", msg_id=0, flags=0):
            if kind == p.FILE_CHUNK:
                payload = b"\xff" + payload[1:]
            return real(kind, meta, payload, msg_id, flags)
        path = self.file("f.bin", b"\x00" * 1000)
        with mock.patch.object(p, "encode", damage):
            self.a.offer_file(path, user="B")
            self.assertFalse(self.wait(self.b, "file_done")["ok"])
        self.assertEqual(os.listdir(self.b.downloads), [])


class LossMeter(unittest.TestCase):
    def feed(self, order, start=0, sent=None):
        stats = ReceiverStats(start)
        for seq in order:
            stats.add(seq & 0xFFFF, 0, 100, now_us=0)
        return stats.summary(sent)

    def test_U1_no_loss(self):
        self.assertEqual(self.feed(range(500))["loss_pct"], 0)

    def test_U3_reordering_is_not_loss(self):
        result = self.feed([0, 2, 1, 4, 3])
        self.assertEqual((result["lost"], result["reordered"]), (0, 2))

    def test_U4_duplicates_count_once(self):
        result = self.feed([0, 1, 1, 2, 2, 2])
        self.assertEqual((result["received"], result["duplicates"]), (3, 3))

    def test_U5_wrap_around(self):
        order = [s for s in range(65_000, 200_000) if s % 100]
        result = self.feed(order, start=65_000, sent=135_000)
        self.assertEqual((result["lost"], result["loss_pct"]), (1350, 1.0))

    def test_U6_tail_loss(self):
        self.assertEqual(self.feed(range(90), sent=100)["loss_pct"], 10)
        self.assertEqual(self.feed([], sent=100)["loss_pct"], 100)

    def test_first_packet_lost(self):
        self.assertEqual(self.feed(range(1, 100))["lost"], 1)

    def test_U7_datagram_fits_in_mtu(self):
        size = 20 + 8 + p.MEDIA.size + config.VIDEO_BYTES
        self.assertLessEqual(size, 1500)


class Calls(Base):
    def setUp(self):
        super().setUp()
        self.a, self.b, self.c = (self.client(n, auto_accept=True)
                                  for n in "ABC")
        self.until(lambda: all(c.udp_addr for c in
                               self.server.clients.values()))

    def talk(self, seconds=1.0):
        self.a.invite("B", video=True)
        self.wait(self.b, "call_started")
        time.sleep(seconds)
        self.a.hang_up()
        return [self.wait(c, "call_ended")["streams"] for c in (self.a, self.b)]

    def test_U1_live_call(self):
        for streams in self.talk():
            self.assertEqual(set(streams), {"voice", "video"})
            for stream in streams.values():
                self.assertGreater(stream["received"], 30)
                self.assertEqual(stream["loss_pct"], 0)

    def test_media_before_call_start(self):
        real = ChatClient._start_call

        def slow(client, meta):
            if client.name == "B":
                time.sleep(0.3)            # B handles "accepted" late
            real(client, meta)
        with mock.patch.object(ChatClient, "_start_call", slow):
            for streams in self.talk():
                self.assertEqual(streams["voice"]["loss_pct"], 0)

    def test_U2_loss_is_measured(self):
        for target in (1, 5, 20):
            self.server.udp_loss = target
            streams = self.talk(5)
            lost = sum(s["lost"] for side in streams for s in side.values())
            sent = sum(s["expected"] for side in streams for s in side.values())
            # 1500 packets: allow four standard deviations of random loss
            margin = 4 * (target * (100 - target) / sent) ** 0.5
            self.assertAlmostEqual(100 * lost / sent, target, delta=margin)

    def test_U8_receiver_leaves(self):
        self.a.invite("B")
        self.wait(self.a, "call_started")
        self.b.close()
        self.wait(self.a, "call_ended")
        self.assertIsNone(self.a.call)
        self.until(lambda: not self.server.calls)
        before = self.server.media_forwarded
        time.sleep(0.3)
        self.assertEqual(self.server.media_forwarded, before)

    def test_U9_busy_and_offline(self):
        self.a.invite("B")
        self.wait(self.a, "call_started")
        self.c.invite("B")
        self.assertIn("busy", self.wait(self.c, "error")["text"])
        self.c.invite("Nobody")
        self.assertIn("not available", self.wait(self.c, "error")["text"])

    def test_declined_and_cancelled(self):
        self.b.auto_accept = False
        self.a.invite("B")
        self.b.answer_call(self.wait(self.b, "call_invite")["call"], False)
        self.wait(self.a, "call_rejected")
        self.a.invite("B")
        self.wait(self.b, "call_invite")
        self.until(lambda: self.a._invites)
        self.a.hang_up()
        self.wait(self.b, "call_missed")
        self.assertFalse(self.server.calls)

    def test_forged_token_is_ignored(self):
        self.a.invite("B")
        for client in (self.a, self.b):
            self.wait(client, "call_started")
        cid = self.a.call["id"]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.sendto(p.pack_media(p.VOICE, cid, 12345, 9999, 0, b"x"),
                       ("127.0.0.1", self.server.ports[2]))
            udp.sendto(b"garbage", ("127.0.0.1", self.server.ports[2]))
        time.sleep(0.3)
        self.assertLess(self.b.call["stats"][p.VOICE].highest, 9999)


class Hostile(Base):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.client("A"), self.client("B")

    def tearDown(self):
        if self.server.running:                 # others must be unaffected
            self.a.send_private("B", "alive?")
            self.wait(self.b, "private_msg", text="alive?")
        super().tearDown()

    def refused(self, data):
        sock = self.raw()
        sock.sendall(data)
        frame = p.read_frame(sock)
        self.assertEqual(frame[0], p.ERROR)
        with self.assertRaises((p.ConnectionClosed, OSError)):
            p.read_frame(sock)
        return frame[1]["text"]

    def test_M1_huge_length(self):
        self.assertIn("limit", self.refused(p.HEADER.pack(
            b"CF", 1, p.HELLO, 0, 0, 0, 0xFFFFFFFF)))

    def test_M2_zero_length(self):
        # The fields are unsigned, so a negative length cannot be expressed.
        sock = self.raw_login("Z")
        sock.sendall(p.encode(p.PING))
        self.assertIn("Malformed", self.raw_until(sock, p.ERROR)[1]["text"])

    def test_M3_unknown_type_and_version(self):
        sock = self.raw_login("Z")
        sock.sendall(p.encode(0xEE, {}, msg_id=5))
        self.assertEqual(self.raw_until(sock, p.ERROR)[3], 5)
        sock.sendall(p.encode(p.PING, {"t": 1}))
        self.raw_until(sock, p.PONG)            # still connected
        self.assertIn("version", self.refused(p.HEADER.pack(
            b"CF", 9, p.HELLO, 0, 0, 0, 0)))

    def test_M4_browser_and_noise(self):
        self.refused(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        rng = random.Random(1)
        for _ in range(50):
            sock = self.raw(rng.choice((0, 1)))
            sock.sendall(rng.randbytes(rng.randint(1, 200)))
            sock.close()
        self.refused(p.HEADER.pack(b"CF", 1, p.HELLO, 0, 3, 0, 0) + b"{x}")

    def test_M5_silent_connection(self):
        with mock.patch.object(config, "LOGIN_TIMEOUT", 0.5):
            sock = self.raw()
            start = time.monotonic()
            self.assertEqual(sock.recv(1), b"")
            self.assertLess(time.monotonic() - start, 3)

    def test_M6_before_login(self):
        self.assertIn("log in", self.refused(p.encode(
            p.ROOM_MSG, {"room": config.LOBBY, "text": "x"})))

    def test_M7_forged_sender(self):
        sock = self.raw_login("Mallory")
        sock.sendall(p.encode(p.PRIVATE_MSG, {"to": "B", "from": "A",
                                              "text": "forged"}))
        self.assertEqual(self.wait(self.b, "private_msg", text="forged")
                         ["from"], "Mallory")

    def test_malformed_fields(self):
        sock = self.raw_login("Z")
        for kind, meta in ((p.ROOM_JOIN, {"room": []}), (p.ROOM_JOIN, {}),
                           (p.PRIVATE_MSG, {"to": 5, "text": "x"}),
                           (p.FILE_OFFER, {"name": "x", "size": -1, "to": "A"}),
                           (p.FILE_ACCEPT, {"transfer": {}}),
                           (p.CALL_INVITE, {"to": None})):
            sock.sendall(p.encode(kind, meta))
            self.raw_until(sock, p.ERROR)

    def test_M8_M9_stop_and_restart(self):
        ports = self.server.ports
        self.server.stop()
        for client in (self.a, self.b):
            self.assertIn("shutting down",
                          self.wait(client, "disconnected")["reason"])
        self.server = ChatServer("127.0.0.1", *ports, verbose=False).start()
        self.a, self.b = self.client("A"), self.client("B")


class Metrics(Base):
    def test_T1_T2_wall_clock_is_not_used(self):
        a = self.client("A")
        with mock.patch.object(time, "time", return_value=0):
            self.wait(a, "rtt")
            self.assertLess(self.wait(a, "rtt")["ms"], 1000)

    def test_T3_T4_no_data(self):
        self.assertIsNone(throughput_kbps(100, 0))
        self.assertIsNone(throughput_kbps(0, 1))
        self.assertIsNone(Telemetry("x", enabled=False).summary()
                          ["avg_udp_loss_pct"])
        self.assertIsNone(ReceiverStats().summary()["loss_pct"])

    def test_T5_units(self):
        self.assertEqual(throughput_kbps(125_000, 1), 1000)

    def test_T6_logger_agrees_with_stopwatch(self):
        a, b = self.client("A"), self.client("B", auto_accept=True)
        a.limit_mbps = 20
        a.offer_file(self.file("t.bin", os.urandom(5_000_000)), user="B")
        self.wait(b, "file_progress")
        start = time.perf_counter()
        done = self.wait(b, "file_done")
        watch = 5_000_000 * 8 / (time.perf_counter() - start) / 1000
        self.assertAlmostEqual(done["kbps"] / watch, 1, delta=0.05)

    def test_log_file(self):
        log = Telemetry("Al/i", os.path.join(self.dir, "logs"))
        log.record("rtt", 2.0, "ms")
        log.record("rtt", 4.0, "ms")
        log.close()
        with open(log.path[:-4] + "_summary.json", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["avg_rtt_ms"], 3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
