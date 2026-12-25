"""Chatify chat server.

Threads
    * one accept thread per TCP listener (control, data)
    * two threads per TCP connection: a reader and a queue-fed writer
    * one UDP thread that relays voice and video datagrams

Shared state (clients, rooms, transfers, calls) is protected by ONE lock,
self.lock. While the lock is held the code only updates dictionaries and puts
frames on control queues; it never touches a socket. A slow or dead client can
therefore never freeze the others.

Run:  python server.py [--host 0.0.0.0] [--port 5050]
"""

import argparse
import itertools
import json
import os
import queue
import random
import secrets
import socket
import threading
import time

import config
import protocol as p
from protocol import close_socket


class Client:
    """Everything the server knows about one logged-in user."""

    def __init__(self, sock, addr, name):
        self.sock, self.addr, self.name = sock, addr, name
        self.token = secrets.randbits(32) or 1   # ties data and UDP to a login
        self.out = queue.Queue(config.CONTROL_QUEUE)
        self.data_sock = None
        self.data_out = queue.Queue(config.DATA_QUEUE)
        self.udp_addr = None
        self.call_id = None
        self.alive = True

    def send(self, msg_type, meta=None, payload=b"", msg_id=0):
        """Queue a control frame. Never blocks."""
        try:
            self.out.put_nowait(p.encode(msg_type, meta, payload, msg_id))
        except queue.Full:
            self.kill()            # reading too slowly: disconnect

    def kill(self):
        self.alive = False
        close_socket(self.sock)
        close_socket(self.data_sock)


class Transfer:
    """One file on its way from a sender to one or more recipients."""

    def __init__(self, tid, sender, recipients, name, size):
        self.id, self.sender, self.name, self.size = tid, sender, name, size
        self.pending = set(recipients)     # not answered yet
        self.accepted = set()              # receiving the file
        self.started = False
        self.relayed = 0
        self.timer = None


class ChatServer:
    def __init__(self, host="0.0.0.0", port=config.CONTROL_PORT,
                 data_port=None, media_port=None, udp_loss=0.0, verbose=True):
        self.host = host
        self.ports = (port,
                      port + 1 if data_port is None else data_port,
                      port + 2 if media_port is None else media_port)
        self.udp_loss = udp_loss           # percent dropped on purpose
        self.verbose = verbose
        self.lock = threading.RLock()
        self.clients = {}                  # lower-case name -> Client
        self.tokens = {}                   # token -> Client
        self.rooms = {config.LOBBY: set()}   # room name -> set of Client
        self.transfers = {}
        self.calls = {}                    # call id -> dict
        self.routes = {}                   # call id -> users, for the UDP relay
        self.ids = itertools.count(1)
        self.running = False
        self.media_forwarded = 0
        self.handlers = {
            p.PING: self.on_ping, p.ROOM_CREATE: self.on_room_create,
            p.ROOM_JOIN: self.on_room_join, p.ROOM_LEAVE: self.on_room_leave,
            p.ROOM_MSG: self.on_room_msg, p.PRIVATE_MSG: self.on_private,
            p.FILE_OFFER: self.on_offer, p.FILE_ACCEPT: self.on_file_answer,
            p.FILE_REJECT: self.on_file_answer,
            p.FILE_CANCEL: self.on_file_cancel,
            p.FILE_RESULT: self.on_file_result,
            p.CALL_INVITE: self.on_call_invite,
            p.CALL_ACCEPT: self.on_call_answer,
            p.CALL_REJECT: self.on_call_answer, p.CALL_END: self.on_call_end,
        }

    def log(self, *words):
        if self.verbose:
            print(time.strftime("[%H:%M:%S]"), *words, flush=True)

    # ---------------------------------------------------------------- start
    def start(self):
        self.control = self._listen(self.ports[0])
        self.data = self._listen(self.ports[1])
        self.media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.media.bind((self.host, self.ports[2]))
        # Port 0 lets the operating system choose; the tests rely on it.
        self.ports = tuple(s.getsockname()[1]
                           for s in (self.control, self.data, self.media))
        self.running = True
        for target, args in ((self._accept, (self.control, self._control_conn)),
                             (self._accept, (self.data, self._data_conn)),
                             (self._media_loop, ())):
            threading.Thread(target=target, args=args, daemon=True).start()
        self.log("Listening: TCP control %d, TCP data %d, UDP media %d"
                 % self.ports)
        return self

    def _listen(self, port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":
            # Allows an immediate restart. On Windows this option would let
            # another program share the port, and it is not needed there.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, port))
        sock.listen(64)
        return sock

    def stop(self):
        self.running = False
        with self.lock:
            clients = list(self.clients.values())
        for client in clients:
            client.send(p.BYE, {"reason": "The server is shutting down."})
        time.sleep(0.3)                    # let the writers flush
        for client in clients:
            client.kill()
        for sock in (self.control, self.data, self.media):
            close_socket(sock)

    def _accept(self, listener, handler):
        while self.running:
            try:
                sock, addr = listener.accept()
            except OSError:
                if not self.running:
                    return
                time.sleep(0.05)
                continue
            threading.Thread(target=handler, args=(sock, addr),
                             daemon=True).start()

    # ----------------------------------------------------- control channel
    def _control_conn(self, sock, addr):
        client = None
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(config.LOGIN_TIMEOUT)
            client = self._login(sock, addr)
            if client is None:
                return
            sock.settimeout(config.IDLE_TIMEOUT)
            while client.alive:
                msg_type, meta, payload, msg_id = p.read_frame(sock)
                if msg_type == p.BYE:
                    break
                handler = self.handlers.get(msg_type)
                if handler is None:
                    client.send(p.ERROR, {"text": "Unknown message type."},
                                msg_id=msg_id)
                    continue
                try:
                    handler(client, msg_type, meta, payload, msg_id)
                except (KeyError, TypeError, ValueError):
                    client.send(p.ERROR, {"text": "Malformed request."},
                                msg_id=msg_id)
        except p.ProtocolError as exc:
            self.log(f"{addr[0]}:{addr[1]} dropped: {exc}")
            try:
                sock.sendall(p.encode(p.ERROR, {"text": str(exc)}))
            except OSError:
                pass
        except (p.ConnectionClosed, OSError):
            pass                           # includes the idle timeout
        finally:
            if client:
                self._logout(client)
            close_socket(sock)

    def _login(self, sock, addr):
        msg_type, meta, _, _ = p.read_frame(sock)
        if msg_type != p.HELLO:
            raise p.ProtocolError("log in first")
        name = p.clean_name(meta.get("name"))
        if name is None:
            sock.sendall(p.encode(p.ERROR, {
                "text": f"Names need 1 to {config.MAX_NAME} visible "
                        "characters."}))
            return None
        with self.lock:
            taken = name.casefold() in self.clients
            if not taken:
                client = Client(sock, addr, name)
                self.clients[name.casefold()] = client
                self.tokens[client.token] = client
                self.rooms[config.LOBBY].add(client)
                client.send(p.WELCOME, {"name": name, "token": client.token,
                                        "data_port": self.ports[1],
                                        "media_port": self.ports[2]})
                self._push_directory()
        if taken:
            sock.sendall(p.encode(p.ERROR,
                                  {"text": f"The name {name} is in use."}))
            return None
        threading.Thread(target=self._control_writer, args=(client,),
                         daemon=True).start()
        self.log(f"{name} joined from {addr[0]}")
        return client

    def _control_writer(self, client):
        while True:
            try:
                frame = client.out.get(timeout=1)
            except queue.Empty:
                if not client.alive:
                    return
                continue
            try:
                client.sock.sendall(frame)
            except OSError:
                client.kill()
                return

    def _logout(self, client):
        with self.lock:
            if self.clients.get(client.name.casefold()) is not client:
                return
            del self.clients[client.name.casefold()]
            self.tokens.pop(client.token, None)
            for room in list(self.rooms):
                self._drop_from_room(client, room)
            for transfer in list(self.transfers.values()):
                if transfer.sender is client:
                    self._cancel(transfer, f"{client.name} disconnected.")
                else:
                    self._drop_recipient(transfer, client, "disconnected")
            call = self.calls.get(client.call_id)
            if call:
                self._finish_call(call, client, None)
            self._push_directory()
        client.kill()
        self.log(f"{client.name} left")

    # ------------------------------------------------------------ directory
    def _push_directory(self):
        """Send every client the same user and room lists (lock held)."""
        users = sorted((c.name for c in self.clients.values()),
                       key=str.casefold)
        user_blob = json.dumps(users, ensure_ascii=False).encode("utf-8")
        rooms = {r: sorted(c.name for c in members)
                 for r, members in sorted(self.rooms.items())}
        room_blob = json.dumps(rooms, ensure_ascii=False).encode("utf-8")
        for client in self.clients.values():
            client.send(p.USER_LIST, payload=user_blob)
            client.send(p.ROOM_LIST, payload=room_blob)

    def _error(self, client, text, msg_id=0, **extra):
        client.send(p.ERROR, {"text": text, **extra}, msg_id=msg_id)

    def _find(self, name):
        return self.clients.get(p.clean_name(name).casefold()
                                if p.clean_name(name) else None)

    def on_ping(self, client, _t, meta, _p, msg_id):
        client.send(p.PONG, {"t": meta["t"]}, msg_id=msg_id)

    # ---------------------------------------------------------------- rooms
    def on_room_create(self, client, _t, meta, _p, msg_id):
        name = p.clean_name(meta["room"])
        if name is None:
            return self._error(client, "That room name is not allowed.", msg_id)
        with self.lock:
            if any(r.casefold() == name.casefold() for r in self.rooms):
                return self._error(client, f"Room {name} already exists. "
                                           "Join it instead.", msg_id)
            self.rooms[name] = {client}
            client.send(p.OK, {"room": name, "action": "joined"},
                        msg_id=msg_id)
            self._push_directory()

    def on_room_join(self, client, _t, meta, _p, msg_id):
        with self.lock:
            members = self.rooms.get(meta["room"])
            if members is None:
                return self._error(client, "That room does not exist.", msg_id)
            members.add(client)            # a set, so joining twice is harmless
            client.send(p.OK, {"room": meta["room"], "action": "joined"},
                        msg_id=msg_id)
            self._push_directory()

    def on_room_leave(self, client, _t, meta, _p, msg_id):
        with self.lock:
            if client not in self.rooms.get(meta["room"], ()):
                return self._error(client, "You are not in that room.", msg_id)
            self._drop_from_room(client, meta["room"])
            client.send(p.OK, {"room": meta["room"], "action": "left"},
                        msg_id=msg_id)
            self._push_directory()

    def _drop_from_room(self, client, room):
        self.rooms[room].discard(client)
        if not self.rooms[room] and room != config.LOBBY:
            del self.rooms[room]           # rule: empty rooms are removed

    def _text(self, client, meta, msg_id):
        text = meta["text"]
        if not isinstance(text, str) or not text.strip():
            self._error(client, "The message is empty.", msg_id)
        elif len(text) > config.MAX_TEXT:
            self._error(client, f"Messages are limited to {config.MAX_TEXT} "
                                "characters.", msg_id)
        else:
            return text
        return None

    def on_room_msg(self, client, _t, meta, _p, msg_id):
        text = self._text(client, meta, msg_id)
        if text is None:
            return
        with self.lock:
            members = self.rooms.get(meta["room"], ())
            if client not in members:
                return self._error(client, "Join the room before sending.",
                                   msg_id)
            # "from" is the logged-in name, never a name claimed in the frame.
            for member in members:
                member.send(p.ROOM_MSG, {"room": meta["room"], "text": text,
                                         "from": client.name}, msg_id=msg_id)

    def on_private(self, client, _t, meta, _p, msg_id):
        text = self._text(client, meta, msg_id)
        if text is None:
            return
        with self.lock:
            target = self._find(meta["to"])
            if target is None:
                return self._error(client, f"{meta['to']} is not online.",
                                   msg_id)
            if target is client:
                return self._error(client, "You cannot message yourself.",
                                   msg_id)
            for user in (target, client):  # the sender's copy confirms delivery
                user.send(p.PRIVATE_MSG, {"from": client.name, "text": text,
                                          "to": target.name}, msg_id=msg_id)

    # ---------------------------------------------------------------- files
    def on_offer(self, client, _t, meta, _p, msg_id):
        name, size = p.safe_filename(meta["name"]), meta["size"]
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError("size")
        if size > config.MAX_FILE_SIZE:
            return self._error(client, "The file is larger than 2 GiB.", msg_id,
                               offer=msg_id)
        with self.lock:
            room = meta.get("room")
            if room is not None:
                members = self.rooms.get(room, ())
                if client not in members:
                    return self._error(client, "Join the room before sending.",
                                       msg_id, offer=msg_id)
                targets = {m for m in members if m is not client}
            else:
                target = self._find(meta["to"])
                targets = {target} - {None, client}
            targets = {t for t in targets if t.data_sock}
            if not targets:
                return self._error(client, "Nobody is available to receive "
                                           "the file.", msg_id, offer=msg_id)
            tid = next(self.ids)
            transfer = self.transfers[tid] = Transfer(tid, client, targets,
                                                      name, size)
            client.send(p.OK, {"transfer": tid, "recipients": len(targets)},
                        msg_id=msg_id)
            for target in targets:
                target.send(p.FILE_OFFER, {"transfer": tid, "name": name,
                                           "size": size, "room": room,
                                           "from": client.name})
            transfer.timer = threading.Timer(config.OFFER_TIMEOUT,
                                             self._offer_expired, (tid,))
            transfer.timer.daemon = True
            transfer.timer.start()

    def _offer_expired(self, tid):
        with self.lock:
            transfer = self.transfers.get(tid)
            if transfer and not transfer.started:
                for client in transfer.pending:
                    client.send(p.FILE_CANCEL, {"transfer": tid,
                                                "reason": "The offer expired."})
                transfer.pending.clear()
                self._maybe_start(transfer)

    def on_file_answer(self, client, msg_type, meta, _p, msg_id):
        with self.lock:
            transfer = self.transfers.get(meta["transfer"])
            if transfer is None or client not in transfer.pending:
                return self._error(client, "That offer is no longer open.",
                                   msg_id)
            transfer.pending.discard(client)
            if msg_type == p.FILE_ACCEPT:
                transfer.accepted.add(client)
            self._maybe_start(transfer)

    def _maybe_start(self, transfer):
        """Start once everyone has answered (lock held)."""
        if transfer.started or transfer.pending:
            return
        if transfer.accepted:
            transfer.started = True
            transfer.sender.send(p.FILE_START, {
                "transfer": transfer.id, "recipients": len(transfer.accepted)})
        else:
            transfer.sender.send(p.FILE_CANCEL, {
                "transfer": transfer.id, "reason": "Nobody accepted the file."})
            self._forget(transfer)

    def _forget(self, transfer):
        if transfer.timer:
            transfer.timer.cancel()
        self.transfers.pop(transfer.id, None)

    def _cancel(self, transfer, reason):
        for client in transfer.accepted | transfer.pending | {transfer.sender}:
            client.send(p.FILE_CANCEL, {"transfer": transfer.id,
                                        "reason": reason})
        self._forget(transfer)

    def _drop_recipient(self, transfer, client, why):
        """One recipient failed; the others keep receiving (lock held)."""
        if client in transfer.pending:
            transfer.pending.discard(client)
            self._maybe_start(transfer)
        elif client in transfer.accepted:
            self._report(transfer, client, False, why)

    def _report(self, transfer, client, ok, detail):
        transfer.accepted.discard(client)
        transfer.sender.send(p.FILE_RESULT, {
            "transfer": transfer.id, "from": client.name, "ok": ok,
            "detail": detail, "remaining": len(transfer.accepted)})
        if not transfer.accepted and transfer.started:
            self._forget(transfer)

    def on_file_cancel(self, client, _t, meta, _p, _id):
        with self.lock:
            transfer = self.transfers.get(meta["transfer"])
            if transfer and transfer.sender is client:
                self._cancel(transfer, f"{client.name} cancelled the file.")

    def on_file_result(self, client, _t, meta, _p, _id):
        with self.lock:
            transfer = self.transfers.get(meta["transfer"])
            if transfer and client in transfer.accepted:
                self._report(transfer, client, bool(meta["ok"]),
                             str(meta.get("detail", ""))[:200])

    # -------------------------------------------------------- data channel
    def _data_conn(self, sock, addr):
        """Second TCP connection of a client: carries only file chunks."""
        client = None
        try:
            sock.settimeout(config.LOGIN_TIMEOUT)
            msg_type, meta, _, _ = p.read_frame(sock)
            with self.lock:
                client = self.tokens.get(meta.get("token"))
                if msg_type != p.DATA_HELLO or client is None or \
                        client.data_sock:
                    client = None
                    return
                client.data_sock = sock
            sock.sendall(p.encode(p.OK))
            sock.settimeout(None)
            threading.Thread(target=self._data_writer, args=(client,),
                             daemon=True).start()
            while client.alive:
                msg_type, meta, payload, _ = p.read_frame(sock)
                if msg_type in (p.FILE_CHUNK, p.FILE_END):
                    self._relay(client, msg_type, meta, payload)
        except (p.ProtocolError, p.ConnectionClosed, OSError, TypeError):
            pass
        finally:
            close_socket(sock)
            if client:
                client.kill()              # without data the login is broken

    def _relay(self, client, msg_type, meta, payload):
        with self.lock:
            transfer = self.transfers.get(meta.get("transfer"))
            if transfer is None or transfer.sender is not client or \
                    not transfer.started:
                return
            transfer.relayed += len(payload)
            if transfer.relayed > transfer.size:
                return self._cancel(transfer, "More data than announced.")
            targets = list(transfer.accepted)
        frame = p.encode(msg_type, meta, payload)
        for target in targets:
            # Outside the lock. Waiting here stops this thread reading, which
            # fills the sender's TCP window: natural end-to-end backpressure.
            deadline = time.monotonic() + config.STALL_TIMEOUT
            while target.alive:
                try:
                    target.data_out.put(frame, timeout=0.5)
                    break
                except queue.Full:
                    with self.lock:
                        if target not in transfer.accepted:
                            break
                        if time.monotonic() > deadline:
                            self._drop_recipient(transfer, target, "stalled")
                            break

    def _data_writer(self, client):
        while client.alive:
            try:
                client.data_sock.sendall(client.data_out.get(timeout=1))
            except queue.Empty:
                continue
            except OSError:
                client.kill()
                return

    # ---------------------------------------------------------------- calls
    def on_call_invite(self, client, _t, meta, _p, msg_id):
        with self.lock:
            target = self._find(meta["to"])
            if target is None or target is client:
                return self._error(client, f"{meta['to']} is not available.",
                                   msg_id, call=True)
            if client.call_id or target.call_id:
                return self._error(client, f"{target.name} is busy."
                                   if target.call_id else
                                   "You are already in a call.", msg_id,
                                   call=not client.call_id)
            video = bool(meta.get("video"))
            cid = next(self.ids)
            self.calls[cid] = {"id": cid, "users": (client, target),
                               "live": False, "ended": set(), "video": video}
            client.call_id = target.call_id = cid
            client.send(p.OK, {"call": cid, "with": target.name}, msg_id=msg_id)
            target.send(p.CALL_INVITE, {"call": cid, "from": client.name,
                                        "video": video})

    def on_call_answer(self, client, msg_type, meta, _p, msg_id):
        with self.lock:
            call = self.calls.get(meta["call"])
            if call is None or client is not call["users"][1] or call["live"]:
                return self._error(client, "That call is over.", msg_id)
            caller = call["users"][0]
            if msg_type == p.CALL_ACCEPT:
                call["live"] = True
                self.routes[call["id"]] = call["users"]
                for user, other in ((caller, client), (client, caller)):
                    user.send(p.CALL_ACCEPT, {"call": call["id"],
                                              "with": other.name,
                                              "video": call["video"]})
            else:
                caller.send(p.CALL_REJECT, {"call": call["id"],
                                            "from": client.name})
                self._drop_call(call)

    def on_call_end(self, client, _t, meta, _p, _id):
        with self.lock:
            call = self.calls.get(meta["call"])
            if call and client.call_id == call["id"]:
                self._finish_call(call, client, meta.get("sent"))

    def _finish_call(self, call, client, sent):
        """Each side reports how many datagrams it sent, so the other side can
        count packets lost at the very end of the call (lock held)."""
        a, b = call["users"]
        other = b if client is a else a
        other.send(p.CALL_END, {"call": call["id"], "from": client.name,
                                "sent": sent})
        call["ended"].add(client)
        client.call_id = None
        if not call["live"] or other in call["ended"] or not client.alive \
                or sent is None:
            self._drop_call(call)

    def _drop_call(self, call):
        self.calls.pop(call["id"], None)
        if call["live"]:
            # Datagrams still in flight are relayed for one more second, so
            # the end of the TCP signalling cannot overtake the media.
            timer = threading.Timer(1.0, self.routes.pop, (call["id"], None))
            timer.daemon = True
            timer.start()
        for user in call["users"]:
            if user.call_id == call["id"]:
                user.call_id = None

    def _media_loop(self):
        """Relay UDP datagrams. Nothing is ever retransmitted or queued."""
        while self.running:
            try:
                data, addr = self.media.recvfrom(2048)
            except OSError:                # Windows reports ICMP errors here
                if self.running:
                    continue
                return
            packet = p.unpack_media(data)
            if packet is None:
                continue
            kind, call_id, token, seq, stamp, payload = packet
            with self.lock:
                client = self.tokens.get(token)
                if client is None:
                    continue
                target = None
                if kind == p.REGISTER:
                    client.udp_addr = addr
                elif kind == p.PROBE:
                    target = addr
                else:
                    users = self.routes.get(call_id, ())
                    if client in users:
                        a, b = users
                        target = (b if client is a else a).udp_addr
            if target is None or \
                    (self.udp_loss and random.random() * 100 < self.udp_loss):
                continue
            try:
                # Token 0: a peer must never learn the sender's secret token.
                self.media.sendto(p.pack_media(kind, call_id, 0, seq, stamp,
                                               payload), target)
                self.media_forwarded += 1
            except OSError:
                pass


def local_ip():
    """Address other devices should use. No packet is actually sent."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def main():
    parser = argparse.ArgumentParser(description="Chatify chat server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=config.CONTROL_PORT,
                        help="control port; data and media use the next two")
    parser.add_argument("--udp-loss", type=float, default=0.0, metavar="PCT",
                        help="drop this percentage of media, for testing")
    args = parser.parse_args()
    server = ChatServer(args.host, args.port, udp_loss=args.udp_loss)
    try:
        server.start()
    except OSError as exc:
        raise SystemExit(f"Cannot start on port {args.port}: {exc}")
    print(f"Clients should connect to {local_ip()}  (Ctrl+C stops the server)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping...")
        server.stop()


if __name__ == "__main__":
    main()
