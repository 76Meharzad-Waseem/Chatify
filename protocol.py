"""Application-layer framing for Chatify chat (report section A1).

TCP is a byte stream with no message boundaries, so every message is sent as

    +-------+---------+------+-------+----------+--------+-------------+
    | magic | version | type | flags | meta_len | msg_id | payload_len |
    | 2 B   | 1 B     | 1 B  | 2 B   | 2 B      | 4 B    | 4 B         |
    +-------+---------+------+-------+----------+--------+-------------+
    | meta: UTF-8 JSON, meta_len bytes | payload: payload_len raw bytes |

in network byte order. UDP keeps datagram boundaries, so media packets carry a
24-byte header with a sequence number and timestamp instead.
"""

import json
import socket
import struct
import unicodedata

import config

# ---------------------------------------------------------------------------
# TCP frames
# ---------------------------------------------------------------------------
MAGIC = b"CF"
VERSION = 1
HEADER = struct.Struct("!2sBBHHII")          # 16 bytes

# Session control
HELLO, WELCOME, BYE = 0x01, 0x02, 0x03
PING, PONG = 0x04, 0x05
ERROR, OK = 0x06, 0x07
DATA_HELLO = 0x08
# Directory
USER_LIST, ROOM_LIST = 0x10, 0x11
# Rooms
ROOM_CREATE, ROOM_JOIN, ROOM_LEAVE, ROOM_MSG = 0x20, 0x21, 0x22, 0x23
# Private chat
PRIVATE_MSG = 0x30
# Files
FILE_OFFER, FILE_ACCEPT, FILE_REJECT, FILE_START = 0x40, 0x41, 0x42, 0x43
FILE_CHUNK, FILE_END, FILE_CANCEL, FILE_RESULT = 0x44, 0x45, 0x46, 0x47
# Call signalling (the media itself travels over UDP)
CALL_INVITE, CALL_ACCEPT, CALL_REJECT, CALL_END = 0x50, 0x51, 0x52, 0x53

KNOWN_TYPES = frozenset(
    v for k, v in list(globals().items())
    if k.isupper() and isinstance(v, int) and k != "VERSION"
)


class ProtocolError(Exception):
    """The peer sent bytes that break the protocol. The link is closed."""


class ConnectionClosed(Exception):
    """The peer closed the connection (cleanly or in mid-message)."""


def encode(msg_type, meta=None, payload=b"", msg_id=0, flags=0):
    """Build one complete frame."""
    body = b"" if not meta else json.dumps(
        meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > config.MAX_META:
        raise ProtocolError("metadata too large")
    if len(payload) > config.MAX_PAYLOAD:
        raise ProtocolError("payload too large")
    return HEADER.pack(MAGIC, VERSION, msg_type, flags, len(body),
                       msg_id & 0xFFFFFFFF, len(payload)) + body + payload


def decode_header(raw):
    """Validate a header BEFORE any memory is reserved for the body."""
    magic, version, msg_type, flags, meta_len, msg_id, size = HEADER.unpack(raw)
    if magic != MAGIC:
        raise ProtocolError("not a Chatify frame")
    if version != VERSION:
        raise ProtocolError(f"unsupported protocol version {version}")
    if meta_len > config.MAX_META or size > config.MAX_PAYLOAD:
        raise ProtocolError("frame larger than the allowed limit")
    return msg_type, flags, meta_len, msg_id, size


def recv_exact(sock, count):
    """Read exactly count bytes; recv() may return fewer at a time."""
    buffer = bytearray(count)
    view, got = memoryview(buffer), 0
    while got < count:
        n = sock.recv_into(view[got:])
        if n == 0:
            raise ConnectionClosed("peer closed the connection")
        got += n
    return bytes(buffer)


def close_socket(sock):
    """shutdown() first, so a thread blocked in recv() wakes up."""
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


def read_frame(sock):
    """Read one frame. Returns (type, meta, payload, msg_id)."""
    msg_type, _, meta_len, msg_id, size = decode_header(
        recv_exact(sock, HEADER.size))
    meta = {}
    if meta_len:
        try:
            meta = json.loads(recv_exact(sock, meta_len).decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise ProtocolError("metadata is not valid JSON") from exc
        if not isinstance(meta, dict):
            raise ProtocolError("metadata must be a JSON object")
    payload = recv_exact(sock, size) if size else b""
    return msg_type, meta, payload, msg_id


# ---------------------------------------------------------------------------
# UDP media datagrams
# ---------------------------------------------------------------------------
MEDIA_MAGIC = b"CV"
MEDIA = struct.Struct("!2sBBIIHQH")          # 24 bytes
VOICE, VIDEO, REGISTER, PROBE = 1, 2, 3, 4
KIND_NAMES = {VOICE: "voice", VIDEO: "video"}


def pack_media(kind, call_id, token, seq, stamp_us, payload=b""):
    """kind | call | sender's token | 16-bit sequence | timestamp | data."""
    return MEDIA.pack(MEDIA_MAGIC, VERSION, kind, call_id, token,
                      seq & 0xFFFF, stamp_us, len(payload)) + payload


def unpack_media(data):
    """Return (kind, call_id, token, seq, stamp_us, payload) or None."""
    if len(data) < MEDIA.size:
        return None
    magic, version, kind, call_id, token, seq, stamp, size = \
        MEDIA.unpack_from(data)
    if magic != MEDIA_MAGIC or version != VERSION or \
            len(data) != MEDIA.size + size:
        return None
    return kind, call_id, token, seq, stamp, data[MEDIA.size:]


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------
def clean_name(value):
    """Return a safe user/room name, or None if the name is not allowed.

    Rule: 1 to 24 visible characters after trimming. Any script is allowed.
    """
    if not isinstance(value, str):
        return None
    name = unicodedata.normalize("NFC", value).strip()
    if not 1 <= len(name) <= config.MAX_NAME:
        return None
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in name):
        return None
    # A name made only of invisible characters would look empty in the list.
    if all(unicodedata.category(c) in ("Cf", "Zs", "Mn") for c in name):
        return None
    return name


def safe_filename(value):
    """Reduce a sender's file name to one that is safe inside a folder."""
    name = str(value).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join("_" if c in '<>:"|?*' or
                   unicodedata.category(c) in ("Cc", "Cs") else c
                   for c in name).strip(" .")
    if not name:
        name = "file"
    # Names such as CON or NUL are reserved by Windows.
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL"} | {
            f"{d}{i}" for d in ("COM", "LPT") for i in range(1, 10)}:
        name = "_" + name
    # Shorten by bytes, because file systems limit bytes, and keep the suffix.
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, dot, ext = name, "", ""
    while len((stem + dot + ext).encode("utf-8")) > config.MAX_FILENAME:
        stem = stem[:-1]
    return stem + dot + ext
