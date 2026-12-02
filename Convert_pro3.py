"""
================================================================================
컨버트 프로그램 (Convert Pro 3)
================================================================================
QM 계측 로거의 원본 CSV 파일을 읽어 표준 형식으로 변환·저장하는 데스크톱 앱.

주요 기능
---------
- 원본 CSV 자동 감지 및 주기 변환 (스케줄러)
- 센서 타입별 공학 단위 환산 (SensorProcessor)
- 누락 구간 자동 보충 (FillIntervalProcessor)
- 채널·파일 설정 GUI (Tkinter)
- (옵션) 모니터링 웹 — ENABLE_MONITORING_WEB=True 일 때만 기동
- 계측관리 통합시스템 연동 (measurement_portal/)

프로젝트 구성
-------------
  Convert_pro3.py          ← 이 파일 (진입점·앱 초기화)
  core/                    핵심 로직 (변환·스케줄링·설정)
  ui/                      Tkinter 화면
  utils/                   공통 유틸
  monitoring/server.py     QM 자동화 관제시스템 (Flask 웹)
  measurement_portal/      계측관리 통합시스템 (Flask 웹)
================================================================================
"""
import os
import sys
import time
import tkinter as tk
import threading
from tkinter import messagebox, filedialog
from concurrent.futures import ThreadPoolExecutor, as_completed
from version import VERSION, APP_NAME, APP_FULL_NAME

APP_VERSION = VERSION  # 버전은 version.py에서 관리

ENABLE_MEMORY_TRACKING = False  # 프로덕션 24시간 운용 시 비활성화 (런타임_memory.json 누적 방지)
ENABLE_MONITORING_WEB = False  # False: Convert Pro3에서 Flask 웹 미기동 (직접 실행은 python monitoring/server.py)

from core.config_manager import ConfigManager
from core.config_path import resolve_config_path
from core.config_watcher import ConfigWatcher
from core.management_manager import ManagementManager
from core.tree_manager import TreeManager
from core.file_processor import FileProcessor
from core.sensor_processor import SensorProcessor
from core.scheduler_manager import SchedulerManager
from core.fill_interval_processor import FillIntervalProcessor
from ui.main_ui import MainUI
from ui.channel_settings_ui import ChannelSettingsUI
from utils.logger import Logger
from datetime import datetime
import pandas as pd
from utils.battery_reader import BatteryReader
from utils.memory_tracker import MemoryTracker
from utils.path_utils import PathUtils

try:
    from utils.update_manager import UpdateManager
except ImportError:
    UpdateManager = None  # 업데이트 매니저 import 실패 시 None

_MONITORING_FAIL_MSG = ""
_start_monitoring_server = None
_monitoring_server_mod   = None   # 콜백 등록에 사용


def _load_monitoring_server():
    """
    외부 monitoring/server.py 우선 동적 로드.
    dist 폴더 옆에 monitoring/server.py 가 있으면 그것을 사용하고,
    없으면 PyInstaller 번들 내 내장 모듈을 사용한다.
    (모듈 객체를 반환하여 set_category_saved_callback 등 접근 가능)
    """
    import importlib.util
    from pathlib import Path

    if getattr(sys, "frozen", False):
        _app_dir = Path(sys.executable).parent
    else:
        _app_dir = Path(__file__).parent

    external = _app_dir / "monitoring" / "server.py"

    if external.exists():
        _parent = str(_app_dir)
        if _parent not in sys.path:
            sys.path.insert(0, _parent)
        spec = importlib.util.spec_from_file_location("monitoring.server", external)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["monitoring.server"] = mod
        spec.loader.exec_module(mod)
        return mod
    else:
        import monitoring.server as mod
        return mod


_MONITORING_AVAILABLE = False
if ENABLE_MONITORING_WEB:
    try:
        _monitoring_server_mod   = _load_monitoring_server()
        _start_monitoring_server = _monitoring_server_mod.start_server
        _MONITORING_AVAILABLE = True
    except Exception as e:
        _MONITORING_FAIL_MSG = str(e)


def restart_monitoring_web_only(app_instance) -> bool:
    """HTTP(플라스크) 레이어만 재구동 · 메인 변환 프로그램은 유지한다."""
    global _monitoring_server_mod, _start_monitoring_server
    old = _monitoring_server_mod
    if old is None:
        return False
    lg = getattr(app_instance, "logger", None)

    def _log(msg: str, level: str = "INFO"):
        if lg:
            lg.log(f"[WebRestart] {msg}", level=level)

    down = getattr(old, "shutdown_http_server", None)
    if not callable(down):
        _log(
            "소프트 웹 재시작을 지원하는 monitoring/server.py 가 아닙니다. "
            "프로그램을 한 번 종료했다 다시 실행하거나 최신 빌드를 설치하세요.",
            level="WARN",
        )
        return False

    _log("HTTP 서버 종료 중...")
    try:
        down()
    except Exception as ex:
        _log(str(ex), level="WARN")

    import sys

    time.sleep(0.4)
    sys.modules.pop("monitoring.server", None)
    sys.modules.pop("monitoring.data_cache", None)
    try:
        new_mod = _load_monitoring_server()
        _monitoring_server_mod = new_mod
        _start_monitoring_server = new_mod.start_server
    except Exception as ex:
        _log(f"모듈 다시 불러오기 실패: {ex}", level="ERROR")
        return False

    th = threading.Thread(
        target=new_mod.start_server,
        kwargs=dict(open_browser=False),
        daemon=True,
        name="MonitoringServer",
    )
    th.start()
    app_instance._mon_thread = th
    _log("모니터링 웹만 재시작 완료")
    return True


class ConvertPro3App:

    def __init__(self):
        self.base_dir = PathUtils.get_app_dir()

        # =========================
        # Logger
        # =========================
        self.logger = Logger(self.base_dir)

        # =========================
        # Memory Tracker (Prototype)
        # =========================
        self.mem_tracker = None
        if ENABLE_MEMORY_TRACKING:
            self.mem_tracker = MemoryTracker(self.base_dir)
            self.mem_tracker.log("app_start")

        # =========================
        # Runtime state
        # =========================
        self.battery_cache = {}   # (company, site, folder, filename) → float | None
        self.is_converting = False  # 변환 중 상태 플래그
        self.convert_stop_requested = False  # 변환 중지 요청 플래그
        self.convert_lock = threading.Lock()  # 로그 출력용 락
        # CSV 읽기/쓰기는 I/O 위주 — CPU 코어보다 조금 더 열어 120개 파일을 빨리 소화
        self.max_workers = min(16, max(8, os.cpu_count() or 8))
        self.open_settings_windows = {}  # 열린 센서 설정 창 추적 {파일키: 창}
        self._last_trim_cutoff = self._load_last_trim_cutoff()  # 변환본 시간 이후 삭제 마지막 사용값

        # =========================
        # Config / Tree
        # =========================
        config_path, config_shared = resolve_config_path(self.base_dir)
        if config_shared and not os.path.isfile(config_path):
            self.logger.log(
                f"공유 config.json 을 열 수 없습니다: {config_path}",
                level="ERROR",
            )
            raise SystemExit(1)
        if config_shared:
            self.logger.log(f"공유 config.json 사용: {config_path}")
        self.config = ConfigManager(
            config_path,
            self.logger,
            persist_on_load=not config_shared,
        )
        self.tree = TreeManager(self.config, self.logger)

        # =========================
        # ManagementManager (관리 데이터 분리)
        # management.json 없으면 config.json에서 자동 마이그레이션
        # =========================
        self.mgmt = ManagementManager(self.base_dir, logger=self.logger)
        self.mgmt.migrate_from_config(config_path)

        # =========================
        # Sensor
        # =========================
        self.sensor = SensorProcessor(self.logger)

        # =========================
        # FillIntervalProcessor  ✅ 먼저 생성
        # =========================
        self.fill_interval_processor = FillIntervalProcessor(self.logger)

        # =========================
        # FileProcessor  ✅ 나중에 주입
        # =========================
        self.file_processor = FileProcessor(
            config=self.config,
            tree=self.tree,
            sensor=self.sensor,
            fill_interval=self.fill_interval_processor,
            logger=self.logger,
            convert_root=r"C:\data\Convertfile"
        )
        self.file_processor.skip_monitoring_cache = not ENABLE_MONITORING_WEB
        
        # =========================
        # BatteryReader
        # =========================
        self.battery_reader = BatteryReader(self.logger)
        
        # =========================
        # UpdateManager (optional)
        # =========================
        self.update_manager = None
        if UpdateManager:
            try:
                self.update_manager = UpdateManager(self.logger)
            except Exception as e:
                self.logger.log(f"UpdateManager 초기화 실패: {e}", level="WARNING")

        # UI
        self.root = tk.Tk()
        self.root.title(APP_FULL_NAME)
        self.ui = MainUI(self.root, self)
        
        # UI 로드 후 크기 조정 (이미지 기준 적절한 크기)
        self.root.update_idletasks()  # 창 크기 계산을 위해 업데이트
        # UI가 완전히 로드된 후 실제 필요한 너비 사용
        self.root.after(100, lambda: self._adjust_window_size())  # 약간의 지연 후 크기 조정

        self.config_watcher = ConfigWatcher(self, shared=config_shared, app_version=APP_VERSION)
        self.config_watcher.start()
    
    def _adjust_window_size(self):
        """창 크기 조정 (UI 로드 완료 후)"""
        self.root.update_idletasks()
        current_width = self.root.winfo_width()
        # 실제 필요한 너비 사용 (UI가 계산한 크기 그대로 사용)
        # 세로만 800으로 고정
        self.root.geometry(f"{current_width}x800")

        # Scheduler  ← UI 생성 이후
        self.scheduler = SchedulerManager(self, self.logger)
        self.scheduler.start()

        # 모니터링 웹 (기본 꺼짐 — ENABLE_MONITORING_WEB)
        self._mon_thread = None
        if ENABLE_MONITORING_WEB and _MONITORING_AVAILABLE:
            self._start_web_server_thread()
            self._start_monitoring_watcher()

        elif ENABLE_MONITORING_WEB and _MONITORING_FAIL_MSG:
            self.logger.log(
                f'모니터링 웹 비활성화 (Flask 등 미설치): {_MONITORING_FAIL_MSG} → '
                f'프로그램과 동일한 Python으로: python -m pip install flask',
                level='WARN',
            )

        # 초기 1회 배터리 로드
        self.root.after(200, self.refresh_all_battery_cache)

        self.logger.log(f"[{APP_VERSION}] 초기화 완료")

    # ======================================================
    # 웹 서버 관리
    # ======================================================
    def _start_web_server_thread(self):
        """모니터링 웹 서버 데몬 스레드 시작"""
        _mon = threading.Thread(
            target=_start_monitoring_server,
            kwargs={'open_browser': False},
            daemon=True,
            name='MonitoringServer'
        )
        _mon.start()
        self._mon_thread = _mon
        self.logger.log('모니터링 서버: http://localhost:5050', level='INFO')

    def do_source_update(self, status_cb=None) -> dict:
        """
        실행 폴더(self.base_dir)에서 git pull --ff-only.
        개발 PC push 후 서버/실행 PC의 [업데이트] 버튼에서 호출.
        """
        if not self.update_manager:
            from utils.update_manager import UpdateManager
            self.update_manager = UpdateManager(self.logger)
        return self.update_manager.pull_latest(str(self.base_dir), status_cb=status_cb)

    def restart_web_server(self):
        """
        monitoring/server.py 반영 시 HTTP(플라스크)만 재구동합니다.
        메인 변환 프로그램 프로세스는 종료하지 않습니다.
        """
        self.logger.log("[WebRestart] 모니터링 웹만 재시작(백그라운드)...", level="INFO")

        def _worker():
            try:
                ok = restart_monitoring_web_only(self)
                self.root.after(0, lambda o=ok: self._restart_web_banner_done(o))
            except Exception as ex:
                self.logger.log(f"[WebRestart] 실패: {ex}", level="ERROR")

                def _show_err():
                    messagebox.showerror("웹 재시작", str(ex), parent=self.root)

                self.root.after(0, _show_err)

        threading.Thread(target=_worker, daemon=True, name="MonitoringHotRestart").start()

    def _restart_web_banner_done(self, ok: bool):
        try:
            self.ui.hide_web_restart_banner()
            if ok:
                messagebox.showinfo(
                    "웹 재시작",
                    "모니터링 웹 서버만 다시 시작했습니다.\n"
                    "(변환 프로그램 창은 그대로입니다.)",
                    parent=self.root,
                )
        except Exception:
            pass

    def _start_monitoring_watcher(self):
        """
        monitoring/ 폴더 파일 변경 감시 스레드.
        server.py 가 변경되면 UI에 [웹 재시작] 알림을 표시한다.
        templates/ 변경은 Flask TEMPLATES_AUTO_RELOAD 로 자동 반영되므로 알림만.
        """
        from pathlib import Path

        def _watch():
            monitoring_dir = Path(self.base_dir) / 'monitoring'
            if not monitoring_dir.exists():
                return

            # 초기 mtime 기록
            mtimes = {}
            for f in monitoring_dir.rglob('*'):
                if f.is_file() and f.suffix in ('.py', '.html', '.js', '.css'):
                    try:
                        mtimes[str(f)] = f.stat().st_mtime
                    except Exception:
                        pass

            while True:
                time.sleep(4)
                try:
                    server_changed = False
                    template_changed = False
                    for f in monitoring_dir.rglob('*'):
                        if not f.is_file() or f.suffix not in ('.py', '.html', '.js', '.css'):
                            continue
                        try:
                            mtime = f.stat().st_mtime
                        except Exception:
                            continue
                        key = str(f)
                        if key in mtimes and mtimes[key] != mtime:
                            mtimes[key] = mtime
                            if f.suffix == '.py':
                                server_changed = True
                            else:
                                template_changed = True
                        elif key not in mtimes:
                            mtimes[key] = mtime

                    if server_changed:
                        self.logger.log(
                            '[패치] server.py 변경 감지 — [웹 재시작] 버튼을 눌러 반영하세요', level='INFO'
                        )
                        self.root.after(0, lambda: self.ui.show_web_restart_banner())
                    elif template_changed:
                        self.logger.log(
                            '[패치] templates 변경 감지 — 브라우저 새로고침으로 즉시 반영됩니다', level='INFO'
                        )
                except Exception:
                    pass

        watcher = threading.Thread(target=_watch, daemon=True, name='MonitoringWatcher')
        watcher.start()

    # ======================================================
    # 공용 유틸
    # ======================================================
    def _ui_call(self, func, *args):
        try:
            self.root.after(0, lambda: func(*args))
        except:
            pass

    def iter_config_files(self):
        """모든 파일 순회 (Site 레벨 포함)"""
        # 딕셔너리 순회 중 변경 방지를 위해 복사본 사용
        for company, sites in list(self.config.data.items()):
            if company.startswith("__"):
                continue
            for site_name, site_data in list(sites.items()):
                if site_name.startswith("__") or not isinstance(site_data, dict):
                    continue
                for folder, folder_dict in list(site_data.items()):
                    if folder.startswith("__") or not isinstance(folder_dict, dict):
                        continue
                    for filename in list(folder_dict.keys()):
                        if not filename.startswith("__") and filename.lower().endswith(".csv"):
                            yield company, site_name, folder, filename

    def get_convert_path(self, company, site, folder, filename):
        """
        변환본 경로 반환
        경로: {convert_root}/{company}/{folder}/{filename}
        - 폴더명(로거 식별자)으로 매핑, 현장은 트리용 논리 레벨
        """
        from utils.convert_paths import resolve_convert_out_path

        return resolve_convert_out_path(
            self.file_processor.convert_root,
            company,
            site,
            folder,
            filename,
        )

    def register_nb_folder(self, folder_path: str, company: str, site: str):
        """
        Neo Blast 원본 폴더 등록 + 마스터 CSV 최초 생성.
        Returns: (ok: bool, message: str)
        """
        from core.neo_blast_processor import (
            list_neo_blast_source_files,
            nb_master_filename,
            sync_neo_blast_folder,
        )

        folder_path = os.path.normpath(folder_path)
        folder_name = os.path.basename(folder_path.rstrip("/\\"))
        if not folder_name:
            return False, "폴더 경로가 올바르지 않습니다."

        sources = list_neo_blast_source_files(folder_path)
        if not sources:
            return False, "선택한 폴더에 .blast 또는 .txt 파일이 없습니다."

        master_name = nb_master_filename(folder_name)
        self.tree.add_folder(company, site, folder_name, folder_path)
        self.tree.add_file(company, site, folder_name, master_name)

        file_cfg = self.config.data[company][site][folder_name][master_name]
        file_cfg["__nb_mode__"] = True
        file_cfg["__nb_source_dir__"] = folder_path
        file_cfg["__note__"] = "Neo Blast"
        # 한도는 등록 후 파일 더블클릭 → 로거 설정에서 지정 (__nb_kine_limit__)
        self.config.save()

        out_path = self.get_convert_path(company, site, folder_name, master_name)
        stats = sync_neo_blast_folder(
            folder_path,
            out_path,
            logger=self.logger,
            pvs_limit=file_cfg.get("__nb_pvs_limit__"),
            kine_limit=file_cfg.get("__nb_kine_limit__"),
        )

        msg = (
            f"NB 로거 등록 완료\n"
            f"- 현장: {company} / {site}\n"
            f"- 폴더: {folder_name}\n"
            f"- 마스터 CSV: {master_name}\n"
            f"- 원본 스캔: {len(sources)}개\n"
            f"- 신규 추가: {stats['appended']}행\n"
            f"- 중복(시간) 스킵: {stats['skipped_dup']}개\n"
            f"- 파싱 실패: {stats['failed']}개\n"
            f"- CSV 총: {stats['total_rows']}행"
        )
        return True, msg

    # ======================================================
    # 배터리 포맷 (UI 전용)
    # ======================================================
    def format_battery(self, value):
        """None/실패 → '—', 숫자(0 포함) → 'xx.xx %'."""
        if value is None or value == "":
            return "—"
        try:
            return f"{float(value):.2f} %"
        except Exception:
            return "—"

    # ======================================================
    # 배터리 갱신
    # ======================================================
    def refresh_battery_for_files(self, targets):
        """
        targets: iterable of (company, site, folder, filename)
        변환본 끝행만 읽음. 다건이면 병렬.
        """
        items = list(targets)
        if not items:
            return

        def _read(item):
            company, site, folder, filename = item
            path = self.get_convert_path(company, site, folder, filename)
            return item, self.battery_reader.read_last_battery(path)

        workers = min(8, max(1, len(items)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for fut in as_completed([ex.submit(_read, it) for it in items]):
                try:
                    (company, site, folder, filename), batt = fut.result()
                except Exception:
                    continue
                self.battery_cache[(company, site, folder, filename)] = batt
                self._ui_call(
                    self.ui.update_battery,
                    company, site, folder, filename,
                    self.format_battery(batt),
                )

    def refresh_all_battery_cache(self):
        self.refresh_battery_for_files(self.iter_config_files())

    # ======================================================
    # 변환 요청
    # ======================================================
    def _skip_unconfigured_file(self, company, site, filename_cfg) -> bool:
        """현장 플래그가 켜져 있고 센서 모드가 전부 PASS면 변환 대상에서 제외."""
        site_cfg = self.config.data.get(company, {}).get(site, {})
        if not isinstance(site_cfg, dict) or not site_cfg.get("__require_sensor_config__"):
            return False
        if not isinstance(filename_cfg, dict):
            return True
        if filename_cfg.get("__nb_mode__"):
            return False
        from core.sensor_processor import file_has_sensor_setup
        return not file_has_sensor_setup(filename_cfg)

    def convert_now(self):
        if self.is_converting:
            self.logger.log("이미 변환 작업이 진행 중입니다.", level="WARNING")
            return
        self.convert_stop_requested = False
        import threading
        t = threading.Thread(target=self._thread_convert, daemon=True)
        t.start()

    def convert_stop(self):
        """변환 중지 요청 — 대기 작업 취소, UI는 즉시 '중지 중' 표시"""
        if not self.is_converting:
            return
        self.convert_stop_requested = True
        self._ui_call(self.ui.update_status, "변환 중지 중...", None)
        self.logger.log("변환 중지", level="INFO")

    def _run_pool_convert(self, to_run, skipped=0, status_prefix="변환"):
        """파일 목록을 워커 풀로 변환. (converted, skipped, fill_applied, errors, converted_targets, completed)."""
        converted = 0
        fill_applied = 0
        errors = []
        completed_count = 0
        converted_targets = []
        if not to_run:
            return converted, skipped, fill_applied, errors, converted_targets, 0

        last_status_at = 0.0
        work_total = len(to_run)
        executor = ThreadPoolExecutor(max_workers=self.max_workers)
        future_to_file = {}
        try:
            for company, site, folder, filename in to_run:
                if self.convert_stop_requested:
                    break
                fut = executor.submit(
                    self._convert_single_file_safe,
                    company, site, folder, filename,
                )
                future_to_file[fut] = (company, site, folder, filename)

            for future in as_completed(future_to_file):
                company, site, folder, filename = future_to_file[future]
                completed_count += 1

                try:
                    if future.cancelled():
                        skipped += 1
                    else:
                        result = future.result()
                        if result == "converted":
                            converted += 1
                            converted_targets.append((company, site, folder, filename))
                        elif result == "fill":
                            converted += 1
                            fill_applied += 1
                            converted_targets.append((company, site, folder, filename))
                        elif result == "error":
                            errors.append((company, site, folder, filename))
                        else:
                            skipped += 1
                except Exception as e:
                    errors.append((company, site, folder, filename))
                    self._thread_safe_log(
                        f"변환 오류: {company}/{site}/{folder}/{filename} - {e}",
                        level="ERROR"
                    )

                now_ts = time.time()
                if now_ts - last_status_at >= 0.25 or completed_count == work_total:
                    last_status_at = now_ts
                    if self.convert_stop_requested:
                        status_msg = f"{status_prefix} 중지 중... {completed_count}/{work_total}"
                    else:
                        status_msg = f"{status_prefix} 중... {completed_count}/{work_total}"
                    self._ui_call(
                        self.ui.update_status,
                        status_msg,
                        completed_count / work_total if work_total else 1.0,
                    )

                if self.convert_stop_requested:
                    for f in future_to_file:
                        if not f.done():
                            f.cancel()
                    break
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

        return converted, skipped, fill_applied, errors, converted_targets, completed_count

    def _thread_convert(self):
        """멀티스레딩 변환 (ThreadPoolExecutor 사용)"""
        try:
            self.is_converting = True
            self.logger.skip_debug_file = True
            self._ui_call(self.ui.set_buttons_enabled, False)

            start = datetime.now()
            self._log_memory("convert_all_start")

            all_files = list(self.iter_config_files())
            total = len(all_files)

            self._thread_safe_log(
                f"{APP_FULL_NAME} 변환 시작 (파일 {total}개, 동시 {self.max_workers})",
                level="INFO"
            )

            if total == 0:
                self._thread_safe_log("변환할 파일이 없습니다.", level="INFO")
                self._ui_call(self.ui.update_status, "변환할 파일 없음", 1.0)
                return

            to_run = []
            skipped = 0
            cfg = self.config.data
            for company, site, folder, filename in all_files:
                folder_dict = (
                    cfg.get(company, {}).get(site, {}).get(folder, {})
                    if isinstance(cfg.get(company, {}).get(site, {}), dict)
                    else {}
                )
                file_cfg = folder_dict.get(filename, {}) if isinstance(folder_dict, dict) else {}
                if self._skip_unconfigured_file(company, site, file_cfg):
                    skipped += 1
                    continue
                to_run.append((company, site, folder, filename))

            if skipped:
                self._thread_safe_log(
                    f"센서 미설정 {skipped}개 즉시 스킵 (변환 대상 {len(to_run)}개)",
                    level="INFO",
                )

            if not to_run:
                self._thread_safe_log(
                    f"변환 완료: 변환 0 / 스킵 {skipped} / 오류 0",
                    level="INFO",
                )
                self._ui_call(self.ui.update_status, "변환 완료", 1.0)
                return

            converted, skipped, fill_applied, errors, converted_targets, completed_count = (
                self._run_pool_convert(to_run, skipped)
            )
            work_total = len(to_run)

            elapsed = (datetime.now() - start).seconds
            if self.convert_stop_requested:
                remaining = max(0, work_total - completed_count)
                self._thread_safe_log(
                    f"변환 중지: 변환 {converted} / 스킵 {skipped} / 오류 {len(errors)} "
                    f"(미처리 {remaining}, {elapsed}s)",
                    level="INFO",
                )
            else:
                self._thread_safe_log(
                    f"변환 완료: 변환 {converted} / 스킵 {skipped} / 오류 {len(errors)} "
                    f"(누락보충 {fill_applied}, {elapsed}s)",
                    level="INFO",
                )

            if errors:
                self._thread_safe_log(
                    f"오류 파일 ({len(errors)}개): "
                    + ", ".join([f"{c}/{s}/{f}/{n}" for c, s, f, n in errors[:10]]),
                    level="ERROR"
                )

            status_end = "변환 중지됨" if self.convert_stop_requested else "변환 완료"
            self._ui_call(self.ui.update_status, status_end, 1.0)

            if converted_targets:
                self.refresh_battery_for_files(converted_targets)
            self._log_memory("convert_all_end")

        except Exception as e:
            import traceback
            error_detail = f"{type(e).__name__}: {str(e)}"
            self._thread_safe_log(
                f"전체 변환 중 오류 발생: {error_detail}",
                level="ERROR"
            )
            self.logger.log(
                f"오류 상세 정보:\n{traceback.format_exc()}",
                level="DEBUG"
            )
            self._ui_call(self.ui.update_status, f"변환 오류: {error_detail[:50]}", 0)
        finally:
            self.logger.skip_debug_file = False
            self.is_converting = False
            self._ui_call(self.ui.set_buttons_enabled, True)

    def _convert_single_file_safe(self, company, site, folder, filename):
        """스레드 안전한 단일 파일 변환"""
        if self.convert_stop_requested:
            return "skipped"
        try:
            return self.file_processor.convert_file(
                company, site, folder, filename,
                stop_check=lambda: self.convert_stop_requested,
            )
        except Exception as e:
            self._thread_safe_log(
                f"파일 변환 실패 {company}/{site}/{folder}/{filename}: {e}",
                level="ERROR"
            )
            return "error"

    def _thread_safe_log(self, message, level="INFO"):
        """스레드 안전한 로그 (Logger → UI 콜백 한 경로만 사용)"""
        with self.convert_lock:
            self.logger.log(message, level=level)

    # ======================================================
    # 폴더 단위 변환
    # ======================================================
    def convert_folder(self, company, site, folder):
        """폴더 전체 변환 (Site 레벨 포함)"""
        if self.is_converting:
            self.logger.log("이미 변환 작업이 진행 중입니다.", level="WARNING")
            return
        self.convert_stop_requested = False
        import threading
        t = threading.Thread(target=self._thread_convert_folder, args=(company, site, folder), daemon=True)
        t.start()

    def _thread_convert_folder(self, company, site, folder):
        """폴더 전체 변환 스레드 (병렬)"""
        try:
            self.is_converting = True
            self.logger.skip_debug_file = True
            self._ui_call(self.ui.set_buttons_enabled, False)
            
            start = datetime.now()

            self.logger.log(
                f"폴더 변환 시작: {company}/{site}/{folder} (동시 {self.max_workers})",
                level="INFO"
            )

            folder_dict = self.config.data.get(company, {}).get(site, {}).get(folder, {})
            files = [f for f in folder_dict.keys() if f.lower().endswith(".csv") and not f.startswith("__")]

            to_run = []
            skipped = 0
            for filename in files:
                file_cfg = folder_dict.get(filename, {}) if isinstance(folder_dict, dict) else {}
                if self._skip_unconfigured_file(company, site, file_cfg):
                    skipped += 1
                    continue
                to_run.append((company, site, folder, filename))

            if skipped:
                self.logger.log(
                    f"센서 미설정 {skipped}개 즉시 스킵 (변환 대상 {len(to_run)}개)",
                    level="INFO",
                )

            converted, skipped, fill_applied, errors, converted_targets, _completed = (
                self._run_pool_convert(to_run, skipped, status_prefix="폴더 변환")
            )

            elapsed = (datetime.now() - start).seconds
            if self.convert_stop_requested:
                self.logger.log(
                    f"폴더 변환 중지: {company}/{site}/{folder} — "
                    f"변환 {converted} / 스킵 {skipped} ({elapsed}s)",
                    level="INFO",
                )
            else:
                self.logger.log(
                    f"폴더 변환 완료: {company}/{site}/{folder} — "
                    f"변환 {converted} / 스킵 {skipped} (누락보충 {fill_applied}, {elapsed}s)",
                    level="INFO",
                )

            status_end = "폴더 변환 중지됨" if self.convert_stop_requested else f"폴더 변환 완료: {folder}"
            self._ui_call(self.ui.update_status, status_end, 1.0)
            if converted_targets:
                self.refresh_battery_for_files(converted_targets)

        except Exception as e:
            self.logger.log(
                f"폴더 변환 중 오류 발생: {e}",
                level="ERROR"
            )
            self._ui_call(self.ui.update_status, "변환 오류 발생", 0)
        finally:
            self.logger.skip_debug_file = False
            self.is_converting = False
            self._ui_call(self.ui.set_buttons_enabled, True)

    # ======================================================
    # 카테고리(대분류/소분류) 단위 일괄 변환
    # ======================================================

    def convert_files_batch(self, files_list, label="일괄"):
        """[(company, site, folder, filename), ...] 리스트를 일괄 변환.
        우클릭 메뉴의 '대분류 업로드' / '소분류 업로드'에서 호출.
        """
        if self.is_converting:
            self.logger.log("이미 변환 작업이 진행 중입니다.", level="WARNING")
            return
        if not files_list:
            return
        self.convert_stop_requested = False
        import threading
        t = threading.Thread(
            target=self._thread_convert_batch,
            args=(files_list, label),
            daemon=True
        )
        t.start()

    def _thread_convert_batch(self, files_list, label="일괄"):
        try:
            self.is_converting = True
            self.logger.skip_debug_file = True
            self._ui_call(self.ui.set_buttons_enabled, False)
            start = datetime.now()

            to_run = []
            skipped = 0
            for company, site, folder, filename in files_list:
                folder_dict = self.config.data.get(company, {}).get(site, {}).get(folder, {})
                file_cfg = folder_dict.get(filename, {}) if isinstance(folder_dict, dict) else {}
                if self._skip_unconfigured_file(company, site, file_cfg):
                    skipped += 1
                    continue
                to_run.append((company, site, folder, filename))

            self.logger.log(
                f"{label} 변환 시작: {len(files_list)}개 파일 (동시 {self.max_workers})",
                level="INFO",
            )

            converted, skipped, fill_applied, errors, converted_targets, _completed = (
                self._run_pool_convert(to_run, skipped, status_prefix=f"{label} 변환")
            )

            elapsed = (datetime.now() - start).total_seconds()
            fill_info = f", 누락보충 {fill_applied}" if fill_applied else ""
            err_info = f" / 오류 {len(errors)}" if errors else ""
            if self.convert_stop_requested:
                msg = (f"{label} 변환 중지: 변환 {converted} / 스킵 {skipped}"
                       f"{fill_info}{err_info} ({elapsed:.1f}s)")
            else:
                msg = (f"{label} 변환 완료: 변환 {converted} / 스킵 {skipped}"
                       f"{fill_info}{err_info} ({elapsed:.1f}s)")
            self.logger.log(msg, level="INFO")
            self._ui_call(self.ui.update_status, msg, 1.0)
            if converted_targets:
                self.refresh_battery_for_files(converted_targets)

        except Exception as e:
            self.logger.log(f"{label} 변환 오류: {e}", level="ERROR")
            self._ui_call(self.ui.update_status, "변환 오류 발생", 0)
        finally:
            self.logger.skip_debug_file = False
            self.is_converting = False
            self._ui_call(self.ui.set_buttons_enabled, True)

    # ======================================================
    # 파일 단위 변환
    # ======================================================
    def convert_single_file(self, company, site, folder, filename):
        """단일 파일 변환 (Site 레벨 포함)"""
        if self.is_converting:
            self.logger.log("이미 변환 작업이 진행 중입니다.", level="WARNING")
            return
        
        import threading
        t = threading.Thread(target=self._thread_convert_file, args=(company, site, folder, filename), daemon=True)
        t.start()

    def _thread_convert_file(self, company, site, folder, filename):
        """단일 파일 변환 스레드 (Site 레벨 포함)"""
        try:
            self.is_converting = True
            self.logger.skip_debug_file = True
            self._ui_call(self.ui.set_buttons_enabled, False)
            
            start = datetime.now()

            self.logger.log(
                f"파일 변환 시작: {company}/{site}/{folder}/{filename}",
                level="INFO"
            )

            self._ui_call(self.ui.update_status, f"파일 변환 중... {filename}", 0.5)
            
            result = self.file_processor.convert_file(company, site, folder, filename)

            elapsed = (datetime.now() - start).seconds

            if result in ("converted", "fill"):
                fill_text = " (누락 보정 적용)" if result == "fill" else ""
                self.logger.log(
                    f"파일 변환 완료: {company}/{site}/{folder}/{filename}{fill_text}\n"
                    f"- 소요 시간: {elapsed}s",
                    level="INFO"
                )
                self._ui_call(self.ui.update_status, f"파일 변환 완료: {filename}", 1.0)
            else:
                self.logger.log(
                    f"파일 변환 스킵: {company}/{site}/{folder}/{filename}",
                    level="INFO"
                )
                self._ui_call(self.ui.update_status, f"파일 변환 스킵: {filename}", 1.0)

            self.refresh_battery_for_files([(company, site, folder, filename)])

        except Exception as e:
            self.logger.log(
                f"파일 변환 중 오류 발생: {e}",
                level="ERROR"
            )
            self._ui_call(self.ui.update_status, "변환 오류 발생", 0)
        finally:
            self.logger.skip_debug_file = False
            self.is_converting = False
            self._ui_call(self.ui.set_buttons_enabled, True)

    def _log_memory(self, stage, extra=None):
        """
        메모리 로깅 헬퍼
        ENABLE_MEMORY_TRACKING=False면 자동 무시
        """
        if self.mem_tracker:
            self.mem_tracker.log(stage, extra)


    # ======================================================
    # 원본 정리 (cutoff 이전 행 삭제, 헤더 유지)
    # ======================================================
    def trim_source_files(self):
        """도구 → 원본 정리: CSV 복수 선택 후 지정 시각 이전 행 삭제."""
        from ui.trim_time_dialog import show_trim_time_dialog, parse_datetime_safe

        initial_dir = r"C:\cat\data\csv"
        if not os.path.isdir(initial_dir):
            initial_dir = str(self.base_dir)

        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="정리할 원본 CSV 선택",
            initialdir=initial_dir,
            filetypes=[("CSV", "*.csv"), ("모든 파일", "*.*")],
        )
        if not paths:
            return

        initial = self._last_trim_cutoff or datetime.now().strftime("%Y-%m-%d 00:00")
        value = show_trim_time_dialog(
            self.root,
            initial,
            title="원본 정리",
            hint="이 시각 이전 행을 삭제합니다 (헤더는 유지, 해당 시각부터는 남김)",
        )
        if not value:
            return
        cutoff = parse_datetime_safe(value)
        if cutoff is None:
            messagebox.showerror("오류", "시간을 해석할 수 없습니다.", parent=self.root)
            return

        names = [os.path.basename(p) for p in paths]
        preview = "\n".join(names[:8])
        extra = f"\n… 외 {len(names) - 8}개" if len(names) > 8 else ""
        if not messagebox.askyesno(
            "원본 정리 확인",
            f"{len(paths)}개 원본에서 {value} 이전 행을 삭제합니다.\n"
            "되돌릴 수 없습니다.\n\n"
            f"{preview}{extra}",
            parent=self.root,
        ):
            return

        ok_n = 0
        deleted_total = 0
        failed = []
        for path in paths:
            ok, n = self.file_processor.trim_source_before_time(path, cutoff)
            if ok:
                ok_n += 1
                deleted_total += n
            else:
                failed.append(os.path.basename(path))

        self._last_trim_cutoff = value
        self._save_last_trim_cutoff(self._last_trim_cutoff)

        msg = f"완료: {ok_n}개 파일, 삭제 {deleted_total}행"
        if failed:
            msg += f"\n실패: {', '.join(failed)}"
        messagebox.showinfo("원본 정리", msg, parent=self.root)

    # ======================================================
    # 변환본 시간 이후 삭제
    # ======================================================
    def _load_last_trim_cutoff(self):
        """마지막 사용한 삭제 시작 시간 로드 (프로그램 재실행 후에도 유지)"""
        prefs_path = os.path.join(self.base_dir, "convert_pro3_prefs.json")
        try:
            if os.path.exists(prefs_path):
                import json
                with open(prefs_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data.get("last_trim_cutoff", "")
        except Exception:
            pass
        return ""

    def _save_last_trim_cutoff(self, value):
        """마지막 사용한 삭제 시작 시간 저장"""
        prefs_path = os.path.join(self.base_dir, "convert_pro3_prefs.json")
        try:
            import json
            data = {}
            if os.path.exists(prefs_path):
                with open(prefs_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            data["last_trim_cutoff"] = value
            with open(prefs_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            if self.logger:
                self.logger.log(f"prefs 저장 실패: {e}", level="WARN")

    def trim_converted_file(self, company, site, folder, filename):
        """변환본에서 지정 시간 이후(~끝) 데이터 삭제 (우클릭 메뉴용)"""
        from ui.trim_time_dialog import show_trim_time_dialog, parse_datetime_safe
        out_path = self.get_convert_path(company, site, folder, filename)
        if not os.path.exists(out_path):
            messagebox.showwarning(
                "안내",
                f"변환본이 없습니다.\n{out_path}",
                parent=self.root
            )
            return

        # 기본값: 이전 사용값 → 없으면 현재 날짜 00:00 (YYYY-MM-DD HH:MM 고정 형식)
        initial = (self._last_trim_cutoff if self._last_trim_cutoff
                   else datetime.now().strftime("%Y-%m-%d 00:00"))
        value = show_trim_time_dialog(self.root, initial)
        if value is None or not value.strip():
            return

        cutoff = parse_datetime_safe(value)
        if cutoff is None:
            messagebox.showerror(
                "입력 오류",
                "시간 형식을 확인해주세요. (YYYY-MM-DD HH:MM)",
                parent=self.root
            )
            return

        if not messagebox.askyesno(
            "삭제 확인",
            f"'{cutoff.strftime('%Y-%m-%d %H:%M')}'부터 끝까지 삭제합니다.\n"
            f"이 작업은 되돌릴 수 없습니다.\n\n계속하시겠습니까?",
            parent=self.root
        ):
            return

        ok, deleted_count = self.file_processor.trim_converted_from_time(out_path, cutoff)
        if ok:
            self._last_trim_cutoff = value  # YYYY-MM-DD HH:MM 형식 그대로 저장
            self._save_last_trim_cutoff(self._last_trim_cutoff)
            messagebox.showinfo(
                "완료",
                f"{deleted_count}행이 삭제되었습니다.",
                parent=self.root
            )
            self.refresh_battery_for_files([(company, site, folder, filename)])
            self.ui.refresh_tree()
        else:
            messagebox.showerror(
                "오류",
                "변환본 삭제 중 오류가 발생했습니다.",
                parent=self.root
            )

    def trim_converted_files_multi(self, file_infos: list):
        """
        다중 파일 일괄 변환본 시간 이후 삭제.
        - 다이얼로그는 딱 1번만 띄운다.
        - 확인 후 file_infos 순서대로 처리.
        """
        from ui.trim_time_dialog import show_trim_time_dialog, parse_datetime_safe

        if not file_infos:
            return

        # 1) 시간 선택 (1회)
        initial = (self._last_trim_cutoff if self._last_trim_cutoff
                   else datetime.now().strftime("%Y-%m-%d 00:00"))
        value = show_trim_time_dialog(self.root, initial)
        if value is None or not value.strip():
            return

        cutoff = parse_datetime_safe(value)
        if cutoff is None:
            messagebox.showerror(
                "입력 오류",
                "시간 형식을 확인해주세요. (YYYY-MM-DD HH:MM)",
                parent=self.root,
            )
            return

        # 2) 한 번에 확인
        names = "\n".join(f"  - {fi['filename']}" for fi in file_infos)
        if not messagebox.askyesno(
            "삭제 확인",
            f"'{cutoff.strftime('%Y-%m-%d %H:%M')}'부터 끝까지 삭제합니다.\n"
            f"이 작업은 되돌릴 수 없습니다.\n\n대상 파일 ({len(file_infos)}개):\n{names}\n\n계속하시겠습니까?",
            parent=self.root,
        ):
            return

        # 3) 순차 처리
        success, fail, total_deleted = 0, 0, 0
        refresh_targets = []
        for fi in file_infos:
            company, site, folder, filename = fi["company"], fi["site"], fi["folder"], fi["filename"]
            out_path = self.get_convert_path(company, site, folder, filename)
            if not os.path.exists(out_path):
                fail += 1
                self.logger.log(f"[Trim] 변환본 없음: {filename}", level="WARN")
                continue
            ok, deleted_count = self.file_processor.trim_converted_from_time(out_path, cutoff)
            if ok:
                success += 1
                total_deleted += deleted_count
                refresh_targets.append((company, site, folder, filename))
            else:
                fail += 1
                self.logger.log(f"[Trim] 처리 오류: {filename}", level="ERROR")

        self._last_trim_cutoff = value
        self._save_last_trim_cutoff(self._last_trim_cutoff)

        msg = f"완료: {success}개 파일, 총 {total_deleted}행 삭제."
        if fail:
            msg += f"\n실패/건너뜀: {fail}개"
        messagebox.showinfo("완료", msg, parent=self.root)

        if refresh_targets:
            self.refresh_battery_for_files(refresh_targets)
            self.ui.refresh_tree()

    # ======================================================
    # 기타 UI 연동
    # ======================================================
    def create_csv(self):
        self.logger.log("[Controller] CSV 생성 기능 준비 중")

    def open_channel_settings(self, company, site, folder, filename):
        """채널 설정 UI 열기 (Site 레벨 포함) - 중복 방지"""
        # 파일 고유 키 생성
        file_key = f"{company}/{site}/{folder}/{filename}"
        
        # 이미 열린 창이 있는지 확인
        if file_key in self.open_settings_windows:
            existing_window = self.open_settings_windows[file_key]
            try:
                # 창이 아직 존재하면 포커스
                existing_window.win.lift()
                existing_window.win.focus_force()
                self.logger.log(f"센서 설정 창이 이미 열려있습니다: {file_key}", level="INFO")
                return
            except:
                # 창이 닫혔으면 딕셔너리에서 제거
                del self.open_settings_windows[file_key]
        
        # 새 창 열기
        settings_window = ChannelSettingsUI(self.ui.root, self, company, site, folder, filename)
        self.open_settings_windows[file_key] = settings_window
        
        # 창이 닫힐 때 딕셔너리에서 제거하는 콜백 등록
        def on_close():
            if file_key in self.open_settings_windows:
                del self.open_settings_windows[file_key]
            try:
                settings_window.win.destroy()
            except:
                pass
        
        settings_window.win.protocol("WM_DELETE_WINDOW", on_close)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    # ============================================
    # 단일 인스턴스 체크 (중복 실행 방지)
    # ============================================
    import tempfile
    
    lock_file_path = os.path.join(tempfile.gettempdir(), 'ConvertPro3.lock')
    lock_file = None
    
    try:
        if sys.platform == 'win32':
            # Windows: 파일 잠금 사용
            import msvcrt
            try:
                lock_file = open(lock_file_path, 'w')
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except (IOError, OSError):
                # 이미 실행 중
                root = tk.Tk()
                root.withdraw()
                messagebox.showerror(
                    APP_NAME,
                    f"{APP_NAME}이(가) 이미 실행 중입니다.\n\n"
                    "작업 표시줄에서 실행 중인 프로그램을 확인하세요."
                )
                sys.exit(1)
        else:
            # Linux/Mac: fcntl 사용
            import fcntl
            lock_file = open(lock_file_path, 'w')
            fcntl.lockf(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        
        # 정상 실행
        ConvertPro3App().run()
        
    except BlockingIOError:
        # 이미 실행 중
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            APP_NAME,
            f"{APP_NAME}이(가) 이미 실행 중입니다."
        )
        sys.exit(1)
    finally:
        # 프로그램 종료 시 잠금 해제
        if lock_file:
            try:
                if sys.platform == 'win32':
                    import msvcrt
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                lock_file.close()
                os.remove(lock_file_path)
            except:
                pass
