"""Atomic, validated snapshot storage with revision checks and recovery history."""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime
from schedule_domain import MAX_BYTES, UnsupportedSchemaError, empty_snapshot, parse_snapshot, timestamp, validate_snapshot

BACKUP_NAME = re.compile(r'snapshot-([0-9]{12,16})-([0-9a-f]{32})(?:-([0-9]{1,5}))?\.json')


class LegacySelfTestFile(ValueError):
    """Exact non-schedule payload written by the original v1.0.1 test runner."""


def is_legacy_self_test(content):
    try:
        value = json.loads(content)
        return (isinstance(value, dict) and set(value) == {'test_event', 'timestamp'}
                and value['test_event'] == '보은군민의날'
                and type(value['timestamp']) is int and value['timestamp'] == 20260920)
    except (ValueError, TypeError):
        return False


def atomic_replace(source, target):
    """Keep atomic replacement, with a short bound for Windows sharing locks."""
    for attempt in range(5):
        try:
            os.replace(source, target)
            return
        except PermissionError as error:
            if os.name != 'nt' or getattr(error, 'winerror', None) not in (5, 32, 33) or attempt == 4:
                raise
            time.sleep(.05 * (2 ** attempt))


def atomic_bytes(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def encode(snapshot):
    return json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")


def atomic_copy(source, target):
    """Preserve even an oversized damaged file without reading it into RAM."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + target.name + '.', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as output, Path(source).open('rb') as input_file:
            shutil.copyfileobj(input_file, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        atomic_replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class SnapshotStore:
    def __init__(self, paths):
        self.paths = paths
        self._lock = threading.RLock()
        self._snapshot = None
        self.recovery = None
        paths.ensure_data()

    def _read(self, path):
        with Path(path).open("rb") as stream:
            content = stream.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("저장 파일이 허용 크기를 초과했습니다.")
        decoded = content.decode('utf-8-sig')
        if len(content) <= 256 and is_legacy_self_test(decoded):
            raise LegacySelfTestFile('구버전 개발 검사가 남긴 시험 파일입니다.')
        return parse_snapshot(decoded)

    def load(self):
        with self._lock:
            if self._snapshot is not None:
                return deepcopy(self._snapshot)
            primary = self.paths.database
            def candidates():
                yield primary
                yield primary.with_suffix(".json.bak")
                yield from sorted(self.paths.backups.iterdir(), reverse=True)
            failures, fixtures = [], []
            unsupported = None
            for path in candidates():
                if path.parent == self.paths.backups and not BACKUP_NAME.fullmatch(path.name):
                    continue
                try:
                    for attempt in range(3):
                        try:
                            snapshot = self._read(path)
                            break
                        except PermissionError:
                            if attempt == 2:
                                raise
                            time.sleep(.1)
                except FileNotFoundError:
                    continue
                except LegacySelfTestFile:
                    fixtures.append(path)
                    continue
                except UnsupportedSchemaError as error:
                    if path == primary:
                        raise
                    unsupported = error
                    continue
                except (UnicodeError, ValueError, RecursionError) as error:
                    failures.append(str(error))
                    continue
                if path != primary:
                    # Preserve the damaged original before repairing the live snapshot.
                    if primary.exists():
                        quarantine = self.paths.backups / ("corrupt-" + uuid.uuid4().hex + ".json")
                        atomic_copy(primary, quarantine)
                    atomic_bytes(primary, encode(snapshot))
                    self.recovery = {"file": path.name, "savedAt": snapshot["savedAt"]}
                self._snapshot = snapshot
                return deepcopy(snapshot)
            if unsupported is not None:
                raise unsupported
            if not failures and not fixtures:
                self._snapshot = empty_snapshot()
                return deepcopy(self._snapshot)
            if fixtures and not failures:
                # Only this exact historical self-test payload is known to hold
                # no schedules. Unknown/corrupt/future data remains read-only.
                preserved = []
                for path in fixtures:
                    original = path.read_bytes()
                    target = self.paths.backups / ('legacy-self-test-' + hashlib.sha256(original).hexdigest() + '.json')
                    if not target.exists():
                        atomic_copy(path, target)
                    if target.read_bytes() != original:
                        raise OSError('구버전 시험 파일의 원본 보관을 확인하지 못했습니다.')
                    preserved.append(target.name)
                clean = empty_snapshot()
                atomic_bytes(primary, encode(clean))
                self._snapshot = clean
                self.recovery = {'kind': 'legacySelfTest', 'file': preserved[0], 'savedAt': '',
                                 'message': '구버전 개발 검사가 남긴 시험 파일을 별도로 보관했습니다. 일정 입력을 시작할 수 있습니다. 이전 일정 백업이 있다면 백업·복원에서 가져오세요.'}
                return deepcopy(clean)
            raise ValueError("일정 파일과 자동 백업을 읽지 못했습니다. 원본을 보존했습니다. 백업 복원을 이용해 주세요.")

    def save(self, raw, expected_revision):
        proposed = validate_snapshot(raw)
        with self._lock:
            current = self.load()
            if type(expected_revision) is not int or expected_revision != current["revision"]:
                raise ValueError("다른 저장 작업이 먼저 완료되었습니다. 화면을 다시 불러온 뒤 저장해 주세요.")
            proposed["revision"] = current["revision"] + 1
            proposed["savedAt"] = timestamp()
            content = encode(proposed)
            if len(content) > MAX_BYTES:
                raise ValueError("데이터가 16MB를 초과합니다. 백업 · 복원 · 업데이트에서 지난 연도를 보관한 뒤 다시 저장해 주세요.")
            if self.paths.database.exists():
                old = encode(current)
                history = self.paths.backups / f'snapshot-{current["revision"]:012d}-{uuid.uuid4().hex}-{len(current["events"])}.json'
                atomic_bytes(history, old)
                atomic_bytes(self.paths.database.with_suffix(".json.bak"), old)
            atomic_bytes(self.paths.database, content)
            self._snapshot = proposed
            histories = sorted(self.paths.backups.glob("snapshot-*.json"), reverse=True)
            # Cleanup is best-effort; a committed save must not be reported as a failure.
            for path in histories[60:]:
                try:
                    path.unlink()
                except OSError:
                    pass
            return deepcopy(proposed)

    def list_backups(self):
        result = []
        for path in sorted(self.paths.backups.glob("snapshot-*.json"), reverse=True):
            match = BACKUP_NAME.fullmatch(path.name)
            if not match:
                continue
            try:
                created = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
            except FileNotFoundError:
                continue
            result.append({"id": path.name, "savedAt": created,
                           "count": int(match[3]) if match[3] is not None else None, "revision": int(match[1])})
            if len(result) == 60:
                break
        return result[:60]

    def read_backup(self, identifier):
        if not isinstance(identifier, str) or not BACKUP_NAME.fullmatch(identifier):
            raise ValueError("백업 선택 정보가 올바르지 않습니다.")
        return self._read(self.paths.backups / identifier)

    def import_snapshot(self, raw, expected_revision):
        # A valid user backup can recover a store for which every automatic backup failed.
        validated = validate_snapshot(raw)
        with self._lock:
            try:
                self.load()
            except UnsupportedSchemaError:
                raise
            except ValueError:
                if expected_revision != 0:
                    raise
                if self.paths.database.exists():
                    atomic_copy(self.paths.database, self.paths.backups / ("corrupt-" + uuid.uuid4().hex + ".json"))
                validated.update(revision=1, savedAt=timestamp())
                candidate = self.paths.data / ('.restore-' + uuid.uuid4().hex)
                try:
                    atomic_bytes(candidate, encode(validated))
                    verified = self._read(candidate)
                    atomic_replace(candidate, self.paths.database)
                    self._snapshot = verified
                    return deepcopy(verified)
                finally:
                    candidate.unlink(missing_ok=True)
            return self.save(validated, expected_revision)
