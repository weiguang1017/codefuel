"""Queue recovery and cancellation use temporary stores and blocked mock jobs."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend import main
from backend.store import Store, utcnow
from test_app import account, db, client, forbid_unmocked_unit_test_browsers


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_restart_recovers_busy_account_without_run(db, status):
    account_id = db.add_account(account())
    db.patch(account_id, status=status, balance=42, has_snapshot=1)
    original = db.account(account_id)
    reopened = Store(db.db_path, db.key_path)
    try:
        assert reopened.recover_interrupted() == 1
        row = reopened.account(account_id)
        assert row['status'] == 'interrupted'
        assert row['balance'] == 42
        assert row['last_run'] == original['last_run']
        assert row['enabled'] == original['enabled']
        assert row['next_run'] > utcnow().isoformat()
        assert reopened.credentials(row) == db.credentials(original)
        assert reopened.runs() == []
        assert reopened.recover_interrupted() == 0
    finally:
        reopened.close()


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_stop_orphaned_account_allows_retry(client, status):
    account_id = main.store.add_account(account())
    main.store.patch(account_id, status=status)
    response = client.post(f'/api/accounts/{account_id}/stop', json={}, headers=client.write_headers)
    assert response.status_code == 200
    assert response.json()['stopped']
    assert main.store.account(account_id)['status'] == 'interrupted'
    assert client.post(f'/api/accounts/{account_id}/run', json={}, headers=client.write_headers).json()['queued']


def test_stop_missing_or_finished_account(client):
    assert client.post('/api/accounts/999/stop', json={}, headers=client.write_headers).status_code == 404
    account_id = main.store.add_account(account())
    row = main.store.account(account_id)
    run_id = main.store.begin_run(row, 'manual')
    main.store.finish_run(run_id, account_id, {'status': 'success', 'message': 'fixture', 'after_balance': 42}, 'manual')
    before = main.store.account(account_id)
    assert client.post(f'/api/accounts/{account_id}/stop', json={}, headers=client.write_headers).json()['stopped']
    assert main.store.account(account_id) == before
    assert main.store.runs()[0]['status'] == 'success'


def test_restart_recovers_run_without_account(db):
    account_id = db.add_account(account())
    db.begin_run(db.account(account_id), 'manual')
    db.db.execute('UPDATE runs SET account_id=NULL')
    db.db.commit()
    assert db.recover_interrupted() == 2
    assert db.runs()[0]['status'] == 'interrupted'
    assert db.runs()[0]['finished_at']


@pytest.fixture
def job_state(db, monkeypatch):
    monkeypatch.setattr(main, 'store', db)
    monkeypatch.setattr(main, 'queued', set())
    monkeypatch.setattr(main, 'active', set())
    monkeypatch.setattr(main, 'jobs', set())
    monkeypatch.setattr(main, 'account_jobs', {})
    monkeypatch.setattr(main, 'login_flow', SimpleNamespace(is_authorizing=lambda _: False))
    account_id = db.add_account(account())
    db.patch(account_id, balance=42, has_snapshot=1)
    return db, account_id


def assert_released(db, account_id):
    row = db.account(account_id)
    assert row['status'] == 'interrupted'
    assert row['balance'] == 42
    assert row['next_run'] > utcnow().isoformat()
    assert account_id not in main.queued
    assert account_id not in main.active
    assert account_id not in main.account_jobs
    assert not main.jobs
    assert all(run['status'] == 'interrupted' and run['finished_at'] for run in db.runs())


@pytest.mark.asyncio
@pytest.mark.parametrize('started', [False, True])
async def test_stop_queued_or_running_job_and_retry(job_state, monkeypatch, started):
    db, account_id = job_state
    entered, closed = asyncio.Event(), asyncio.Event()

    async def blocked(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(main, 'engine', SimpleNamespace(run=blocked))
    assert main.enqueue(account_id, 'manual')
    if started:
        await entered.wait()
    assert not main.enqueue(account_id, 'manual')
    assert (await main.stop_account(account_id))['stopped']
    assert_released(db, account_id)
    assert closed.is_set() is started
    assert len(db.runs()) == int(started)
    monkeypatch.setattr(main.engine, 'run', AsyncMock(return_value={'status': 'synced', 'message': 'retried'}))
    assert main.enqueue(account_id, 'manual')
    await asyncio.gather(*main.jobs)
    assert db.account(account_id)['status'] == 'synced'


@pytest.mark.asyncio
async def test_stop_also_interrupts_unresponsive_browser_cleanup(job_state, monkeypatch):
    db, account_id = job_state
    entered = asyncio.Event()
    monkeypatch.setattr(main, 'STOP_WAIT_TIMEOUT', 0.01)

    async def blocked(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.Event().wait()

    monkeypatch.setattr(main, 'engine', SimpleNamespace(run=blocked))
    assert main.enqueue(account_id, 'manual')
    await entered.wait()
    result = await main.stop_account(account_id)
    assert not result['stopped']
    await asyncio.wait_for(asyncio.gather(*main.jobs, return_exceptions=True), timeout=1)
    assert_released(db, account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('cleanup_hangs', [False, True])
async def test_timeout_releases_job_and_preserves_balance(job_state, monkeypatch, cleanup_hangs):
    db, account_id = job_state
    monkeypatch.setattr(main, 'CHECKIN_TIMEOUT', 0.01)
    monkeypatch.setattr(main, 'STOP_WAIT_TIMEOUT', 0.01)

    async def blocked(*_):
        try:
            await asyncio.Event().wait()
        finally:
            if cleanup_hangs:
                await asyncio.Event().wait()

    monkeypatch.setattr(main, 'engine', SimpleNamespace(run=blocked))
    assert main.enqueue(account_id, 'scheduled')
    await asyncio.wait_for(asyncio.gather(*main.jobs, return_exceptions=True), timeout=1)
    assert_released(db, account_id)
    assert '超时' in db.runs()[0]['message']


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout', [False, True])
async def test_cancelled_adapter_cannot_save_late_success(job_state, monkeypatch, timeout):
    db, account_id = job_state
    original_credentials = db.credentials(db.account(account_id))
    entered = asyncio.Event()

    async def swallow_cancellation(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {'status': 'success', 'message': 'late result', 'after_balance': 99,
                    '_session_update': {'password': 'late-credential'}}

    monkeypatch.setattr(main, 'engine', SimpleNamespace(run=swallow_cancellation))
    monkeypatch.setattr(main, 'CHECKIN_TIMEOUT', 0.01 if timeout else 300)
    assert main.enqueue(account_id, 'manual')
    await entered.wait()
    if timeout:
        await asyncio.wait_for(asyncio.gather(*main.jobs), timeout=1)
    else:
        await main.stop_account(account_id)
    assert_released(db, account_id)
    assert db.credentials(db.account(account_id)) == original_credentials


@pytest.mark.asyncio
async def test_startup_failure_releases_account(job_state, monkeypatch):
    db, account_id = job_state

    def fail_to_start(*_):
        raise RuntimeError('fixture')

    monkeypatch.setattr(db, 'begin_run', fail_to_start)
    assert main.enqueue(account_id, 'manual')
    await asyncio.gather(*main.jobs)
    assert_released(db, account_id)
    assert '启动失败' in db.account(account_id)['last_message']
