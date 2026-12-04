"""Explicit, supervised restore admission. Ordinary queue recovery lives elsewhere."""

import asyncio
import hashlib
import json
import os
import secrets
import socket
import struct
from multiprocessing.connection import Client
from pathlib import Path

from sqlalchemy import select, text

from core.jobs.base import JobRecoveryRequired
from models.job import Job

REQUEST_PATH = Path('/etc/mpango/queue-restore/request.json')


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _receive_confirmation(config, challenge, resume):
    # The channel key limits connections; kernel peer credentials authenticate
    # the operator independently of the key shared with the application.
    expected_uid = config['supervisor_uid']
    if type(expected_uid) is not int or expected_uid == os.getuid():
        raise ValueError('invalid supervisor identity')
    with Client('\0' + config['socket'], family='AF_UNIX',
                authkey=bytes.fromhex(config['channel'])) as client:
        with socket.fromfd(client.fileno(), socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            _, uid, _ = struct.unpack('3i', channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != expected_uid:
            raise ValueError('supervisor identity mismatch')
        client.send_bytes(json.dumps({'action': 'confirm', 'permit': config['permit'],
                                      'challenge': challenge, 'resume': resume}).encode())
        if not client.poll(5):
            raise TimeoutError('supervisor unavailable')
        from core.jobs.local_queue import _strict_reboot_json
        return _strict_reboot_json(client.recv_bytes(65536))


def _previous_writer_exited(fact, queue):
    pid, ticks = fact.get('pid'), fact.get('start_ticks')
    if (type(pid) is not int or pid < 1 or type(ticks) is not int or ticks < 1
            or fact.get('restore_pid_namespace') != os.stat('/proc/self/ns/pid').st_ino):
        return False
    try:
        return queue._ticks(pid) != ticks
    except FileNotFoundError:
        return True


def _continuation_matches(fact, marker, context, queue):
    return (
        isinstance(fact, dict) and fact == marker
        and fact.get('restore_handoff') == context
        and fact.get('generation') == context['generation']
        and fact.get('database') == queue._database_identity()
        and fact.get('state_path') == str(queue._receipt_path())
        and fact.get('host') == socket.gethostname()
        and fact.get('boot') == Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        and fact.get('version') == 2
        and fact.get('closed') is False and fact.get('state') == 'STARTING'
        and type(fact.get('active_handlers')) is int and fact['active_handlers'] == 0
        and type(fact.get('active_admissions')) is int and fact['active_admissions'] == 0
        and fact.get('active_io') is None
        and _previous_writer_exited(fact, queue)
    )


async def claim_supervised_restore(queue, config):
    """Claim or resume one generation under the actual target Owner advisory lock."""
    from core.jobs.local_queue import OWNER_ROW_ID, OWNER_ROW_NAME, _legacy_journal_missing
    from jobs.export_jobs import export_io_scope, run_export_file_operation

    try:
        permit = config['permit']
        if not _legacy_journal_missing(queue._owner_state_root / '.queue-reboot-handoff.json'):
            raise ValueError('conflicting reboot journal')
        async with queue._owner_transaction(claimed=False) as db:
            row = (await db.execute(select(Job).where(Job.id == OWNER_ROW_ID))).scalar_one()
            rows = (await db.execute(text('SELECT to_jsonb(j) FROM public.sys_jobs j ORDER BY id'))).scalars().all()
            others = [job for job in rows if job['id'] != str(OWNER_ROW_ID)]
            if (row.job_name != OWNER_ROW_NAME or row.status != 'completed' or row.is_deleted
                    or any(job['job_name'] == OWNER_ROW_NAME or job['status'] not in ('completed', 'failed')
                           for job in others)):
                raise ValueError('invalid Owner or unsettled history')

            full_digest = _digest(rows)
            # A failed first-claim check never falls through to resume.
            previous = row.payload
            resume = isinstance(previous, dict) and 'restore_handoff' in previous
            if not resume and full_digest != permit['job_sha256']:
                raise ValueError('initial snapshot mismatch')
            if _digest(others) != permit['history_sha256']:
                raise ValueError('immutable history mismatch')
            marker = queue._read_generation(file_uid=os.getuid())
            if not resume and (marker is not None or not isinstance(previous, dict)
                               or previous.get('generation') != permit['source_generation']
                               or previous.get('closed') is not True or previous.get('state') != 'CLOSED'
                               or any(type(previous.get(k)) is not int or previous[k] != 0
                                      for k in ('active_handlers', 'active_io', 'active_admissions'))):
                raise ValueError('source closure or initial target marker invalid')

            challenge = 'restore_' + secrets.token_hex(16)
            await db.execute(text("SELECT set_config('application_name',:challenge,true)"),
                             {'challenge': challenge})
            decision = await asyncio.wait_for(
                asyncio.to_thread(_receive_confirmation, config, challenge, resume), timeout=8)
            fields = ('window', 'id', 'target', 'backup', 'source_generation', 'job_sha256', 'history_sha256')
            if decision.get('result') != 'CONFIRMED' or any(decision.get(k) != permit.get(k) for k in fields):
                raise ValueError('original decision could not be confirmed')
            gen = decision['generation']
            if not isinstance(gen, str) or len(gen) != 32 or any(c not in '0123456789abcdef' for c in gen):
                raise ValueError('invalid generation')
            context = {key: decision[key] for key in fields}
            context['generation'] = gen
            if resume and not _continuation_matches(previous, marker, context, queue):
                raise ValueError('target Owner and marker are inconsistent')

            queue._generation = gen
            queue._marker_generation = gen if resume else None
            receipt = {**queue._generation_fact(False), 'restore_handoff': context,
                       'restore_pid_namespace': os.stat('/proc/self/ns/pid').st_ino}
            row.payload = receipt

        # The target Owner transaction has committed. A missing marker here is
        # deliberately ambiguous and neither a fresh claim nor a valid resume.
        async with queue._owner_transaction() as db:
            committed = (await db.execute(select(Job.payload).where(Job.id == OWNER_ROW_ID))).scalar_one()
            if committed != receipt:
                raise ValueError('durable target Owner changed')
            with export_io_scope((gen, 'owner-receipt')):
                await run_export_file_operation(lambda cancel: queue._write_receipt(receipt, cancel))
        return True
    except JobRecoveryRequired:
        raise
    except Exception as error:
        raise JobRecoveryRequired('JOB_RESTORE_HANDOFF_UNVERIFIED') from error


def load_restore_request():
    from core.jobs.local_queue import _legacy_journal_missing, _read_protected_reboot_file, _strict_reboot_json

    try:
        if _legacy_journal_missing(REQUEST_PATH):
            return None
        config = _strict_reboot_json(_read_protected_reboot_file(REQUEST_PATH, 0, private=False))
        if set(config) != {'socket', 'channel', 'permit', 'supervisor_uid'}:
            raise ValueError('unexpected restore bindings')
        if os.environ.get('JOB_QUEUE_PLANNED_REBOOT_PROOF_FILE'):
            raise ValueError('conflicting startup modes')
        return config
    except (OSError, ValueError, TypeError) as error:
        raise JobRecoveryRequired('JOB_RESTORE_HANDOFF_UNVERIFIED') from error
