"""ЕМИАС-бот: конфигурация.

Все секреты (токен бота, логин/пароль mos.ru) живут в config.json рядом со
скриптами и не попадают в репозиторий. См. config.example.json.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

DEFAULTS = {
    "poll_interval_sec": 60,
    "dry_run": False,
    "lpu_type_ids": [39, 40, 62, 68, 70],
}


class Config:
    def __init__(self, data: dict):
        self._d = {**DEFAULTS, **data}

    def __getattr__(self, name):
        if name in self._d:
            return self._d[name]
        raise AttributeError(name)

    def get(self, name, default=None):
        return self._d.get(name, default)

    @property
    def children(self):
        # нормализуем список детей
        out = []
        for c in self._d.get("children", []):
            out.append({
                "key": c["key"],
                "name": c["name"],
                "oms": c["oms"].replace(" ", ""),
                "birth": c["birth"],
            })
        return out

    def child(self, key):
        for c in self.children:
            if c["key"] == key:
                return c
        raise KeyError(key)


def load_config(path: str | os.PathLike | None = None) -> Config:
    p = Path(path) if path else BASE_DIR / "config.json"
    if not p.exists():
        raise FileNotFoundError(f"нет {p}; скопируйте config.example.json в config.json")
    with open(p, encoding="utf-8") as f:
        return Config(json.load(f))
