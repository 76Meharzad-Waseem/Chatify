"""Desktop GUI for the Chatify client (bonus feature), built with Tkinter.

Only the main thread touches widgets. It polls client.events every 50 ms.
"""

import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import config
from chat_core import ChatClient, LoginError
from client import describe
from telemetry import show

INK, MUTED, LINE = "#1d2733", "#657282", "#d8dee6"
PAPER, SIDE, ACCENT = "#ffffff", "#f2f5f8", "#0f6b6b"
FONT = "Segoe UI" if os.name == "nt" else "DejaVu Sans"


class App:
    def __init__(self, root, host, port, name, limit_mbps):
        self.root, self.port, self.limit = root, port, limit_mbps
        self.client = None
        self.logs = {}             # ("room"|"user", name) -> list of lines
        self.unread = set()
        self.current = ("room", config.LOBBY)
        self.rate = None           # latest file throughput
        root.title("Chatify")
        root.geometry("940x620")
        root.minsize(760, 480)
        root.configure(bg=PAPER)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=(FONT, 10), background=PAPER, foreground=INK)
        style.configure("Accent.TButton", background=ACCENT, foreground="white")
        style.map("Accent.TButton", background=[("active", "#0b5454"),
                                                ("disabled", LINE)])
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self.build_login(host, name)

    # ----------------------------------------------------------------- login
    def build_login(self, host, name, message=""):
        self.clear()
        box = ttk.Frame(self.root)
        box.place(relx=0.5, rely=0.45, anchor="center")
        ttk.Label(box, text="Chatify", font=(FONT, 22, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14))
        self.host_var, self.name_var = tk.StringVar(value=host), \
            tk.StringVar(value=name)
        for row, (label, var) in enumerate((("Server address", self.host_var),
                                            ("Your name", self.name_var)), 1):
            ttk.Label(box, text=label).grid(row=row, column=0, sticky="w",
                                            padx=(0, 12), pady=5)
            entry = ttk.Entry(box, textvariable=var, width=28)
            entry.grid(row=row, column=1, pady=5)
        entry.focus()
        self.join = ttk.Button(box, text="Connect", style="Accent.TButton",
                               command=self.connect)
        self.join.grid(row=3, column=1, sticky="e", pady=12)
        self.note = ttk.Label(box, text=message, foreground="#a33222",
                              wraplength=340)
        self.note.grid(row=4, column=0, columnspan=2, sticky="w")
        self.enter = self.root.bind("<Return>", lambda _e: self.connect())

    def clear(self):
        self.root.unbind("<Return>")
        for widget in self.root.winfo_children():
            widget.destroy()

    def connect(self):
        self.join.state(["disabled"])
        self.note.config(text="Connecting...", foreground=MUTED)
        client = ChatClient(self.host_var.get().strip(), self.name_var.get(),
                            self.port, limit_mbps=self.limit)
        result = queue.Queue()

        def work():                # connecting may block, so not in the GUI
            try:
                result.put(client.connect())
            except (LoginError, OSError) as exc:
                result.put(exc)

        def check():
            try:
                outcome = result.get_nowait()
            except queue.Empty:
                self.root.after(50, check)
                return
            if isinstance(outcome, Exception):
                self.join.state(["!disabled"])
                text = str(outcome) if isinstance(outcome, LoginError) else \
                    f"Cannot reach the server: {outcome}"
                self.note.config(text=text, foreground="#a33222")
                return
            self.client = client
            self.logs, self.current = {}, ("room", config.LOBBY)
            self.build_main()
            self.root.after(50, self.poll)

        threading.Thread(target=work, daemon=True).start()
        check()

    # ------------------------------------------------------------ main window
    def build_main(self):
        self.clear()
        self.root.title(f"Chatify - {self.client.name}")
        side = tk.Frame(self.root, bg=SIDE, width=210)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        self.room_list = self.side_list(side, "Rooms", 9, "room")
        bar = tk.Frame(side, bg=SIDE)
        bar.pack(fill="x", padx=10)
        for text, action in (("New", self.new_room), ("Join", self.join_room),
                             ("Leave", self.leave_room)):
            ttk.Button(bar, text=text, width=1, command=action).pack(
                side="left", padx=2, fill="x", expand=True)
        self.user_list = self.side_list(side, "People online", 12, "user")

        main = tk.Frame(self.root, bg=PAPER)
        main.pack(side="left", fill="both", expand=True)
        top = tk.Frame(main, bg=PAPER)
        top.pack(fill="x", padx=14, pady=(10, 6))
        self.title = tk.Label(top, bg=PAPER, fg=INK, font=(FONT, 14, "bold"))
        self.title.pack(side="left")
        self.video_btn = ttk.Button(top, text="Video call",
                                    command=lambda: self.start_call(True))
        self.voice_btn = ttk.Button(top, text="Voice call",
                                    command=lambda: self.start_call(False))
        self.video_btn.pack(side="right")
        self.voice_btn.pack(side="right", padx=6)

        self.call_bar = tk.Frame(main, bg=ACCENT)
        self.call_text = tk.Label(self.call_bar, bg=ACCENT, fg="white",
                                  font=(FONT, 10))
        self.call_text.pack(side="left", padx=12, pady=6)
        ttk.Button(self.call_bar, text="Hang up", command=self.hang_up).pack(
            side="right", padx=8, pady=4)

        self.status = tk.Label(main, bg=SIDE, fg=MUTED, anchor="w",
                               font=(FONT, 9), padx=14, pady=5)
        self.status.pack(side="bottom", fill="x")
        low = tk.Frame(main, bg=PAPER)
        low.pack(side="bottom", fill="x", padx=14, pady=10)
        ttk.Button(low, text="Send file", command=self.send_file).pack(
            side="left", padx=(0, 6))
        ttk.Button(low, text="Send", style="Accent.TButton",
                   command=self.send_text).pack(side="right", padx=(6, 0))
        self.entry = ttk.Entry(low, font=(FONT, 11))
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.entry.bind("<Return>", lambda _e: self.send_text())
        self.entry.focus()
        self.progress = ttk.Progressbar(main, maximum=100)

        self.view = tk.Text(main, state="disabled", wrap="word", bd=0,
                            bg=PAPER, fg=INK, font=(FONT, 11), padx=14, pady=6,
                            highlightthickness=0, spacing3=5)
        scroll = ttk.Scrollbar(main, command=self.view.yview)
        self.view.config(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.view.pack(fill="both", expand=True)
        self.view.tag_config("name", foreground=ACCENT, font=(FONT, 11, "bold"))
        self.view.tag_config("time", foreground=MUTED, font=(FONT, 9))
        self.view.tag_config("info", foreground=MUTED, font=(FONT, 10))
        self.refresh_lists()
        self.open_chat(self.current)

    def side_list(self, parent, title, height, kind):
        tk.Label(parent, text=title, bg=SIDE, fg=MUTED, anchor="w",
                 font=(FONT, 9, "bold")).pack(fill="x", padx=12, pady=(12, 2))
        box = tk.Listbox(parent, height=height, bd=0, bg=SIDE, fg=INK,
                         highlightthickness=0, activestyle="none",
                         selectbackground=ACCENT, selectforeground="white",
                         exportselection=False, font=(FONT, 10))
        box.pack(fill="both", expand=kind == "user", padx=8, pady=(0, 6))
        box.names = []

        def pick(_event):
            if box.curselection():
                self.open_chat((kind, box.names[box.curselection()[0]]))
        box.bind("<<ListboxSelect>>", pick)
        return box

    def refresh_lists(self):
        me = self.client.name
        rooms = [(r, f"{r}  ({len(m)})" + ("" if me in m else "  - not joined"))
                 for r, m in self.client.rooms.items()]
        users = [(u, u) for u in self.client.users if u != me]
        for box, kind, items in ((self.room_list, "room", rooms),
                                 (self.user_list, "user", users)):
            box.delete(0, "end")
            box.names = [name for name, _ in items]
            for i, (name, label) in enumerate(items):
                mark = "* " if (kind, name) in self.unread else "  "
                box.insert("end", mark + label)
                if (kind, name) == self.current:
                    box.selection_set(i)

    # --------------------------------------------------------- conversations
    def open_chat(self, key):
        self.current = key
        self.unread.discard(key)
        self.title.config(text=key[1])
        state = "!disabled" if key[0] == "user" else "disabled"
        self.voice_btn.state([state])
        self.video_btn.state([state])
        self.view.config(state="normal")
        self.view.delete("1.0", "end")
        self.view.config(state="disabled")
        for line in self.logs.get(key, []):
            self.draw(line)
        self.refresh_lists()

    def add(self, key, who, text):
        line = (time.strftime("%H:%M"), who, text)
        self.logs.setdefault(key, []).append(line)
        if key == self.current:
            self.draw(line)
        else:
            self.unread.add(key)
            self.refresh_lists()

    def info(self, text, key=None):
        self.add(key or self.current, None, text)

    def draw(self, line):
        stamp, who, text = line
        self.view.config(state="normal")
        self.view.insert("end", stamp + "  ", "time")
        if who:
            self.view.insert("end", who + "  ", "name")
        self.view.insert("end", text + "\n", () if who else "info")
        self.view.config(state="disabled")
        self.view.see("end")

    # ---------------------------------------------------------------- actions
    def safely(self, action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except (OSError, ValueError) as exc:
            self.info(str(exc))

    def send_text(self):
        text = self.entry.get().strip()
        if not text:
            return
        kind, name = self.current
        if len(text) > config.MAX_TEXT:
            self.info(f"Messages are limited to {config.MAX_TEXT} characters.")
            return
        self.entry.delete(0, "end")
        self.safely(self.client.send_room if kind == "room"
                    else self.client.send_private, name, text)

    def send_file(self):
        path = filedialog.askopenfilename(parent=self.root)
        if path:
            kind, name = self.current
            self.safely(self.client.offer_file, path, **{kind: name})
            self.info(f"Offered {os.path.basename(path)} to {name}.")

    def new_room(self):
        name = simpledialog.askstring("New room", "Room name:",
                                      parent=self.root)
        if name:
            self.safely(self.client.create_room, name)

    def join_room(self):
        if self.current[0] == "room":
            self.safely(self.client.join_room, self.current[1])

    def leave_room(self):
        if self.current[0] == "room":
            self.safely(self.client.leave_room, self.current[1])

    def start_call(self, video):
        if self.current[0] == "user":
            self.safely(self.client.invite, self.current[1], video)
            self.show_call(f"Calling {self.current[1]}...")

    def show_call(self, text):
        self.call_text.config(text=text)
        if not self.call_bar.winfo_ismapped():
            self.call_bar.pack(fill="x", after=self.title.master)

    def hang_up(self):
        self.call_text.config(text="Ending the call...")
        threading.Thread(target=self.client.hang_up, daemon=True).start()
        if not self.client.call:
            self.call_bar.pack_forget()

    # ----------------------------------------------------------------- events
    def poll(self):
        progress = None
        while self.client:
            try:
                event, data = self.client.events.get_nowait()
            except queue.Empty:
                break
            if event == "file_progress":
                progress = data            # draw only the newest one
            else:
                self.handle(event, data)
        if not self.client:
            return
        if progress:
            if not self.progress.winfo_ismapped():
                self.progress.pack(side="bottom", fill="x", padx=14)
            self.progress["value"] = 100 * progress["done"] / \
                max(1, progress["size"])
        self.update_status()
        self.root.after(50, self.poll)

    def update_status(self):
        rtt = self.client.telemetry.values("rtt")
        loss = self.client.telemetry.values("udp_loss")
        call = self.client.call
        if call and call["live"]:
            stats = [s.summary() for s in call["stats"].values()]
            got = sum(s["received"] for s in stats)
            want = sum(s["expected"] for s in stats)
            live = 100 * (want - got) / want if want else None
            seconds = int(time.perf_counter() - call["start"])
            self.call_text.config(text=(
                f"{'Video' if call['video'] else 'Voice'} call with "
                f"{call['with']}   {seconds // 60}:{seconds % 60:02d}   "
                f"{got:,} packets, loss {show(live, '%', 1)}"))
        self.status.config(text=(
            f"RTT {show(rtt[-1] if rtt else None, ' ms', 1)}     "
            f"File throughput {show(self.rate, ' kbps', 0)}     "
            f"Last call UDP loss {show(loss[-1] if loss else None, '%', 1)}"))

    def handle(self, event, data):
        if event in ("users", "rooms"):
            if event == "users" and self.current[0] == "user" and \
                    self.current[1] not in data["users"]:
                self.info(f"{self.current[1]} went offline.")
            self.refresh_lists()
        elif event == "room_msg":
            self.add(("room", data["room"]), data["from"], data["text"])
        elif event == "private_msg":
            mine = data["from"] == self.client.name
            self.add(("user", data["to"] if mine else data["from"]),
                     data["from"], data["text"])
        elif event == "file_offer":
            key = ("room", data["room"]) if data["room"] else \
                ("user", data["from"])
            yes = messagebox.askyesno("File offer", parent=self.root, message=(
                f"{data['from']} wants to send {data['name']} "
                f"({data['size'] / 1e6:.2f} MB).\n\nAccept it?"))
            self.safely(self.client.answer_file, data["transfer"], yes)
            self.info(f"{'Receiving' if yes else 'Declined'} {data['name']} "
                      f"from {data['from']}.", key)
        elif event == "call_invite":
            kind = "video" if data["video"] else "voice"
            yes = messagebox.askyesno("Incoming call", parent=self.root,
                                      message=f"{data['from']} is starting a "
                                              f"{kind} call.\n\nAnswer it?")
            self.safely(self.client.answer_call, data["call"], yes)
        elif event == "ok" and "room" in data:
            key = ("room", data["room"])
            self.info(f"You {data['action']} {data['room']}.", key)
            self.open_chat(key if data["action"] == "joined"
                           else ("room", config.LOBBY))
        elif event == "disconnected":
            self.client = None
            self.root.title("Chatify")
            self.build_login(self.host_var.get(), self.name_var.get(),
                             data["reason"])
        elif event == "rtt":
            pass
        else:
            if event == "file_done":
                self.rate = data["kbps"]
            if event in ("file_done", "file_result", "file_cancel"):
                self.progress.pack_forget()
            if event in ("call_ended", "call_rejected", "call_missed") or \
                    (event == "error" and data.get("call")):
                self.call_bar.pack_forget()
            if event == "call_started":
                self.show_call(f"Call with {data['with']}")
            text = describe(event, data)
            if event == "call_started":
                text = f"Call with {data['with']} started."
            if text:
                self.info(text.lstrip("! "))

    def quit(self):
        if self.client:
            client, self.client = self.client, None
            client.close()
        self.root.destroy()


def run(host, port, name, limit_mbps=None):
    root = tk.Tk()
    App(root, host, port, name, limit_mbps)
    root.mainloop()
