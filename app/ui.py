"""Окно программы: пять вкладок, живой прогресс, перетаскивание файлов.

Правила интерфейса (решение автора, 2026-11-18):
1. На вкладке нет полей чужой вкладки.
2. Дорогой путь (подбор бюджета) включается только там, где есть бюджет,
   и до запуска показывает прогноз.
3. Вкладка открывается с 2–4 полями, остальное — в свёрнутом блоке «Настройки».
"""

from __future__ import annotations

import math
import os
import queue
import shutil
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

from PIL import Image, ImageOps, ImageTk

from . import executor, ops
from . import presets as P
from .ffmpeg import (
    FFmpegNotFound,
    Probe,
    find_tools,
    human_size,
    human_time,
    probe,
)
from .settings import Settings

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:                     # библиотеки нет — окно всё равно работает
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False


COLORS = {
    "bg": "#0b0f14",
    "panel": "#121922",
    "panel2": "#0f151d",
    "fg": "#c9d6e2",
    "dim": "#7b8a9a",
    "cyan": "#22d3ee",
    "magenta": "#f472b6",
    "green": "#4ade80",
    "yellow": "#fbbf24",
    "red": "#f87171",
    "line": "#1f2a36",
}

FONT = ("Segoe UI", 9)
FONT_BOLD = ("Segoe UI Semibold", 9)
FONT_TITLE = ("Segoe UI Semibold", 11)
FONT_MONO = ("Consolas", 9)
FONT_FORECAST = ("Segoe UI", 14)      # прогноз под кнопками: ×1.5 к FONT

PREVIEW_W, PREVIEW_H = 430, 300
FILMSTRIP_COUNT = 5


# ----------------------------------------------------------------------
# Мелкие виджеты
# ----------------------------------------------------------------------

class Collapsible(tk.Frame):
    """Свёрнутый блок «Настройки»: вкладка открывается с 2–4 полями."""

    def __init__(self, parent, title="Настройки", opened=False):
        super().__init__(parent, bg=COLORS["bg"])
        self._opened = opened
        self.header = tk.Label(
            self, text=self._caption(), bg=COLORS["bg"], fg=COLORS["cyan"],
            font=FONT_BOLD, cursor="hand2", anchor="w",
        )
        self.header.pack(fill="x", pady=(6, 0))
        self.header.bind("<Button-1>", lambda _e: self.toggle())
        self.body = tk.Frame(self, bg=COLORS["panel"], padx=10, pady=8,
                             highlightthickness=1, highlightbackground=COLORS["line"])
        if opened:
            self.body.pack(fill="x", pady=(4, 0))

    def _caption(self) -> str:
        return ("▾ " if self._opened else "▸ ") + "Настройки"

    def toggle(self) -> None:
        self._opened = not self._opened
        if self._opened:
            self.body.pack(fill="x", pady=(4, 0))
        else:
            self.body.pack_forget()
        self.header.configure(text=self._caption())


def label(parent, text="", color=None, font=None, bg=None):
    """Подпись без упаковки: вызывающая сторона сама решает, куда её ставить."""
    return tk.Label(parent, text=text, bg=bg or parent["bg"],
                    fg=color or COLORS["fg"], font=font or FONT, anchor="w")


def entry(parent, textvariable, width=12):
    return tk.Entry(
        parent, textvariable=textvariable, width=width, bg=COLORS["panel2"],
        fg=COLORS["fg"], insertbackground=COLORS["cyan"], relief="flat",
        highlightthickness=1, highlightbackground=COLORS["line"],
        highlightcolor=COLORS["cyan"], font=FONT,
    )


def combo(parent, variable, values, width=18, readonly=True):
    box = ttk.Combobox(
        parent, textvariable=variable, values=values, width=width,
        state="readonly" if readonly else "normal", font=FONT,
    )
    return box


class ShineButton(tk.Canvas):
    """Плоская кнопка на Canvas с периодическим голубым бликом после успеха.

    Блик рисуется внутри самой кнопки, в её координатах: при переносе окна
    он едет вместе с кнопкой и не может открепиться от окна. Анимация
    запускается через ``start_glint()`` и останавливается ``stop_glint()``.
    """

    PAD_X = 14
    PAD_Y = 6
    GLINT_PERIOD_MS = 2000
    GLINT_SWEEP_MS = 800
    GLINT_FRAME_MS = 33
    GLINT_PEAK = 0.30
    GLINT_RGB = (110, 220, 255)
    GLINT_LAYERS = 20
    GLINT_SLANT = 0.45

    def __init__(self, parent, text="", command=None, state="normal",
                 font=None, **kwargs):
        self._text = text
        self._command = command
        self._state = state
        self._font = tkfont.Font(font=font or FONT)
        self._hover = False
        self._pressed = False
        self._glint_active = False
        self._glint_job = None
        self._glint_p = 0.0
        self._glint_start = 0.0
        width = self._font.measure(text) + self.PAD_X * 2 + 4
        height = self._font.metrics("linespace") + self.PAD_Y * 2 + 4
        super().__init__(parent, width=width, height=height, bg=COLORS["panel"],
                         bd=0, highlightthickness=0, **kwargs)
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._sync_cursor()
        self._draw()

    def configure(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
            cnf = None
        if cnf == "state":
            return self._state
        if "state" in kw:
            self._state = kw.pop("state")
            if self._state != "normal":
                self._hover = False
                self._pressed = False
                self.stop_glint()
            self._sync_cursor()
            self._draw()
        if "command" in kw:
            self._command = kw.pop("command")
        if cnf is None and not kw:
            return None
        return super().configure(cnf, **kw)

    config = configure

    def _sync_cursor(self) -> None:
        super().configure(cursor="hand2" if self._state == "normal" else "")

    def _on_enter(self, _event) -> None:
        if self._state == "normal":
            self._hover = True
            self._draw()

    def _on_leave(self, _event) -> None:
        self._hover = False
        self._pressed = False
        self._draw()

    def _on_press(self, _event) -> None:
        if self._state == "normal":
            self._pressed = True
            self._draw()

    def _on_release(self, event) -> None:
        if self._state != "normal":
            return
        was_pressed = self._pressed
        self._pressed = False
        inside = (0 <= event.x <= self.winfo_width()
                  and 0 <= event.y <= self.winfo_height())
        self._hover = inside
        self._draw()
        if was_pressed and inside and callable(self._command):
            self._command()

    def _draw(self) -> None:
        try:
            width = max(1, self.winfo_width())
            height = max(1, self.winfo_height())
            if width <= 1 or height <= 1:
                width = int(self.cget("width"))
                height = int(self.cget("height"))
            self.delete("all")
        except tk.TclError:
            return

        base = COLORS["panel"]
        if self._state == "normal" and (self._hover or self._pressed):
            base = COLORS["line"]
        self.create_rectangle(0, 0, width, height, fill=base, outline="")

        if self._glint_active and 0.0 < self._glint_p < 1.0:
            envelope = math.sin(math.pi * self._glint_p) ** 2
            if envelope > 0.001:
                self._draw_glint(width, height, base, envelope)

        foreground = COLORS["cyan"] if self._state == "normal" else COLORS["dim"]
        self.create_text(width / 2, height / 2, text=self._text,
                         fill=foreground, font=self._font)

    def _draw_glint(self, width: int, height: int, base: str,
                    envelope: float) -> None:
        peak = self.GLINT_PEAK * envelope
        band = max(14.0, width * 0.15)
        center = -band + (width + 2.0 * band) * self._glint_p
        shift = self.GLINT_SLANT * height / 2.0
        base_rgb = self._hex_rgb(base)
        glint_rgb = self.GLINT_RGB
        layers = self.GLINT_LAYERS
        for layer in range(layers, 0, -1):
            half = band * layer / layers
            alpha = peak * (layers + 1 - layer) / layers
            fill = self._blend(base_rgb, glint_rgb, alpha)
            x_top = center + shift
            x_bottom = center - shift
            self.create_polygon(
                x_top - half, 0, x_top + half, 0,
                x_bottom + half, height, x_bottom - half, height,
                fill=fill, outline="",
            )

    @staticmethod
    def _hex_rgb(value: str) -> tuple[int, int, int]:
        value = value.lstrip("#")
        return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))

    @staticmethod
    def _blend(base: tuple[int, int, int], glint: tuple[int, int, int],
               alpha: float) -> str:
        parts = []
        for b, g in zip(base, glint):
            mixed = max(0, min(255, round(b + (g - b) * alpha)))
            parts.append(f"{mixed:02x}")
        return "#" + "".join(parts)

    def start_glint(self) -> None:
        self.stop_glint()
        if self._state != "normal":
            return
        self._glint_active = True
        self._glint_p = 0.0
        self._glint_start = time.monotonic()
        self._glint_tick()

    def stop_glint(self) -> None:
        if self._glint_job is not None:
            try:
                self.after_cancel(self._glint_job)
            except tk.TclError:
                pass
            self._glint_job = None
        if self._glint_active or self._glint_p:
            self._glint_active = False
            self._glint_p = 0.0
            self._draw()

    def _glint_tick(self) -> None:
        self._glint_job = None
        if not self._glint_active:
            return
        elapsed = (time.monotonic() - self._glint_start) * 1000.0
        if elapsed < self.GLINT_SWEEP_MS:
            self._glint_p = max(0.0, elapsed / self.GLINT_SWEEP_MS)
            self._draw()
            self._glint_job = self.after(self.GLINT_FRAME_MS, self._glint_tick)
            return
        self._glint_p = 0.0
        self._draw()
        pause = max(50, self.GLINT_PERIOD_MS - self.GLINT_SWEEP_MS)
        self._glint_job = self.after(pause, self._glint_restart)

    def _glint_restart(self) -> None:
        self._glint_job = None
        if not self._glint_active:
            return
        self._glint_start = time.monotonic()
        self._glint_tick()

    def destroy(self) -> None:
        self.stop_glint()
        super().destroy()


class ProgressMeter(tk.Frame):
    """Полоса прогресса: обычная или две половины с зазором для двух проходов.

    Половины — это две настоящие полосы рядом, а не линия, нарисованная поверх
    одной. Первый проход заполняет левую, второй — правую.
    """

    def __init__(self, parent, length=260):
        super().__init__(parent, bg=COLORS["bg"])
        self._length = length
        self._value = 0.0
        self._split = False
        gap = 8
        first_length = (length - gap) // 2
        second_length = length - gap - first_length
        self.single = ttk.Progressbar(
            self, style="Cyber.Horizontal.TProgressbar",
            mode="determinate", maximum=100, length=length,
        )
        self.first = ttk.Progressbar(
            self, style="Cyber.Horizontal.TProgressbar",
            mode="determinate", maximum=100, length=first_length,
        )
        self.second = ttk.Progressbar(
            self, style="Cyber.Horizontal.TProgressbar",
            mode="determinate", maximum=100, length=second_length,
        )
        self._gap = gap
        self._show()

    def _show(self) -> None:
        for bar in (self.single, self.first, self.second):
            bar.pack_forget()
        if self._split:
            self.first.pack(side="left")
            self.second.pack(side="left", padx=(self._gap, 0))
        else:
            self.single.pack(fill="both", expand=True)
        self._render()

    def set_split(self, split: bool) -> None:
        split = bool(split)
        if split != self._split:
            self._split = split
            self._show()

    def set_value(self, value: float) -> None:
        self._value = max(0.0, min(100.0, float(value)))
        self._render()

    def _render(self) -> None:
        if self._split:
            self.first.configure(value=min(100.0, self._value * 2.0))
            self.second.configure(value=max(0.0, self._value * 2.0 - 100.0))
        else:
            self.single.configure(value=self._value)


class FlatScale(tk.Canvas):
    """Плоский ползунок: тонкая дорожка и круглый бегунок в стиле окна."""

    PAD = 9
    THUMB_R = 6
    HEIGHT = 18

    def __init__(self, parent, from_=0, to=100, length=180, command=None,
                 **kwargs):
        self._min = float(from_)
        self._max = float(to)
        self._value = self._min
        self._command = command
        self._length = length
        self._dragging = False
        self._hover = False
        super().__init__(parent, width=length, height=self.HEIGHT,
                         bg=COLORS["bg"], bd=0, highlightthickness=0, **kwargs)
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._draw()

    def set(self, value) -> None:
        self._value = max(self._min, min(self._max, float(value)))
        self._draw()

    def get(self) -> float:
        return self._value

    def _set_hover(self, value: bool) -> None:
        self._hover = value
        self._draw()

    def _track_bounds(self) -> tuple[float, float]:
        width = self.winfo_width()
        if width <= 1:
            width = self._length
        return self.PAD, max(self.PAD + 1, width - self.PAD)

    def _x_for_value(self, value: float) -> float:
        left, right = self._track_bounds()
        span = self._max - self._min
        ratio = (value - self._min) / span if span else 0.0
        return left + max(0.0, min(1.0, ratio)) * (right - left)

    def _value_for_x(self, x: float) -> float:
        left, right = self._track_bounds()
        ratio = (x - left) / max(1.0, right - left)
        ratio = max(0.0, min(1.0, ratio))
        return self._min + ratio * (self._max - self._min)

    def _draw(self) -> None:
        try:
            width = max(1, self.winfo_width())
            height = max(1, self.winfo_height())
            if width <= 1:
                width, height = self._length, self.HEIGHT
            self.delete("all")
        except tk.TclError:
            return
        middle = height / 2
        left, right = self._track_bounds()
        self.create_line(left, middle, right, middle, fill=COLORS["panel2"],
                         width=6, capstyle="round")
        x = self._x_for_value(self._value)
        radius = self.THUMB_R
        color = COLORS["cyan"] if (self._hover or self._dragging) else COLORS["dim"]
        self.create_oval(x - radius, middle - radius, x + radius, middle + radius,
                         fill=color, outline="")

    def _update_from_x(self, x: float) -> None:
        value = int(round(self._value_for_x(x)))
        changed = value != int(round(self._value))
        self._value = float(value)
        self._draw()
        if changed and callable(self._command):
            self._command(str(value))

    def _on_press(self, event) -> None:
        self._dragging = True
        self._update_from_x(event.x)

    def _on_drag(self, event) -> None:
        if self._dragging:
            self._update_from_x(event.x)

    def _on_release(self, event) -> None:
        if self._dragging:
            self._update_from_x(event.x)
        self._dragging = False
        self._draw()


# ----------------------------------------------------------------------
# База вкладки
# ----------------------------------------------------------------------

class Tab(tk.Frame):
    title = ""

    def __init__(self, app, parent):
        super().__init__(parent, bg=COLORS["bg"], padx=14, pady=10)
        self.app = app
        self.info = None
        self.forecast = None
        self.run_button = None
        self.cancel_button = None
        self.open_button = None
        self._forecast_wrap = 260
        self._menu = None
        self._menu_items: list[tk.Label] = []
        self._menu_values: list[object] = []
        self._menu_pick = None
        self._menu_index = 0
        self._build()
        app.register_dnd(self)

    # ---- общий каркас ------------------------------------------------

    def _build(self) -> None:
        head = tk.Frame(self, bg=COLORS["bg"])
        head.pack(fill="x")

        self.path_var = tk.StringVar()
        self.path_entry = entry(head, self.path_var, width=64)
        self.path_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.path_entry.bind("<Return>", lambda _e: self.app.open_file(self.path_var.get()))

        tk.Button(
            head, text="Выбрать", command=self._choose, bg=COLORS["panel"],
            fg=COLORS["cyan"], activebackground=COLORS["line"],
            activeforeground=COLORS["cyan"], relief="flat", font=FONT, padx=10,
        ).pack(side="left", padx=(6, 0))

        self.info = tk.Label(self, text="Файл не выбран", bg=COLORS["bg"],
                             fg=COLORS["dim"], font=FONT, anchor="w")
        self.info.pack(fill="x", pady=(6, 8))

        body = tk.Frame(self, bg=COLORS["bg"])
        body.pack(fill="both", expand=True)
        self.left = tk.Frame(body, bg=COLORS["bg"])
        self.left.pack(side="left", fill="both", expand=True)
        self.right = tk.Frame(body, bg=COLORS["bg"])
        self.right.pack(side="right", fill="y", padx=(12, 0))

        self.build_fields(self.left)
        self.build_preview(self.right)
        self.build_settings(self.left)

        holder = self.build_forecast(self.left)
        self.forecast = tk.Label(
            holder, text="", bg=COLORS["bg"], fg=COLORS["dim"],
            font=FONT_FORECAST, anchor="w", justify="left", wraplength=260,
        )
        self.forecast.pack(fill="x", anchor="w")
        self.forecast.bind("<Configure>", self._on_forecast_resize)

        actions = tk.Frame(self, bg=COLORS["bg"])
        actions.pack(fill="x", pady=(8, 0))

        self.run_button = tk.Button(
            actions, text="Запустить", command=self._run, bg=COLORS["panel"],
            fg=COLORS["dim"], activebackground=COLORS["green"], relief="flat",
            font=FONT_BOLD, padx=18, pady=6, state="disabled",
        )
        self.run_button.pack(side="left")

        self.cancel_button = tk.Button(
            actions, text="Отмена", command=self.app.cancel, bg=COLORS["panel"],
            fg=COLORS["red"], activebackground=COLORS["line"], relief="flat",
            font=FONT, padx=14, pady=6, state="disabled",
        )
        self.cancel_button.pack(side="left", padx=(8, 0))

        self.open_button = ShineButton(
            actions, text="Открыть папку", command=self.app.open_folder,
            font=FONT, state="disabled",
        )
        self.open_button.pack(side="left", padx=(8, 0))

        # Одна полоса; при двух проходах она превращается в две половины.
        self.progress = ProgressMeter(actions, length=260)
        self.progress.pack(side="right", padx=(10, 0))

        self.status = tk.Label(actions, text="", bg=COLORS["bg"], fg=COLORS["dim"],
                               font=FONT, anchor="e")
        self.status.pack(side="right")

    def build_forecast(self, parent):
        """Где стоит строка прогноза. По умолчанию — под настройками."""
        holder = tk.Frame(parent, bg=COLORS["bg"])
        holder.pack(fill="x", pady=(10, 0))
        return holder

    def _on_forecast_resize(self, event) -> None:
        wrap = max(100, event.width - 2)
        if abs(wrap - self._forecast_wrap) >= 2:
            self._forecast_wrap = wrap
            self.forecast.configure(wraplength=wrap)

    # ---- переопределяется во вкладках --------------------------------

    def build_fields(self, parent) -> None:
        raise NotImplementedError

    def build_settings(self, parent) -> None:
        pass

    def build_plan(self) -> ops.Plan:
        raise NotImplementedError

    def build_plan_for_forecast(self) -> ops.Plan:
        """План для строки прогноза. Вкладка может сделать его облегчённым."""
        return self.build_plan()

    def can_run(self) -> tuple[bool, str]:
        if self.app.item is None:
            return (False, "Сначала выберите файл")
        return (True, "")

    # ---- общее поведение ---------------------------------------------

    def build_preview(self, parent) -> None:
        holder = tk.Frame(parent, bg=COLORS["panel"], width=PREVIEW_W, height=PREVIEW_H,
                          highlightthickness=1, highlightbackground=COLORS["line"])
        holder.pack(side="top", fill="y", expand=True)
        holder.pack_propagate(False)

        self.preview_label = tk.Label(holder, bg=COLORS["panel"], fg=COLORS["dim"],
                                      text="ПРЕДПРОСМОТР", font=FONT)
        self.preview_label.pack(fill="both", expand=True)
        self.preview_holder = holder
        self._preview_job = None
        holder.bind("<Configure>", self._on_preview_resize)

    def _on_preview_resize(self, _event) -> None:
        if self._preview_job:
            self.after_cancel(self._preview_job)
        self._preview_job = self.after(120, self.app.redraw_preview)

    # ---- плашка формата и выпадающий список --------------------------

    def format_plate(self, parent, text, color, clickable=False, command=None,
                     width=9, font=None):
        """Крупная плашка. С тиснением — если по ней можно нажать."""
        box = tk.Label(
            parent, text=text, width=width, height=2, bg=COLORS["panel"], fg=color,
            font=font or ("Segoe UI Semibold", 16),
            relief="raised" if clickable else "flat", bd=2 if clickable else 0,
            highlightthickness=1, highlightbackground=COLORS["line"],
        )
        if clickable:
            box.configure(cursor="hand2")
            if command:
                box.bind("<Button-1>", lambda _e: command())
            box.bind("<Enter>", lambda _e: box.configure(bg=COLORS["line"]))
            box.bind("<Leave>", lambda _e: box.configure(bg=COLORS["panel"]))
        return box

    def open_format_menu(self, anchor, entries, on_pick) -> None:
        """Список форматов справа от плашки: entries — [(подпись, значение)]."""
        if self._menu is not None:
            self._close_format_menu()
            return

        menu = tk.Toplevel(self)
        menu.overrideredirect(True)
        menu.configure(bg=COLORS["line"])

        inner = tk.Frame(menu, bg=COLORS["panel"])
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        items: list[tk.Label] = []
        for text, value in entries:
            item = tk.Label(
                inner, text=text, bg=COLORS["panel"], fg=COLORS["fg"],
                font=("Segoe UI Semibold", 12), anchor="center", pady=6, cursor="hand2",
            )
            item.pack(fill="x")
            item.bind("<Enter>", lambda _e, w=item: self._hover_menu_item(w))
            item.bind("<Button-1>", lambda _e, v=value: self._pick_menu(v))
            items.append(item)

        menu.update_idletasks()
        width = max(anchor.winfo_width(), inner.winfo_reqwidth())
        height = inner.winfo_reqheight()
        x = anchor.winfo_rootx() + anchor.winfo_width() + 4
        y = anchor.winfo_rooty()
        if x + width > menu.winfo_screenwidth():
            x = anchor.winfo_rootx() - width - 4
        if y + height > menu.winfo_screenheight():
            y = menu.winfo_screenheight() - height - 8
        menu.geometry(f"{width}x{height}+{x}+{y}")

        self._menu = menu
        self._menu_items = items
        self._menu_values = [value for _text, value in entries]
        self._menu_pick = on_pick
        self._menu_index = 0
        menu.bind("<Escape>", lambda _e: self._close_format_menu())
        menu.bind("<FocusOut>", lambda _e: self._close_format_menu())
        menu.bind("<Down>", lambda _e: self._move_menu(1))
        menu.bind("<Up>", lambda _e: self._move_menu(-1))
        menu.bind("<Return>", lambda _e: self._pick_menu(self._menu_values[self._menu_index]))
        menu.bind("<Button-1>", lambda _e: self._close_format_menu())
        menu.grab_set()
        menu.focus_force()

    def _hover_menu_item(self, widget: tk.Label) -> None:
        for item in self._menu_items:
            item.configure(bg=COLORS["line"] if item is widget else COLORS["panel"])

    def _move_menu(self, step: int) -> None:
        if not self._menu_items:
            return
        self._menu_index = (self._menu_index + step) % len(self._menu_items)
        for index, item in enumerate(self._menu_items):
            item.configure(bg=COLORS["line"] if index == self._menu_index else COLORS["panel"])

    def _pick_menu(self, value) -> None:
        pick = self._menu_pick
        self._close_format_menu()
        if pick is not None:
            pick(value)

    def _close_format_menu(self) -> None:
        menu = self._menu
        if menu is None:
            return
        self._menu = None
        self._menu_items = []
        self._menu_values = []
        self._menu_pick = None
        try:
            menu.grab_release()
            menu.destroy()
        except tk.TclError:
            pass

    def _choose(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите файл",
            initialdir=self.app.settings.last_dir or None,
            filetypes=[
                ("Медиа", "*.mp4 *.mkv *.mov *.webm *.avi *.gif *.png *.jpg *.jpeg *.webp *.bmp"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self.app.open_file(path)

    def _run(self) -> None:
        self.app.start_run(self)

    def refresh(self) -> None:
        item = self.app.item
        self.path_var.set(item.path if item else "")
        if item is None:
            self.info.configure(text="Файл не выбран", fg=COLORS["dim"])
        else:
            self.info.configure(text=item.label, fg=COLORS["fg"])
        self.update_forecast()

    def _set_run_enabled(self, enabled: bool) -> None:
        """Выключенная кнопка должна и выглядеть выключенной, а не только не нажиматься."""
        if not self.run_button:
            return
        self.run_button.configure(
            state="normal" if enabled else "disabled",
            bg=COLORS["cyan"] if enabled else COLORS["panel"],
            fg="#06121a" if enabled else COLORS["dim"],
        )

    def update_forecast(self) -> None:
        if self.forecast is None:
            return
        ok, reason = self.can_run()
        if not ok:
            self.forecast.configure(text=reason, fg=COLORS["dim"])
            self._set_run_enabled(False)
            return
        self._set_run_enabled(True)
        try:
            plan = self.build_plan_for_forecast()
        except (ValueError, OSError) as exc:
            self.forecast.configure(text=str(exc), fg=COLORS["yellow"])
            self._set_run_enabled(False)
            return

        parts = []
        if plan.kind == "gif_budget":
            parts.append("подбор размера GIF: кодирование и замер, "
                         f"до {P.GIF.max_tries} попыток")
        elif plan.out_size:
            width, height = plan.out_size
            resolution = f"Разрешение {width}x{height}"
            if plan.expected_bytes:
                parts.append(f"{human_size(plan.expected_bytes)} - {resolution}")
            else:
                parts.append(resolution)
        else:
            if plan.expected_bytes:
                parts.append(f"ожидаемо {human_size(plan.expected_bytes)}")
            for note in plan.notes:
                if note.startswith("кадр:"):
                    parts.append(note)
                    break
        if not parts:
            # Размер не считается (режим качества) — показываем хотя бы имя файла.
            parts.append("→ " + os.path.basename(plan.out_path))
        text = " · ".join(parts)
        if plan.warnings:
            text += "   ⚠ " + " ".join(plan.warnings)
        self.forecast.configure(text=text, fg=COLORS["cyan"] if not plan.warnings else COLORS["yellow"])
        # План на прогноз — одноразовый: две pass-логи ему не нужны, а папку
        # он уже создал. Настоящий запуск построит план заново.
        plan.cleanup()

    def set_busy(self, busy: bool) -> None:
        if self.cancel_button:
            self.cancel_button.configure(state="normal" if busy else "disabled")
        if busy:
            self._set_run_enabled(False)
        else:
            # Кнопку возвращает не «всегда включить», а повторная проверка:
            # после отмены/ошибки файл может остаться неподходящим вкладке.
            self.update_forecast()


# ----------------------------------------------------------------------
# Вкладка 1: Изображения
# ----------------------------------------------------------------------

class ImagesTab(Tab):
    title = "Изображения"

    def build_fields(self, parent) -> None:
        row = tk.Frame(parent, bg=COLORS["bg"])
        row.pack(fill="x", pady=(0, 6))

        label(row, "Из", color=COLORS["dim"], font=FONT_TITLE).grid(
            row=0, column=0, sticky="ns", padx=(0, 10)
        )
        self.src_box = self.format_plate(row, "—", COLORS["dim"])
        self.src_box.grid(row=0, column=1, sticky="w")

        label(row, "В", color=COLORS["dim"], font=FONT_TITLE).grid(
            row=0, column=2, sticky="ns", padx=(18, 10)
        )

        self.format_var = tk.StringVar(
            value=ops.image_format_by_id(self.app.settings.last_image_format).label
        )
        self.dst_box = self.format_plate(
            row, ops.image_format_by_id(self._format_id()).ext.upper(), COLORS["cyan"],
            clickable=True, command=self._open_format_menu,
        )
        self.dst_box.grid(row=0, column=3, sticky="w")

        size_row = tk.Frame(parent, bg=COLORS["bg"])
        size_row.pack(fill="x", pady=(14, 0))
        label(size_row, "Уменьшить до, px", color=COLORS["dim"]).pack(side="left")
        self.side_var = tk.StringVar()
        ent = entry(size_row, self.side_var, width=8)
        ent.pack(side="left", padx=(8, 6), ipady=3)
        ent.bind("<KeyRelease>", lambda _e: self._changed())
        self.side_entry = ent
        label(size_row, "пусто - как в исходнике", color=COLORS["dim"]).pack(side="left")

    def _open_format_menu(self) -> None:
        self.open_format_menu(
            self.dst_box,
            [(fmt.ext.upper(), fmt) for fmt in P.IMAGE_FORMATS],
            self._choose_format,
        )

    def _choose_format(self, fmt) -> None:
        self.format_var.set(fmt.label)
        self._changed()

    def refresh(self) -> None:
        super().refresh()
        item = self.app.item
        if item is None:
            self.src_box.configure(text="—", fg=COLORS["dim"])
        else:
            self.src_box.configure(text=item.ext.upper(), fg=COLORS["fg"])

    def build_settings(self, parent) -> None:
        block = Collapsible(parent, opened=self.app.settings.show_settings)
        block.pack(fill="x", pady=(10, 0))
        self.settings_block = block
        row = tk.Frame(block.body, bg=COLORS["panel"])
        row.pack(fill="x")

        label(row, "Качество (jpeg/webp)", color=COLORS["dim"], bg=COLORS["panel"]).pack(side="left")
        self.quality_var = tk.IntVar(value=P.IMAGES.quality)
        tk.Scale(
            row, from_=10, to=100, orient="horizontal", variable=self.quality_var,
            bg=COLORS["panel"], fg=COLORS["fg"], troughcolor=COLORS["panel2"],
            highlightthickness=0, length=180, command=lambda _v: self._changed(),
        ).pack(side="left", padx=(8, 20))

        self.anim_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            row, text="сохранить анимацию", variable=self.anim_var,
            bg=COLORS["panel"], fg=COLORS["fg"], selectcolor=COLORS["panel2"],
            activebackground=COLORS["panel"], activeforeground=COLORS["fg"],
            font=FONT, command=self._changed,
        ).pack(side="left")

    def _format_id(self) -> str:
        label_text = self.format_var.get()
        for fmt in P.IMAGE_FORMATS:
            if fmt.label == label_text:
                return fmt.id
        return "png"

    def _changed(self) -> None:
        self.app.settings.last_image_format = self._format_id()
        fmt = ops.image_format_by_id(self._format_id())
        self.dst_box.configure(text=fmt.ext.upper())
        self.update_forecast()

    def _max_side(self) -> int | None:
        text = self.side_var.get().strip()
        if not text:
            return None
        try:
            value = int(text)
        except ValueError:
            raise ValueError("Большая сторона должна быть числом")
        if value < 16:
            raise ValueError("Большая сторона слишком мала")
        return value

    def build_plan(self) -> ops.Plan:
        return ops.plan_images(
            self.app.item, self.app.tools(),
            ops.ImageParams(
                format_id=self._format_id(),
                max_side=self._max_side(),
                quality=int(self.quality_var.get()),
                keep_animation=self.anim_var.get(),
                out_dir=self.app.out_dir(),
            ),
        )

    def can_run(self) -> tuple[bool, str]:
        ok, reason = super().can_run()
        if not ok:
            return (ok, reason)
        if self.app.item.video is None:
            return (False, "В файле нет видеопотока — переформатировать нечего")
        return (True, "")


# ----------------------------------------------------------------------
# Вкладка 2: Видео
# ----------------------------------------------------------------------

class FormatTab(Tab):
    title = "Видео"

    def build_fields(self, parent) -> None:
        row = tk.Frame(parent, bg=COLORS["bg"])
        row.pack(fill="x", pady=(0, 6))

        label(row, "Из", color=COLORS["dim"], font=FONT_TITLE).grid(
            row=0, column=0, sticky="ns", padx=(0, 10)
        )
        self.src_box = self.format_plate(row, "—", COLORS["dim"])
        self.src_box.grid(row=0, column=1, sticky="w")

        label(row, "В", color=COLORS["dim"], font=FONT_TITLE).grid(
            row=0, column=2, sticky="ns", padx=(18, 10)
        )

        self.preset_var = tk.StringVar(value=self.app.settings.last_convert_preset)
        preset = P.convert_preset_by_id(self.preset_var.get())
        self.dst_box = self.format_plate(
            row, self._preset_ext(preset), COLORS["cyan"],
            clickable=True, command=self._open_format_menu,
        )
        self.dst_box.grid(row=0, column=3, sticky="w")

        self.hint = tk.Label(parent, text="", bg=COLORS["bg"], fg=COLORS["dim"],
                             font=FONT, anchor="w", wraplength=520, justify="left")
        self.hint.pack(fill="x", pady=(12, 0))

    def _preset_ext(self, preset) -> str:
        return P.CONTAINERS[preset.container].ext.upper()

    def _open_format_menu(self) -> None:
        self.open_format_menu(
            self.dst_box,
            [(self._preset_ext(p), p) for p in P.CONVERT_PRESETS],
            self._choose_preset,
        )

    def _choose_preset(self, preset) -> None:
        self.preset_var.set(preset.id)
        self._changed()

    def build_settings(self, parent) -> None:
        block = Collapsible(parent, opened=self.app.settings.show_settings)
        block.pack(fill="x", pady=(10, 0))
        self.settings_block = block
        row = tk.Frame(block.body, bg=COLORS["panel"])
        row.pack(fill="x")

        self.copy_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            row, text="не перекодировать, если кодек уже подходит", variable=self.copy_var,
            bg=COLORS["panel"], fg=COLORS["fg"], selectcolor=COLORS["panel2"],
            activebackground=COLORS["panel"], activeforeground=COLORS["fg"],
            font=FONT, command=self._changed,
        ).pack(side="left")

        label(row, "Большая сторона, px", color=COLORS["dim"], bg=COLORS["panel"]).pack(side="left", padx=(20, 0))
        self.side_var = tk.StringVar()
        ent = entry(row, self.side_var, width=8)
        ent.configure(bg=COLORS["panel2"])
        ent.pack(side="left", padx=(8, 0), ipady=3)
        ent.bind("<KeyRelease>", lambda _e: self._changed())

    def _changed(self) -> None:
        self.app.settings.last_convert_preset = self.preset_var.get()
        preset = P.convert_preset_by_id(self.preset_var.get())
        self.dst_box.configure(text=self._preset_ext(preset))
        self.hint.configure(text=preset.label + " — " + preset.note)
        self.update_forecast()

    def _max_side(self) -> int | None:
        text = self.side_var.get().strip()
        return int(text) if text.isdigit() else None

    def build_plan(self) -> ops.Plan:
        return ops.plan_convert(
            self.app.item, self.app.tools(),
            ops.ConvertParams(
                preset_id=self.preset_var.get(),
                max_side=self._max_side(),
                copy_if_possible=self.copy_var.get(),
                out_dir=self.app.out_dir(),
            ),
        )

    def refresh(self) -> None:
        super().refresh()
        item = self.app.item
        if item is None:
            self.src_box.configure(text="—", fg=COLORS["dim"])
        else:
            self.src_box.configure(text=item.ext.upper(), fg=COLORS["fg"])
        self._changed()

    def can_run(self) -> tuple[bool, str]:
        ok, reason = super().can_run()
        if not ok:
            return (ok, reason)
        return (True, "")


# ----------------------------------------------------------------------
# Вкладка 3: Размер
# ----------------------------------------------------------------------

class CompressTab(Tab):
    title = "Размер"

    def build_fields(self, parent) -> None:
        row = tk.Frame(parent, bg=COLORS["bg"])
        row.pack(fill="x", pady=(0, 6))

        label(row, "Сжать до", color=COLORS["dim"]).pack(side="left")
        self.mb_var = tk.StringVar(value=self.app.settings.last_mb or P.DEFAULT_MB)
        mb_entry = entry(row, self.mb_var, width=7)
        mb_entry.pack(side="left", padx=(8, 4), ipady=3)
        mb_entry.bind("<KeyRelease>", lambda _e: self._changed())
        label(row, "МБ", color=COLORS["dim"]).pack(side="left")

        label(parent, "Пресет разрешения", color=COLORS["dim"]).pack(
            fill="x", pady=(8, 4)
        )
        self.resolution_id = P.resolution_by_id(
            self.app.settings.last_resolution
        ).id
        preset = P.resolution_by_id(self.resolution_id)
        self.plate_row = tk.Frame(parent, bg=COLORS["bg"])
        self.plate_row.pack(fill="x")
        self.resolution_plate = self.format_plate(
            self.plate_row, preset.short, COLORS["cyan"], clickable=True,
            command=self._open_resolution_menu, width=12,
            font=("Segoe UI Semibold", 14),
        )
        self.resolution_plate.pack(side="left")

        self._syncing_custom = True
        self.custom_frame = tk.Frame(parent, bg=COLORS["bg"])
        top = tk.Frame(self.custom_frame, bg=COLORS["bg"])
        top.pack(fill="x")
        rows = tk.Frame(top, bg=COLORS["bg"])
        rows.pack(side="left")
        self.height_scale, self.height_var = self._custom_row(rows, "↑")
        self.width_scale, self.width_var = self._custom_row(rows, "→")

        self.aspect_var = tk.BooleanVar(value=True)
        self.aspect_button = tk.Checkbutton(
            top, text="сохранять пропорции", variable=self.aspect_var,
            indicatoron=False, bg=COLORS["panel"], fg=COLORS["fg"],
            selectcolor="#070b10", activebackground=COLORS["line"],
            activeforeground=COLORS["fg"], relief="flat", bd=0,
            highlightthickness=0, font=FONT, padx=12, pady=10,
            command=self._aspect_toggled,
        )
        self.aspect_button.pack(side="left", padx=(18, 0))

        self.custom_warning = tk.Label(
            self.custom_frame,
            text="⚠ больше 8000 px — на свой страх и риск: кодирование будет долгим и тяжёлым",
            bg=COLORS["bg"], fg=COLORS["red"], font=FONT, anchor="w",
            justify="left", wraplength=520,
        )

        self._init_custom_from_source()

        self.hint = tk.Label(parent, text="", bg=COLORS["bg"], fg=COLORS["dim"],
                             font=FONT, anchor="w", wraplength=560, justify="left")
        self.hint.pack(fill="x", pady=(4, 0))

        # Пресет из video2gif.bat: 850 px и 2 MB. Показывается только когда
        # результат — GIF, чтобы не занимать место на обычном сжатии.
        self.gif_preset_button = tk.Button(
            parent, text="Пресет: GIF 850 px / 2 MB", command=self._apply_gif_preset,
            bg=COLORS["panel"], fg=COLORS["magenta"], activebackground=COLORS["line"],
            activeforeground=COLORS["magenta"], relief="flat", font=FONT, padx=10, pady=3,
        )
        self._sync_custom_visibility()
        self._update_custom_warning()

    def build_forecast(self, parent):
        """Прогноз — справа от плашки «Пресет разрешения».

        Живёт в одном ряду с плашкой, поэтому если она изменит ширину,
        текст сам сдвинется и не налезет на неё.
        """
        holder = tk.Frame(self.plate_row, bg=COLORS["bg"])
        holder.pack(side="left", fill="x", expand=True, padx=(14, 0))
        return holder

    def _custom_row(self, parent, arrow: str):
        """Одна строка своего разрешения: ползунок, подпись стороны и число."""
        row = tk.Frame(parent, bg=COLORS["bg"])
        row.pack(fill="x", pady=(0, 4))
        scale = FlatScale(
            row, from_=P.CUSTOM_MIN_PX, to=P.CUSTOM_MAX_PX, length=180,
            command=lambda value, a=arrow: self._slider_moved(a, value),
        )
        scale.pack(side="left")
        label(row, f"{arrow} px :", color=COLORS["dim"]).pack(side="left", padx=(10, 4))
        var = tk.StringVar()
        ent = entry(row, var, width=6)
        ent.pack(side="left", ipady=3)
        ent.bind("<KeyRelease>", lambda _e, a=arrow: self._custom_typed(a))
        return scale, var

    def _open_resolution_menu(self) -> None:
        self.open_format_menu(
            self.resolution_plate,
            [(p.label, p) for p in P.RESOLUTIONS],
            self._choose_resolution,
        )

    def _choose_resolution(self, preset) -> None:
        self.resolution_id = preset.id
        self.resolution_plate.configure(text=preset.short)
        if preset.id == "custom":
            self._init_custom_from_source()
        self._sync_custom_visibility()
        self._changed()

    def _sync_custom_visibility(self) -> None:
        if self.resolution_id == "custom":
            if not self.custom_frame.winfo_manager():
                self.custom_frame.pack(fill="x", pady=(10, 0), before=self.hint)
        else:
            self.custom_frame.pack_forget()

    def _update_custom_warning(self) -> None:
        if self.resolution_id != "custom":
            self.custom_warning.pack_forget()
            return
        width = self.width_var.get().strip()
        height = self.height_var.get().strip()
        big = ((width.isdigit() and int(width) > P.CUSTOM_WARN_PX)
               or (height.isdigit() and int(height) > P.CUSTOM_WARN_PX))
        if big:
            self.custom_warning.pack(side="bottom", fill="x", pady=(6, 0))
        else:
            self.custom_warning.pack_forget()

    def _source_size(self) -> tuple[int, int]:
        item = self.app.item
        if item is not None and item.video is not None:
            width, height = item.display_size
            if width > 0 and height > 0:
                return width, height
        return 1920, 1080

    def _init_custom_from_source(self) -> None:
        width, height = self._source_size()
        self._syncing_custom = True
        self.width_var.set(str(width))
        self.height_var.set(str(height))
        self.width_scale.set(min(width, P.CUSTOM_MAX_PX))
        self.height_scale.set(min(height, P.CUSTOM_MAX_PX))
        self._aspect_ratio = width / height if height else 16 / 9
        self._syncing_custom = False

    def _current_ratio(self) -> float | None:
        """Отношение ширины к высоте из того, что сейчас стоит в полях."""
        width = self.width_var.get().strip()
        height = self.height_var.get().strip()
        if width.isdigit() and height.isdigit() and int(height) > 0:
            return max(2, int(width)) / max(2, int(height))
        return None

    def _proportional_height(self, width: int) -> int:
        return max(2, round(width / self._aspect_ratio))

    def _proportional_width(self, height: int) -> int:
        return max(2, round(height * self._aspect_ratio))

    def _refresh_aspect_ratio(self) -> None:
        ratio = self._current_ratio()
        if ratio:
            self._aspect_ratio = ratio

    def _set_width(self, width: int) -> None:
        self.width_var.set(str(width))
        self.width_scale.set(min(width, P.CUSTOM_MAX_PX))

    def _set_height(self, height: int) -> None:
        self.height_var.set(str(height))
        self.height_scale.set(min(height, P.CUSTOM_MAX_PX))

    def _slider_moved(self, arrow: str, value) -> None:
        if self._syncing_custom:
            return
        value = max(P.CUSTOM_MIN_PX, min(int(float(value)), P.CUSTOM_MAX_PX))
        self._syncing_custom = True
        clamped = False
        if arrow == "→":
            self.width_var.set(str(value))
            if self.aspect_var.get():
                height = self._proportional_height(value)
                if height > P.CUSTOM_MAX_PX:
                    # Ползунком вторая сторона не может уйти выше 3840.
                    height = P.CUSTOM_MAX_PX
                    clamped = True
                self._set_height(height)
        else:
            self.height_var.set(str(value))
            if self.aspect_var.get():
                width = self._proportional_width(value)
                if width > P.CUSTOM_MAX_PX:
                    width = P.CUSTOM_MAX_PX
                    clamped = True
                self._set_width(width)
        if clamped:
            # Вторая сторона упёрлась в предел ползунка — пересчитываем
            # сохранённое соотношение по тому, что теперь в полях, иначе
            # следующее движение снова даст скачок.
            self._refresh_aspect_ratio()
        self._syncing_custom = False
        self._changed()

    def _custom_typed(self, arrow: str) -> None:
        if self._syncing_custom:
            return
        var = self.width_var if arrow == "→" else self.height_var
        text = var.get().strip()
        if not text.isdigit():
            self._update_custom_warning()
            self.update_forecast()
            return
        value = max(2, int(text))
        self._syncing_custom = True
        if arrow == "→":
            self.width_scale.set(min(value, P.CUSTOM_MAX_PX))
            if self.aspect_var.get():
                self._set_height(self._proportional_height(value))
        else:
            self.height_scale.set(min(value, P.CUSTOM_MAX_PX))
            if self.aspect_var.get():
                self._set_width(self._proportional_width(value))
        self._syncing_custom = False
        self._changed()

    def _aspect_toggled(self) -> None:
        if self.aspect_var.get():
            # Включая пропорции, берём то соотношение, что уже стоит в полях,
            # а не соотношение исходника: иначе введённые вручную значения
            # откатываются к 16:9 (или к пропорциям файла).
            ratio = self._current_ratio()
            if ratio:
                self._aspect_ratio = ratio
        self._changed()

    def build_settings(self, parent) -> None:
        block = Collapsible(parent, opened=self.app.settings.show_settings)
        block.pack(fill="x", pady=(10, 0))
        self.settings_block = block
        row = tk.Frame(block.body, bg=COLORS["panel"])
        row.pack(fill="x")

        label(row, "Кодек", color=COLORS["dim"], bg=COLORS["panel"]).pack(side="left")
        self.codec_var = tk.StringVar(value=P.DEFAULT_ENCODER_ID)
        combo(row, self.codec_var, [e.id for e in P.ENCODERS], width=10).pack(side="left", padx=(6, 16))

        label(row, "Контейнер", color=COLORS["dim"], bg=COLORS["panel"]).pack(side="left")
        self.container_var = tk.StringVar(value="")
        self.container_box = combo(row, self.container_var,
                                   [""] + [c.id for c in P.CONTAINERS.values()], width=8)
        self.container_box.pack(side="left", padx=(6, 16))
        self.container_box.bind("<<ComboboxSelected>>", lambda _e: self._changed())

        label(row, "Звук, кбит/с", color=COLORS["dim"], bg=COLORS["panel"]).pack(side="left")
        saved_audio = (self.app.settings.last_audio or "").strip()
        if not saved_audio.isdigit():
            saved_audio = str(P.DEFAULT_AUDIO_KBPS)
        self.audio_var = tk.StringVar(value=saved_audio)
        audio_entry = entry(row, self.audio_var, width=6)
        audio_entry.pack(side="left", padx=(6, 0), ipady=3)
        audio_entry.bind("<KeyRelease>", lambda _e: self._changed())

    def _apply_gif_preset(self) -> None:
        """Пресет video2gif.bat: ширина 850 px, бюджет 2 MB, GIF на выходе."""
        self.mb_var.set("2")
        self._choose_resolution(P.resolution_by_id("custom"))
        self._syncing_custom = True
        self._set_width(850)
        if self.aspect_var.get():
            self._set_height(self._proportional_height(850))
        self._syncing_custom = False
        self.container_var.set("gif")
        self._changed()

    def _target_bytes(self) -> int | None:
        text = self.mb_var.get().replace(",", ".").strip()
        if not text:
            raise ValueError("Введите размер в мегабайтах")
        try:
            megabytes = float(text)
        except ValueError:
            raise ValueError("Размер должен быть числом, например 20")
        if megabytes <= 0:
            raise ValueError("Размер должен быть больше нуля")
        return int(megabytes * 1_000_000)

    def _max_side(self) -> int | None:
        preset = P.resolution_by_id(self.resolution_id)
        if preset.id == "custom":
            return None
        return preset.max_side

    def _custom_size(self) -> tuple[int | None, int | None]:
        if self.resolution_id != "custom":
            return (None, None)
        width_text = self.width_var.get().strip()
        height_text = self.height_var.get().strip()
        if not width_text.isdigit() or not height_text.isdigit():
            raise ValueError("Своё разрешение: впишите ширину и высоту числом")
        width, height = int(width_text), int(height_text)
        if width < 2 or height < 2:
            raise ValueError("Своё разрешение: минимум 2 px")
        return (width, height)

    def _changed(self) -> None:
        self.app.settings.last_mb = self.mb_var.get()
        self.app.settings.last_resolution = self.resolution_id
        audio_text = self.audio_var.get().strip()
        self.app.settings.last_audio = (
            audio_text if audio_text.isdigit() else str(P.DEFAULT_AUDIO_KBPS)
        )
        self._sync_custom_visibility()
        self._update_custom_warning()
        self.update_forecast()

    def build_plan(self) -> ops.Plan:
        item = self.app.item
        container = self.container_var.get() or None
        hint = ""
        if container is None and item.ext == ".gif":
            container = "gif"
            hint = "GIF: размер подбирается итерациями"
        elif item.ext == ".gif":
            hint = "GIF: размер подбирается итерациями"
        elif container == "gif":
            hint = "результат — GIF, размер подбирается итерациями"
        audio = int(self.audio_var.get()) if self.audio_var.get().isdigit() else P.DEFAULT_AUDIO_KBPS
        self.hint.configure(text=hint, fg=COLORS["magenta"] if hint else COLORS["dim"])
        if hint:
            self.gif_preset_button.pack(anchor="w", pady=(4, 0))
        else:
            self.gif_preset_button.pack_forget()

        width, height = self._custom_size()
        return ops.plan_compress(
            item, self.app.tools(),
            ops.CompressParams(
                target_bytes=self._target_bytes(),
                encoder_id=self.codec_var.get(),
                audio_kbps=audio,
                container_id=container,
                max_side=self._max_side(),
                width=width,
                height=height,
                out_dir=self.app.out_dir(),
            ),
        )

    def refresh(self) -> None:
        super().refresh()
        self._init_custom_from_source()
        self._changed()

    def can_run(self) -> tuple[bool, str]:
        ok, reason = super().can_run()
        if not ok:
            return (ok, reason)
        if self.app.item.is_still_image:
            return (False, "Это картинка — сжимать в ней нечего")
        return (True, "")


# ----------------------------------------------------------------------
# Вкладка 4: Обрезка кадров
# ----------------------------------------------------------------------

class TrimTab(Tab):
    title = "Обрезка кадров"

    def build_fields(self, parent) -> None:
        self.canvas = tk.Canvas(parent, bg=COLORS["panel"], height=200,
                                highlightthickness=1, highlightbackground=COLORS["line"])
        self.canvas.pack(fill="x", pady=(0, 6))
        self.canvas.bind("<Configure>", lambda _e: self._draw())
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", self._leave)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self._drag_marker: str | None = None
        self._hover_marker: str | None = None
        self._label_font = tkfont.Font(font=FONT)

        # Общее число кадров считается один раз на выбранный файл и дальше
        # берётся из кэша — перетаскивание полосок не пересчитывает его заново.
        self._total_item = None
        self._total_frames = 0

        # Готовые миниатюры полосы: пересобираются только при смене размера
        # полосы или набора кадров, а не на каждый клик.
        self._thumbs_key = None
        self._thumbs: list = []

        # Маленькие кнопки сброса у верхнего края полосы: «начало» → в начало,
        # «конец» → в конец.
        self.reset_start_btn = self._reset_button(
            "↺", COLORS["cyan"], "Сбросить начало в начало", self._reset_start,
        )
        self.reset_end_btn = self._reset_button(
            "↻", COLORS["magenta"], "Сбросить конец в конец", self._reset_end,
        )

        row = tk.Frame(parent, bg=COLORS["bg"])
        row.pack(fill="x", pady=(0, 6))

        label(row, "Убрать с начала", color=COLORS["dim"]).pack(side="left")
        self.start_var = tk.StringVar(value="0")
        self.start_spin = tk.Spinbox(
            row, from_=0, to=10_000_000, textvariable=self.start_var, width=10,
            bg=COLORS["panel2"], fg=COLORS["fg"], relief="flat", font=FONT,
            highlightthickness=1, highlightbackground=COLORS["line"],
            command=self._typed,
        )
        self.start_spin.pack(side="left", padx=(8, 4), ipady=2)
        self.start_spin.bind("<KeyRelease>", lambda _e: self._typed())
        label(row, "кадров", color=COLORS["dim"]).pack(side="left", padx=(0, 16))

        label(row, "и с конца", color=COLORS["dim"]).pack(side="left")
        self.end_var = tk.StringVar(value="0")
        self.end_spin = tk.Spinbox(
            row, from_=0, to=10_000_000, textvariable=self.end_var, width=10,
            bg=COLORS["panel2"], fg=COLORS["fg"], relief="flat", font=FONT,
            highlightthickness=1, highlightbackground=COLORS["line"],
            command=self._typed,
        )
        self.end_spin.pack(side="left", padx=(8, 4), ipady=2)
        self.end_spin.bind("<KeyRelease>", lambda _e: self._typed())
        label(row, "кадров", color=COLORS["dim"]).pack(side="left")

        self.hint = tk.Label(
            parent,
            text="Полоски «начало» и «конец» можно перетаскивать мышью; цифры в полях равнозначны",
            bg=COLORS["bg"], fg=COLORS["dim"], font=FONT, anchor="w",
        )
        self.hint.pack(fill="x")

        self.count_label = tk.Label(parent, text="", bg=COLORS["bg"],
                                    fg=COLORS["cyan"], font=FONT, anchor="w")
        self.count_label.pack(fill="x", pady=(2, 0))

    def build_settings(self, parent) -> None:
        block = Collapsible(parent, opened=False)
        block.pack(fill="x", pady=(10, 0))
        self.settings_block = block
        row = tk.Frame(block.body, bg=COLORS["panel"])
        row.pack(fill="x")
        label(row, "Качество (CRF 14–28)", color=COLORS["dim"], bg=COLORS["panel"]).pack(side="left")
        self.crf_var = tk.IntVar(value=P.TRIM.crf)
        tk.Scale(
            row, from_=14, to=28, orient="horizontal", variable=self.crf_var,
            bg=COLORS["panel"], fg=COLORS["fg"], troughcolor=COLORS["panel2"],
            highlightthickness=0, length=180, command=lambda _v: self._changed(),
        ).pack(side="left", padx=(8, 0))

    def build_preview(self, parent) -> None:
        # На этой вкладке вместо превью — полоса кадров.
        self.frames = []

    def _reset_button(self, symbol: str, color: str, tip: str, command) -> tk.Button:
        # Тёмный символ на фоне цвета своей полосы (cyan — начало, magenta — конец).
        button = tk.Button(
            self.canvas, text=symbol, command=command, font=("Segoe UI Symbol", 10, "bold"),
            bg=color, fg=COLORS["bg"], activebackground=color,
            activeforeground=COLORS["bg"], relief="flat", bd=0, padx=0, pady=0,
            width=2, height=1, cursor="hand2", takefocus=0, highlightthickness=0,
        )
        button._tip = tip
        return button

    def _reset_start(self) -> None:
        self.start_var.set("0")
        self._typed()

    def _reset_end(self) -> None:
        self.end_var.set("0")
        self._typed()

    def _hide_reset_buttons(self) -> None:
        self.reset_start_btn.place_forget()
        self.reset_end_btn.place_forget()

    def _total(self) -> int:
        """Общее число кадров: считается один раз на выбранный файл."""
        item = self.app.item
        if item is None:
            self._total_item = None
            self._total_frames = 0
            return 0
        if item is not self._total_item:
            self._total_item = item
            self._total_frames = ops.frame_count(item) or 0
        return self._total_frames

    def _changed(self) -> None:
        self._draw()
        self._update_count()
        self.update_forecast()

    def _typed(self) -> None:
        """Ручной ввод цифр двигает ту же отметку, что и перетаскивание."""
        self._changed()

    def _marker_positions(self):
        total = self._total()
        if not total:
            return None
        width = max(1, self.canvas.winfo_width())
        start = min(total - 1, self._number(self.start_var))
        end = max(0, total - 1 - self._number(self.end_var))
        denom = max(1, total - 1)
        return (start / denom * width, end / denom * width, width, total)

    def _hit_marker(self, x: float) -> str | None:
        pos = self._marker_positions()
        if pos is None:
            return None
        x_start, x_end, _width, _total = pos
        radius = 6
        ds, de = abs(x - x_start), abs(x - x_end)
        if ds <= radius and ds <= de:
            return "start"
        if de <= radius:
            return "end"
        return None

    def _hover(self, event) -> None:
        if self._drag_marker is not None:
            return
        marker = self._hit_marker(event.x)
        self._hover_marker = marker
        cursor = "sb_h_double_arrow" if marker else ""
        if str(self.canvas.cget("cursor")) != cursor:
            self.canvas.configure(cursor=cursor)

    def _leave(self, _event) -> None:
        if self._drag_marker is None:
            self._hover_marker = None
            self.canvas.configure(cursor="")

    def _press(self, event) -> None:
        marker = self._hit_marker(event.x)
        if marker is None:
            return
        self._drag_marker = marker
        self._hover_marker = marker
        self.canvas.configure(cursor="sb_h_double_arrow")
        self._drag_to(event.x)

    def _drag(self, event) -> None:
        if self._drag_marker is not None:
            self._drag_to(event.x)

    def _release(self, event) -> None:
        if self._drag_marker is None:
            return
        self._drag_marker = None
        self._hover(event)

    def _drag_to(self, x: float) -> None:
        total = self._total()
        if not total:
            return
        frame = self._frame_at(x, total)
        if self._drag_marker == "start":
            # «Начало» не может зайти правее «конца».
            frame = min(frame, total - 1 - self._number(self.end_var))
            if self._number(self.start_var) == frame:
                return
            self.start_var.set(str(frame))
        elif self._drag_marker == "end":
            # «Конец» не может зайти левее «начала».
            frame = max(frame, self._number(self.start_var))
            cut_end = total - 1 - frame
            if self._number(self.end_var) == cut_end:
                return
            self.end_var.set(str(cut_end))
        else:
            return
        self._changed()

    def _update_count(self) -> None:
        item = self.app.item
        total = self._total()
        if not total:
            self.count_label.configure(text="Всего кадров: —")
            return
        cut_start = self._number(self.start_var)
        cut_end = self._number(self.end_var)
        left = max(0, total - cut_start - cut_end)
        fps = (item.fps if item else 0) or 0
        tail = f" · {left / fps:.2f} с" if fps and left else ""
        self.count_label.configure(
            text=f"Всего кадров: {total} · останется: {left}{tail}"
        )

    def _frame_at(self, x: float, total: int) -> int:
        width = max(1, self.canvas.winfo_width())
        ratio = max(0.0, min(1.0, x / width))
        return int(round(ratio * (total - 1)))

    def _draw(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        width = max(200, canvas.winfo_width())
        height = int(canvas.winfo_height())
        total = self._total()

        if not self.frames:
            self._hide_reset_buttons()
            canvas.create_text(width // 2, height // 2, fill=COLORS["dim"], font=FONT,
                               text="Полоса кадров появится после выбора видео")
            return

        # Верхняя полоса отдана кнопкам сброса: кадры начинаются ниже ровно
        # на высоту кнопок, поэтому кнопки не выступают на предпросмотр.
        btn_h = max(1, self.reset_start_btn.winfo_reqheight(),
                    self.reset_end_btn.winfo_reqheight())
        top = min(btn_h, max(0, height - 1))
        strip_h = max(1, height - top)

        cell = width / FILMSTRIP_COUNT
        cell_w = max(1, int(cell) - 2)
        thumb_h = max(1, strip_h - 8)
        key = (cell_w, thumb_h, len(self.frames), id(self.frames[0]))
        if key != self._thumbs_key:
            thumbs = []
            for image in self.frames[:FILMSTRIP_COUNT]:
                thumb = ImageOps.fit(image, (cell_w, thumb_h), method=Image.LANCZOS)
                thumbs.append(ImageTk.PhotoImage(thumb))
            self._thumbs = thumbs
            self._thumbs_key = key
        strip_cy = top + strip_h // 2
        for index, photo in enumerate(self._thumbs):
            canvas.create_image(index * cell + 1, strip_cy, anchor="w", image=photo)

        if not total:
            self._hide_reset_buttons()
            return

        start = min(total - 1, self._number(self.start_var))
        end = max(0, total - 1 - self._number(self.end_var))
        denom = max(1, total - 1)
        x_start = (start / denom) * width
        x_end = (end / denom) * width

        # Отрезанное затемнено, оставленный кусок — светлый.
        for left, right in ((0, x_start), (x_end, width)):
            if right > left:
                canvas.create_rectangle(left, top, right, height,
                                        fill=COLORS["bg"], outline="", stipple="gray50")

        canvas.create_line(x_start, 0, x_start, height, fill=COLORS["cyan"], width=3)
        canvas.create_line(x_end, 0, x_end, height, fill=COLORS["magenta"], width=3)

        # Кнопки сброса — ровно над верхней точкой своей полосы, без зазора.
        bw = max(1, max(self.reset_start_btn.winfo_reqwidth(),
                        self.reset_end_btn.winfo_reqwidth()))
        half = bw / 2
        bx_start = min(max(x_start, half), width - half)
        bx_end = min(max(x_end, half), width - half)
        if bx_end - bx_start < bw:
            bx_end = min(width - half, bx_start + bw)
        self.reset_start_btn.place(x=bx_start, y=0, anchor="n")
        self.reset_start_btn.lift()
        self.reset_end_btn.place(x=bx_end, y=0, anchor="n")
        self.reset_end_btn.lift()

        # Надписи у верхнего края кадров. Если они наслаиваются хотя бы на
        # одну букву — «начало» поднимаем вверх, «конец» опускаем вниз на
        # высоту самой надписи.
        label_h = self._label_font.metrics("linespace")
        w_start = self._label_font.measure("начало")
        w_end = self._label_font.measure("конец")
        base_y = top + int(label_h * 1.5) + 2
        start_x = x_start + 6
        end_x = x_end - 6
        if start_x + w_start > end_x - w_end:
            start_y = base_y - label_h
            end_y = base_y + label_h
        else:
            start_y = end_y = base_y
        canvas.create_text(start_x, start_y, text="начало", anchor="w",
                           fill=COLORS["cyan"], font=FONT)
        canvas.create_text(end_x, end_y, text="конец", anchor="e",
                           fill=COLORS["magenta"], font=FONT)

    @staticmethod
    def _number(var) -> int:
        try:
            return max(0, int(var.get()))
        except (TypeError, ValueError):
            return 0

    def _warm_audio_times(self, item, total: int) -> None:
        """Заранее в фоне посчитать метки кадров для границ звука."""
        if item is None or not total or item.is_still_image or not item.has_audio:
            return

        def work() -> None:
            try:
                ops.frame_times(self.app.tools(), item)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def refresh(self) -> None:
        item = self.app.item
        changed = item is not self._total_item
        super().refresh()
        total = self._total()
        if changed:
            self._warm_audio_times(item, total)
        if total:
            self.start_spin.configure(to=total)
            self.end_spin.configure(to=total)
            if self._number(self.start_var) + self._number(self.end_var) >= total:
                self.start_var.set("0")
                self.end_var.set("0")
        self._draw()
        self._update_count()
        self.update_forecast()

    def set_frames(self, frames: list) -> None:
        self.frames = frames
        self._thumbs_key = None
        self._thumbs = []
        self._draw()

    def can_run(self) -> tuple[bool, str]:
        ok, reason = super().can_run()
        if not ok:
            return (ok, reason)
        if self.app.item.is_still_image:
            return (False, "Это картинка — в ней один кадр, обрезать нечего")
        if not self.app.item.has_video:
            return (False, "В файле нет видео — обрезать нечего")
        total = self._total()
        cut_start = self._number(self.start_var)
        cut_end = self._number(self.end_var)
        if cut_start + cut_end == 0:
            return (False, "Укажите, сколько кадров убрать с начала и/или с конца")
        if total and cut_start + cut_end >= total:
            return (False, f"Кадров всего {total} — столько убрать нельзя")
        return (True, "")

    def _trim_params(self) -> ops.TrimParams:
        return ops.TrimParams(
            cut_start=self._number(self.start_var),
            cut_end=self._number(self.end_var),
            out_dir=self.app.out_dir(),
            crf=int(self.crf_var.get()),
        )

    def build_plan(self) -> ops.Plan:
        return ops.plan_trim(self.app.item, self.app.tools(), self._trim_params())

    def build_plan_for_forecast(self) -> ops.Plan:
        # Прогноз не должен запускать ffprobe по всем кадрам на каждый клик.
        return ops.plan_trim(
            self.app.item, self.app.tools(), self._trim_params(),
            resolve_audio=False,
        )


# ----------------------------------------------------------------------
# Вкладка 5: Лог
# ----------------------------------------------------------------------

class LogTab(tk.Frame):
    title = "Лог"

    def __init__(self, app, parent):
        super().__init__(parent, bg=COLORS["bg"], padx=14, pady=10)
        self.app = app

        bar = tk.Frame(self, bg=COLORS["bg"])
        bar.pack(fill="x", pady=(0, 6))

        self.autoscroll = tk.BooleanVar(value=True)
        tk.Checkbutton(
            bar, text="прокручивать", variable=self.autoscroll, bg=COLORS["bg"],
            fg=COLORS["fg"], selectcolor=COLORS["panel2"], activebackground=COLORS["bg"],
            activeforeground=COLORS["fg"], font=FONT,
        ).pack(side="left")

        tk.Button(bar, text="Очистить", command=self.clear, bg=COLORS["panel"],
                  fg=COLORS["dim"], relief="flat", font=FONT, padx=10
                  ).pack(side="right")
        tk.Button(bar, text="Сохранить в файл", command=self.save, bg=COLORS["panel"],
                  fg=COLORS["cyan"], relief="flat", font=FONT, padx=10
                  ).pack(side="right", padx=(0, 6))

        self.text = tk.Text(
            self, bg=COLORS["panel2"], fg=COLORS["fg"], insertbackground=COLORS["cyan"],
            relief="flat", font=FONT_MONO, wrap="none", padx=8, pady=6,
        )
        self.text.pack(fill="both", expand=True)
        self.text.configure(state="disabled")

        self.text.tag_configure("dim", foreground=COLORS["dim"])
        self.text.tag_configure("warn", foreground=COLORS["yellow"])
        self.text.tag_configure("error", foreground=COLORS["red"])
        self.text.tag_configure("ok", foreground=COLORS["green"])
        self.text.tag_configure("cmd", foreground=COLORS["magenta"])
        self.text.tag_configure("plan", foreground=COLORS["cyan"])

    def log(self, level: str, message: str) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", message + "\n", level)
        self.text.configure(state="disabled")
        if self.autoscroll.get():
            self.text.see("end")

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def save(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Сохранить лог", defaultextension=".txt",
            filetypes=[("Текст", "*.txt")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self.text.get("1.0", "end"))
        except OSError as exc:
            messagebox.showerror("Не удалось сохранить", str(exc))


# ----------------------------------------------------------------------
# Вкладка «О программе»
# ----------------------------------------------------------------------

class AboutTab(tk.Frame):
    title = "О программе"

    def __init__(self, app, parent):
        super().__init__(parent, bg=COLORS["bg"], padx=26, pady=22)
        self.app = app

        tk.Label(
            self, text=P.TEXT["app_title"], bg=COLORS["bg"], fg=COLORS["cyan"],
            font=("Segoe UI", 20, "bold"), anchor="w",
        ).pack(fill="x")
        tk.Label(
            self, text=f"версия {P.APP_VERSION}", bg=COLORS["bg"],
            fg=COLORS["dim"], font=FONT, anchor="w",
        ).pack(fill="x", pady=(2, 16))

        tk.Frame(self, bg=COLORS["line"], height=1).pack(fill="x", pady=(0, 14))

        tk.Label(
            self, text="Авторы", bg=COLORS["bg"], fg=COLORS["magenta"],
            font=FONT_BOLD, anchor="w",
        ).pack(fill="x", pady=(0, 6))
        for author in P.AUTHORS:
            tk.Label(
                self, text=author, bg=COLORS["bg"],
                fg=COLORS["fg"], font=FONT, anchor="w",
            ).pack(fill="x", pady=1)


# ----------------------------------------------------------------------
# Приложение
# ----------------------------------------------------------------------

class App:
    def __init__(self) -> None:
        self.settings = Settings.load()
        self.root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
        self.events: queue.Queue = queue.Queue()
        self._tools = None
        self.item: Probe | None = None
        self.worker: threading.Thread | None = None
        self.cancel_event: threading.Event | None = None
        self.preview_source: Image.Image | None = None
        self.preview_holders: list[tuple[tk.Frame, tk.Label]] = []
        self.last_out_dir: str = ""
        self._preview_token = 0
        self.drop_overlay: tk.Toplevel | None = None
        self._overlay_canvas: tk.Canvas | None = None
        self._overlay_hide_job = None
        self._overlay_watch_job = None
        self._overlay_visible = False
        self._overlay_shown_at = 0.0
        self._overlay_geom: tuple[int, int, int, int] | None = None

        self._setup_window()
        self._setup_style()
        self._build()
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.bind("<FocusOut>", self._on_root_focus_out, add="+")
        self.root.bind("<Unmap>", self._on_root_unmap, add="+")
        self.root.after(60, self._drain)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- окно и тема --------------------------------------------------

    def _setup_window(self) -> None:
        self.root.title(P.TEXT["app_title"])
        self.root.configure(bg=COLORS["bg"])
        if self.settings.geometry:
            try:
                self.root.geometry(self.settings.geometry)
            except tk.TclError:
                pass

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TNotebook", background=COLORS["bg"], borderwidth=0)
        style.configure("TNotebook.Tab", background=COLORS["panel"], foreground=COLORS["dim"],
                        padding=(14, 7), font=FONT_BOLD, borderwidth=0)
        style.map("TNotebook.Tab",
                  background=[("selected", COLORS["bg"])],
                  foreground=[("selected", COLORS["cyan"])])
        style.configure("Cyber.Horizontal.TProgressbar", background=COLORS["cyan"],
                        troughcolor=COLORS["panel2"], borderwidth=0, thickness=8)
        style.configure("TCombobox", fieldbackground=COLORS["panel2"],
                        background=COLORS["panel"], foreground=COLORS["fg"],
                        arrowcolor=COLORS["cyan"], borderwidth=0)
        style.map("TCombobox", fieldbackground=[("readonly", COLORS["panel2"])],
                  foreground=[("readonly", COLORS["fg"])])
        self.root.option_add("*TCombobox*Listbox.background", COLORS["panel2"])
        self.root.option_add("*TCombobox*Listbox.foreground", COLORS["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", COLORS["line"])
        self.root.option_add("*TCombobox*Listbox.font", FONT)

    def _build(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=8)

        self.tabs: list[Tab] = []
        for cls in (ImagesTab, FormatTab, CompressTab, TrimTab):
            tab = cls(self, self.notebook)
            self.notebook.add(tab, text=cls.title)
            self.tabs.append(tab)

        self.log_tab = LogTab(self, self.notebook)
        self.notebook.add(self.log_tab, text=P.TEXT["tab_log"])

        self.about_tab = AboutTab(self, self.notebook)
        self.notebook.add(self.about_tab, text=AboutTab.title)

        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self.redraw_preview())

        if not HAS_DND:
            self.log("warn", "tkinterdnd2 не установлен — перетаскивание файлов недоступно, "
                             "пользуйтесь кнопкой «Выбрать».")
        self.log("dim", f"ffmpeg: {self._ffmpeg_hint()}")
        self.fit_window()

    def _ffmpeg_hint(self) -> str:
        try:
            return self.tools().ffmpeg
        except FFmpegNotFound as exc:
            return f"не найден ({exc})"

    def fit_window(self) -> None:
        """Окно считает свой размер, а не угадывает (план §5.1)."""
        self.root.update_idletasks()
        width = max(self.root.winfo_reqwidth(), 1040)
        height = max(self.root.winfo_reqheight(), 720)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        width = min(width, int(screen_w * 0.92))
        height = min(height, int(screen_h * 0.88))
        self.root.minsize(min(width, 900), min(height, 620))
        if not self.settings.geometry:
            self.root.geometry(f"{width}x{height}+{(screen_w - width) // 2}+{(screen_h - height) // 3}")

    # ---- сервисы ------------------------------------------------------

    def tools(self):
        if self._tools is None:
            self._tools = find_tools(self.settings.ffmpeg_dir or None)
        return self._tools

    def out_dir(self) -> str | None:
        return self.last_out_dir or None

    def log(self, level: str, message: str) -> None:
        self.log_tab.log(level, message)

    def register_dnd(self, widget) -> None:
        if not HAS_DND:
            return
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_drop)
            widget.dnd_bind("<<DropEnter>>", lambda _e: self._show_drop_overlay())
            widget.dnd_bind("<<DropLeave>>", lambda _e: self._schedule_overlay_hide())
        except Exception:
            pass
        for child in widget.winfo_children():
            self.register_dnd(child)

    # ---- подсветка всего окна при перетаскивании ---------------------

    def _show_drop_overlay(self) -> None:
        if not HAS_DND:
            return
        if self._overlay_hide_job:
            self.after_cancel(self._overlay_hide_job)
            self._overlay_hide_job = None
        if self.drop_overlay is None:
            self._build_drop_overlay()
        overlay = self.drop_overlay
        self._overlay_visible = True
        self._overlay_shown_at = time.monotonic()
        self._place_drop_overlay()
        overlay.deiconify()
        overlay.lift()
        overlay.attributes("-topmost", True)
        overlay.update_idletasks()
        self._draw_drop_overlay()
        if self._overlay_watch_job is None:
            self._overlay_watch_job = self.root.after(200, self._watch_drag)

    def _place_drop_overlay(self) -> None:
        overlay = self.drop_overlay
        if overlay is None:
            return
        geom = (self.root.winfo_rootx(), self.root.winfo_rooty(),
                self.root.winfo_width(), self.root.winfo_height())
        if geom == self._overlay_geom:
            return
        self._overlay_geom = geom
        overlay.geometry(f"{geom[2]}x{geom[3]}+{geom[0]}+{geom[1]}")

    def _build_drop_overlay(self) -> None:
        overlay = tk.Toplevel(self.root)
        overlay.overrideredirect(True)
        overlay.configure(bg=COLORS["bg"])
        try:
            overlay.attributes("-alpha", 0.86)
        except tk.TclError:
            pass
        try:
            overlay.attributes("-toolwindow", True)
        except tk.TclError:
            pass
        canvas = tk.Canvas(overlay, bg=COLORS["bg"], highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.bind("<Configure>", lambda _e: self._draw_drop_overlay())
        self._overlay_canvas = canvas
        try:
            overlay.drop_target_register(DND_FILES)
            overlay.dnd_bind("<<Drop>>", self._on_drop)
            overlay.dnd_bind("<<DropEnter>>", lambda _e: self._show_drop_overlay())
            overlay.dnd_bind("<<DropLeave>>", lambda _e: self._schedule_overlay_hide())
        except Exception:
            pass
        overlay.withdraw()
        self.drop_overlay = overlay

    def _draw_drop_overlay(self) -> None:
        canvas = self._overlay_canvas
        if canvas is None:
            return
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 10 or height < 10:
            return
        canvas.delete("all")
        step = 34
        for x in range(-height, width + height, step):
            canvas.create_line(x, 0, x + height, height, fill="#141d27", width=10)
        canvas.create_text(width // 2, height // 2 - 14,
                           text="Перетащите файл в окно",
                           fill=COLORS["fg"], font=("Segoe UI Semibold", 18))
        canvas.create_text(width // 2, height // 2 + 22,
                           text="он откроется в текущей вкладке",
                           fill=COLORS["dim"], font=FONT)

    def _schedule_overlay_hide(self) -> None:
        if self.drop_overlay is None:
            return
        if self._overlay_hide_job:
            self.after_cancel(self._overlay_hide_job)
        self._overlay_hide_job = self.after(150, self._hide_overlay_if_outside)

    def _hide_overlay_if_outside(self) -> None:
        self._overlay_hide_job = None
        if not self._pointer_inside():
            self._hide_drop_overlay()

    def _pointer_inside(self) -> bool:
        x, y = self.root.winfo_pointerxy()
        left = self.root.winfo_rootx()
        top = self.root.winfo_rooty()
        return (left <= x <= left + self.root.winfo_width()
                and top <= y <= top + self.root.winfo_height())

    def _left_button_down(self) -> bool:
        try:
            import ctypes
            return bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
        except Exception:
            return True

    def _watch_drag(self) -> None:
        """Перетаскивание могли отменить (Esc, отпускание вне окна) без события."""
        self._overlay_watch_job = None
        if not self._overlay_visible:
            return
        if not self._left_button_down() or not self._pointer_inside():
            self._hide_drop_overlay()
            return
        self._place_drop_overlay()
        self._overlay_watch_job = self.root.after(200, self._watch_drag)

    def _on_root_configure(self, event) -> None:
        if event.widget is not self.root or not self._overlay_visible:
            return
        self._place_drop_overlay()
        self._draw_drop_overlay()

    def _on_root_focus_out(self, event) -> None:
        if event.widget is not self.root:
            return
        if not self._overlay_visible:
            return
        if time.monotonic() - self._overlay_shown_at < 0.4:
            return
        self._hide_drop_overlay()

    def _on_root_unmap(self, event) -> None:
        if event.widget is self.root:
            self._hide_drop_overlay()

    def _hide_drop_overlay(self) -> None:
        if self._overlay_hide_job:
            self.after_cancel(self._overlay_hide_job)
            self._overlay_hide_job = None
        if self._overlay_watch_job:
            self.root.after_cancel(self._overlay_watch_job)
            self._overlay_watch_job = None
        self._overlay_visible = False
        if self.drop_overlay is not None:
            self.drop_overlay.withdraw()

    def _on_drop(self, event) -> None:
        self._hide_drop_overlay()
        try:
            paths = self.root.tk.splitlist(event.data)
        except tk.TclError:
            paths = [event.data]
        if paths:
            self.open_file(paths[0].strip("{}"))

    # ---- файл ---------------------------------------------------------

    def open_file(self, path: str) -> None:
        path = path.strip().strip('"')
        if not path or not os.path.isfile(path):
            messagebox.showwarning("Файл не найден", f"Не удалось открыть:\n{path}")
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Идёт работа", "Дождитесь завершения или нажмите «Отмена».")
            return

        self.settings.last_dir = os.path.dirname(path)
        self.log("plan", f"файл: {path}")
        self.worker = threading.Thread(target=self._probe_worker, args=(path,), daemon=True)
        self.worker.start()

    def _probe_worker(self, path: str) -> None:
        try:
            item = probe(path, self.tools())
            self.events.put(("file", item))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def _auto_select_tab(self) -> None:
        """После загрузки файла — на вкладку нужного типа.

        Картинка → «Изображения»; видео/анимация → «Видео». Если текущая
        вкладка того же типа (видео на «Видео»/«Сжатии»/«Обрезке», картинка
        на «Изображениях»), она не меняется. GIF — и картинка, и видео,
        поэтому на любой из этих вкладок остаётся.
        """
        item = self.item
        if item is None:
            return
        current = self.notebook.index("current")
        is_gif = item.ext == ".gif"
        image_tab, video_tabs = 0, (1, 2, 3)
        if item.is_still_image:
            allowed = (image_tab,)
        elif is_gif:
            allowed = (image_tab,) + video_tabs
        else:
            allowed = video_tabs
        if current in allowed:
            return
        self.notebook.select(allowed[0])
        self.log("plan", f"вкладка «{self.tabs[allowed[0]].title}»: файл подходит для неё")

    def _apply_file(self, item: Probe) -> None:
        self.item = item
        self.log("ok", f"прочитано: {item.label} · {human_size(item.size)}"
                       + (f" · {human_time(item.duration)}" if item.duration else ""))
        for tab in self.tabs:
            tab.refresh()
        self._auto_select_tab()
        self._load_preview(item)
        self._load_filmstrip(item)

    # ---- превью -------------------------------------------------------

    def _load_preview(self, item: Probe) -> None:
        self._preview_token += 1
        token = self._preview_token
        self.preview_source = None

        def work() -> None:
            image = None
            temp = None
            try:
                if item.is_still_image and item.ext in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
                    image = Image.open(item.path).convert("RGB")
                else:
                    temp = tempfile.mkdtemp(prefix="ffmpegtools_prev_")
                    shot = os.path.join(temp, "frame.png")
                    moment = min(1.0, (item.duration or 1) / 2)
                    argv = [self.tools().ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                            "-ss", f"{moment:.2f}", "-i", item.path, "-frames:v", "1", shot]
                    executor.run_quiet(argv)
                    if os.path.exists(shot):
                        image = Image.open(shot).convert("RGB")
            except Exception as exc:
                self.log("warn", f"предпросмотр не удался: {exc}")
            finally:
                if temp:
                    shutil.rmtree(temp, ignore_errors=True)
            self.events.put(("preview", token, image))

        threading.Thread(target=work, daemon=True).start()

    def _load_filmstrip(self, item: Probe) -> None:
        trim = self.tabs[3]
        trim.set_frames([])
        if not item.has_video:
            return

        def work() -> None:
            temp = tempfile.mkdtemp(prefix="ffmpegtools_strip_")
            frames = []
            try:
                argv = ops.filmstrip_argv(item, self.tools(), temp)
                executor.run_quiet(argv)
                for name in sorted(os.listdir(temp)):
                    if name.endswith(".png"):
                        with Image.open(os.path.join(temp, name)) as image:
                            frames.append(image.convert("RGB").copy())
            except Exception as exc:
                self.log("warn", f"полоса кадров не построена: {exc}")
            finally:
                shutil.rmtree(temp, ignore_errors=True)
            self.events.put(("filmstrip", frames))

        threading.Thread(target=work, daemon=True).start()

    def redraw_preview(self) -> None:
        tab = self._current_tab()
        holder = getattr(tab, "preview_holder", None)
        widget = getattr(tab, "preview_label", None)
        if holder is not None and widget is not None and holder.winfo_exists():
            self._draw_preview(holder, widget)

    def _draw_preview(self, holder: tk.Frame, widget: tk.Label) -> None:
        if self.preview_source is None:
            widget.configure(image="", text="ПРЕДПРОСМОТР" if self.item is None else "нет кадра")
            return
        width = max(1, holder.winfo_width())
        height = max(1, holder.winfo_height())
        image = self.preview_source.copy()
        image.thumbnail((width, height))
        photo = ImageTk.PhotoImage(image)
        widget.configure(image=photo, text="")
        widget.image = photo

    # ---- запуск -------------------------------------------------------

    def start_run(self, tab: Tab) -> None:
        if self.item is None:
            messagebox.showwarning("Нет файла", "Сначала выберите файл.")
            return
        if self.worker and self.worker.is_alive():
            return
        try:
            plan = tab.build_plan()
        except (ValueError, OSError) as exc:
            messagebox.showwarning("Нельзя запустить", str(exc))
            return

        if plan.warnings:
            text = "\n".join("• " + w for w in plan.warnings)
            if not messagebox.askokcancel("Есть замечания", text + "\n\nЗапускать?"):
                return

        self.log("plan", plan.explain())
        for other in self.tabs:
            other.open_button.stop_glint()
        self.cancel_event = threading.Event()
        self.active_tab = tab
        tab.set_busy(True)
        tab.progress.set_split(len(plan.steps) == 2)
        tab.status.configure(text="работаю…", fg=COLORS["cyan"])
        tab.progress.set_value(0)

        item = self.item
        self.worker = threading.Thread(
            target=self._run_worker, args=(plan, item, tab), daemon=True,
        )
        self.worker.start()

    def _run_worker(self, plan: ops.Plan, item: Probe, tab: Tab) -> None:
        def on_log(line: str) -> None:
            self.events.put(("log", "dim", line))

        def on_progress(data: dict) -> None:
            self.events.put(("progress", data))

        def on_attempt(data: dict) -> None:
            self.events.put(("attempt", data))

        try:
            result = executor.execute(
                plan, item,
                on_log=on_log, on_progress=on_progress,
                on_attempt=on_attempt, cancel=self.cancel_event,
            )
            self.events.put(("done", result, plan, tab))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def cancel(self) -> None:
        if self.cancel_event:
            self.cancel_event.set()
            self.log("warn", "нажата отмена — останавливаю ffmpeg")
            for tab in self.tabs:
                tab.status.configure(text="отмена…", fg=COLORS["yellow"])

    def open_folder(self) -> None:
        path = self.last_out_dir or (os.path.dirname(self.item.path) if self.item else "")
        if path and os.path.isdir(path):
            os.startfile(path)

    # ---- очередь событий ----------------------------------------------

    def _drain(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                self._handle(event)
        except queue.Empty:
            pass
        self.root.after(60, self._drain)

    def _handle(self, event: tuple) -> None:
        kind = event[0]

        if kind == "file":
            self._apply_file(event[1])
        elif kind == "preview":
            _, token, image = event
            if token == self._preview_token:
                self.preview_source = image
                self.redraw_preview()
        elif kind == "filmstrip":
            self.tabs[3].set_frames(event[1])
        elif kind == "log":
            self.log(event[1], event[2])
        elif kind == "progress":
            data = event[1]
            percent = float(data.get("percent") or 0)
            speed = data.get("speed") or ""
            tab = getattr(self, "active_tab", None)
            if tab:
                tab.progress.set_value(percent)
                tab.status.configure(
                    text=f"{percent:.0f}%  {human_time(float(data.get('seconds') or 0))}  {speed}".strip(),
                    fg=COLORS["fg"],
                )
        elif kind == "attempt":
            data = event[1]
            self.log("plan", f"попытка {data['attempt']}: {data['width']} px, "
                             f"{data['fps']:g} fps, {data['colors']} цветов")
        elif kind == "done":
            _, result, plan, tab = event
            self._finish(result, plan, tab)
        elif kind == "error":
            self.log("error", str(event[1]))
            messagebox.showerror("Ошибка", str(event[1]))
            self._reset_tabs()

    def _current_tab(self) -> Tab | None:
        try:
            widget = self.root.nametowidget(self.notebook.select())
        except (KeyError, tk.TclError):
            return None
        return widget if isinstance(widget, Tab) else None

    def _finish(self, result, plan: ops.Plan, tab: Tab) -> None:
        tab.set_busy(False)
        if result.cancelled:
            tab.status.configure(text="отменено", fg=COLORS["yellow"])
            self.log("warn", "операция отменена")
            return
        if not result.ok:
            tab.status.configure(text="ошибка", fg=COLORS["red"])
            self.log("error", f"ffmpeg завершился с кодом {result.returncode}")
            messagebox.showerror("Не получилось",
                                 f"ffmpeg завершился с кодом {result.returncode}.\n"
                                 "Подробности — на вкладке «Лог».")
            return

        self.last_out_dir = os.path.dirname(result.out_path)
        tab.progress.set_value(100)
        tab.status.configure(text=f"готово · {human_size(result.size)}", fg=COLORS["green"])
        tab.open_button.configure(state="normal")
        tab.open_button.start_glint()

        self.log("ok", f"готово за {human_time(result.elapsed)}: {result.out_path} "
                       f"({human_size(result.size)})")
        for note in result.notes:
            self.log("plan", "· " + note)
        if plan.expected_bytes:
            self.log("dim", f"прогноз был {human_size(plan.expected_bytes)}")

    def _reset_tabs(self) -> None:
        for tab in self.tabs:
            tab.set_busy(False)
            tab.status.configure(text="", fg=COLORS["dim"])

    def _on_close(self) -> None:
        try:
            self.settings.geometry = self.root.geometry()
            block = getattr(self.tabs[0], "settings_block", None)
            self.settings.show_settings = bool(block and block._opened)
            self.settings.save()
        finally:
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main(initial_path: str | None = None) -> int:
    app = App()
    if initial_path:
        app.root.after(120, lambda: app.open_file(initial_path))
    app.run()
    return 0
