"""Операции: расчёт плана и построение команд ffmpeg.

Каждая операция — чистая функция: проба + параметры -> план (список команд
и объяснение). Ни одна не запускает процессы, поэтому математику можно
проверять без кодирования.
"""

from __future__ import annotations

import math
import os
import subprocess
import tempfile
from dataclasses import dataclass, field

from . import presets as P
from .ffmpeg import CREATE_NO_WINDOW, Probe, Tools, human_size, human_time, nvenc_check

# Форматы, которые вкладка «Изображения» берёт на себя.
IMAGE_EXT_LOWER = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".gif"}


# ----------------------------------------------------------------------
# Модель плана
# ----------------------------------------------------------------------

@dataclass
class Step:
    argv: list[str]
    label: str
    duration: float = 0.0


@dataclass
class Plan:
    op: str
    out_path: str
    steps: list[Step] = field(default_factory=list)
    expected_bytes: int | None = None
    out_size: tuple[int, int] | None = None
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    temp_dir: str | None = None
    # "steps" — обычная последовательность; "gif_budget" — подбор размера GIF
    # итерациями: размер готового GIF нельзя предсказать, его можно только измерить.
    kind: str = "steps"
    gif: "GifParams | None" = None

    @property
    def duration(self) -> float:
        return max((step.duration for step in self.steps), default=0.0)

    def explain(self) -> str:
        lines = [f"Операция: {self.op}", f"Результат: {self.out_path}"]
        lines.extend(f"  · {note}" for note in self.notes)
        lines.extend(f"  ! {warning}" for warning in self.warnings)
        if self.expected_bytes:
            lines.append(f"  ожидаемый размер: {human_size(self.expected_bytes)}")
        if self.steps:
            lines.append(f"  шагов: {len(self.steps)}")
            for index, step in enumerate(self.steps, 1):
                lines.append(f"  [{index}] {step.label}")
                lines.append("      " + " ".join(_quote(part) for part in step.argv))
        return "\n".join(lines)

    def cleanup(self) -> None:
        """Удаляет временные файлы операции."""
        if not self.temp_dir:
            return
        try:
            for name in os.listdir(self.temp_dir):
                try:
                    os.remove(os.path.join(self.temp_dir, name))
                except OSError:
                    pass
            os.rmdir(self.temp_dir)
        except OSError:
            pass


def _quote(part: str) -> str:
    return f'"{part}"' if " " in part else part


# ----------------------------------------------------------------------
# Пути результата
# ----------------------------------------------------------------------

def output_path(source: str, suffix: str, ext: str, out_dir: str | None = None) -> str:
    """<папка>/<имя><суффикс>.<ext>, с _1, _2 при совпадении."""
    folder = out_dir or os.path.dirname(os.path.abspath(source))
    if out_dir:
        # Папку результата создаём сами: иначе ffmpeg падает уже после
        # первого прохода двухпроходного кодирования.
        os.makedirs(folder, exist_ok=True)
    stem = os.path.splitext(os.path.basename(source))[0]
    candidate = os.path.join(folder, f"{stem}{suffix}{ext}")
    index = 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{stem}{suffix}_{index}{ext}")
        index += 1
    return candidate


# ----------------------------------------------------------------------
# Геометрия
# ----------------------------------------------------------------------

def _even(value: float) -> int:
    result = int(round(value))
    if result % 2:
        result += 1
    return max(2, result)


def fit_size(
    width: int,
    height: int,
    *,
    max_pixels: float | None = None,
    max_side: int | None = None,
    even: bool = True,
) -> tuple[int, int]:
    """Уменьшает кадр под ограничение пикселей и/или стороны.

    Никогда не увеличивает. Короткую сторону не опускает ниже MIN_SHORT_SIDE,
    если исходник её больше.

    even=True — округление до чётных (требование видео). Для картинок even=False:
    иначе ограничение «849 px» превращается в 850, то есть в нарушение лимита.
    """
    if width <= 0 or height <= 0:
        return (0, 0)

    target_w = float(width)
    target_h = float(height)

    if max_pixels and max_pixels > 0:
        scale = math.sqrt(max_pixels / (width * height))
        if scale < 1:
            target_w = width * scale
            target_h = height * scale

    if max_side and max(target_w, target_h) > max_side:
        scale = max_side / max(target_w, target_h)
        target_w *= scale
        target_h *= scale

    short_original = min(width, height)
    if short_original > P.MIN_SHORT_SIDE:
        short_now = min(target_w, target_h)
        if short_now < P.MIN_SHORT_SIDE:
            factor = P.MIN_SHORT_SIDE / short_now
            target_w *= factor
            target_h *= factor

    # не увеличиваем выше исходника
    target_w = min(target_w, float(width))
    target_h = min(target_h, float(height))

    if even:
        return (_even(target_w), _even(target_h))
    return (max(1, int(round(target_w))), max(1, int(round(target_h))))


# ----------------------------------------------------------------------
# Сжатие (вкладка 3)
# ----------------------------------------------------------------------

@dataclass
class CompressParams:
    target_bytes: int | None = None
    encoder_id: str = P.DEFAULT_ENCODER_ID
    audio_kbps: int | None = None      # None = по умолчанию
    container_id: str | None = None    # None = как у входа
    max_side: int | None = None        # ограничение разрешения
    width: int | None = None           # точная ширина (своё разрешение)
    height: int | None = None          # точная высота (своё разрешение)
    crf: int = 20                      # если цели по размеру нет
    no_upscale: bool = True
    out_dir: str | None = None
    suffix: str | None = None


def _pick_container(probe: Probe, container_id: str | None) -> P.Container:
    if container_id and container_id in P.CONTAINERS:
        return P.CONTAINERS[container_id]
    return P.container_by_ext(probe.ext) or P.CONTAINERS[P.DEFAULT_CONTAINER_ID]


def plan_compress(probe: Probe, tools: Tools, params: CompressParams) -> Plan:
    """Сжатие до целевого размера и/или разрешения."""
    container = _pick_container(probe, params.container_id)

    # GIF-выход — отдельный движок: размер нельзя посчитать, только измерить.
    # Это касается и gif-входа, и «видео → gif под бюджет» (video2gif.bat).
    if probe.ext == ".gif" or container.id == "gif":
        if not params.target_bytes:
            raise ValueError(
                "Для GIF нужна цель по весу: без неё это не сжатие, а смена "
                "формата — используйте вкладку «Видео»."
            )
        return plan_gif_budget(
            probe,
            tools,
            GifParams(
                target_bytes=params.target_bytes,
                width=params.width or params.max_side or P.GIF.width,
                out_dir=params.out_dir,
            ),
        )

    video = probe.video
    if video is None:
        raise ValueError("В файле нет видеопотока — сжимать нечего.")

    encoder = P.encoder_by_id(params.encoder_id)
    if container.id == "webm" and encoder.id not in ("vp9",):
        encoder = P.encoder_by_id("vp9")
    if container.id in ("mp4", "mov") and encoder.id == "vp9":
        encoder = P.encoder_by_id("x264")

    has_audio = probe.has_audio
    audio_kbps = 0
    if has_audio:
        audio_kbps = params.audio_kbps if params.audio_kbps is not None else P.DEFAULT_AUDIO_KBPS
        audio_kbps = max(0, min(audio_kbps, P.MAX_AUDIO_KBPS))

    duration = probe.duration
    notes: list[str] = []
    warnings: list[str] = []

    if encoder.id == "nvenc":
        available, reason = nvenc_check(tools.ffmpeg)
        if not available:
            warnings.append(f"видеокарта недоступна ({reason}) — кодирую процессором")
            encoder = P.encoder_by_id("x264")
            if container.id == "webm":
                encoder = P.encoder_by_id("vp9")

    width, height = probe.display_size
    notes.append(
        f"вход: {os.path.basename(probe.path)} · {width}×{height} · "
        f"{probe.fps:.2f} fps · {human_size(probe.size)} · {human_time(duration)}"
        + (" · звук есть" if has_audio else " · без звука")
        + (f" · поворот {probe.rotation}°" if probe.rotation else "")
    )

    min_bytes = int((P.MIN_VIDEO_KBPS + audio_kbps) * 1000 * duration / 8) if duration else 0
    target = params.target_bytes
    video_kbps: int | None = None
    expected: int | None = None
    use_two_pass = False

    if target:
        notes.append(
            f"цель: {human_size(target)} ({target:,} Б)".replace(",", " ")
        )
        if probe.size and probe.size <= target * 0.98:
            notes.append(
                "файл уже меньше цели — раздувать не будем, кодируем по качеству"
            )
            target = None
        elif min_bytes and min_bytes > target:
            warnings.append(
                f"цель недостижима: даже на минимальном битрейте выйдет "
                f"около {human_size(min_bytes)}"
            )

    if target and duration > 0:
        budget_bits = target * 8 * P.BUDGET_FACTOR
        total_kbps = budget_bits / duration / 1000
        video_kbps = max(P.MIN_VIDEO_KBPS, int(total_kbps - audio_kbps))
        expected = int((video_kbps + audio_kbps) * 1000 * duration / 8)
        notes.append(
            f"битрейт: видео {video_kbps} кбит/с + звук {audio_kbps} кбит/с "
            f"(бюджет {total_kbps:.0f} кбит/с)"
        )
    else:
        notes.append(f"режим качества: CRF {params.crf}, размер не задан")

    max_pixels = None
    if video_kbps:
        max_pixels = video_kbps * 1000 / (max(probe.fps, 1.0) * P.BITS_PER_PIXEL)

    if params.width and params.height:
        # Своё разрешение: ровно как вписал пользователь, даже с увеличением.
        new_w, new_h = _even(params.width), _even(params.height)
    else:
        new_w, new_h = fit_size(
            width, height,
            max_pixels=max_pixels,
            max_side=params.max_side,
        )
    if (new_w, new_h) != (width, height):
        notes.append(f"кадр: {width}×{height} → {new_w}×{new_h}")
    else:
        notes.append(f"кадр: {width}×{height} (без изменений)")

    out_path = output_path(
        probe.path,
        params.suffix or _size_suffix(target),
        container.ext,
        params.out_dir,
    )

    temp_dir = None
    if video_kbps and encoder.id not in ("nvenc",):
        use_two_pass = True
        temp_dir = tempfile.mkdtemp(prefix="ffmpegtools_pass_")

    common = [tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
              "-loglevel", "info", "-progress", "pipe:1", "-i", probe.path]

    vf = None
    if (new_w, new_h) != (width, height):
        vf = f"scale={new_w}:{new_h}:flags=lanczos"

    audio_args = (
        ["-c:a", encoder.audio, "-b:a", f"{audio_kbps}k"]
        if has_audio and audio_kbps
        else ["-an"]
    )
    tail: list[str] = []
    if container.id in ("mp4", "mov"):
        tail += ["-movflags", "+faststart"]
    if encoder.id == "x264" or encoder.id == "x265":
        tail += ["-pix_fmt", "yuv420p", "-preset", "medium"]

    steps: list[Step] = []
    if use_two_pass:
        passlog = os.path.join(temp_dir, "pass")
        video_args = ["-c:v", encoder.video, "-b:v", f"{video_kbps}k",
                      "-pass", "1", "-passlogfile", passlog, "-an"]
        first = common + video_args + (["-vf", vf] if vf else []) + ["-f", "null", os.devnull]
        steps.append(Step(first, "проход 1/2: измерение", duration))

        video_args2 = ["-c:v", encoder.video, "-b:v", f"{video_kbps}k",
                       "-pass", "2", "-passlogfile", passlog]
        second = common + video_args2 + (["-vf", vf] if vf else []) + audio_args + tail + [out_path]
        steps.append(Step(second, "проход 2/2: кодирование", duration))
    else:
        if encoder.id == "nvenc" and video_kbps:
            # Потолок обязателен: чистый VBR на тестовом клипе дал 565 КБ при
            # цели 500 КБ. С -maxrate пик ограничен; на простом материале файл
            # выходит меньше цели — это нормально.
            video_args = ["-c:v", encoder.video, "-rc", "vbr",
                          "-b:v", f"{video_kbps}k",
                          "-maxrate", f"{video_kbps}k",
                          "-bufsize", f"{video_kbps * 2}k",
                          "-preset", "p5"]
            warnings.append(
                "видеокарта: битрейт ограничен сверху, но на сложном материале "
                "размер может отклониться до 10%"
            )
        else:
            if encoder.id == "nvenc":
                # У nvenc нет -crf: постоянное качество задаётся -cq, а битрейт
                # нужно снять в 0, иначе он подмешивается к качеству.
                video_args = ["-c:v", encoder.video, "-rc", "vbr",
                              "-cq", str(params.crf), "-b:v", "0", "-preset", "p5"]
            else:
                video_args = ["-c:v", encoder.video, "-crf", str(params.crf)]
        command = common + video_args + (["-vf", vf] if vf else []) + audio_args + tail + [out_path]
        steps.append(Step(command, "кодирование", duration))

    if expected is None:
        expected = None

    return Plan(
        op="сжатие",
        out_path=out_path,
        steps=steps,
        expected_bytes=expected,
        out_size=(new_w, new_h),
        notes=notes,
        warnings=warnings,
        temp_dir=temp_dir,
    )


def _size_suffix(target_bytes: int | None) -> str:
    """Суффикс имени по действующей цели: _20mb, _500kb, _compressed."""
    if not target_bytes:
        return "_compressed"
    megabytes = target_bytes / 1_000_000
    if megabytes >= 0.95:
        rounded = round(megabytes)
        text = f"{rounded:d}" if abs(megabytes - rounded) < 0.05 else f"{megabytes:.1f}"
        return f"_{text}mb"
    # Меньше мегабайта — подписывать «_0mb» бессмысленно.
    return f"_{round(target_bytes / 1000):d}kb"


# ----------------------------------------------------------------------
# Изображения (вкладка 1)
# ----------------------------------------------------------------------

@dataclass
class ImageParams:
    format_id: str = "png"
    max_side: int | None = None
    quality: int = 90          # для webp/jpeg, 0..100
    keep_animation: bool = False   # Q4: по умолчанию берём первый кадр
    preset_id: str | None = None   # "png849" — пресет из 849png.bat
    out_dir: str | None = None


def image_format_by_id(format_id: str) -> P.ImageFormat:
    for fmt in P.IMAGE_FORMATS:
        if fmt.id == format_id:
            return fmt
    return P.IMAGE_FORMATS[0]


def plan_images(probe: Probe, tools: Tools, params: ImageParams) -> Plan:
    """Смена формата: картинка, анимация или видео → картинка/анимация.

    Никакого деления «это только для картинок»: ffmpeg умеет png → gif,
    видео → кадр и gif → png. Ограничение одно — у входа есть видеопоток.
    """
    if probe.video is None:
        raise ValueError("В файле нет видеопотока — переформатировать нечего.")

    fmt = image_format_by_id(params.format_id)
    max_side = params.max_side
    suffix = "_converted"
    if params.preset_id == "png849":
        fmt = image_format_by_id("png")
        max_side = P.PNG_MAX_SIDE
        suffix = f"_{P.PNG_MAX_SIDE}"

    notes: list[str] = []
    warnings: list[str] = []

    width, height = probe.display_size
    notes.append(
        f"вход: {os.path.basename(probe.path)} · {width}×{height} · "
        f"{human_size(probe.size)} · {probe.video.codec}"
    )
    notes.append(f"формат результата: {fmt.label}")

    animated_source = probe.is_animated
    animated_out = animated_source and params.keep_animation and fmt.supports_animation

    if animated_source and not params.keep_animation:
        warnings.append(
            "источник анимированный — будет сохранён только первый кадр "
            "(включите «сохранить анимацию», если нужна анимация)"
        )
    elif animated_source and params.keep_animation and not fmt.supports_animation:
        warnings.append(f"{fmt.label} не хранит анимацию — будет сохранён первый кадр.")

    scale = None
    if max_side:
        new_w, new_h = fit_size(width, height, max_side=max_side, even=False)
        if (new_w, new_h) != (width, height):
            scale = f"scale={new_w}:{new_h}:flags=lanczos"
            notes.append(f"кадр: {width}×{height} → {new_w}×{new_h}")
        else:
            notes.append(f"кадр: {width}×{height} (меньше {max_side} px, не трогаю)")

    args: list[str] = []
    filters: list[str] = []
    still_out = not animated_out

    if fmt.id == "gif":
        if animated_out:
            graph = (scale + "," if scale else "") + (
                "split[a][b];[a]palettegen=stats_mode=diff[p];"
                f"[b][p]paletteuse=dither={P.GIF.dither}"
            )
            filters += ["-filter_complex", graph, "-loop", str(P.GIF.loop)]
        else:
            args += ["-c:v", "gif"]
            if scale:
                filters += ["-vf", scale]
    else:
        if scale:
            filters += ["-vf", scale]
        if fmt.id == "png":
            args += ["-c:v", "apng" if animated_out else "png", "-pred", P.IMAGES.png_pred]
            if animated_out:
                args += ["-plays", "0", "-f", "apng"]
        elif fmt.id == "webp":
            args += ["-c:v", "libwebp_anim" if animated_out else "libwebp",
                     "-quality", str(params.quality)]
            if animated_out:
                args += ["-loop", "0"]
        elif fmt.id == "jpg":
            # mjpeg: 2 — лучшее качество, 31 — худшее
            q = max(2, min(31, 31 - round(params.quality / 100 * 29)))
            args += ["-c:v", "mjpeg", "-q:v", str(q)]
        elif fmt.id == "bmp":
            args += ["-c:v", "bmp"]
        else:
            raise ValueError(f"Неизвестный формат: {fmt.id}")

    if still_out and (animated_source or not probe.is_still_image):
        filters += ["-frames:v", "1"]
        notes.append("кадр: беру первый")

    out_path = output_path(probe.path, suffix, fmt.ext, params.out_dir)

    command = [tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
               "-loglevel", "info", "-progress", "pipe:1", "-i", probe.path]
    command += filters + args + [out_path]

    if animated_out:
        notes.append("анимация сохраняется")

    return Plan(op="изображения", out_path=out_path,
                steps=[Step(command, f"→ {fmt.label}", probe.duration)],
                notes=notes, warnings=warnings)


# ----------------------------------------------------------------------
# Обрезка кадров (вкладка 4)
# ----------------------------------------------------------------------

@dataclass
class TrimParams:
    cut_start: int = 0          # сколько кадров убрать с начала
    cut_end: int = 0            # сколько кадров убрать с конца
    segment: tuple[int, int] | None = None   # вырезать кусок [start, end) вместо краёв
    out_dir: str | None = None
    crf: int = P.TRIM.crf


def frame_count(probe: Probe) -> int | None:
    """Сколько всего кадров, если это можно узнать без полного декода."""
    frames = probe.nb_frames
    if frames:
        return frames
    if probe.duration and probe.fps:
        return int(round(probe.duration * probe.fps))
    return None


# Метки времени кадров читаются по всему файлу, поэтому для одного и того же
# файла считаются один раз и переиспользуются (в т.ч. из фонового прогрева).
_FRAME_TIMES_CACHE: dict[tuple, list[float]] = {}


def _frame_times_key(probe: Probe) -> tuple:
    try:
        stat = os.stat(probe.path)
        return (os.path.abspath(probe.path), stat.st_size, stat.st_mtime_ns)
    except OSError:
        return (os.path.abspath(probe.path), probe.size, 0)


def frame_times(tools: Tools, probe: Probe) -> list[float]:
    """Метки времени кадров — чтобы звук резался по тем же границам, что видео.

    Результат кэшируется по файлу (путь, размер, время изменения).
    """
    key = _frame_times_key(probe)
    cached = _FRAME_TIMES_CACHE.get(key)
    if cached is not None:
        return cached

    argv = [
        tools.ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "frame=best_effort_timestamp_time",
        "-of", "csv=p=0", probe.path,
    ]
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=180,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    times: list[float] = []
    for line in (completed.stdout or "").splitlines():
        try:
            times.append(float(line.strip().rstrip(",")))
        except ValueError:
            continue
    if completed.returncode == 0:
        _FRAME_TIMES_CACHE[key] = times
    return times


def plan_trim(probe: Probe, tools: Tools, params: TrimParams,
              *, resolve_audio: bool = True) -> Plan:
    """Убирает кадры с начала и с конца, звук сохраняется.

    По умолчанию режутся края (`cut_start` / `cut_end`); `segment` — прежний
    режим «вырезать кусок», оставлен для CLI.
    """
    if probe.video is None:
        raise ValueError("В файле нет видео — обрезать нечего.")
    if probe.is_still_image:
        raise ValueError("В картинке один кадр — обрезать нечего.")

    fps = probe.fps or 25.0
    total = frame_count(probe)
    if not total:
        raise ValueError("Не удалось посчитать кадры — обрезка по кадрам невозможна.")

    if params.segment:
        start = max(0, int(params.segment[0]))
        end = min(total, int(params.segment[1]))
    else:
        start = max(0, int(params.cut_start))
        end = total - max(0, int(params.cut_end))

    if start >= total:
        raise ValueError(f"Кадров всего {total} — с начала убирается больше, чем есть.")
    if end <= start:
        raise ValueError("Обрезать нечего: с начала и с конца убираются все кадры.")

    notes: list[str] = []
    warnings: list[str] = []

    notes.append(
        f"вход: {os.path.basename(probe.path)} · {probe.display_size[0]}×{probe.display_size[1]} · "
        f"{fps:.2f} fps · {human_size(probe.size)}"
    )
    notes.append(
        f"убираю с начала {start}, с конца {total - end}; "
        f"остаются кадры {start}…{end - 1} ({(end - start) / fps:.2f} с)"
    )

    # Звук режется по времени тех же кадров, а не отбрасывается.
    with_audio = probe.has_audio
    t_start, t_end = start / fps, end / fps
    # resolve_audio=False — для лёгкого прогноза в интерфейсе: не запускаем
    # ffprobe по всем кадрам, границы звука считаем по fps.
    if with_audio and (start > 0 or end < total) and resolve_audio:
        times = frame_times(tools, probe)
        if len(times) >= end and end > 0:
            t_start = times[start]
            t_end = times[end] if end < len(times) else (probe.duration or t_end)
    if with_audio:
        notes.append(f"звук сохраняется, границы {t_start:.3f}…{t_end:.3f} с")

    gif_out = probe.ext == ".gif"
    if gif_out:
        graph = (
            f"[0:v:0]trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS,"
            "split[a][b];[a]palettegen=stats_mode=diff[p];"
            f"[b][p]paletteuse=dither={P.GIF.dither}[v]"
        )
        maps = ["-map", "[v]"]
        args = ["-loop", str(P.GIF.loop)]
        ext = ".gif"
        if with_audio:
            warnings.append("GIF не хранит звук — дорожка будет отброшена")
    else:
        container = P.container_by_ext(probe.ext) or P.CONTAINERS[P.DEFAULT_CONTAINER_ID]
        graph = f"[0:v:0]trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS[v]"
        maps = ["-map", "[v]"]
        if with_audio:
            graph += (
                f";[0:a:0]atrim=start={t_start:.6f}:end={t_end:.6f},"
                "asetpts=PTS-STARTPTS[a]"
            )
            maps += ["-map", "[a]"]
        if container.id == "webm":
            # В WebM нельзя H.264: только VP8/VP9/AV1.
            args = ["-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-pix_fmt", "yuv420p"]
            if with_audio:
                args += ["-c:a", "libopus", "-b:a", "128k"]
        else:
            args = ["-c:v", "libx264", "-crf", str(params.crf), "-pix_fmt", "yuv420p",
                    "-preset", "medium"]
            if with_audio:
                args += ["-c:a", "aac", "-b:a", "192k"]
        if container.id in ("mp4", "mov"):
            args += ["-movflags", "+faststart"]
        args += ["-fps_mode", "passthrough", "-shortest"] if with_audio else ["-fps_mode", "passthrough"]
        ext = container.ext

    suffix = "_trimmed"
    out_path = output_path(probe.path, suffix, ext, params.out_dir)

    command = [tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
               "-loglevel", "info", "-progress", "pipe:1", "-i", probe.path,
               "-filter_complex", graph] + maps + args + [out_path]

    notes.append(f"частота кадров результата: {fps:.2f}")

    return Plan(op="обрезка", out_path=out_path,
                steps=[Step(command, "обрезка по кадрам", probe.duration)],
                notes=notes, warnings=warnings)


def filmstrip_argv(
    probe: Probe, tools: Tools, out_dir: str,
    count: int = P.TRIM.filmstrip_frames,
    height: int = P.TRIM.filmstrip_height,
) -> list[str]:
    """Команда, которая раскладывает полосу кадров в PNG-файлы.

    Интерфейс показывает их подряд; шаг между кадрами = total // count,
    поэтому номер кадра на полосе вычисляется без второй пробы.
    """
    total = frame_count(probe) or count
    step = max(1, total // count)
    vf = (
        f"select='not(mod(n\\,{step}))',"
        f"scale=-2:{height}:flags=bilinear"
    )
    return [
        tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
        "-loglevel", "error", "-i", probe.path,
        "-vf", vf, "-fps_mode", "vfr", "-frames:v", str(count),
        os.path.join(out_dir, "strip_%03d.png"),
    ]


# ----------------------------------------------------------------------
# GIF с бюджетом (вкладка 3, если вход или выход — GIF)
# ----------------------------------------------------------------------

@dataclass
class GifParams:
    target_bytes: int | None = None
    width: int = P.GIF.width
    fps_cap: int = P.GIF.fps_cap
    colors: int = P.GIF.colors
    dither: str = P.GIF.dither
    max_tries: int = P.GIF.max_tries
    out_dir: str | None = None


def gif_argv(
    probe: Probe, tools: Tools, *, width: int, fps: float,
    colors: int, dither: str, out_path: str,
) -> list[str]:
    """Команда кодирования GIF с палитрой (дефолты из ffmpeg_gif.bat)."""
    vf = (
        f"fps={fps:g},scale={width}:-2:flags=lanczos,"
        f"split[a][b];[a]palettegen=max_colors={colors}:stats_mode=diff[p];"
        f"[b][p]paletteuse=dither={dither}"
    )
    return [
        tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
        "-loglevel", "error", "-progress", "pipe:1",
        "-i", probe.path, "-vf", vf, "-loop", str(P.GIF.loop), out_path,
    ]


def gif_start_attempt(probe: Probe, params: GifParams) -> tuple[int, float]:
    """Первый вариант ширины и fps.

    Ширина — запрошенная (потолок), а не оценка по весу: пресет «850 px /
    2 MB» должен сначала попробовать 850 px, и только потом уменьшать кадр.
    Размер готового GIF всё равно определяется замером.
    """
    width, height = probe.display_size
    fps = min(probe.fps or params.fps_cap, params.fps_cap) or params.fps_cap
    start_width = min(width, params.width)
    start_width = max(P.GIF_MIN_WIDTH, start_width)
    return (int(start_width), fps)


def plan_gif_budget(probe: Probe, tools: Tools, params: GifParams) -> Plan:
    """GIF под целевой вес: подбор ширины, fps и числа цветов итерациями."""
    if probe.video is None:
        raise ValueError("В файле нет видеопотока — GIF не из чего делать.")

    width, height = probe.display_size
    fps_start = min(probe.fps or params.fps_cap, params.fps_cap) or params.fps_cap
    start_width, _ = gif_start_attempt(probe, params)

    out_path = output_path(probe.path, "_lighter", ".gif", params.out_dir)

    notes = [
        f"вход: {os.path.basename(probe.path)} · {width}×{height} · "
        f"{probe.fps:.2f} fps · {human_size(probe.size)} · {human_time(probe.duration)}",
        f"цель: {human_size(params.target_bytes)}",
        f"старт: {start_width} px, {fps_start:g} fps, {params.colors} цветов",
        "размер GIF не считается формулой — будет кодирование, замер и уточнение "
        f"параметров, до {params.max_tries} попыток",
        "если цель недостижима, останется самый лёгкий вариант из полученных",
    ]
    warnings: list[str] = []
    if probe.has_audio:
        warnings.append("GIF не хранит звук — дорожка будет отброшена")
    if probe.size and params.target_bytes and probe.size <= params.target_bytes * 0.98:
        warnings.append("файл уже меньше цели — сжимать нечего")

    first = gif_argv(
        probe, tools, width=start_width, fps=fps_start,
        colors=params.colors, dither=params.dither, out_path=out_path,
    )

    return Plan(
        op="gif с бюджетом",
        out_path=out_path,
        steps=[Step(first, "попытка 1", probe.duration)],
        notes=notes,
        warnings=warnings,
        kind="gif_budget",
        gif=params,
    )


# ----------------------------------------------------------------------
# Видео (вкладка 2)
# ----------------------------------------------------------------------

@dataclass
class ConvertParams:
    preset_id: str = P.DEFAULT_CONVERT_PRESET_ID
    max_side: int | None = None
    copy_if_possible: bool = True
    gif_width: int = P.GIF.width
    gif_fps_cap: int = P.GIF.fps_cap
    gif_colors: int = P.GIF.colors
    gif_dither: str = P.GIF.dither
    out_dir: str | None = None


def plan_convert(probe: Probe, tools: Tools, params: ConvertParams) -> Plan:
    """Смена формата без цели по размеру."""
    if probe.video is None and not probe.has_audio:
        raise ValueError("В файле нет ни видео, ни звука.")

    preset = P.convert_preset_by_id(params.preset_id)
    container = P.CONTAINERS[preset.container]
    notes: list[str] = []
    warnings: list[str] = []

    width, height = probe.display_size
    notes.append(
        f"вход: {os.path.basename(probe.path)} · "
        + (f"{width}×{height} · {probe.fps:.2f} fps · " if probe.has_video else "")
        + f"{human_size(probe.size)}"
        + (f" · {human_time(probe.duration)}" if probe.duration else "")
    )
    notes.append(f"пресет: {preset.label}")

    still_input = probe.is_still_image
    input_args = ["-i", probe.path]
    if still_input and container.id != "gif":
        # Одна картинка в видео-контейнере: 5 секунд, 30 fps — иначе получится
        # видео из одного кадра, которое ничем не открыть.
        input_args = ["-loop", "1", "-framerate", "30", "-i", probe.path]
        notes.append("картинка → видео: 5 секунд, 30 fps")

    out_path = output_path(probe.path, "_converted", container.ext, params.out_dir)

    if container.id == "gif":
        if not probe.has_video:
            raise ValueError("Для GIF нужен видеопоток.")
        fps = min(probe.fps or params.gif_fps_cap, params.gif_fps_cap) or params.gif_fps_cap
        vf = (
            f"fps={fps:g},scale={params.gif_width}:-2:flags=lanczos,"
            f"split[a][b];[a]palettegen=max_colors={params.gif_colors}:stats_mode=diff[p];"
            f"[b][p]paletteuse=dither={params.gif_dither}"
        )
        command = [
            tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
            "-loglevel", "info", "-progress", "pipe:1",
            "-i", probe.path, "-vf", vf, "-loop", str(P.GIF.loop), out_path,
        ]
        notes.append(
            f"GIF: {params.gif_width} px, {fps:g} fps, {params.gif_colors} цветов, "
            f"dither {params.gif_dither}"
        )
        if probe.has_audio:
            warnings.append("GIF не хранит звук — звуковая дорожка будет отброшена")
        return Plan(op="формат", out_path=out_path, steps=[Step(command, "GIF", probe.duration)],
                    notes=notes, warnings=warnings)

    # видео-контейнеры
    video_codec = probe.video.codec if probe.video else ""
    audio_codec = probe.audio.codec if probe.audio else ""

    video_ok = container.videos and video_codec in container.videos
    audio_ok = (not probe.has_audio) or (audio_codec in container.audios)
    same_container = container.ext == probe.ext

    if params.copy_if_possible and video_ok and audio_ok and not params.max_side \
            and not same_container and not still_input:
        command = [
            tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
            "-loglevel", "info", "-progress", "pipe:1",
            "-i", probe.path, "-map", "0", "-c", "copy",
        ]
        if container.id in ("mp4", "mov"):
            command += ["-movflags", "+faststart"]
        command.append(out_path)
        notes.append("без перекодирования: кодек уже подходит контейнеру (быстро, без потерь)")
        return Plan(op="формат", out_path=out_path, steps=[Step(command, "перепаковка", 0.0)],
                    notes=notes, warnings=warnings)

    encoder = P.encoder_by_id(preset.encoder)
    if container.id == "webm":
        encoder = P.encoder_by_id("vp9")
    if container.id in ("mp4", "mov", "mkv") and encoder.id == "vp9":
        encoder = P.encoder_by_id("x264")

    if container.videos and not video_ok:
        notes.append(
            f"перекодирование: {video_codec or 'кодек'} не поддерживается в {container.label}"
        )
    if params.max_side:
        new_w, new_h = fit_size(width, height, max_side=params.max_side)
        notes.append(f"кадр: {width}×{height} → {new_w}×{new_h}")
    else:
        new_w, new_h = width, height

    command = [
        tools.ffmpeg, "-y", "-hide_banner", "-nostdin", "-nostats",
        "-loglevel", "info", "-progress", "pipe:1",
    ] + input_args + [
        "-c:v", encoder.video, "-crf", str(preset.crf),
    ]
    if still_input:
        command += ["-t", "5"]
    filters: list[str] = []
    if (new_w, new_h) != (width, height):
        filters.append(f"scale={new_w}:{new_h}:flags=lanczos")
    if encoder.id in ("x264", "x265"):
        # yuv420p требует чётных сторон: картинка 849×566 иначе не закодируется.
        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    if filters:
        command += ["-vf", ",".join(filters)]
    if encoder.id in ("x264", "x265"):
        command += ["-pix_fmt", "yuv420p", "-preset", "medium"]
    if probe.has_audio:
        command += ["-c:a", encoder.audio, "-b:a", f"{preset.audio_kbps}k"]
    else:
        command += ["-an"]
    if container.id in ("mp4", "mov"):
        command += ["-movflags", "+faststart"]
    command.append(out_path)

    notes.append(f"кодек: {encoder.label}, CRF {preset.crf}")
    notes.append("ожидаемый размер: не считается для режима качества")

    return Plan(op="формат", out_path=out_path, steps=[Step(command, "кодирование", probe.duration)],
                notes=notes, warnings=warnings)
