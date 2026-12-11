"""Human-completed check-in for sites whose check-in requires a human verification.

Some sites (e.g. RunToken, with Cloudflare Turnstile) reject a check-in request that does
not carry a token produced by a human-verification widget. The app never solves, clicks or
scripts that widget. It only opens the site's wallet page in an isolated native Chrome, reads
the balance before and after, and records the result. While the human signs in, verifies and
clicks check-in, no automation client is attached: only the loopback tab list is read.
"""
import asyncio
import time
from urllib.parse import urlsplit

import httpx

from .cookies import site_cookies
from .login_flow import (ACTIVE_STATUSES, WINDOW_TIMEOUT, LoginConflict, LoginSession, _origin,
                         verify_target_profile)
from .native_login import NativeChrome, _jwt_expiry, _observed_bearer_login, has_challenge
from .protocols import is_sub2api, profile_snapshot
from .providers import PROVIDERS
from .proxy import browser_proxy
from .upstream_imports import get_playwright_proxy

WALLET_PATH = '/wallet'
POLL_INTERVAL = 1.0
RETURN_SETTLE = 2.0
METHOD = 'assisted'


def _money(value, currency):
    if currency == 'CNY':
        return f'¥{value:.2f}'
    if currency == 'credits':
        return f'{value:.2f} 积分'
    return f'${value:.2f}'


def supported(row, provider):
    """Only browser-authorized accounts of configurable New API / Sub2API sites."""
    return bool(row and provider and provider.active and provider.custom
                and not provider.checkin_page and row['auth_mode'] == 'session')


def start(flow, account_id):
    with flow.store.lock:
        row = flow.store.account(account_id)
        if not row:
            raise LookupError('账号不存在')
        provider = PROVIDERS.get(row['provider'])
        if not supported(row, provider):
            raise ValueError('该账号不支持手动协助签到；仅浏览器授权的自定义站点账号可用。')
        if row['status'] in ('queued', 'running') or flow.is_authorizing(account_id):
            raise LoginConflict('账号正在排队、签到或授权，请稍后再试。')
        current = flow.sessions.get(flow.active_id)
        if current and current.status in ACTIVE_STATUSES:
            raise LoginConflict('已有浏览器窗口正在等待完成，请先完成或取消它。')
        session = LoginSession(row['provider'], METHOD, row['name'], account_id, row['interval_hours'])
        session.stage = 'assisted_opening'
        session.message = '正在打开站点钱包页…'
        flow.sessions[session.id] = session
        flow.active_id = session.id
        flow._prune()
        session.task = asyncio.create_task(_run(flow, session))
        return session


async def read_account(flow, native, provider, api_user):
    """Briefly attach and read this site's verified identity and balance.

    Returns (profile, credential_update), 'mismatch' when a different account is signed in,
    or None when no signed-in site page could be verified. Identity only ever comes from the
    site's own profile response; the saved account id must match before anything is kept.
    """
    async with native.attached() as (_, context):
        for page in reversed(context.pages):
            if _origin(page.url) != _origin(provider.domain) or flow._is_login_page(page.url, provider):
                continue
            if urlsplit(page.url).path.startswith(('/oauth', '/api/', '/auth/')):
                continue
            profile, update = None, {}
            cookie = await flow._session_cookie(context, provider)
            if cookie:
                try:
                    profile = await verify_target_profile(page, provider, api_user)
                except Exception:
                    profile = None
                if profile and cookie == await flow._session_cookie(context, provider):
                    update = {'session': cookie}
                else:
                    profile = None
            elif not is_sub2api(provider):
                try:
                    bearer = await _observed_bearer_login(page, provider)
                except Exception:
                    bearer = None
                if bearer:
                    profile, token = bearer
                    update = {'session': token, 'auth_scheme': 'bearer'}
                    expires = _jwt_expiry(token)
                    if expires:
                        update['token_expires_at'] = expires
            if not profile:
                continue
            if str(profile.get('id')) != str(api_user):
                return 'mismatch'
            update['site_cookies'] = site_cookies(await context.cookies([provider.domain]), provider)
            return profile, update
    return None


async def _run(flow, session):
    from .engine import LOCAL_CHROME
    async with flow.window_lock:
        await _run_locked(flow, session, LOCAL_CHROME)


def _finish(session, status, message):
    session.status, session.message = status, message
    session.verification_paused = False


async def _run_locked(flow, session, executable):
    store = flow.store
    started = time.monotonic()
    row = store.account(session.account_id)
    provider = PROVIDERS.get(row['provider']) if row else None
    if session.cancelled or not supported(row, provider):
        if not session.cancelled:
            _finish(session, 'failed', '账号或站点配置已变化，未执行手动签到。')
        return
    credentials = store.credentials(row)
    api_user = str(credentials.get('api_user') or '')
    run_id = store.begin_run(row, 'manual')
    result = None
    before = None
    try:
        proxy = browser_proxy(credentials.get('proxy'))
        if proxy is None:
            proxy = get_playwright_proxy(use_proxy=provider.use_proxy)
        seed = (flow._oauth_cookies(credentials.get('linuxdo_identity_cookies') or [], 'linuxdo')
                + site_cookies(credentials.get('site_cookies') or [], provider))
        async with NativeChrome(executable, 'about:blank', proxy) as native:
            if seed:
                # Only on the blank start tab, before any site or verification page loads.
                try:
                    async with native.attached() as (_, context):
                        await context.add_cookies(seed)
                except Exception:
                    pass
            page_path = getattr(provider, 'checkin_page_path', None) or WALLET_PATH
            await native.open_target(provider.domain + page_path,
                                     close_tabs=[getattr(tab, 'id', None) for tab in await native.tabs()])
            session.status, session.stage = 'waiting', 'assisted_login'
            session.message = (f'已在 Chrome 打开签到页 {page_path}。如需登录请先登录（已保存的 LinuxDO 登录会自动带入）；'
                               '登录后程序会先读取一次签到前余额，页面会刷新一次。')
            deadline = time.monotonic() + WINDOW_TIMEOUT
            settled_since = None
            while time.monotonic() < deadline:
                if session.cancelled or session.status not in ACTIVE_STATUSES:
                    return
                if native.process.returncode is not None:
                    result = {'status': 'interrupted', 'message': '签到窗口已关闭，未记录签到结果。'}
                    return
                try:
                    pages = await native.tabs()
                except (httpx.HTTPError, ValueError):
                    await asyncio.sleep(POLL_INTERVAL)
                    continue
                if not pages:
                    result = {'status': 'interrupted', 'message': '签到窗口已关闭，未记录签到结果。'}
                    return
                on_site = [p for p in pages if _origin(p.url) == _origin(provider.domain)
                           and not flow._is_login_page(p.url, provider)
                           and not urlsplit(p.url).path.startswith(('/oauth', '/api/', '/auth/'))]
                ready = bool(on_site) and not has_challenge(pages)

                if before is None:
                    # Step 1: once signed in on the site, read the balance before check-in.
                    settled_since = (settled_since or time.monotonic()) if ready else None
                    if not ready or time.monotonic() - settled_since < RETURN_SETTLE:
                        await asyncio.sleep(POLL_INTERVAL)
                        continue
                    session.stage = 'assisted_reading'
                    session.message = '正在读取签到前余额，页面会刷新一次，请稍候再点击签到…'
                    read = await read_account(flow, native, provider, api_user)
                    if read == 'mismatch':
                        result = {'status': 'failed',
                                  'message': '浏览器中登录的不是该账号，未执行或记录签到；请退出后用该账号重新登录。'}
                        return
                    if read is None:
                        settled_since = None
                        session.stage = 'assisted_login'
                        session.message = '尚未确认本站登录身份；请在 Chrome 中完成登录并停留在钱包页。'
                        await asyncio.sleep(POLL_INTERVAL)
                        continue
                    profile, update = read
                    snapshot = profile_snapshot(profile, provider)
                    before = snapshot or {}
                    session.status, session.stage = 'waiting', 'assisted_checkin'
                    session.verification_paused = True
                    amount = (f'签到前余额 {_money(before["balance"], provider.currency)}。'
                              if before.get('balance') is not None else '签到前余额暂未取得。')
                    session.message = (f'{amount}现在请在钱包页点击「立即签到」并完成人机验证，'
                                       '完成后回到这里点击「我已签到，核对结果」。')
                    continue

                # Step 2: wait for the human to say the check-in is done.
                if not session.resume_event.is_set():
                    await asyncio.sleep(POLL_INTERVAL)
                    continue
                session.resume_event.clear()
                if not ready:
                    session.status, session.verification_paused = 'waiting', True
                    session.message = '浏览器当前不在本站页面或仍在验证中；请回到钱包页后再点击核对。'
                    continue
                session.status, session.stage = 'verifying', 'assisted_verifying'
                session.message = '正在核对本站身份与签到后余额…'
                read = await read_account(flow, native, provider, api_user)
                if read == 'mismatch':
                    result = {'status': 'failed', 'message': '浏览器中登录的账号已变化，未记录签到结果。'}
                    return
                if read is None:
                    session.status, session.stage, session.verification_paused = 'waiting', 'assisted_checkin', True
                    session.message = '未能确认本站登录身份；请确认钱包页已显示登录后的余额，再点击核对。'
                    continue
                profile, update = read
                after = profile_snapshot(profile, provider)
                store.patch(row['id'], encrypted=store.encrypt_credentials(
                    {**store.credentials(store.account(row['id'])), **update}))
                result = _outcome(before, after, provider)
                return
            result = {'status': 'interrupted', 'message': '手动签到等待超时，未记录签到结果。'}
    except asyncio.CancelledError:
        result = {'status': 'interrupted', 'message': '已取消手动签到，未记录签到结果。'}
        raise
    except FileNotFoundError:
        result = {'status': 'failed', 'message': '未找到 Google Chrome，请安装后重试。'}
    except Exception:
        result = {'status': 'failed', 'message': '手动签到窗口未能完成，请检查浏览器或所选代理后重试。'}
    finally:
        if result is None:
            result = {'status': 'interrupted', 'message': '已取消手动签到，未记录签到结果。'}
        result['duration_ms'] = int((time.monotonic() - started) * 1000)
        if before and before.get('balance') is not None and 'before_balance' not in result:
            result['before_balance'] = before['balance']
        store.finish_run(run_id, row['id'], result, 'manual')
        session.assisted_result = result['status']
        _finish(session, 'success' if result['status'] in ('success', 'synced') else
                'cancelled' if result['status'] == 'interrupted' else 'failed', result['message'])


def _outcome(before, after, provider):
    result = {'before_balance': before.get('balance')}
    if not after or after.get('balance') is None:
        result.update(status='synced', message='已确认账号身份，但签到后余额暂未取得；签到结果请在钱包页确认。')
        return result
    result.update(after_balance=after['balance'], used_quota=after.get('used_quota'), total_quota=after.get('total'))
    previous = before.get('balance')
    if previous is not None and after['balance'] > previous + 1e-9:
        reward = round(after['balance'] - previous, 2)
        result.update(status='success', reward=reward,
                      message=f'手动签到已核对：余额较签到前增加 {_money(reward, provider.currency)}，按本次签到奖励记录。')
    else:
        result.update(status='synced',
                      message='已核对：余额未增加。可能今日已签到或签到未成功，请在钱包页确认；本次已同步余额。')
    return result
