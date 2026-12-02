"""바깥(포털 push 등)에서 바뀐 config.json 을 켜진 상태로 다시 읽는다.

30초마다 화면 스레드에서 확인한다. 변환 중이거나 센서 설정 창이 열려 있으면 다음 번에 한다.
다시 읽은 내용의 버전(sha256)을 config.json 옆 config.reloaded.json 에 남긴다.
포털(같은 PC)이 이 파일로 "Convert Pro 가 새 설정을 읽었는지" 알려 준다.
공유 config(다른 PC 의 파일)를 쓰는 경우에는 다시 읽기만 하고 기록은 남기지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime

from core.config_guard import file_mtime_ns

RECEIPT_NAME = "config.reloaded.json"
INTERVAL_MS = 30_000


def receipt_path(config_path: str) -> str:
    return os.path.join(os.path.dirname(config_path) or ".", RECEIPT_NAME)


class ConfigWatcher:
    def __init__(self, app, *, shared: bool, app_version: str = ""):
        self.app = app
        self.shared = shared
        self.app_version = app_version
        self._receipt_mtime_ns = None
        self._waiting_logged = ""

    def start(self) -> None:
        self._write_receipt()
        self.app.root.after(INTERVAL_MS, self._tick)

    def _busy_reason(self) -> str:
        if getattr(self.app, "is_converting", False):
            return "변환 중"
        windows = getattr(self.app, "open_settings_windows", {}) or {}
        open_n = 0
        for w in list(windows.values()):
            try:
                if w.winfo_exists():
                    open_n += 1
            except Exception:
                pass
        if open_n:
            return f"센서 설정 창 {open_n}개가 열려 있음"
        return ""

    def _write_receipt(self) -> None:
        if self.shared:
            return
        cfg = self.app.config
        disk = file_mtime_ns(cfg.path)
        if disk is None or disk != cfg._disk_mtime_ns or disk == self._receipt_mtime_ns:
            return
        try:
            with open(cfg.path, "rb") as f:
                raw = f.read()
            if file_mtime_ns(cfg.path) != disk:
                return
            info = {
                "version": hashlib.sha256(raw).hexdigest(),
                "mtime_ns": disk,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "app_version": self.app_version,
            }
            tmp = receipt_path(cfg.path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False)
            os.replace(tmp, receipt_path(cfg.path))
            self._receipt_mtime_ns = disk
        except OSError as e:
            self.app.logger.log(f"[설정감시] 읽은 버전 기록 실패: {e}", level="WARN")

    def _tick(self) -> None:
        try:
            self.check_once()
        except Exception as e:
            self.app.logger.log(f"[설정감시] {e}", level="WARN")
        finally:
            self.app.root.after(INTERVAL_MS, self._tick)

    def check_once(self) -> bool:
        """바뀐 config.json 을 다시 읽었으면 True."""
        cfg = self.app.config
        disk = file_mtime_ns(cfg.path)
        if disk is None or disk == cfg._disk_mtime_ns:
            self._write_receipt()
            return False
        busy = self._busy_reason()
        if busy:
            if busy != self._waiting_logged:
                self.app.logger.log(f"[설정감시] config.json 이 바뀜 — {busy}, 끝나면 다시 읽습니다.")
            self._waiting_logged = busy
            return False
        self._waiting_logged = ""
        cfg.load(quiet=True)
        if cfg._disk_mtime_ns != disk:
            return False
        self.app.logger.log("[설정감시] 바깥에서 바뀐 config.json 을 다시 읽었습니다.")
        try:
            self.app.ui.refresh_tree()
        except Exception:
            pass
        self._write_receipt()
        return True
