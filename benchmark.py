"""Multi-client benchmark (report section D2).

Device 1:  python server.py
Device 2:  python benchmark.py respond --host SERVER_IP --name BenchB
Device 3:  python benchmark.py respond --host SERVER_IP --name BenchC
Device 1:  python benchmark.py run --host 127.0.0.1 --runs 5 --size-mb 50

"run" measures four conditions: idle, file only, call only, file plus call.
BenchB receives the files and BenchC takes the video calls. Both measure their
own RTT, throughput and loss and report the numbers back as a chat message.
Results are written to benchmark_results.csv and printed as a table.
"""

import argparse
import csv
import json
import os
import queue
import statistics
import tempfile
import time

import config
from chat_core import ChatClient
from telemetry import show

COLUMNS = ["condition", "run", "rtt_ms", "rtt_max_ms", "seconds",
           "throughput_kbps", "voice_loss_pct", "video_loss_pct",
           "voice_jitter_ms"]


def respond(args):
    client = ChatClient(args.host, args.name, args.port, auto_accept=True,
                        downloads=tempfile.mkdtemp()).connect()
    print(f"{client.name} is ready. Leave this window open.")
    rtts, last_file, last_call = [], {}, {}
    while True:
        event, data = client.events.get()
        if event == "rtt":
            rtts.append(data["ms"])
        elif event == "file_done":
            last_file = {"seconds": data["seconds"], "kbps": data["kbps"],
                         "ok": data["ok"]}
            os.remove(data["path"])        # keep disk use small
        elif event == "call_ended":
            last_call = data["streams"]
        elif event == "private_msg" and data["from"] != client.name:
            if data["text"] == "bench:reset":
                rtts, last_file, last_call = [], {}, {}
            elif data["text"] == "bench:report":
                client.send_private(data["from"], "bench:" + json.dumps({
                    "rtt": rtts, "file": last_file, "call": last_call}))
        elif event == "disconnected":
            print(data["reason"])
            return


def wait_for(client, event, timeout, check=lambda d: True):
    end = time.monotonic() + timeout
    while True:
        try:
            name, data = client.events.get(
                timeout=max(0.01, end - time.monotonic()))
        except queue.Empty:
            raise SystemExit(f"Timed out waiting for {event}")
        if name == "disconnected":
            raise SystemExit(data["reason"])
        if name == "error":
            raise SystemExit(data["text"])
        if name == event and check(data):
            return data


def report(client, peer):
    client.send_private(peer, "bench:report")
    data = wait_for(client, "private_msg", 30,
                    lambda d: d["from"] == peer and d["text"][:7] == "bench:{")
    return json.loads(data["text"][6:])


def run(args):
    client = ChatClient(args.host, "BenchA", args.port,
                        limit_mbps=args.limit_mbps).connect()
    wait_for(client, "users", 60, lambda d:
             {args.file_peer, args.call_peer} <= set(d["users"]))
    time.sleep(3)                          # let every UDP address register
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "benchmark.bin")
    with open(path, "wb") as handle:
        for _ in range(args.size_mb):      # 1 MB = 1,000,000 bytes
            handle.write(os.urandom(1_000_000))
    rows = []
    for condition in args.conditions.split(","):
        with_file, with_call = "file" in condition, "call" in condition
        for number in range(1, args.runs + 1):
            for peer in (args.file_peer, args.call_peer):
                client.send_private(peer, "bench:reset")
            if with_call:
                client.invite(args.call_peer, video=True)
                wait_for(client, "call_started", 30)
            if with_file:
                client.offer_file(path, user=args.file_peer)
                result = wait_for(client, "file_result", 3600)
                if not result["ok"]:
                    raise SystemExit("A file arrived damaged.")
            else:
                time.sleep(args.seconds)
            if with_call:
                client.hang_up()
                wait_for(client, "call_ended", 30)
            time.sleep(0.5)
            b, c = report(client, args.file_peer), report(client,
                                                          args.call_peer)
            rtt = b["rtt"] + c["rtt"]
            call, seconds = c["call"], b["file"].get("seconds")
            row = [condition, number, statistics.mean(rtt) if rtt else None,
                   max(rtt) if rtt else None, seconds, b["file"].get("kbps"),
                   call["voice"]["loss_pct"] if call else None,
                   call["video"]["loss_pct"] if call else None,
                   call["voice"]["jitter_ms"] if call else None]
            rows.append(row)
            print("  ".join(f"{n}={show(v) if isinstance(v, float) else v}"
                            for n, v in zip(COLUMNS, row) if v is not None),
                  flush=True)
    client.close()
    with open(args.output, "w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([COLUMNS] + rows)
    print(f"\nAverages (all runs are in {args.output})")
    print(f"{'condition':<12}{'RTT ms':>9}{'time s':>9}{'kbps':>10}"
          f"{'voice loss %':>14}{'video loss %':>14}{'jitter ms':>11}")
    for condition in args.conditions.split(","):
        group = [r for r in rows if r[0] == condition]
        cells = []
        for i in (2, 4, 5, 6, 7, 8):
            vals = [r[i] for r in group if r[i] is not None]
            cells.append(show(statistics.mean(vals) if vals else None))
        print(f"{condition:<12}{cells[0]:>9}{cells[1]:>9}{cells[2]:>10}"
              f"{cells[3]:>14}{cells[4]:>14}{cells[5]:>11}")


def main():
    parser = argparse.ArgumentParser(description="Chatify benchmark")
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("respond", "run"):
        s = sub.add_parser(mode)
        s.add_argument("--host", default="127.0.0.1")
        s.add_argument("--port", type=int, default=config.CONTROL_PORT)
        if mode == "respond":
            s.add_argument("--name", default="BenchB")
        else:
            s.add_argument("--file-peer", default="BenchB")
            s.add_argument("--call-peer", default="BenchC")
            s.add_argument("--runs", type=int, default=5)
            s.add_argument("--size-mb", type=int, default=50)
            s.add_argument("--seconds", type=float, default=20,
                           help="length of the runs without a file")
            s.add_argument("--conditions", default="idle,file,call,file+call")
            s.add_argument("--limit-mbps", type=float)
            s.add_argument("--output", default="benchmark_results.csv")
    args = parser.parse_args()
    (respond if args.mode == "respond" else run)(args)


if __name__ == "__main__":
    main()
