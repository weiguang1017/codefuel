"""Encrypted credentials and persistent local state."""
import json
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken
from .paths import DB_NAME, data_dir
from .proxy import public_proxy
from .providers import PROVIDERS
from .human_check import is_pending

DATA_DIR = data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
try:
    DATA_DIR.chmod(0o700)
except OSError:
    pass


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or utcnow()).isoformat(timespec='seconds')


def local_date(value):
    """Return the machine-local calendar date for a stored timestamp."""
    return datetime.fromisoformat(value).astimezone().date()


def amount_group(row):
    return f'credits:{row["provider"]}' if row['currency'] == 'credits' else row['currency']


def cooldown_message(row):
    """人工重试前的风控冷却提示；未在冷却期内则返回 None。"""
    until = row['waf_cooldown_until'] if 'waf_cooldown_until' in row.keys() else None
    if not until:
        return None
    remaining = datetime.fromisoformat(until) - utcnow()
    if remaining.total_seconds() <= 0:
        return None
    minutes = max(1, int(remaining.total_seconds() // 60))
    hours, mins = divmod(minutes, 60)
    human = f'{hours} 小时 {mins} 分钟' if hours else f'{mins} 分钟'
    return (f'该账号此前触发了站点「滑动验证」，仍处于风控冷却期，还需约 {human} 后重试更容易成功；'
            '如需立即处理，建议为该账号更换一个独立代理后再重试，或前往官网完成人工验证后再试；'
            '直接重复点击「立即执行」通常只会再次撞上同一限制。')


class Store:
    def __init__(self, db_path=None, key_path=None):
        self.db_path = Path(db_path or DATA_DIR / DB_NAME)
        self.key_path = Path(key_path or DATA_DIR / 'secret.key')
        self.lock = threading.RLock()
        if not self.key_path.exists():
            key = Fernet.generate_key()
            fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(key)
        elif os.name != 'nt' and self.key_path.stat().st_mode & 0o077:
            raise RuntimeError('数据目录的密钥权限过宽，请将该文件权限设为 600。')
        self.fernet = Fernet(self.key_path.read_bytes())
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA foreign_keys=ON')
        self._migrate()
        if os.name != 'nt':
            os.chmod(self.db_path, 0o600)

    def _migrate(self):
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            provider TEXT NOT NULL, auth_mode TEXT NOT NULL,
            encrypted TEXT NOT NULL, enabled INTEGER DEFAULT 1,
            status TEXT DEFAULT 'idle', last_run TEXT, next_run TEXT,
            last_message TEXT DEFAULT '等待首次签到', balance REAL, used_quota REAL,
            total_quota REAL, has_snapshot INTEGER DEFAULT 0,
            interval_hours INTEGER DEFAULT 6, created_at TEXT NOT NULL,
            login_via TEXT
        );
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER,
            account_name TEXT NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
            trigger_type TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
            before_balance REAL, after_balance REAL, reward REAL,
            message TEXT, duration_ms INTEGER
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS custom_providers (
            id TEXT PRIMARY KEY, config TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        ''')
        columns = {row['name'] for row in self.db.execute('PRAGMA table_info(accounts)').fetchall()}
        if 'login_via' not in columns:
            self.db.execute('ALTER TABLE accounts ADD COLUMN login_via TEXT')
        if 'waf_cooldown_until' not in columns:
            self.db.execute('ALTER TABLE accounts ADD COLUMN waf_cooldown_until TEXT')
        run_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(runs)').fetchall()}
        if 'currency' not in run_columns:
            self.db.execute("ALTER TABLE runs ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'")
        # Restore accounts paused by the retired membership preview; preserve scheduling preferences and credentials.
        self.db.execute("UPDATE accounts SET status='idle',last_message=? WHERE status='vip_required'",
                        ('已恢复普通签到，等待下一次执行。',))
        if not self.db.execute('SELECT 1 FROM settings WHERE key="scheduler"').fetchone():
            self.db.execute('INSERT INTO settings VALUES("scheduler",?)', (json.dumps({'enabled': True, 'interval_hours': 6}),))
        self.db.commit()

    def close(self):
        self.db.close()

    def provider_configs(self):
        with self.lock:
            return [{'id': r['id'], 'config': json.loads(r['config']), 'active': bool(r['active'])}
                    for r in self.db.execute('SELECT * FROM custom_providers ORDER BY rowid')]

    def save_provider(self, provider_id, config, *, active=True):
        with self.lock:
            self.db.execute('INSERT INTO custom_providers(id,config,active) VALUES(?,?,?) '
                            'ON CONFLICT(id) DO UPDATE SET config=excluded.config,active=excluded.active',
                            (provider_id, json.dumps(config), int(active)))
            self.db.commit()

    def recover_interrupted(self):
        """Mark unfinished work honestly on restart; never claim it completed."""
        with self.lock:
            interrupted = self.db.execute("SELECT id FROM accounts WHERE status IN ('queued','running') "
                                          "UNION SELECT account_id FROM runs WHERE status='running'").fetchall()
            for row in interrupted:
                self.interrupt_account(row['id'], '程序退出，任务未完成，可重新执行。')
            return len(interrupted)

    def interrupt_account(self, account_id, message):
        """Release unfinished work, including a queue entry without a run record."""
        with self.lock:
            now = utcnow()
            self.db.execute("UPDATE runs SET status='interrupted',finished_at=?,message=? "
                            "WHERE account_id IS ? AND status='running'", (iso(now), message, account_id))
            row = self.account(account_id)
            if row and row['status'] in ('queued', 'running'):
                self.patch(account_id, status='interrupted', last_message=message,
                           next_run=iso(now + timedelta(hours=row['interval_hours'])))
            self.db.commit()

    def settings(self):
        row = self.db.execute('SELECT value FROM settings WHERE key="scheduler"').fetchone()
        data = json.loads(row['value'])
        return {'scheduler_enabled': data['enabled'], 'interval_hours': data['interval_hours']}

    def update_settings(self, enabled, hours):
        with self.lock:
            self.db.execute('UPDATE settings SET value=? WHERE key="scheduler"', (json.dumps({'enabled': enabled, 'interval_hours': hours}),))
            self.db.execute('UPDATE accounts SET interval_hours=?, next_run=?', (hours, iso(utcnow() + timedelta(hours=hours))))
            self.db.commit()

    def encrypt_credentials(self, data):
        return self.fernet.encrypt(json.dumps(data).encode()).decode()

    def credentials(self, row):
        try:
            return json.loads(self.fernet.decrypt(row['encrypted']).decode())
        except (InvalidToken, ValueError):
            raise RuntimeError('凭据无法解密，请确认原 secret.key 与数据库放在一起。')

    def public_account(self, row):
        data = {k: row[k] for k in ('id', 'name', 'provider', 'auth_mode', 'enabled', 'status',
                'last_run', 'next_run', 'last_message', 'balance', 'used_quota', 'interval_hours')}
        data['enabled'] = bool(row['enabled'])
        data['login_via'] = row['login_via'] if 'login_via' in row.keys() else None
        data['proxy'] = public_proxy(self.credentials(row).get('proxy'))
        provider = PROVIDERS.get(row['provider'])
        data['currency'] = provider.currency if provider else 'USD'
        data['assisted_pending'] = is_pending(row)
        return data

    def accounts(self, enabled_only=False):
        sql = 'SELECT * FROM accounts' + (' WHERE enabled=1' if enabled_only else '') + ' ORDER BY id'
        return self.db.execute(sql).fetchall()

    def account(self, account_id):
        return self.db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()

    def add_account(self, data):
        encrypted = self.encrypt_credentials({k: data[k] for k in ('email', 'password', 'session', 'api_user', 'refresh_token', 'oauth_cookies', 'site_cookies', 'oauth_user_agent', 'proxy', 'linuxdo_identity_cookies', 'auth_scheme', 'token_expires_at') if data.get(k)})
        now = utcnow()
        with self.lock:
            cur = self.db.execute('INSERT INTO accounts (name,provider,auth_mode,encrypted,enabled,interval_hours,next_run,created_at,login_via) VALUES(?,?,?,?,?,?,?,?,?)',
                (data['name'], data['provider'], data['auth_mode'], encrypted, int(data.get('enabled', True)),
                 data['interval_hours'], iso(now + timedelta(hours=data['interval_hours'])), iso(now), data.get('login_via')))
            self.db.commit()
            return cur.lastrowid

    def find_account(self, provider, api_user):
        """Id of an existing browser-authorized account for this exact site identity, if any.

        Identity = provider + the user id the site itself returned. Names are not used:
        two different people may share a display name, one person may rename an account.
        """
        with self.lock:
            rows = self.db.execute("SELECT * FROM accounts WHERE provider=? AND auth_mode='session' ORDER BY id",
                                   (provider,)).fetchall()
            for row in rows:
                try:
                    saved = self.credentials(row)
                except RuntimeError:
                    continue
                if saved.get('api_user') is not None and str(saved['api_user']) == str(api_user):
                    return row['id']
        return None

    def apply_login(self, account_id, session, api_user, login_via, balance=None, used_quota=None, *, provider,
                    name=None, interval_hours=None, oauth_cookies=None, site_cookies=None, oauth_user_agent=None, proxy=None, refresh_token=None,
                    checked_in=None, linuxdo_identity_cookies=None, auth_scheme=None, token_expires_at=None):
        """保存前再次核对平台、运行状态和已有站点身份。"""
        with self.lock:
            row = self.account(account_id)
            if not row:
                return False
            if row['provider'] != provider:
                raise ValueError('重新授权的平台与原账号不一致，登录状态未保存。')
            if row['status'] in ('queued', 'running'):
                raise ValueError('账号正在排队或运行，登录状态未保存。')
            previous_credentials = self.credentials(row)
            previous_user = previous_credentials.get('api_user')
            if previous_user is not None and str(previous_user) != str(api_user):
                raise ValueError('本次授权身份与原账号不同，请单独添加账号，登录状态未保存。')
            updates = {'auth_mode': 'session',
                       'encrypted': self.encrypt_credentials({'session': session, 'api_user': str(api_user),
                                                              **({'proxy': proxy} if proxy is not None else
                                                                 ({'proxy': previous_credentials['proxy']} if 'proxy' in previous_credentials else {})),
                                                              **({'site_cookies': site_cookies} if site_cookies else {}),
                                                              **({'refresh_token': refresh_token} if refresh_token else {}),
                                                              **({'oauth_user_agent': oauth_user_agent} if oauth_user_agent else {}),
                                                              **({'auth_scheme': auth_scheme} if auth_scheme else {}),
                                                              **({'token_expires_at': token_expires_at} if token_expires_at else {}),
                                                              **({'linuxdo_identity_cookies': linuxdo_identity_cookies} if linuxdo_identity_cookies else
                                                                 ({'linuxdo_identity_cookies': previous_credentials['linuxdo_identity_cookies']}
                                                                  if previous_credentials.get('linuxdo_identity_cookies') else {})),
                                                              'oauth_cookies': oauth_cookies or []}),
                       'login_via': login_via, 'status': 'idle', 'last_message': '登录状态已更新'}
            if name:
                updates['name'] = name[:40]
            if interval_hours is not None:
                updates.update(interval_hours=interval_hours,
                               next_run=iso(utcnow() + timedelta(hours=interval_hours)))
            if balance is not None:
                total = round(balance + used_quota, 2) if used_quota is not None else None
                updates.update(balance=balance, used_quota=used_quota, has_snapshot=1, total_quota=total)
                # 登录本身可能发放签到奖励；只按授权前后两次额度记录补计，不假定固定金额。
                if total is not None and row['has_snapshot'] and row['total_quota'] is not None and total > row['total_quota']:
                    increase = round(total - row['total_quota'], 2)
                    meta = PROVIDERS.get(provider)
                    currency = meta.currency if meta else 'USD'
                    unit = {'USD': '$', 'CNY': '¥'}.get(currency, '')
                    suffix = ' 积分' if currency == 'credits' else ''
                    amount = lambda v: f'{unit}{v:.2f}{suffix}'
                    confirmed = checked_in is True
                    message = (f'重新授权时站点确认今日已签到，总额度由 {amount(row["total_quota"])} 增至 {amount(total)}，补计 {amount(increase)}。'
                               if confirmed else
                               f'重新授权前后总额度由 {amount(row["total_quota"])} 增至 {amount(total)}，按两次额度记录补计 {amount(increase)}。')
                    now = iso()
                    self.db.execute('INSERT INTO runs (account_id,account_name,provider,status,trigger_type,started_at,finished_at,'
                                    'before_balance,after_balance,reward,message,duration_ms,currency) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                    (account_id, updates.get('name', row['name']), provider, 'success' if confirmed else 'synced',
                                     'reauth', now, now, row['balance'], balance, increase, message, 0, currency))
                    updates['last_message'] = f'登录状态已更新，检测到额度增加 {amount(increase)}，已计入额度记录。'
            self.patch(account_id, **updates)
            return True

    def update_account(self, account_id, data):
        with self.lock:
            row = self.account(account_id)
            if not row:
                return False
            if data['provider'] != row['provider']:
                raise ValueError('已有账号不能更改平台，请单独添加账号')
            if row['status'] in ('queued', 'running'):
                raise ValueError('任务运行中，暂不能编辑')
            old = self.credentials(row)
            proxy = data.get('proxy', old.get('proxy'))
            for key in ('email', 'password', 'session', 'api_user'):
                if data.get(key):
                    old[key] = data[key]
            if data.get('auth_mode') == 'session' and data.get('replace_credentials', True):
                old = {'session': old['session'], 'api_user': old['api_user']}
            elif data.get('auth_mode') == 'password':
                old = {k: old[k] for k in ('email', 'password') if old.get(k)}
            if proxy is not None:
                old['proxy'] = proxy
            login_via = data.get('login_via', row['login_via'])
            if data.get('auth_mode') == 'password':
                login_via = None
            self.db.execute('UPDATE accounts SET name=?,auth_mode=?,encrypted=?,enabled=?,interval_hours=?,next_run=?,login_via=? WHERE id=?',
                (data['name'], data['auth_mode'], self.encrypt_credentials(old), int(data['enabled']),
                 data['interval_hours'], iso(utcnow() + timedelta(hours=data['interval_hours'])), login_via, account_id))
            self.db.commit()
            return True

    def delete_account(self, account_id):
        with self.lock:
            cur = self.db.execute('DELETE FROM accounts WHERE id=? AND status NOT IN ("running","queued")', (account_id,))
            self.db.commit()
            return cur.rowcount > 0

    def patch(self, account_id, **fields):
        with self.lock:
            self.db.execute(f'UPDATE accounts SET {",".join(k+"=?" for k in fields)} WHERE id=?', (*fields.values(), account_id))
            self.db.commit()

    def begin_run(self, row, trigger):
        with self.lock:
            self.patch(row['id'], status='running', last_message='正在验证账号并执行签到…')
            provider = PROVIDERS.get(row['provider'])
            cur = self.db.execute('INSERT INTO runs (account_id,account_name,provider,status,trigger_type,started_at,currency) VALUES(?,?,?,?,?,?,?)',
                (row['id'], row['name'], row['provider'], 'running', trigger, iso(), provider.currency if provider else 'USD'))
            self.db.commit()
            return cur.lastrowid

    def finish_run(self, run_id, account_id, result, trigger, cooldown_hours=None):
        with self.lock:
            self.db.execute('UPDATE runs SET status=?,finished_at=?,before_balance=?,after_balance=?,reward=?,message=?,duration_ms=? WHERE id=?',
                (result['status'], iso(), result.get('before_balance'), result.get('after_balance'), result.get('reward'), result['message'], result.get('duration_ms', 0), run_id))
            hours = self.account(account_id)['interval_hours'] if self.account(account_id) else 6
            if cooldown_hours:
                hours = max(hours, cooldown_hours)
            updates = {'status': result['status'], 'last_run': iso(), 'last_message': result['message'],
                       'next_run': iso(utcnow() + timedelta(hours=hours)),
                       'waf_cooldown_until': iso(utcnow() + timedelta(hours=cooldown_hours)) if cooldown_hours else None}
            if result.get('after_balance') is not None:
                updates.update(balance=result['after_balance'], used_quota=result.get('used_quota'),
                               total_quota=result.get('total_quota'), has_snapshot=1)
            self.patch(account_id, **updates)
            self.db.commit()

    def runs(self, limit=100):
        rows = [dict(r) | {'trigger': r['trigger_type']} for r in self.db.execute('SELECT * FROM runs ORDER BY id DESC LIMIT ?', (limit,)).fetchall()]
        for row in rows:
            if row['status'] == 'vip_required':
                row['status'] = 'not_run'  # Historical outcome; keep the stored record and original reason.
        return rows

    def dashboard(self):
        accounts = [self.public_account(r) for r in self.accounts()]
        account_ids = {a['id'] for a in accounts}
        runs = self.runs()
        known = [a['balance'] for a in accounts if a['balance'] is not None and a['currency'] == 'USD']
        today = utcnow().astimezone().date()
        dated_runs = [(r, local_date(r['started_at'])) for r in runs]
        today_runs = [r for r, day in dated_runs if day == today]
        trend = []
        for i in range(6, -1, -1):
            day = today - timedelta(days=i)
            rs = [r for r, run_day in dated_runs if run_day == day]
            trend.append({'date': day.isoformat()[5:], 'reward': round(sum(r['reward'] or 0 for r in rs if r['currency'] == 'USD'), 2), 'runs': len(rs)})
        currencies = sorted({'USD'} | {amount_group(a) for a in accounts} | {amount_group(r) for r in runs})
        amounts = {}
        trends = {}
        for currency in currencies:
            balances = [a['balance'] for a in accounts if a['balance'] is not None and amount_group(a) == currency]
            amounts[currency] = {'balance': round(sum(balances), 2) if balances else None,
                                 'today_reward': round(sum(r['reward'] or 0 for r in today_runs if amount_group(r) == currency), 2)}
            trends[currency] = []
            for i in range(6, -1, -1):
                day = today - timedelta(days=i)
                rs = [r for r, run_day in dated_runs if run_day == day and amount_group(r) == currency]
                trends[currency].append({'date': day.isoformat()[5:], 'reward': round(sum(r['reward'] or 0 for r in rs), 2), 'runs': len(rs)})
        return {'accounts': accounts, 'runs': runs, 'settings': self.settings(),
                'amounts': amounts, 'trends': trends,
                'stats': {'balance': round(sum(known), 2) if known else None,
                          'today_reward': amounts['USD']['today_reward'],
                          'today_completed': len({r['account_id'] for r in today_runs
                                                  if r['account_id'] in account_ids and
                                                  r['status'] in ('success', 'already_checked', 'synced')}),
                          'total_accounts': len(accounts)}, 'trend': trend}
