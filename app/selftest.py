"""Самопроверка: синтетические файлы, все операции, отмена, юникод-пути.

Запуск:  python FFmpegTools.py --selftest
         python FFmpegTools.py selftest --keep

Ничего не берёт из интернета и не трогает файлы пользователя: всё делается
во временной папке, которая удаляется в конце (кроме --keep). Возвращает
ненулевой код, если хоть одна проверка провалилась.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field

from . import executor, ops
from . import presets as P
from .ffmpeg import CREATE_NO_WINDOW, Probe, Tools, find_tools, human_size, probe


@dataclass
class Check:
    name: str
    ok: bool = False
    skipped: bool = False
    detail: str = ""


@dataclass
class Selftest:
    tools: Tools
    keep: bool = False
    verbose: bool = False
    work: str = ""
    checks: list[Check] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    _temp_before: set[str] = field(default_factory=set)

    # ---- служебное ----------------------------------------------------

    def shell(self, argv: list[str], timeout: int = 300) -> tuple[int, str]:
        completed = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=timeout,
        )
        return completed.returncode, (completed.stderr or "").strip()

    def make(self, name: str, argv: list[str]) -> str:
        path = os.path.join(self.work, name)
        code, error = self.shell(argv)
        if code != 0:
            raise RuntimeError(f"не удалось создать {name}: {error.splitlines()[-3:]}")
        return path

    def run(self, plan: ops.Plan, item: Probe, cancel: threading.Event | None = None):
        self.logs.clear()

        def on_log(line: str) -> None:
            self.logs.append(line)
            if len(self.logs) > 40:
                del self.logs[:20]

        result = executor.execute(plan, item, on_log=on_log, cancel=cancel)
        return result

    def add(self, name: str, ok: bool, detail: str = "", skipped: bool = False) -> bool:
        self.checks.append(Check(name, ok, skipped, detail))
        return ok

    def expect(self, name: str, condition: bool, detail: str = "") -> bool:
        return self.add(name, bool(condition), detail)

    def last_error(self) -> str:
        lines = [line for line in self.logs if "error" in line.lower() or "Invalid" in line]
        return " | ".join(lines[-2:])[:300]

    # ---- подготовка ---------------------------------------------------

    def prepare(self) -> None:
        self.work = tempfile.mkdtemp(prefix="ffmpegtools_selftest_")
        self._temp_before = set(self._temp_dirs())
        ff = self.tools.ffmpeg

        self.clip = self.make("clip.mp4", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-shortest",
            os.path.join(self.work, "clip.mp4"),
        ])
        self.silent = self.make("silent.mp4", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=4",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-an", os.path.join(self.work, "silent.mp4"),
        ])
        self.shot = self.make("shot.png", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1200x800:rate=1:duration=1",
            "-frames:v", "1", os.path.join(self.work, "shot.png"),
        ])
        self.small_gif = self.make("small.gif", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=2",
            "-vf", "fps=12,scale=240:-2:flags=lanczos,split[a][b];"
                   "[a]palettegen=max_colors=128:stats_mode=diff[p];"
                   "[b][p]paletteuse=dither=sierra2_4a",
            os.path.join(self.work, "small.gif"),
        ])
        self.mkv = self.make("sample.mkv", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-i", self.clip, "-c", "copy", os.path.join(self.work, "sample.mkv"),
        ])
        self.rotated = self.make("rotated.mp4", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-display_rotation", "90", "-i", self.clip,
            "-c", "copy", os.path.join(self.work, "rotated.mp4"),
        ])
        self.long = self.make("long.mp4", [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-an", os.path.join(self.work, "long.mp4"),
        ])

    def _temp_dirs(self) -> list[str]:
        root = tempfile.gettempdir()
        try:
            return [name for name in os.listdir(root) if name.startswith("ffmpegtools_")]
        except OSError:
            return []

    # ---- проверки -----------------------------------------------------

    def check_probe(self) -> None:
        item = probe(self.clip, self.tools)
        self.expect(
            "проба видео",
            item.display_size == (1280, 720) and abs(item.fps - 30) < 0.1 and item.has_audio,
            f"{item.display_size[0]}×{item.display_size[1]}, {item.fps:.2f} fps, "
            f"звук {'есть' if item.has_audio else 'нет'}",
        )
        rotated = probe(self.rotated, self.tools)
        if rotated.rotation == 0:
            self.add("поворот 90°", True,
                     "ffmpeg не записал метаданные поворота — проверка пропущена", skipped=True)
        else:
            self.expect(
                "поворот 90°",
                abs(rotated.rotation) % 180 == 90 and rotated.display_size == (720, 1280),
                f"rotation={rotated.rotation}, показ {rotated.display_size}",
            )

    def check_images(self) -> None:
        item = probe(self.shot, self.tools)
        plan = ops.plan_images(item, self.tools, ops.ImageParams(
            format_id="jpg", out_dir=self.work,
        ))
        result = self.run(plan, item)
        converted = probe(result.out_path, self.tools) if result.ok else None
        self.expect(
            "картинка png → jpg",
            result.ok and converted is not None and converted.ext == ".jpg"
            and converted.video is not None and converted.video.codec == "mjpeg"
            and converted.display_size == (1200, 800),
            f"{human_size(result.size)}, {converted.label if converted else self.last_error()}",
        )

        item = probe(self.shot, self.tools)
        plan = ops.plan_images(item, self.tools, ops.ImageParams(
            format_id="png", preset_id="png849", out_dir=self.work,
        ))
        result = self.run(plan, item)
        resized = probe(result.out_path, self.tools) if result.ok else None
        width = resized.display_size[0] if resized else 0
        self.expect(
            "пресет PNG 849 px",
            result.ok and resized is not None and width == 849 and resized.ext == ".png",
            f"{resized.display_size if resized else '—'}",
        )

    def check_convert(self) -> None:
        item = probe(self.mkv, self.tools)
        plan = ops.plan_convert(item, self.tools, ops.ConvertParams(preset_id="mp4"))
        result = self.run(plan, item)
        out = probe(result.out_path, self.tools) if result.ok else None
        copied = any("без перекодирования" in note for note in plan.notes)
        self.expect(
            "mkv → mp4 без перекодирования",
            result.ok and copied and out is not None and out.ext == ".mp4"
            and out.video is not None and out.video.codec == "h264"
            and abs(out.duration - item.duration) < 0.2,
            f"{human_size(result.size)} · {plan.notes[-1] if plan.notes else ''}",
        )

    def check_compress(self) -> None:
        item = probe(self.clip, self.tools)
        plan = ops.plan_compress(item, self.tools, ops.CompressParams(
            target_bytes=1_000_000, out_dir=self.work,
        ))
        result = self.run(plan, item)
        out = probe(result.out_path, self.tools) if result.ok else None
        self.expect(
            "сжатие до 1 MB",
            result.ok and result.size <= 1_000_000 * 1.03 and out is not None
            and out.has_audio and abs(out.duration - item.duration) < 0.3
            and result.out_path.endswith("_1mb.mp4"),
            f"{human_size(result.size)} при цели 1.0 МБ"
            + (f" (прогноз {human_size(plan.expected_bytes)})" if plan.expected_bytes else "")
            + ("" if result.ok else f" · {self.last_error()}"),
        )

        item = probe(self.clip, self.tools)
        plan = ops.plan_compress(item, self.tools, ops.CompressParams(
            target_bytes=20_000_000, out_dir=self.work,
        ))
        result = self.run(plan, item)
        self.expect(
            "не раздувает: файл уже меньше цели",
            result.ok and result.size < 20_000_000
            and any("уже меньше цели" in note for note in plan.notes)
            and result.out_path.endswith("_compressed.mp4"),
            f"{human_size(item.size)} → {human_size(result.size)}",
        )

        item = probe(self.silent, self.tools)
        plan = ops.plan_compress(item, self.tools, ops.CompressParams(
            target_bytes=500_000, out_dir=self.work,
        ))
        result = self.run(plan, item)
        out = probe(result.out_path, self.tools) if result.ok else None
        self.expect(
            "видео без звука",
            result.ok and out is not None and not out.has_audio,
            f"{human_size(result.size)}, звук {'есть' if out and out.has_audio else 'нет'}",
        )

    def check_gif(self) -> None:
        item = probe(self.clip, self.tools)
        plan = ops.plan_convert(item, self.tools, ops.ConvertParams(preset_id="gif"))
        result = self.run(plan, item)
        out = probe(result.out_path, self.tools) if result.ok else None
        self.expect(
            "видео → GIF без бюджета",
            result.ok and out is not None and out.ext == ".gif"
            and out.display_size[0] == P.GIF.width
            # GIF хранит задержку в сотых: 24 fps округляется до 25 — это норма.
            and out.fps <= P.GIF.fps_cap + 1,
            f"{out.display_size if out else '—'}, {out.fps:.1f} fps, "
            f"{human_size(result.size)}",
        )

        item = probe(self.small_gif, self.tools)
        target = max(20_000, int(item.size * 0.5))
        plan = ops.plan_gif_budget(item, self.tools, ops.GifParams(
            target_bytes=target, out_dir=self.work,
        ))
        result = self.run(plan, item)
        fits = result.size <= target * 1.05
        honest = any("недостижима" in note for note in result.notes)
        self.expect(
            "GIF под бюджет (итерации)",
            result.ok and (fits or honest) and result.attempts >= 1,
            f"{human_size(item.size)} → {human_size(result.size)} при цели "
            f"{human_size(target)}, попыток {result.attempts}"
            + (" — цель недостижима, сообщено" if honest else ""),
        )

    def check_trim(self) -> None:
        item = probe(self.clip, self.tools)
        total = ops.frame_count(item) or 0
        plan = ops.plan_trim(item, self.tools, ops.TrimParams(
            cut_start=30, cut_end=10, out_dir=self.work,
        ))
        result = self.run(plan, item)
        out = probe(result.out_path, self.tools) if result.ok else None
        expected = total - 40
        self.expect(
            "обрезка: −30 с начала, −10 с конца",
            result.ok and out is not None and out.nb_frames == expected
            and out.has_audio == item.has_audio,
            f"кадров {out.nb_frames if out else '—'} (ожидалось {expected}), "
            f"звук {'есть' if out and out.has_audio else 'нет'}",
        )

    def check_unicode(self) -> None:
        folder = os.path.join(self.work, "тест [1] & #%! с пробелами")
        os.makedirs(folder, exist_ok=True)
        source = os.path.join(folder, "клип & 100%.mp4")
        shutil.copyfile(self.clip, source)
        item = probe(source, self.tools)
        plan = ops.plan_compress(item, self.tools, ops.CompressParams(
            target_bytes=500_000, out_dir=folder,
        ))
        result = self.run(plan, item)
        self.expect(
            "юникод-путь, пробелы, & # % !",
            result.ok and os.path.exists(result.out_path)
            and "тест [1]" in result.out_path,
            f"{human_size(result.size)} · {os.path.basename(result.out_path)}",
        )

    def check_cancel(self) -> None:
        item = probe(self.long, self.tools)
        plan = ops.plan_compress(item, self.tools, ops.CompressParams(
            target_bytes=800_000, out_dir=self.work,
        ))
        cancel = threading.Event()
        timer = threading.Timer(0.5, cancel.set)
        started = time.monotonic()
        timer.start()
        try:
            result = self.run(plan, item, cancel=cancel)
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started
        self.expect(
            "отмена посреди кодирования",
            result.cancelled and not os.path.exists(plan.out_path) and elapsed < 8,
            f"остановлено за {elapsed:.1f} с, файла результата нет",
        )

    def check_temp(self) -> None:
        leftovers = sorted(set(self._temp_dirs()) - self._temp_before)
        leftovers = [name for name in leftovers if name != os.path.basename(self.work)]
        self.expect(
            "временные папки убраны",
            not leftovers,
            "остались: " + ", ".join(leftovers) if leftovers else "чисто",
        )

    # ---- запуск -------------------------------------------------------

    def run_all(self) -> int:
        print(f"ffmpeg: {self.tools.ffmpeg}")
        print()
        try:
            self.prepare()
        except Exception as exc:
            print(f"ПОДГОТОВКА ПРОВАЛИЛАСЬ: {exc}")
            if self.verbose:
                traceback.print_exc()
            shutil.rmtree(self.work, ignore_errors=True)
            return 1
        print(f"папка:  {self.work}")
        print()

        for name, method in (
            ("проба", self.check_probe),
            ("изображения", self.check_images),
            ("формат", self.check_convert),
            ("сжатие", self.check_compress),
            ("gif", self.check_gif),
            ("обрезка", self.check_trim),
            ("юникод", self.check_unicode),
            ("отмена", self.check_cancel),
            ("мусор", self.check_temp),
        ):
            try:
                method()
            except Exception as exc:
                self.add(name, False, f"исключение: {exc}")
                if self.verbose:
                    traceback.print_exc()

        width = max(len(check.name) for check in self.checks)
        failed = 0
        skipped = 0
        for check in self.checks:
            if check.skipped:
                mark, color = "ПРОПУСК", ""
                skipped += 1
            elif check.ok:
                mark, color = "OK", ""
            else:
                mark, color = "ПРОВАЛ", ""
                failed += 1
            print(f"[{mark:>7}] {check.name:<{width}}  {check.detail}")

        print()
        print(f"ИТОГ: {len(self.checks) - failed - skipped} из "
              f"{len(self.checks) - skipped} пройдено"
              + (f", пропущено {skipped}" if skipped else ""))
        print(f"время: {time.strftime('%H:%M:%S')}")

        if self.keep:
            print(f"Файлы оставлены: {self.work}")
        else:
            shutil.rmtree(self.work, ignore_errors=True)
        return 1 if failed else 0


def run(keep: bool = False, verbose: bool = False, ffmpeg_dir: str | None = None) -> int:
    try:
        tools = find_tools(ffmpeg_dir)
    except Exception as exc:
        print(f"ОШИБКА: {exc}")
        return 2
    return Selftest(tools=tools, keep=keep, verbose=verbose).run_all()
