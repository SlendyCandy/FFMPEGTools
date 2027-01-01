"""Опрос медиа и запуск ffmpeg с живым логом и прогрессом.

Модуль ничего не знает про интерфейс. Наружу отдаёт строки лога и словарь
прогресса через колбэки, поэтому одинаково используется из GUI и из --cli.
"""

from __future__ import annotations

import json
import os
import functools
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Callable

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ENCODING = "utf-8"


class FFmpegNotFound(RuntimeError):
    """ffmpeg или ffprobe не найдены."""


class ProbeError(RuntimeError):
    """ffprobe не смог прочитать файл."""


# ----------------------------------------------------------------------
# Поиск инструментов
# ----------------------------------------------------------------------

CANDIDATE_DIRS = (
    r"C:\ffmpeg\bin",
    r"C:\Program Files\ffmpeg\bin",
    r"C:\Program Files (x86)\ffmpeg\bin",
)


@dataclass(frozen=True)
class Tools:
    ffmpeg: str
    ffprobe: str


def find_tools(preferred_dir: str | None = None) -> Tools:
    """Ищет ffmpeg и ffprobe.

    Порядок: явно указанная папка -> PATH -> типовые места установки.
    """
    dirs: list[str] = []
    if preferred_dir:
        dirs.append(preferred_dir)
    dirs.extend(CANDIDATE_DIRS)

    def locate(name: str) -> str | None:
        on_path = shutil.which(name)
        if on_path:
            return on_path
        exe = name + (".exe" if os.name == "nt" else "")
        for directory in dirs:
            candidate = os.path.join(directory, exe)
            if os.path.isfile(candidate):
                return candidate
        return None

    ffmpeg = locate("ffmpeg")
    ffprobe = locate("ffprobe")

    if not ffmpeg or not ffprobe:
        missing = ", ".join(
            name for name, found in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not found
        )
        raise FFmpegNotFound(
            f"Не найдено: {missing}.\n"
            "Установите сборку ffmpeg (например, gyan.dev full) и добавьте папку bin в PATH, "
            "либо укажите путь к папке в настройках программы."
        )

    return Tools(ffmpeg=ffmpeg, ffprobe=ffprobe)


# ----------------------------------------------------------------------
# Проба
# ----------------------------------------------------------------------

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv", ".wmv", ".mpg"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".avif"}
ANIM_EXT = {".gif", ".webp", ".apng", ".png"}


@dataclass
class StreamInfo:
    index: int
    kind: str                      # video | audio | subtitle | other
    codec: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    nb_frames: int | None = None
    pix_fmt: str = ""
    bit_rate: int = 0
    channels: int = 0


@dataclass
class Probe:
    path: str
    size: int
    duration: float
    format_name: str
    streams: list[StreamInfo] = field(default_factory=list)
    rotation: int = 0

    # ---- удобные свойства -------------------------------------------

    @property
    def ext(self) -> str:
        return os.path.splitext(self.path)[1].lower()

    @property
    def video(self) -> StreamInfo | None:
        return next((s for s in self.streams if s.kind == "video"), None)

    @property
    def audio(self) -> StreamInfo | None:
        return next((s for s in self.streams if s.kind == "audio"), None)

    @property
    def has_video(self) -> bool:
        return self.video is not None

    @property
    def has_audio(self) -> bool:
        return self.audio is not None

    @property
    def rotated(self) -> bool:
        return abs(self.rotation) % 180 == 90

    @property
    def display_size(self) -> tuple[int, int]:
        """Размер кадра в том виде, в котором его показывает плеер.

        ffmpeg по умолчанию сам применяет поворот из метаданных, поэтому
        для scale нужно брать именно эти значения, а не сырые из потока.
        """
        video = self.video
        if video is None:
            return (0, 0)
        return (video.height, video.width) if self.rotated else (video.width, video.height)

    @property
    def fps(self) -> float:
        video = self.video
        return video.fps if video else 0.0

    @property
    def nb_frames(self) -> int | None:
        video = self.video
        return video.nb_frames if video else None

    @property
    def is_animated(self) -> bool:
        """Анимированное ли это (gif/webp/apng или видео)."""
        if self.format_name and any(tag in self.format_name for tag in ("gif", "webp", "apng")):
            return True
        frames = self.nb_frames
        return bool(frames and frames > 1)

    @property
    def is_still_image(self) -> bool:
        """Одна неподвижная картинка (не видео и не анимация)."""
        return self.ext in IMAGE_EXT and not self.is_animated and (self.nb_frames or 1) <= 1

    @property
    def label(self) -> str:
        """Короткое описание для интерфейса."""
        parts = [self.ext.lstrip(".") or "?"]
        if self.has_video:
            width, height = self.display_size
            parts.append(f"{width}×{height}")
            if self.fps and not self.is_still_image:
                parts.append(f"{self.fps:.2f} fps")
        if self.has_audio:
            parts.append("звук есть")
        if self.rotated:
            parts.append(f"поворот {self.rotation}°")
        return " · ".join(parts)


def _parse_rate(value: str | None) -> float:
    """'30000/1001' -> 29.97; '25' -> 25.0; прочее -> 0.0."""
    if not value or value in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            if float(den) == 0:
                return 0.0
            return float(Fraction(int(num), int(den)))
        return float(value)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _parse_int(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _stream_rotation(raw: dict) -> int:
    """Поворот из Display Matrix или из тега rotate."""
    for side in raw.get("side_data_list") or []:
        if "rotation" in side:
            try:
                return int(round(float(side["rotation"])))
            except (TypeError, ValueError):
                continue
    tags = raw.get("tags") or {}
    value = tags.get("rotate")
    if value is not None:
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            pass
    return 0


def probe(path: str, tools: Tools | None = None) -> Probe:
    """Читает метаданные файла одним вызовом ffprobe."""
    tools = tools or find_tools()
    command = [
        tools.ffprobe,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding=ENCODING,
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("ffprobe не ответил за 120 секунд.") from exc
    except FileNotFoundError as exc:
        raise FFmpegNotFound(f"ffprobe не найден: {tools.ffprobe}") from exc

    if result.returncode != 0:
        message = (result.stderr or "").strip() or "ffprobe завершился с ошибкой."
        raise ProbeError(message)

    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError("ffprobe вернул не JSON.") from exc

    fmt = data.get("format") or {}
    streams: list[StreamInfo] = []
    rotation = 0

    for raw in data.get("streams") or []:
        codec_type = raw.get("codec_type", "other")
        kind = codec_type if codec_type in ("video", "audio", "subtitle") else "other"
        info = StreamInfo(
            index=int(raw.get("index", 0)),
            kind=kind,
            codec=raw.get("codec_name") or "",
            width=int(raw.get("width") or 0),
            height=int(raw.get("height") or 0),
            fps=_parse_rate(raw.get("avg_frame_rate")) or _parse_rate(raw.get("r_frame_rate")),
            nb_frames=_parse_int(raw.get("nb_frames")),
            pix_fmt=raw.get("pix_fmt") or "",
            bit_rate=_parse_int(raw.get("bit_rate")) or 0,
            channels=int(raw.get("channels") or 0),
        )
        if kind == "video" and not rotation:
            rotation = _stream_rotation(raw)
        streams.append(info)

    duration = 0.0
    for source in (fmt.get("duration"), (data.get("streams") or [{}])[0].get("duration")):
        try:
            duration = float(source)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue

    size = 0
    try:
        size = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if not size:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0

    return Probe(
        path=path,
        size=size,
        duration=duration,
        format_name=fmt.get("format_name") or "",
        streams=streams,
        rotation=rotation,
    )


# ----------------------------------------------------------------------
# Запуск
# ----------------------------------------------------------------------

@dataclass
class RunResult:
    returncode: int
    cancelled: bool
    elapsed: float


def _kill_tree(process: subprocess.Popen) -> None:
    """Убивает ffmpeg вместе с дочерними процессами."""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
        )
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


def run(
    argv: list[str],
    *,
    duration: float = 0.0,
    on_log: Callable[[str], None] | None = None,
    on_progress: Callable[[dict], None] | None = None,
    cancel: threading.Event | None = None,
    cwd: str | None = None,
) -> RunResult:
    """Запускает ffmpeg и разбирает его вывод в реальном времени.

    stdout получает машиночитаемый прогресс (-progress pipe:1),
    stderr — человеческий лог. Потоки не смешиваются, поэтому процент
    не мешает тексту, а текст не ломает разбор.
    """
    started = time.monotonic()
    log = on_log or (lambda _line: None)
    progress = on_progress or (lambda _data: None)

    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding=ENCODING,
        errors="replace",
        bufsize=1,
        cwd=cwd,
        creationflags=CREATE_NO_WINDOW,
    )

    def read_log() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            text = line.rstrip("\r\n")
            if text:
                log(text)

    def read_progress() -> None:
        assert process.stdout is not None
        data: dict = {}
        for line in process.stdout:
            text = line.strip()
            if not text or "=" not in text:
                continue
            key, _, value = text.partition("=")
            data[key] = value
            if key != "progress":
                continue
            payload = dict(data)
            out_time = 0.0
            for name in ("out_time_us", "out_time_ms"):
                try:
                    out_time = float(payload.get(name) or 0) / 1_000_000
                    break
                except (TypeError, ValueError):
                    continue
            payload["seconds"] = max(0.0, out_time)
            payload["percent"] = (
                max(0.0, min(100.0, out_time / duration * 100.0)) if duration > 0 else 0.0
            )
            payload["done"] = payload.get("progress") == "end"
            progress(payload)
            data.clear()

    readers = [
        threading.Thread(target=read_log, daemon=True),
        threading.Thread(target=read_progress, daemon=True),
    ]
    for thread in readers:
        thread.start()

    cancelled = False
    while process.poll() is None:
        if cancel is not None and cancel.is_set():
            _kill_tree(process)
            cancelled = True
            break
        time.sleep(0.1)

    for thread in readers:
        thread.join(timeout=5)

    return RunResult(
        returncode=process.returncode if process.returncode is not None else -1,
        cancelled=cancelled,
        elapsed=time.monotonic() - started,
    )


# ----------------------------------------------------------------------
# Проверка аппаратного кодирования
# ----------------------------------------------------------------------

@functools.lru_cache(maxsize=8)
def nvenc_check(ffmpeg_path: str) -> tuple[bool, str]:
    """Может ли этот ffmpeg кодировать через видеокарту.

    Сборка ffmpeg 9.0 требует NVENC API 13.1 (драйвер NVIDIA 610.00+), а
    установленный драйвер может быть старше — тогда любой запуск падает уже
    после старта. Проверка стоит ~0.3 с и кэшируется, зато план не обещает
    то, что физически не запустится.

    Возвращает (доступно, причина отказа).
    """
    command = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "nullsrc=s=256x144:d=0.2",
        "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", os.devnull,
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding=ENCODING,
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (False, f"проверка не удалась: {exc}")

    if result.returncode == 0:
        return (True, "")

    text = (result.stderr or "").strip()
    if "Driver does not support the required nvenc API version" in text:
        required = _first_match(text, r"minimum required Nvidia driver is ([\d.]+)")
        suffix = f" — нужен драйвер NVIDIA {required} или новее" if required else ""
        return (False, "драйвер NVIDIA старее требуемого" + suffix)
    if "Cannot load" in text or "not found" in text.lower():
        return (False, "кодировщик h264_nvenc не найден в сборке ffmpeg")
    if "No NVENC capable devices found" in text or "no capable devices" in text.lower():
        return (False, "подходящая видеокарта не найдена")

    detail = text.splitlines()[0] if text else f"код возврата {result.returncode}"
    return (False, detail)


def _first_match(text: str, pattern: str) -> str:
    match = re.search(pattern, text)
    return match.group(1) if match else ""


# ----------------------------------------------------------------------
# Мелкие помощники
# ----------------------------------------------------------------------

def human_size(value: int | float | None) -> str:
    """Размер в десятичных единицах: 20 000 000 Б -> «20.0 МБ».

    Десятичные, а не двоичные: цели по весу задаются в мегабайтах (20 MB), и
    подпись обязана совпадать с числом, иначе получается «пишем 20, а в окне
    19.1» — ровно тот дефект, из-за которого всё это переделывается.
    """
    if not value or value <= 0:
        return "—"
    size = float(value)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1000 or unit == "ГБ":
            return f"{size:.1f} {unit}" if unit != "Б" else f"{int(size)} Б"
        size /= 1000
    return f"{size:.1f} ГБ"


def human_time(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "—"
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
