"""Исполнение плана: шаги подряд или подбор размера GIF итерациями.

Один и тот же код вызывают и командная строка, и окно. Модуль не знает,
куда выводить прогресс: он отдаёт данные через колбэки.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import ops
from . import presets as P
from .ffmpeg import CREATE_NO_WINDOW, Probe, Tools, human_size, run


@dataclass
class ExecResult:
    ok: bool = False
    cancelled: bool = False
    returncode: int = 0
    elapsed: float = 0.0
    out_path: str = ""
    size: int = 0
    attempts: int = 0
    notes: list[str] = field(default_factory=list)


def drop_empty(path: str) -> None:
    """Удаляет нулевой файл, оставшийся после неудачного запуска."""
    try:
        if os.path.exists(path) and os.path.getsize(path) == 0:
            os.remove(path)
    except OSError:
        pass


def drop_output(path: str, probe: Probe) -> None:
    """Удаляет недописанный результат: при отмене и ошибке он не нужен.

    Имя результата всегда новое (output_path проверяет совпадения), поэтому
    удалять безопасно; исходник не трогаем ни при каких условиях.
    """
    if os.path.abspath(path) == os.path.abspath(probe.path):
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def run_quiet(argv: list[str], timeout: int = 180) -> int:
    """Короткий запуск ffmpeg без лога: превью, полоса кадров, служебное."""
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=timeout,
        )
        return completed.returncode
    except (OSError, subprocess.TimeoutExpired):
        return -1


def _report(progress: Callable[[dict], None], data: dict) -> None:
    """Оставляет единую точку для будущих счётчиков прогресса."""
    progress(data)


def execute(
    plan: ops.Plan,
    probe: Probe,
    *,
    on_log: Callable[[str], None] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    on_attempt: Callable[[dict], None] | None = None,
    cancel: threading.Event | None = None,
) -> ExecResult:
    """Выполняет план. Для GIF с бюджетом — подбор, для остального — шаги."""
    if plan.kind == "gif_budget" and plan.gif is not None:
        return _execute_gif_budget(
            plan, probe,
            on_log=on_log, on_progress=on_progress, on_attempt=on_attempt,
            cancel=cancel,
        )

    started = time.monotonic()
    result = ExecResult(out_path=plan.out_path)
    total_steps = max(1, len(plan.steps))

    def step_progress(index: int) -> Callable[[dict], None] | None:
        """Переводит процент шага в общий: при двух проходах первый даёт 0–50%."""
        if on_progress is None:
            return None

        def handler(data: dict) -> None:
            payload = dict(data)
            local = max(0.0, min(100.0, float(payload.get("percent") or 0.0)))
            payload["percent"] = (index + local / 100.0) * 100.0 / total_steps
            payload["step"] = index + 1
            payload["steps"] = total_steps
            _report(on_progress, payload)

        return handler

    try:
        for index, step in enumerate(plan.steps):
            outcome = run(
                step.argv,
                duration=step.duration or probe.duration,
                on_log=on_log,
                on_progress=step_progress(index),
                cancel=cancel,
            )
            result.returncode = outcome.returncode
            if outcome.cancelled:
                result.cancelled = True
                drop_output(plan.out_path, probe)
                return result
            if outcome.returncode != 0:
                drop_output(plan.out_path, probe)
                return result
    finally:
        plan.cleanup()

    result.elapsed = time.monotonic() - started
    result.ok = os.path.exists(plan.out_path)
    if result.ok:
        result.size = os.path.getsize(plan.out_path)
    return result


# ----------------------------------------------------------------------
# GIF: кодируем, измеряем, уточняем
# ----------------------------------------------------------------------

def _execute_gif_budget(
    plan: ops.Plan,
    probe: Probe,
    *,
    on_log: Callable[[str], None] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    on_attempt: Callable[[dict], None] | None = None,
    cancel: threading.Event | None = None,
) -> ExecResult:
    params = plan.gif
    assert params is not None
    target = params.target_bytes or 0
    result = ExecResult(out_path=plan.out_path)

    # Файл уже легче цели — пережимать значит ухудшать картинку без пользы.
    if target and probe.size and probe.size <= target * 0.98:
        result.ok = True
        result.out_path = probe.path
        result.size = probe.size
        result.notes.append(
            f"файл уже меньше цели ({human_size(probe.size)} против "
            f"{human_size(target)}) — ничего не менялось"
        )
        return result

    width, fps = ops.gif_start_attempt(probe, params)
    colors = params.colors
    min_fps = P.GIF.min_fps

    temp_dir = tempfile.mkdtemp(prefix="ffmpegtools_gif_")
    started = time.monotonic()
    best: tuple[int, str] | None = None   # (размер, путь)
    attempt_no = 0

    def measure_progress(attempt: int) -> Callable[[dict], None]:
        base = on_progress or (lambda _data: None)

        def handler(data: dict) -> None:
            payload = dict(data)
            payload["attempt"] = attempt
            base(payload)

        return handler

    try:
        while attempt_no < max(1, params.max_tries):
            attempt_no += 1
            temp_out = os.path.join(temp_dir, f"try_{attempt_no}.gif")
            argv = _gif_argv_from_plan(plan, probe, width, fps, colors, params, temp_out)

            if callable(on_attempt):
                on_attempt({
                    "attempt": attempt_no,
                    "width": width,
                    "fps": fps,
                    "colors": colors,
                    "temp": temp_out,
                })

            outcome = run(
                argv,
                duration=probe.duration,
                on_log=on_log,
                on_progress=measure_progress(attempt_no),
                cancel=cancel,
            )
            if outcome.cancelled:
                result.cancelled = True
                result.returncode = 130
                return result
            if outcome.returncode != 0:
                result.returncode = outcome.returncode
                return result

            size = os.path.getsize(temp_out) if os.path.exists(temp_out) else 0
            result.attempts = attempt_no
            if best is None or size < best[0]:
                best = (size, temp_out)

            if target and size <= target:
                result.notes.append(
                    f"попытка {attempt_no}: {width} px, {fps:g} fps, "
                    f"{colors} цветов → {human_size(size)} — влезло"
                )
                break

            result.notes.append(
                f"попытка {attempt_no}: {width} px, {fps:g} fps, "
                f"{colors} цветов → {human_size(size)} — больше цели"
            )

            next_width, next_fps, next_colors = _shrink(
                width, fps, colors, size, target,
            )
            if (next_width, next_fps, next_colors) == (width, fps, colors):
                break
            width, fps, colors = next_width, next_fps, next_colors

        if best is None or not os.path.exists(best[1]):
            return result

        os.makedirs(os.path.dirname(os.path.abspath(plan.out_path)), exist_ok=True)
        shutil.move(best[1], plan.out_path)
        result.size = best[0]
        result.ok = True
        if target and best[0] > target:
            result.notes.append(
                f"цель {human_size(target)} недостижима: самый лёгкий вариант "
                f"{human_size(best[0])} при {params.max_tries} попытках"
            )
        return result
    finally:
        result.elapsed = time.monotonic() - started
        plan.cleanup()
        shutil.rmtree(temp_dir, ignore_errors=True)


def _gif_argv_from_plan(
    plan: ops.Plan, probe: Probe, width: int, fps: float,
    colors: int, params: ops.GifParams, out_path: str,
) -> list[str]:
    """Собирает команду, переиспользуя ffmpeg из первого шага плана."""
    ffmpeg = plan.steps[0].argv[0]
    return ops.gif_argv(
        probe, ops.Tools(ffmpeg=ffmpeg, ffprobe=""),
        width=width, fps=fps, colors=colors,
        dither=params.dither, out_path=out_path,
    )


def _shrink(
    width: int, fps: float, colors: int, size: int, target: int,
) -> tuple[int, float, int]:
    """Следующий вариант: сначала ширина, потом fps, потом палитра."""
    if not target or size <= 0:
        return (width, fps, colors)

    factor = (target / size) ** 0.5
    factor = min(factor, 0.92)      # гарантированный шаг вниз

    new_width = max(P.GIF_MIN_WIDTH, int(width * factor) // 2 * 2)
    if new_width < width:
        return (new_width, fps, colors)

    new_fps = max(P.GIF.min_fps, int(fps * factor) or fps - 1)
    if new_fps < fps:
        return (width, new_fps, colors)

    for option in P.GIF_COLORS:
        if option < colors:
            return (width, fps, option)

    return (width, fps, colors)
