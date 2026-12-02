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
# 实测（2026-12-01）：Turnstile 通过后按钮文案由 "Verification required"
# 变为 "Checkin"。顺序很重要——先拿 token，按钮才会启用。
BUTTON_TEXTS = ('Checkin', 'Check in', 'Check-in', 'Punch', 'Verify', '签到')

def _already_checked_in(context, base):
    """查积分流水判断今天（北京时区）是否已签到。

    为什么必须先查：当天已签到后，官网 Daily Punch 不再发起 Turnstile 挑战，
    页面也就不再有 token —— 这时若还去等 token，只会白白超时并把
    「已签到」误报成「挑战未通过」（2026-12-02 踩过这个坑）。
    返回 (是否已签到, 今日获得积分或 None)。
    """
    try:
        from datetime import datetime, timedelta, timezone
        today = datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d')
        r = context.request.get(base + '/api/user/points', timeout=20000)
        if r.status != 200:
            return False, None
        for row in (r.json().get('history') or []):
            if (row.get('business') == 'system:checkin'
                    and str(row.get('detail') or '') == today):
                try:
                    return True, float(row.get('change') or 0)
                except Exception:
                    return True, None
    except Exception:
        pass
    return False, None

# 反自动化检测：Cloudflare 会读 navigator.webdriver 等指纹。
# 不加这些，挑战平台直接回 401，Turnstile 永远不给 token。
STEALTH_SCRIPT = """
Object.defineProperty(navigator,'webdriver',{get:()=>undefined});
Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh','en']});
Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});
window.chrome = window.chrome || {runtime:{}};
"""

TOKEN_JS = """() => {
    let t = null;
    try { t = window.turnstile && window.turnstile.getResponse ? window.turnstile.getResponse() : null; } catch(e) {}
    if (!t) {
        const inp = document.querySelector('input[name=cf-turnstile-response]');
        if (inp && inp.value) t = inp.value;
    }
    return t;
}"""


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
    # 只要 gld:sess 这一对齐全就够；koa:sess 是站点一并下发的
    # userId/expire 载体（真实浏览器请求里两者同时存在），不能因此拒绝。
    return all(any(c['name'] == n and c['value'] for c in pairs)
               for n in ('gld:sess', 'gld:sess.sig'))


PENDING_TTL_HOURS = int(os.environ.get('GLADOS_PENDING_TTL_HOURS', '24'))


class UnresolvedSubmission(Exception):
    """上一次提交结果不明，需要人工核对后才能继续。"""


def _marker_expired(marker):
    """pending 标记是否已超过保留期。签到每日重置，过期标记不该永久阻塞。"""
    try:
        age = time.time() - marker.stat().st_mtime
    except OSError:
        return True
    return age > PENDING_TTL_HOURS * 3600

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
        if marker.exists() and _marker_expired(marker):
            # 签到每天重置，超过 TTL 的「结果不明」已无意义；
            # 否则一次超时会永久阻塞后续所有运行。
            _log('  清理过期 pending 标记（上一次结果不明已超过保留期）')
            try:
                marker.unlink()
            except OSError:
                pass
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
    # 实测按钮清单里还混有 Exchange / Stake 50 Points / Need 210 more 等，
    # 必须排除，否则会点错到别的卡片。
    EXCLUDE = ('exchange', 'stake', 'need ', 'all systems', 'verification')

    def _ok_btn(el):
        try:
            if not el.is_visible() or el.is_disabled():
                return False
            txt = (el.inner_text() or '').strip().lower()
            if not txt:
                return False
            return not any(k in txt for k in EXCLUDE)
        except Exception:
            return False

    for text in BUTTON_TEXTS:
        try:
            loc = page.get_by_role('button', name=re.compile(text, re.I))
            for i in range(loc.count()):
                el = loc.nth(i)
                if _ok_btn(el):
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
    """读 Turnstile token：优先官方 API，回退到隐藏 input。"""
    try:
        return page.evaluate(TOKEN_JS)
    except Exception:
        return None


def _human_wiggle(page, rounds=5):
    """制造真人鼠标轨迹。Cloudflare 会据此判定是否机器人：
    完全没有鼠标活动时 Turnstile 常常迟迟不放行。"""
    try:
        for k in range(rounds):
            page.mouse.move(200 + k * 120, 300 + k * 40)
            page.wait_for_timeout(160)
            page.mouse.move(400 + k * 90, 500 - k * 30)
            page.wait_for_timeout(200)
    except Exception:
        pass


def _wait_turnstile_token(page, wait_seconds):
    """等 Turnstile 给出 token（拿到 token 签到按钮才会启用）。

    实测节奏（2026-12-01，本机 Chrome）：
      先静置 5s 让 widget 初始化 → 做一轮鼠标轨迹 → 通常 4s 内出 token。
    """
    token = _turnstile_token(page)
    if token:
        return token
    deadline = time.time() + max(20, min(wait_seconds, 120))
    attempt = 0
    while time.time() < deadline:
        _human_wiggle(page)
        token = _turnstile_token(page)
        if token:
            return token
        attempt += 1
        if attempt % 3 == 0:
            _log(f'  Turnstile 仍在验证中（第 {attempt} 轮）…')
        page.wait_for_timeout(2500)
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

    # 身份校验：先用 API 确认 Cookie 属于预期账号，避免串号签到。
    # 放在导航之前，Cookie 失效时能快速失败，不用白等页面加载。
    try:
        st = context.request.get(base + '/api/user/status', timeout=20000)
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

    # 页面加载偶尔会慢（Cloudflare 前置校验 + SPA 首屏），给足预算并重试一次
    loaded = False
    for attempt in range(2):
        try:
            page.goto(base + CHECKIN_PAGE_PATH,
                      wait_until='domcontentloaded', timeout=75000)
            loaded = True
            break
        except Exception as e:
            _log(f'  页面加载失败（第 {attempt + 1} 次）：{type(e).__name__}')
    if not loaded:
        return '签到页加载超时（网络或被 Cloudflare 前置拦截）', False
    if urlsplit(page.url).path != CHECKIN_PAGE_PATH:
        return f'签到页跳转异常：{page.url}', False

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
    # 先查今天是否已签到：已签到时官网不再发起 Turnstile 挑战，页面没有
    # token，硬等只会超时并把「已签到」误报成失败（2026-12-02 踩过）。
    already, today_pts = _already_checked_in(context, base)
    if already:
        pts = f'+{today_pts:.0f}' if today_pts else '已入账'
        return f'今日已签到（积分 {pts}），无需重复提交', True

    # 关键顺序（2026-12-01 实测）：Turnstile 先给 token，按钮才从
    # "Verification required"(disabled) 变成 "Checkin"(enabled)。
    # 所以必须先等 token，再点按钮；反过来点会一直 disabled 超时。
    if auto_click:
        token = _wait_turnstile_token(page, wait_seconds)
        if not token:
            return '等待 Turnstile 放行超时（挑战未通过，可能是 IP 或指纹被标记）', False
        _log('  Turnstile 已放行，准备点击签到入口')
    else:
        _log(f'  已打开签到页，等待人工点击（{wait_seconds}s）…')

    deadline = time.time() + wait_seconds
    clicked = False
    while time.time() < deadline:
        if captured:
            break
        if auto_click and not clicked:
            btn = _find_checkin_button(page)
            if btn is None:
                return ('页面未出现可点击的签到入口'
                        '（可能需人工登录或页面再次改版）'), False
            try:
                marker.touch(exist_ok=True)
                btn.click(timeout=8000)
                clicked = True
                _log('  已点击签到入口，等待提交结果…')
            except Exception as e:
                _log(f'  点击失败：{type(e).__name__}: {str(e)[:80]}')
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
                        # 出口 IP：GitHub 数据中心 IP 会被 Cloudflare 重点盯防，
                        # 配 GLADOS_PROXY 可走受信任出口（与当年 42w 的思路一致）。
                        proxy_url = os.environ.get('GLADOS_PROXY', '').strip()
                        if proxy_url:
                            _log('  使用 GLADOS_PROXY 指定的出口')
                        ctx = pw.chromium.launch_persistent_context(
                            user_data_dir=profile,
                            channel=channel,
                            headless=False,
                            service_workers='block',
                            locale='zh-CN',
                            proxy={'server': proxy_url} if proxy_url else None,
                            # 反自动化检测：去掉 --enable-automation 并关闭
                            # AutomationControlled 特征，否则 Cloudflare 的
                            # 挑战平台直接 401，Turnstile 永不放行。
                            ignore_default_args=['--enable-automation'],
                            # 窗口移到屏幕外：Turnstile 需要真实渲染（不能 headless），
                            # 但挪出可视区域后就不会挡到你操作。
                            args=['--disable-blink-features=AutomationControlled',
                                  '--window-position=-32000,-32000'],
                        )
                        ctx.add_init_script(STEALTH_SCRIPT)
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


def probe_turnstile(cookie_header, wait_seconds=60):
    """只探测 Turnstile 能否放行，不提交签到（用于排查出口 IP 信誉）。

    返回 True 表示拿到 token（说明当前出口在这个页面上是可信的）。
    注意：必须用有头模式——headless 下 Turnstile 不渲染交互框，永远拿不到 token。
    """
    base = DOMAINS[0]
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        _log('  未安装 playwright')
        return False

    try:
        with tempfile.TemporaryDirectory(prefix='glados-probe-') as profile, \
                sync_playwright() as pw:
            for channel in BROWSER_CHANNELS:
                try:
                    # 必须 headless=False：无头下 Turnstile 不渲染交互框，拿不到 token
                    ctx = pw.chromium.launch_persistent_context(
                        user_data_dir=profile,
                        channel=channel,
                        headless=False,
                        service_workers='block',
                        viewport={'width': 1600, 'height': 1000},
                        locale='zh-CN',
                        ignore_default_args=['--enable-automation'],
                        args=['--disable-blink-features=AutomationControlled',
                              '--window-position=-32000,-32000'],
                    )
                except Exception:
                    continue
                try:
                    ctx.add_init_script(STEALTH_SCRIPT)
                    ctx.add_cookies(parse_cookie_header(cookie_header, base))
                    page = ctx.new_page()
                    # 已签到就先返回，别拿「等不到 token」当失败
                    already, _ = _already_checked_in(ctx, base)
                    if already:
                        _log('  probe: 今日已签到，官网不会再发起挑战')
                        return True
                    page.goto(base + CHECKIN_PAGE_PATH,
                              wait_until='domcontentloaded', timeout=75000)
                    token = _wait_turnstile_token(page, wait_seconds)
                    _log(f'  probe: token={"有" if token else "无"}')
                    return bool(token)
                except Exception as e:
                    _log(f'  probe 异常：{type(e).__name__}: {str(e)[:80]}')
                finally:
                    try:
                        ctx.close()
                    except Exception:
                        pass
            return False
    except Exception as e:
        _log(f'  probe 失败：{type(e).__name__}: {str(e)[:80]}')
        return False