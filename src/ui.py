"""Native Windows task routing, quota inspection and session history."""

import math
import os
import queue
import re
import sys
import threading
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox
from tkinter import font as tkfont
from tkinter import ttk
from weakref import WeakKeyDictionary

import dispatcher
import domain
import providers
from history import HistoryStore, Record
from i18n import tr
from models import percent_text
from router import Router


from workspace_theme import ACCENT, ACTIVE, CARD, INK, LEAF, LINE, MUTED, PAPER, RAIL, RoundedPanel, icon, install_send_style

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
    def __init__(self, root, router=None, provider_api=providers, history_store=None):
        self.root = root
        self.router = Router() if router is None else router
        self.store = history_store or HistoryStore(self.router.data_dir / "history.json")
        self.execute_mode = False
        self.ranked = []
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
        self.history = self.store.load() if self.router.setting("save_history") else []
        self.last_record = None
        self.view_record = None
        self.draft_submitted = False
        self.tip_after = self.tip_window = None
        self.recent_buttons = []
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
        if self.history:
            self._recent()
        root.bind("<Configure>", self._queue_layout, add="+")
        root.bind("<MouseWheel>", self._wheel, add="+")
        root.bind("<FocusIn>", self._reveal_focus, add="+")
        root.bind("<F5>", lambda _event: self.refresh())
        for i, page in enumerate(("route", "quotas", "history"), 1):
            root.bind("<Alt-Key-%d>" % i, lambda _event, p=page: self.show_page(p))
        root.bind("<Control-Return>", self._keyboard_dispatch)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after_idle(self.prompt.focus_set)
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
        self.family = self._font_family()
        for font in self._fonts.values():
            font.configure(family=self.family)
        self.root.title(self.t("ModelRelay · AI 模型路由"))
        text_marks = [(box, str(box.index("insert")), tuple(map(str, box.tag_ranges("sel"))))
                      for box in (self.hist_text, self.sent_prompt, self.output)]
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
        self._nav_state()
        if self.ready:
            self._targets()
            self._refresh_reading_views()
        else:
            self.target_combo.configure(values=(self.t("自动推荐入口"),))
            self.target_combo.current(0)
        self._recent()
        if self.view_record:
            self._output(self.view_record)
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
        self.families = set(tkfont.families(self.root))
        self.family = self._font_family()

    def _font_family(self):
        latin = ("Segoe UI Variable Text", "Segoe UI")
        cjk = ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "Noto Sans CJK SC")
        preferred = cjk + latin if self.language == "zh" else latin + cjk
        return next((name for name in preferred if name in self.families), "TkDefaultFont")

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
        style.map("TButton", background=[("active", ACTIVE), ("pressed", LINE)],
                  foreground=[("disabled", MUTED)], bordercolor=[("focus", ACCENT), ("active", ACCENT)])
        style.configure("Primary.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT,
                        darkcolor=ACCENT, lightcolor=ACCENT, font=self.font(10, True))
        style.map("Primary.TButton", background=[("disabled", "#b8b8ba"), ("pressed", "#141416"), ("active", "#434347")],
                  foreground=[("disabled", CARD), ("!disabled", "white")])
        style.configure("Quiet.TButton", background=CARD, foreground=MUTED, borderwidth=0,
                        padding=(self.px(7), self.px(5)), relief="flat")
        style.map("Quiet.TButton", background=[("active", ACTIVE)], foreground=[("active", INK)])
        style.configure("Treeview", fieldbackground=CARD, background=CARD, borderwidth=0,
                        rowheight=self.px(35), font=self.font(10))
        style.map("Treeview", background=[("selected", ACTIVE)], foreground=[("selected", INK)])
        style.configure("Treeview.Heading", font=self.font(9, True), foreground=MUTED, background=RAIL,
                        borderwidth=0, padding=(self.px(5), self.px(6)), relief="flat")
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=LINE,
                        borderwidth=0, lightcolor=ACCENT, darkcolor=ACCENT, thickness=self.px(5))
        style.configure("Vertical.TScrollbar", arrowsize=self.px(12), width=self.px(12))
        self.root.option_add("*TCombobox*Listbox.font", self.font(10))
        install_send_style(self.root, style, self.px)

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
                      highlightthickness=0, selectbackground="#d5e3fe", selectforeground=INK,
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
        self.side = tk.Frame(self.root, bg=RAIL, width=self.px(208))
        self.side.grid(row=0, column=0, sticky="nsew")
        self.side.grid_propagate(False)
        self.side.grid_columnconfigure(0, weight=1)
        self.side.grid_rowconfigure(4, weight=1)
        self.brand = self.frame(self.side)
        self.brand.grid(row=0, column=0, sticky="ew", padx=self.px(16), pady=(self.px(24), self.px(28)))
        self.brand_mark = self.label(self.brand, "")
        self.brand_mark.configure(image=icon(self.root, "route", self.px(24), color=INK))
        self.brand_mark.pack(side="left")
        self.brand_name = self.label(self.brand, "ModelRelay", 13, True)
        self.brand_name.pack(side="left", padx=self.px(9))
        self.nav = {}
        for row, (name, title, symbol) in enumerate((("route", "新任务", "compose"), ("quotas", "额度", "quotas"),
                                                     ("history", "最近任务", "history")), 1):
            command = self.new_task if name == "route" else lambda n=name: self.show_page(n)
            button = self._side_button(self.side, command, symbol)
            self._caption(button, title)
            button.grid(row=row, column=0, sticky="ew", padx=self.px(9),
                        pady=(self.px(22 if name == "history" else 1), self.px(2)))
            self.nav[name] = button
            self._tooltip(button, lambda t=title: self.t(t))
        self.recent_pane = ScrollPane(self.side, RAIL)
        self.recent_pane.grid(row=4, column=0, sticky="nsew", padx=self.px(9))
        self.recent_list = self.recent_pane.inner
        self.recent_list.bind("<Configure>", self._fit_recent, add="+")
        self.side_footer = self.frame(self.side)
        self.side_footer.grid(row=5, column=0, sticky="ew", padx=self.px(9), pady=self.px(12))
        self.frame(self.side_footer, LINE, height=1).pack(fill="x", padx=self.px(4), pady=(0, self.px(8)))
        self.language_button = self._side_button(self.side_footer,
            lambda: self.change_language("zh" if self.language == "en" else "en"), "globe")
        self.language_button.configure(text="简体中文" if self.language == "en" else "English")
        self.language_button.pack(fill="x")
        self._tooltip(self.language_button, lambda: self.language_button.cget("text"))
        self.main = self.frame(self.root, PAPER, padx=self.px(20), pady=self.px(13))
        self.main.grid(row=0, column=1, sticky="nsew")
        self.main.grid_columnconfigure(0, weight=1)
        self.main.grid_rowconfigure(1, weight=1)
        head = self.frame(self.main)
        head.grid(row=0, column=0, sticky="ew", pady=(0, self.px(7)))
        head.grid_columnconfigure(0, weight=1)
        self.heading = self.label(head, "", 10, True)
        self.heading.grid(row=0, column=0, sticky="w")
        self.sync_text = self.label(head, "正在读取本机状态…", 9, fg=MUTED)
        self.refresh_button = self.btn(head, "刷新", self.refresh)
        self.refresh_button.configure(style="Quiet.TButton", image=icon(self.root, "refresh", self.px(15)), compound="left")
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
        self.views = {"route":self.route_view, "quotas":self.quota_view, "history":self.history_view}
        for view in self.views.values():
            view.grid(row=0, column=0, sticky="nsew")
        self._build_route()
        self._build_quotas()
        self._build_history()

    def _side_button(self, parent, command, symbol=None):
        button = tk.Button(parent, command=command, font=self.font(10), anchor="w", fg=INK, bg=RAIL,
                           activeforeground=INK, activebackground=ACTIVE, relief="flat", bd=0, cursor="hand2",
                           highlightthickness=0, padx=self.px(8), pady=self.px(6), takefocus=True)
        if symbol:
            button.configure(image=icon(self.root, symbol, self.px(17), color=MUTED), compound="left")
        button.bind("<FocusIn>", lambda _e: button.configure(relief="solid", bd=1))
        button.bind("<FocusOut>", lambda _e: button.configure(relief="flat", bd=0))
        return button

    def _tooltip(self, widget, text):
        def hide(_event=None):
            if self.tip_after:
                self.root.after_cancel(self.tip_after)
                self.tip_after = None
            if self.tip_window:
                self.tip_window.destroy()
                self.tip_window = None

        def show():
            self.tip_after = None
            value = text()
            if not value or not widget.winfo_viewable():
                return
            tip = tk.Toplevel(self.root, takefocus=False)
            self.tip_window = tip
            tip.wm_overrideredirect(True)
            caption = tk.Label(tip, text=value, font=self.font(9), bg=INK, fg=CARD,
                               padx=self.px(7), pady=self.px(3))
            caption.pack()
            tip.update_idletasks()
            left, top, width, height, _, _ = _work_area(self.root)
            x = min(widget.winfo_rootx(), left + width - tip.winfo_reqwidth())
            y = widget.winfo_rooty() + widget.winfo_height() + self.px(3)
            if y + tip.winfo_reqheight() > top + height:
                y = widget.winfo_rooty() - tip.winfo_reqheight() - self.px(2)
            tip.geometry(f"+{max(left, x)}+{max(top, y)}")

        def schedule(_event):
            hide()
            self.tip_after = self.root.after(500, show)

        for event in ("<Enter>", "<FocusIn>"):
            widget.bind(event, schedule, add="+")
        for event in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<Unmap>"):
            widget.bind(event, hide, add="+")

    def _build_route(self):
        self.workspace = self.frame(self.route_pane.inner)
        self.workspace.pack(fill="x")
        self.route_pane.canvas.bind("<Configure>", self._space_workspace, add="+")
        self.hero = self.label(self.workspace, "有什么任务要处理？", 24, True, wrap=True)
        self.hero.configure(anchor="center", justify="center")
        self.composer = RoundedPanel(self.workspace, background=PAPER, fill=CARD, outline=LINE,
                                     radius=self.px(18), padding=self.px(13))
        inside = self.composer.body
        self.prompt_frame, self.prompt = self.text_box(inside, 3)
        self.prompt_frame.configure(highlightthickness=0)
        self.prompt.configure(font=self.font(12), padx=self.px(5), pady=self.px(4))
        self.prompt_frame.pack(fill="x")
        self.prompt_hint = self.label(self.prompt_frame, "输入任务…", 12, fg=MUTED, bg=CARD)
        self.prompt_hint.place(x=self.px(5), y=self.px(4))
        self.prompt_hint.bind("<Button-1>", lambda _e: self.prompt.focus_set())
        self.prompt.bind("<<Modified>>", self._prompt_changed)
        self.prompt.bind("<Control-Return>", self._keyboard_dispatch)
        self.prompt.bind("<FocusIn>", lambda _e: self.composer.set_outline("#9d9d96"))
        self.prompt.bind("<FocusOut>", lambda _e: self.composer.set_outline(LINE))
        toolbar = self.frame(inside)
        toolbar.pack(fill="x", pady=(self.px(6), 0))
        self.advanced_button = self.btn(toolbar, "路由选项", self._toggle_options)
        self.advanced_button.configure(style="Quiet.TButton", image=icon(self.root, "settings", self.px(15)), compound="left")
        self.advanced_button.pack(side="left")
        self.mode_button = self.btn(toolbar, "问答模式", self._toggle_mode)
        self.mode_button.configure(style="Quiet.TButton", image=icon(self.root, "chat", self.px(15)), compound="left")
        self.mode_button.pack(side="left", padx=(self.px(4), 0))
        self._tooltip(self.mode_button, self._mode_tip)
        self.run_button = self.btn(toolbar, "发送", self.dispatch, True)
        self.run_button.configure(style="Send.TButton", compound="left",
            image=(icon(self.root, "send", self.px(15), color="white"),
                   "disabled", icon(self.root, "send", self.px(15), color=MUTED)))
        self._tooltip(self.run_button, lambda: self.run_button.cget("text") + "  Ctrl+Enter")
        self.run_button.pack(side="right", padx=self.px(2))
        self.run_button.state(["disabled"])
        self.fields = self.frame(inside)
        self.fields.grid_columnconfigure(0, weight=1, uniform="options")
        self.fields.grid_columnconfigure(1, weight=2, uniform="options")
        for col, key in enumerate(("任务类型", "路由模式")):
            self.label(self.fields, key, 9, fg=MUTED).grid(row=0, column=col, sticky="w")
        self.domain_var = tk.StringVar(self.root, "自动识别")
        self.domain_combo = self.combo(self.fields, self.domain_var, DOMAINS, 8)
        self.domain_combo.grid(row=1, column=0, sticky="ew", padx=(0, self.px(4)))
        self.domain_combo.bind("<<ComboboxSelected>>", self._draft_option_changed)
        self.target_var = tk.StringVar(self.root, "自动推荐入口")
        self.target_combo = self.combo(self.fields, self.target_var, ("自动推荐入口",), 10, fixed=False)
        self.target_combo.grid(row=1, column=1, sticky="ew")
        self.target_combo.bind("<<ComboboxSelected>>", self._target_changed)
        self.label(self.fields, "执行文件夹", 9, fg=MUTED).grid(row=3, column=0, columnspan=2, sticky="w",
                                                            pady=(self.px(8), 0))
        folder_row = self.frame(self.fields)
        folder_row.grid(row=4, column=0, columnspan=2, sticky="ew")
        folder_row.grid_columnconfigure(0, weight=1)
        self.folder_label = self.label(folder_row, "", 9, wrap=True)
        self.folder_label.grid(row=0, column=0, sticky="ew", padx=(0, self.px(6)))
        self.folder_button = self.btn(folder_row, "选择文件夹…", self._choose_folder)
        self.folder_button.grid(row=0, column=1, sticky="e")
        self.option_vars = {}
        for row, (key, caption) in enumerate((("direct_only", "只推荐能直接派单的智能体"),
                                              ("auto_fallback", "失败时自动交给下一位"),
                                              ("save_history", "在本机保存任务历史")), 5):
            var = tk.BooleanVar(self.root, self.router.setting(key))
            self.option_vars[key] = var
            box = ttk.Checkbutton(self.fields, variable=var, command=lambda k=key: self._option_changed(k))
            self._caption(box, caption).grid(row=row, column=0, columnspan=2, sticky="w")
        self._show_folder()
        self.result_card = self.frame(self.workspace, padx=self.px(8))
        self.label(self.result_card, "推荐模型", 9, fg=MUTED).pack(anchor="w")
        self.choice_name = self.label(self.result_card, "", 12, True, wrap=True)
        self.choice_name.pack(fill="x")
        self._tooltip(self.choice_name, lambda: self.choice.endpoint.model if self.choice else "")
        self.choice_meta = self.label(self.result_card, "", 9, fg=MUTED, wrap=True)
        self.choice_meta.pack(fill="x")
        self.choice_reason = self.label(self.result_card, "", 10, wrap=True)
        self.choice_reason.pack(fill="x", pady=(self.px(4), 0))
        self.choice_breakdown = self.label(self.result_card, "", 9, fg=MUTED, wrap=True)
        self.choice_breakdown.pack(fill="x", pady=(self.px(3), 0))
        self.choice_alts = self.label(self.result_card, "", 9, fg=MUTED, wrap=True)
        self.choice_alts.pack(fill="x", pady=(self.px(2), 0))
        self.mode_note = self.label(self.workspace, "", 9, fg=INK, wrap=True)
        self.choice_source = self.label(self.fields, "", 9, fg=MUTED, wrap=True)
        self.choice_source.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(self.px(4), 0))
        self.out_card = self.frame(self.workspace)
        self.label(self.out_card, "你", 9, True, fg=MUTED).pack(anchor="w")
        bubble = RoundedPanel(self.out_card, background=PAPER, fill=RAIL, outline=RAIL,
                              radius=self.px(13), padding=self.px(9))
        bubble.pack(fill="x", pady=(self.px(5), self.px(19)))
        sent_frame, self.sent_prompt = self.text_box(bubble.body, 2, True)
        sent_frame.configure(highlightthickness=0)
        self.sent_prompt.configure(bg=RAIL, font=self.font(11))
        sent_frame.pack(fill="x")
        self.label(self.out_card, "所选模型", 9, fg=MUTED).pack(anchor="w")
        self.sent_model = self.label(self.out_card, "", 14, True, wrap=True)
        self.sent_model.pack(fill="x", pady=(self.px(2), 0))
        self._tooltip(self.sent_model, lambda: self.view_record.model if self.view_record else "")
        self.sent_reason = self.label(self.out_card, "", 10, fg=MUTED, wrap=True)
        self.sent_reason.pack(fill="x", pady=(self.px(3), self.px(12)))
        self.sent_source = self.label(self.out_card, "", 9, fg=MUTED, wrap=True)
        self.out_status = self.label(self.out_card, "", 9, fg=MUTED, wrap=True)
        self.out_status.pack(fill="x")
        self.attempts_label = self.label(self.out_card, "", 9, fg=MUTED, wrap=True)
        self.output_frame, self.output = self.text_box(self.out_card, 8, True)
        self.output.configure(font=self.font(11), padx=self.px(3), pady=self.px(6))
        self.output_frame.configure(highlightthickness=0)
        for box, limit in ((self.sent_prompt, 5), (self.output, 16)):
            box.bind("<Configure>", lambda _e, b=box, n=limit: self._fit_text(b, n), add="+")
        self.resume_output = self.btn(self.out_card, "继续原 Antigravity 会话", lambda: self._resume(self.view_record))
        self.record_actions = self.frame(self.out_card)
        self.copy_output = self.btn(self.record_actions, "复制结果", lambda: self._copy(
            self._result_text(self.view_record) if self.view_record else "", "已复制执行结果。"))
        self.copy_output.configure(style="Quiet.TButton", image=icon(self.root, "copy", self.px(15)), compound="left")
        self.copy_output.pack(side="left")
        self.copy_output.state(["disabled"])
        self.copy_prompt = self.btn(self.record_actions, "复制任务内容", lambda: self._copy(
            self.view_record.task if self.view_record else "", "已复制原任务。"))
        self.cancel_button = self.btn(self.record_actions, "取消执行", self.cancel)
        self.edit_record = self.btn(self.record_actions, "重新编辑任务", self._edit_viewed)
        self.edit_record.pack(side="left", padx=self.px(3))
        self._landing()

    def _space_workspace(self, _event=None):
        canvas = self.route_pane.canvas
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 3:
            return
        margin = max(self.px(5), (width - self.px(680)) // 2)
        top = self.px(16) if self.view_record else max(self.px(12), min(self.px(160), round(height * .22)))
        self.workspace.pack_configure(padx=margin, pady=(top, self.px(20)))
        self.hero.configure(font=self.font(20 if width < self.px(560) else 24, True))

    def _landing(self):
        self.out_card.pack_forget()
        self.hero.pack(fill="x", pady=(0, self.px(20)))
        self.composer.pack(fill="x")
        self._show_mode_note()
        self._space_workspace()

    def _toggle_options(self):
        if self.fields.winfo_manager():
            self.fields.pack_forget()
        else:
            self.fields.pack(fill="x", pady=(self.px(10), self.px(3)))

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
        self.available_var = tk.BooleanVar(self.root, True)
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
        balance = self.card(self.detail_body, RAIL, LINE, 10)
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
        self.empty_history = self.label(self.history_view, "还没有派发记录。", 10, fg=MUTED)
        self.empty_history.grid(row=0, column=0, sticky="nw", pady=self.px(5))
        self.hist_grid = self.frame(self.history_view)
        self.hist_list_card = self.card(self.hist_grid, pad=4)
        self.hist_tree = self._tree(self.hist_list_card, ("title", "time", "state"),
                                    ("任务内容", "时间", "状态"), (120, 72, 140), 4)
        self.hist_tree.bind("<<TreeviewSelect>>", lambda _e: self._show_record())
        self.hist_tree.bind("<Double-1>", lambda _e: self._open_selected())
        self.hist_tree.bind("<Return>", lambda _e: self._open_selected())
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
        self.btn(buttons, "返回任务", self._open_selected).pack(side="left")
        self.btn(buttons, "重新编辑任务", self._reuse).pack(side="left", padx=self.px(3))
        self.copy_history = self.btn(buttons, "复制结果", lambda: self._copy(
            self._result_text(self._selected_record()) if self._selected_record() else "", "已复制记录中的结果。"))
        self.copy_history.pack(side="left", padx=self.px(5))
        self.clear_history = self.btn(buttons, "清空历史", self._clear_history)
        self.clear_history.pack(side="right")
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
        rail = width < 780
        stacked = width - (58 if rail else 208) < 670
        self.rail = rail
        self.side.configure(width=self.px(58 if rail else 208))
        self.main.configure(padx=self.px(12 if rail else 22))
        self.brand.grid_configure(padx=self.px(16))
        if rail:
            self.brand_name.pack_forget()
            self.recent_pane.grid_remove()
        else:
            self.brand_name.pack(side="left", padx=self.px(9))
            self.recent_pane.grid()
        for name, title in (("route", "新任务"), ("quotas", "额度"), ("history", "最近任务")):
            self.nav[name].grid_configure(ipady=self.px(9) if rail else 0)
            self.nav[name].configure(text=self.t(title), compound="none" if rail else "left",
                                     anchor="center" if rail else "w")
        self.language_button.pack_configure(ipady=self.px(9) if rail else 0)
        self.language_button.configure(text="简体中文" if self.language == "en" else "English",
                                       compound="none" if rail else "left", anchor="center" if rail else "w")
        self._space_workspace()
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
        for pane in (self.route_pane, self.detail_pane, self.recent_pane):
            if pane.contains(event.widget) and pane.bar.winfo_manager():
                step = max(1, abs(event.delta) // 120)
                pane.canvas.yview_scroll(-step * 2 if event.delta > 0 else step * 2, "units")
                return "break"

    def _reveal_focus(self, event):
        widget = event.widget
        for pane in (self.route_pane, self.detail_pane, self.recent_pane):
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

    def _nav_state(self):
        for key, button in self.nav.items():
            selected = key == self.page and (key != "route" or self.view_record is None)
            button.configure(bg=ACTIVE if selected else RAIL)
        for button, record in zip(self.recent_buttons, reversed(self.history)):
            button.configure(bg=ACTIVE if self.page == "route" and self.view_record is record else RAIL)

    def _fit_recent(self, _event=None):
        width = self.recent_list.winfo_width() - self.px(23)
        if width < self.px(20):
            return
        font = self.font(10)
        for button, record in zip(self.recent_buttons, reversed(self.history)):
            sample = record.task.lstrip()[:256]
            title = " ".join(sample.split())
            if len(sample) == 256 or font.measure(title) > width:
                lo, hi = 0, len(title)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if font.measure(title[:mid] + "…") <= width:
                        lo = mid
                    else:
                        hi = mid - 1
                title = title[:lo].rstrip() + "…"
            button.configure(text=title)

    def _recent(self):
        for button in self.recent_buttons:
            button.destroy()
        self.recent_buttons.clear()
        for record in reversed(self.history[-8:]):
            button = self._side_button(self.recent_list, lambda r=record: self.open_record(r))
            button.configure(anchor="w")
            button.pack(fill="x")
            self.recent_buttons.append(button)
        self._fit_recent()
        self._nav_state()

    def new_task(self):
        # Keep an unsent draft when returning from quotas, history, or another task.
        if self.draft_submitted and self.last_record and self.prompt.get("1.0", "end-1c") == self.last_record.task:
            self.prompt.delete("1.0", "end")
            self.domain_combo.current(0)
            self.chosen_id = ""
            if self.ready:
                self._targets()
        self.draft_submitted = False
        self.view_record = None
        self._landing()
        self.show_page("route")
        self.update_route()
        self.route_pane.canvas.yview_moveto(0)
        self.prompt.focus_set()

    def open_record(self, record):
        self.view_record = record
        self.show_page("route")
        self._output(record)
        self.route_pane.canvas.yview_moveto(0)

    def _edit_viewed(self):
        if self.view_record:
            self._edit_record(self.view_record)

    def show_page(self, name):
        self.page = name
        for key, view in self.views.items():
            (view.grid if key == name else view.grid_remove)()
        self._nav_state()
        self._caption(self.heading, {"route": "新任务" if self.view_record is None else "任务内容",
                                     "quotas": "额度与入口", "history": "最近任务"}[name])
        self._message("")
        if name == "quotas":
            self.sync_text.grid(row=0, column=1, padx=self.px(6))
            self.refresh_button.grid(row=0, column=2)
            self.update_entries()
        else:
            self.sync_text.grid_remove()
            self.refresh_button.grid_remove()
            if name == "history":
                self._update_history()
        return "break"

    def _prompt_changed(self, _event=None):
        if not self.prompt.edit_modified():
            return
        self.prompt.edit_modified(False)
        value = self.prompt.get("1.0", "end-1c")
        if self.last_record and value != self.last_record.task:
            self.draft_submitted = False
        if value:
            self.prompt_hint.place_forget()
        else:
            self.prompt_hint.place(x=self.px(5), y=self.px(4))
        if not value.strip():
            self.run_button.state(["disabled"])
        if self.debounce is not None:
            self.root.after_cancel(self.debounce)
        self.debounce = self.root.after(180, self._after_typing)

    def _after_typing(self):
        self.debounce = None
        self.update_route()

    def _draft_option_changed(self, _event=None):
        self.draft_submitted = False
        self.update_route()

    def _target_changed(self, _event=None):
        i = self.target_combo.current()
        self.chosen_id = self.target_ids[i] if 0 <= i < len(self.target_ids) else ""
        self._draft_option_changed()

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
                elif kind == "attempt":
                    self._next_attempt(*payload)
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

    def _reason(self, reason, manual):
        detail = " · ".join(self.t(part) for part in reason.split(" · ") if part)
        return _join(self.t("手动指定。") if manual else "", detail)

    def _model_name(self, name, model, endpoint_id):
        if not model:
            return _join(self.t(name), self.t("入口默认模型"))
        # Catalogue entries already carry the provider's display name, including effort.
        if endpoint_id.startswith("antigravity-cli:") and name.endswith(" · Antigravity"):
            return self.t(name)
        core = re.sub(r"[-_.:](?:low|medium|high|xhigh)$", "", model.casefold())
        model_key = re.sub(r"[^a-z0-9]", "", core)
        name_parts = [re.sub(r"[^a-z0-9]", "", part.casefold()) for part in name.split("·")]
        model_in_name = re.search(r"(?<![a-z0-9])" + re.escape(model.casefold()) + r"(?![a-z0-9])", name.casefold())
        if model_in_name or (model_key and model_key in name_parts):
            return self.t(name)
        return _join(self.t(name), model)

    def update_route(self):
        if not self.ready or self.closing:
            return
        prompt = self.prompt.get("1.0", "end-1c")
        category = DOMAINS[max(0, self.domain_combo.current())]
        actual = domain.detect(prompt) if category == "自动识别" else category
        choices = self.router.rank(actual, prompt, direct_first=self.router.setting("direct_only"),
                                   execute=self.execute_mode)
        self.ranked = choices
        self.choice = next((c for c in choices if (
            c.endpoint.id == self.chosen_id if self.chosen_id else c.eligible)), None)
        c = self.choice
        if self.view_record is not None or not prompt.strip():
            self.result_card.pack_forget()
        else:
            self.result_card.pack(fill="x", pady=(self.px(13), 0))
        self.choice_breakdown.configure(text="")
        self.choice_alts.configure(text="")
        if c is None:
            self.choice_name.configure(text=self.t("暂无可用入口"))
            self.choice_meta.configure(text="")
            self.choice_source.configure(text="")
            self.choice_reason.configure(text=self.t(
                "执行模式下没有可用的智能体。可关闭执行模式，或在「额度与入口」查看状态。" if self.execute_mode
                else "可前往「额度与入口」查看渠道状态，或刷新后再试。"))
        else:
            e, q = c.endpoint, c.quota
            self.choice_name.configure(text=self._model_name(e.name, e.model, e.id))
            self.choice_meta.configure(text=_join(self.t(e.vendor), self.t(e.channel), self.t(actual)))
            self.choice_reason.configure(text=self._reason(c.reason, bool(self.chosen_id)))
            if c.breakdown:
                parts = "  ".join(f"{self.t(label)} {points:+d}" for label, points in c.breakdown)
                self.choice_breakdown.configure(text=self.t("打分 {score}").format(score=c.score) + "  ·  " + parts)
            alternates = self._backups(c.endpoint, choices)
            if alternates and not self.chosen_id:
                names = ("、" if self.language == "zh" else ", ").join(self.t(a.name) for a in alternates)
                key = "备选  {names}" if not self.router.setting("auto_fallback") else "失败时依次交给  {names}"
                self.choice_alts.configure(text=self.t(key).format(names=names))
            observed = _local_stamp(q.observed_utc) if _known(q) else ""
            self.choice_source.configure(text=_join(self.t(q.source), self.t("更新于 {stamp}").format(stamp=observed)
                                                    if observed else "") if _known(q) else "")
        self._caption(self.run_button, "复制并打开入口" if c and not c.endpoint.can_execute else "发送")
        self.run_button.state(
            ["!disabled" if c and c.eligible and self.running is None and prompt.strip() else "disabled"])

    @staticmethod
    def _backups(first, choices):
        """Next agents for a relay, one per CLI: another model on a failing CLI tends to fail the same way."""
        used, backups = {first.id.split(":", 1)[0]}, []
        for choice in choices:
            base = choice.endpoint.id.split(":", 1)[0]
            if choice.eligible and choice.endpoint.can_execute and base not in used:
                used.add(base)
                backups.append(choice.endpoint)
        return backups[:dispatcher.MAX_ATTEMPTS - 1]

    def _keyboard_dispatch(self, _event):
        if self.page == "route" and self.view_record is None:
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
        workdir = None
        if self.execute_mode and e.can_execute:
            try:
                workdir = providers.check_workdir(self.router.setting("workdir"))
            except ValueError as exc:
                self._message("无法使用执行文件夹。{detail}", detail=str(exc))
                return
        task = self.prompt.get("1.0", "end-1c")
        now = datetime.now()
        record = Record(e.name, e.id, e.channel, task, DOMAINS[max(0, self.domain_combo.current())],
                        now.strftime("%H:%M:%S"), "执行中" if e.can_execute else "正在打开",
                        date=now.strftime("%Y-%m-%d"), mode="执行" if workdir else "问答",
                        workdir=str(workdir) if workdir else "")
        record.model = e.model
        record.reason = self.choice.reason
        record.manual = bool(self.chosen_id)
        if _known(self.choice.quota):
            record.quota_source = self.choice.quota.source
            record.quota_time = _local_stamp(self.choice.quota.observed_utc)
        snapshot = {choice.endpoint.id: choice for choice in self.ranked}
        candidates = [e]
        if e.can_execute and not self.chosen_id and self.router.setting("auto_fallback"):
            candidates += self._backups(e, self.ranked)
        self.history.append(record)
        self.last_record = record
        self.draft_submitted = True
        self.running = record
        self.run_button.state(["disabled"])
        self._persist()
        self._recent()
        self.open_record(record)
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

        def call(endpoint, text, cancel):
            if workdir is not None:
                return self.api.run(endpoint, text, cancel, workdir=workdir)
            return self.api.run(endpoint, text, cancel)

        def on_attempt(endpoint, index):
            if index:
                self.events.put(("attempt", (record, endpoint, snapshot.get(endpoint.id))))

        def on_outcome(attempt):
            try:
                if attempt.state == "失败":
                    retired = providers.account_unavailable(attempt.detail)
                    self.router.report_failure(attempt.endpoint_id, 24 * 60 if retired else 5)
                self.router.record_outcome(attempt.endpoint_id, attempt.state == "已完成", attempt.seconds)
            except (OSError, ValueError):
                pass  # Learning is best effort; the task result is still shown.

        def worker():
            conversation_id = ""
            answer, attempts, error = dispatcher.relay(candidates, call, task, cancel_event, execute=workdir is not None,
                                                       on_attempt=on_attempt, on_outcome=on_outcome)
            if cancel_event.is_set():
                state, output = "已取消", "已取消本次本地执行。"
            elif attempts and attempts[-1].state == "已完成":
                state, output = "已完成", answer or ""
            else:
                state = "失败"
                output = attempts[-1].detail if attempts else (str(error) if error else "")
                if isinstance(error, providers.AntigravityTurnError):
                    conversation_id = error.conversation_id
            self.events.put(("result", (record, state, output, False, conversation_id, attempts)))

        threading.Thread(target=worker, name="ModelRelay-dispatch", daemon=True).start()

    def cancel(self):
        if self.cancel_event is not None:
            self.cancel_button.state(["disabled"])
            self._caption(self.out_status, "正在取消执行…")
            self.cancel_event.set()

    def _finish(self, record, state, result, penalty, conversation_id="", attempts=None):
        record.state = state
        record.result = result
        record.conversation_id = conversation_id
        if attempts is not None:
            record.attempts = list(attempts)
        if penalty:
            self.router.report_failure(record.target_id)
        self.running = None
        self.cancel_event = None
        self._persist()
        if self.closing:
            return
        self.cancel_button.pack_forget()
        if self.view_record is record:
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
        self.hero.pack_forget()
        self.composer.pack_forget()
        self.mode_note.pack_forget()
        self.result_card.pack_forget()
        self.out_card.pack(fill="x")
        self._space_workspace()
        self._set_text(self.sent_prompt, r.task)
        self._fit_text(self.sent_prompt, 5)
        self.sent_model.configure(text=self._model_name(r.name, r.model, r.target_id))
        self.sent_reason.configure(text=_join(self.t("选择原因"), self._reason(r.reason, r.manual)))
        self.sent_source.pack_forget()
        if r.quota_source:
            self.sent_source.configure(text=_join(self.t(r.quota_source),
                                      self.t("更新于 {stamp}").format(stamp=r.quota_time) if r.quota_time else ""))
            self.sent_source.pack(before=self.out_status, fill="x", pady=(0, self.px(5)))
        if self.running is r and self.cancel_event and self.cancel_event.is_set():
            self._caption(self.out_status, "正在取消执行…")
        else:
            mode = self.t("执行模式 · {folder}").format(folder=r.workdir) if r.mode == "执行" else ""
            self.out_status.configure(text=_join(self.t(r.channel), self.t(r.state), r.when, mode))
        summary = self._attempt_summary(r)
        self.attempts_label.configure(text=summary)
        if summary:
            self.attempts_label.pack(after=self.out_status, fill="x", pady=(self.px(3), 0))
        else:
            self.attempts_label.pack_forget()
        output = self._result_text(r)
        self._set_text(self.output, output)
        self.output_frame.pack_forget()
        self.copy_prompt.pack_forget()
        self.resume_output.pack_forget()
        self.record_actions.pack_forget()
        self.cancel_button.pack_forget()
        if r.conversation_id:
            self.resume_output.pack(anchor="w", pady=(self.px(6), 0))
        if output:
            self.output_frame.pack(fill="x", pady=(self.px(6), 0))
            self._fit_text(self.output, 16)
        self.record_actions.pack(fill="x", pady=(self.px(12), 0))
        self.copy_output.state(["!disabled" if output else "disabled"])
        if r.copied or r.state == "失败":
            self.copy_prompt.pack(side="left", padx=self.px(3))
        if self.running is r and self.cancel_event:
            self.cancel_button.pack(side="right")
            self.cancel_button.state(["disabled" if self.cancel_event.is_set() else "!disabled"])

    def _fit_text(self, box, maximum):
        if box.winfo_width() < 3:
            return
        # Count only the first visible rows, including wrapped lines of a long response.
        limit = box.index(f"1.0 + {maximum} display lines")
        if box.compare(limit, "<", "end-1c"):
            rows = maximum
        else:
            count = box.count("1.0", "end-1c", "displaylines")
            rows = min(maximum, 1 + (count[0] if count else 0))
        if int(box.cget("height")) != rows:
            box.configure(height=rows)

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
            self.draft_submitted = False
            self.view_record = None
            self._landing()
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
        today = datetime.now().strftime("%Y-%m-%d")
        for i, r in enumerate(self.history):
            iid = str(i)
            when = r.when if not r.date or r.date == today else r.date[5:] + " " + r.when[:5]
            vals = (" ".join(r.task.split())[:72], when, self.t(r.state))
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
            self.hist_meta.configure(text=_join(self._model_name(r.name, r.model, r.target_id), self.t(r.state), r.when,
                                                self._reason(r.reason, r.manual),
                                                self.t("执行模式 · {folder}").format(folder=r.workdir) if r.mode == "执行" else "",
                                                self._attempt_summary(r)))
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

    def _open_selected(self):
        record = self._selected_record()
        if record:
            self.open_record(record)
        return "break"

    def _reuse(self):
        record = self._selected_record()
        if record:
            self._edit_record(record)

    def _edit_record(self, record):
        self.draft_submitted = False
        self.view_record = None
        self._landing()
        self.prompt.delete("1.0", "end")
        self.prompt.insert("1.0", record.task)
        self.domain_combo.current(DOMAINS.index(record.domain))
        self.chosen_id = record.target_id
        self._targets()
        self.update_route()
        self.show_page("route")
        self.prompt.focus_set()
        self.route_pane.canvas.yview_moveto(0)
        self._message("已恢复任务内容，重新派发前可更改入口。")

    def _attempt_summary(self, r):
        if self.running is r and r.attempts:
            return self.t("上一位未完成，已自动交给 {name}").format(name=self.t(r.name))
        if len(r.attempts) < 2 and not (r.attempts and r.attempts[0].state == "失败" and not r.manual
                                         and self.router.setting("auto_fallback") and r.state == "失败"):
            return ""
        steps = []
        for attempt in r.attempts:
            seconds = self.t("{n} 秒").format(n=round(attempt.seconds)) if attempt.seconds >= 1 else ""
            steps.append(_join(self.t(attempt.name), self.t(attempt.state), seconds))
        if r.state == "失败" and len(r.attempts) == 1:
            steps.append(self.t("没有其他可接手的智能体"))
        return self.t("接力记录") + "  " + "  →  ".join(steps)

    def _next_attempt(self, record, endpoint, choice):
        # The relay moved on: show the agent now working and keep the failed one in the record.
        if record.attempts is None:
            record.attempts = []
        record.attempts.append(dispatcher.Attempt(record.target_id, record.name, record.model, "失败"))
        record.name, record.target_id, record.channel, record.model = (
            endpoint.name, endpoint.id, endpoint.channel, endpoint.model)
        record.manual = False
        if choice is not None:
            record.reason = choice.reason
            record.quota_source = choice.quota.source if _known(choice.quota) else ""
            record.quota_time = _local_stamp(choice.quota.observed_utc) if _known(choice.quota) else ""
        if self.view_record is record and not self.closing:
            self._output(record)
        self._recent()

    def _persist(self):
        if not self.router.setting("save_history"):
            return
        try:
            self.store.save(self.history)
        except (OSError, ValueError) as exc:
            self._message("无法保存任务历史。{detail}", detail=str(exc))

    def _clear_history(self):
        if not self.history or not messagebox.askyesno(
                self.t("清空历史"), self.t("要删除本机保存的全部任务记录吗？此操作无法撤销。"), parent=self.root):
            return
        keep = [self.running] if self.running is not None else []
        self.history = keep
        if self.view_record not in keep:
            self.view_record = None
        try:
            self.store.clear()
            if keep:
                self._persist()
        except OSError as exc:
            self._message("无法清空任务历史。{detail}", detail=str(exc))
            return
        for iid in self.hist_tree.get_children():
            self.hist_tree.delete(iid)
        self._recent()
        self._update_history()
        self._message("已清空任务历史。")

    def _option_changed(self, key):
        value = bool(self.option_vars[key].get())
        try:
            self.router.set_setting(key, value)
        except (OSError, ValueError) as exc:
            self.option_vars[key].set(not value)
            self._message("保存更改失败。{detail}", detail=str(exc))
            return
        if key == "save_history":
            try:
                if value:
                    self.store.save(self.history)
                else:
                    self.store.clear()
            except OSError as exc:
                self._message("无法保存任务历史。{detail}", detail=str(exc))
        self.update_route()

    def _show_folder(self):
        folder = self.router.setting("workdir")
        if folder:
            self.folder_label.configure(text=folder)
        else:
            self._caption(self.folder_label, "尚未选择。开启执行模式时需要选择一个项目文件夹。")

    def _choose_folder(self):
        current = self.router.setting("workdir")
        path = filedialog.askdirectory(parent=self.root, mustexist=True, title=self.t("选择执行文件夹"),
                                       initialdir=current if current and os.path.isdir(current) else str(Path.home()))
        if not path:
            return ""
        try:
            folder = str(providers.check_workdir(path))
            self.router.set_setting("workdir", folder)
        except (OSError, ValueError) as exc:
            self._message("无法使用执行文件夹。{detail}", detail=str(exc))
            return ""
        self._message("")
        self._show_folder()
        self._show_mode_note()
        self.update_route()
        return folder

    def _toggle_mode(self):
        if self.execute_mode:
            self.execute_mode = False
        else:
            try:
                providers.check_workdir(self.router.setting("workdir"))
            except ValueError:
                if not self._choose_folder():
                    return
            self.execute_mode = True
        self._show_mode_note()
        self.draft_submitted = False
        self.update_route()

    def _mode_tip(self):
        if self.execute_mode:
            return self.t("智能体可以修改此文件夹中的文件并运行命令：{folder}").format(
                folder=self.router.setting("workdir"))
        return self.t("只读问答：智能体在空的临时文件夹中回答，不改动你的文件。")

    def _show_mode_note(self):
        self._caption(self.mode_button, "执行模式" if self.execute_mode else "问答模式")
        self.mode_button.configure(image=icon(self.root, "panel" if self.execute_mode else "chat", self.px(15),
                                              color=INK if self.execute_mode else MUTED))
        if self.execute_mode and self.view_record is None:
            self._caption(self.mode_note, "执行模式：智能体可以修改「{folder}」中的文件并运行命令。",
                          folder=self.router.setting("workdir"))
            self.mode_note.pack(after=self.composer, fill="x", pady=(self.px(8), 0))
        else:
            self.mode_note.pack_forget()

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
