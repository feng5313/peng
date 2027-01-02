"""
WebUI 密码认证

单密码模式：WebUI 只设一个访问密码（无用户名），首次访问必须输入密码，
验证通过后浏览器持有签名会话 cookie，后续访问免输入。

设计要点：
- 存储：data/webui_auth.json（本机文件，权限 600，git 忽略）
    {
      "password_sha256": "<salt_hex>$<sha256_hex>",   # sha256(salt + password)
      "updated_at": "2026-01-02T12:00:00",
      "internal_secret": "<64hex>",                     # 本机内部客户端凭证
      "session_secret": "<64hex>"                       # 会话 token 签名密钥
    }
- 哈希：SHA256 加盐（需求指定 SHA256 存储）；salt 为 16 字节随机数。
    注：SHA256 为快速哈希，抗暴力破解能力弱于 bcrypt/argon2/scrypt，
    因此会话 token 使用独立随机会话密钥 HMAC 签名，而不是直接用密码哈希派生。
- 会话：cookie `peng_token` = "<exp_ts>.<hmac_hex>"，HttpOnly + SameSite=Lax，
    默认 30 天有效；密码修改/重置后 session_secret 轮换，旧 cookie 立即失效。
- 本机内部客户端（bin/msg、bin/task、bin/nest、fly 自身探测等）：
    请求头 `X-Peng-Internal: <internal_secret>`，中间件校验后直接放行。
    internal_secret 随机生成，只保存在本机 data/webui_auth.json（权限 600）。
- 未设置密码时：中间件不做任何限制（保持原有行为），fly install/install 脚本负责提示设置。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 存储文件名（位于 data 目录）
AUTH_FILE_NAME = "webui_auth.json"

# Cookie 名称
COOKIE_NAME = "peng_token"

# 会话有效期（秒）：30 天
SESSION_TTL_SECONDS = 60 * 60 * 24 * 30

# 内部客户端请求头
INTERNAL_HEADER = "X-Peng-Internal"

# 调试通道请求头（debug-peng 技能 RPC 调用专用）
DEBUG_HEADER = "X-Peng-Debug"

# 调试通道放行的 API 路径前缀（最小权限：仅调试接口 + 技能依赖的 nest 远程执行）
DEBUG_PATH_PREFIXES = ("/api/webui/debug", "/api/nest/exec")

# 最短密码长度
MIN_PASSWORD_LENGTH = 4


# ---------------------------------------------------------------------------
# 调试密钥（debug-peng 技能 RPC 通道）
# ---------------------------------------------------------------------------
def compute_debug_key(password: str) -> str:
    """
    计算调试密钥：SHA256(SHA256(用户密码)) 的 hex。

    - 不可反推用户密码（单向 twice）
    - 与会话 token 签名体系完全独立，不能当会话 cookie 使用
    - 仅用于 X-Peng-Debug 请求头访问 /api/webui/debug* 调试接口
    """
    inner = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return hashlib.sha256(inner.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
def _auth_file_path() -> Path:
    """认证数据文件路径：data/webui_auth.json"""
    from peng.config import get_path

    data_dir = get_path("data")
    return Path(data_dir) / AUTH_FILE_NAME


# ---------------------------------------------------------------------------
# 哈希
# ---------------------------------------------------------------------------
def hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    """
    对密码做加盐 SHA256 哈希。

    Args:
        password: 明文密码
        salt_hex: 盐（hex），不传则随机生成 16 字节

    Returns:
        (salt_hex, hash_hex)
    """
    if salt_hex is None:
        salt_hex = secrets.token_hex(16)
    salt = bytes.fromhex(salt_hex)
    digest = hashlib.sha256(salt + password.encode("utf-8")).hexdigest()
    return salt_hex, digest


def verify_password(password: str, stored: str) -> bool:
    """
    校验密码。

    Args:
        password: 用户输入的明文密码
        stored: 存储的 "salt_hex$hash_hex"

    Returns:
        密码正确返回 True
    """
    if not stored or "$" not in stored:
        return False
    salt_hex, hash_hex = stored.split("$", 1)
    _, calc = hash_password(password, salt_hex)
    return hmac.compare_digest(calc, hash_hex)


# ---------------------------------------------------------------------------
# 存储读写
# ---------------------------------------------------------------------------
def _new_secret() -> str:
    return secrets.token_hex(32)


def _read_store() -> dict:
    """读取认证数据文件（不存在或损坏时返回空 dict）"""
    path = _auth_file_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning(f"读取 WebUI 认证文件失败（视为未设置密码）: {e}")
    return {}


def _write_store(data: dict) -> None:
    """原子写入认证数据文件并设置权限 600"""
    path = _auth_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    # 尽可能把文件归属修正为项目所有者（systemd/sudo 场景）
    try:
        from peng.common.paths import chown_to_project_owner

        chown_to_project_owner(path)
    except Exception:
        pass


def is_password_set() -> bool:
    """是否已设置 WebUI 访问密码"""
    return bool(_read_store().get("password_sha256"))


def set_password(password: str) -> None:
    """
    设置/重置 WebUI 访问密码（SHA256 加盐存储），并轮换会话密钥使旧 cookie 失效。

    Raises:
        ValueError: 密码过短
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"密码长度至少 {MIN_PASSWORD_LENGTH} 位")
    data = _read_store()
    salt_hex, hash_hex = hash_password(password)
    data["password_sha256"] = f"{salt_hex}${hash_hex}"
    data["debug_key"] = compute_debug_key(password)
    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    data["session_secret"] = _new_secret()  # 轮换：旧会话 token 立即失效
    data.pop("revoked_tokens", None)  # 旧 token 已全部失效，撤销列表不再需要
    if not data.get("internal_secret"):
        data["internal_secret"] = _new_secret()
    _write_store(data)
    reset_login_failures()
    logger.info("🔐 WebUI 访问密码已更新")


def clear_password() -> None:
    """清除密码（关闭密码保护），同时清理与之绑定的会话/限速状态"""
    data = _read_store()
    for key in ("password_sha256", "debug_key", "updated_at", "session_secret", "revoked_tokens",
                "login_failures", "login_failures_day"):
        data.pop(key, None)
    _write_store(data)


def get_password_hash() -> str:
    """获取存储的密码哈希（未设置返回空串）"""
    return str(_read_store().get("password_sha256", ""))


def get_internal_secret() -> str:
    """获取本机内部客户端凭证（不存在则创建）"""
    data = _read_store()
    secret = data.get("internal_secret")
    if secret:
        return str(secret)
    data["internal_secret"] = _new_secret()
    if not data.get("session_secret"):
        data["session_secret"] = _new_secret()
    _write_store(data)
    return data["internal_secret"]


def get_session_secret() -> str | None:
    """获取会话签名密钥（未设置密码时返回 None）"""
    if not is_password_set():
        return None
    data = _read_store()
    secret = data.get("session_secret")
    if secret:
        return str(secret)
    # 兼容：文件存在但缺少 session_secret
    data["session_secret"] = _new_secret()
    _write_store(data)
    return data["session_secret"]


# ---------------------------------------------------------------------------
# 会话 token
# ---------------------------------------------------------------------------
def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session_token(secret: str | None = None, ttl: int = SESSION_TTL_SECONDS) -> str:
    """
    创建会话 token：'<exp_ts>.<nonce>.<hmac_hex>'

    nonce 为随机数：保证同一秒内多次登录生成的 token 互不相同，
    登出撤销某一个 token 时不会误伤同一秒内签发的其他会话。
    """
    secret = secret or get_session_secret()
    if not secret:
        raise RuntimeError("未设置密码，无法创建会话 token")
    exp = int(time.time()) + ttl
    nonce = secrets.token_hex(8)
    return f"{exp}.{nonce}.{_sign(f'{exp}.{nonce}', secret)}"


def _token_exp(token: str) -> int | None:
    """解析 token 的过期时间戳（格式非法返回 None）"""
    parts = token.split(".")
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    return int(parts[0])


def verify_session_token(token: str, secret: str | None = None) -> bool:
    """校验会话 token（签名 + 过期 + 未被撤销）"""
    secret = secret or get_session_secret()
    exp = _token_exp(token) if token else None
    if not secret or exp is None:
        return False
    if exp < time.time():
        return False
    payload, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(_sign(payload, secret), sig):
        return False
    # 登出撤销检查（撤销列表只保留未过期的 token，自然有界）
    revoked: object = _read_store().get("revoked_tokens", [])
    return not (isinstance(revoked, list) and token in revoked)


def revoke_session_token(token: str | None) -> None:
    """登出：在服务端撤销该 token（并清理已过期的撤销项）"""
    exp = _token_exp(token) if token else None
    if exp is None or exp < time.time():
        return
    with _lock:
        data = _read_store()
        now_s = time.time()
        revoked = [
            t
            for t in data.get("revoked_tokens", [])
            if isinstance(t, str) and (_token_exp(t) or 0) >= now_s
        ]
        if token not in revoked:
            revoked.append(token)
        data["revoked_tokens"] = revoked
        _write_store(data)


# ---------------------------------------------------------------------------
# 内部客户端凭证
# ---------------------------------------------------------------------------
def verify_internal_secret(value: str | None) -> bool:
    """校验内部客户端请求头 X-Peng-Internal 的值"""
    if not value:
        return False
    expected = get_internal_secret()
    return hmac.compare_digest(expected, value)


def internal_headers() -> dict[str, str]:
    """
    返回内部客户端请求头 dict，供本机进程访问 WebUI API 时携带。

    用法：
        req = urllib.request.Request(url, headers={**internal_headers(), ...})
        resp = urlopen(req)
    """
    return {INTERNAL_HEADER: get_internal_secret()}


# ---------------------------------------------------------------------------
# 调试通道（debug-peng 技能 RPC）
# ---------------------------------------------------------------------------
def get_debug_key() -> str:
    """获取当前调试密钥（未设置密码或旧数据缺少 debug_key 时返回空串）"""
    if not is_password_set():
        return ""
    return str(_read_store().get("debug_key", ""))


def verify_debug_key(value: str | None) -> bool:
    """校验 X-Peng-Debug 请求头"""
    if not value:
        return False
    expected = get_debug_key()
    if not expected:
        return False
    return hmac.compare_digest(expected, value)


def is_debug_path(path: str) -> bool:
    """路径是否属于调试接口（/api/webui/debug*）"""
    return any(path == p.rstrip("*") or path.startswith(p) for p in DEBUG_PATH_PREFIXES)


def debug_headers(password: str) -> dict[str, str]:
    """
    返回调试通道请求头（供 debug-peng 技能/脚本用用户密码直接构造）。

    用法：
        curl -H "X-Peng-Debug: $(fly password --show-debug-key)" ...
    """
    return {DEBUG_HEADER: compute_debug_key(password)}


# ---------------------------------------------------------------------------
# 请求鉴权（供中间件调用）
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 本机回环访问免密码
# ---------------------------------------------------------------------------
import ipaddress  # noqa: E402


def is_loopback_host(host: str | None) -> bool:
    """
    判断直连客户端地址是否为本机回环（127.0.0.0/8、::1）。

    只看 request.client.host（TCP 直连地址），不信任可伪造的 X-Forwarded-For。
    """
    if not host:
        return False
    h = host.strip().strip("[]").lower()
    # 去掉 IPv6 zone id（fe80::1%lo → 不算回环，但解析需要去掉）
    if "%" in h:
        h = h.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        # Unix domain socket（uvicorn --uds）等非 IP 形式：视为本机
        return h.startswith("/") or h == "localhost"
    if addr.is_loopback:
        return True
    # IPv4-mapped IPv6（::ffff:127.0.0.1）：按映射的 IPv4 判断
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def is_authenticated(cookies: dict[str, str], headers: dict[str, str], client_host: str | None = None) -> bool:
    """
    判断请求是否已认证。

    规则：
    1. 未设置密码 → 放行（保持无密码时的原有行为）
    2. 本机回环地址直连（127.0.0.0/8、::1）→ 放行（localhost 免密码）
    3. 内部客户端凭证正确 → 放行
    4. 会话 cookie 有效 → 放行
    """
    if not is_password_set():
        return True
    if is_loopback_host(client_host):
        return True
    if verify_internal_secret(headers.get(INTERNAL_HEADER)):
        return True
    token = cookies.get(COOKIE_NAME)
    return verify_session_token(token if token else "")


# ---------------------------------------------------------------------------
# 登录失败限速
#   - 两次尝试之间至少间隔 LOGIN_MIN_INTERVAL 秒（全局限速，防脚本连发）
#   - 每天最多允许输错 LOGIN_MAX_PER_DAY 次（持久化到 webui_auth.json，
#     服务重启不清零；密码重置后清零；按自然日重置）
# ---------------------------------------------------------------------------
LOGIN_MIN_INTERVAL = 3.0  # 秒
LOGIN_MAX_PER_DAY = 10

_lock = threading.Lock()
_last_attempt_ts: float = 0.0  # 最近一次密码校验时间（无论对错）


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _read_login_failures(data: dict | None = None) -> tuple[str, int]:
    """返回 (失败计数所属日期, 失败次数)"""
    data = _read_store() if data is None else data
    day = str(data.get("login_failures_day", ""))
    count = data.get("login_failures", 0)
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 0
    if day != _today():
        return _today(), 0
    return day, count


def get_login_failure_state() -> tuple[int, int, float]:
    """
    获取当前限速状态（供 API 返回给前端）。

    Returns:
        (今日已失败次数, 每日上限, 距下一次允许尝试的秒数)
    """
    with _lock:
        _, failed = _read_login_failures()
        wait = LOGIN_MIN_INTERVAL - (time.monotonic() - _last_attempt_ts)
        return failed, LOGIN_MAX_PER_DAY, max(0.0, round(wait, 1))


def reset_login_failures() -> None:
    """清除当日失败计数（密码重置/修改后调用）"""
    with _lock:
        data = _read_store()
        data.pop("login_failures", None)
        data.pop("login_failures_day", None)
        _write_store(data)


class LoginThrottled(Exception):
    """登录被限速"""

    def __init__(self, retry_after: float, failed: int, limit: int):
        self.retry_after = retry_after
        self.failed = failed
        self.limit = limit
        super().__init__(f"尝试过于频繁，请在 {retry_after:.0f} 秒后重试")


class LoginLimitExceeded(Exception):
    """当日失败次数已达上限"""

    def __init__(self, failed: int, limit: int):
        self.failed = failed
        self.limit = limit
        super().__init__(f"今日密码错误已达 {limit} 次，请明天再试或通过 fly password --reset 重置")


def check_password_and_rate_limit(password: str) -> bool:
    """
    带限速的密码校验（登录接口专用）。

    - 上一次尝试（成功除外）之后 LOGIN_MIN_INTERVAL 秒内再次校验 → 抛 LoginThrottled
    - 当日失败次数达到 LOGIN_MAX_PER_DAY 后拒绝校验 → 抛 LoginLimitExceeded
    - 校验成功返回 True 并清除间隔窗口；失败计数只按天重置或密码修改时清零

    Raises:
        LoginThrottled / LoginLimitExceeded
    """
    global _last_attempt_ts
    with _lock:
        now_mono = time.monotonic()
        day, failed = _read_login_failures()
        if failed >= LOGIN_MAX_PER_DAY:
            raise LoginLimitExceeded(failed, LOGIN_MAX_PER_DAY)
        elapsed = now_mono - _last_attempt_ts
        if _last_attempt_ts > 0 and elapsed < LOGIN_MIN_INTERVAL:
            raise LoginThrottled(LOGIN_MIN_INTERVAL - elapsed, failed, LOGIN_MAX_PER_DAY)
        _last_attempt_ts = now_mono

    stored = get_password_hash()
    if stored and verify_password(password, stored):
        # 登录成功：不留下限速窗口（限速只针对"输错后重试"）
        with _lock:
            _last_attempt_ts = 0.0
        return True

    with _lock:
        data = _read_store()
        day, failed = _read_login_failures(data)
        failed += 1
        data["login_failures_day"] = day
        data["login_failures"] = failed
        _write_store(data)
        logger.warning(f"🔐 WebUI 登录失败（今日第 {failed}/{LOGIN_MAX_PER_DAY} 次）")
    return False
