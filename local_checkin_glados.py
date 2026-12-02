"""本机 GLaDOS 签到（家庭 IP 过 Turnstile）。

为什么不放在 CI：
    GitHub 数据中心 IP 会被 Cloudflare 重点盯防，Turnstile 长时间不给出
    token（2026-12-02 实测 27 轮 / 120s 全灭）。家庭宽带 IP 上通常几秒即可。

用法：
    python local_checkin_glados.py           # 正常签到
    python local_checkin_glados.py --probe   # 只测能否拿到 Turnstile token，不提交

认证来源（按优先级）：
    1. %USERPROFILE%\.glados\cookie.txt   本机私有文件（不入 git）
    2. 环境变量 GLADOS_COOKIE              便于手动测试

可选环境变量：
    GLADOS_EXPECTED_EMAIL      账号邮箱，用于身份校验
    GLADOS_WAIT_SECONDS        等待预算，默认 120
    GLADOS_AUTO_CLICK          1/0，默认 1
    GLADOS_PROXY               出口代理（一般本机不需要）
"""
import os
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path(os.environ.get('USERPROFILE') or Path.home())
STATE_DIR = HOME / '.glados'
COOKIE_FILE = STATE_DIR / 'cookie.txt'
LOG_DIR = STATE_DIR / 'logs'
RESULT_FILE = STATE_DIR / 'last_result.txt'


def read_cookie():
    if COOKIE_FILE.exists():
        raw = COOKIE_FILE.read_text(encoding='utf-8').strip()
        if raw:
            return raw, str(COOKIE_FILE)
    env = os.environ.get('GLADOS_COOKIE', '').strip()
    if env:
        return env, '环境变量 GLADOS_COOKIE'
    return '', '未找到'


def log_line(text):
    stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{stamp}] {text}'
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / f'{datetime.now():%Y-%m}.log', 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def write_result(ok, msg):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        RESULT_FILE.write_text(
            f'{datetime.now():%Y-%m-%d %H:%M:%S}\tok={ok}\t{msg}\n', encoding='utf-8')
    except Exception:
        pass


def notify(ok, msg):
    """失败时弹一个 Windows 气泡提示（成功不打扰）。"""
    if ok:
        return
    try:
        import subprocess
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
            " ContentType = WindowsRuntime] > $null;"
            "$t='[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02)';"
            "$x=[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
            "ContentType = WindowsRuntime]::new();"
            "$x.LoadXml(\"<toast><visual><binding template='ToastText02'><text>"
            "GLaDOS 签到失败</text><text>" + msg.replace('"', "'")[:120] +
            "</text></binding></visual></toast>\");"
            "$toast=[Windows.UI.Notifications.ToastNotification]::new($x);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
            "'GLaDOS Checkin').Show($toast)"
        )
        subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                       capture_output=True, timeout=20)
    except Exception:
        pass


def main():
    probe = '--probe' in sys.argv
    cookie, source = read_cookie()
    if not cookie:
        log_line(f'✗ 没有 Cookie：请把浏览器里 glados.cloud 的 Cookie 写入 {COOKIE_FILE}')
        write_result(False, '缺少 Cookie')
        return 2

    log_line(f'Cookie 来源：{source}（{len(cookie)} 字符）')

    expected = os.environ.get('GLADOS_EXPECTED_EMAIL', '').strip()
    if not expected:
        # 没配就跳过身份校验（browser_checkin 内部会自行处理）
        log_line('未配置 GLADOS_EXPECTED_EMAIL，跳过账号身份校验')

    import browser_checkin

    if probe:
        log_line('探测模式：只测 Turnstile 能否放行，不提交签到')
        ok = browser_checkin.probe_turnstile(
            cookie, wait_seconds=int(os.environ.get('GLADOS_WAIT_SECONDS', '60')))
        log_line(f'Tunrstile 探测结果：{"可用" if ok else "不可用"}')
        write_result(ok, 'probe: ' + ('turnstile-ok' if ok else 'turnstile-blocked'))
        return 0 if ok else 1

    t0 = time.time()
    msg, ok = browser_checkin.browser_checkin(
        cookie,
        expected_email=expected,
        wait_seconds=int(os.environ.get('GLADOS_WAIT_SECONDS', '120')),
        auto_click=os.environ.get('GLADOS_AUTO_CLICK', '1') != '0',
    )
    took = time.time() - t0
    log_line(f'{">>> 成功" if ok else ">>> 失败"}：{msg}（耗时 {took:.0f}s）')
    write_result(ok, msg)
    notify(ok, msg)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())