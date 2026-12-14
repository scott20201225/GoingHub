"""Resolve checkout resources without changing flat portable/image installs."""
from pathlib import Path

APP = Path(__file__).resolve().parent
SOURCE = APP.name == "backend" and (APP.parent / "frontend").is_dir()
ROOT = APP.parent if SOURCE else APP
FRONTEND = ROOT / "frontend" if SOURCE else APP


def _has_state(base):
    # A checkout may contain only placeholders. A live installation can have
    # only a settings file, a journal segment or even an offline backup.
    for name in ("accounts", "usage", "subbridge-data"):
        path = base / name
        if path.is_dir() and any(p.name not in {"README.txt", ".gitkeep"} for p in path.iterdir()):
            return True
    return False


def data_root():
    if not SOURCE:
        return APP
    current = ROOT / "data"
    if _has_state(ROOT):
        if _has_state(current):
            raise RuntimeError("根目录与 data/ 同时存在用户数据，请备份两份数据并仅保留一套再启动。")
        return ROOT
    return current


DATA = data_root()
