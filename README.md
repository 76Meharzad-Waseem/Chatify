# Chatify

A multi-user chat platform built on raw Python sockets: group rooms, private
messages, file transfer, and simulated voice and video calls, with built-in
network measurements. It was made for the CSC-203 Computer Networks Complex
Computing Problem (CCP), Part D.

It needs **Python 3.9 or newer** and nothing from pip.

![The Chatify desktop client during a video call](docs/screenshot.png)

## Features

| What it does | Transport |
| --- | --- |
| Group rooms: create, join, leave, broadcast | TCP 5050 |
| One-to-one private messages and a live user list | TCP 5050 |
| Text, document, image and video files, checked with SHA-256 | TCP 5051 |
| Simulated voice (64 kbps) and video (0.96 Mbps) calls | UDP 5052 |
| RTT, throughput, UDP loss and jitter logging | CSV files in `logs/` |
| Desktop GUI (Tkinter) and a terminal client | |

## Why it works this way

On a slow office link, a large file transfer can ruin a voice call. Chatify
gives each kind of traffic its own channel:

- **Chat and files use separate TCP connections.** Both must arrive complete,
  but a chat message should not wait behind file data that is already queued.
- **Calls use UDP.** A late voice packet is useless, so nothing is resent.
  Sequence numbers and timestamps measure loss and jitter instead.

![Architecture: three channels between client and server](docs/architecture.png)

Every TCP message starts with a 16-byte header that gives its type and length.
The exact layout is documented at the top of `protocol.py`.

## Quick start on one computer

```
git clone https://github.com/M-Farjad/Chatify.git
cd Chatify
python server.py
python client.py        (in a second terminal; repeat for more users)
```

Use the server address `127.0.0.1`. On Linux and macOS the command may be
`python3`. For several devices, follow the steps below.

## 1. Start the server (one laptop)

```
python server.py
```

It prints the address the other devices must use, for example
`Clients should connect to 192.168.43.10`. If the laptop has several network
adapters, check the address with `ipconfig` (Windows) or `ip addr` (Linux).

## 2. Start the clients (three or more devices, same Wi-Fi)

```
python client.py
```

Enter the server address and a name. Terminal version, no Tkinter needed:

```
python client.py --cli --host 192.168.43.10 --name Ali
```

Type `/help` for the commands. Received files go to `downloads/`.

## 3. If clients cannot connect

1. **Windows Firewall (server laptop).** Allow Python on *Private networks* when
   Windows asks. If you missed the question, run this once in an administrator
   Command Prompt:
   ```
   netsh advfirewall firewall add rule name="Chatify TCP" dir=in action=allow protocol=TCP localport=5050-5051
   netsh advfirewall firewall add rule name="Chatify UDP" dir=in action=allow protocol=UDP localport=5052
   ```
   Delete the rules after the demo with `netsh advfirewall firewall delete rule name="Chatify TCP"`
   (and the same for `"Chatify UDP"`).
2. **Campus Wi-Fi** often stops devices from reaching each other. Use a phone
   hotspot or your own router.
3. **Linux without Tkinter:** `sudo apt install python3-tk`, or use `--cli`.

## 4. Demo script (about 5 minutes)

1. Start the server and three clients. Every "People online" list updates.
2. Create a room, join it from the other clients, and send messages.
3. Send a private message. Show that the third client does not see it.
4. Send an image, a document and a video. Point at the "SHA-256 verified" line.
5. While a large file is moving, send chat messages: they still arrive.
6. Start a video call. Watch the live packet counter, then hang up for the loss.
7. Restart the server with `python server.py --udp-loss 5` and repeat the call:
   the client reports about 5% loss.
8. Close one client's window. It disappears from every list.
9. Open the CSV in `logs/` and show the RTT, throughput and loss rows.

## 5. Tests

```
python -m unittest discover -s tests -v
```

There are 64 tests and they take about a minute. The IDs in the names (P1, R1, F1, U1, M1, T1 ...) are
listed in `tests/test_chatify.py`.

## 6. Benchmark on your own devices (report section D2)

```
Server laptop:   python server.py
Device 2:        python benchmark.py respond --host SERVER_IP --name BenchB
Device 3:        python benchmark.py respond --host SERVER_IP --name BenchC
Server laptop:   python benchmark.py run --runs 5 --size-mb 50
```

It measures idle, file only, call only, and file plus call, prints a table of
averages and writes every run to `benchmark_results.csv`. To imitate the
10 Mbps bottleneck for the file, add `--limit-mbps 10` to the `run` command.

`testbed/` (Linux, root) rebuilds the exact 3-hop path of question A2 on one
machine. This is what the emulated results in the report used.

### Measured results

Averages of five runs with a 50 MB file on an **emulated** 100 / 10 / 100 Mbps
path. These are not Wi-Fi measurements.

| Condition | RTT (ms) | File time (s) | Voice loss (%) | Video loss (%) | Voice jitter (ms) |
| --- | --: | --: | --: | --: | --: |
| Idle | 9.5 | - | - | - | - |
| File only | 103.8 | 41.07 | - | - | - |
| Call only | 9.5 | - | 0.00 | 0.00 | 0.1 |
| File + call | 96.8 | 46.05 | 0.13 | 0.31 | 7.7 |
| File + call, calls given priority | 107.8 | 46.07 | 0.00 | 0.00 | 0.5 |

Theory predicts 41.10 s for the file alone. The raw data is in `results/`.

## 7. Files

| File | Purpose |
| --- | --- |
| `server.py` | Accepts connections, relays chat, files and media |
| `client.py` | Entry point and terminal interface |
| `gui.py` | Desktop interface |
| `chat_core.py` | Client networking engine used by both interfaces |
| `protocol.py` | Frame and datagram formats, name checks |
| `telemetry.py` | RTT, throughput, loss and jitter |
| `config.py` | Ports, limits and timers |
| `benchmark.py` | Multi-client benchmark |
| `analysis/calculations.py` | Recomputes every number in Parts A, B and C |
| `testbed/` | Link emulator and queuing experiment |
| `results/` | Raw measurements quoted in the report |
| `tests/` | Automated edge-case tests |

## Known limits

Traffic is not encrypted, there are no passwords, and voice and video are
random bytes sent at realistic rates rather than real audio or pictures.
