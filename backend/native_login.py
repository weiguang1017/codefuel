"""Human-operated Chrome authorization with short target-site-only automation phases.

The temporary profile belongs to this login, never to the user's daily Chrome.
While the human signs in upstream, only the loopback tab list is read: no page
scripting, automation connection, fingerprint overrides or challenge interaction.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import urlsplit, quote

import httpx
from playwright.async_api import async_playwright, Error as PlaywrightError

POLL_INTERVAL = 1.0
RETURN_SETTLE = 2.0
FOREIGN_HOST_GRACE = 20.0


def has_challenge(pages):
    return any(any(word in page.title.lower() for word in ('just a moment', '请稍候', '请稍等', 'attention required', 'checking your browser')) for page in pages)


class NativeChrome:
    def __init__(self, executable, url, proxy=None):
        self.executable, self.url, self.proxy = executable, url, proxy
        self.process = self.profile = self.client = None
        self.endpoint = None
        self.proxy_auth_required = False

    def proxy_args(self):
        if not self.proxy:
            return []
        server = self.proxy['server']
        if server == 'direct://':
            return ['--no-proxy-server']
        parsed = urlsplit(server)
        if parsed.scheme not in ('http', 'https', 'socks5') or not parsed.hostname or not parsed.port:
            raise ValueError('Invalid proxy configuration')
        # Chrome's own proxy-auth prompt handles authentication. Never put the
        # configured username/password on the process command line or on disk.
        self.proxy_auth_required = bool(parsed.username or self.proxy.get('username'))
        host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
        return [f'--proxy-server={parsed.scheme}://{host}:{parsed.port}']

    async def __aenter__(self):
        try:
            if not self.executable or not Path(self.executable).is_file():
                raise FileNotFoundError('Google Chrome is required')
            proxy_args = self.proxy_args()
            self.profile = tempfile.TemporaryDirectory(prefix='codefuel-login-')
            # A nonzero port preserves Chrome's native behavior. Port 0 enables
            # its automation mode even when no automation client is attached.
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
            self.endpoint = f'http://127.0.0.1:{port}'
            self.process = await asyncio.create_subprocess_exec(
                self.executable, f'--user-data-dir={self.profile.name}',
                f'--remote-debugging-port={port}', '--remote-debugging-address=127.0.0.1',
                '--no-first-run', '--no-default-browser-check', *proxy_args, self.url,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.client = httpx.AsyncClient(base_url=self.endpoint, trust_env=False, timeout=2)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and self.process.returncode is None:
                try:
                    await self.tabs()
                    return self
                except (httpx.HTTPError, ValueError):
                    await asyncio.sleep(.2)
            raise RuntimeError('Chrome did not start')
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def tabs(self):
        response = await self.client.get('/json/list')
        response.raise_for_status()
        return [SimpleNamespace(url=tab.get('url', ''), title=tab.get('title', ''), id=tab.get('id'))
                for tab in response.json() if tab.get('type') == 'page']

    async def open_target(self, url, *, close_tabs=()):
        """Continue in this profile without connecting a page driver on the identity-provider page."""
        response = await self.client.put('/json/new?' + quote(url, safe=':/'))
        response.raise_for_status()
        for tab_id in close_tabs:
            if tab_id:
                await self.client.get('/json/close/' + quote(tab_id, safe=''))

    @asynccontextmanager
    async def attached(self):
        # Playwright's HTTP discovery honors HTTP_PROXY; resolve locally so
        # the loopback connection is never sent through an environment proxy.
        response = await self.client.get('/json/version')
        response.raise_for_status()
        websocket = response.json()['webSocketDebuggerUrl']
        address, local = urlsplit(websocket), urlsplit(self.endpoint)
        if (address.scheme != 'ws' or address.netloc != local.netloc
                or not address.path.startswith('/devtools/browser/')):
            raise ValueError('Invalid local Chrome endpoint')
        async with async_playwright() as driver:
            browser = await driver.chromium.connect_over_cdp(websocket, timeout=10000)
            try:
                yield browser, browser.contexts[0]
            finally:
                # For a CDP connection, close disconnects this client. The
                # human's window stays open if identity verification fails.
                await browser.close()

    async def __aexit__(self, *args):
        if self.client:
            await self.client.aclose()
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        if self.profile:
            # Windows may briefly retain file handles after Chrome exits.
            for attempt in range(5):
                try:
                    await asyncio.to_thread(self.profile.cleanup)
                    break
                except OSError:
                    if attempt == 4:
                        raise
                    await asyncio.sleep(.2 * (attempt + 1))


async def _prepare_native_site(native, flow, session, provider):
    """Briefly operate the target site, then disconnect as soon as upstream navigation starts."""
    from .login_flow import _origin
    from .agreements import accept_site_agreements
    from .login_pages import discover_login_page
    from .protocols import resolve_custom_protocol
    metadata = await native.tabs()
    if has_challenge(metadata) or any(urlsplit(p.url).hostname in ('linux.do', 'connect.linux.do') for p in metadata):
        return False
    async with native.attached() as (_, context):
        if session.cancelled:
            return False
        if any(urlsplit(p.url).hostname in ('linux.do', 'connect.linux.do') for p in context.pages):
            return False
        pages = [p for p in context.pages if _origin(p.url) == _origin(provider.domain)]
        if not pages:
            return False
        page = pages[-1]
        leaving = asyncio.Event()

        def on_request(request):
            if getattr(request, 'resource_type', None) != 'document':
                return
            location = urlsplit(request.url)
            if location.scheme == 'https' and location.hostname in ('linux.do', 'connect.linux.do'):
                leaving.set()

        context.on('request', on_request)

        async def prepare():
            current = await discover_login_page(page, provider, flow.store)
            await accept_site_agreements(page, current.domain)
            current = await resolve_custom_protocol(page, current, flow.store)
            if session.cancelled or _origin(page.url) != _origin(current.domain):
                return False
            # A visible site CAPTCHA must be completed in the unattached native window.
            challenge = await page.evaluate('''() => [...document.querySelectorAll('iframe[src*="captcha"],iframe[src*="challenges.cloudflare"],.tcaptcha-popup,.nc-container')]
                .some(el=>{const r=el.getBoundingClientRect(),s=getComputedStyle(el);return r.width>40&&r.height>40&&s.display!=='none'&&s.visibility!=='hidden'})''')
            if challenge:
                return False
            await accept_site_agreements(page, current.domain)
            if current.name == 'agentrouter':
                # Its button can become enabled before the SPA receives the OAuth client ID.
                client_id = await flow._wait_oauth_config(page, current, session.method)
                if not client_id:
                    return False
                session.oauth_client_id = client_id
            # No init scripts, UA overrides or navigation wait carry over into LinuxDO.
            return await flow._click_oauth(context, page, session.method, current, no_wait_after=True)

        work = asyncio.create_task(prepare())
        departed = asyncio.create_task(leaving.wait())
        try:
            done, _ = await asyncio.wait({work, departed}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
            if leaving.is_set():
                return True
            return await work if work in done else False
        finally:
            for task in (work, departed):
                if not task.done(): task.cancel()
            await asyncio.gather(work, departed, return_exceptions=True)
            context.remove_listener('request', on_request)


async def _verified_anyrouter_return(flow, page, provider, cookie):
    """Bind a rotating cookie to the site's own refresh and profile responses in this tab."""
    from http.cookies import SimpleCookie
    from . import anyrouter

    async def rotation(response):
        # Chrome need not expose Set-Cookie. Read the scoped cookie from the jar at
        # refresh time and require the same value after the authenticated profile read.
        issued = await flow._session_cookie(page.context, provider)
        sent = SimpleCookie(await response.request.header_value('cookie') or '')
        original = sent.get(anyrouter.REFRESH_COOKIE)
        if not original or anyrouter.COOKIE_PREFIX + original.value != cookie:
            return None
        body = await response.json()
        data = body.get('data') if isinstance(body, dict) and body.get('success') is True else None
        user = data.get('user') if isinstance(data, dict) else None
        if isinstance(user, dict) and type(user.get('id')) is int and issued and issued.startswith(anyrouter.COOKIE_PREFIX):
            return user['id'], issued
        return None

    observed = None
    def observe(response):
        nonlocal observed
        if (observed is None and response.ok and anyrouter.matches_response(
                response, page, provider.domain + anyrouter.REFRESH_PATH + '/refresh', 'POST')):
            observed = asyncio.create_task(rotation(response))

    page.on('response', observe)
    try:
        profile = await anyrouter.read_profile(page, provider)
        if not profile:
            return None
        current = await flow._session_cookie(page.context, provider)
        if current == cookie:
            return profile, cookie
        if observed and await asyncio.wait_for(observed, 4) == (profile['id'], current):
            return profile, current
        return None
    finally:
        page.remove_listener('response', observe)
        if observed:
            observed.cancel()
            await asyncio.gather(observed, return_exceptions=True)


PROFILE_OBSERVE_TIMEOUT = 10.0


def _jwt_expiry(token):
    """Read only the `exp` claim of a JWT-shaped token, for an expiry hint. Never verified,
    never trusted as identity: identity always comes from the site's own profile response."""
    import base64, json
    from datetime import datetime, timezone
    try:
        part = token.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        exp = claims.get('exp') if isinstance(claims, dict) else None
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
            return datetime.fromtimestamp(exp, timezone.utc).isoformat(timespec='seconds')
    except Exception:
        pass
    return None


async def _observed_bearer_login(page, provider):
    """Newer New API consoles keep no `session` cookie: the page sends a Bearer access token it
    holds itself (not in any readable storage). Reload the console once, take the token from the
    site's own same-origin /api/ request in this tab, then confirm it with our own same-origin read
    of the profile endpoint. The token is never logged; only allowlisted profile fields are kept.
    """
    from .login_flow import _origin
    from .protocols import response_data
    found = asyncio.get_running_loop().create_future()

    async def inspect(request):
        try:
            if found.done() or request.frame.page is not page:
                return
            location = urlsplit(request.url)
            if _origin(request.url) != _origin(provider.domain) or not location.path.startswith('/api/'):
                return
            value = (await request.all_headers()).get('authorization', '')
            if value[:7].lower() != 'bearer ':
                return
            token = value[7:].strip()
            if 20 <= len(token) <= 8000 and not any(c.isspace() for c in token) and not found.done():
                found.set_result(token)
        except Exception:
            return

    tasks = set()
    def observe(request):
        task = asyncio.create_task(inspect(request))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    page.context.on('request', observe)
    try:
        await page.reload(wait_until='domcontentloaded', timeout=20000)
        if _origin(page.url) != _origin(provider.domain):
            return None
        token = await asyncio.wait_for(asyncio.shield(found), PROFILE_OBSERVE_TIMEOUT)
    except TimeoutError:
        return None
    finally:
        page.context.remove_listener('request', observe)
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not found.done():
            found.cancel()
    result = await page.evaluate(r'''async (o) => {
      const target = new URL(o.path, o.origin);
      if (location.origin !== o.origin || target.origin !== o.origin) return null;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      try {
        const response = await fetch(target.href, {credentials: 'same-origin', cache: 'no-store', redirect: 'error',
          signal: controller.signal,
          headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'Authorization': `Bearer ${o.token}`}});
        if (!/application\/(?:[\w.-]+\+)?json\b/i.test(response.headers.get('content-type') || '')) return {status: response.status};
        return {status: response.status, url: response.url, body: await response.json()};
      } catch (e) { return null; }
      finally { clearTimeout(timer); }
    }''', {'path': provider.user_info_path, 'origin': provider.domain, 'token': token})
    if (not isinstance(result, dict) or result.get('status') != 200
            or _origin(result.get('url', '')) != _origin(provider.domain)
            or urlsplit(result.get('url', '')).path != urlsplit(provider.domain + provider.user_info_path).path):
        return None
    data = response_data(result.get('body'), provider)
    if (not isinstance(data, dict) or isinstance(data.get('id'), bool)
            or not str(data.get('id', '')).isdigit() or int(data['id']) <= 0):
        return None
    profile = {key: data[key] for key in ('id', 'username', 'quota', 'used_quota', 'checked_in') if key in data}
    return profile, token


async def _observed_site_profile(page, provider, cookie):
    """Reload the site's own console page once and accept the profile it fetches itself.

    Only the site's own same-origin GET to its profile endpoint counts, it must carry the
    exact session cookie we read from the jar, and the account id it sends must match the
    one the site returns. Only allowlisted fields are kept; nothing raw is logged or stored.
    """
    from http.cookies import SimpleCookie
    from .login_flow import _origin
    from .protocols import response_data
    target_path = urlsplit(provider.domain + provider.user_info_path).path
    found = asyncio.get_running_loop().create_future()

    async def inspect(response):
        try:
            request = response.request
            if (request.method != 'GET' or response.status != 200
                    or _origin(response.url) != _origin(provider.domain)
                    or urlsplit(response.url).path != target_path
                    or request.frame.page is not page):
                return
            headers = await request.all_headers()
            sent = SimpleCookie()
            sent.load(headers.get('cookie', ''))
            if 'session' not in sent or sent['session'].value != cookie:
                return
            if 'json' not in (await response.all_headers()).get('content-type', '').lower():
                return
            data = response_data(await response.json(), provider)
            if (not isinstance(data, dict) or isinstance(data.get('id'), bool)
                    or not str(data.get('id', '')).isdigit() or int(data['id']) <= 0):
                return
            claimed = headers.get(provider.api_user_key.lower())
            if claimed is not None and str(claimed) != str(data['id']):
                return
            if not found.done():
                found.set_result({key: data[key] for key in ('id', 'username', 'quota', 'used_quota', 'checked_in')
                                  if key in data})
        except Exception:
            return

    tasks = set()
    def observe(response):
        task = asyncio.create_task(inspect(response))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    page.context.on('response', observe)
    try:
        await page.reload(wait_until='domcontentloaded', timeout=20000)
        if _origin(page.url) != _origin(provider.domain):
            return None
        return await asyncio.wait_for(asyncio.shield(found), PROFILE_OBSERVE_TIMEOUT)
    except (TimeoutError, asyncio.TimeoutError):
        return None
    finally:
        page.context.remove_listener('response', observe)
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not found.done():
            found.cancel()


class _SharedNativeChrome:
    """Wraps an already-open, batch-shared NativeChrome so the per-item code
    below can keep using the familiar 'async with ... as native' shape without
    owning its process lifecycle. Teardown stays the batch owner's job — see
    LoginFlow.close_native_batch — so this never closes the browser itself."""
    def __init__(self, native):
        self._native = native

    async def __aenter__(self):
        return self._native

    async def __aexit__(self, *args):
        return False


async def _run_native_session(flow, session, provider, executable, *, native=None, reuse_login=False):
    from . import anyrouter
    from .login_flow import ACTIVE_STATUSES, WINDOW_TIMEOUT, PROVIDERS, _origin, verify_target_profile, chrome_user_agent
    from .protocols import ProtocolMismatch, is_sub2api
    from .proxy import browser_proxy
    from .agreements import accept_site_agreements
    from .upstream_imports import get_playwright_proxy
    shared = native is not None
    # reuse_login: an earlier platform in this batch already finished in this same
    # Chrome profile, so its LinuxDO login cookies are available here.
    reused = shared and reuse_login
    seed = [] if reused else list(getattr(session, 'seed_cookies', None) or [])
    # The method is fixed to LinuxDO in a batch or when preloading a saved LinuxDO login.
    batched = shared or bool(seed)
    session.batch_reused = reused
    try:
        if session.cancelled or session.status not in ACTIVE_STATUSES:
            return
        if session.account_id is not None:
            await flow.discard_browser_sessions(session.account_id)
        if shared:
            chrome_context = _SharedNativeChrome(native)
        else:
            proxy = browser_proxy(getattr(session, 'account_proxy', None))
            if proxy is None: proxy = get_playwright_proxy(use_proxy=provider.use_proxy)
            chrome_context = NativeChrome(executable, provider.domain + provider.login_path, proxy)
        async with chrome_context as native:
            if reused:
                # The LinuxDO login lives in the profile's cookies, not in any tab. Close every
                # tab from the previous platform: a leftover linux.do tab would otherwise look
                # like a pending upstream login and block the automatic entry click.
                await native.open_target(provider.domain + provider.login_path,
                                         close_tabs=[getattr(tab, 'id', None) for tab in await native.tabs()])
            if seed:
                # Brief attach while only the target site's login page is open (before any
                # navigation to LinuxDO): add the source account's linux.do cookies, detach.
                try:
                    async with native.attached() as (_, seed_context):
                        await seed_context.add_cookies(seed)
                    session.identity_seeded = True
                except Exception:
                    session.identity_seeded = False
                session.batch_reused = session.identity_seeded
                reused = session.identity_seeded
            session.status, session.stage = 'waiting', 'native_login'
            session.verification_paused, session.verification_auto = True, False
            anyrouter_reauth = provider.name == 'anyrouter'
            if anyrouter_reauth and not batched:
                session.method = 'manual'  # The user chooses the actual method on the official page.
            # In a LinuxDO batch the method is fixed, so AnyRouter's entry is clicked automatically too.
            auto_entry = batched or not anyrouter_reauth
            if reused:
                session.message = '已复用上一个平台的 LinuxDO 登录，正在自动打开本站 LinuxDO 入口；如出现授权同意页，请点击一次「允许」。'
            else:
                session.message = ('请在 Chrome 的 AnyRouter 登录页选择要使用的登录方式，返回本站后将核对原账号。'
                                   if anyrouter_reauth else '正在打开原生 Chrome；将自动处理本站登录协议并查找 LinuxDO 入口。真人验证请在浏览器中完成。')
                if native.proxy_auth_required:
                    session.message += ' 如 Chrome 要求代理认证，请手动输入代理用户名和密码。'
            deadline = time.monotonic() + WINDOW_TIMEOUT
            entry_attempted = False
            site_since = returned_since = None
            upstream_seen = False
            foreign_since = None
            was_returned = False
            while time.monotonic() < deadline:
                if session.cancelled or session.status not in ACTIVE_STATUSES:
                    return
                if native.process.returncode is not None:
                    session.status, session.message = 'cancelled', '登录窗口已关闭，未保存账号。'
                    return
                try: pages = await native.tabs()
                except (httpx.HTTPError, ValueError):
                    await asyncio.sleep(POLL_INTERVAL);continue
                if not pages:
                    session.status, session.message = 'cancelled', '登录窗口已关闭，未保存账号。'
                    return
                provider = PROVIDERS[session.provider]
                tabs = SimpleNamespace(pages=pages)
                if anyrouter_reauth:
                    # A legacy account's saved method can be absent from today's login page.
                    # Follow the provider the user actually opened in this isolated window.
                    for method in ('linuxdo', 'github'):
                        callback = any(_origin(p.url) == _origin(provider.domain)
                                       and urlsplit(p.url).path.rstrip('/') == f'/oauth/{method}' for p in pages)
                        if callback or flow._upstream_auth_pending(SimpleNamespace(method=method), tabs):
                            session.method = method
                            break
                pending = flow._upstream_auth_pending(session, tabs)
                challenge = has_challenge(pages)
                upstream_seen = upstream_seen or pending
                homes = [p for p in pages if flow._linuxdo_home(p.url)]
                returned = [p for p in pages if _origin(p.url) == _origin(provider.domain)
                            and not flow._is_login_page(p.url, provider)
                            and not urlsplit(p.url).path.startswith(('/oauth', '/api/', '/auth/'))]
                if anyrouter_reauth:
                    # A same-tab return can finish between polls. This window started empty.
                    upstream_seen = upstream_seen or (bool(returned) and not was_returned)
                    was_returned = bool(returned)
                requested = session.resume_event.is_set();session.resume_event.clear()
                continued = session.oauth_continue_event.is_set();session.oauth_continue_event.clear()
                own = [p for p in pages if _origin(p.url) == _origin(provider.domain)]
                if not (homes or returned or pending or challenge or own) and not anyrouter_reauth:
                    # Nothing recognizes this page: it is not LinuxDO/GitHub, not our
                    # configured site, and not a known challenge screen. The most common
                    # cause is the site's own login page redirecting to a different host
                    # than the one saved for it (a rebrand/alias). Diagnose only — never
                    # rewrite the saved site address from here.
                    foreign_host = next((urlsplit(p.url).hostname for p in reversed(pages)
                                         if urlsplit(p.url).scheme == 'https' and urlsplit(p.url).hostname
                                         and urlsplit(p.url).hostname not in ('linux.do', 'connect.linux.do', 'github.com')), None)
                    foreign_since = foreign_since or (time.monotonic() if foreign_host else None)
                    if foreign_host and time.monotonic() - foreign_since >= FOREIGN_HOST_GRACE:
                        session.message = (f'浏览器当前停在 https://{foreign_host}，与已保存的站点地址 {provider.domain} 不一致；'
                                           '这通常是该站点更换了域名。请到「站点管理」把网址改为这个地址后重新发起授权，无需重新登录 LinuxDO。')
                else:
                    foreign_since = None
                if homes and not returned and not pending and not challenge:
                    session.stage = 'linuxdo_home'
                    session.verification_paused, session.verification_auto = False, False
                    session.oauth_continue_available = session.linuxdo_continue_count < 3
                    session.message = 'LinuxDO 当前停在社区首页。完成登录后点击「继续原站点授权」，会保留本次登录状态。'
                    if continued and session.oauth_continue_available:
                        session.linuxdo_continue_count += 1
                        session.oauth_continue_available = False
                        await native.open_target(provider.domain + provider.login_path,
                                                 close_tabs=[getattr(p, 'id', None) for p in homes])
                        entry_attempted = False;site_since = None
                    await asyncio.sleep(POLL_INTERVAL);continue
                session.oauth_continue_available = False
                if pending or challenge:
                    site_since = returned_since = None
                    session.status, session.stage = 'waiting', 'waiting_upstream' if anyrouter_reauth and pending else 'native_login'
                    session.verification_paused, session.verification_auto = not (anyrouter_reauth and pending), False
                    session.message = ('已复用 LinuxDO 登录：如出现授权同意页，请点击「允许」；若 LinuxDO 仍要求登录，说明上一个平台的登录未保留，请完成后继续。'
                                       if reused else
                                       '请在 Chrome 中完成网站登录或验证，返回 AnyRouter 后将自动核对身份。'
                                       if anyrouter_reauth else '请在原生 Chrome 中完成 LinuxDO 登录、真人验证和授权；验证期间应用不连接页面驱动，返回本站后自动保存。')
                    await asyncio.sleep(POLL_INTERVAL);continue
                ready = bool(returned) and upstream_seen
                returned_since = (returned_since or time.monotonic()) if ready else None
                if ready and (requested or time.monotonic() - returned_since >= RETURN_SETTLE):
                    upstream_seen = False
                    session.status, session.stage = 'verifying', 'verifying_target'
                    session.verification_paused = False
                    session.message = '已返回原站点，正在确认本站身份并保存登录状态…'
                    failure = None
                    async with native.attached() as (browser, context):
                        for page in reversed(context.pages):
                            if _origin(page.url) != _origin(provider.domain) or flow._is_login_page(page.url, provider):
                                continue
                            if urlsplit(page.url).path.startswith(('/oauth', '/api/', '/auth/')):
                                continue
                            from .protocols import resolve_custom_protocol
                            provider = await resolve_custom_protocol(page, provider, flow.store)
                            await accept_site_agreements(page, provider.domain)
                            cookie = await flow._session_cookie(context, provider)
                            if not cookie and not is_sub2api(provider) and not anyrouter_reauth:
                                # Newer New API consoles authenticate with a Bearer access token
                                # instead of a `session` cookie (e.g. RunToken at runtk.pro).
                                try:
                                    bearer = await _observed_bearer_login(page, provider)
                                except Exception:
                                    bearer = None
                                if bearer:
                                    profile, token = bearer
                                    session.auth_scheme = 'bearer'
                                    session.token_expires_at = _jwt_expiry(token)
                                    await flow._complete_login(session, profile, token, context)
                                    return
                            if not cookie:
                                failure = failure or 'cookie'
                                # Diagnose only: record the NAMES of this site's cookies and
                                # storage keys (never values) so the real login credential's
                                # name can be identified and supported.
                                try:
                                    names = sorted({c.get('name', '') for c in await context.cookies([provider.domain + '/'])} - {''})
                                    keys = await page.evaluate('''origin => location.origin === origin
                                        ? [...Object.keys(localStorage).map(k => 'local:' + k), ...Object.keys(sessionStorage).map(k => 'session:' + k)]
                                        : []''', provider.domain)
                                    session.cookie_diagnostic = ('Cookie: ' + (', '.join(names[:12]) or '无')
                                                                 + '；存储: ' + (', '.join(str(k)[:40] for k in keys[:12]) or '无'))
                                except Exception:
                                    pass
                                continue
                            if anyrouter_reauth and cookie.startswith(anyrouter.COOKIE_PREFIX):
                                try:
                                    verified = await _verified_anyrouter_return(flow, page, provider, cookie)
                                except (PlaywrightError, TimeoutError, ValueError):
                                    verified = None
                                if not verified:
                                    continue
                                profile, cookie = verified
                            else:
                                try: profile = await verify_target_profile(page, provider)
                                except Exception: profile = None
                                if not profile and not is_sub2api(provider):
                                    # Newer New API front-ends (e.g. the "default" theme) don't keep
                                    # the user id in localStorage, so our own read lacks the
                                    # New-Api-User header. Fall back to the site's own profile call.
                                    try: profile = await _observed_site_profile(page, provider, cookie)
                                    except Exception: profile = None
                                if not profile:
                                    failure = 'profile'
                                    continue
                            if profile and cookie == await flow._session_cookie(context, provider):
                                if session.provider == 'agentrouter':
                                    session.oauth_user_agent = await chrome_user_agent(browser)
                                await flow._complete_login(session, profile, cookie, context)
                                return
                    session.message = ('已检测到本站页面，但账号接口未返回有效身份；请确认控制台已显示登录后的余额，再点击检测并保存。'
                                       if failure == 'profile' else
                                       '已回到本站，但未读取到本站登录会话（session）；请确认已在控制台登录，再点击检测并保存。'
                                       + (f'〔诊断：{session.cookie_diagnostic}〕' if getattr(session, 'cookie_diagnostic', None) else '')
                                       if failure == 'cookie' else
                                       '尚未确认本站登录成功，请在浏览器中完成验证；进入控制台后点击检测并保存。')
                elif requested and returned:
                    # Explicit verification retry, after an earlier blocked balance/identity request.
                    upstream_seen = True;returned_since = None
                elif auto_entry and not entry_attempted and any(flow._is_login_page(p.url, provider) for p in own):
                    site_since = site_since or time.monotonic()
                    if time.monotonic() - site_since >= RETURN_SETTLE:
                        entry_attempted = True
                        session.stage = 'preparing_native_site'
                        session.verification_paused, session.verification_auto = False, True
                        session.message = '正在处理原站点的协议复选框与 LinuxDO 登录入口…'
                        try:
                            started = await _prepare_native_site(native, flow, session, provider)
                            upstream_seen = upstream_seen or started
                        except PlaywrightError:
                            pass
                        provider = PROVIDERS[session.provider]
                        session.message = '请在浏览器中完成登录与授权；如未自动跳转，可点击站内 LinuxDO 按钮。'
                elif requested:
                    session.message = '浏览器尚未返回本站控制台，请先完成登录、真人验证与授权。'
                session.status, session.stage = 'waiting', 'native_login'
                session.verification_paused, session.verification_auto = True, False
                await asyncio.sleep(POLL_INTERVAL)
            session.status, session.message = 'expired', '授权等待超时，尚未确认本站身份，未保存账号。'
    except asyncio.CancelledError:
        if session.status in ACTIVE_STATUSES: session.status, session.message = 'cancelled', '已取消授权。'
        raise
    except ProtocolMismatch as error:
        session.status, session.message = 'unavailable', str(error)
    except FileNotFoundError:
        session.status, session.message = 'failed', '未找到 Google Chrome，请安装后重试。'
    except Exception:
        if session.status in ACTIVE_STATUSES:
            session.status, session.message = 'failed', '原生 Chrome 登录未完成，请检查浏览器或所选代理后重试。'
    finally:
        session.oauth_continue_available = False
        session.oauth_continue_event.clear()


async def run_native_login(flow, session):
    from .engine import LOCAL_CHROME
    from .providers import PROVIDERS
    provider = PROVIDERS[session.provider]
    batch_id = getattr(session, 'batch_id', None)
    if not batch_id:
        await _run_native_session(flow, session, provider, LOCAL_CHROME)
        return
    # window_lock already serializes every login session, native or not, so by
    # the time a later queue item reaches here the earlier one has either
    # already registered its native Chrome below or finished without one —
    # never both at once. No extra locking is needed to read/write this dict.
    native = flow.native_batches.get(batch_id)
    if native is not None and (native.process is None or native.process.returncode is not None):
        # The user closed the shared Chrome; start over with a fresh one.
        await flow.close_native_batch(batch_id)
        native = None
    created_here = native is None
    if created_here:
        from .proxy import browser_proxy
        from .upstream_imports import get_playwright_proxy
        proxy = browser_proxy(getattr(session, 'account_proxy', None))
        if proxy is None:
            proxy = get_playwright_proxy(use_proxy=provider.use_proxy)
        native = await NativeChrome(LOCAL_CHROME, provider.domain + provider.login_path, proxy).__aenter__()
        flow.native_batches[batch_id] = native
    try:
        await _run_native_session(flow, session, provider, LOCAL_CHROME, native=native,
                                  reuse_login=not created_here)
    except BaseException:
        if created_here:
            # The shared browser never got a chance to serve any platform; a later
            # queue item must not try to drive what may now be a broken process.
            await flow.close_native_batch(batch_id)
        raise
