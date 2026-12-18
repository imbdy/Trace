"""Compact Python companion. All networking belongs to TraceApp's workers."""

from __future__ import annotations

import ctypes
import math
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog

from .character import CharacterState, stage_label

INK, PAPER, WHITE = "#111317", "#f8f8f6", "#ffffff"
MUTED, RULE, BLUE = "#565c67", "#d6d7db", "#2545ed"
LIGHT, GREEN, RED = "#bac0cb", "#8fe1be", "#ffaca5"
MODES = {"debug": "Investigate", "explain": "Explain", "review": "Review"}
HINTS = {"debug": "Describe a bug or paste a traceback.",
         "explain": "Ask how a file or function works.",
         "review": "Describe what you want reviewed."}


def _reduced_motion() -> bool:
    try:
        enabled = ctypes.c_int()
        ok = ctypes.windll.user32.SystemParametersInfoW(
            0x1042, 0, ctypes.byref(enabled), 0)  # SPI_GETCLIENTAREAANIMATION
        return bool(ok and not enabled.value)
    except (AttributeError, OSError):
        return False


class Companion:
    """A folded face and a keyboard-accessible, single-request editor."""

    def __init__(self, root: tk.Toplevel, *, on_submit=None, on_cancel=None,
                 on_close=None, project_dir=None):
        self.root = root
        self.on_submit, self.on_cancel, self.on_close_cb = on_submit, on_cancel, on_close
        self.face = CharacterState(reduced_motion=_reduced_motion())
        self.project = project_dir or ""
        self.running = self.panel_open = self._destroyed = False
        self._drag = self._position = None
        self._last_frame = time.monotonic()
        self._timer = None
        self._scale = min(2, max(1, root.winfo_fpixels("1i") / 96),
                          root.winfo_screenwidth() / 630)
        self.mode = tk.StringVar(root, "debug")
        self.shot = tk.BooleanVar(root, False)
        self.fix = tk.BooleanVar(root, False)
        self.ui = ("Segoe UI", -self._px(14))
        self.strong = ("Segoe UI", -self._px(14), "bold")
        root.title("Trace")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=INK)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_header()
        self._build_editor()
        self.set_panel(False)
        root.bind("<Escape>", lambda _: self.set_panel(False))
        root.bind("<Control-0>", lambda _: self._place(reset=True))
        root.bind("<Control-o>", lambda _: self._choose_project())
        for i, mode in enumerate(MODES, 1):
            root.bind(f"<Control-Key-{i}>", lambda _, m=mode: self._set_mode(m))
        self._tick()

    def _px(self, size):
        return round(self._scale * size)

    def _button(self, parent, label, command, *, dark=False):
        bg, fg = (INK, WHITE) if dark else (PAPER, INK)
        hover = "#292c33" if dark else "#e8e9ec"
        btn = tk.Button(parent, text=label, command=command, bg=bg, fg=fg,
                        activebackground=hover, activeforeground=fg,
                        highlightthickness=1, highlightbackground=bg,
                        highlightcolor="#7891ff", bd=0, relief="flat",
                        font=self.ui, cursor="hand2", padx=self._px(10),
                        pady=self._px(6))
        return btn

    def _build_header(self):
        header = tk.Frame(self.root, bg=INK, height=self._px(74))
        header.pack(fill="x")
        header.pack_propagate(False)
        self.canvas = tk.Canvas(header, bg=INK, width=self._px(68),
                                bd=0, highlightthickness=0, cursor="hand2")
        self.canvas.pack(side="left", padx=(self._px(5), 0), fill="y")
        self._head = self.canvas.create_polygon(0, 0, 0, 0, 0, 0, smooth=True,
                                               fill="#f2f0e9", outline="")
        self._eyes = [self.canvas.create_oval(0, 0, 0, 0, fill=INK, outline="")
                      for _ in range(2)]
        self._mouth = self.canvas.create_line(0, 0, 0, 0, smooth=True, fill=INK,
                                              width=self._px(2), capstyle="round")
        self._button(header, "Quit", self.close, dark=True).pack(side="right", padx=5)
        self.toggle = self._button(header, "Open", self._toggle, dark=True)
        self.toggle.pack(side="right")
        self.wave = tk.Canvas(header, width=self._px(124), height=self._px(58),
                              bg=INK, highlightthickness=0)
        for n in range(10):
            points = []
            for x in range(0, 121, 4):
                y = 29 + 16 * math.sin((x + n * 5) / 21 - 1.7) + (n - 5) * 1.8
                points.extend((self._px(x), self._px(y)))
            self.wave.create_line(*points, fill="#4665ff", smooth=True)
        title = tk.Frame(header, bg=INK)
        title.pack(side="left", fill="x", expand=True)
        brand = tk.Label(title, text="Trace", bg=INK, fg=WHITE, anchor="w",
                         font=("Segoe UI", -self._px(19), "bold"))
        brand.pack(fill="x")
        self.status = tk.Label(title, text="Ready", bg=INK, fg=LIGHT,
                               anchor="w", font=self.ui, width=1)
        self.status.pack(fill="x")
        for node in (self.canvas, title, brand, self.status, header, self.wave):
            node.bind("<ButtonPress-1>", self._press)
            node.bind("<B1-Motion>", self._move)
            node.bind("<ButtonRelease-1>", self._release)
        self.track = tk.Frame(self.root, height=self._px(3), bg="#252831")
        self.track.pack(fill="x")
        self.fill = tk.Frame(self.track, bg="#526fff")

    def _build_editor(self):
        pad = self._px(16)
        self.editor = tk.Frame(self.root, bg=PAPER, padx=pad, pady=self._px(12))
        bar = tk.Frame(self.editor, bg=PAPER)
        bar.pack(fill="x")
        self.buttons = {}
        for mode in MODES:
            btn = self._button(bar, mode.capitalize(), lambda m=mode: self._set_mode(m))
            btn.pack(side="left", padx=(0, 3))
            self.buttons[mode] = btn
        self.project_btn = self._button(bar, "", self._choose_project)
        self.project_btn.pack(side="right")
        self._project_name()
        self.hint = tk.Label(self.editor, text="", bg=PAPER, fg=MUTED, anchor="w",
                             wraplength=self._px(568), justify="left", font=self.ui)
        self.hint.pack(fill="x", pady=(self._px(10), self._px(7)))
        self.input_text = tk.Text(self.editor, width=1, height=4, wrap="word",
                                  font=("Segoe UI", -self._px(16)), bg=WHITE,
                                  fg=INK, insertbackground=INK, undo=True, bd=0,
                                  padx=pad, pady=self._px(10), highlightthickness=1,
                                  highlightcolor=BLUE, highlightbackground=RULE)
        self.input_text.pack(fill="both", expand=True)
        self.input_text.bind("<Return>", self._on_return)
        self.input_text.bind("<KeyPress>", self._typing, add="+")
        self.input_text.bind("<Tab>", lambda e: self._tab(e, False))
        self.input_text.bind("<Shift-Tab>", lambda e: self._tab(e, True))
        footer = tk.Frame(self.editor, bg=PAPER)
        footer.pack(fill="x", pady=(self._px(10), 0))

        def option(label, var):
            widget = tk.Checkbutton(footer, text=label, variable=var,
                                    bg=PAPER, fg=INK, selectcolor=WHITE,
                                    activebackground=PAPER, activeforeground=BLUE,
                                    font=self.ui, cursor="hand2", bd=0, highlightthickness=1,
                                    highlightbackground=PAPER, highlightcolor=BLUE)
            widget.pack(side="left", padx=(0, self._px(12)))
            return widget

        self.capture = option("Include screenshot", self.shot)
        self.auto = option("Fix it for me", self.fix)
        self.action = self._button(footer, "", self._submit_or_cancel)
        self.action.configure(bg=BLUE, fg=WHITE, activebackground="#1a34bb",
                              activeforeground=WHITE, font=self.strong, padx=pad)
        self.action.pack(side="right")
        self._set_mode("debug")

    @staticmethod
    def _tab(event, back):
        (event.widget.tk_focusPrev() if back else event.widget.tk_focusNext()).focus_set()
        return "break"

    def _set_mode(self, value):
        if self.running:
            return
        self.mode.set(value)
        for name, btn in self.buttons.items():
            btn.configure(bg="#e1e6ff" if name == value else PAPER,
                          fg="#1935bb" if name == value else INK)
        if value != "debug":
            self.fix.set(False)
        self.auto.configure(state="normal" if value == "debug" else "disabled")
        self.action.configure(text=MODES[value])
        self._hint(HINTS[value])

    def _hint(self, text, error=False):
        self.hint.configure(text=str(text)[:260], fg="#a1251a" if error else MUTED)
        if self.panel_open:
            self._place()

    def _project_name(self):
        name = Path(self.project).name or self.project
        self.project_btn.configure(text=(name if len(name) < 26 else "…" + name[-24:])
                                   if name else "Choose project")

    def _choose_project(self):
        if self.running:
            return
        path = filedialog.askdirectory(parent=self.root, mustexist=True,
                                       initialdir=self.project or None, title="Choose project")
        if path:
            self.project = path
            self._project_name()
            self._hint(path)
        self.input_text.focus_set()

    def _place(self, reset=False):
        self.root.update_idletasks()
        width = self._px(614 if self.panel_open else 398)
        height = self.root.winfo_reqheight()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        if reset:
            self._position = None
        cx, y = self._position or (sw // 2, self._px(8))
        x = max(0, min(sw - width, cx - width // 2))
        y = max(0, min(sh - height, y))
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def set_panel(self, opened):
        self.panel_open = bool(opened)
        self.toggle.configure(text="Fold" if opened else "Open")
        if opened:
            self.wave.pack(side="right", after=self.toggle, padx=5)
            self.editor.pack(fill="both", expand=True, padx=1, pady=(0, 1))
        else:
            self.wave.pack_forget()
            self.editor.pack_forget()
        self._place()
        if opened:
            (self.action if self.running else self.input_text).focus_set()

    def _toggle(self):
        self.face.blink.reset(0.0)
        self.set_panel(not self.panel_open)

    def _press(self, event):
        self._drag = (event.x_root, event.y_root,
                      self.root.winfo_x() + self.root.winfo_width() // 2,
                      self.root.winfo_y())
        self._moved = False

    def _move(self, event):
        if self._drag:
            x, y, cx, top = self._drag
            dx, dy = event.x_root - x, event.y_root - y
            if self._moved or abs(dx) + abs(dy) >= 5:
                self._moved = True
                self._position = (cx + dx, top + dy)
                self._place()

    def _release(self, _):
        if self._drag and not self._moved:
            self._toggle()
        self._drag = None

    def _typing(self, event):
        if event.char and not self.running:
            if self.face.mood != "idle":
                self.face.set_mood("idle")
                self.status.configure(text="Ready", fg=LIGHT)
                self._hint(HINTS[self.mode.get()])
                self.fill.place_forget()
            self.face.typing()

    def _on_return(self, event):
        if event.state & 1:
            return None  # Shift+Enter inserts a newline
        if not self.running:
            self._submit_or_cancel()
        return "break"

    def _submit_or_cancel(self):
        if self.running:
            if self.on_cancel:
                self.action.configure(state="disabled", text="Stopping…")
                self.status.configure(text="Stopping…")
                self.on_cancel()
            return
        text = self.input_text.get("1.0", "end").strip()
        if not text:
            self._hint("Enter a question first.", error=True)
            self.input_text.focus_set()
            return
        if self.on_submit:
            self.on_submit(text, self.fix.get(), self.mode.get(),
                           include_screenshot=self.shot.get(), project_dir=self.project)
            self.fix.set(False)
            self.shot.set(False)

    def set_running(self, running):
        self.running = running
        state = "disabled" if running else "normal"
        for control in (*self.buttons.values(), self.project_btn, self.capture, self.input_text):
            control.configure(state=state)
        self.auto.configure(state=state if self.mode.get() == "debug" else "disabled")
        self.action.configure(state="normal", text="Stop" if running else MODES[self.mode.get()])
        self.face.set_mood("working" if running else "idle")

    def cancel_failed(self, reason):
        self.action.configure(state="normal", text="Stop")
        self.status.configure(text="Still working", fg=LIGHT)
        self._hint(reason, error=True)

    def set_stage(self, stage, message="", progress=0.0):
        label, detail = stage_label(stage)
        self.status.configure(text=label, fg=GREEN if stage == "done" else LIGHT)
        try:
            fraction = max(0.0, min(1.0, float(progress or 0)))
        except (TypeError, ValueError):
            fraction = 0.0
        self.fill.place(x=0, y=0, relheight=1, relwidth=fraction)
        if stage == "done":
            self.face.set_mood("done")
            self.input_text.delete("1.0", "end")
            self.input_text.edit_reset()
            self.set_panel(False)
        self._hint(message or detail)

    def set_error(self, message):
        self.face.set_mood("error")
        self.status.configure(text="Needs attention", fg=RED)
        self.fill.place_forget()
        self._hint(message, error=True)

    def close(self):
        if self._destroyed:
            return
        self._destroyed = True
        if self._timer:
            self.root.after_cancel(self._timer)
        self.root.destroy()
        if self.on_close_cb:
            self.on_close_cb()

    def _tick(self):
        now = time.monotonic()
        c = self.canvas
        origin = (c.winfo_rootx() + self._px(34), c.winfo_rooty() + self._px(37))
        frame = self.face.update(now - self._last_frame, c.winfo_pointerxy(), origin)
        self._last_frame = now
        self._draw(frame)
        self._timer = self.root.after(200 if self.face.reduced_motion else 16, self._tick)

    def _draw(self, frame):
        c, s = self.canvas, self._scale
        x, y = 34 * s, (37 + frame["bob"]) * s
        dx, dy = frame["look"]
        # Keep the curved silhouette when moving it. Replacing the vertices
        # with just a bounding box collapses a Tk polygon to a line.
        outline = [(-20, 0), (-20, -21), (0, -21), (20, -21), (20, 0),
                   (20, 21), (0, 21), (-20, 21), (-20, 0)]
        c.coords(self._head, *(v for a, b in outline for v in (x + a*s, y + b*s)))
        x += dx * s * .48
        y += (dy * .44 + frame["droop"] * .46 - 1) * s
        for eye, offset in zip(self._eyes, (-7.6, 7.6)):
            cx = x + offset * s
            h = max(.8, 4.1 * frame["openness"]) * s
            c.coords(eye, cx - 2.4*s, y - h, cx + 2.4*s, y + h)
        mood = frame["mood"]
        if mood in ("done", "error"):
            bend = 14 if mood == "done" else 4
            c.coords(self._mouth, x-5*s, y+9*s, x, y+bend*s, x+5*s, y+9*s)
            c.itemconfigure(self._mouth, state="normal")
        else:
            c.itemconfigure(self._mouth, state="hidden")
