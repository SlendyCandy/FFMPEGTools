"""Все числа, лимиты и подписи в одном месте.

Правило: ни в интерфейсе, ни в командах ffmpeg не должно быть чисел, которых
нет здесь. Подпись в окне и фактический лимит берутся из одного объекта,
поэтому «в подписи 10, а в коде 20» невозможно.
"""

from __future__ import annotations

from dataclasses import dataclass


# ----------------------------------------------------------------------
# Цели по размеру (вкладка «Размер»)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class SizeTarget:
    id: str
    label: str
    bytes: int | None        # None = вводится вручную


SIZE_TARGETS: tuple[SizeTarget, ...] = (
    SizeTarget("10mb", "10 MB", 10_000_000),
    SizeTarget("20mb", "20 MB", 20_000_000),
    SizeTarget("25mb", "25 MB", 25_000_000),
    SizeTarget("custom", "Свой размер…", None),
)

DEFAULT_TARGET_ID = "20mb"
DEFAULT_MB = "20"


def target_by_id(target_id: str) -> SizeTarget:
    for target in SIZE_TARGETS:
        if target.id == target_id:
            return target
    return SIZE_TARGETS[1]


# ----------------------------------------------------------------------
# Разрешение (вкладка «Размер»)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class ResolutionPreset:
    id: str
    label: str
    short: str                # подпись на плашке
    max_side: int | None      # None = оставить как в исходнике


RESOLUTIONS: tuple[ResolutionPreset, ...] = (
    ResolutionPreset("source", "Как в исходнике", "Исходник", None),
    ResolutionPreset("1080", "1080p · 1920 px", "1080p", 1920),
    ResolutionPreset("720", "720p · 1280 px", "720p", 1280),
    ResolutionPreset("480", "480p · 854 px", "480p", 854),
    ResolutionPreset("360", "360p · 640 px", "360p", 640),
    ResolutionPreset("custom", "Своё разрешение", "Своё", None),
)

CUSTOM_MIN_PX = 16          # нижняя граница ползунка
CUSTOM_MAX_PX = 3840        # выше ползунок не поднять; в поле — можно
CUSTOM_WARN_PX = 8000       # выше — красное предупреждение

DEFAULT_RESOLUTION_ID = "source"


def resolution_by_id(preset_id: str) -> ResolutionPreset:
    for preset in RESOLUTIONS:
        if preset.id == preset_id:
            return preset
    return RESOLUTIONS[0]


# ----------------------------------------------------------------------
# Математика подбора
# ----------------------------------------------------------------------

# Доля бюджета, которая реально уходит на поток: остальное — контейнер и заголовки.
BUDGET_FACTOR = 0.97

# Бит на пиксель в секунду, ниже которого картинка начинает «сыпаться».
# Значение унаследовано от рабочего ffmpeg_10mb.bat.
BITS_PER_PIXEL = 0.045

# Ниже этого битрейта видео не опускаем даже если цель недостижима.
MIN_VIDEO_KBPS = 200

# Минимальная короткая сторона кадра.
MIN_SHORT_SIDE = 320

# Аудио по умолчанию и потолок.
DEFAULT_AUDIO_KBPS = 196
MAX_AUDIO_KBPS = 320


# ----------------------------------------------------------------------
# Кодеки и контейнеры
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class Encoder:
    id: str
    label: str
    video: str
    audio: str
    note: str = ""


ENCODERS: tuple[Encoder, ...] = (
    Encoder("x264", "H.264 (x264)", "libx264", "aac", "универсально, лучшее качество на МБ"),
    Encoder("x265", "H.265 (x265)", "libx265", "aac", "меньше размер, медленнее"),
    Encoder("vp9", "VP9", "libvpx-vp9", "libopus", "для WebM"),
    Encoder("nvenc", "H.264 (видеокарта)", "h264_nvenc", "aac", "быстро, нужен драйвер 610.00+"),
)

DEFAULT_ENCODER_ID = "x264"


def encoder_by_id(encoder_id: str) -> Encoder:
    for encoder in ENCODERS:
        if encoder.id == encoder_id:
            return encoder
    return ENCODERS[0]


@dataclass(frozen=True)
class Container:
    id: str
    ext: str
    label: str
    videos: frozenset[str]          # какие видеокодеки контейнер принимает как есть
    audios: frozenset[str]
    default_encoder: str


CONTAINERS: dict[str, Container] = {
    "mp4": Container(
        id="mp4", ext=".mp4", label="MP4",
        videos=frozenset({"h264", "hevc", "av1", "mpeg4"}),
        audios=frozenset({"aac", "mp3", "opus", "ac3"}),
        default_encoder="x264",
    ),
    "mkv": Container(
        id="mkv", ext=".mkv", label="MKV",
        videos=frozenset({"h264", "hevc", "av1", "vp9", "vp8", "mpeg4"}),
        audios=frozenset({"aac", "mp3", "opus", "vorbis", "ac3", "flac"}),
        default_encoder="x264",
    ),
    "webm": Container(
        id="webm", ext=".webm", label="WebM",
        videos=frozenset({"vp9", "vp8", "av1"}),
        audios=frozenset({"opus", "vorbis"}),
        default_encoder="vp9",
    ),
    "mov": Container(
        id="mov", ext=".mov", label="MOV",
        videos=frozenset({"h264", "hevc", "mpeg4"}),
        audios=frozenset({"aac", "mp3", "ac3"}),
        default_encoder="x264",
    ),
    "gif": Container(
        id="gif", ext=".gif", label="GIF",
        videos=frozenset({"gif"}),
        audios=frozenset(),
        default_encoder="x264",
    ),
}

DEFAULT_CONTAINER_ID = "mp4"


def container_by_ext(ext: str) -> Container | None:
    ext = ext.lower()
    for container in CONTAINERS.values():
        if container.ext == ext:
            return container
    return None


# ----------------------------------------------------------------------
# Изображения (вкладка «Изображения»)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class ImageFormat:
    id: str
    ext: str
    label: str
    supports_alpha: bool
    supports_animation: bool


IMAGE_FORMATS: tuple[ImageFormat, ...] = (
    ImageFormat("png", ".png", "PNG", supports_alpha=True, supports_animation=True),
    ImageFormat("jpg", ".jpg", "JPEG", supports_alpha=False, supports_animation=False),
    ImageFormat("webp", ".webp", "WebP", supports_alpha=True, supports_animation=True),
    ImageFormat("gif", ".gif", "GIF", supports_alpha=True, supports_animation=True),
    ImageFormat("bmp", ".bmp", "BMP", supports_alpha=False, supports_animation=False),
)

# Пресет из 849png.bat: ширина не больше 849, максимальное сжатие PNG.
PNG_MAX_SIDE = 849


@dataclass(frozen=True)
class ImageDefaults:
    quality: int = 90          # webp / jpeg, 0..100
    png_pred: str = "mixed"    # в ffmpeg 9 у png нет compression_level, есть pred


IMAGES = ImageDefaults()


# ----------------------------------------------------------------------
# GIF (вкладки «Видео» и «Сжатие»)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class GifDefaults:
    width: int = 336            # как в рабочем ffmpeg_gif.bat
    fps_cap: int = 24           # выше — только раздувает файл
    min_fps: int = 8
    colors: int = 256
    dither: str = "sierra2_4a"
    max_tries: int = 8
    loop: int = 0               # 0 = бесконечно


GIF = GifDefaults()

GIF_MIN_WIDTH = 120

GIF_DITHERS: tuple[tuple[str, str], ...] = (
    ("sierra2_4a", "плавные переходы (как сейчас)"),
    ("bayer", "заметная сетка, мельче файл"),
    ("none", "минимум размера, полосы"),
)

GIF_COLORS: tuple[int, ...] = (256, 128, 64)


# ----------------------------------------------------------------------
# Пресеты «Видео» (вкладка 2)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class ConvertPreset:
    id: str
    label: str
    container: str
    encoder: str
    crf: int
    audio_kbps: int
    note: str = ""


CONVERT_PRESETS: tuple[ConvertPreset, ...] = (
    ConvertPreset("mp4", "MP4 / H.264 — универсальный", "mp4", "x264", 20, 192,
                  "играется везде"),
    ConvertPreset("webm", "WebM / VP9 — для браузера", "webm", "vp9", 32, 128,
                  "лёгкий, открывается в браузере"),
    ConvertPreset("mkv", "MKV / H.264 — без потери звука", "mkv", "x264", 20, 192,
                  "принимает любые дорожки"),
    ConvertPreset("gif", "GIF — для вставки в чат", "gif", "x264", 0, 0,
                  "формат без звука, палитра"),
)

DEFAULT_CONVERT_PRESET_ID = "mp4"


def convert_preset_by_id(preset_id: str) -> ConvertPreset:
    for preset in CONVERT_PRESETS:
        if preset.id == preset_id:
            return preset
    return CONVERT_PRESETS[0]


# ----------------------------------------------------------------------
# Обрезка кадров (вкладка 4)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class TrimDefaults:
    filmstrip_frames: int = 5        # сколько миниатюр показывать на полосе
    filmstrip_height: int = 180      # высота миниатюры в пикселях
    crf: int = 18
    audio_kbps: int = 192
    max_full_count_frames: int = 20_000   # выше — не считать кадры полным пересчётом


TRIM = TrimDefaults()


# ----------------------------------------------------------------------
# Подписи интерфейса (чтобы текст не расползался по коду)
# ----------------------------------------------------------------------

TEXT = {
    "app_title": "FFmpeg Tools",
    "tab_images": "Изображения",
    "tab_format": "Видео",
    "tab_compress": "Размер",
    "tab_trim": "Обрезка кадров",
    "tab_log": "Лог",
    "drop_hint": "Перетащите файл в любое место вкладки",
    "run": "Запустить",
    "cancel": "Отмена",
    "open_folder": "Открыть папку",
}

APP_VERSION = "1.0.2"

AUTHORS: tuple[str, ...] = (
    "SlendyCandy - Автор идеи, 18 кружек кофе за пол года",
    "DeepSeek (Opencode) - Доработка и компиляция до версии 1.0.0 - прим. 4 млн токенов",
    "ChatGPT - Основа идеи в .bat форматах, прим. 100 тыс. токенов",
    "Claude - Доработки после ChatGPT - прим. 500 тыс. токенов",
)
