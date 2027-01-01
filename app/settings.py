"""Настройки между запусками: geometry.json рядом с программой."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass


@dataclass
class Settings:
    geometry: str = ""
    last_dir: str = ""
    last_target: str = "20mb"
    last_mb: str = "20"
    last_resolution: str = "source"
    last_audio: str = "196"
    last_image_format: str = "png"
    last_convert_preset: str = "mp4"
    ffmpeg_dir: str = ""
    show_settings: bool = False

    # ---- файл -------------------------------------------------------

    @staticmethod
    def path() -> str:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "settings.json")

    @classmethod
    def load(cls) -> "Settings":
        try:
            with open(cls.path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return cls()
        known = {key: value for key, value in data.items() if key in cls.__dataclass_fields__}
        return cls(**known)

    def save(self) -> None:
        try:
            with open(self.path(), "w", encoding="utf-8") as handle:
                json.dump(asdict(self), handle, ensure_ascii=False, indent=2)
        except OSError:
            pass
