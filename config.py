"""Shared settings for the Chatify chat system.

Every limit that a test or the report refers to lives here, so there is one
place to look and one place to change.
"""

# --- Transport-layer ports (multiplexing scheme, report section A1) ---------
CONTROL_PORT = 5050      # TCP: login, rooms, chat, presence, signalling, PING
DATA_PORT = 5051         # TCP: file chunks only, so files never block chat
MEDIA_PORT = 5052        # UDP: simulated voice and video

# --- Size limits ------------------------------------------------------------
MAX_META = 8 * 1024              # bytes of JSON metadata in one frame
MAX_PAYLOAD = 1024 * 1024        # bytes of binary payload in one frame
CHUNK_SIZE = 64 * 1024           # bytes of file data in one FILE_CHUNK frame
MAX_FILE_SIZE = 2 * 1024 ** 3    # 2 GiB
MAX_TEXT = 4000                  # characters in one chat message
MAX_NAME = 24                    # characters in a user or room name
MAX_FILENAME = 150               # characters kept from a sender's file name

# --- Timers (seconds) -------------------------------------------------------
LOGIN_TIMEOUT = 5.0      # a connection must log in within this time
PING_INTERVAL = 1.0      # each PING doubles as heartbeat and RTT sample
IDLE_TIMEOUT = 10.0      # no traffic for this long means the peer is dead
OFFER_TIMEOUT = 30.0     # recipients must answer a file offer in this time
STALL_TIMEOUT = 30.0     # a file recipient that reads nothing is dropped
REGISTER_INTERVAL = 2.0  # how often a client refreshes its UDP address

# --- Queues -----------------------------------------------------------------
CONTROL_QUEUE = 1000     # frames waiting for one slow chat client
DATA_QUEUE = 32          # chunks waiting for one slow file recipient

# --- Simulated media --------------------------------------------------------
VOICE_INTERVAL = 0.020   # 50 packets per second, as a 20 ms voice codec
VOICE_BYTES = 160        # 64 kbps of voice payload
VIDEO_INTERVAL = 0.040   # 25 frames per second
VIDEO_PACKETS = 4        # datagrams per frame
VIDEO_BYTES = 1200       # payload per datagram, below the 1500-byte MTU

LOBBY = "Lobby"          # room that always exists and that everyone joins
