"""Chatify chat client.

    python client.py                          desktop GUI (default)
    python client.py --cli --host 192.168.1.5 --name Ali     terminal

Type /help in the terminal client for the list of commands.
"""

import argparse
import shlex
import threading

import config
from chat_core import ChatClient, LoginError
from telemetry import show

HELP = """Commands
  <text>                      send to the current room
  /create ROOM  /join ROOM  /leave ROOM  /room ROOM (switch)
  /users   /rooms             who is online, and in which rooms
  /msg USER TEXT              private message
  /file USER PATH             send a file to one user
  /roomfile PATH              send a file to the current room
  /accept ID   /reject ID     answer a file offer
  /voice USER  /video USER    start a simulated call
  /answer ID   /decline ID    answer a call        /hangup
  /stats                      RTT, throughput and UDP loss so far
  /quit"""


def describe(event, data):
    """Turn an engine event into one line of text, or None to stay silent."""
    if event == "room_msg":
        return f"[{data['room']}] {data['from']}: {data['text']}"
    if event == "private_msg":
        return f"[private] {data['from']} -> {data['to']}: {data['text']}"
    if event == "error":
        return f"! {data['text']}"
    if event == "users":
        return "Online: " + ", ".join(data["users"])
    if event == "file_offer":
        return (f"{data['from']} offers {data['name']} ({data['size']:,} "
                f"bytes). /accept {data['transfer']} or "
                f"/reject {data['transfer']}")
    if event == "file_done":
        if not data["ok"]:
            return "File damaged in transfer and deleted."
        return (f"Saved {data['path']} (SHA-256 verified), "
                f"{show(data['kbps'], ' kbps', 0)}")
    if event == "file_result":
        return f"File for {data['from']}: {data['detail']}"
    if event == "file_cancel":
        return f"File cancelled: {data['reason']}"
    if event == "call_invite":
        kind = "video" if data["video"] else "voice"
        return (f"{data['from']} is calling ({kind}). /answer {data['call']} "
                f"or /decline {data['call']}")
    if event == "call_started":
        return f"Call with {data['with']} started. /hangup to end."
    if event == "call_rejected":
        return f"{data['from']} declined the call."
    if event == "call_missed":
        return "The call was cancelled."
    if event == "call_ended":
        parts = [f"{k}: {v['received']}/{v['expected']} packets, loss "
                 f"{show(v['loss_pct'], '%')}, jitter "
                 f"{show(v['jitter_ms'], ' ms')}"
                 for k, v in data["streams"].items()]
        return "Call ended. " + "; ".join(parts)
    if event == "disconnected":
        return f"Disconnected: {data['reason']}"
    return None


def stats_line(client):
    s = client.telemetry.summary()
    return (f"RTT avg {show(s['avg_rtt_ms'], ' ms')} "
            f"({s['rtt_samples']} samples) | throughput avg "
            f"{show(s['avg_throughput_kbps'], ' kbps', 0)} | UDP loss avg "
            f"{show(s['avg_udp_loss_pct'], '%')}")


def run_command(client, line, state):
    """Execute one typed line. Returns False when the user quits."""
    if not line.startswith("/"):
        client.send_room(state["room"], line)
        return True
    command, _, rest = line[1:].partition(" ")
    rest = rest.strip()
    if command == "quit":
        return False
    if command == "help":
        print(HELP)
    elif command == "stats":
        print(stats_line(client))
    elif command == "users":
        print("Online:", ", ".join(client.users))
    elif command == "rooms":
        for room, members in client.rooms.items():
            print(f"  {room}: {', '.join(members)}")
    elif command in ("create", "join"):
        (client.create_room if command == "create" else client.join_room)(rest)
        state["room"] = rest
    elif command == "room":
        state["room"] = rest
    elif command == "leave":
        client.leave_room(rest)
        state["room"] = config.LOBBY
    elif command == "msg":
        # Quotes allow names with spaces: /msg "Ali Khan" hello
        parts = shlex.split(rest)
        client.send_private(parts[0], " ".join(parts[1:]))
    elif command == "file":
        user, path = shlex.split(rest)
        client.offer_file(path, user=user)
    elif command == "roomfile":
        client.offer_file(rest.strip('"'), room=state["room"])
    elif command in ("accept", "reject"):
        client.answer_file(int(rest), command == "accept")
    elif command in ("voice", "video"):
        client.invite(rest, video=command == "video")
    elif command in ("answer", "decline"):
        client.answer_call(int(rest), command == "answer")
    elif command == "hangup":
        threading.Thread(target=client.hang_up, daemon=True).start()
    else:
        print("Unknown command. Type /help.")
    return True


def run_cli(client):
    def printer():
        while True:
            event, data = client.events.get()
            line = describe(event, data)
            if line:
                print(line, flush=True)
            if event == "disconnected":
                return

    screen = threading.Thread(target=printer, daemon=True)
    screen.start()
    print(HELP)
    state = {"room": config.LOBBY}
    while client.connected:
        try:
            line = input().strip()
            if line and not run_command(client, line, state):
                break
        except (EOFError, KeyboardInterrupt):
            break
        except (IndexError, ValueError):
            print("That command is incomplete. Type /help.")
        except OSError as exc:
            print(f"! {exc}")
    if client.connected:
        print(stats_line(client))
        client.close()
    screen.join(2)
    print(f"Telemetry saved to {client.telemetry.path}")


def main():
    parser = argparse.ArgumentParser(description="Chatify chat client")
    parser.add_argument("--cli", action="store_true", help="terminal client")
    parser.add_argument("--host", default="127.0.0.1", help="server address")
    parser.add_argument("--port", type=int, default=config.CONTROL_PORT)
    parser.add_argument("--name", help="your user name")
    parser.add_argument("--limit-mbps", type=float,
                        help="cap file sending speed, to imitate a slow link")
    args = parser.parse_args()
    if not args.cli:
        try:
            import gui
        except ImportError as exc:
            raise SystemExit(f"The GUI needs Tkinter ({exc}). "
                             "Use --cli instead.")
        gui.run(args.host, args.port, args.name or "", args.limit_mbps)
        return
    while True:
        name = args.name or input("Your name: ")
        client = ChatClient(args.host, name, args.port,
                            limit_mbps=args.limit_mbps)
        try:
            client.connect()
            break
        except LoginError as exc:
            print(exc)
            args.name = None
        except OSError as exc:
            print(f"Cannot reach {args.host}:{args.port} ({exc})")
            if input("Try again? [y/N] ").lower() != "y":
                return
    run_cli(client)


if __name__ == "__main__":
    main()
