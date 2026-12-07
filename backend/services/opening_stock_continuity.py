"""Carry the opening-stock epoch only across a proven local clean restart."""
import json
import logging
import os
import re
import stat
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)
_MARKER = '.opening-stock-continuity.json'
_QUEUE_MARKER = '.queue-owner.json'
_LIMIT = 1024
_QUEUE_SCOPE = ('host', 'boot', 'database', 'state_path')


def _generation(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value) is not None


def _clean_predecessor(previous, current):
    return (isinstance(previous, dict) and previous.get('version') == 2
            and previous.get('closed') is True and previous.get('state') == 'CLOSED'
            and _generation(previous.get('generation')) and previous['generation'] != current['generation']
            and not any('restore_handoff' in fact for fact in (previous, current))
            and all('planned_reboot_handoff' not in fact
                    or (isinstance(fact['planned_reboot_handoff'], dict)
                        and fact['planned_reboot_handoff'].get('phase') == 'COMPLETE')
                    for fact in (previous, current))
            and all(isinstance(current.get(k), str) and current[k] and current[k] == previous.get(k)
                    for k in _QUEUE_SCOPE)
            and all(type(previous.get(k)) is int and previous[k] == 0
                    for k in ('active_admissions', 'active_handlers', 'active_io')))


def _encoded(record):
    return json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _read_record(directory, name, *, private=True, limit=_LIMIT):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & (0o077 if private else 0o022) or meta.st_nlink != 1 or meta.st_size > limit):
            raise ValueError('unprotected continuity record')
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('oversized continuity record')
        return raw


def _read_bound_epoch(directory, binding):
    raw = _read_record(directory, _MARKER)
    record = json.loads(raw)
    if not isinstance(record, dict) or not _generation(record.get('epoch')):
        return None
    # Compare the exact format as written, so duplicate/unknown fields never
    # establish a binding even if a JSON parser would accept them.
    if raw == _encoded({**binding, 'epoch': record['epoch']}):
        return UUID(hex=record['epoch'])
    return None


def _write_witness(directory, record):
    temporary = f'{_MARKER}.{uuid4().hex}.tmp'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(_encoded(record))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, _MARKER, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _store_epoch(root: Path, previous, current, database: tuple[str, str], fresh: UUID) -> UUID:
    from core.jobs.local_queue import _strict_reboot_json

    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        meta = os.fstat(directory)
        if meta.st_uid not in (0, os.getuid()) or meta.st_mode & 0o022:
            raise ValueError('unprotected continuity directory')
        raw = _read_record(directory, _QUEUE_MARKER, private=False, limit=65536)
        if _strict_reboot_json(raw) != current:
            raise ValueError('local and database queue receipts differ')
        binding = {'version': 1, 'db': list(database), 'storage': [meta.st_dev, meta.st_ino]}
        epoch = fresh
        if _clean_predecessor(previous, current):
            try:
                epoch = _read_bound_epoch(directory, {**binding, 'generation': previous['generation']}) or fresh
            except (OSError, ValueError, RecursionError):
                pass
        try:
            _write_witness(directory, {**binding, 'generation': current['generation'], 'epoch': epoch.hex})
        except OSError:
            # This publication is for the *next* run. A failed publication
            # cannot make an unproven epoch valid in the current run; if the
            # new file is visible, it records exactly the epoch used here.
            logger.warning('Opening-stock continuity witness could not be saved')
        return epoch
    finally:
        with suppress(OSError):
            os.close(directory)


async def admitted_opening_epoch(queue) -> UUID | None:
    """Use existing queue verification without changing its lock or receipts."""
    fresh = uuid4()
    generation = getattr(queue, '_generation', None)
    root = getattr(queue, '_owner_state_root', None)
    if not _generation(generation) or not isinstance(root, Path):
        return fresh

    from core.jobs.base import JobQueueNotAccepting
    from core.jobs.local_queue import OWNER_ROW_ID, OWNER_ROW_NAME
    from database.session import async_engine

    try:
        async with async_engine.connect() as connection:
            row = (await connection.execute(text('''SELECT ctl.system_identifier::text AS cluster, d.oid::text AS oid,
                    j.payload, pg_catalog.pg_is_in_recovery() AS recovering
                FROM pg_catalog.pg_database d CROSS JOIN pg_catalog.pg_control_system() ctl
                CROSS JOIN public.sys_jobs j
                WHERE d.datname=pg_catalog.current_database() AND j.id=:id AND j.job_name=:name
                    AND j.status='completed' AND j.is_deleted IS FALSE
            '''), {'id': OWNER_ROW_ID, 'name': OWNER_ROW_NAME})).mappings().one_or_none()
        if (row is None or row['recovering'] is not False
                or not row['cluster'] or not row['oid']):
            return fresh
        current = row['payload']
        if (not isinstance(current, dict) or current.get('generation') != generation or current.get('version') != 2
                or current.get('state') != 'ACCEPTING' or current.get('closed') is not False):
            return fresh
        # _previous_receipt is retained only by ordinary queue admission, in
        # this instance, after comparing the old DB row and local marker.
        # A supervised restore on a fresh queue instance never populates it.
        # The bounded file operations are synchronous on private local
        # storage: a cancelled startup cannot leave a witness writer behind.
        epoch = _store_epoch(root, queue._previous_receipt, current, (row['cluster'], row['oid']), fresh)
    except (OSError, ValueError, RecursionError, SQLAlchemyError):
        logger.warning('Opening-stock restart continuity is unavailable for this runtime')
        epoch = fresh
    try:
        # Persisted ACCEPTING receipts alone cannot prove live ownership.
        # Reuse the queue's own check, without acquiring or releasing its lock.
        await queue._ensure_owner()
    except JobQueueNotAccepting:
        return None
    return epoch if queue.state.value == 'ACCEPTING' and queue._generation == generation else None
