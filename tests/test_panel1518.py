"""v1.5.18：手机远程通道闪退 / 保存设置后手机被踢回密码页。
python tests/test_panel1518.py
"""
import os
import stat
import sys
import tempfile
import time
import subprocess
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fleet import __version__  # noqa: E402
from fleet.config import Store  # noqa: E402
from fleet import remote as R  # noqa: E402

fails = []


def check(name, cond, info=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  -> {info}" if info else ""))
    if not cond:
        fails.append(name)


check("版本 1.5.18", __version__ == "1.5.18", __version__)

# ---- 单元：通道进程意外退出后自动重连；Windows 下不弹黑框 ----
check("Windows 启动通道不弹黑框", (R._no_window().get("creationflags") == 0x08000000) if os.name == "nt" else R._no_window() == {}, R._no_window())
src = (ROOT / "fleet" / "remote.py").read_text(encoding="utf-8")
check("cloudflared 用无窗口参数启动", "**_no_window()" in src)

td = Path(tempfile.mkdtemp(prefix="fleet-1518-"))
fake = td / "cloudflared"
fake.write_text("#!/bin/sh\necho 'INF starting'\nsleep 1\necho 'ERR boom' >&2\nexit 7\n", encoding="utf-8")
fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
(td / "settings.json").write_text("{}", encoding="utf-8")
(td / "accounts.json").write_text('{"accounts":[]}', encoding="utf-8")
store = Store(td)
store.settings["remote_enabled"] = True
g = R.RemoteGate(store)
g.set_password("abc123")
store.settings["remote_enabled"] = True
g.port = 18999
g._binary = lambda: str(fake)
R.RETRY_MIN = 0.5
R.RETRY_MAX = 1.0
sid = g.new_session()
starts = []
orig_popen = subprocess.Popen


def counting_popen(*a, **k):
    starts.append(time.time())
    return orig_popen(*a, **k)


R.subprocess.Popen = counting_popen
g.open()
time.sleep(6)
check("通道进程反复退出时会自动重新拉起", len(starts) >= 3, len(starts))
check("通道退出不会清掉手机登录", g.valid_session(sid))
g.stop()
n = len(starts)
time.sleep(2.5)
check("关掉远程后不再自动重连", len(starts) == n, (n, len(starts)))
check("关掉远程后手机登录失效", not g.valid_session(sid))
R.subprocess.Popen = orig_popen

# ---- 接口：保存与远程无关的设置，不停通道、不踢手机 ----
port = 18930
data = Path(tempfile.mkdtemp(prefix="fleet-1518-api-"))
env = dict(os.environ, FLEET_REMOTE_NO_TUNNEL="1", FLEET_TERMINALS_ROOT=str(data / "terms"))
proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--mock", "--no-browser", "--port", str(port), "--data-dir", str(data)],
                        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    base = f"http://127.0.0.1:{port}"
    tok = ""
    for _ in range(60):
        try:
            html = httpx.get(base + "/", timeout=2).text
            import re
            m = re.search(r'FLEET_TOKEN\s*=\s*"([^"]+)"', html)
            if m:
                tok = m.group(1)
                break
        except Exception:
            pass
        time.sleep(0.5)
    check("面板启动", bool(tok))
    h = {"X-Fleet-Token": tok}
    r = httpx.post(base + "/api/settings", json={"remote_enabled": True, "remote_password": "remote123"}, headers=h, timeout=10)
    check("打开远程访问", r.status_code == 200, r.text[:200])
    st = httpx.get(base + "/api/state", headers=h, timeout=5).json()
    rp = st["remote"]["port"]
    rbase = f"http://127.0.0.1:{rp}"
    c = httpx.Client(base_url=rbase, timeout=10)
    lr = c.post("/api/remote/login", json={"password": "remote123"})
    check("手机登录远程", lr.status_code == 200, lr.text[:200])
    sid = lr.cookies.get("fleet_remote")
    c.cookies.clear()
    c.headers["Cookie"] = f"fleet_remote={sid}"   # 测试走 http，Secure cookie 手动带回
    check("手机登录后能看状态", c.get("/api/state", headers=h).status_code == 200)

    r = httpx.post(base + "/api/settings", json={"max_lots": 2.0, "remote_enabled": True, "remote_password": "",
                                                 "remote_tunnel_token": "", "remote_fixed_url": "",
                                                 "remote_listen_port": st["settings"].get("remote_listen_port", 18765)}, headers=h, timeout=10)
    check("保存无关设置成功", r.status_code == 200, r.text[:200])
    s2 = c.get("/api/state", headers=h)
    check("保存无关设置后手机仍保持登录", s2.status_code == 200, s2.status_code)
    check("保存无关设置后远程仍开着", s2.status_code == 200 and s2.json()["remote"]["enabled"] is True)

    # 手机端自己保存设置也不能把自己踢出去
    r = c.post("/api/settings", json={"deviation": 25}, headers=h)
    check("手机端保存设置成功", r.status_code == 200, r.text[:200])
    check("手机端保存设置后仍保持登录", c.get("/api/state", headers=h).status_code == 200)

    # 改远程密码：旧登录应失效
    r = httpx.post(base + "/api/settings", json={"remote_password": "newpass456"}, headers=h, timeout=10)
    check("修改远程密码", r.status_code == 200, r.text[:200])
    check("改远程密码后旧手机登录失效", c.get("/api/state", headers=h).status_code == 401)

    lr = c.post("/api/remote/login", json={"password": "newpass456"})
    check("用新密码重新登录", lr.status_code == 200)
    c.headers["Cookie"] = f"fleet_remote={lr.cookies.get('fleet_remote')}"
    r = httpx.post(base + "/api/settings", json={"remote_enabled": False}, headers=h, timeout=10)
    check("关闭远程访问", r.status_code == 200)
    check("关闭远程后手机被拒绝", c.get("/api/state", headers=h).status_code in (401, 403), c.get("/api/state", headers=h).status_code)
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()

print()
if fails:
    print("FAILED:", fails)
    sys.exit(1)
print("ALL PASS")
