"""Lightweight telemetry: RTT, throughput and UDP loss (report section D2)."""

import csv
import json
import os
import threading
import time


class ReceiverStats:
    """Loss, reordering, duplicates and jitter for one UDP stream.

    Sequence numbers are 16-bit and wrap, so each one is extended to a full
    integer relative to the highest seen. Late packets fill their gap and are
    therefore not counted as lost.
    """

    WINDOW = 4096        # how far back duplicates and late packets are tracked

    def __init__(self, start_seq=0):
        self.start = start_seq
        self.highest = start_seq - 1
        self.received = 0          # unique packets
        self.duplicates = 0
        self.reordered = 0
        self.bytes = 0
        self.jitter_ms = 0.0
        self._seen = set()
        self._transit = None

    def add(self, seq, stamp_us, size, now_us=None):
        now_us = time.monotonic_ns() // 1000 if now_us is None else now_us
        delta = (seq - self.highest) & 0xFFFF
        ext = self.highest + (delta if delta < 0x8000 else delta - 0x10000)
        if ext in self._seen or ext < self.start or \
                ext <= self.highest - self.WINDOW:
            self.duplicates += 1
            return False
        self._seen.add(ext)
        if ext > self.highest:
            self.highest = ext
        else:
            self.reordered += 1
        if len(self._seen) > 2 * self.WINDOW:
            floor = self.highest - self.WINDOW
            self._seen = {s for s in self._seen if s > floor}
        self.received += 1
        self.bytes += size
        # RFC 3550 jitter. The clock offset between hosts cancels out.
        transit = now_us - stamp_us
        if self._transit is not None:
            self.jitter_ms += (abs(transit - self._transit) / 1000
                               - self.jitter_ms) / 16
        self._transit = transit
        return True

    def summary(self, sent=None):
        """sent is the sender's own total, so losses at the end count too."""
        expected = self.highest - self.start + 1
        if sent is not None:
            expected = max(expected, sent)
        lost = max(0, expected - self.received)
        return {
            "expected": expected, "received": self.received, "lost": lost,
            "loss_pct": 100.0 * lost / expected if expected else None,
            "duplicates": self.duplicates, "reordered": self.reordered,
            "jitter_ms": self.jitter_ms, "bytes": self.bytes,
        }


def throughput_kbps(size_bytes, seconds):
    """Kilobits per second with 1 kb = 1000 bits; None if not measurable."""
    if size_bytes <= 0 or seconds <= 0:
        return None
    return size_bytes * 8 / seconds / 1000


class Telemetry:
    """Appends every sample to a CSV file and keeps values for a summary.

    Durations always come from the monotonic clock. Wall-clock time is used
    only to label rows, so changing the system clock cannot corrupt a result.
    """

    FIELDS = ["wall_time", "elapsed_s", "user", "metric", "value", "unit",
              "detail"]

    def __init__(self, user, folder="logs", enabled=True):
        self.user = user
        self.enabled = enabled
        self._start = time.monotonic()
        self._lock = threading.Lock()
        self._values = {}
        self._file = self._writer = self.path = None
        if enabled:
            os.makedirs(folder, exist_ok=True)
            safe = "".join(c if c.isalnum() else "_" for c in user)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.path = os.path.join(folder, f"{stamp}_{safe}_{os.getpid()}.csv")
            self._file = open(self.path, "a", newline="", encoding="utf-8")
            self._writer = csv.writer(self._file)
            self._writer.writerow(self.FIELDS)

    def record(self, metric, value, unit, detail=""):
        with self._lock:
            self._values.setdefault(metric, []).append(value)
            if self._writer:
                self._writer.writerow([
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    f"{time.monotonic() - self._start:.3f}", self.user,
                    metric, f"{value:.4f}", unit, detail])
                self._file.flush()

    def values(self, metric):
        with self._lock:
            return list(self._values.get(metric, []))

    def average(self, metric):
        """None means "no data", which is not the same as zero."""
        vals = self.values(metric)
        return sum(vals) / len(vals) if vals else None

    def summary(self):
        rtt = self.values("rtt")
        return {
            "user": self.user,
            "avg_rtt_ms": self.average("rtt"),
            "min_rtt_ms": min(rtt) if rtt else None,
            "max_rtt_ms": max(rtt) if rtt else None,
            "rtt_samples": len(rtt),
            "avg_throughput_kbps": self.average("throughput"),
            "avg_udp_loss_pct": self.average("udp_loss"),
            "avg_jitter_ms": self.average("jitter"),
        }

    def close(self):
        with self._lock:
            if self._file and not self._file.closed:
                self._file.close()
                self._writer = None
        if self.path:
            with open(self.path[:-4] + "_summary.json", "w",
                      encoding="utf-8") as handle:
                json.dump(self.summary(), handle, indent=2, ensure_ascii=False)


def show(value, unit="", digits=2):
    return "no data" if value is None else f"{value:.{digits}f}{unit}"
