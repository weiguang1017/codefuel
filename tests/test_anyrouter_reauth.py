"""Exercise the account reauthorization window with real Chrome and isolated site responses."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from backend import native_login
from backend.engine import LOCAL_CHROME
from backend.login_flow import LoginFlow
from backend.providers import PROVIDERS
from backend.store import Store


@pytest.mark.parametrize('previous,owner', [('github', 7), ('linuxdo', 7), ('manual', 8), ('linuxdo', None)])
async def test_existing_account_follows_visible_linuxdo_and_checks_return(tmp_path, monkeypatch, previous, owner):
    if not LOCAL_CHROME:
        pytest.skip('Local Chrome required')
    domain = 'https://anyrouter.example'
    upstream = 'https://connect.linux.do/oauth2/authorize'
    provider = replace(PROVIDERS['anyrouter'], domain=domain)
    monkeypatch.setitem(PROVIDERS, 'anyrouter', provider)
    monkeypatch.setattr(native_login, 'POLL_INTERVAL', .02)
    monkeypatch.setattr(native_login, 'RETURN_SETTLE', .04)
    store = Store(tmp_path / 'state.db', tmp_path / 'key')
    account_id = store.add_account({'name': 'fixture', 'provider': 'anyrouter', 'auth_mode': 'session',
                                    'session': 'old', 'api_user': '7', 'login_via': previous,
                                    'interval_hours': 6, 'enabled': False})
    flow = LoginFlow(store)
    visits = []
    cookie_attrs = '; Path=/api/user/auth; Secure; HttpOnly'
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=LOCAL_CHROME)
        context = await browser.new_context(service_workers='block')
        page = await context.new_page()

        async def route_request(route):
            url = urlsplit(route.request.url)
            visits.append((url.hostname, url.path))
            if route.request.url == upstream:
                html = f'<a href="{domain}/oauth/linuxdo?code=fixture&state=fixture">Authorize fixture</a>'
            elif url.hostname != 'anyrouter.example':
                await route.abort()
                return
            elif url.path == '/sign-in':
                html = f"""<button id="entry">使用 LinuxDO 继续</button><script>
                    entry.onclick = async () => {{
                        const state = await fetch('/api/oauth/state', {{method:'POST'}});
                        if (state.ok) window.open('{upstream}', '_self');
                    }}
                </script>"""
            elif url.path == '/api/oauth/state':
                if previous == 'github' and visits.count((url.hostname, url.path)) == 1:
                    await route.fulfill(status=503, json={'success': False})
                    return
                await route.fulfill(json={'success': True})
                return
            elif url.path == '/oauth/linuxdo':
                await route.fulfill(status=302, headers={'location': '/dashboard',
                                    'set-cookie': 'new_api_refresh=initial' + cookie_attrs})
                return
            elif url.path == '/dashboard':
                html = '<main>Account</main>'
            elif url.path == '/profile':
                html = "<script>fetch('/api/user/auth/refresh',{method:'POST'}).then(()=>fetch('/api/user/self'))</script>"
            elif url.path == '/api/user/auth/refresh':
                await route.fulfill(json={'success': True, 'data': {'user': {'id': owner}}},
                                    headers={'set-cookie': 'new_api_refresh=rotated' + cookie_attrs})
                return
            elif url.path == '/api/user/self':
                await route.fulfill(json={'success': True, 'data': {'id': owner, 'quota': 500000, 'used_quota': 0}})
                return
            else:
                await route.fulfill(status=404)
                return
            await route.fulfill(content_type='text/html; charset=utf-8', body=html)

        await context.route('**/*', route_request)

        class Chrome:
            def __init__(self, executable, entry, proxy):
                self.entry = entry
                self.proxy_auth_required = False
                self.process = SimpleNamespace(returncode=None)

            async def __aenter__(self):
                await page.goto(self.entry)
                return self

            async def __aexit__(self, *args):
                pass

            async def tabs(self):
                return [SimpleNamespace(url=p.url, title='', id='test') for p in context.pages]

            @asynccontextmanager
            async def attached(self):
                assert page.url == domain + '/dashboard'
                yield browser, context

        monkeypatch.setattr(native_login, 'NativeChrome', Chrome)
        try:
            session = flow.start('anyrouter', previous, 'fixture', account_id)
            button = page.get_by_role('button', name='使用 LinuxDO 继续')
            if previous == 'github':
                async with page.expect_response(lambda r: r.status == 503):
                    await button.click(timeout=5000)
                assert session.status == 'waiting' and page.url == domain + '/sign-in'
            await button.click(timeout=5000)
            async with asyncio.timeout(6):
                while session.stage != 'waiting_upstream':
                    await asyncio.sleep(.02)
            assert session.method == 'linuxdo' and page.url == upstream
            assert store.credentials(store.account(account_id))['session'] == 'old'
            if owner is None:
                flow.cancel(session.id)
                await asyncio.gather(session.task, return_exceptions=True)
                assert store.credentials(store.account(account_id))['session'] == 'old'
                assert not any(path == '/profile' for _, path in visits)
                return
            await page.get_by_role('link', name='Authorize fixture').click()
            try:
                await asyncio.wait_for(asyncio.shield(session.task), 6)
            except TimeoutError:
                pytest.fail(f'{session.stage}: {session.message}, path={urlsplit(page.url).path}, visits={visits}, '
                            f'cookie_names={[c["name"] for c in await context.cookies()]}')
            assert visits.count(('anyrouter.example', '/api/oauth/state')) == (2 if previous == 'github' else 1)
            assert ('anyrouter.example', '/sign-up') not in visits
            row = store.account(account_id)
            if owner == 7:
                assert session.status == 'success' and row['login_via'] == 'linuxdo'
                assert store.credentials(row)['session'] == 'new_api_refresh=rotated'
                assert row['balance'] == 1
            else:
                assert session.status == 'failed' and '原账号不同' in session.message
                assert store.credentials(row)['session'] == 'old'
        finally:
            await flow.close()
            await browser.close()
            store.close()
