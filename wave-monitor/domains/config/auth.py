"""config 域：鉴权（口令 / 会话 Cookie / CSRF / 登录限流）。

全部用标准库，无新依赖。原则：
- 口令只以 PBKDF2 哈希形式存 ~/.env（CONFIG_WEB_PASSWORD_HASH），绝不存明文、不打印；
- 会话 = 过期时间 + HMAC 签名，签名密钥进程随机生成（重启即失效）；
- 所有比较用 hmac.compare_digest（恒定时间），防时序侧信道；
- 写操作要求 X-CSRF-Token，与会话绑定；
- 登录失败按 IP 限流，防暴力破解。
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import secrets
import time
from pathlib import Path

from domains.common.utils import PROJECT_DIR, load_secret

PASSWORD_ENV = "CONFIG_WEB_PASSWORD_HASH"
SESSION_COOKIE = "wm_session"
CSRF_HEADER = "X-CSRF-Token"
SESSION_TTL = 7200              # 2 小时（用户 12-12 确认）
PBKDF2_ITERS = 200_000
LOGIN_FAIL_LIMIT = 5            # 连续失败次数
LOGIN_LOCK_SECONDS = 60         # 锁定时长

# 进程级随机签名密钥：重启后旧会话自动失效（用户接受）
_SESSION_KEY = secrets.token_bytes(32)
# 登录失败计数（内存，按 IP）：{ip: (fail_count, locked_until_ts)}
_FAILS: dict[str, tuple[int, float]] = {}


# ---------------------------------------------------------------- 口令哈希
def hash_password(password: str, *, salt: bytes | None = None,
                  iterations: int = PBKDF2_ITERS) -> str:
    """生成 PBKDF2-HMAC-SHA256 哈希，格式 pbkdf2_sha256$iter$salt_hex$hash_hex。"""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    """恒定时间校验口令与存储哈希；格式非法返回 False。"""
    try:
        algo, iters_s, salt_s, hash_s = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = bytes.fromhex(salt_s)
        expect = bytes.fromhex(hash_s)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return hmac.compare_digest(actual, expect)


def set_password(password: str | None = None) -> Path:
    """把口令哈希写入 ~/.env（覆盖已存在项），返回 .env 路径。不回显口令。"""
    if password is None:
        password = getpass.getpass("配置中心口令：")
        if not password:
            raise ValueError("口令不能为空")
        confirm = getpass.getpass("再输入一次：")
        if password != confirm:
            raise ValueError("两次口令不一致")
    stored = hash_password(password)
    env_path = Path.home() / ".env"
    lines: list[str] = []
    if env_path.exists():
        lines = [l for l in env_path.read_text(encoding="utf-8").splitlines()
                 if not l.strip().startswith(f"{PASSWORD_ENV}=")]
    lines.append(f"{PASSWORD_ENV}={stored}")
    env_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    try:
        env_path.chmod(0o600)
    except OSError:
        pass
    return env_path


def require_password_configured() -> str:
    """启动时调用：未配置或格式非法的口令哈希 → 拒绝启动（防忘记鉴权就暴露）。"""
    encoded = load_secret(PASSWORD_ENV)
    if not encoded:
        raise RuntimeError(
            "配置中心未设置口令：请先运行 "
            "`.venv/bin/python -m domains.config.server --set-password`")
    try:
        algo, iters_s, salt_s, hash_s = encoded.split("$", 3)
        if algo != "pbkdf2_sha256" or int(iters_s) <= 0:
            raise ValueError
        bytes.fromhex(salt_s)
        bytes.fromhex(hash_s)
    except (ValueError, TypeError):
        raise RuntimeError(f"{PASSWORD_ENV} 格式非法，请重新 --set-password")
    return encoded


# ---------------------------------------------------------------- 会话
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sign(payload: str) -> str:
    return _b64(hmac.new(_SESSION_KEY, payload.encode("ascii"), hashlib.sha256).digest())


def issue_session() -> str:
    """签发会话 Cookie 值：payload_b64.signature。

    payload = expiry:nonce，nonce 随机，保证同一秒两次登录的会话也不同。
    """
    expiry = str(int(time.time()) + SESSION_TTL)
    nonce = _b64(secrets.token_bytes(16))
    payload = f"{expiry}:{nonce}"
    payload_b64 = _b64(payload.encode("ascii"))
    return f"{payload_b64}.{_sign(payload_b64)}"


def verify_session(value: str | None) -> bool:
    """校验会话 Cookie：签名正确且未过期。"""
    if not value or "." not in value:
        return False
    payload_b64, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return False
    try:
        payload = base64.urlsafe_b64decode(
            payload_b64 + "=" * (-len(payload_b64) % 4)).decode("ascii")
        expiry_s = payload.split(":", 1)[0]
        return int(expiry_s) > time.time()
    except (ValueError, UnicodeDecodeError):
        return False


def csrf_token(session: str) -> str:
    """由会话派生 CSRF token（绑定会话，攻击者无法伪造）。"""
    return _sign(f"csrf:{session}")


def verify_csrf(session: str, token: str | None) -> bool:
    if not token:
        return False
    return hmac.compare_digest(csrf_token(session), token)


# ---------------------------------------------------------------- 登录限流
def login_failed(ip: str) -> None:
    count, _ = _FAILS.get(ip, (0, 0))
    count += 1
    if count >= LOGIN_FAIL_LIMIT:
        _FAILS[ip] = (0, time.time() + LOGIN_LOCK_SECONDS)
    else:
        _FAILS[ip] = (count, 0)


def login_success(ip: str) -> None:
    _FAILS.pop(ip, None)


def is_locked(ip: str) -> bool:
    _, until = _FAILS.get(ip, (0, 0))
    return until > time.time()
