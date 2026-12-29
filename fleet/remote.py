"""手机远程访问。

默认关闭。打开后在本机另开一个只认远程密码的端口，再用 Cloudflare 隧道接到外网：
- 未填令牌：临时加密隧道（trycloudflare.com，每次重启地址会变，不用注册）
- 已填「固定链接令牌」：命名隧道（cloudflared tunnel run --token），地址由你在
  Cloudflare 控制台绑定的主机名决定，程序更新/重启后地址不变

本机 127.0.0.1 的原来入口不经过这里，也不用远程密码。
密码只存成 scrypt 摘要；隧道令牌用本机加密保存，接口里只显示「已保存」，不写进日志。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

from . import secrets as sec

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
MAX_FAILS = 5
LOCK_SEC = 10 * 60
CF_VERSION = "2026.10.0"
CF_SHA = {
    "windows": "86aee4017b26625cee8484c113558f48effa4cd47f7aa05fcf425604e5d2b23c",
    "linux": "d33ff2d14475178d2012c2c56beba87389ac5ded27649519f198a7d3134a99db",
}
DEFAULT_NAMED_PORT = 18765


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + salt.hex() + "$" + dk.hex()


def check_password(password: str, stored: str) -> bool:
    try:
        kind, salt, dig = (stored or "").split("$", 2)
        if kind != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk.hex(), dig)
    except Exception:
        return False


def _no_window() -> dict:
    """Windows：后台（pythonw，没有窗口）拉起 cloudflared 这个命令行程序时，不要弹出黑色窗口。
    否则远程通道一启动就闪出一个黑框，通道退出时黑框又消失，看起来像「后台闪退」。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


RETRY_MIN = 3.0
RETRY_MAX = 60.0


RATE_LIMIT_RETRY = 300.0


def _is_rate_limited(buf: str) -> bool:
    low = (buf or "").lower()
    return "status 429" in low or "429 too many" in low or "too many requests" in low


def _failure_reason(buf: str) -> str:
    """把 cloudflared 的失败输出翻译成中文原因。认不出就返回空串，用原来的提示。"""
    low = (buf or "").lower()
    if _is_rate_limited(buf):
        return ("远程通道没有打开：Cloudflare 暂时拒绝分配临时链接（429，申请次数过多被限流）。"
                "请等几分钟再试，程序也会每隔几分钟自动重试；或在「固定手机链接」里填 Cloudflare 隧道令牌，改用固定链接。")
    if "provisioning failed" in low or "failed to request quick tunnel" in low:
        return "远程通道没有打开：Cloudflare 没有分配临时链接。请检查这台电脑能否上网后再保存一次远程访问。"
    if "no such host" in low or "dial tcp" in low or "connection refused" in low or "i/o timeout" in low:
        return "远程通道没有打开：连不上 Cloudflare，请检查这台电脑的网络或代理后再保存一次远程访问。"
    return ""


def _tail_for_log(buf: str, n: int = 3) -> str:
    lines = [x.strip() for x in (buf or "").splitlines() if x.strip()]
    if not lines:
        return ""
    return "（通道输出：" + " | ".join(lines[-n:])[:400] + "）"



class RemoteGate:
    def __init__(self, store):
        self.store = store
        self.port = 0
        self.url = ""          # 临时隧道解析到的 trycloudflare 地址
        self.online = False
        self.error = ""
        self.mode = "off"      # off | quick | named
        self.sessions: set[str] = set()
        self._fails: dict[str, list] = {}
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stop = False
        self._starting = False
        self._want = False          # 用户希望远程通道开着：通道进程意外退出时自动重连
        self._retry_delay = 0.0
        self._retry_pending = False
        self._gen = 0               # 每次 stop 加一，作废之前安排的重连

    def enabled(self) -> bool:
        return bool(self.store.settings.get("remote_enabled")) and bool(self.store.settings.get("remote_pass_hash"))

    def has_password(self) -> bool:
        return bool(self.store.settings.get("remote_pass_hash"))

    def has_token(self) -> bool:
        return bool(self.store.settings.get("remote_tunnel_token_enc"))

    def token_plain(self) -> str:
        enc = self.store.settings.get("remote_tunnel_token_enc") or ""
        if not enc:
            return ""
        try:
            return sec.decrypt(enc)
        except Exception:
            return ""

    def set_password(self, password: str):
        self.store.settings["remote_pass_hash"] = hash_password(password)
        with self._lock:
            self.sessions.clear()

    def set_tunnel_token(self, token: str | None, clear: bool = False):
        """保存或清除命名隧道令牌。token 为空且 clear=False 表示不改动。"""
        if clear:
            self.store.settings["remote_tunnel_token_enc"] = ""
            return
        if token is None:
            return
        token = str(token).strip()
        if not token:
            return
        self.store.settings["remote_tunnel_token_enc"] = sec.encrypt(token)

    def fixed_url(self) -> str:
        return str(self.store.settings.get("remote_fixed_url") or "").strip()

    def listen_port_setting(self) -> int:
        try:
            p = int(self.store.settings.get("remote_listen_port") or DEFAULT_NAMED_PORT)
        except (TypeError, ValueError):
            p = DEFAULT_NAMED_PORT
        return max(1024, min(65535, p))

    def public(self) -> dict:
        named = self.has_token()
        fixed = self.fixed_url()
        if named:
            display = fixed
            online = bool(self.online and self.enabled())
            if online and display:
                url = display
            elif online:
                url = ""
            else:
                url = ""
            hint = ""
            if online and not display:
                hint = (f"已用固定链接连接（本机端口 {self.port}）。"
                        f"请在 Cloudflare 控制台把「公共服务」指到 http://127.0.0.1:{self.port}，"
                        f"或在下方填写「固定访问地址」以便这里直接显示。")
            elif not online and self.error:
                hint = ""
            mode = "named"
        else:
            url = self.url if self.online else ""
            online = bool(self.online and self.url)
            hint = ""
            mode = "quick" if self.enabled() else "off"
        return {
            "enabled": self.enabled(),
            "hasPassword": self.has_password(),
            "online": online,
            "url": url,
            "error": self.error or "",
            "port": self.port,
            "mode": mode,
            "tokenSaved": named,
            "fixedUrl": fixed,
            "listenPort": self.port or self.listen_port_setting(),
            "hint": hint,
        }

    def valid_session(self, sid: str | None) -> bool:
        return bool(sid) and sid in self.sessions and self.enabled()

    def new_session(self) -> str:
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self.sessions.add(sid)
        return sid

    def locked(self, ip: str) -> bool:
        row = self._fails.get(ip)
        if not row:
            return False
        return time.time() < float(row[1] or 0)

    def lock_left(self, ip: str) -> int:
        row = self._fails.get(ip) or [0, 0]
        return max(0, int(float(row[1] or 0) - time.time()))

    def fail(self, ip: str) -> bool:
        """记一次错误。返回现在是否已锁定。"""
        with self._lock:
            now = time.time()
            count, until = self._fails.get(ip, [0, 0.0])
            if now < float(until or 0):
                return True
            if until and now >= float(until):
                count = 0
            count = int(count) + 1
            until = 0.0
            if count >= MAX_FAILS:
                until = now + LOCK_SEC
                count = 0
            self._fails[ip] = [count, until]
            return now < float(until or 0)

    def succeed(self, ip: str):
        self._fails.pop(ip, None)

    def open(self):
        """后台拉起隧道。没设密码或开关是关的，什么都不做。已经连着就不用再开一条。"""
        if not self.enabled() or not self.port:
            return
        if os.environ.get("FLEET_REMOTE_NO_TUNNEL") == "1":
            # 测试：不拉 cloudflared；命名模式仍标成“可连”（本机端口可用）
            if self.has_token():
                self.mode = "named"
                self.online = True
                self.url = ""
                self.error = ""
            return
        self._want = True
        if self._starting or (self._proc and self._proc.poll() is None):
            return
        self._stop = False
        self._starting = True
        threading.Thread(target=self._run, name="remote-tunnel", daemon=True).start()

    def stop(self, clear_sessions: bool = True):
        """停掉远程通道。clear_sessions=False 用于只重启通道（保存设置、通道重连），手机不用重新输密码。"""
        self._stop = True
        self._want = False
        self._gen += 1
        self._retry_pending = False
        self.online = False
        self.url = ""
        self.mode = "off"
        if clear_sessions:
            with self._lock:
                self.sessions.clear()
        proc = self._proc
        self._proc = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _schedule_retry(self, why: str, slow: bool = False):
        """通道没连上或意外退出：只要远程访问仍开着，就隔几秒再拉起（间隔 3→6→…→60 秒）。
        slow=True（Cloudflare 限流 429）时至少等 5 分钟，频繁重试只会让限流更久。"""
        if self._stop or not self._want or not self.enabled():
            return
        if self._retry_pending:
            return
        self._retry_pending = True
        delay = self._retry_delay or RETRY_MIN
        if slow:
            delay = max(delay, RATE_LIMIT_RETRY)
        self._retry_delay = min(max(delay * 2, RETRY_MIN), RETRY_MAX)
        gen = self._gen
        self.error = f"{why} 约 {int(delay)} 秒后自动重连。"
        print(f"[远程] {why} {int(delay)} 秒后自动重连远程通道", flush=True)

        def _later():
            time.sleep(delay)
            if gen != self._gen or self._stop or not self._want or not self.enabled():
                self._retry_pending = False
                return
            self._retry_pending = False
            self.open()
        threading.Thread(target=_later, name="remote-retry", daemon=True).start()

    def _mark_online(self):
        self._retry_delay = 0.0

    def _binary(self) -> str:
        name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
        path = self.store.data_dir / "remote" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        kind = "windows" if sys.platform == "win32" else "linux"
        asset = "cloudflared-windows-amd64.exe" if kind == "windows" else "cloudflared-linux-amd64"
        url = f"https://github.com/cloudflare/cloudflared/releases/download/{CF_VERSION}/{asset}"
        expect = CF_SHA[kind]
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expect:
            return str(path)
        self.error = "正在下载远程通道…"
        tmp = path.with_suffix(path.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "mt5-fleet"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if digest != expect:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("远程通道程序校验失败，没有启用")
        os.replace(tmp, path)
        if sys.platform != "win32":
            os.chmod(path, 0o755)
        return str(path)

    def _run(self):
        try:
            binary = self._binary()
        except Exception as e:
            self.online = False
            self.url = ""
            self.error = "打不开远程访问：" + str(e)
            self._starting = False
            self._schedule_retry(self.error)
            return
        if self._stop or not self.enabled():
            self._starting = False
            return
        token = self.token_plain() if self.has_token() else ""
        named = bool(token)
        if named:
            self.mode = "named"
            # 令牌只进命令行参数，不写日志、不进配置文件正文
            cmd = [binary, "tunnel", "run", "--token", token, "--no-autoupdate"]
        else:
            self.mode = "quick"
            cmd = [binary, "tunnel", "--url", f"http://127.0.0.1:{self.port}",
                   "--no-autoupdate", "--protocol", "http2"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    **_no_window())
        except Exception as e:
            self.error = "远程通道没有启动：" + str(e)
            self._starting = False
            self._schedule_retry(self.error)
            return
        self._proc = proc
        if named:
            # 命名隧道：稍等几秒，进程还活着就视为已连接（主机名在 Cloudflare 控制台）
            for _ in range(8):
                if self._stop or proc.poll() is not None:
                    break
                time.sleep(0.5)
            if proc.poll() is None and not self._stop:
                self.online = True
                self.url = ""
                self.error = ""
                self._starting = False
                self._mark_online()
                if proc.stdout:
                    threading.Thread(target=self._drain_named, args=(proc,), daemon=True).start()
                return
            if not self._stop:
                code = proc.poll()
                self.error = ("固定链接隧道没有连上。请检查令牌是否正确、Cloudflare 控制台里"
                              f"「公共服务」是否指向 http://127.0.0.1:{self.port}，以及这台电脑能否上网。")
                if code is not None:
                    print(f"[远程] 固定链接隧道进程已退出（代码 {code}）", flush=True)
                self._starting = False
                self._drop_proc(proc)
                self._schedule_retry("固定链接隧道没有连上。")
            return
        # 临时隧道：从日志里抓 trycloudflare 地址
        deadline = time.time() + 45
        buf = ""
        while time.time() < deadline and not self._stop and proc.poll() is None:
            line = b""
            try:
                line = proc.stdout.readline() if proc.stdout else b""
            except Exception:
                break
            if not line:
                time.sleep(0.2)
                continue
            buf += line.decode("utf-8", "replace")
            m = URL_RE.search(buf)
            if m:
                self.url = m.group(0)
                self.online = True
                self.error = ""
                self._starting = False
                self._mark_online()
                break
        if not self.online and not self._stop:
            # 进程已经退出时，把剩下的输出读完，才能知道失败原因（例如 Cloudflare 返回 429 限流）
            try:
                if proc.poll() is not None and proc.stdout:
                    buf += proc.stdout.read().decode("utf-8", "replace")
            except Exception:
                pass
            reason = _failure_reason(buf)
            self.error = reason or "远程通道没有连上。请确认这台电脑能打开外网后再打开一次。"
            print("[远程] " + self.error + _tail_for_log(buf), flush=True)
            self._starting = False
            self._drop_proc(proc)
            self._schedule_retry(self.error, slow=_is_rate_limited(buf))
            return
        if proc.stdout:
            threading.Thread(target=self._drain, args=(proc,), daemon=True).start()

    def _drop_proc(self, proc: subprocess.Popen):
        """结束一个没连上的通道进程，但不改「希望开着」的状态，也不清手机登录。"""
        if self._proc is proc:
            self._proc = None
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _redact(self, text: str) -> str:
        """避免令牌偶然出现在缓冲里被当错误展示。"""
        tok = self.token_plain()
        if tok and tok in text:
            text = text.replace(tok, "***")
        return text

    def _drain_named(self, proc: subprocess.Popen):
        try:
            if proc.stdout:
                for _line in proc.stdout:
                    if self._stop:
                        break
        except Exception:
            pass
        if proc.poll() is not None and not self._stop and proc is self._proc:
            self.online = False
            self.url = ""
            if self.enabled():
                print(f"[远程] 固定链接隧道进程意外退出（代码 {proc.poll()}）", flush=True)
                self.error = "固定链接隧道已断开。"
                self._schedule_retry("固定链接隧道已断开。")

    def _drain(self, proc: subprocess.Popen):
        try:
            if proc.stdout:
                for line in proc.stdout:
                    if self._stop:
                        break
                    text = self._redact(line.decode("utf-8", "replace"))
                    m = URL_RE.search(text)
                    if m and not self.url:
                        self.url = m.group(0)
                        self.online = True
        except Exception:
            pass
        if proc.poll() is not None and not self._stop and proc is self._proc:
            self.online = False
            self.url = ""
            if self.enabled():
                print(f"[远程] 远程通道进程意外退出（代码 {proc.poll()}）", flush=True)
                self.error = "远程通道已断开。"
                self._schedule_retry("远程通道已断开。")
