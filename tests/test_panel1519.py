"""v1.5.19：保存远程访问后通道失败时显示真实原因（Cloudflare 429 限流），限流时不频繁重试。
python tests/test_panel1519.py
"""
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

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


check("版本 1.5.19", __version__ == "1.5.19", __version__)
src = (ROOT / "fleet" / "remote.py").read_text(encoding="utf-8")
check("Windows 启动通道仍不弹黑框", "**_no_window()" in src)

if os.name != "nt":
    td = Path(tempfile.mkdtemp(prefix="fleet-1519-"))
    fake = td / "cloudflared"
    fake.write_text("#!/bin/sh\necho 'INF Requesting new quick Tunnel on trycloudflare.com...'\necho 'quick tunnel provisioning failed with status 429'\nexit 1\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    (td / "settings.json").write_text("{}", encoding="utf-8")
    (td / "accounts.json").write_text('{"accounts":[]}', encoding="utf-8")
    store = Store(td)
    g = R.RemoteGate(store)
    g.set_password("abc123")
    store.settings["remote_enabled"] = True
    g.port = 18999
    g._binary = lambda: str(fake)
    g.open()
    time.sleep(2)
    check("429 时提示写明远程通道没有打开和限流原因", "远程通道没有打开" in g.error and "429" in g.error, g.error)
    check("429 时不在线、没有链接", not g.online and not g.url)
    check("429 时安排了重连", g._retry_pending)
    check("429 时下一次重连至少等 5 分钟", "约 300 秒" in g.error, g.error)
    g.stop()

    ok = td / "cloudflared_ok"
    ok.write_text("#!/bin/sh\necho 'INF |  https://demo-link-test.trycloudflare.com   |'\nsleep 30\n", encoding="utf-8")
    ok.chmod(ok.stat().st_mode | stat.S_IEXEC)
    g2 = R.RemoteGate(store)
    g2.port = 18999
    g2._binary = lambda: str(ok)
    g2.open()
    for _ in range(30):
        if g2.online:
            break
        time.sleep(0.2)
    check("通道正常时仍然解析出临时链接", g2.online and g2.url == "https://demo-link-test.trycloudflare.com", (g2.online, g2.url, g2.error))
    g2.stop()

check("识别 429", R._is_rate_limited("quick tunnel provisioning failed with status 429"))
check("普通失败不当成 429", not R._is_rate_limited("dial tcp: i/o timeout"))

print()
if fails:
    print("FAILED:", fails)
    sys.exit(1)
print("ALL PASS")
