"""Native entry point. All business services are usable without importing pywebview."""
from pathlib import Path
import csv
import html
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import threading
import time
import uuid
from app_info import APP_NAME, VERSION
from app_paths import AppPaths, resource_dir
from schedule_domain import MAX_BYTES, UnsupportedSchemaError, empty_snapshot, parse_snapshot, timestamp, today
from storage import SnapshotStore, atomic_bytes, encode
from document_engine import document_model, generate_document
from document_layout import build_plan
import installation
import updater
from native_workers import convert_bounded, independent_environment
from hwp_validation import validate_hwp


class DesktopApi:
    def __init__(self, paths=None):
        self._paths = paths or AppPaths.current()
        self._store = SnapshotStore(self._paths)
        self._window = None
        self._lock = threading.RLock()
        self._busy = False
        self._output_error = ''
        self._installed = None
        self._ready_result = None
        self._update_token = None
        self._last_output = None
        self._editing = False
        self._allow_close = False
        try:
            self._ensure_output()
            self._prepare_manuals()
        except OSError as error:
            self._output_error = '출력 폴더 또는 사용 안내를 준비하지 못했습니다. ' + str(error)

    def _ensure_output(self):
        self._paths.ensure_output()

    def _prepare_manuals(self):
        def refresh(name, content):
            path = self._paths.output / name
            if not path.is_file() or path.read_bytes() != content:
                atomic_bytes(path, content)
        manual = (resource_dir() / 'assets' / 'manual.html').read_text(encoding='utf-8')
        manual = manual.replace('{{OUTPUT_PATH}}', html.escape(str(self._paths.output)))
        manual = manual.replace('{{DATA_PATH}}', html.escape(str(self._paths.data)))
        manual = manual.replace('{{APP_PATH}}', html.escape(str(self._paths.installation)))
        refresh('먼저_읽어주세요.html', manual.encode('utf-8'))
        plain = (resource_dir() / '사용설명서.txt').read_text(encoding='utf-8-sig')
        refresh('사용설명서.txt', plain.encode('utf-8-sig'))
        quick = (resource_dir() / '처음사용_5분안내.html').read_bytes()
        refresh('처음사용_5분안내.html', quick)

    def _failure(self, error):
        logging.exception('Desktop operation failed')
        return {'success': False, 'message': str(error)}

    def bootstrap(self):
        result = {'success': True, 'version': VERSION, 'outputPath': str(self._paths.output),
                  'dataPath': str(self._paths.data), 'appPath': str(self._paths.installation),
                  'outputError': self._output_error, 'recovery': None, 'readOnly': False}
        try:
            result['snapshot'] = self._store.load()
            result['recovery'] = self._store.recovery
            if self._update_token:
                result['updateView'] = updater.read_update_view(self._paths, self._update_token)
        except Exception as error:
            kind = 'version' if isinstance(error, UnsupportedSchemaError) else 'access' if isinstance(error, OSError) else 'restore'
            result.update(snapshot=empty_snapshot(), readOnly=True, recoveryKind=kind, recoveryError=str(error))
        failure = self._paths.updates / 'last_failure.txt'
        if not self._update_token:
            try:
                with failure.open(encoding='utf-8') as stream:
                    result['updateWarning'] = stream.read(2000)
            except FileNotFoundError:
                pass
            except (OSError, UnicodeError):
                logging.warning('Previous update message is unreadable')
        return result

    def ready(self):
        with self._lock:
            if self._ready_result is not None:
                return self._ready_result
            result = self._activate_ready()
            if self._installed is not None and result['success']:
                self._ready_result = result
            return result

    def _activate_ready(self):
        try:
            if self._installed is not None and self.bootstrap()['readOnly']:
                raise ValueError('새 버전에서 일정 데이터를 읽지 못해 기존 바로가기를 유지합니다.')
            previous_version = None
            if self._installed is not None:
                try:
                    from launch_registry import read_record
                    record = read_record(self._paths)
                    previous_version = record.get('version')
                    if previous_version == VERSION:
                        previous_version = (record.get('previous') or {}).get('version')
                except (OSError, ValueError, AttributeError):
                    pass
                installation.activate(self._paths, self._installed, token=self._update_token)
            if self._update_token:
                atomic_bytes(self._paths.updates / (self._update_token + '.ready'), b'ready')
                failure = self._paths.updates / 'last_failure.txt'
                try:
                    failure.unlink(missing_ok=True)
                except OSError:
                    logging.warning('Previous update notice could not be removed')
            if self._installed is not None and not getattr(self, '_test_mode', False) and not getattr(self, '_entry_cleanup_started', False):
                self._entry_cleanup_started = True
                try:
                    import subprocess
                    subprocess.Popen([str(self._installed), '--archive-desktop-entry'],
                        env=independent_environment(), creationflags=subprocess.CREATE_NO_WINDOW)
                except OSError:
                    logging.warning('Legacy desktop entry archive could not start', exc_info=True)
            receipt = []
            if self._installed is not None:
                try:
                    receipt = updater.release_receipt(self._paths, previous_version)
                except (OSError, ValueError):
                    logging.warning('Update history unavailable', exc_info=True)
            return {'success': True, 'receipt': receipt, 'checkForUpdates': bool(getattr(sys, 'frozen', False)
                    and not self._update_token and not getattr(self, '_test_mode', False))}
        except Exception as error:
            return self._failure(error)

    def save_persistent_data(self, content, expected_revision):
        try:
            with self._lock:
                if self._busy:
                    raise ValueError('문서 저장 또는 업데이트가 끝난 뒤 다시 저장해 주세요.')
                snapshot = self._store.save(parse_snapshot(content), expected_revision)
            return {'success': True, 'snapshot': snapshot}
        except Exception as error:
            return self._failure(error)

    def restore_data(self, content, expected_revision):
        try:
            with self._lock:
                if self._busy:
                    raise ValueError('진행 중인 작업이 끝난 뒤 복원해 주세요.')
                snapshot = self._store.import_snapshot(parse_snapshot(content), expected_revision)
            return {'success': True, 'snapshot': snapshot}
        except Exception as error:
            return self._failure(error)

    def preview_restore(self, content):
        try:
            snapshot = parse_snapshot(content)
            dates = sorted(e['date'] for e in snapshot['events'])
            return {'success': True, 'count': len(snapshot['events']), 'trashCount': len(snapshot['deletedEvents']),
                    'savedAt': snapshot['savedAt'], 'firstDate': dates[0] if dates else '', 'lastDate': dates[-1] if dates else ''}
        except Exception as error:
            return self._failure(error)

    def backup_data(self):
        try:
            snapshot = self._store.load()
            path = self._paths.output / '데이터백업' / ('일정데이터_' + self._stamp() + '.json')
            atomic_bytes(path, encode(snapshot))
            self._show_file(path)
            return {'success': True, 'path': str(path), 'message': '일정과 업무 메모를 함께 백업했습니다.'}
        except Exception as error:
            return self._failure(error)

    def list_backups(self):
        try:
            path = self._paths.database
            return {'success': True, 'items': self._store.list_backups(), 'limitBytes': MAX_BYTES,
                    'usedBytes': path.stat().st_size if path.is_file() else 0}
        except OSError as error:
            return self._failure(error)

    def archive_year(self, year, expected_revision):
        try:
            if type(year) is not int or not 1900 <= year < int(today()[:4]):
                raise ValueError('지난 연도를 선택해 주세요.')
            with self._lock:
                current = self._store.load()
                if self._busy or current['revision'] != expected_revision:
                    raise ValueError('일정이 변경되었거나 다른 작업이 진행 중입니다. 다시 확인해 주세요.')
                archive = {**current}
                for key in ('events', 'deletedEvents'):
                    archive[key] = [e for e in current[key] if int(e['date'][:4]) == year]
                    current[key] = [e for e in current[key] if int(e['date'][:4]) != year]
                if not (archive['events'] or archive['deletedEvents']):
                    raise ValueError('보관할 일정이 없습니다.')
                folder = self._paths.output / '데이터백업'
                path = folder / f'{year}년_일정보관_{self._stamp()}.json'
                atomic_bytes(path, encode(archive))
                if parse_snapshot(path.read_text('utf-8')) != archive:
                    raise ValueError('연도별 백업을 확인하지 못했습니다. 일정을 유지합니다.')
                snapshot = self._store.save(current, expected_revision)
            return {'success': True, 'snapshot': snapshot, 'path': str(path)}
        except Exception as error:
            return self._failure(error)

    def get_backup(self, identifier):
        try:
            return {'success': True, 'content': encode(self._store.read_backup(identifier)).decode('utf-8')}
        except Exception as error:
            return self._failure(error)

    def preview_document(self, request):
        try:
            snapshot = self._store.load()
            return {'success': True, 'plan': build_plan(document_model(snapshot, request)), 'revision': snapshot['revision']}
        except Exception as error:
            return self._failure(error)

    def export_document(self, request, file_format='hwp'):
        if not self._lock.acquire(blocking=False):
            return {'success': False, 'message': '다른 저장 작업이 진행 중입니다.'}
        if self._busy:
            self._lock.release()
            return {'success': False, 'message': '다른 작업이 진행 중입니다.'}
        self._busy = True
        try:
            if file_format not in ('hwpx', 'hwp'):
                raise ValueError('출력 파일 형식이 올바르지 않습니다.')
            model = document_model(self._store.load(), request)
            folder = {'daily': '일일일정', 'weekly': '주간일정', 'monthly': '월간일정'}[model['view']]
            filename = folder + '_' + model['start'] + '_' + self._stamp() + '.hwpx'
            path = self._paths.output / folder / filename
            result = generate_document(model, path)
            fallback = False
            warning = ''
            if file_format == 'hwp':
                target = path.with_suffix('.hwp')
                try:
                    ok, warning = convert_bounded(path, target)
                    if ok:
                        validate_hwp(target)
                except Exception:
                    logging.exception('HWP conversion or validation failed; preserve intermediate HWPX')
                    ok, warning = False, '한글 변환 결과를 확인하지 못했습니다. 한글 설치와 파일 접근 승인을 확인해 주세요.'
                if ok:
                    intermediate = path
                    path = target
                    try:
                        intermediate.unlink()
                    except OSError:
                        logging.warning('HWP saved; intermediate HWPX could not be removed: %s', intermediate)
                else:
                    fallback = True
                    # Keep only valid output; an incomplete HWP is not a usable fallback.
                    if target.exists():
                        try:
                            target.unlink()
                        except OSError:
                            logging.warning('Incomplete HWP could not be removed: %s', target)
            self._last_output = path
            self._show_file(path)
            return {'success': not fallback, 'path': str(path), 'filename': path.name, 'pages': result['pages'],
                    'requestedFormat': file_format, 'actualFormat': path.suffix[1:],
                    'fallback': fallback, 'message': ('HWP 저장에 실패했습니다. ' + warning +
                    '\n작업 내용은 HWPX 중간 문서로 보관했습니다. 한글에서 열어 [다른 이름으로 저장] → [한글 문서 (*.hwp)]를 선택해 주세요.') if fallback else
                    f'{folder} {file_format.upper()} 문서를 저장했습니다.'}
        except Exception as error:
            return self._failure(error)
        finally:
            self._busy = False
            self._lock.release()

    def export_csv(self):
        try:
            stream = io.StringIO(newline='')
            writer = csv.writer(stream)
            writer.writerow(['일자', '시작', '종료', '행사명', '장소', '주관부서', '참석 구분', '중요도', '상태'])
            for event in sorted(self._store.load()['events'], key=lambda e: (e['date'], e['time'])):
                values = [event[k] for k in ('date', 'time', 'endTime', 'title', 'place', 'dept', 'attendee', 'priority', 'status')]
                values[6:] = [{'gunsu': '군수님 참석', 'v_gunsu': '부군수님 참석', 'general': '일반 행사'}[event['attendee']],
                              {'normal': '일반', 'important': '중요'}[event['priority']],
                              {'confirmed': '확정', 'tentative': '미확정', 'cancelled': '취소'}[event['status']]]
                writer.writerow(["'" + v if v.lstrip().startswith(('=', '+', '-', '@')) else v for v in values])
            path = self._paths.output / ('전체일정_' + self._stamp() + '.csv')
            atomic_bytes(path, stream.getvalue().encode('utf-8-sig'))
            self._show_file(path)
            return {'success': True, 'path': str(path), 'message': '전체 일정 목록을 저장했습니다. 내부 메모는 포함하지 않았습니다.'}
        except Exception as error:
            return self._failure(error)

    def open_export_folder(self):
        try:
            self._ensure_output()
            if os.name == 'nt':
                os.startfile(self._paths.output)
            return {'success': True}
        except Exception as error:
            return self._failure(error)

    def open_last_output(self):
        if self._last_output is None or not self._last_output.is_file():
            return {'success': False, 'message': '아직 저장한 문서가 없습니다.'}
        self._show_file(self._last_output)
        return {'success': True}

    def open_manual(self):
        try:
            self._ensure_output()
            if not (self._paths.output / '먼저_읽어주세요.html').is_file():
                self._prepare_manuals()
            if os.name == 'nt':
                os.startfile(self._paths.output / '먼저_읽어주세요.html')
            return {'success': True}
        except Exception as error:
            return self._failure(error)

    def check_update(self):
        return updater.check_for_updates()

    def open_release_page(self):
        try:
            os.startfile(updater.RELEASE_PAGE)
            return {'success': True}
        except OSError as error:
            return self._failure(error)

    def release_history(self):
        try:
            return {'success': True, 'notes': updater.release_history()}
        except (OSError, ValueError) as error:
            return self._failure(error)

    def acknowledge_update(self):
        try:
            with self._lock:
                atomic_bytes(self._paths.updates / 'seen-version.txt', VERSION.encode())
                if self._ready_result is not None:
                    self._ready_result['receipt'] = []
            return {'success': True}
        except OSError as error:
            return self._failure(error)

    def apply_update(self, version=None, digest=None, schedule_view=None):
        with self._lock:
            if self._busy or self._editing:
                return {'success': False, 'message': '현재 작업이 끝난 뒤 업데이트해 주세요.'}
            try:
                snapshot = self._store.load()
            except (OSError, ValueError):
                return {'success': False, 'message': '일정 데이터를 먼저 복원한 뒤 업데이트해 주세요. 원본과 백업은 유지됩니다.'}
            self._busy = True
        result = updater.prepare_update(self._paths, version, digest, schedule_view, snapshot)
        if result['success'] and self._window is not None:
            def close_later():
                time.sleep(1)
                self._allow_close = True
                self._window.destroy()
            threading.Thread(target=close_later, daemon=True).start()
        else:
            self._busy = False
        return result

    def _stamp(self):
        return timestamp().replace(':', '').replace('-', '').replace('+0900', '') + '_' + uuid.uuid4().hex[:8]

    def _show_file(self, path):
        if os.name == 'nt':
            import subprocess
            try:
                subprocess.Popen(['explorer.exe', '/select,', str(path)])
            except OSError:
                logging.exception('Output saved but Explorer could not be opened')

    def set_editing(self, value):
        if type(value) is not bool:
            return {'success': False, 'message': '잘못된 편집 상태'}
        self._editing = value
        return {'success': True}

    def _closing(self):
        if self._allow_close:
            return True
        if self._busy or not self._lock.acquire(blocking=False):
            _notify('저장 작업이 진행 중입니다. 완료된 뒤 프로그램을 닫아 주세요.')
            return False
        self._lock.release()
        if self._editing:
            _notify('일정 입력 창이 열려 있습니다. 먼저 저장하거나 입력 창의 닫기를 눌러 주세요.')
            return False
        return True


def _notify(message):
    if os.name == 'nt':
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x40)
    else:
        print(message)


def _retry_after_closing():
    """The user closes the existing app normally; never discard an open edit."""
    import ctypes
    return ctypes.windll.user32.MessageBoxW(None,
        '기존 일정 관리 프로그램이 열려 있습니다.\n\n'
        '입력 중인 내용을 저장하고 기존 창을 닫은 뒤 [다시 시도]를 누르세요.\n'
        '설치를 취소해도 기존 프로그램과 일정은 그대로 유지됩니다.',
        APP_NAME + ' · 설치 및 업데이트', 0x40 | 0x5) == 4


def _launch_installed(target, token=None, probe=None, preserve=False):
    import subprocess
    arguments = [str(target)] + (['--update-token', token] if token else [])
    if probe is not None:
        arguments += ['--upgrade-smoke-test' if preserve else '--install-smoke-test', str(probe)]
    subprocess.Popen(arguments, env=independent_environment(),
                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def main():
    # Worker dispatch precedes WebView imports so helpers never open another GUI.
    if len(sys.argv) == 3 and sys.argv[1] == '--smoke-test':
        from smoke import run
        run(sys.argv[2])
        return
    if len(sys.argv) == 5 and sys.argv[1] == '--convert-hwp':
        from hwpx_generator import convert_hwpx_to_hwp
        ok, message = convert_hwpx_to_hwp(sys.argv[2], sys.argv[3])
        atomic_bytes(sys.argv[4], json.dumps({'success': ok, 'message': message}).encode('utf-8'))
        return
    update_smoke = len(sys.argv) == 4 and sys.argv[1] == '--update-smoke-test'
    migration_smoke = len(sys.argv) == 3 and sys.argv[1] == '--migrate-smoke-test'
    preserve_smoke = update_smoke or len(sys.argv) == 3 and sys.argv[1] == '--upgrade-smoke-test'
    install_smoke = len(sys.argv) == 3 and sys.argv[1] in ('--install-smoke-test', '--upgrade-smoke-test')
    ui_smoke = Path(sys.argv[2]) if update_smoke or len(sys.argv) == 3 and sys.argv[1] in ('--ui-smoke-test', '--install-smoke-test', '--upgrade-smoke-test') else None
    paths = AppPaths.isolated(Path(sys.argv[2])) if migration_smoke else AppPaths.isolated(ui_smoke) if ui_smoke else AppPaths.current()
    paths.ensure_data()
    handler = RotatingFileHandler(paths.data / 'application.log', maxBytes=1024 * 1024, backupCount=3, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, handlers=[handler], format='%(asctime)s %(levelname)s %(message)s')
    if len(sys.argv) == 3 and sys.argv[1] == '--monitor-update':
        updater.monitor_update(paths, sys.argv[2])
        return
    if migration_smoke or len(sys.argv) == 2 and sys.argv[1] == '--archive-desktop-entry':
        try:
            installation.archive_legacy_desktop_entry(paths)
        except Exception:
            if migration_smoke:
                raise
            # Optional housekeeping must not interrupt a working application.
            logging.warning('Legacy desktop EXE could not be archived; leave it in place', exc_info=True)
        return
    token = sys.argv[3] if update_smoke else sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == '--update-token' else None
    if token is not None and not re.fullmatch(r'[0-9a-f]{32}', token):
        raise ValueError('잘못된 업데이트 작업 정보')
    instance = installation.SingleInstance()
    deadline = time.monotonic() + (20 if token else 0)
    while not ui_smoke and not instance.acquire():
        if time.monotonic() >= deadline:
            if (os.name == 'nt' and getattr(sys, 'frozen', False) and not token and
                    Path(sys.executable).resolve() != installation.executable_for(paths).resolve()):
                if _retry_after_closing():
                    continue
                return
            _notify('일정 관리 프로그램이 이미 실행 중입니다. 작업 표시줄에서 열린 창을 확인해 주세요.')
            return
        time.sleep(0.5)
    try:
        try:
            installed = installation.prepare_installation(paths) if not ui_smoke or install_smoke or update_smoke else None
            if installed is not None and Path(sys.executable).resolve() != installed.resolve() and not token:
                instance.close()
                _launch_installed(installed, token, ui_smoke if install_smoke else None, preserve_smoke)
                return
        except Exception:
            logging.exception('Per-user installation failed')
            if ui_smoke:
                raise
            _notify('프로그램 설치를 완료하지 못했습니다. 기존 바로가기와 일정은 그대로 유지됩니다.\n'
                    '폴더 권한과 저장 공간을 확인하고 다시 실행해 주세요.\n'
                    '오류 기록: ' + str(paths.data / 'application.log'))
            return
        import webview
        api = DesktopApi(paths)
        api._installed = installed
        api._update_token = token
        api._test_mode = bool(ui_smoke)
        if token and api.bootstrap()['readOnly']:
            # Fail before opening a second GUI. The old updater restores the
            # existing app; it must not compete with an unusable new window.
            atomic_bytes(paths.updates / (token + '.failed'), b'data-unreadable')
            logging.error('Update startup refused: existing data requires recovery')
            return
        if token and installed is not None and installed.resolve() != installation.executable_for(paths).resolve():
            atomic_bytes(paths.updates / (token + '.failed'), b'newer-version-already-installed')
            return
        # Edge's native message bridge works with file URLs. Avoid a local HTTP
        # listener, which can be blocked by institution firewalls.
        api._window = webview.create_window(f'{APP_NAME} · v{VERSION}', url=(resource_dir() / 'index.html').as_uri(),
                                            width=1380, height=920, min_size=(940, 650),
                                            text_select=True, zoomable=True)
        from bridge_security import expose
        expose(api._window, api)
        api._window.events.closing += api._closing
        if ui_smoke:
            from smoke import attach_ui
            attach_ui(api._window, api, ui_smoke, preserve=preserve_smoke)
        # LocalStorage is only a legacy migration source, never the canonical database.
        webview.start(gui='edgechromium', debug=False, private_mode=False,
                      storage_path=str(paths.data / 'webview'))
    except Exception:
        logging.exception('Application startup failed')
        if ui_smoke:
            raise
        _notify('프로그램을 시작하지 못했습니다. Microsoft Edge WebView2 설치와 폴더 권한을 확인해 주세요.\n'
                '오류 기록: ' + str(paths.data / 'application.log'))
    finally:
        instance.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        if (len(sys.argv) == 3 and sys.argv[1] in ('--smoke-test', '--ui-smoke-test', '--install-smoke-test', '--upgrade-smoke-test', '--migrate-smoke-test')
                or len(sys.argv) == 4 and sys.argv[1] == '--update-smoke-test'):
            # 검사 중에는 대화상자가 CI를 멈추지 않도록 오류를 파일로 남깁니다.
            import traceback
            root = Path(sys.argv[2])
            root.mkdir(parents=True, exist_ok=True)
            name = 'smoke-result.json' if sys.argv[1] == '--smoke-test' else 'ui-smoke-result.json'
            atomic_bytes(root / name, json.dumps(
                {'success': False, 'error': str(error), 'traceback': traceback.format_exc()},
                ensure_ascii=False).encode('utf-8'))
            raise SystemExit(1)
        _notify('프로그램 준비 중 오류가 발생했습니다. 사용자 폴더의 접근 권한을 확인해 주세요.\n' + str(error))
