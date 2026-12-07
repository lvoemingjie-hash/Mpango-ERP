"""Restart evidence is local to the last proven writer, not a DB snapshot."""
import json
import shutil
import sys
from uuid import uuid4

import pytest

from services.opening_stock_continuity import _MARKER, _store_epoch

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Local queue storage contract uses Linux descriptors')


def running(**overrides):
    return {
        'generation': uuid4().hex, 'boot': 'boot-1', 'host': 'host-1',
        'database': 'bound-dsn', 'state_path': '/exports/.queue-owner.json',
        'version': 2, 'state': 'ACCEPTING', 'closed': False,
        **overrides,
    }


def closed(fact, **overrides):
    return {**fact, 'state': 'CLOSED', 'closed': True, 'active_admissions': 0,
            'active_handlers': 0, 'active_io': 0, **overrides}


def publish(root, previous, current, database, epoch):
    # The read-only startup helper compares the current DB fact with the
    # actual queue marker before looking at any opening-stock witness.
    (root / '.queue-owner.json').write_text(json.dumps(current), encoding='utf-8')
    return _store_epoch(root, previous, current, database, epoch)


def test_clean_restart_preserves_the_epoch_across_multiple_queue_generations(tmp_path):
    first, second, third = running(), running(), running()
    database = ('cluster-1', 'database-1')
    original = publish(tmp_path, None, first, database, uuid4())
    assert publish(tmp_path, closed(first), second, database, uuid4()) == original
    assert publish(tmp_path, closed(second), third, database, uuid4()) == original


def test_supervised_admission_breaks_continuity_even_with_a_copied_witness(tmp_path):
    first, restored, later = running(), running(), running()
    database = ('cluster-1', 'database-1')
    original = publish(tmp_path, None, first, database, uuid4())
    # Stronger than fresh storage: even when the old witness is still there,
    # supervised admission supplies no verified local CLOSED predecessor.
    target = publish(tmp_path, None, restored, database, uuid4())
    assert target != original
    assert publish(tmp_path, closed(restored), later, database, uuid4()) == target


@pytest.mark.parametrize('bad_fact', ['wrong_generation', 'unclean', 'io_pending', 'different_boot', 'different_db', 'copied_directory', 'lost_witness'])
def test_unproven_restart_never_inherits_an_epoch(tmp_path, bad_fact):
    first, later = running(), running()
    database = ('cluster-1', 'database-1')
    original = publish(tmp_path, None, first, database, uuid4())
    previous = closed(first)
    if bad_fact == 'wrong_generation':
        previous['generation'] = uuid4().hex
    elif bad_fact == 'unclean':
        previous = first
    elif bad_fact == 'io_pending':
        previous['active_io'] = 1
    elif bad_fact == 'different_boot':
        later['boot'] = 'boot-2'
    elif bad_fact == 'different_db':
        database = ('cluster-2', 'database-1')
    elif bad_fact == 'copied_directory':
        tmp_path = shutil.copytree(tmp_path, tmp_path.with_name(tmp_path.name + '-copy'))
    elif bad_fact == 'lost_witness':
        (tmp_path / _MARKER).unlink()
    fresh = uuid4()
    assert fresh != original
    assert publish(tmp_path, previous, later, database, fresh) == fresh


def test_unmatched_current_queue_marker_cannot_rebind_witness(tmp_path):
    first, later = running(), running()
    db = ('cluster-1', 'db-1')
    publish(tmp_path, None, first, db, uuid4())
    before = (tmp_path / _MARKER).read_bytes()
    with pytest.raises(ValueError, match='local and database queue receipts differ'):
        _store_epoch(tmp_path, closed(first), later, db, uuid4())
    assert (tmp_path / _MARKER).read_bytes() == before


def test_unknown_fsync_outcome_keeps_live_and_witness_epochs_consistent(tmp_path, monkeypatch):
    from services import opening_stock_continuity as continuity

    first, second, third = running(), running(), running()
    database = ('cluster-1', 'database-1')
    original = publish(tmp_path, None, first, database, uuid4())
    real_replace = continuity.os.replace

    def replace_with_unknown_outcome(*args, **kwargs):
        real_replace(*args, **kwargs)
        raise OSError('result unknown after publication')

    with monkeypatch.context() as patch:
        patch.setattr(continuity.os, 'replace', replace_with_unknown_outcome)
        assert publish(tmp_path, closed(first), second, database, uuid4()) == original
    assert publish(tmp_path, closed(second), third, database, uuid4()) == original
