"""Human-completed check-in: the app reads identity and balance, never the verification widget."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend import assisted_checkin as assisted
from backend.login_flow import LoginFlow
from backend.providers import PROVIDERS, CustomProviderIn
from backend.store import Store


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


def before(balance_quota):
    return {'id': 7, 'quota': balance_quota, 'used_quota': 0}, {'site_cookies': []}


@pytest.fixture
def window(tmp_path, monkeypatch):
    db = Store(tmp_path / 'test.db', tmp_path / 'key')
    provider = CustomProviderIn(name='fixture', domain='https://fixture.example').provider('fixture')
    monkeypatch.setitem(PROVIDERS, 'fixture', provider)
    state = SimpleNamespace(pages=[SimpleNamespace(url='about:blank', title='', id='blank')], attached=0, opens=[])

    class Chrome:
        def __init__(self, executable, url, proxy):
            self.process = SimpleNamespace(returncode=None)
        async def __aenter__(self): return self
        async def __aexit__(self, *args): state.closed = True
        async def tabs(self): return state.pages
        async def open_target(self, url, **kwargs):
            state.opens.append(url)
            state.pages = [SimpleNamespace(url=url, title='Wallet', id='wallet')]
        @asynccontextmanager
        async def attached(self):
            state.attached += 1
            try:
                yield SimpleNamespace(), SimpleNamespace(add_cookies=AsyncMock())
            finally:
                state.attached -= 1

    monkeypatch.setattr(assisted, 'NativeChrome', Chrome)
    monkeypatch.setattr(assisted, 'POLL_INTERVAL', .01)
    monkeypatch.setattr(assisted, 'RETURN_SETTLE', .02)
    state.read = AsyncMock()
    monkeypatch.setattr(assisted, 'read_account', state.read)
    state.db, state.flow = db, LoginFlow(db)
    state.account = db.add_account({'name': 'fixture', 'provider': 'fixture', 'auth_mode': 'session',
                                    'session': 'old', 'api_user': '7', 'login_via': 'linuxdo',
                                    'interval_hours': 6, 'enabled': True})
    yield state
    db.close()


@pytest.mark.asyncio
async def test_balance_increase_after_human_checkin_is_recorded_as_reward(window):
    window.read.side_effect = [before(45000), ({'id': 7, 'quota': 95000, 'used_quota': 0},
                                              {'session': 'new-token', 'auth_scheme': 'bearer', 'site_cookies': []})]
    session = assisted.start(window.flow, window.account)
    try:
        await eventually(lambda: session.stage == 'assisted_checkin')
        assert window.opens == ['https://fixture.example/wallet']
        assert window.read.await_count == 1 and window.db.account(window.account)['status'] == 'running'
        # Nothing is read again until the human says the check-in is done.
        await asyncio.sleep(.05)
        assert window.read.await_count == 1
        assert window.flow.resume_verification(session.id)
        await asyncio.wait_for(session.task, 3)
        assert session.status == 'success'
        run = window.db.runs()[0]
        assert run['status'] == 'success' and run['before_balance'] == .09 and run['after_balance'] == .19
        assert run['reward'] == .1
        credentials = window.db.credentials(window.db.account(window.account))
        assert credentials['session'] == 'new-token' and credentials['auth_scheme'] == 'bearer'
        assert 'new-token' not in str(window.flow.view(session.id))
    finally:
        await window.flow.close()


@pytest.mark.asyncio
async def test_unchanged_balance_is_only_a_sync(window):
    window.read.side_effect = [before(45000), before(45000)]
    session = assisted.start(window.flow, window.account)
    try:
        await eventually(lambda: session.stage == 'assisted_checkin')
        assert window.flow.resume_verification(session.id)
        await asyncio.wait_for(session.task, 3)
        run = window.db.runs()[0]
        assert run['status'] == 'synced' and run['reward'] is None and '余额未增加' in run['message']
    finally:
        await window.flow.close()


@pytest.mark.asyncio
async def test_different_signed_in_account_is_never_recorded(window):
    window.read.side_effect = ['mismatch']
    session = assisted.start(window.flow, window.account)
    try:
        await asyncio.wait_for(session.task, 3)
        assert session.status == 'failed' and window.db.runs()[0]['status'] == 'failed'
        assert window.db.credentials(window.db.account(window.account))['session'] == 'old'
    finally:
        await window.flow.close()


@pytest.mark.asyncio
async def test_cancel_records_interruption_without_changing_credentials(window):
    window.read.side_effect = [before(45000)]
    session = assisted.start(window.flow, window.account)
    try:
        await eventually(lambda: session.stage == 'assisted_checkin')
        assert window.flow.is_authorizing(window.account)
        window.flow.cancel(session.id)
        await asyncio.gather(session.task, return_exceptions=True)
        assert window.db.runs()[0]['status'] == 'interrupted'
        assert window.db.account(window.account)['status'] == 'interrupted'
        assert window.db.credentials(window.db.account(window.account))['session'] == 'old'
    finally:
        await window.flow.close()


def test_builtin_and_password_accounts_are_not_supported(window):
    builtin = window.db.add_account({'name': 'b', 'provider': 'agentrouter', 'auth_mode': 'session',
                                     'session': 's', 'api_user': '7', 'interval_hours': 6, 'enabled': True})
    password = window.db.add_account({'name': 'p', 'provider': 'fixture', 'auth_mode': 'password',
                                      'email': 'e', 'password': 'x', 'interval_hours': 6, 'enabled': True})
    for account_id in (builtin, password):
        with pytest.raises(ValueError):
            assisted.start(window.flow, account_id)
    assert window.db.runs() == []


@pytest.mark.asyncio
async def test_configured_checkin_page_is_opened(window, monkeypatch):
    config = CustomProviderIn(name='fixture', domain='https://fixture.example', checkin_page_path='/redeem')
    monkeypatch.setitem(PROVIDERS, 'fixture', config.provider('fixture'))
    window.read.side_effect = ['mismatch']
    session = assisted.start(window.flow, window.account)
    try:
        await asyncio.wait_for(session.task, 3)
        assert window.opens == ['https://fixture.example/redeem']
    finally:
        await window.flow.close()


@pytest.mark.parametrize('value', ['https://evil.example/x', '/wallet?next=//evil', 'wallet'])
def test_checkin_page_must_be_a_site_path(value):
    with pytest.raises(ValueError):
        CustomProviderIn(name='fixture', domain='https://fixture.example', checkin_page_path=value)
