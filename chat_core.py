"""Client engine: networking without any user interface.

The terminal client, the desktop GUI, the benchmark and the tests all use this
class. It reports what happens by putting (event, data) pairs on self.events;
a user interface only reads that queue, so no network thread touches a widget.
"""

import collections
import hashlib
import itertools
import json
import os
import queue
import socket
import threading
import time

import config
import protocol as p
from protocol import close_socket
from telemetry import ReceiverStats, Telemetry, throughput_kbps


class LoginError(Exception):
    pass


class ChatClient:
    def __init__(self, host, name, port=config.CONTROL_PORT,
                 downloads="downloads", logs="logs", telemetry=True,
                 auto_accept=False, limit_mbps=None):
        self.host, self.port, self.name = host, port, name
        self.downloads, self.logs = downloads, logs
        self.telemetry_on = telemetry
        self.auto_accept = auto_accept     # answer offers and calls with yes
        self.limit_mbps = limit_mbps       # optional cap on file sending
        self.events = queue.Queue()
        self.users, self.rooms = [], {}
        self.connected = False
        self.reason = None
        self.call = None                   # the live call, if any
        self.last_call = None              # statistics of the finished call
        self._ids = itertools.count(1)
        self._send_lock = threading.Lock()
        self._data_lock = threading.Lock()
        self._lock = threading.RLock()     # protects the dictionaries below
        self._offers = {}                  # offer msg_id -> path
        self._sending = {}                 # transfer id -> dict
        self._receiving = {}               # transfer id -> dict
        self._invites = {}                 # call id -> invite
        self._early = collections.deque(maxlen=1000)   # media before "start"

    # ----------------------------------------------------------- connection
    def connect(self):
        """Open control TCP, data TCP and UDP. Raises LoginError or OSError."""
        self.sock = socket.create_connection((self.host, self.port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.data_sock = self.udp = None
        try:
            self.sock.sendall(p.encode(p.HELLO, {"name": self.name}))
            msg_type, meta, _, _ = p.read_frame(self.sock)
            if msg_type != p.WELCOME:
                raise LoginError(meta.get("text", "The server refused."))
            self.name, self.token = meta["name"], meta["token"]
            self.data_sock = socket.create_connection(
                (self.host, meta["data_port"]), timeout=5)
            self.data_sock.sendall(p.encode(p.DATA_HELLO,
                                            {"token": self.token}))
            if p.read_frame(self.data_sock)[0] != p.OK:
                raise LoginError("The file channel was refused.")
        except (p.ConnectionClosed, p.ProtocolError) as exc:
            close_socket(self.sock)
            close_socket(self.data_sock)
            raise LoginError(f"Login failed: {exc}") from exc
        except (OSError, LoginError):
            close_socket(self.sock)
            close_socket(self.data_sock)
            raise
        self.media_addr = (self.sock.getpeername()[0], meta["media_port"])
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        self.udp.bind(("", 0))
        self.sock.settimeout(config.IDLE_TIMEOUT)
        self.data_sock.settimeout(None)
        self.telemetry = Telemetry(self.name, self.logs, self.telemetry_on)
        self.connected = True
        for loop in (self._control_loop, self._data_loop, self._udp_loop,
                     self._ping_loop):
            threading.Thread(target=loop, daemon=True).start()
        return self

    def close(self, reason="You signed out."):
        with self._lock:
            if not self.connected:
                return
            self.connected = False
            self.reason = reason
            call = self.call
        if call:
            self._end_call(call, notify=True)
        try:
            self._send(p.BYE)
        except OSError:
            pass
        for sock in (self.sock, self.data_sock, self.udp):
            close_socket(sock)
        with self._lock:
            for item in list(self._receiving.values()):
                self._discard(item)
            self._receiving.clear()
            self._sending.clear()
        self.telemetry.close()
        self._emit("disconnected", reason=reason)

    def _emit(self, event, **data):
        self.events.put((event, data))

    def _send(self, msg_type, meta=None, payload=b""):
        msg_id = next(self._ids)
        frame = p.encode(msg_type, meta, payload, msg_id)
        with self._send_lock:              # frames must not interleave
            self.sock.sendall(frame)
        return msg_id

    # ------------------------------------------------------ public commands
    def create_room(self, room):
        return self._send(p.ROOM_CREATE, {"room": room})

    def join_room(self, room):
        return self._send(p.ROOM_JOIN, {"room": room})

    def leave_room(self, room):
        return self._send(p.ROOM_LEAVE, {"room": room})

    def send_room(self, room, text):
        return self._send(p.ROOM_MSG, {"room": room, "text": text})

    def send_private(self, user, text):
        return self._send(p.PRIVATE_MSG, {"to": user, "text": text})

    def offer_file(self, path, user=None, room=None):
        size = os.path.getsize(path)       # raises OSError if missing
        if not os.path.isfile(path):
            raise OSError("That is not a file.")
        if size > config.MAX_FILE_SIZE:
            raise ValueError("The file is larger than 2 GiB.")
        meta = {"name": os.path.basename(path), "size": size}
        meta.update({"room": room} if room else {"to": user})
        msg_id = next(self._ids)
        with self._lock:                   # stored before the reply can arrive
            self._offers[msg_id] = path
        with self._send_lock:
            self.sock.sendall(p.encode(p.FILE_OFFER, meta, msg_id=msg_id))
        return msg_id

    def answer_file(self, transfer, accept):
        with self._lock:
            item = self._receiving.get(transfer)
            if item is None:
                return
            if accept:
                try:
                    os.makedirs(self.downloads, exist_ok=True)
                    item["path"] = self._free_path(item["name"])
                    item["part"] = item["path"] + ".part"
                    item["file"] = open(item["part"], "wb")
                except OSError as exc:
                    accept = False
                    self._emit("error", text=f"Cannot save the file: {exc}")
            if not accept:
                self._receiving.pop(transfer, None)
        self._send(p.FILE_ACCEPT if accept else p.FILE_REJECT,
                   {"transfer": transfer})

    def invite(self, user, video=False):
        return self._send(p.CALL_INVITE, {"to": user, "video": video})

    def answer_call(self, call_id, accept):
        self._invites.pop(call_id, None)
        self._send(p.CALL_ACCEPT if accept else p.CALL_REJECT,
                   {"call": call_id})

    def hang_up(self):
        call = self.call
        if call:
            self._end_call(call, notify=True)
        else:                              # cancel a call that still rings
            for cid in list(self._invites):
                self._invites.pop(cid, None)
                self._send(p.CALL_END, {"call": cid, "sent": None})

    # ------------------------------------------------------------- TCP loops
    def _ping_loop(self):
        beat = 0
        while self.connected:
            try:
                self._send(p.PING, {"t": time.perf_counter_ns()})
                if beat % int(config.REGISTER_INTERVAL /
                              config.PING_INTERVAL) == 0:
                    self.udp.sendto(p.pack_media(p.REGISTER, 0, self.token, 0,
                                                 0), self.media_addr)
            except OSError:
                return
            beat += 1
            time.sleep(config.PING_INTERVAL)

    def _control_loop(self):
        reason = "The connection to the server was lost."
        try:
            while self.connected:
                msg_type, meta, payload, msg_id = p.read_frame(self.sock)
                if msg_type == p.BYE:
                    reason = meta.get("reason", reason)
                    break
                self._on_control(msg_type, meta, payload, msg_id)
        except (p.ConnectionClosed, p.ProtocolError, OSError):
            pass
        self.close(reason)

    def _on_control(self, msg_type, meta, payload, msg_id):
        if msg_type == p.PONG:
            # Both ends of this measurement use OUR clock.
            rtt = (time.perf_counter_ns() - meta["t"]) / 1e6
            self.telemetry.record("rtt", rtt, "ms")
            self._emit("rtt", ms=rtt)
        elif msg_type == p.USER_LIST:
            self.users = json.loads(payload)
            self._emit("users", users=self.users)
        elif msg_type == p.ROOM_LIST:
            self.rooms = json.loads(payload)
            self._emit("rooms", rooms=self.rooms)
        elif msg_type == p.ROOM_MSG:
            self._emit("room_msg", id=msg_id, **meta)
        elif msg_type == p.PRIVATE_MSG:
            self._emit("private_msg", id=msg_id, **meta)
        elif msg_type == p.ERROR:
            with self._lock:
                self._offers.pop(meta.get("offer"), None)
            self._emit("error", id=msg_id, **meta)
        elif msg_type == p.OK:
            self._on_ok(meta, msg_id)
        elif msg_type == p.FILE_OFFER:
            with self._lock:
                self._receiving[meta["transfer"]] = {
                    "id": meta["transfer"], "size": meta["size"],
                    "name": p.safe_filename(meta["name"]), "file": None,
                    "from": meta["from"], "got": 0, "hash": hashlib.sha256(),
                    "start": None}
            self._emit("file_offer", **meta)
            if self.auto_accept:
                self.answer_file(meta["transfer"], True)
        elif msg_type == p.FILE_START:
            threading.Thread(target=self._send_file, args=(meta["transfer"],),
                             daemon=True).start()
        elif msg_type == p.FILE_RESULT:
            self._on_result(meta)
        elif msg_type == p.FILE_CANCEL:
            self._on_cancel(meta)
        elif msg_type == p.CALL_INVITE:
            self._invites[meta["call"]] = meta
            self._emit("call_invite", **meta)
            if self.auto_accept:
                self.answer_call(meta["call"], True)
        elif msg_type == p.CALL_ACCEPT:
            self._start_call(meta)
        elif msg_type == p.CALL_REJECT:
            self._invites.pop(meta["call"], None)
            self._emit("call_rejected", **meta)
        elif msg_type == p.CALL_END:
            self._on_call_end(meta)

    def _on_ok(self, meta, msg_id):
        if "transfer" in meta:
            with self._lock:
                path = self._offers.pop(msg_id, None)
                if path:
                    self._sending[meta["transfer"]] = {
                        "path": path, "cancel": False, "start": None,
                        "size": os.path.getsize(path)}
        elif "call" in meta:
            self._invites[meta["call"]] = meta
        self._emit("ok", id=msg_id, **meta)

    # ----------------------------------------------------------------- files
    def _send_file(self, tid):
        item = self._sending.get(tid)
        if item is None:
            return
        digest, sent = hashlib.sha256(), 0
        item["start"] = start = time.perf_counter()
        try:
            with open(item["path"], "rb") as handle:
                while not item["cancel"] and self.connected:
                    chunk = handle.read(config.CHUNK_SIZE)
                    if not chunk:
                        break
                    digest.update(chunk)
                    with self._data_lock:
                        self.data_sock.sendall(p.encode(
                            p.FILE_CHUNK, {"transfer": tid}, chunk))
                    sent += len(chunk)
                    self._emit("file_progress", transfer=tid, done=sent,
                               size=item["size"], sending=True)
                    if self.limit_mbps:
                        ahead = sent * 8 / (self.limit_mbps * 1e6) - \
                            (time.perf_counter() - start)
                        if ahead > 0:
                            time.sleep(ahead)
            if not item["cancel"]:
                with self._data_lock:
                    self.data_sock.sendall(p.encode(p.FILE_END, {
                        "transfer": tid, "sha256": digest.hexdigest()}))
        except OSError as exc:
            if self.connected:
                self._emit("error", text=f"Sending failed: {exc}")
                try:
                    self._send(p.FILE_CANCEL, {"transfer": tid})
                except OSError:
                    pass

    def _on_result(self, meta):
        item = self._sending.get(meta["transfer"])
        seconds = None
        if item and item["start"] is not None:
            seconds = time.perf_counter() - item["start"]
        if not meta["remaining"]:
            with self._lock:
                self._sending.pop(meta["transfer"], None)
            if item:
                item["cancel"] = True      # stop reading if everyone failed
        self._emit("file_result", seconds=seconds, **meta)

    def _on_cancel(self, meta):
        with self._lock:
            item = self._sending.pop(meta["transfer"], None)
            if item:
                item["cancel"] = True
            item = self._receiving.pop(meta["transfer"], None)
            if item:
                self._discard(item)
        self._emit("file_cancel", **meta)

    def _free_path(self, name):
        """Never overwrite: report.pdf, report (1).pdf, report (2).pdf ..."""
        stem, ext = os.path.splitext(name)
        for n in itertools.count():
            path = os.path.join(self.downloads,
                                f"{stem} ({n}){ext}" if n else name)
            if not os.path.exists(path) and not os.path.exists(path + ".part"):
                return path

    @staticmethod
    def _discard(item):
        """Remove a partly received file."""
        if item.get("file"):
            item["file"].close()
            try:
                os.remove(item["part"])
            except OSError:
                pass

    def _data_loop(self):
        try:
            while self.connected:
                msg_type, meta, payload, _ = p.read_frame(self.data_sock)
                with self._lock:
                    item = self._receiving.get(meta.get("transfer"))
                if item is None or item["file"] is None:
                    continue               # late chunk of a cancelled file
                if item["start"] is None:
                    item["start"] = time.perf_counter()
                try:
                    if msg_type == p.FILE_CHUNK:
                        self._on_chunk(item, payload)
                    elif msg_type == p.FILE_END:
                        self._on_end(item, meta)
                except (OSError, ValueError) as exc:   # disk full, closed file
                    with self._lock:
                        if self._receiving.pop(item["id"], None) is None:
                            continue       # cancelled meanwhile: no error
                        self._discard(item)
                    self._send(p.FILE_RESULT, {"transfer": item["id"],
                                               "ok": False, "detail": str(exc)})
                    self._emit("error", text=f"Receiving failed: {exc}")
        except (p.ConnectionClosed, p.ProtocolError, OSError):
            self.close("The connection to the server was lost.")

    def _on_chunk(self, item, payload):
        item["file"].write(payload)
        item["hash"].update(payload)
        item["got"] += len(payload)
        self._emit("file_progress", transfer=item["id"], done=item["got"],
                   size=item["size"], sending=False)

    def _on_end(self, item, meta):
        item["file"].close()
        seconds = time.perf_counter() - item["start"]
        ok = item["got"] == item["size"] and \
            item["hash"].hexdigest() == meta.get("sha256")
        with self._lock:
            self._receiving.pop(item["id"], None)
        if ok:
            os.replace(item["part"], item["path"])
        else:
            self._discard(item)
        kbps = throughput_kbps(item["size"], seconds)
        if ok and kbps is not None and item["size"] >= config.CHUNK_SIZE:
            # Tiny files finish inside one read and give meaningless rates.
            self.telemetry.record("throughput", kbps, "kbps",
                                  f"{item['name']} {item['size']} bytes")
        self._send(p.FILE_RESULT, {
            "transfer": item["id"], "ok": ok,
            "detail": "saved, SHA-256 verified" if ok else "checksum mismatch"})
        self._emit("file_done", ok=ok, path=item["path"], size=item["size"],
                   seconds=seconds, kbps=kbps, transfer=item["id"],
                   **{"from": item["from"]})

    # ------------------------------------------------------- voice and video
    def _start_call(self, meta):
        self._invites.pop(meta["call"], None)
        kinds = [p.VOICE] + ([p.VIDEO] if meta["video"] else [])
        call = {"id": meta["call"], "with": meta["with"], "live": True,
                "video": meta["video"], "sent": {k: 0 for k in kinds},
                "stats": {k: ReceiverStats() for k in kinds},
                "peer_sent": None, "peer_done": threading.Event(),
                "start": time.perf_counter()}
        call["threads"] = [threading.Thread(target=self._media_sender,
                                            args=(call, k), daemon=True)
                           for k in kinds]
        for thread in call["threads"]:
            thread.start()
        with self._lock:
            # UDP can overtake the TCP message that starts the call. Those
            # packets were kept and are counted now instead of as lost.
            self.call = call
            for call_id, kind, *sample in self._early:
                if call_id == call["id"] and kind in call["stats"]:
                    call["stats"][kind].add(*sample)
            self._early.clear()
        self._emit("call_started", **meta)

    def _media_sender(self, call, kind):
        """Send at a constant rate. Late is useless, so nothing is resent."""
        interval, count, size = \
            (config.VOICE_INTERVAL, 1, config.VOICE_BYTES) \
            if kind == p.VOICE else \
            (config.VIDEO_INTERVAL, config.VIDEO_PACKETS, config.VIDEO_BYTES)
        payload = os.urandom(size)         # stands in for codec output
        next_time = time.perf_counter()
        while call["live"] and self.connected:
            for _ in range(count):
                try:
                    self.udp.sendto(p.pack_media(
                        kind, call["id"], self.token, call["sent"][kind],
                        time.monotonic_ns() // 1000, payload), self.media_addr)
                except OSError:
                    pass                   # e.g. a full buffer: a lost packet
                call["sent"][kind] += 1
            next_time += interval          # absolute schedule: no drift
            time.sleep(max(0, next_time - time.perf_counter()))

    def _udp_loop(self):
        while self.connected:
            try:
                data, addr = self.udp.recvfrom(2048)
            except OSError:
                if self.connected:
                    time.sleep(0.01)
                    continue
                return
            packet = p.unpack_media(data)
            if packet is None or addr != self.media_addr:
                continue
            kind, call_id, _, seq, stamp, payload = packet
            sample = (seq, stamp, len(payload), time.monotonic_ns() // 1000)
            with self._lock:
                call = self.call
                if call and call["id"] == call_id:
                    if kind in call["stats"]:
                        call["stats"][kind].add(*sample)
                else:
                    self._early.append((call_id, kind, *sample))

    def _on_call_end(self, meta):
        call = self.call
        if call and call["id"] == meta["call"]:
            call["peer_sent"] = meta.get("sent")
            call["peer_done"].set()
            if call["live"]:               # the other side hung up first
                threading.Thread(target=self._end_call, args=(call, True),
                                 daemon=True).start()
        elif self._invites.pop(meta["call"], None):
            self._emit("call_missed", **meta)

    def _end_call(self, call, notify):
        with self._lock:
            if not call["live"]:
                return
            call["live"] = False
        for thread in call["threads"]:
            if thread is not threading.current_thread():
                thread.join(1)
        if notify:
            try:
                self._send(p.CALL_END, {"call": call["id"], "sent": {
                    p.KIND_NAMES[k]: n for k, n in call["sent"].items()}})
            except OSError:
                pass
            call["peer_done"].wait(2)
            time.sleep(0.3)                # let packets in flight arrive
        peer_sent = call["peer_sent"] or {}
        report = {}
        for kind, stats in call["stats"].items():
            name = p.KIND_NAMES[kind]
            report[name] = item = stats.summary(peer_sent.get(name))
            if item["loss_pct"] is not None:
                self.telemetry.record("udp_loss", item["loss_pct"], "%", name)
                self.telemetry.record("jitter", item["jitter_ms"], "ms", name)
        self.last_call = {"with": call["with"], "streams": report,
                          "seconds": time.perf_counter() - call["start"]}
        self.call = None
        self._emit("call_ended", **self.last_call)
