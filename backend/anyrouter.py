"""AnyRouter's first-party profile page owns the check-in and its security checks."""
import math
import re
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

from .quota import quota_snapshot


REFRESH_COOKIE = 'new_api_refresh'
REFRESH_PATH = '/api/user/auth'
COOKIE_PREFIX = REFRESH_COOKIE + '='
PAGE_TIMEOUT = 15_000
CARD_TITLE = re.compile(r'^(每日签到|每日簽到|Daily Check-in)$', re.I)
READY = re.compile(r'^(立即签到|立即簽到|签到|簽到|Check in now)$', re.I)
DONE = re.compile(r'^(已签到|已簽到|Checked in)$', re.I)
SECURITY = re.compile(r'^(安全验证|安全驗證|Security Check)$', re.I)
ALREADY = re.compile(r'^(?:(?:今天|今日)?(?:已经|已經|已)(?:签到|簽到)(?:过|過)?(?:了)?|already checked in(?: today)?)[。.!！]?$', re.I)


def session_cookies(session):
    if not session:
        return {}
    if session.startswith(COOKIE_PREFIX):
        return {REFRESH_COOKIE: session.removeprefix(COOKIE_PREFIX), 'new_api_has_session': '1'}
    return {'session': session}


async def refresh_cookie(context, domain):
    host = urlsplit(domain).hostname
    cookies = await context.cookies([domain + REFRESH_PATH + '/refresh'])
    return next((c['value'] for c in cookies if c.get('name') == REFRESH_COOKIE and c.get('value')
                 and c.get('domain', '').lstrip('.') == host and c.get('path') == REFRESH_PATH), None)


def matches_response(response, page, url, method):
    return (response.url.split('?', 1)[0] == url and response.request.method == method
            and not response.from_service_worker and response.frame == page.main_frame)


def on_profile(page, provider):
    return page.url.split('?', 1)[0].split('#', 1)[0].rstrip('/') == provider.domain + provider.checkin_page


async def read_profile(page, provider):
    """Let the SPA restore its session and read its own authenticated identity response."""
    async with page.expect_response(
        lambda r: matches_response(r, page, provider.domain + provider.user_info_path, 'GET'),
        timeout=PAGE_TIMEOUT,
    ) as incoming:
        await page.goto(provider.domain + provider.checkin_page, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT)
    response = await incoming.value
    if not response.ok or not on_profile(page, provider):
        return None
    body = await response.json()
    data = body.get('data') if isinstance(body, dict) and body.get('success') is True else None
    return data if isinstance(data, dict) and type(data.get('id')) is int and data['id'] > 0 else None


async def click_checkin(page, provider):
    heading = page.get_by_role('heading', name=CARD_TITLE)
    card = page.locator('[data-slot="card"]').filter(has=heading)
    ready = card.get_by_role('button', name=READY)
    done = card.get_by_role('button', name=DONE)
    security = page.get_by_role('dialog').filter(has=page.get_by_role('heading', name=SECURITY))
    submitted = False
    try:
        await ready.or_(done).wait_for(timeout=PAGE_TIMEOUT)
        if not on_profile(page, provider):
            return 'manual_required', '个人资料页已跳转，请重新授权登录。', None
        if await done.is_visible():
            return 'already_checked', '个人资料页显示今日已签到。', 0
        async with page.expect_response(
            lambda r: matches_response(r, page, provider.domain + '/api/user/checkin', 'POST'),
            timeout=PAGE_TIMEOUT,
        ) as incoming:
            await ready.click(timeout=PAGE_TIMEOUT)
            submitted = True
        response = await incoming.value
        if response.status in (401, 403, 429):
            return 'manual_required', '请前往 AnyRouter 个人资料页检查登录状态并完成网站验证。', None
        body = await response.json()
        if on_profile(page, provider) and isinstance(body, dict):
            if response.ok and body.get('success') is True and isinstance(body.get('data'), dict):
                amount = body['data'].get('quota_awarded')
                reward = (round(amount / provider.quota_per_unit, 2)
                          if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0 else None)
                return 'success', '个人资料页已确认签到成功。', reward
            message = str(body.get('message', '')).strip()
            if ALREADY.fullmatch(message):
                return 'already_checked', '站点确认今日已签到。', 0
            if 'turnstile' in message.lower():
                return 'manual_required', '请前往 AnyRouter 个人资料页完成安全验证后签到。', None
    except (PlaywrightTimeout, ValueError):
        pass
    if on_profile(page, provider):
        if await security.is_visible():
            return 'manual_required', '请前往 AnyRouter 个人资料页完成安全验证后签到。', None
        if submitted and await done.is_visible():
            return 'success', '个人资料页已更新为「已签到」。', None
    if submitted:
        return 'failed', '已点击签到，但站点尚未确认结果。请查看个人资料页。', None
    return 'manual_required', '未找到可操作的每日签到按钮，请查看 AnyRouter 个人资料页。', None


async def login_with_password(page, provider, credentials):
    login_url = provider.domain + provider.login_path
    await page.goto(login_url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT)
    if page.url.split('?', 1)[0].rstrip('/') != login_url:
        return False
    try:
        form = page.locator('form').filter(has=page.locator('input[type="password"]'))
        username = form.locator('input[autocomplete="username"], input[name="username"], input[type="email"]')
        await username.fill(credentials['email'], timeout=PAGE_TIMEOUT)
        await form.locator('input[type="password"]').fill(credentials['password'], timeout=PAGE_TIMEOUT)
        await form.locator('button[type="submit"]').click(timeout=PAGE_TIMEOUT)
        await page.wait_for_url(lambda url: url.startswith(provider.domain + '/')
                                and urlsplit(url).path.rstrip('/') != provider.login_path, timeout=PAGE_TIMEOUT)
        return True
    except PlaywrightTimeout:
        return False


async def run_profile_checkin(client, credentials, auth_mode):
    page, provider = client.page, client.provider
    result = {'status': 'manual_required', 'message': '个人资料页未能确认账号身份，请检查登录状态或重新授权。', 'reward': None}
    if auth_mode == 'password' and not await login_with_password(page, provider, credentials):
        result['message'] = '账号密码登录未通过，请检查凭据或在官网完成验证。'
        return result
    try:
        profile = await read_profile(page, provider)
    except (PlaywrightTimeout, ValueError):
        profile = None
    if not profile:
        return result
    if auth_mode == 'session' and str(profile['id']) != str(credentials['api_user']):
        result['message'] = '个人资料页的身份与保存账号不一致，请重新授权。'
        return result
    before = quota_snapshot(profile, provider.quota_per_unit)
    status, message, reward = await click_checkin(page, provider)
    result.update(status=status, message=message, reward=reward)
    if before:
        result['before_balance'] = before['balance']
    after = before if status == 'already_checked' else None
    if status == 'success':
        try:
            current = await read_profile(page, provider)
        except (PlaywrightError, ValueError):
            current = None
        if current and current['id'] != profile['id']:
            result['message'] += ' 后续查询的账号身份发生变化，已保留原余额和凭据。'
            return result
        after = quota_snapshot(current, provider.quota_per_unit)
        if not after:
            result['message'] += ' 签到后余额暂未确认，保留上次余额。'
        elif reward is None and before:
            result['reward'] = max(0, round(after['total'] - before['total'], 2))
    if after:
        result.update(after_balance=after['balance'], used_quota=after['used_quota'], total_quota=after['total'])
    # The SPA can rotate its path-scoped refresh cookie on each full navigation.
    if auth_mode == 'session':
        try:
            token = await refresh_cookie(client.context, provider.domain)
            result['_session_update'] = {'site_cookies': await client.export_site_cookies()}
            if token:
                result['_session_update']['session'] = COOKIE_PREFIX + token
        except PlaywrightError:
            result['message'] += ' 浏览器会话未能保存，若登录过期请重新授权。'
    return result
