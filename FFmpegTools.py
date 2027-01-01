"""FFmpeg Tools — точка входа.

Командная строка: проба файла, объяснение плана и запуск без окна.
Окно появится на этапе P3.

    python FFmpegTools.py probe  <файл>
    python FFmpegTools.py explain compress <файл> --target 20
    python FFmpegTools.py run     compress <файл> --target 20
    python FFmpegTools.py lists
    python FFmpegTools.py --cli "<файл>"        (как «бросить файл на батник»)
    python FFmpegTools.py --selftest
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import executor                 # noqa: E402
from app import ops                       # noqa: E402
from app.ffmpeg import (                  # noqa: E402
    FFmpegNotFound,
    Probe,
    ProbeError,
    find_tools,
    human_size,
    human_time,
    probe,
)
from app.presets import (                 # noqa: E402
    CONTAINERS,
    CONVERT_PRESETS,
    ENCODERS,
    IMAGE_FORMATS,
    IMAGES,
    SIZE_TARGETS,
    target_by_id,
)

BAR_WIDTH = 28


# ----------------------------------------------------------------------
# Описание файла
# ----------------------------------------------------------------------

def describe(item: Probe, tools) -> str:
    lines = [
        f"Файл:      {item.path}",
        f"Размер:    {human_size(item.size)}",
        f"Длительность: {human_time(item.duration)}",
        f"Формат:    {item.format_name or '—'}",
        f"Сводка:    {item.label}",
    ]
    if item.video and item.is_still_image:
        width, height = item.display_size
        lines.append(f"Изображение: {item.video.codec} · {width}×{height}")
    elif item.video:
        width, height = item.display_size
        lines.append(
            f"Видео:     {item.video.codec} · {width}×{height} · {item.fps:.2f} fps · "
            f"кадров {item.nb_frames if item.nb_frames is not None else 'не указано'}"
        )
    if item.audio:
        lines.append(
            f"Звук:      {item.audio.codec} · {item.audio.channels} кан. · "
            f"{item.audio.bit_rate // 1000 if item.audio.bit_rate else '—'} кбит/с"
        )
    if not item.has_video and not item.has_audio:
        lines.append("Потоков видео/звука не найдено.")
    lines.append(f"Анимированное: {'да' if item.is_animated else 'нет'}")
    lines.append(f"ffmpeg:    {tools.ffmpeg}")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Построение плана (общее для explain и run)
# ----------------------------------------------------------------------

def make_plan(args, item: Probe, tools) -> ops.Plan:
    if args.op == "images":
        params = ops.ImageParams(
            format_id=args.format,
            max_side=args.max_side,
            quality=args.quality,
            keep_animation=args.keep_animation,
            preset_id=args.image_preset or None,
            out_dir=args.out_dir,
        )
        return ops.plan_images(item, tools, params)

    if args.op == "trim":
        segment = None
        if args.segment:
            try:
                left, right = args.segment.replace(" ", "").split(":")
                segment = (int(left), int(right))
            except ValueError:
                raise ValueError("--segment задаётся как «начало:конец», например 30:90")
        elif args.cut_start == 0 and args.cut_end == 0:
            raise ValueError("Укажите --cut-start / --cut-end или --segment начало:конец.")
        params = ops.TrimParams(
            cut_start=args.cut_start,
            cut_end=args.cut_end,
            segment=segment,
            out_dir=args.out_dir,
        )
        return ops.plan_trim(item, tools, params)

    if args.op == "compress":
        target_bytes = (
            int(float(args.target) * 1_000_000)
            if args.target
            else target_by_id(args.target_id).bytes
        )
        params = ops.CompressParams(
            target_bytes=target_bytes,
            encoder_id=args.codec,
            max_side=args.max_side,
            container_id=args.container,
            out_dir=args.out_dir,
        )
        return ops.plan_compress(item, tools, params)

    params = ops.ConvertParams(
        preset_id=args.preset,
        max_side=args.max_side,
        out_dir=args.out_dir,
        copy_if_possible=not args.reencode,
    )
    return ops.plan_convert(item, tools, params)


# ----------------------------------------------------------------------
# Команды
# ----------------------------------------------------------------------

def cmd_probe(args) -> int:
    tools = find_tools(args.ffmpeg_dir)
    print(describe(probe(args.file, tools), tools))
    return 0


def cmd_explain(args) -> int:
    tools = find_tools(args.ffmpeg_dir)
    item = probe(args.file, tools)
    print(describe(item, tools))
    print()

    plan = make_plan(args, item, tools)
    print(plan.explain())
    if plan.temp_dir:
        print(f"\n(временная папка: {plan.temp_dir})")
    print("\nНичего не запускалось. Для запуска: run вместо explain")
    # План мог создать папку под pass-логи; при объяснении она не нужна.
    plan.cleanup()
    return 0


def cmd_run(args) -> int:
    tools = find_tools(args.ffmpeg_dir)
    item = probe(args.file, tools)
    print(describe(item, tools))
    print()

    plan = make_plan(args, item, tools)
    print(plan.explain())
    print()

    cancel = threading.Event()
    state = {"width": 0}

    def on_sigint(_signum, _frame) -> None:
        print("\n  отмена: останавливаю ffmpeg…", file=sys.stderr)
        cancel.set()

    def on_progress(data: dict) -> None:
        percent = float(data.get("percent") or 0.0)
        seconds = float(data.get("seconds") or 0.0)
        speed = data.get("speed") or ""
        filled = int(BAR_WIDTH * percent / 100.0)
        bar = "#" * filled + "." * (BAR_WIDTH - filled)
        text = (
            f"  [{bar}] {percent:5.1f}%  "
            f"{human_time(seconds)} / {human_time(item.duration)}  {speed}"
        )
        padding = max(0, state["width"] - len(text))
        sys.stdout.write("\r" + text + " " * padding)
        sys.stdout.flush()
        state["width"] = len(text)

    def on_attempt(data: dict) -> None:
        print(
            f"\n  попытка {data['attempt']}: {data['width']} px, "
            f"{data['fps']:g} fps, {data['colors']} цветов"
        )

    previous = signal.signal(signal.SIGINT, on_sigint)
    try:
        result = executor.execute(
            plan, item,
            on_log=lambda line: print(line, file=sys.stderr),
            on_progress=on_progress,
            on_attempt=on_attempt,
            cancel=cancel,
        )
    finally:
        signal.signal(signal.SIGINT, previous)

    print()

    if result.cancelled:
        print("  отменено пользователем.")
        return 130
    if not result.ok:
        print(f"  ffmpeg завершился с кодом {result.returncode}.")
        return result.returncode or 1

    if result.elapsed >= 1:
        print(f"  готово за {human_time(result.elapsed)}")
    else:
        print("  готово")
    if result.attempts > 1:
        print(f"  попыток подбора: {result.attempts}")
    for note in result.notes:
        print(f"  · {note}")

    print(f"  результат: {result.out_path}")
    print(f"  размер: {human_size(result.size)}", end="")
    if plan.expected_bytes:
        delta = result.size - plan.expected_bytes
        sign = "+" if delta >= 0 else "−"
        print(
            f" (прогноз {human_size(plan.expected_bytes)}, "
            f"{sign}{human_size(abs(delta))})"
        )
    else:
        print()

    return 0


def cmd_selftest(args) -> int:
    from app import selftest
    return selftest.run(
        keep=bool(getattr(args, "keep", False)),
        verbose=bool(getattr(args, "verbose", False)),
        ffmpeg_dir=args.ffmpeg_dir,
    )


def cmd_lists(args) -> int:
    print("Цели по размеру (вкладка «Сжатие»):")
    for target in SIZE_TARGETS:
        value = human_size(target.bytes) if target.bytes else "вводится вручную"
        print(f"  {target.id:<8} {target.label:<16} {value}")
    print("\nКодеки:")
    for encoder in ENCODERS:
        print(f"  {encoder.id:<8} {encoder.label:<22} {encoder.note}")
    print("\nПресеты видео (вкладка «Видео»):")
    for preset in CONVERT_PRESETS:
        print(f"  {preset.id:<8} {preset.label:<32} {preset.note}")
    return 0


# ----------------------------------------------------------------------
# Разбор аргументов
# ----------------------------------------------------------------------

def _add_operation_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("op", choices=("images", "convert", "compress", "trim"))
    parser.add_argument("file")
    parser.add_argument("--target", default=None,
                        help="цель в мегабайтах, например 20")
    parser.add_argument("--target-id", default="20mb",
                        choices=[t.id for t in SIZE_TARGETS])
    parser.add_argument("--codec", default="x264", choices=[e.id for e in ENCODERS])
    parser.add_argument("--preset", default="mp4",
                        choices=[p.id for p in CONVERT_PRESETS])
    parser.add_argument("--format", default="png",
                        choices=[f.id for f in IMAGE_FORMATS],
                        help="формат результата для вкладки «Изображения»")
    parser.add_argument("--quality", type=int, default=IMAGES.quality,
                        help="качество jpeg/webp, 0..100")
    parser.add_argument("--image-preset", default="", choices=["", "png849"],
                        help="пресет вкладки «Изображения»")
    parser.add_argument("--keep-animation", action="store_true",
                        help="сохранить анимацию (по умолчанию берётся первый кадр)")
    parser.add_argument("--cut-start", type=int, default=0,
                        help="сколько кадров убрать с начала (вкладка «Обрезка»)")
    parser.add_argument("--cut-end", type=int, default=0,
                        help="сколько кадров убрать с конца")
    parser.add_argument("--segment", default=None,
                        help="вырезать кусок «начало:конец» (кадры, конец не включая)")
    parser.add_argument("--max-side", type=int, default=None,
                        help="ограничение по большей стороне кадра")
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--container", default=None,
                        choices=[c.id for c in CONTAINERS.values()],
                        help="контейнер результата (для GIF с бюджетом — gif)")
    parser.add_argument("--reencode", action="store_true",
                        help="не использовать перепаковку без перекодирования")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="FFmpegTools",
        description="FFmpeg Tools: проба медиа, план обработки и запуск.",
    )
    parser.add_argument("--ffmpeg-dir", default=None,
                        help="папка с ffmpeg/ffprobe, если их нет в PATH")

    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="показать метаданные файла")
    p_probe.add_argument("file")
    p_probe.set_defaults(func=cmd_probe)

    p_explain = sub.add_parser("explain", help="показать план без запуска")
    _add_operation_args(p_explain)
    p_explain.set_defaults(func=cmd_explain)

    p_run = sub.add_parser("run", help="выполнить план")
    _add_operation_args(p_run)
    p_run.set_defaults(func=cmd_run)

    p_lists = sub.add_parser("lists", help="показать цели, кодеки и пресеты")
    p_lists.set_defaults(func=cmd_lists)

    p_self = sub.add_parser("selftest", help="самопроверка на синтетических файлах")
    p_self.add_argument("--keep", action="store_true",
                        help="оставить тестовые файлы и показать папку")
    p_self.add_argument("--verbose", action="store_true",
                        help="печатать трассировки исключений")
    p_self.set_defaults(func=cmd_selftest)

    return parser


def _prepare_console() -> None:
    """Консоль Windows по умолчанию не умеет UTF-8.

    Без этого печать «×» или кириллицы падает с UnicodeEncodeError ещё до
    того, как пользователь увидит результат.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _prepare_console()
    raw = list(sys.argv[1:] if argv is None else argv)

    force_cli = False
    if raw and raw[0] == "--cli":
        force_cli = True
        raw = raw[1:]
    if raw and raw[0] == "--selftest":
        raw = ["selftest"] + raw[1:]
    if not raw:
        if force_cli:
            build_parser().print_help()
            return 0
        from app.ui import main as ui_main
        return ui_main()

    # Файл, брошенный на ярлык/лончер: открываем окно с этим файлом.
    # Это замена привычке «брось файл на батник».
    if force_cli and len(raw) == 1 and os.path.isfile(raw[0].strip('"')):
        raw = ["probe", raw[0]]
    elif len(raw) == 1 and os.path.isfile(raw[0].strip('"')):
        from app.ui import main as ui_main
        return ui_main(raw[0].strip('"'))

    args = build_parser().parse_args(raw)
    try:
        return args.func(args)
    except FFmpegNotFound as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 2
    except ProbeError as exc:
        print(f"ОШИБКА чтения файла: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OSError) as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
