"""Web UI の詳細設定の保存先（data/settings.json）。"""
import json
import os

from loguru import logger

from fm_radio_station import paths


def load_settings() -> dict:
    """保存済みの設定を返す。無い・壊れているときは空（既定値で動かす）。"""
    path = paths.settings_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning(f"設定 {path} を読めないため、既定値を使います: {e}")
        return {}
    return data if isinstance(data, dict) else {}


def save_setting(key: str, value) -> None:
    """設定を 1 つ書き換える（ほかの値は残し、ファイルは原子的に差し替える）。"""
    path = paths.settings_file()
    data = {**load_settings(), key: value}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
