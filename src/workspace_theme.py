"""Palette, scalable Feather icons and the desktop task composer surface."""
from functools import lru_cache
from pathlib import Path
import struct
import tkinter as tk
import zlib


PAPER = "#ffffff"
CARD = "#ffffff"
INK = "#242422"
MUTED = "#64645e"
LINE = "#deded9"
ACCENT = "#242422"
LEAF = "#f6f6f3"
RAIL = "#f8f8f6"
ACTIVE = "#e9e9e5"

# Feather 4.29.2, distributed under the MIT license (assets/Feather-LICENSE.txt).
# Each column is an icon. Rows contain antialiased masks for common Windows DPIs.
_ICON_NAMES = ("compose", "quotas", "history", "panel", "globe", "refresh",
               "settings", "send", "stop", "copy", "chevron", "chat", "route")
_ICON_SIZES = (14, 16, 18, 20, 24, 28, 32, 36, 40, 48)


@lru_cache(maxsize=1)
def _atlas_bytes():
    return __loader__.get_data(str(Path(__file__).with_name("feather-icons.png")))


def icon(master, name, size=18, *, color=None):
    """Return a transparent native image cached for the widget's Tcl interpreter."""
    root = master._root()
    if not hasattr(root, "_relay_images"):
        root._relay_images = {}
    cache = root._relay_images
    color = color or INK
    size = min(_ICON_SIZES, key=lambda n: abs(n - size))
    key = (name, size, color)
    if key not in cache:
        if color not in cache:
            source = _atlas_bytes()
            # The indexed PNG stores antialiasing in its transparency table. Recolor
            # the palette once for all icon masks without shipping an imaging library.
            rgb = bytes(value // 257 for value in master.winfo_rgb(color))
            offset = source.index(b"PLTE")
            palette = b"PLTE" + rgb * 256
            colored = source[:offset] + palette + struct.pack(">I", zlib.crc32(palette)) + source[offset + 776:]
            cache[color] = tk.PhotoImage(master=root, data=colored, format="png")
        x = _ICON_NAMES.index(name) * max(_ICON_SIZES)
        y = sum(_ICON_SIZES[:_ICON_SIZES.index(size)])
        tile = tk.PhotoImage(master=root, width=size, height=size)
        root.tk.call(str(tile), "copy", str(cache[color]), "-from", x, y, x + size, y + size)
        cache[key] = tile
    return cache[key]


class RoundedPanel(tk.Frame):
    """A rounded container with a regular Tk frame for native editable controls."""

    def __init__(self, parent, *, background, fill, outline, radius=16, padding=12, **kwargs):
        super().__init__(parent, background=background, bd=0, **kwargs)
        self.fill = fill
        self.outline = outline
        self.radius = radius
        self._back = tk.Canvas(self, bd=0, highlightthickness=0, bg=background, takefocus=False)
        self._back.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.body = tk.Frame(self, bg=fill, bd=0)
        self.body.pack(fill="both", expand=True, padx=padding, pady=padding)
        self._back.bind("<Configure>", self._paint)

    def set_outline(self, color):
        self.outline = color
        self._back.itemconfigure("edge", outline=color)

    def _paint(self, event):
        x, y = event.width - 1, event.height - 1
        if min(x, y) < 3:
            return
        r = min(self.radius, x / 2, y / 2)
        corners = (r, 1, x - r, 1, x, 1, x, r, x, y - r, x, y, x - r, y,
                   r, y, 1, y, 1, y - r, 1, r, 1, 1)
        self._back.delete("edge")
        self._back.create_polygon(corners, smooth=True, splinesteps=24, fill=self.fill,
                                  outline=self.outline, width=1, tags="edge")


def install_send_style(root, style, px):
    """A scalable ttk button surface that retains native focus, invocation and state."""
    element = "RelaySend.border"
    if element not in style.element_names():
        radius = max(4, px(13))
        side = radius * 2 + 3

        def surface(fill, ring):
            fill_rgb = tuple(value // 257 for value in root.winfo_rgb(fill))
            ring_rgb = tuple(value // 257 for value in root.winfo_rgb(ring))
            rows = bytearray()
            for y in range(side):
                rows.append(0)  # PNG scanline filter
                for x in range(side):
                    dx = max(radius - x, x - (side - 1 - radius), 0)
                    dy = max(radius - y, y - (side - 1 - radius), 0)
                    distance = (dx * dx + dy * dy) ** .5
                    alpha = max(0, min(255, round(255 * (radius + .5 - distance))))
                    rows.extend(ring_rgb if distance > radius - .9 else fill_rgb)
                    rows.append(alpha)

            def chunk(kind, data):
                return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

            header = struct.pack(">IIBBBBB", side, side, 8, 6, 0, 0, 0)
            png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                   + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
            return tk.PhotoImage(master=root, data=png, format="png")

        images = [surface(color, edge) for color, edge in (
            (INK, INK), ("#e9e9e6", "#e9e9e6"), ("#131312", "#131312"),
            ("#383836", "#383836"), (INK, "#7c7c76"))]
        root._relay_send_surfaces = images
        style.element_create(element, "image", images[0], ("disabled", images[1]),
                             ("pressed", images[2]), ("focus", images[4]), ("active", images[3]),
                             border=radius, padding=0, sticky="nsew")
    style.layout("Send.TButton", [(element, {"sticky": "nsew", "children": [
        ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})
    ]})])
    style.configure("Send.TButton", anchor="center", padding=(px(13), px(7)), foreground="white")
    style.map("Send.TButton", foreground=[("disabled", MUTED), ("!disabled", "white")])
