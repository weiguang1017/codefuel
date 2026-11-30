"""Exercise the built-in adapter through Chrome, with all site traffic intercepted."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from backend import anyrouter, engine, login_flow
from backend.providers import PROVIDERS
from backend.store import Store


# As on the site, the heading is inside a calendar toggle, next to the action.
PROFILE = """
<button onclick="fetch('/wrong-button')">立即签到</button>
<div data-slot="card"><button onclick="fetch('/wrong-button')"><h3>每日签到</h3>
<span id="badge"></span></button><button id="claim" hidden></button></div>
<script>
(async () => {
    const auth = await fetch('/api/user/auth/refresh', {method:'POST'});
    if (!auth.ok) { location.replace('/sign-in'); return; }
    await fetch('/api/user/self');
    const stats = await (await fetch('/api/user/checkin?month=fixture')).json();
    const claim = document.querySelector('#claim');
    function render(done) {
        claim.disabled = done;
        claim.textContent = done ? '已签到' : '立即签到';
        document.querySelector('#badge').textContent = done ? '已签到' : '';
        claim.hidden = false;
    }
    if (!stats.enabled) return;
    render(stats.done);
    claim.onclick = async event => {
        if (!event.isTrusted) return;
        const body = await (await fetch('/api/user/checkin', {method:'POST'})).json();
        if (body.success) render(true);
        if (body.message === 'Turnstile') {
            document.body.insertAdjacentHTML('beforeend','<dialog open><h2>安全验证</h2></dialog>');
        }
    };
})();
</script>
"""
LOGIN = """<form><input name="username"><input type="password" name="password">
<button type="submit">登录</button></form><script>
document.querySelector('form').onsubmit = async event => {
    event.preventDefault();
    const login = await fetch('/api/user/login', {method:'POST'});
    if (login.ok) history.replaceState(null, '', '/home');
};
</script>"""


@pytest.fixture
async def profile_site(monkeypatch):
    if not engine.LOCAL_CHROME:
        pytest.skip('Local Chrome required')
    domain = 'https://anyrouter.test'
    provider = replace(PROVIDERS['anyrouter'], domain=domain)
    monkeypatch.setitem(PROVIDERS, 'anyrouter', provider)
    monkeypatch.setattr(anyrouter, 'PAGE_TIMEOUT', 1800)
    monkeypatch.setattr(engine, 'SETTLE_STABLE', 0)
    state = SimpleNamespace(mode='normal', checked=False, owner=7, submits=0, reads=0,
                            navigations=[], unexpected=[], rotations=0, login=False,
                            login_page=asyncio.get_running_loop().create_future())
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=engine.LOCAL_CHROME, headless=True)
        async def serve(route):
            req, path = route.request, urlsplit(route.request.url).path
            if urlsplit(req.url).netloc != 'anyrouter.test':
                state.unexpected.append('offsite')
                await route.abort()
            elif path in ('/', '/home'):
                await route.fulfill(content_type='text/html; charset=utf-8', body='<main>home</main>')
            elif path == '/sign-in':
                if not state.login_page.done():
                    state.login_page.set_result(req.frame.page)
                await route.fulfill(content_type='text/html; charset=utf-8', body=LOGIN)
            elif path == '/api/user/login' and req.method == 'POST':
                state.login = True
                await route.fulfill(json={'success': True, 'data': {'user': {'id': state.owner}}},
                                    headers={'set-cookie': 'new_api_refresh=fixture; Path=/api/user/auth; Secure; HttpOnly'})
            elif path == '/profile':
                state.navigations.append(path)
                await route.fulfill(content_type='text/html; charset=utf-8', body=PROFILE)
            elif path == '/api/user/auth/refresh':
                cookie = await req.header_value('cookie') or ''
                if 'new_api_refresh=fixture' not in cookie or state.mode == 'expired':
                    await route.fulfill(status=401, json={'success':False})
                else:
                    state.rotations += 1
                    await route.fulfill(json={'success':True}, headers={
                        'set-cookie': f'new_api_refresh=fixture{state.rotations}; Path=/api/user/auth; Secure; HttpOnly'})
            elif path == '/api/user/self':
                state.reads += 1
                assert 'new_api_refresh=' not in (await req.header_value('cookie') or '')
                data = {'id':state.owner, 'quota':(125 if state.checked else 100)*500000, 'used_quota':0}
                if state.reads > 1 and state.mode == 'balance_failed':
                    await route.fulfill(status=503)
                else:
                    await route.fulfill(json={'success':True,'data':data})
            elif path == '/api/user/checkin' and req.method == 'GET':
                await route.fulfill(json={'enabled':state.mode!='missing', 'done':state.checked})
            elif path == '/api/user/checkin' and req.method == 'POST':
                state.submits += 1
                if state.mode in ('challenge','rejected','race'):
                    message = {'challenge':'Turnstile','rejected':'无法确认是否已签到','race':'今日已签到'}[state.mode]
                    await route.fulfill(json={'success':False,'message':message})
                else:
                    state.checked = True
                    await route.fulfill(json={'success':True,'data':{'quota_awarded':12500000}})
            else:
                state.unexpected.append((req.method, path))
                await route.fulfill(status=404)

        async def new_context(**options):
            context = await browser.new_context(**options, service_workers='block')
            await context.route('**/*', serve)
            return context

        async def launch(**options):
            async def close_contexts():
                for context in browser.contexts:
                    await context.close()
            return SimpleNamespace(new_context=new_context, close=close_contexts)

        monkeypatch.setattr(engine, 'launch_async', launch)
        monkeypatch.setattr(login_flow, 'launch_async', launch)
        async def run(auth_mode='session', session='new_api_refresh=fixture'):
            credentials = ({'session':session, 'api_user':'7'} if auth_mode == 'session' else
                           {'email':'account@example.test','password':'fixture'})
            return await engine.CheckinEngine().run({'provider':'anyrouter','auth_mode':auth_mode}, credentials)
        yield state, run
        await browser.close()
        assert not state.unexpected


@pytest.mark.parametrize('auth_mode', ['session','password'])
async def test_claim_by_click_and_repeat(profile_site, auth_mode):
    state, run = profile_site
    first = await run(auth_mode)
    assert (first['status'], first['reward'], first['after_balance']) == ('success', 25, 125)
    assert state.login == (auth_mode == 'password')
    if auth_mode == 'session':
        session = first['_session_update']['session']
        assert session == 'new_api_refresh=fixture2'
        again = await run(session=session)
        assert (again['status'], again['reward']) == ('already_checked', 0)
    assert state.submits == 1


async def test_browser_authorization_session_is_reusable(profile_site, tmp_path):
    state, run = profile_site
    store = Store(tmp_path / 'test.db', tmp_path / 'test.key')
    flow = login_flow.LoginFlow(store)
    try:
        authorization = flow.start('anyrouter', 'manual', 'fixture')
        page = await asyncio.wait_for(state.login_page, 5)
        await page.get_by_role('button', name='登录').click()
        await asyncio.wait_for(authorization.task, 8)
        assert authorization.status == 'success'
        credentials = store.credentials(store.account(authorization.account))
        assert credentials['api_user'] == '7'
        assert (await run(session=credentials['session']))['status'] == 'success'
        assert state.submits == 1
    finally:
        await flow.close()
        store.close()


@pytest.mark.parametrize('mode,owner,status,count', [
    ('challenge',7,'manual_required',1), ('expired',7,'manual_required',0),
    ('missing',7,'manual_required',0), ('normal',8,'manual_required',0),
    ('rejected',7,'failed',1), ('race',7,'already_checked',1),
    ('balance_failed',7,'success',1),
])
async def test_profile_boundaries(profile_site, mode, owner, status, count):
    state, run = profile_site
    state.mode, state.owner = mode, owner
    result = await run()
    assert result['status'] == status
    assert state.submits == count and state.navigations
    if status == 'success':
        assert result['reward'] == 25 and 'after_balance' not in result
    elif status == 'already_checked':
        assert result['reward'] == 0
    else:
        assert result['reward'] is None
    if owner != 7:
        assert '_session_update' not in result
