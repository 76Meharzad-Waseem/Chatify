"""Measures queuing delay on the emulated 10 Mbps link (question A2, part 2).

Sends 1500-byte packets with random (Poisson) arrivals from hq to branch and
compares the extra delay with M/D/1 theory. Both ends run on one machine, so
they share one monotonic clock and one-way delay can be measured directly.

    ./setup_path.sh up 4000
    ip netns exec branch python3 queue_test.py receive &
    ip netns exec hq     python3 queue_test.py send --users 15 --seconds 60
"""

import argparse
import json
import random
import socket
import statistics
import struct
import time

PORT, SIZE = 5999, 1500 - 28               # payload + UDP/IP headers = 1500


def receive():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 23)
    sock.bind(("", PORT))
    delays = []
    while True:
        data, addr = sock.recvfrom(2048)
        if data[:5] == b"RESET":
            delays = []
        elif data[:6] == b"REPORT":
            base = min(delays)
            out = {"packets": len(delays),
                   "base_ms": base / 1e6,
                   "mean_wait_ms": (statistics.fmean(delays) - base) / 1e6,
                   "max_wait_ms": (max(delays) - base) / 1e6}
            sock.sendto(json.dumps(out).encode(), addr)
        else:
            delays.append(time.monotonic_ns() - struct.unpack_from("!Q", data)[0])


def send(users, seconds, seed):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.connect(("10.0.3.2", PORT))
    sock.send(b"RESET")
    time.sleep(0.2)
    rng, rate = random.Random(seed), users * 55
    pad = bytes(SIZE - 8)
    count, due = 0, time.perf_counter()
    end = due + seconds
    while due < end:
        due += rng.expovariate(rate)
        gap = due - time.perf_counter()
        if gap > 0:
            time.sleep(gap)
        sock.send(struct.pack("!Q", time.monotonic_ns()) + pad)
        count += 1
    time.sleep(6)                          # let the queue empty
    sock.settimeout(5)
    sock.send(b"REPORT")
    out = json.loads(sock.recv(2048))
    rho = rate * 12000 / 10e6
    out.update(users=users, sent=count, rho=rho,
               md1_ms=1.2 * rho / (2 * (1 - rho)) if rho < 1 else None)
    print(json.dumps(out), flush=True)


parser = argparse.ArgumentParser()
parser.add_argument("mode", choices=("send", "receive"))
parser.add_argument("--users", type=int, default=15)
parser.add_argument("--seconds", type=float, default=60)
parser.add_argument("--seed", type=int, default=1)
args = parser.parse_args()
receive() if args.mode == "receive" else send(args.users, args.seconds, args.seed)
