"""GLaDOS 官方页面签到（Playwright 版）。

移植并改造自上游 lankerr/2026-glados-checkin 的 browser_checkin.py。

为什么必须走浏览器：
    纯 HTTP POST /api/user/checkin 恒定返回 {"code":5,"reason":"turnstile"}，
    同 Cookie、同出口 IP 下浏览器能过、requests 不能过。站点用 Cloudflare
    Turnstile 把签到入口和官方页面绑定了。

和上游的差异：
    上游只做「打开页面等真人点」的保守观察模式；本模块增加**自动点击模式**：
    打开官方签到页 → 在 Daily Punch 卡片里找签到按钮 → 用 Playwright 的真实
    鼠标事件点击 → 等待页面自行完成 Turnstile 并发出 /api/user/checkin。
    仍然**不破解、不伪造** Turnstile token：点击由浏览器真实发出，验证由
    Cloudflare 自己判定。自动点击失败时可选保留窗口等待人工介入。

失败原因（reason）语义：
    browser-cookie-ambiguous       Cookie 格式有歧义（重名/旧版 koa:sess）
    browser-identity-unverified    状态接口读不到账号，或 email 与预期不符
    browser-checkin-unavailable    拿不到浏览器（未安装 Chrome/Playwright）
    browser-manual-incomplete      页面没出现可点的签到入口
    browser-turnstile-rejected     页面发出了请求但被 Turnstile 拒
    browser-timeout                等待签到结果超时
    browser-busy                   同一账号已有任务在跑（文件锁）
"""
import hashlib
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

BROWSER_CHANNELS = ('chrome', 'msedge', None)
CHECKIN_PAGE_PATH = '/console/checkin'
CHECKIN_API_PATH = '/api/user/checkin'
DOMAINS = (
    'https://glados.cloud',
    'https://glados.rocks',
    'https://glados.network',
    'https://glados.space',
    'https://glados.one',
)
SESSION_COOKIE_NAMES = ('gld:sess', 'gld:sess.sig', 'koa:sess', 'koa:sess.sig')

# 签到入口的候选文案（站点文案改过几次，按优先级尝试）
BUTTON_TEXTS = ('Check in', 'Check-in', 'Checkin', 'Punch', 'Verify', '验证', '签到')


def _log(msg):
    print(msg, flush=True)


def _failure(reason):
    return {'request_failed': True, 'reason': reason}


def profile_dir():
    """只放非机密的锁与标记文件；不缓存任何 Cookie / 浏览器配置。"""
    root = os.environ.get('GLADOS_SAFETY_DIR')
    if root:
        return root
    return os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
                        'glados-checkin-safety')


def parse_cookie_header(cookie_header, base_url):
    cookies = []
    for item in cookie_header.split(';'):
        name, sep, value = item.strip().partition('=')
        if sep and name:
            cookie = {'name': name, 'value': value, 'url': base_url.rstrip('/') + '/'}
            if name in SESSION_COOKIE_NAMES:
                cookie.update(secure=True, httpOnly=True, sameSite='Lax')
            cookies.append(cookie)
    return cookies


def _valid_cookie(header):
    if not isinstance(header, str) or any(c in header for c in '\r\n'):
        return False
    pairs = parse_cookie_header(header, DOMAINS[0])
    names = [c['name'] for c in pairs]
    if len(names) != len(set(names)):
        return False
    if any(n.startswith('koa:') for n in names):
        return False
    return all(any(c['name'] == n and c['value'] for c in pairs)
               for n in ('gld:sess', 'gld:sess.sig'))


class UnresolvedSubmission(Exception):
    """上一次提交结果不明，需要人工核对后才能继续。"""


@contextmanager
def _exclusive_guard(expected_email):
    """同一账号串行化：用原子锁文件防止并发签到产生双提交。"""
    root = Path(profile_dir())
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = root / 'browser.lock'
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        # 锁已存在：可能上一次进程崩溃，交给外层按 browser-busy 处理
        raise
    try:
        # 身份键：邮箱为空时用固定占位，保证解锁/加锁行为一致
        identity = (expected_email or 'default').strip().casefold().encode('utf-8')
        marker = root / ('pending-' + hashlib.sha256(identity).hexdigest())
        try:
            marker.lstat()
        except FileNotFoundError:
            yield marker
        else:
            raise UnresolvedSubmission
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def _is_checkin(url, method, base):
    ep = urlsplit(url)
    return (method == 'POST'
            and ep.scheme == 'https'
            and ep.netloc == urlsplit(base).netloc
            and ep.path == CHECKIN_API_PATH)


# 站点签到响应的正常文案（新版会带 ServerChan 风格的 message）
NORMAL_CHECKIN_MESSAGES = (
    'checkin!',
    'checkin got',
    'points added',
    'already checked',
    'already checked in',
    "today's observation logged",
    'observation logged',
)


def is_turnstile_checkin_result(result):
    """判断响应是否被 Cloudflare Turnstile 挡住。"""
    if not isinstance(result, dict):
        return False
    reason = str(result.get('reason') or '').strip().lower()
    if reason == 'turnstile':
        return True
    msg = str(result.get('message') or '').lower()
    if 'cloudflare' in msg and ('verification failed' in msg or 'turnstile' in msg):
        return True
    # 站点新版：{"code":5,"reason":"turnstile"} 或 message 里带 retry
    return result.get('code') == 5 and 'turnstile' in f'{reason}{msg}'


def is_non_retryable_checkin_result(result):
    """这类结果再重试也没意义（账号异常/接口拒绝），用于决定是否保留待核对标记。"""
    if not isinstance(result, dict):
        return False
    msg = str(result.get('message') or '').lower()
    return any(k in msg for k in (
        'forbidden', 'unauthorized', 'banned', 'not allowed',
        '没有权限', '无权', '封禁', 'too many',
    ))


def _result_from_json(result):
    """把签到接口响应翻译成 (message, ok)。"""
    if is_turnstile_checkin_result(result):
        return 'Cloudflare 校验未通过（Turnstile 拒绝了签到请求）', False
    if is_non_retryable_checkin_result(result):
        return str(result.get('message') or result.get('reason') or '签到被拒绝'), False

    code = result.get('code')
    message = str(result.get('message', '')).strip()
    low = message.lower()
    # 站点成功文案实测为 "Today's observation logged. Return tomorrow for more points."
    if str(code) in ('0', '1') and any(k in low for k in NORMAL_CHECKIN_MESSAGES):
        return message or 'Checkin!', True
    if 'already' in low or 'logged' in low or '已签到' in message:
        return message, True
    return message or '签到结果未知', False


def _find_checkin_button(page):
    """在 Daily Punch 卡片里定位签到入口。返回可点击的 Locator 或 None。"""
    # 1) 优先：按钮文案精确匹配
    for text in BUTTON_TEXTS:
        try:
            loc = page.get_by_role('button', name=re.compile(text, re.I))
            n = loc.count()
            for i in range(n):
                el = loc.nth(i)
                if el.is_visible():
                    return el
        except Exception:
            pass

    # 2) 退路：在标题含 Daily Punch / 签到的卡片内找可点元素
    card_selectors = [
        "div:has-text('Daily Punch')",
        "div:has-text('Punch')",
        "div:has-text('Check-in')",
    ]
    for cs in card_selectors:
        try:
            cards = page.query_selector_all(cs)
            for card in cards:
                for el in card.query_selector_all('button, [role=button], a'):
                    try:
                        if el.is_visible() and not el.is_disabled():
                            box = el.bounding_box()
                            if box and box['width'] > 40 and box['height'] > 20:
                                return el
                    except Exception:
                        continue
        except Exception:
            continue
    return None

def _turnstile_token(page):
    try:
        return page.evaluate(
            "() => (window.turnstile && window.turnstile.getResponse) "
            "? window.turnstile.getResponse() : null")
    except Exception:
        return None


def _attempt(context, page, cookie, expected_email, marker,
             wait_seconds, auto_click, base):
    """在已打开的官方页面上完成一次签到。返回 (message, ok)。"""
    armed = {'submitted': False}
    captured = []

    def on_response(resp):
        try:
            if _is_checkin(resp.url, resp.request.method, base):
                armed['submitted'] = True
                captured.append(resp)
        except Exception:
            pass

    page.on('response', on_response)

    # 身份校验：先用 API 确认 Cookie 属于预期账号，避免串号签到
    try:
        st = context.request.get(base + '/api/user/status', timeout=15000)
    except Exception as e:
        return f'状态接口请求失败：{type(e).__name__}', False
    if st.status != 200:
        return f'状态接口 HTTP {st.status}（Cookie 可能已失效）', False
    try:
        data = st.json().get('data') or {}
    except Exception:
        return '状态接口返回非 JSON', False
    email = str(data.get('email') or '')
    if expected_email and email.lower() != expected_email.lower():
        return f'账号不匹配：Cookie 属于 {email}，期望 {expected_email}', False

    page.goto(base + CHECKIN_PAGE_PATH, wait_until='domcontentloaded', timeout=45000)
    if urlsplit(page.url).path != CHECKIN_PAGE_PATH:
        return f'签到页跳转异常：{page.url}', False

    # 等 SPA 渲染出 Daily Punch 卡片
    try:
        page.wait_for_function(
            "() => document.body && document.body.innerText.includes('Punch')",
            timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(2500)

    btn = _find_checkin_button(page)
    if btn is None:
        return ('页面未出现可点击的签到入口'
                '（可能需人工登录或页面再次改版）'), False

    if not auto_click:
        _log(f'  已打开签到页，等待人工点击（{wait_seconds}s）…')

    clicked = False
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if captured:
            break
        if auto_click and not clicked:
            try:
                marker.touch(exist_ok=True)
                btn.click(timeout=8000)
                clicked = True
                _log('  已点击签到入口，等待 Turnstile 与提交结果…')
            except Exception as e:
                _log(f'  点击失败：{type(e).__name__}: {str(e)[:80]}')
                # 重新定位一次（点击后 DOM 可能重排）
                try:
                    btn = _find_checkin_button(page)
                except Exception:
                    btn = None
                if btn is None:
                    return '签到入口点击后消失，可能需人工完成验证', False
        page.wait_for_timeout(1500)

    if not captured:
        tok = _turnstile_token(page)
        if tok:
            return 'Turnstile 已通过但页面未发出签到请求（可能已签到或入口无响应）', False
        return '等待签到结果超时（Turnstile 未在限定时间内通过）', False

    result = None
    for resp in captured:
        try:
            result = resp.json()
            break
        except Exception:
            continue
    if not isinstance(result, dict):
        return '签到接口返回非 JSON', False

    return _result_from_json(result)


def browser_checkin(cookie_header, expected_email,
                    wait_seconds=120, auto_click=True):
    """走官方页面签到。返回 (message, ok)。不抛异常。

    wait_seconds 是「从点击到拿到签到响应」的总预算；CI 里建议 60~120，
    本机调试或需要人工过验证时可调大。
    """
    if not _valid_cookie(cookie_header):
        return ('Cookie 格式无法识别（需要 gld:sess 与 gld:sess.sig，'
                '且不能混入旧版 koa:sess）'), False
    # 没配 GLADOS_EXPECTED_EMAIL 时退化为「不校验身份」，但不能因此阻断签到。
    # 锁的身份键用固定占位，避免多账号共享同一个锁。
    expected_email = (expected_email or '').strip()
    if '@' not in expected_email:
        _log('  未配置 GLADOS_EXPECTED_EMAIL：跳过账号身份校验')
        expected_email = ''

    try:
        with _exclusive_guard(expected_email) as marker:
            try:
                from playwright.sync_api import sync_playwright
            except Exception:
                return '未安装 playwright（pip install playwright）', False

            with tempfile.TemporaryDirectory(prefix='glados-isolated-') as profile, \
                    sync_playwright() as pw:
                last_err = None
                for channel in BROWSER_CHANNELS:
                    try:
                        ctx = pw.chromium.launch_persistent_context(
                            user_data_dir=profile,
                            channel=channel,
                            headless=False,
                            service_workers='block',
                            viewport={'width': 1600, 'height': 1000},
                        )
                    except Exception as e:
                        last_err = e
                        continue
                    try:
                        base = DOMAINS[0]
                        ctx.add_cookies(parse_cookie_header(cookie_header, base))
                        page = ctx.new_page()
                        return _attempt(ctx, page, cookie_header, expected_email,
                                        marker, wait_seconds, auto_click, base)
                    except Exception as e:
                        last_err = e
                        _log(f'  浏览器通道异常：{type(e).__name__}: {str(e)[:100]}')
                    finally:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                return (f'无法启动浏览器：{type(last_err).__name__}: {str(last_err)[:80]}'
                        if last_err else '无法启动浏览器'), False
    except UnresolvedSubmission:
        return '上次提交结果未确认，请先到官网核对今日流水', False
    except FileExistsError:
        return '已有另一个签到任务在运行', False
    except Exception as e:
        return f'{type(e).__name__}: {str(e)[:120]}', False