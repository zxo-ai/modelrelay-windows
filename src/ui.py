"""Native Windows task routing, quota inspection and session history."""

import math
import os
import queue
import sys
import threading
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tkinter import font as tkfont
from tkinter import ttk
from weakref import WeakKeyDictionary

import domain
import providers
from i18n import tr
from models import percent_text
from router import Router


PAPER = "#f3f6f5"
CARD = "#ffffff"
INK = "#1c3434"
MUTED = "#526b67"
LINE = "#cddcd7"
ACCENT = "#006c5e"
LEAF = "#e9f4ec"
RAIL = "#163730"
ACTIVE = "#2a5649"
DOMAINS = ("自动识别", *domain.KEYS)
CHANNELS = ("全部渠道", "CLI", "桌面", "网页")
VALIDITY_HOURS = (1, 5, 24, 72)

CLAUDE_USAGE = (
    "查看 Claude 订阅用量", "https://claude.ai/settings/usage",
    "请使用此入口对应的 Claude 订阅账号登录。",
)
GITHUB_USAGE = (
    "查看 GitHub 个人用量", "https://github.com/settings/billing",
    "个人方案打开后选择 AI usage。组织方案请从头像进入 Copilot settings → Usage。",
)
OPENAI_USAGE = (
    "打开 OpenAI 官方用量说明",
    "https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits",
    "支持的订阅可在「设置 → 用量」查看剩余额度和重置时间。",
)
# Billing belongs to the service channel even when it hosts another vendor's model.
USAGE_PAGES = {
    **dict.fromkeys(("claude-cli", "claude-desktop", "claude-web"), CLAUDE_USAGE),
    **dict.fromkeys(("copilot-cli", "copilot-desktop", "copilot-web"), GITHUB_USAGE),
    **dict.fromkeys(("codex-cli", "codex-desktop", "chatgpt-desktop", "chatgpt-web"), OPENAI_USAGE),
}


def _local_stamp(value):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime("%m-%d %H:%M")


def _known(quota):
    return quota is not None and quota.remaining_percent is not None


def _join(*parts):
    return "  ·  ".join(str(part) for part in parts if part)


def _work_area(root):
    """Return the usable desktop and estimated window decorations in Tk coordinates."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        user32 = ctypes.windll.user32
        if user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            padding = user32.GetSystemMetrics(92)
            frame_width = 2 * (user32.GetSystemMetrics(32) + padding)
            frame_height = 2 * (user32.GetSystemMetrics(33) + padding) + user32.GetSystemMetrics(4)
            return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, frame_width, frame_height
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight(), 16, 40


@dataclass
class Record:
    name: str
    target_id: str
    channel: str
    task: str
    domain: str
    when: str
    state: str
    result: str = ""
    copied: bool = False
    conversation_id: str = ""


class ScrollPane(tk.Frame):
    """Scrollable content that takes the panel's width; text remains selectable."""

    def __init__(self, parent, bg):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, borderwidth=0, highlightthickness=0, takefocus=0)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self.item = self.canvas.create_window(0, 0, anchor="nw", window=self.inner)
        self.canvas.bind("<Configure>", self._resize)
        self.inner.bind("<Configure>", self._measure)

    def _resize(self, event):
        self.canvas.itemconfigure(self.item, width=event.width)
        self._measure()

    def _measure(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_scroll(self, low, high):
        self.bar.set(low, high)
        if float(high) - float(low) < .999:
            if not self.bar.winfo_manager():
                self.bar.pack(side="right", fill="y")
        elif self.bar.winfo_manager():
            self.bar.pack_forget()

    def contains(self, widget):
        while widget is not None:
            if widget is self:
                return True
            widget = getattr(widget, "master", None)
        return False


class Window:
    def __init__(self, root, router=None, provider_api=providers):
        self.root = root
        self.router = Router() if router is None else router
        self.language = self.router.language
        self._captions = WeakKeyDictionary()
        self._combos = []
        self._trees = []
        self.api = provider_api
        self.events = queue.Queue()
        self.ready = self.refreshing = self.closing = False
        self.showing_refresh_error = False
        self.running = None
        self.cancel_event = None
        self.history = []
        self.last_record = None
        self.choice = None
        self.target_ids = []
        self.chosen_id = ""
        self.manual_owner = None
        self.page = "route"
        self.debounce = self.layout_after = self.expiry_timer = None
        self.layout_size = None
        self.scale = max(.8, root.winfo_fpixels("1i") / 96)
        self._fonts = {}
        self.small = False
        self._setup_root()
        self._style()
        self._build()
        self.show_page("route")
        root.bind("<Configure>", self._queue_layout, add="+")
        root.bind("<MouseWheel>", self._wheel, add="+")
        root.bind("<FocusIn>", self._reveal_focus, add="+")
        root.bind("<F5>", lambda _event: self.refresh())
        for i, page in enumerate(("route", "quotas", "history"), 1):
            root.bind("<Alt-Key-%d>" % i, lambda _event, p=page: self.show_page(p))
        root.bind("<Control-Return>", self._keyboard_dispatch)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after_idle(self.refresh)
        root.after(80, self._drain)
        root.after(180_000, self._auto_refresh)

    def px(self, n):
        return max(1, int(round(n * self.scale))) if n else 0

    def t(self, text):
        return tr(text, self.language)

    def _caption(self, widget, key, **values):
        self._captions[widget] = key, values
        text = self.t(key)
        if values:
            translated = {k: self.t(v) if k in ("detail", "name") else v for k, v in values.items()}
            text = text.format(**translated)
        widget.configure(text=text)
        return widget

    def _entry_label(self, entry):
        name, channel = self.t(entry.name), self.t(entry.channel)
        return name if name.casefold().endswith(channel.casefold()) else _join(name, channel)

    def change_language(self, language):
        if language == self.language:
            return
        try:
            self.router.set_language(language)
        except (OSError, ValueError, RuntimeError) as exc:
            self._message("无法保存语言设置。{detail}", detail=str(exc))
            return
        self.language = language
        self.root.title(self.t("ModelRelay · AI 模型路由"))
        text_marks = [(box, str(box.index("insert")), tuple(map(str, box.tag_ranges("sel"))))
                      for box in (self.hist_text, self.output)]
        scrolls = [(w, w.yview()[0]) for w in (self.route_pane.canvas, self.detail_pane.canvas,
                   self.hist_tree, self.entries, self.hist_text, self.output) if w.winfo_ismapped()]
        for widget, (key, values) in list(self._captions.items()):
            if widget.winfo_exists():
                self._caption(widget, key, **values)
        for combo, keys in self._combos:
            index = max(0, combo.current())
            combo.configure(values=tuple(self.t(key) for key in keys))
            combo.current(index)
        for tree, headings in self._trees:
            for col, key in headings:
                tree.heading(col, text=self.t(key))
        self.language_button.configure(text="简体中文" if language == "en" else "English")
        self._layout()
        if self.ready:
            self._targets()
            self._refresh_reading_views()
        else:
            self.target_combo.configure(values=(self.t("自动推荐入口"),))
            self.target_combo.current(0)
        if self.last_record:
            self._output(self.last_record)
        if self.history:
            self._update_history()
        for box, insertion, selection in text_marks:
            box.mark_set("insert", insertion)
            if selection:
                box.tag_add("sel", *selection)
        self.root.update_idletasks()
        for widget, position in scrolls:
            widget.yview_moveto(position)

    def _setup_root(self):
        self.root.title(self.t("ModelRelay · AI 模型路由"))
        self.root.configure(bg=PAPER)
        left, top, sw, sh, chrome_w, chrome_h = _work_area(self.root)
        available_w = max(1, sw - chrome_w)
        available_h = max(1, sh - chrome_h)
        dw, dh = min(self.px(1150), available_w), min(self.px(752), available_h)
        self.root.minsize(min(available_w, self.px(540)), min(available_h, self.px(420)))
        self.root.geometry(f"{dw}x{dh}+{left + (available_w - dw) // 2}+{top + (available_h - dh) // 2}")
        icons = (
            Path(sys.argv[0]).resolve().parent / "ModelRelay.ico",
            Path(__file__).resolve().parent.parent / "assets" / "ModelRelay.ico",
        )
        for icon in icons:
            if not icon.is_file():
                continue
            try:
                self.root.iconbitmap(str(icon))
                break
            except tk.TclError:
                pass
        families = set(tkfont.families(self.root))
        self.family = next((f for f in ("Microsoft YaHei UI", "Microsoft YaHei",
                           "Noto Sans CJK SC", "Segoe UI") if f in families), "TkDefaultFont")

    def font(self, size=10, bold=False):
        key = size, bold
        if key not in self._fonts:
            self._fonts[key] = tkfont.Font(self.root, family=self.family,
                                           size=size, weight="bold" if bold else "normal")
        return self._fonts[key]

    def _style(self):
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", font=self.font(10), foreground=INK)
        style.configure("TCombobox", padding=self.px(5), fieldbackground=CARD, background=CARD,
                        bordercolor=LINE, lightcolor=LINE, darkcolor=LINE, arrowsize=self.px(12))
        style.map("TCombobox", fieldbackground=[("readonly", CARD)], selectbackground=[("readonly", CARD)],
                  selectforeground=[("readonly", INK)], bordercolor=[("focus", ACCENT)])
        style.configure("TEntry", padding=self.px(6), fieldbackground=CARD,
                        bordercolor=LINE, lightcolor=LINE, darkcolor=LINE)
        style.map("TEntry", bordercolor=[("focus", ACCENT)])
        style.configure("TCheckbutton", background=CARD, foreground=INK,
                        font=self.font(9), padding=self.px(2))
        style.map("TCheckbutton", background=[("active", LEAF)])
        style.configure("Filter.TCheckbutton", background=PAPER)
        style.configure("TButton", background=CARD, foreground=INK, bordercolor=LINE, lightcolor=CARD,
                        darkcolor=CARD, padding=(self.px(11), self.px(5)), borderwidth=1, relief="raised")
        style.map("TButton", background=[("active", "#e7f1ec"), ("pressed", "#dbeae1")],
                  foreground=[("disabled", "#7b8985")], bordercolor=[("focus", ACCENT), ("active", ACCENT)])
        style.configure("Primary.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT,
                        darkcolor=ACCENT, lightcolor=ACCENT, font=self.font(10, True))
        style.map("Primary.TButton", background=[("disabled", "#618e83"), ("pressed", "#09574c"), ("active", "#087a68")],
                  foreground=[("disabled", "#eef4f0"), ("!disabled", "white")])
        style.configure("Treeview", fieldbackground=CARD, background=CARD, borderwidth=0,
                        rowheight=self.px(35), font=self.font(10))
        style.map("Treeview", background=[("selected", "#d9eee3")], foreground=[("selected", "#183b30")])
        style.configure("Treeview.Heading", font=self.font(9, True), foreground=MUTED, background="#eff4f1",
                        borderwidth=0, padding=(self.px(5), self.px(6)), relief="flat")
        style.configure("Horizontal.TProgressbar", background="#24876c", troughcolor="#cbded2",
                        borderwidth=0, lightcolor="#24876c", darkcolor="#24876c", thickness=self.px(5))
        style.configure("Vertical.TScrollbar", arrowsize=self.px(12), width=self.px(12))
        self.root.option_add("*TCombobox*Listbox.font", self.font(10))

    def label(self, parent, text="", size=10, bold=False, fg=INK, bg=None, wrap=False, **kwargs):
        bg = bg or parent.cget("bg")
        widget = tk.Label(parent, text=text, font=self.font(size, bold), fg=fg, bg=bg, anchor="w",
                          justify="left", borderwidth=0, padx=0, pady=0, **kwargs)
        if wrap:
            widget.configure(wraplength=self.px(250))
            widget.bind("<Configure>", lambda e: widget.configure(wraplength=max(20, e.width - 2))
                        if int(float(widget.cget("wraplength"))) != max(20, e.width - 2) else None)
        return self._caption(widget, text)

    def btn(self, parent, text, command, primary=False):
        button = ttk.Button(parent, command=command, width=-1, style="Primary.TButton" if primary else "TButton",
                            cursor="hand2", takefocus=True)
        return self._caption(button, text)

    def frame(self, parent, bg=None, **kwargs):
        return tk.Frame(parent, bg=bg or parent.cget("bg"), bd=0, **kwargs)

    def card(self, parent, bg=CARD, border=LINE, pad=16):
        return tk.Frame(parent, bg=bg, highlightbackground=border, highlightthickness=self.px(1),
                        padx=self.px(pad), pady=self.px(pad), borderwidth=0)

    def combo(self, parent, variable, values=(), width=12, fixed=True):
        box = ttk.Combobox(parent, textvariable=variable, values=tuple(self.t(v) for v in values),
                           state="readonly", width=width, font=self.font(10), exportselection=False)
        box.current(values.index(variable.get()) if variable.get() in values else 0)
        if fixed:
            self._combos.append((box, values))
        return box

    def text_box(self, parent, height, readonly=False):
        frame = tk.Frame(parent, bg=LINE, highlightthickness=self.px(1), highlightbackground=LINE,
                         highlightcolor=ACCENT, takefocus=False)
        box = tk.Text(frame, height=height, width=1, wrap="word", undo=not readonly, relief="flat", bd=0,
                      bg=CARD, fg=INK, font=self.font(10), insertbackground=INK, padx=self.px(9), pady=self.px(7),
                      highlightthickness=0, selectbackground="#bee7d8", selectforeground=INK,
                      state="disabled" if readonly else "normal", takefocus=True)
        bar = ttk.Scrollbar(frame, orient="vertical", command=box.yview)
        box.configure(yscrollcommand=lambda low, high: self._toggle_bar(bar, low, high))
        box.pack(side="left", fill="both", expand=True)
        box.bind("<FocusIn>", lambda _e: frame.configure(highlightbackground=ACCENT))
        box.bind("<FocusOut>", lambda _e: frame.configure(highlightbackground=LINE))
        box.bind("<Control-a>", lambda _e: self._select_all(box))
        box.bind("<Tab>", lambda _e: self._move_focus(box, False))
        box.bind("<Shift-Tab>", lambda _e: self._move_focus(box, True))
        return frame, box

    @staticmethod
    def _toggle_bar(bar, low, high):
        bar.set(low, high)
        if float(high) - float(low) < .999:
            if not bar.winfo_manager():
                bar.pack(side="right", fill="y")
        elif bar.winfo_manager():
            bar.pack_forget()

    @staticmethod
    def _select_all(box):
        box.tag_add("sel", "1.0", "end-1c")
        return "break"

    @staticmethod
    def _move_focus(widget, backwards):
        nxt = widget.tk_focusPrev() if backwards else widget.tk_focusNext()
        if nxt:
            nxt.focus_set()
        return "break"

    @staticmethod
    def _set_text(box, text):
        if box.get("1.0", "end-1c") == text:
            return
        box.configure(state="normal")
        box.delete("1.0", "end")
        box.insert("1.0", text)
        box.configure(state="disabled")

    def _build(self):
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(1, weight=1)
        self.side = tk.Frame(self.root, bg=RAIL, width=self.px(170))
        self.side.grid(row=0, column=0, sticky="nsew")
        self.side.grid_propagate(False)
        self.side.grid_columnconfigure(0, weight=1)
        self.side.grid_rowconfigure(4, weight=1)
        self.brand = self.frame(self.side)
        self.brand.grid(row=0, column=0, sticky="ew", padx=self.px(16), pady=(self.px(25), self.px(25)))
        mark = tk.Canvas(self.brand, width=self.px(34), height=self.px(34), highlightthickness=0, bg=RAIL)
        mark.pack(side="left")
        s = self.scale
        mark.create_oval(0, 0, int(33 * s), int(33 * s), fill="#a2dfba", outline="")
        mark.create_line(*(int(v * s) for v in (5, 21, 10, 21, 14, 18, 18, 10, 21, 8, 26, 8)),
                         width=self.px(2.4), fill="#174a39", smooth=True, capstyle="round")
        mark.create_line(*(int(v * s) for v in (14, 18, 18, 22, 21, 24, 26, 24)),
                         width=self.px(2.4), fill="#174a39", smooth=True, capstyle="round")
        self.brand_name = self.label(self.brand, "ModelRelay", 13, True, "white")
        self.brand_name.pack(side="left", padx=(self.px(7), 0))
        self.nav = {}
        nav_labels = (("route", "路由工作台"), ("quotas", "额度与入口"), ("history", "本次记录"))
        for i, (name, title) in enumerate(nav_labels, 1):
            button = tk.Button(self.side, text=self.t(title), font=self.font(10, True), fg="#d7e7df", bg=RAIL,
                               anchor="w", justify="left", padx=self.px(11), pady=self.px(8),
                               highlightthickness=1, highlightcolor="#9edebd", highlightbackground=RAIL,
                               relief="flat", bd=0, activeforeground="white", activebackground=ACTIVE,
                               cursor="hand2", command=lambda n=name: self.show_page(n))
            button.grid(row=i, column=0, sticky="ew", padx=self.px(10), pady=(0, self.px(4)))
            self.nav[name] = button
        self.side_footer = self.frame(self.side)
        self.side_footer.grid(row=5, column=0, sticky="ew", padx=self.px(16), pady=self.px(15))
        self.frame(self.side_footer, "#3b5a50", height=1).pack(fill="x", pady=(0, self.px(8)))
        self.sync_text = self.label(self.side_footer, "正在读取本机状态…", 8, fg="#b7cdc1", wrap=True)
        self.sync_text.pack(fill="x")
        self.main = self.frame(self.root, PAPER, padx=self.px(21), pady=self.px(16))
        self.main.grid(row=0, column=1, sticky="nsew")
        self.main.grid_columnconfigure(0, weight=1)
        self.main.grid_rowconfigure(1, weight=1)
        head = self.frame(self.main)
        head.grid(row=0, column=0, sticky="ew", pady=(0, self.px(11)))
        head.grid_columnconfigure(0, weight=1)
        self.heading = self.label(head, "", 21, True)
        self.heading.grid(row=0, column=0, sticky="w")
        self.subtitle = self.label(head, "", 9, fg=MUTED, wrap=True)
        self.subtitle.grid(row=1, column=0, sticky="ew", pady=(self.px(2), 0))
        self.refresh_button = self.btn(head, "刷新", self.refresh)
        self.refresh_button.grid(row=0, column=2, rowspan=2, padx=(self.px(6), 0))
        self.language_button = ttk.Button(head, text="简体中文" if self.language == "en" else "English", width=-1,
                                          command=lambda: self.change_language("zh" if self.language == "en" else "en"))
        self.language_button.grid(row=0, column=1, rowspan=2, padx=(self.px(6), 0))
        self.body = self.frame(self.main)
        self.body.grid(row=1, column=0, sticky="nsew")
        self.body.grid_columnconfigure(0, weight=1)
        self.body.grid_rowconfigure(0, weight=1)
        self.notice = self.label(self.main, "", 9, fg=MUTED, wrap=True)
        self.notice.grid(row=2, column=0, sticky="ew", pady=(self.px(5), 0))
        self.notice.grid_remove()
        self.route_pane = ScrollPane(self.body, PAPER)
        self.route_view = self.route_pane
        self.quota_view = self.frame(self.body)
        self.history_view = self.frame(self.body)
        self.views = {"route": self.route_view, "quotas": self.quota_view, "history": self.history_view}
        for view in self.views.values():
            view.grid(row=0, column=0, sticky="nsew")
        self._build_route()
        self._build_quotas()
        self._build_history()

    def _build_route(self):
        host = self.route_pane.inner
        metrics = self.card(host, pad=12)
        metrics.pack(fill="x", pady=(0, self.px(10)))
        self.counts = []
        for i, label in enumerate(("检测到的本机入口", "有额度读数的入口", "本次派发")):
            metrics.grid_columnconfigure(i, weight=1, uniform="metrics")
            cell = self.frame(metrics)
            cell.grid(row=0, column=i, sticky="ew", padx=self.px(3))
            self.label(cell, label, 9, fg=MUTED, wrap=True).pack(fill="x")
            value = self.label(cell, "0" if i == 2 else "—", 17, True, fg=ACCENT if i == 0 else INK)
            value.pack(anchor="w")
            self.counts.append(value)
        self.compose = self.frame(host)
        self.compose.pack(fill="x")
        self.task_card = self.card(self.compose)
        self.result_card = self.card(self.compose, LEAF, "#c7ddd0")
        self.label(self.task_card, "新任务", 14, True).pack(anchor="w")
        self.label(self.task_card, "任务内容", 9, True, fg=MUTED).pack(anchor="w", pady=(self.px(10), self.px(4)))
        self.prompt_frame, self.prompt = self.text_box(self.task_card, 5)
        self.prompt_frame.pack(fill="x")
        self.prompt_hint = self.label(self.prompt_frame, "输入任务，例如：给这段 Python 代码写单元测试。",
                                      10, fg="#657c73", bg=CARD, wrap=True)
        self.prompt_hint.place(x=self.px(10), y=self.px(7), relwidth=1, width=-self.px(24))
        self.prompt_hint.bind("<Button-1>", lambda _e: self.prompt.focus_set())
        self.prompt.bind("<<Modified>>", self._prompt_changed)
        self.prompt.bind("<Control-Return>", self._keyboard_dispatch)
        fields = self.frame(self.task_card)
        fields.pack(fill="x", pady=(self.px(9), 0))
        fields.grid_columnconfigure(0, weight=2)
        fields.grid_columnconfigure(1, weight=3)
        self.label(fields, "任务类型", 9, True, fg=MUTED).grid(row=0, column=0, sticky="w", pady=(0, self.px(3)))
        self.label(fields, "路由模式", 9, True, fg=MUTED).grid(row=0, column=1,
                                                           sticky="w", padx=(self.px(5), 0), pady=(0, self.px(3)))
        self.domain_var = tk.StringVar(self.root, "自动识别")
        self.domain_combo = self.combo(fields, self.domain_var, DOMAINS, 8)
        self.domain_combo.grid(row=1, column=0, sticky="ew", padx=(0, self.px(4)))
        self.domain_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_route())
        self.target_var = tk.StringVar(self.root, "自动推荐入口")
        self.target_combo = self.combo(fields, self.target_var, ("自动推荐入口",), 10, fixed=False)
        self.target_combo.grid(row=1, column=1, sticky="ew", padx=(self.px(5), 0))
        self.target_combo.bind("<<ComboboxSelected>>", self._target_changed)
        self.label(self.result_card, "本次路由", 10, True, fg="#356a51").pack(anchor="w")
        self.choice_name = self.label(self.result_card, "正在检测入口…", 16, True, wrap=True)
        self.choice_name.pack(fill="x", pady=(self.px(4), 0))
        self.choice_meta = self.label(self.result_card, "", 9, fg=MUTED, wrap=True)
        self.choice_meta.pack(fill="x", pady=(self.px(2), 0))
        self.choice_quota = self.label(self.result_card, "", 11, True, fg=ACCENT, wrap=True)
        self.choice_quota.pack(fill="x", pady=(self.px(9), 0))
        self.choice_source = self.label(self.result_card, "", 9, fg=MUTED, wrap=True)
        self.choice_reason = self.label(self.result_card, "", 9, fg="#38594b", wrap=True)
        self.choice_reason.pack(fill="x", pady=(self.px(4), self.px(9)))
        self.run_button = self.btn(self.result_card, "执行任务", self.dispatch, True)
        self.run_button.pack(anchor="w")
        self.run_button.state(["disabled"])
        self.out_card = self.card(host)
        line = self.frame(self.out_card)
        line.pack(fill="x")
        self.label(line, "执行结果", 14, True).pack(side="left")
        self.copy_output = self.btn(line, "复制结果", lambda: self._copy(
            self._result_text(self.last_record) if self.last_record else "", "已复制执行结果。"))
        self.copy_output.pack(side="right")
        self.copy_output.state(["disabled"])
        self.cancel_button = self.btn(line, "取消执行", self.cancel)
        self.out_status = self.label(self.out_card, "任务执行后，返回内容会显示在这里。", 9, fg=MUTED, wrap=True)
        self.out_status.pack(fill="x", pady=(self.px(6), 0))
        self.resume_output = self.btn(self.out_card, "继续原 Antigravity 会话", lambda: self._resume(self.last_record))
        self.output_frame, self.output = self.text_box(self.out_card, 8, True)
        self.copy_prompt = self.btn(self.out_card, "复制任务内容", lambda: self._copy(
            self.last_record.task if self.last_record else "", "已复制原任务。"))
        self.quota_preview = self.card(host)
        self.quota_preview.pack(fill="x", pady=(self.px(10), 0))
        preview_head = self.frame(self.quota_preview)
        preview_head.pack(fill="x")
        self.label(preview_head, "额度速览", 14, True).pack(side="left")
        self.btn(preview_head, "查看全部", lambda: self.show_page("quotas")).pack(side="right")
        self.preview_list = self.frame(self.quota_preview)
        self.preview_list.pack(fill="x", pady=(self.px(7), 0))
        self.label(self.preview_list, "正在读取支持渠道的额度…", 9, fg=MUTED, wrap=True).pack(fill="x")

    def _tree(self, parent, columns, headers, widths, height):
        tree = ttk.Treeview(parent, columns=columns, show="headings",
                            selectmode="browse", height=height, takefocus=True)
        bar = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=lambda low, high: self._toggle_bar(bar, low, high))
        tree.pack(side="left", expand=True, fill="both")
        self._trees.append((tree, tuple(zip(columns, headers))))
        for i, col in enumerate(columns):
            tree.heading(col, text=self.t(headers[i]), anchor="w")
            tree.column(col, width=self.px(widths[i]), minwidth=self.px(
                34 if i else 60), anchor="w", stretch=i == 0)
        return tree

    def _build_quotas(self):
        self.quota_view.grid_columnconfigure(0, weight=1)
        self.quota_view.grid_rowconfigure(1, weight=1)
        filters = self.frame(self.quota_view)
        filters.grid(row=0, column=0, sticky="ew", pady=(0, self.px(8)))
        filters.grid_columnconfigure(1, weight=1)
        self.label(filters, "搜索", 9, fg=MUTED).grid(row=0, column=0, padx=(0, self.px(5)))
        self.search_var = tk.StringVar(self.root)
        self.search = ttk.Entry(filters, textvariable=self.search_var, width=8)
        self.search.grid(row=0, column=1, sticky="ew")
        self.search_var.trace_add("write", lambda *_args: self.update_entries())
        self.channel_var = tk.StringVar(self.root, "全部渠道")
        self.channel_combo = self.combo(filters, self.channel_var, CHANNELS, 11)
        self.channel_combo.grid(row=0, column=2, padx=self.px(6))
        self.channel_combo.bind("<<ComboboxSelected>>", lambda _e: self.update_entries())
        self.available_var = tk.BooleanVar(self.root, False)
        filter_button = ttk.Checkbutton(filters, variable=self.available_var,
                                        command=self.update_entries, style="Filter.TCheckbutton")
        self._caption(filter_button, "仅可用").grid(row=0, column=3)
        self.quotas_grid = self.frame(self.quota_view)
        self.quotas_grid.grid(row=1, column=0, sticky="nsew")
        self.entries_card = self.card(self.quotas_grid, pad=4)
        self.entries = self._tree(self.entries_card, ("name", "channel", "pct"),
                                  ("入口名称", "渠道", "剩余"), (170, 68, 65), 6)
        self.entries.bind("<<TreeviewSelect>>", lambda _e: self._show_entry())
        self.detail_shell = self.card(self.quotas_grid, pad=0)
        self.detail_pane = ScrollPane(self.detail_shell, CARD)
        self.detail_pane.pack(fill="both", expand=True)
        self.detail = self.frame(self.detail_pane.inner, padx=self.px(13), pady=self.px(12))
        self.detail.pack(fill="both", expand=True)
        self.detail_name = self.label(self.detail, "请选择入口", 14, True, wrap=True)
        self.detail_name.pack(fill="x")
        self.detail_meta = self.label(self.detail, "", 9, fg=MUTED, wrap=True)
        self.detail_meta.pack(fill="x", pady=(self.px(2), 0))
        self.detail_body = self.frame(self.detail)
        balance = self.card(self.detail_body, "#eff6f0", "#e1eae3", 10)
        balance.pack(fill="x", pady=(self.px(10), self.px(8)))
        self.label(balance, "剩余额度", 9, fg=MUTED).pack(anchor="w")
        self.amount = self.label(balance, "未知", 18, True, fg=ACCENT)
        self.amount.pack(anchor="w")
        self.amount_bar = ttk.Progressbar(balance, maximum=100, mode="determinate")
        self.source = self.label(balance, "", 9, fg=MUTED, wrap=True)
        self.source.pack(fill="x", pady=(self.px(4), 0))
        self.usage_button = self.btn(balance, "", self._open_usage_page)
        self.usage_hint = self.label(balance, "", 9, fg=MUTED, wrap=True)
        self.timing = self.label(self.detail_body, "", 9, fg=MUTED, wrap=True)
        self.timing.pack(fill="x")
        self.notes = self.label(self.detail_body, "", 9, fg=MUTED, wrap=True)
        self.notes.pack(fill="x")
        self.desc = self.label(self.detail_body, "", 9, fg=INK, wrap=True)
        self.desc.pack(fill="x", pady=(self.px(7), 0))
        self.label(self.detail_body, "人工录入剩余百分比", 10, True).pack(anchor="w", pady=(self.px(11), self.px(4)))
        self.manual_var = tk.StringVar(self.root)
        manual = self.frame(self.detail_body)
        manual.pack(fill="x")
        self.manual_entry = ttk.Entry(manual, textvariable=self.manual_var, width=8)
        self.manual_entry.pack(side="left")
        self.label(manual, "%", 9, fg=MUTED).pack(side="left", padx=self.px(4))
        self.validity_var = tk.StringVar(self.root, "有效 5 小时")
        self.validity_combo = self.combo(manual, self.validity_var, tuple(
            "有效 %d 小时" % h for h in VALIDITY_HOURS), 15)
        self.validity_combo.pack(side="left", padx=self.px(4))
        actions = self.frame(self.detail_body)
        actions.pack(fill="x", pady=(self.px(6), 0))
        self.save_quota = self.btn(actions, "保存额度", lambda: self._change_quota(False))
        self.save_quota.pack(side="left")
        self.clear_quota = self.btn(actions, "清除人工值", lambda: self._change_quota(True))
        self.clear_quota.pack(side="left", padx=self.px(5))
        self.manual_message = self.label(self.detail_body, "", 9, fg=MUTED, wrap=True)
        self.manual_message.pack(fill="x", pady=(self.px(4), 0))
        self.strength_btn = self.btn(self.detail_body, "调整擅长领域", self._toggle_strength)
        self.strength_btn.pack(anchor="w", pady=(self.px(8), 0))
        self.strength_form = self.frame(self.detail_body)
        self.strength_vars = {}
        for i, key in enumerate(domain.KEYS):
            var = tk.BooleanVar(self.root)
            self.strength_vars[key] = var
            self._caption(ttk.Checkbutton(self.strength_form, variable=var), key).grid(
                row=i // 3, column=i % 3, sticky="w", padx=(0, self.px(4)))
        sf = self.frame(self.strength_form)
        sf.grid(row=(len(self.strength_vars) + 2) // 3, column=0,
                columnspan=3, sticky="w", pady=(self.px(3), 0))
        self.btn(sf, "保存领域", lambda: self._change_strength(False)).pack(side="left")
        self.btn(sf, "恢复默认", lambda: self._change_strength(True)).pack(side="left", padx=self.px(5))
        self.use_button = self.btn(self.detail_body, "使用此入口处理任务", self._use_entry)
        self.use_button.pack(anchor="w", pady=(self.px(10), 0))

    def _build_history(self):
        self.history_view.grid_columnconfigure(0, weight=1)
        self.history_view.grid_rowconfigure(0, weight=1)
        self.empty_history = self.label(self.history_view, "本次还没有派发记录。", 10, fg=MUTED)
        self.empty_history.grid(row=0, column=0, sticky="nw", pady=self.px(5))
        self.hist_grid = self.frame(self.history_view)
        self.hist_list_card = self.card(self.hist_grid, pad=4)
        self.hist_tree = self._tree(self.hist_list_card, ("title", "time", "state"),
                                    ("入口", "时间", "状态"), (120, 72, 140), 4)
        self.hist_tree.bind("<<TreeviewSelect>>", lambda _e: self._show_record())
        self.hist_detail_card = self.card(self.hist_grid, pad=12)
        self.hist_detail_card.grid_columnconfigure(0, weight=1)
        self.hist_detail_card.grid_rowconfigure(2, weight=1)
        self.hist_title = self.label(self.hist_detail_card, "", 14, True, wrap=True)
        self.hist_title.grid(row=0, column=0, sticky="ew")
        self.hist_meta = self.label(self.hist_detail_card, "", 9, fg=MUTED, wrap=True)
        self.hist_meta.grid(row=1, column=0, sticky="ew", pady=(self.px(2), self.px(6)))
        hist_frame, self.hist_text = self.text_box(self.hist_detail_card, 4, True)
        hist_frame.grid(row=2, column=0, sticky="nsew")
        buttons = self.frame(self.hist_detail_card)
        buttons.grid(row=3, column=0, sticky="ew", pady=(self.px(7), 0))
        self.btn(buttons, "重新编辑任务", self._reuse).pack(side="left")
        self.copy_history = self.btn(buttons, "复制结果", lambda: self._copy(
            self._result_text(self._selected_record()) if self._selected_record() else "", "已复制记录中的结果。"))
        self.copy_history.pack(side="left", padx=self.px(5))
        self.resume_history = self.btn(self.hist_detail_card, "继续原 Antigravity 会话",
                                       lambda: self._resume(self._selected_record()))

    def _queue_layout(self, event):
        if event.widget is not self.root or self.closing:
            return
        size = event.width, event.height
        if size == self.layout_size:
            return
        self.layout_size = size
        if self.layout_after is not None:
            self.root.after_cancel(self.layout_after)
        self.layout_after = self.root.after_idle(self._layout)

    def _layout(self):
        self.layout_after = None
        width = self.root.winfo_width() / self.scale
        rail = width < 985
        stacked = width - (72 if rail else 170) < 700
        self.side.configure(width=self.px(70 if rail else 170))
        self.main.configure(padx=self.px(13 if rail else 21))
        self.brand.grid_configure(padx=self.px(17 if rail else 16))
        if rail:
            self.brand_name.pack_forget()
            self.side_footer.grid_remove()
        else:
            self.brand_name.pack(side="left", padx=(self.px(7), 0))
            self.side_footer.grid()
        for name, short, full in (("route", "路由", "路由工作台"), ("quotas", "额度", "额度与入口"), ("history", "记录", "本次记录")):
            self.nav[name].configure(text=self.t(short if rail else full),
                                     anchor="center" if rail else "w", padx=self.px(3 if rail else 11))
        self._panels(self.compose, self.task_card, self.result_card, stacked, 6, 5, False)
        self._panels(self.quotas_grid, self.entries_card, self.detail_shell, stacked, 10, 11, True)
        self._panels(self.hist_grid, self.hist_list_card, self.hist_detail_card, stacked, 8, 12, True)
        self.entries.configure(height=3 if stacked else 7)
        self.hist_tree.configure(height=3 if stacked else 5)
        self.small = stacked

    def _panels(self, host, left, right, stacked, l_weight, r_weight, stretch):
        host.grid_columnconfigure(0, weight=l_weight, uniform="content")
        host.grid_columnconfigure(1, weight=0 if stacked else r_weight, uniform="" if stacked else "content")
        host.grid_rowconfigure(0, weight=1 if stretch else 0)
        host.grid_rowconfigure(1, weight=2 if stacked and stretch else 0)
        left.grid(row=0, column=0, sticky="nsew", padx=(
            0, 0 if stacked else self.px(5)), pady=(0, self.px(4) if stacked else 0))
        right.grid(row=1 if stacked else 0, column=0 if stacked else 1, sticky="nsew",
                   padx=(0 if stacked else self.px(5), 0), pady=(self.px(4) if stacked else 0, 0))

    def _wheel(self, event):
        if isinstance(event.widget, (ttk.Treeview, ttk.Combobox)):
            return
        if isinstance(event.widget, tk.Text) and event.widget.yview() != (0.0, 1.0):
            return
        for pane in (self.route_pane, self.detail_pane):
            if pane.contains(event.widget) and pane.bar.winfo_manager():
                step = max(1, abs(event.delta) // 120)
                pane.canvas.yview_scroll(-step * 2 if event.delta > 0 else step * 2, "units")
                return "break"

    def _reveal_focus(self, event):
        widget = event.widget
        for pane in (self.route_pane, self.detail_pane):
            if not pane.contains(widget) or not pane.bar.winfo_manager():
                continue
            top = widget.winfo_rooty() - pane.inner.winfo_rooty()
            bottom = top + widget.winfo_height()
            visible_top = pane.canvas.canvasy(0)
            height = pane.canvas.winfo_height()
            if top < visible_top:
                next_top = top - self.px(4)
            elif bottom > visible_top + height:
                next_top = top if widget.winfo_height() > height else bottom - height + self.px(4)
            else:
                return
            pane.canvas.yview_moveto(max(0, next_top) / max(1, pane.inner.winfo_height()))
            return

    def _message(self, text, *, refresh_error=False, **values):
        self.showing_refresh_error = refresh_error
        self._caption(self.notice, text, **values)
        if text:
            self.notice.grid()
        else:
            self.notice.grid_remove()

    def show_page(self, name):
        self.page = name
        for key, view in self.views.items():
            (view.grid if key == name else view.grid_remove)()
            self.nav[key].configure(bg=ACTIVE if key == name else RAIL,
                                    fg="white" if key == name else "#c8dbce")
        titles = {"route": ("路由工作台", "根据任务类型和可用额度，选择本次使用的 AI 入口。"),
                  "quotas": ("额度与入口", "查看各渠道的剩余额度、来源及更新时间。"),
                  "history": ("本次记录", "本窗口的派发记录在关闭时清空。")}
        self._caption(self.heading, titles[name][0])
        self._caption(self.subtitle, titles[name][1])
        self._message("")
        if name == "quotas":
            self.update_entries()
        elif name == "history":
            self._update_history()
        return "break"

    def _prompt_changed(self, _event=None):
        if not self.prompt.edit_modified():
            return
        self.prompt.edit_modified(False)
        value = self.prompt.get("1.0", "end-1c")
        if value:
            self.prompt_hint.place_forget()
        else:
            self.prompt_hint.place(x=self.px(10), y=self.px(7), relwidth=1, width=-self.px(24))
        if not value.strip():
            self.run_button.state(["disabled"])
        if self.debounce is not None:
            self.root.after_cancel(self.debounce)
        self.debounce = self.root.after(180, self._after_typing)

    def _after_typing(self):
        self.debounce = None
        self.update_route()

    def _target_changed(self, _event=None):
        i = self.target_combo.current()
        self.chosen_id = self.target_ids[i] if 0 <= i < len(self.target_ids) else ""
        self.update_route()

    def refresh(self):
        if self.refreshing or self.closing:
            return "break"
        self.refreshing = True
        self._caption(self.refresh_button, "刷新中…")
        self.refresh_button.state(["disabled"])
        self._caption(self.sync_text, "正在读取本机状态…")

        def worker():
            try:
                self.router.refresh()
                self.events.put(("refresh", None))
            except Exception as exc:
                self.events.put(("refresh", str(exc)))

        threading.Thread(target=worker, name="ModelRelay-refresh", daemon=True).start()
        return "break"

    def _auto_refresh(self):
        if not self.closing:
            if self.root.state() != "iconic":
                self.refresh()
            self.root.after(180_000, self._auto_refresh)

    def _drain(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "refresh":
                    self._refreshed(payload)
                elif kind == "result":
                    self._finish(*payload)
        except queue.Empty:
            pass
        if not self.closing:
            self.root.after(80, self._drain)
        elif self.running is None:
            self.root.destroy()
        else:
            self.root.after(60, self._drain)

    def _refreshed(self, error):
        self.refreshing = False
        if self.closing:
            return
        self._caption(self.refresh_button, "刷新")
        self.refresh_button.state(["!disabled"])
        if error is not None:
            self._caption(self.sync_text, "刷新失败")
            self._message("刷新失败。{detail}", detail=error or "请稍后重试。", refresh_error=True)
            if not self.ready:
                self._caption(self.choice_name, "暂时无法检测入口")
            return
        if self.showing_refresh_error:
            self._message("")
        self.ready = True
        self._caption(self.sync_text, "上次刷新  {stamp}", stamp=datetime.now().strftime("%H:%M:%S"))
        self._targets()
        self._refresh_reading_views()

    def _refresh_reading_views(self):
        self._counters()
        self._preview()
        self.update_route()
        self.update_entries()
        self._schedule_expiry()

    def _schedule_expiry(self):
        if self.expiry_timer is not None:
            self.root.after_cancel(self.expiry_timer)
            self.expiry_timer = None
        now = datetime.now(timezone.utc)
        deadlines = []
        for endpoint in self.router.endpoints:
            quota = self.router.get_quota(endpoint.id)
            if _known(quota):
                deadlines.extend(stamp for stamp in (quota.reset_utc, quota.expires_utc)
                                 if stamp is not None and stamp.tzinfo is not None and stamp > now)
        if deadlines:
            delay = max(40, math.ceil((min(deadlines) - now).total_seconds() * 1000) + 40)
            self.expiry_timer = self.root.after(min(delay, 2_000_000_000), self._expire_readings)

    def _expire_readings(self):
        self.expiry_timer = None
        if not self.closing:
            self._refresh_reading_views()

    @staticmethod
    def _order(e):
        return (not e.available, {"CLI": 0, "桌面": 1, "网页": 2}.get(e.channel, 3), e.name.casefold(), e.id)

    def _targets(self):
        available = sorted((e for e in self.router.endpoints if e.available or e.id ==
                           self.chosen_id), key=self._order)
        ids = [""] + [e.id for e in available]
        labels = [self.t("自动推荐入口")] + [self._entry_label(e) + ("" if e.available else self.t("（未检测到）"))
                               for e in available]
        if self.chosen_id and self.chosen_id not in ids:
            ids.append(self.chosen_id)
            labels.append(self.t("先前选择的入口已不可用"))
        self.target_ids = ids
        self.target_combo.configure(values=labels)
        self.target_combo.current(ids.index(self.chosen_id))

    def _counters(self):
        eps = self.router.endpoints
        values = (sum(1 for e in eps if e.available and e.channel != "网页"), sum(
            1 for e in eps if _known(self.router.get_quota(e.id))), len(self.history))
        for label, n in zip(self.counts, values):
            label.configure(text=str(n))

    def _preview(self):
        for row in self.preview_list.winfo_children():
            row.destroy()
        records = []
        for e in self.router.endpoints:
            q = self.router.get_quota(e.id)
            if _known(q):
                records.append((e, q))
        records.sort(key=lambda item: (not item[0].available, item[1].source == "手工记录", self._order(item[0])))
        if not records:
            self.label(self.preview_list, "暂未读到可核实的剩余额度。打开「额度与入口」可查看原因，也可录入官方页面显示的百分比。",
                       9, fg=MUTED, wrap=True).pack(fill="x")
        for i, (entry, q) in enumerate(records[:3]):
            if i:
                self.frame(self.preview_list, "#e2ebe5", height=1).pack(fill="x", pady=self.px(5))
            row = self.frame(self.preview_list)
            row.pack(fill="x")
            row.grid_columnconfigure(0, weight=1)
            self.label(row, self._entry_label(entry), 10, True, wrap=True).grid(
                row=0, column=0, sticky="ew", padx=(0, self.px(8)))
            self.label(row, percent_text(q.remaining_percent), 13, True,
                       ACCENT).grid(row=0, column=1, rowspan=2, sticky="e")
            stamp = self.t("更新于 {stamp}").format(stamp=_local_stamp(q.observed_utc)) if q.observed_utc else ""
            self.label(row, _join(self.t(q.source), stamp), 9, fg=MUTED, wrap=True).grid(
                row=1, column=0, sticky="ew", padx=(0, self.px(8)))

    def update_route(self):
        if not self.ready or self.closing:
            return
        prompt = self.prompt.get("1.0", "end-1c")
        category = DOMAINS[max(0, self.domain_combo.current())]
        actual = domain.detect(prompt) if category == "自动识别" else category
        choices = self.router.rank(actual, prompt)
        self.choice = next((c for c in choices if (
            c.endpoint.id == self.chosen_id if self.chosen_id else c.eligible)), None)
        c = self.choice
        self.choice_source.pack_forget()
        if not prompt.strip() and not self.chosen_id:
            self._caption(self.choice_name, "等待任务")
            self._caption(self.choice_meta, "输入任务后，将显示推荐入口和分配原因。")
            self.choice_quota.configure(text="")
            self.choice_reason.configure(text="")
        elif c is None:
            self._caption(self.choice_name, "暂无可用入口")
            self.choice_meta.configure(text=self.t(actual))
            self.choice_quota.configure(text="")
            self._caption(self.choice_reason, "可前往「额度与入口」查看渠道状态，或刷新后再试。")
        else:
            e = c.endpoint
            q = c.quota
            self.choice_name.configure(text=self.t(e.name))
            model = e.model if e.model and e.model.casefold() not in e.name.casefold() else ""
            self.choice_meta.configure(text=_join(self.t(e.vendor), self.t(e.channel), model, self.t(actual)))
            self.choice_quota.configure(
                text=self.t("剩余 {percent}").format(percent=percent_text(q.remaining_percent)) if _known(q) else self.t("剩余额度未知"))
            if _known(q):
                stamp = _local_stamp(q.observed_utc)
                self.choice_source.configure(text=_join(self.t(q.source), self.t("更新于 {stamp}").format(stamp=stamp) if stamp else ""))
                self.choice_source.pack(before=self.choice_reason, fill="x", pady=(self.px(2), 0))
            quota_reason = "剩余 " + percent_text(q.remaining_percent) if _known(q) else "额度未知"
            parts = [self.t(part) for part in c.reason.split(" · ") if part != quota_reason]
            reason = " · ".join(parts)
            if not e.can_execute:
                reason = _join(reason, self.t("打开后需手动粘贴发送。"))
            if self.chosen_id:
                reason = _join(self.t("手动指定。"), reason)
            self.choice_reason.configure(text=reason)
        self._caption(self.run_button, "复制并打开入口" if c and not c.endpoint.can_execute else "执行任务")
        self.run_button.state(
            ["!disabled" if c and c.eligible and self.running is None and prompt.strip() else "disabled"])

    def _keyboard_dispatch(self, _event):
        if self.page == "route":
            self.dispatch()
        return "break"

    def dispatch(self):
        if not self.ready or self.running is not None or self.closing:
            return
        old = self.choice.endpoint.id if self.choice else None
        if self.debounce is not None:
            self.root.after_cancel(self.debounce)
            self.debounce = None
        self.update_route()
        if self.run_button.instate(["disabled"]):
            return
        e = self.choice.endpoint
        if old != e.id:
            self._message("推荐入口已更新为 {name}，请核对后再派发。", name=e.name)
            return
        task = self.prompt.get("1.0", "end-1c")
        record = Record(e.name, e.id, e.channel, task, DOMAINS[max(0, self.domain_combo.current())],
                        datetime.now().strftime("%H:%M:%S"), "执行中" if e.can_execute else "正在打开")
        self.history.append(record)
        self.last_record = record
        self.running = record
        self.run_button.state(["disabled"])
        self._counters()
        self._message("")
        self._output(record)
        if not e.can_execute:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(task)
                record.copied = True
            except Exception as exc:
                self._finish(record, "失败", "转交失败。"+str(exc), False)
                return

            def handoff():
                try:
                    self.api.open_endpoint(e)
                except Exception as exc:
                    state, output = "失败", "任务内容已复制。打开入口失败。" + str(exc)
                else:
                    state = "等待手动发送"
                    output = "任务内容已复制。请在打开的入口粘贴并发送，然后在该入口查看回复。"
                self.events.put(("result", (record, state, output, False)))

            threading.Thread(target=handoff, name="ModelRelay-handoff", daemon=True).start()
            return
        cancel_event = threading.Event()
        self.cancel_event = cancel_event
        self.cancel_button.pack(side="right", padx=(0, self.px(6)))
        self.cancel_button.state(["!disabled"])

        def worker():
            conversation_id = ""
            try:
                result = self.api.run(e, task, cancel_event)
            except Exception as exc:
                state = "已取消" if cancel_event.is_set() else "失败"
                output = "已取消本次本地执行。" if state == "已取消" else str(exc) or type(exc).__name__
                if state == "失败" and isinstance(exc, providers.AntigravityTurnError):
                    conversation_id = exc.conversation_id
            else:
                state = "已取消" if cancel_event.is_set() else "已完成"
                output = "已取消本次本地执行。" if cancel_event.is_set() else (result or "")
            self.events.put(("result", (record, state, output, state == "失败", conversation_id)))

        threading.Thread(target=worker, name="ModelRelay-dispatch", daemon=True).start()

    def cancel(self):
        if self.cancel_event is not None:
            self.cancel_button.state(["disabled"])
            self._caption(self.out_status, "正在取消执行…")
            self.cancel_event.set()

    def _finish(self, record, state, result, penalty, conversation_id=""):
        record.state = state
        record.result = result
        record.conversation_id = conversation_id
        if penalty:
            self.router.report_failure(record.target_id)
        self.running = None
        self.cancel_event = None
        if self.closing:
            return
        self.cancel_button.pack_forget()
        self._output(record)
        self.update_route()
        if self.page == "history":
            self._update_history()

    def _result_text(self, r):
        if r.state == "已完成":
            # Provider responses are opaque, including a response matching a UI label exactly.
            if isinstance(r.result, providers.TruncatedResponse):
                return r.result.display(self.t)
            return r.result or self.t("此入口已结束执行，没有返回文本。")
        for prefix in ("任务内容已复制。打开入口失败。", "转交失败。"):
            if r.result.startswith(prefix):
                return self.t(prefix + "{detail}").format(detail=self.t(r.result[len(prefix):]))
        return self.t(r.result)

    def _output(self, r):
        if not self.out_card.winfo_manager():
            self.out_card.pack(before=self.quota_preview, fill="x", pady=(self.px(10), 0))
        if self.running is r and self.cancel_event and self.cancel_event.is_set():
            self._caption(self.out_status, "正在取消执行…")
        else:
            self.out_status.configure(text=_join(self.t(r.name), self.t(r.channel), self.t(r.state), r.when))
        output = self._result_text(r)
        self._set_text(self.output, output)
        self.output_frame.pack_forget()
        self.copy_prompt.pack_forget()
        self.resume_output.pack_forget()
        if r.conversation_id:
            self.resume_output.pack(anchor="w", pady=(self.px(6), 0))
        if output:
            self.output_frame.pack(fill="x", pady=(self.px(7), 0))
        self.copy_output.state(["!disabled" if output else "disabled"])
        if r.copied or r.state == "失败":
            self.copy_prompt.pack(anchor="w", pady=(self.px(6), 0))

    def _copy(self, value, message):
        if not value:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
        except tk.TclError as exc:
            self._message("无法写入剪贴板。{detail}", detail=str(exc))
        else:
            self._message(message)

    def update_entries(self):
        if not self.ready:
            return
        prior = self.entries.selection()
        search = self.search_var.get().strip().casefold()
        chan = CHANNELS[max(0, self.channel_combo.current())]
        eps = [
            e for e in self.router.endpoints
            if (not self.available_var.get() or e.available)
            and (chan == "全部渠道" or e.channel == chan)
            and (not search or search in " ".join((
                e.name, e.vendor, e.id, tr(e.name, "en"), tr(e.vendor, "en"),
            )).casefold())
        ]
        eps.sort(key=self._order)
        self.visible_entries = {e.id: e for e in eps}
        ids = set(self.visible_entries)
        for iid in self.entries.get_children():
            if iid not in ids:
                self.entries.delete(iid)
        for i, e in enumerate(eps):
            q = self.router.get_quota(e.id)
            vals = (self.t(e.name) + ("" if e.available else self.t("（未检测到）")), self.t(e.channel),
                    percent_text(q.remaining_percent) if _known(q) else self.t("未知"))
            if self.entries.exists(e.id):
                self.entries.item(e.id, values=vals)
                self.entries.move(e.id, "", i)
            else:
                self.entries.insert("", i, iid=e.id, values=vals)
        selected = (prior[0] if prior and prior[0] in ids else eps[0].id if eps else None)
        if selected and self.entries.selection() != (selected,):
            self.entries.selection_set(selected)
        self._show_entry()

    def _selected_entry(self):
        selected = self.entries.selection()
        return self.visible_entries.get(selected[0]) if selected and hasattr(self, "visible_entries") else None

    def _show_entry(self):
        e = self._selected_entry()
        self.usage_button.pack_forget()
        self.usage_hint.pack_forget()
        if e is None:
            self.manual_owner = None
            self._caption(self.detail_name, "没有符合条件的入口")
            self._caption(self.detail_meta, "可更改搜索词或渠道筛选。")
            self.detail_body.pack_forget()
            return
        q = self.router.get_quota(e.id)
        if self.manual_owner != e.id:
            self.manual_owner = e.id
            self.manual_var.set("")
            self.strength_form.pack_forget()
            self._caption(self.manual_message, "请填入此渠道显示的百分比，切换账号后需更新。有效官方读数优先。")
            self.detail_pane.canvas.yview_moveto(0)
        self.detail_body.pack(fill="x")
        self.detail_name.configure(text=self.t(e.name))
        self.detail_meta.configure(text=_join(
            self.t(e.vendor), self.t(e.channel), self.t("支持命令派发" if e.available and e.can_execute else "可打开" if e.available else "未检测到")))
        self.amount.configure(text=percent_text(q.remaining_percent) if _known(q) else self.t("未知"))
        self.amount_bar.pack_forget()
        if _known(q):
            self.amount_bar.configure(value=q.remaining_percent)
            self.amount_bar.pack(fill="x", before=self.source, pady=(self.px(3), 0))
        self.source.configure(text=self.t("来源") + "  " + self.t((q.source if q else "") or "暂无数据"))
        page = USAGE_PAGES.get(e.id)
        if page:
            self._caption(self.usage_button, page[0])
            self.usage_button.pack(anchor="w", pady=(self.px(7), 0))
            self._caption(self.usage_hint, page[2])
            self.usage_hint.pack(fill="x", pady=(self.px(3), 0))
        times = []
        if q is not None:
            for title, value in (("采集于", q.observed_utc), ("重置于", q.reset_utc), ("有效至", q.expires_utc)):
                if value:
                    times.append(self.t(title) + " " + _local_stamp(value))
        self.timing.configure(text="   ".join(times))
        self.notes.configure(text=self.t((q.detail if q else "") or ""))
        try:
            strengths = self.router.get_strengths(e.id)
        except KeyError:
            strengths = e.strengths
        names = ("、" if self.language == "zh" else ", ").join(self.t(key) for key in strengths)
        self.desc.configure(text=self.t(e.description or "") + ("\n" + self.t("擅长方向") + "  " + names if names else ""))
        self.clear_quota.state(["!disabled" if self.router.has_manual(e.id) else "disabled"])
        self.use_button.state(["!disabled" if e.available and (
            not _known(q) or q.remaining_percent > 0) else "disabled"])

    def _open_usage_page(self):
        entry = self._selected_entry()
        page = USAGE_PAGES.get(entry.id) if entry else None
        if page:
            try:
                os.startfile(page[1])
            except OSError as exc:
                self._message("无法打开用量页面。{detail}", detail=str(exc))

    def _change_quota(self, clear):
        e = self._selected_entry()
        if not e:
            return
        try:
            if clear:
                self.router.clear_manual(e.id)
            else:
                raw = self.manual_var.get().strip().removesuffix("%").removesuffix("％").strip()
                try:
                    value = float(raw)
                except ValueError:
                    value = float("nan")
                if not math.isfinite(value) or not 0 <= value <= 100:
                    self._caption(self.manual_message, "请输入 0 到 100 之间的剩余百分比，例如 65。")
                    self.manual_entry.focus_set()
                    return
                self.router.set_manual(e.id, value, VALIDITY_HOURS[self.validity_combo.current()])
        except (OSError, ValueError, RuntimeError) as exc:
            self._caption(self.manual_message, "保存更改失败。{detail}", detail=str(exc))
            return
        self._refresh_reading_views()
        self.manual_var.set("")
        self._caption(self.manual_message, "已清除此入口的人工值。" if clear else "已保存人工额度，有效官方读数优先。")

    def _toggle_strength(self):
        if self.strength_form.winfo_manager():
            self.strength_form.pack_forget()
            return
        e = self._selected_entry()
        if e:
            try:
                strengths = self.router.get_strengths(e.id)
            except KeyError:
                self._message("该入口已发生变化，正在刷新。")
                self.refresh()
                return
            for key, var in self.strength_vars.items():
                var.set(key in strengths)
            self.strength_form.pack(before=self.use_button, fill="x", pady=(self.px(4), 0))

    def _change_strength(self, reset):
        e = self._selected_entry()
        if not e:
            return
        keys = tuple(k for k, v in self.strength_vars.items() if v.get())
        try:
            self.router.set_strengths(e.id, None if reset else keys)
        except (OSError, ValueError, RuntimeError) as exc:
            self._message("更新擅长领域失败。{detail}", detail=str(exc))
            return
        self.strength_form.pack_forget()
        self._show_entry()
        self.update_route()
        self._message(("已恢复默认擅长领域。" if reset else "已保存擅长领域。") + "下次路由将使用这些设置。")

    def _use_entry(self):
        e = self._selected_entry()
        if e and e.available:
            self.chosen_id = e.id
            self._targets()
            self.update_route()
            self.show_page("route")
            self.prompt.focus_set()
            self.route_pane.canvas.yview_moveto(0)

    def _update_history(self):
        if not self.history:
            self.hist_grid.grid_remove()
            self.empty_history.grid()
            return
        self.empty_history.grid_remove()
        self.hist_grid.grid(row=0, column=0, sticky="nsew")
        for i, r in enumerate(self.history):
            iid = str(i)
            vals = (self.t(r.name), r.when, self.t(r.state))
            if self.hist_tree.exists(iid):
                self.hist_tree.item(iid, values=vals)
            else:
                self.hist_tree.insert("", 0, iid=iid, values=vals)
        if not self.hist_tree.selection():
            self.hist_tree.selection_set(str(len(self.history) - 1))
        self._show_record()

    def _selected_record(self):
        selected = self.hist_tree.selection()
        return self.history[int(selected[0])] if selected else None

    def _show_record(self):
        r = self._selected_record()
        self.resume_history.grid_remove()
        if r:
            self.hist_title.configure(text=self.t(r.name))
            self.hist_meta.configure(text=_join(self.t(r.channel), self.t(r.state), r.when))
            self._set_text(self.hist_text, self.t("任务内容") + "\n" + r.task + "\n\n" + self.t("执行结果") + "\n" + self._result_text(r))
            self.copy_history.state(["!disabled" if self._result_text(r) else "disabled"])
            if r.conversation_id:
                self.resume_history.grid(row=4, column=0, sticky="w", pady=(self.px(5), 0))

    def _resume(self, record):
        if not record or not record.conversation_id:
            return
        try:
            self.api.resume_antigravity(record.target_id, record.conversation_id)
        except (OSError, ValueError, RuntimeError) as exc:
            self._message("无法打开原 Antigravity 会话。{detail}", detail=str(exc))
        else:
            self._message("已在终端中打开原 Antigravity 会话。")

    def _reuse(self):
        r = self._selected_record()
        if r:
            self.prompt.delete("1.0", "end")
            self.prompt.insert("1.0", r.task)
            self.domain_combo.current(DOMAINS.index(r.domain))
            self.chosen_id = r.target_id
            self._targets()
            self.update_route()
            self.show_page("route")
            self.prompt.focus_set()
            self.route_pane.canvas.yview_moveto(0)
            self._message("已恢复任务内容，重新派发前可更改入口。")

    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.cancel_event is not None:
            self.cancel_event.set()
            self._message("正在取消本次本地执行并关闭窗口…")
            self.run_button.state(["disabled"])
        else:
            self.root.destroy()


def run_app():
    root = tk.Tk()
    Window(root)
    root.mainloop()
