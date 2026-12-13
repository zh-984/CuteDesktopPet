"""Small, UI-independent rules for the desktop companion."""

import json
import copy
import logging
import math
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path


REWARD_INTERVALS = {'candy': 15 * 60, 'burger': 2 * 3600, 'cake': 5 * 3600}
AFFECTION_THRESHOLDS = (20, 50, 100, 200, 400, 600, 1000, 1500, 2000, 4000)
DAILY_PET_AFFECTION_LIMIT = 10
WORK_AFFECTION_INTERVAL = 2 * 3600
# Include the calendar's entire local date range, with one day for UTC offsets.
MIN_TODO_TIMESTAMP = -62135683200
MAX_TODO_TIMESTAMP = 253402387199


def affection_tier(points):
    return sum(points >= threshold for threshold in AFFECTION_THRESHOLDS)


def number(value, default=0.0, minimum=0.0, maximum=float('inf')):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, result)) if math.isfinite(result) else default


def normalize_data(data, now):
    if not isinstance(data, dict):
        raise ValueError('Save data must be an object')
    checkpoint = number(data.get('last_save_time'), None)
    saved_at = checkpoint if checkpoint is not None else now
    legacy_start = number(data.get('work_start_time'))
    # Never use the new process's launch time to fill in a missing checkpoint.
    legacy_session = (max(0, min(checkpoint, now) - legacy_start)
                      if data.get('working') is True and legacy_start > 0 and checkpoint is not None else 0)
    session = number(data.get('work_session_seconds'), legacy_session)
    total = number(data.get('work_total_seconds'), session)
    raw_marks = data.get('reward_marks', {})
    if not isinstance(raw_marks, dict):
        raw_marks = {}
    todos = []
    raw_todos = data.get('todo_list', [])
    for index, item in enumerate(raw_todos if isinstance(raw_todos, list) else []):
        if not isinstance(item, dict) or not isinstance(item.get('text'), str):
            continue
        identity = item.get('id')
        if not (isinstance(identity, (str, int)) or isinstance(identity, float) and math.isfinite(identity)):
            identity = f'legacy-{index}'
        completed = bool(item.get('completed', False))
        deadline = number(item.get('due_at'), default=None, minimum=-float('inf'))
        if deadline is not None and not MIN_TODO_TIMESTAMP <= deadline <= MAX_TODO_TIMESTAMP:
            deadline = None
        if deadline is None:
            try:
                hour, minute = map(int, item.get('target_time', '').split(':'))
                # Legacy HH:mm entries belong to the last saved day, never silently tomorrow.
                deadline = datetime.fromtimestamp(saved_at).replace(
                    hour=hour, minute=minute, second=59, microsecond=0).timestamp()
            except (ValueError, TypeError, AttributeError, OSError, OverflowError):
                pass
        todos.append({'id': identity, 'text': item['text'], 'completed': completed,
                      'reward_claimed': bool(item.get('reward_claimed', completed)),
                      'due_at': int(deadline) if deadline is not None else None})
    # Offline sleep is gentle: at most 20 satiety points lost per absence.
    offline_decay = min(20.0, max(0, now - saved_at) * 2 / 3600)
    position = data.get('position')
    if not (isinstance(position, list) and len(position) == 2
            and all(isinstance(v, (int, float)) and -(2 ** 30) <= v <= 2 ** 30 for v in position)):
        position = None
    return {
        'satiety': max(0, number(data.get('satiety'), 100, maximum=100) - offline_decay),
        **{f'{key}_count': int(number(data.get(f'{key}_count'), maximum=1000000))
           for key in REWARD_INTERVALS},
        'todo_list': todos,
        'affection': int(number(data.get('affection'))),
        'pet_affection_date': data.get('pet_affection_date') if isinstance(data.get('pet_affection_date'), str) else '',
        'pet_affection_today': int(number(data.get('pet_affection_today'), maximum=DAILY_PET_AFFECTION_LIMIT)),
        'work_affection_claimed': int(number(data.get('work_affection_claimed'))),
        'quiet_mode': data.get('quiet_mode') is True,
        'auto_chase': data.get('auto_chase') is not False,
        'auto_nap': data.get('auto_nap') is not False,
        'last_snack_date': data.get('last_snack_date') if isinstance(data.get('last_snack_date'), str) else '',
        # A saved session belongs to the previous process, even after a power loss.
        'working': False,
        'work_session_seconds': session,
        'work_total_seconds': total,
        'reward_marks': {key: int(number(raw_marks.get(key), total // interval,
                                         maximum=total // interval))
                         for key, interval in REWARD_INTERVALS.items()},
        'pet_size': int(number(data.get('pet_size'), 200, 80, 400)),
        'position': position,
    }


def read_save(path, legacy_path, now):
    """Try the user save, its backup, then the original portable save."""
    errors = []
    for candidate in dict.fromkeys([Path(path), Path(str(path) + '.bak'), Path(legacy_path)]):
        if not candidate.exists():
            continue
        try:
            with candidate.open(encoding='utf-8') as handle:
                return normalize_data(json.load(handle), now), errors
        except (OSError, ValueError, TypeError) as error:
            errors.append(f'{candidate}: {error}')
    return normalize_data({}, now), errors


def _replace_file(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def write_save(path, data):
    """Preserve the previous valid document before atomically replacing it."""
    path = Path(path)
    if path.exists():
        try:
            previous = path.read_text(encoding='utf-8')
            if isinstance(json.loads(previous), dict):
                _replace_file(str(path) + '.bak', previous)
        except (ValueError, UnicodeError):
            pass
    _replace_file(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


class SaveWriter:
    """Serialize disk writes off the UI thread, coalescing pending snapshots."""

    def __init__(self, path):
        self.path = path
        self._condition = threading.Condition()
        self._pending = None
        self._busy = False
        self._closed = False
        self._error = None
        self._thread = None

    def submit(self, data):
        snapshot = copy.deepcopy(data)
        with self._condition:
            if self._closed:
                raise RuntimeError('Save writer is closed')
            self._pending = snapshot
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name='pet-save', daemon=True)
                self._thread.start()
            self._condition.notify_all()

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending is not None or self._closed)
                if self._pending is None:
                    return
                snapshot, self._pending = self._pending, None
                self._busy = True
            error = None
            try:
                write_save(self.path, snapshot)
            except Exception as exc:
                error = exc
                logging.exception('Failed to save pet data')
            finally:
                with self._condition:
                    self._error = error
                    self._busy = False
                    self._condition.notify_all()

    def flush(self, timeout=5):
        with self._condition:
            complete = self._condition.wait_for(
                lambda: self._pending is None and not self._busy, timeout)
            return complete and self._error is None

    def close(self, timeout=5):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            return not self._thread.is_alive() and self._error is None
        return True


def behavior_weights(satiety, affection, working, recent):
    """Choose which actions are eligible and how likely they are to play first."""
    weights = {'look': 2, 'wave': 1 + affection_tier(affection) * 0.5, 'sleep': 1,
               'dance': 1, 'bounce': 1, 'chase': 1, 'wander': 4, 'stretch': 2}
    if satiety < 25:
        weights.update(sleep=5, dance=0, bounce=0, chase=0, wander=1)
    if working:
        weights.update(look=2, sleep=2, dance=0, bounce=0, chase=0, wander=0, stretch=0)
    if recent in weights:
        weights[recent] *= 0.15
    return weights
