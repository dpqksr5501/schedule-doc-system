"""Verified GitHub updates installed side by side; no shell scripts or in-place swaps."""
from pathlib import Path
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from app_info import VERSION, ASSET_NAME, PUBLIC_EXE_NAME, INSTALLED_EXE_NAME, REPO_OWNER, REPO_NAME
from schedule_domain import valid_date
from storage import atomic_bytes, atomic_replace, encode
from native_workers import self_command, independent_environment

CURRENT_VERSION = VERSION
RELEASE_PAGE = f'https://github.com/{REPO_OWNER}/{REPO_NAME}/releases/latest'
GITHUB_API_URL = f'https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/releases/latest'
MAX_DOWNLOAD = 250 * 1024 * 1024
_UPDATE_LOCK = threading.Lock()
_STABLE = re.compile(r'v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?')
_DIGEST = re.compile(r'sha256:[0-9a-fA-F]{64}')


def get_current_version():
    return VERSION


def _version(value):
    match = _STABLE.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        raise ValueError('정식 버전 번호가 올바르지 않습니다.')
    return tuple(int(part) for part in match.groups())


def _is_newer_version(latest, current):
    try:
        return _version(latest) > _version(current)
    except ValueError:
        return False


def release_history():
    from app_paths import resource_dir
    notes = []
    for path in (resource_dir() / 'docs' / 'releases').glob('v*.txt'):
        version = path.stem[1:]
        if _version(version) <= _version(VERSION):
            notes.append({'version': version, 'text': path.read_text('utf-8-sig').strip()})
    return sorted(notes, key=lambda note: _version(note['version']), reverse=True)


def release_receipt(paths, previous_version):
    marker = paths.updates / 'seen-version.txt'
    try:
        seen = marker.read_text('ascii').strip()
        _version(seen)
    except (FileNotFoundError, UnicodeError, ValueError):
        seen = previous_version if previous_version and _is_newer_version(VERSION, previous_version) else VERSION
        atomic_bytes(marker, seen.encode('ascii'))
    if not _is_newer_version(VERSION, seen):
        return []
    return [note for note in release_history() if _is_newer_version(note['version'], seen)]


def _request(url):
    return urllib.request.Request(url, headers={'User-Agent': f'GunsuSchedule/{VERSION}',
                                                'Accept': 'application/vnd.github+json'})


def _fetch_release():
    with urllib.request.urlopen(_request(GITHUB_API_URL), timeout=8) as response:
        content = response.read(2 * 1024 * 1024 + 1)
    if len(content) > 2 * 1024 * 1024:
        raise ValueError('업데이트 안내가 너무 큽니다.')
    data = json.loads(content)
    if not isinstance(data, dict) or data.get('draft') or data.get('prerelease'):
        raise ValueError('정식 배포 정보가 아닙니다.')
    version = data.get('tag_name', '').removeprefix('v')
    _version(version)
    assets = [a for a in data.get('assets', []) if a.get('name') == PUBLIC_EXE_NAME and a.get('state') == 'uploaded']
    if not assets:
        assets = [a for a in data.get('assets', []) if a.get('name') == ASSET_NAME and a.get('state') == 'uploaded']
    asset = assets[0] if len(assets) == 1 else None
    if asset:
        url = urllib.parse.urlsplit(asset.get('browser_download_url', ''))
        expected = f'/{REPO_OWNER}/{REPO_NAME}/releases/download/{data["tag_name"]}/{asset["name"]}'
        if url.scheme != 'https' or url.netloc != 'github.com' or urllib.parse.unquote(url.path) != expected:
            raise ValueError('업데이트 파일의 출처가 올바르지 않습니다.')
        if type(asset.get('size')) is not int or not 1024 <= asset['size'] <= MAX_DOWNLOAD:
            raise ValueError('업데이트 파일 크기가 올바르지 않습니다.')
        if not _DIGEST.fullmatch(asset.get('digest') or ''):
            asset = None  # Missing digest: show release, but do not execute an unverifiable file.
    return version, data.get('body') or '', asset


def check_for_updates():
    base = {'currentVersion': VERSION, 'hasUpdate': False}
    try:
        version, notes, asset = _fetch_release()
        return {**base, 'success': True, 'hasUpdate': _is_newer_version(version, VERSION),
                'latestVersion': version, 'releaseNotes': str(notes)[:12000],
                'canApply': asset is not None, 'releaseDigest': asset['digest'].lower() if asset else None,
                'message': '' if asset else '검증 가능한 실행 파일이 아직 없습니다. 현재 버전은 계속 사용할 수 있습니다.'}
    except urllib.error.HTTPError as error:
        return {**base, 'success': False, 'message': '배포 정보를 아직 찾지 못했습니다.' if error.code == 404 else
                f'업데이트 서버에 연결하지 못했습니다. (응답 {error.code})'}
    except (ValueError, TypeError, KeyError) as error:
        return {**base, 'success': False, 'message': '업데이트 정보를 검증하지 못했습니다. ' + str(error)}
    except Exception:
        return {**base, 'success': False, 'message': '네트워크 연결이 없어 업데이트를 확인하지 못했습니다. 일정 관리는 계속 가능합니다.'}


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlsplit(newurl)
        if url.scheme != 'https' or url.netloc not in ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'):
            raise ValueError('허용되지 않은 다운로드 이동 경로입니다.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(asset, target):
    start, digest, total = time.monotonic(), hashlib.sha256(), 0
    opener = urllib.request.build_opener(SafeRedirect())
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_suffix('.download')
    try:
        with opener.open(_request(asset['browser_download_url']), timeout=15) as response, staged.open('wb') as stream:
            while True:
                if time.monotonic() - start > 180:
                    raise TimeoutError('업데이트 다운로드 시간이 지났습니다.')
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > asset['size'] or total > MAX_DOWNLOAD:
                    raise ValueError('업데이트 파일이 예상 크기를 초과했습니다.')
                digest.update(chunk)
                stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        if total != asset['size'] or digest.hexdigest() != asset['digest'].split(':')[1].lower():
            raise ValueError('다운로드 파일의 크기 또는 해시가 일치하지 않습니다.')
        with staged.open('rb') as stream:
            if stream.read(2) != b'MZ':
                raise ValueError('Windows 실행 파일 형식이 아닙니다.')
        atomic_replace(staged, target)
    finally:
        if staged.exists():
            staged.unlink()


def _schedule_view(value):
    if not isinstance(value, dict) or value.get('view') not in ('daily', 'weekly', 'monthly', 'list'):
        raise ValueError('일정표 화면 정보가 올바르지 않습니다.')
    return {'view': value['view'], 'date': valid_date(value.get('date'))}


def read_update_view(paths, token):
    if not token or not re.fullmatch(r'[0-9a-f]{32}', token):
        return None
    try:
        with (paths.updates / (token + '.json')).open('rb') as stream:
            content = stream.read(8193)
        if len(content) > 8192:
            return None
        data = json.loads(content)
        if isinstance(data, dict) and data.get('token') == token and data.get('version') == VERSION:
            return _schedule_view(data.get('scheduleView'))
    except (OSError, ValueError, RecursionError):
        pass  # Older plans and unreadable view metadata use the normal startup view.
    return None


def prepare_update(paths, expected_version, expected_digest, schedule_view, snapshot):
    if os.name != 'nt' or not getattr(sys, 'frozen', False):
        return {'success': False, 'message': '배포된 Windows 실행 파일에서만 업데이트할 수 있습니다.'}
    if not _UPDATE_LOCK.acquire(blocking=False):
        return {'success': False, 'message': '이미 업데이트를 준비하고 있습니다.'}
    try:
        if not _is_newer_version(expected_version, VERSION) or not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest):
            raise ValueError('확인한 업데이트를 선택한 뒤 다시 시도해 주세요.')
        schedule_view = _schedule_view(schedule_view)
        version, _, asset = _fetch_release()
        if version != expected_version or asset is None or asset['digest'].lower() != expected_digest.lower():
            return {'success': False, 'refreshRequired': True,
                    'message': '배포 파일이 변경되었습니다. 새 버전을 다시 확인해 주세요.'}
        from installation import verified_launcher, active_installation
        installed = active_installation(paths)
        if not installed or installed[0] != VERSION:
            raise ValueError('현재 설치 정보를 확인한 뒤 업데이트해 주세요.')
        launcher = verified_launcher(paths)
        target = paths.installation / 'versions' / version / INSTALLED_EXE_NAME
        _download(asset, target)
        if snapshot['revision']:
            atomic_bytes(paths.backups / 'before-update.json', encode(snapshot))
        token = uuid.uuid4().hex
        plan = paths.updates / (token + '.json')
        atomic_bytes(plan, json.dumps({'token': token, 'version': version, 'target': str(target),
                                     'previous': str(installed[1]), 'digest': asset['digest'],
                                     'size': asset['size'], 'scheduleView': schedule_view}).encode('utf-8'))
        subprocess.Popen([str(launcher), '--apply-update', token], env=independent_environment(),
                         creationflags=subprocess.CREATE_NO_WINDOW)
        return {'success': True, 'message': '검증된 새 버전을 시작합니다. 기존 버전은 복구용으로 보관합니다.'}
    except Exception as error:
        return {'success': False, 'message': '업데이트 준비 실패: ' + str(error)}
    finally:
        _UPDATE_LOCK.release()


def monitor_update(paths, token, expected_previous=None, probe=None):
    if not re.fullmatch(r'[0-9a-f]{32}', token):
        raise ValueError('잘못된 업데이트 작업 번호')
    plan_path = paths.updates / (token + '.json')
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    previous = Path(plan['previous']).resolve()
    if previous != Path(expected_previous or sys.executable).resolve():
        raise ValueError('이전 버전의 실행 경로가 올바르지 않습니다.')
    original_active = (paths.installation / 'active.json').read_bytes() if expected_previous else None
    def rollback(message):
        atomic_bytes(paths.updates / 'last_failure.txt', message.encode('utf-8'))
        try:
            if original_active is not None:
                current = json.loads((paths.installation / 'active.json').read_text('utf-8'))
                if current.get('version') == plan['version']:
                    atomic_bytes(paths.installation / 'active.json', original_active)
            if probe:
                atomic_bytes(Path(probe) / 'monitor-rollback.json', json.dumps({'previous': str(previous)}).encode('utf-8'))
            elif previous.is_file():
                subprocess.Popen([str(previous)], env=independent_environment(), creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            atomic_bytes(paths.updates / 'last_failure.txt',
                         (message + '\n바탕화면 바로가기로 기존 버전을 실행해 주세요.').encode('utf-8'))
        return 1
    _version(plan['version'])
    target = Path(plan['target']).resolve()
    expected = [(paths.installation / 'versions' / plan['version'] / name).resolve()
                for name in (INSTALLED_EXE_NAME, ASSET_NAME)]
    try:
        if target not in expected or target.stat().st_size != plan['size'] or ('sha256:' + hashlib.sha256(target.read_bytes()).hexdigest()) != plan['digest'].lower():
            return rollback('새 버전 파일의 검증이 실패해 기존 버전을 다시 실행했습니다.')
    except OSError:
        return rollback('새 버전 파일을 읽지 못해 기존 버전을 다시 실행했습니다.')
    # The old GUI closes normally. The new version waits for its mutex to be released.
    try:
        arguments = ([str(target), '--update-smoke-test', str(probe), token] if probe else
                     [str(target), '--update-token', token])
        process = subprocess.Popen(arguments, env=independent_environment(),
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError:
        return rollback('새 버전 실행이 실패해 기존 버전을 다시 실행했습니다.')
    ready = paths.updates / (token + '.ready')
    for _ in range(90):
        if ready.exists():
            if expected_previous is not None:
                from launch_registry import read_record, validate_record
                try:
                    active = validate_record(paths, read_record(paths))
                    if active[0] != plan['version'] or active[1] != target:
                        raise ValueError('시작 확인 정보가 새 버전과 다릅니다.')
                except (OSError, ValueError, KeyError, TypeError):
                    return rollback('새 버전의 시작 확인 정보를 검증하지 못해 이전 버전을 열었습니다.')
            return 0  # New app activates the desktop shortcut only after successful bootstrap.
        failed = paths.updates / (token + '.failed')
        if failed.exists() and failed.read_text('utf-8') == 'data-unreadable':
            return rollback('일정 데이터를 읽지 못해 기존 버전을 다시 실행했습니다. 백업·복원에서 먼저 일정을 복원해 주세요.')
        if process.poll() is not None:
            return rollback('새 버전이 시작되지 않아 기존 버전을 다시 실행했습니다.')
        time.sleep(1)
    # Do not kill a GUI that may be waiting for an institution security dialog.
    # The old shortcut remains available; this failure is shown on the next launch.
    atomic_bytes(paths.updates / 'last_failure.txt', '새 버전 시작을 확인하지 못했습니다. 바탕화면 바로가기로 기존 버전을 실행해 주세요.'.encode('utf-8'))
    return 1
