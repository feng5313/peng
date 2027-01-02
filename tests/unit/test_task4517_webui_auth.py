"""
事务#4517：WebUI 密码认证单元测试

覆盖：
- SHA256 加盐哈希 / 校验
- 存储文件（权限 600、原子写、密码重置后旧会话失效）
- 会话 token（创建/校验/过期/密钥轮换）
- 内部客户端凭证
- 登录限速（3 秒间隔、每日 10 次上限、持久化、密码重置清零）
- 中间件放行/拒绝（HTML 302、API 401、公开路径、内部凭证、会话 cookie）
- 登录/改密 API 行为
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from peng.webui import auth


@pytest.fixture
def auth_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把认证数据文件重定向到临时目录"""
    path = tmp_path / "webui_auth.json"
    monkeypatch.setattr(auth, "_auth_file_path", lambda: path)
    # 重置进程级限速时间戳
    monkeypatch.setattr(auth, "_last_attempt_ts", 0.0)
    return path


@pytest.fixture
def app(auth_file: Path) -> FastAPI:
    """构建带鉴权中间件的最小应用（模拟真实 server.py 的挂载方式）"""
    from peng.webui.routes.auth_routes import root_router as auth_root_router
    from peng.webui.routes.auth_routes import router as auth_router
    from peng.webui.server import _install_auth_middleware

    application = FastAPI()
    application.state.agent_name = "鹏TEST"

    @application.get("/")
    async def index():
        return {"page": "index"}

    @application.get("/api/data")
    async def data():
        return {"ok": True}

    @application.get("/lsp")
    async def lsp():
        return {"page": "lsp"}

    # 调试接口桩（真实实现在 routes/system.py，此处只验证中间件放行逻辑）
    @application.get("/api/webui/debug")
    async def debug_help():
        return {"usage": "stub", "auth": {"header": "X-Peng-Debug"}}

    @application.post("/api/webui/debug-eval")
    async def debug_eval():
        return {"success": True}

    @application.post("/api/nest/exec")
    async def nest_exec():
        return {"success": True}

    application.include_router(auth_root_router)
    application.include_router(auth_router, prefix="/api")
    _install_auth_middleware(application)
    return application


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


# ===========================================================================
# 哈希
# ===========================================================================
class TestHash:
    def test_hash_is_sha256_with_salt(self):
        salt_hex, digest = auth.hash_password("secret", "aabbccddeeff00112233445566778899")
        assert len(salt_hex) == 32
        assert len(digest) == 64  # sha256 hex
        # 同盐同密码结果确定
        salt2, digest2 = auth.hash_password("secret", "aabbccddeeff00112233445566778899")
        assert digest == digest2
        # 不同盐结果不同
        _, digest3 = auth.hash_password("secret", "00112233445566778899aabbccddeeff")
        assert digest != digest3

    def test_verify(self):
        salt_hex, digest = auth.hash_password("p@ssw0rd")
        assert auth.verify_password("p@ssw0rd", f"{salt_hex}${digest}")
        assert not auth.verify_password("wrong", f"{salt_hex}${digest}")
        assert not auth.verify_password("p@ssw0rd", "")
        assert not auth.verify_password("p@ssw0rd", "no-dollar")


# ===========================================================================
# 存储
# ===========================================================================
class TestStore:
    def test_not_set_initially(self, auth_file: Path):
        assert not auth_file.exists()
        assert auth.is_password_set() is False

    def test_set_password_persists_sha256_and_mode_600(self, auth_file: Path):
        auth.set_password("hello123")
        assert auth.is_password_set() is True
        data = json.loads(auth_file.read_text(encoding="utf-8"))
        salt_hex, digest = data["password_sha256"].split("$")
        assert len(digest) == 64
        assert "hello123" not in auth_file.read_text()
        assert "updated_at" in data
        if os.name != "nt":
            mode = stat.S_IMODE(auth_file.stat().st_mode)
            assert mode == 0o600

    def test_set_password_too_short(self, auth_file: Path):
        with pytest.raises(ValueError):
            auth.set_password("abc")

    def test_clear_password(self, auth_file: Path):
        auth.set_password("hello123")
        auth.clear_password()
        assert auth.is_password_set() is False

    def test_corrupt_file_treated_as_not_set(self, auth_file: Path):
        auth_file.write_text("not json", encoding="utf-8")
        assert auth.is_password_set() is False


# ===========================================================================
# 会话 token
# ===========================================================================
class TestSessionToken:
    def test_roundtrip(self, auth_file: Path):
        auth.set_password("hello123")
        token = auth.create_session_token()
        assert auth.verify_session_token(token)
        assert not auth.verify_session_token(token + "x")
        assert not auth.verify_session_token("")
        assert not auth.verify_session_token("abc.def")

    def test_expired(self, auth_file: Path):
        auth.set_password("hello123")
        token = auth.create_session_token(ttl=-1)
        assert not auth.verify_session_token(token)

    def test_reset_invalidates_old_tokens(self, auth_file: Path):
        auth.set_password("hello123")
        old_token = auth.create_session_token()
        auth.set_password("newpass99")
        assert not auth.verify_session_token(old_token)
        new_token = auth.create_session_token()
        assert auth.verify_session_token(new_token)

    def test_no_token_without_password(self, auth_file: Path):
        with pytest.raises(RuntimeError):
            auth.create_session_token()

    def test_tokens_unique_within_same_second(self, auth_file: Path):
        """同一秒内签发的 token 必须互不相同（否则撤销一个会误伤其他会话）"""
        auth.set_password("hello123")
        tokens = {auth.create_session_token() for _ in range(20)}
        assert len(tokens) == 20
        # 撤销其中一个不影响其他
        victim = tokens.pop()
        auth.revoke_session_token(victim)
        assert not auth.verify_session_token(victim)
        assert all(auth.verify_session_token(t) for t in tokens)


# ===========================================================================
# 内部凭证
# ===========================================================================
class TestInternalSecret:
    def test_internal_headers_stable_and_verified(self, auth_file: Path):
        h1 = auth.internal_headers()
        h2 = auth.internal_headers()
        assert h1 == h2
        assert auth.INTERNAL_HEADER in h1
        assert auth.verify_internal_secret(h1[auth.INTERNAL_HEADER])
        assert not auth.verify_internal_secret("wrong")
        assert not auth.verify_internal_secret(None)


# ===========================================================================
# 限速
# ===========================================================================
class TestRateLimit:
    def test_interval_throttle(self, auth_file: Path, monkeypatch: pytest.MonkeyPatch):
        auth.set_password("hello123")
        assert auth.check_password_and_rate_limit("wrong") is False
        with pytest.raises(auth.LoginThrottled):
            auth.check_password_and_rate_limit("hello123")
        # 快进时间 > 3 秒后可通过（但密码正确仍返回 True）
        real_monotonic = time.monotonic
        monkeypatch.setattr(auth.time, "monotonic", lambda: real_monotonic() + 10)
        assert auth.check_password_and_rate_limit("hello123") is True
        # 成功登录后不留限速窗口：可立即再次登录
        assert auth.check_password_and_rate_limit("hello123") is True

    def test_daily_limit_persisted(self, auth_file: Path, monkeypatch: pytest.MonkeyPatch):
        auth.set_password("hello123")
        real_monotonic = time.monotonic
        offset = 0.0

        def fake_monotonic():
            return real_monotonic() + offset

        monkeypatch.setattr(auth.time, "monotonic", fake_monotonic)
        for i in range(auth.LOGIN_MAX_PER_DAY):
            offset += 10
            assert auth.check_password_and_rate_limit("wrong") is False
            failed, limit, _ = auth.get_login_failure_state()
            assert failed == i + 1
            assert limit == auth.LOGIN_MAX_PER_DAY
        # 第 11 次直接拒绝，即使密码正确
        offset += 10
        with pytest.raises(auth.LoginLimitExceeded):
            auth.check_password_and_rate_limit("hello123")
        # 持久化：重新读取文件仍为上限
        assert json.loads(auth_file.read_text())["login_failures"] == auth.LOGIN_MAX_PER_DAY

    def test_reset_password_clears_failures(self, auth_file: Path, monkeypatch: pytest.MonkeyPatch):
        auth.set_password("hello123")
        real_monotonic = time.monotonic
        monkeypatch.setattr(auth.time, "monotonic", lambda: real_monotonic() + 1000)
        auth.check_password_and_rate_limit("wrong")
        assert auth.get_login_failure_state()[0] == 1
        auth.set_password("hello123")
        assert auth.get_login_failure_state()[0] == 0

    def test_new_day_resets_failures(self, auth_file: Path):
        auth.set_password("hello123")
        data = json.loads(auth_file.read_text(encoding="utf-8"))
        data["login_failures_day"] = "2000-01-01"
        data["login_failures"] = 10
        auth_file.write_text(json.dumps(data), encoding="utf-8")
        assert auth.get_login_failure_state()[0] == 0


# ===========================================================================
# 中间件 / API
# ===========================================================================
class TestMiddlewareNoPassword:
    def test_everything_open(self, client: TestClient):
        assert client.get("/").status_code == 200
        assert client.get("/api/data").status_code == 200
        r = client.get("/login", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/"


class TestMiddlewareWithPassword:
    @pytest.fixture
    def protected(self, auth_file: Path, client: TestClient) -> TestClient:
        auth.set_password("hello123")
        return client

    def test_html_redirects_to_login(self, protected: TestClient):
        r = protected.get("/", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"].startswith("/login")
        assert "next=" in r.headers["location"]

    def test_api_401(self, protected: TestClient):
        assert protected.get("/api/data").status_code == 401

    def test_public_paths(self, protected: TestClient):
        assert protected.get("/api/auth/status").status_code == 200
        assert protected.get("/login").status_code == 200
        assert "访问密码" in protected.get("/login").text

    def test_internal_secret_bypasses(self, protected: TestClient):
        r = protected.get("/api/data", headers=auth.internal_headers())
        assert r.status_code == 200

    def test_login_sets_cookie_then_free_access(self, protected: TestClient):
        r = protected.post("/api/auth/login", json={"password": "hello123"})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert auth.COOKIE_NAME in r.cookies
        # 下次免输入
        assert protected.get("/", follow_redirects=False).status_code == 200
        assert protected.get("/api/data").status_code == 200
        # 已登录访问 /login 直接进主页
        assert protected.get("/login", follow_redirects=False).status_code == 302

    def test_wrong_password_401_and_throttled(self, protected: TestClient):
        r = protected.post("/api/auth/login", json={"password": "wrong"})
        assert r.status_code == 401
        body = r.json()
        assert body["login_failures"] == 1
        assert body["login_limit"] == auth.LOGIN_MAX_PER_DAY
        # 3 秒内再试 → 429 + retry_after
        r2 = protected.post("/api/auth/login", json={"password": "hello123"})
        assert r2.status_code == 429
        assert r2.json()["retry_after"] > 0
        assert "Retry-After" in r2.headers

    def test_logout_revokes_server_side(self, protected: TestClient):
        protected.post("/api/auth/login", json={"password": "hello123"})
        token = protected.cookies.get(auth.COOKIE_NAME)
        assert token and auth.verify_session_token(token)
        r = protected.post("/api/auth/logout")
        assert r.status_code == 200
        assert protected.get("/api/data").status_code == 401
        # 即使浏览器/攻击者保留旧 cookie，服务端也已撤销
        assert not auth.verify_session_token(token)
        r = protected.get("/api/data", cookies={auth.COOKIE_NAME: token})
        assert r.status_code == 401
        # 其他 token 不受影响
        other = auth.create_session_token()
        assert auth.verify_session_token(other)

    def test_change_password_requires_old_password_for_cookie_session(self, protected: TestClient):
        protected.post("/api/auth/login", json={"password": "hello123"})
        r = protected.post("/api/auth/password", json={"new_password": "newpass99"})
        assert r.status_code == 401
        r = protected.post(
            "/api/auth/password", json={"new_password": "newpass99", "old_password": "hello123"}
        )
        assert r.status_code == 200
        # 旧 cookie 失效，需要用新密码重新登录
        assert protected.get("/api/data").status_code == 401
        assert protected.post("/api/auth/login", json={"password": "newpass99"}).status_code == 200

    def test_change_password_unauthenticated_401(self, protected: TestClient):
        r = protected.post("/api/auth/password", json={"new_password": "newpass99"})
        assert r.status_code == 401


# ===========================================================================
# 本机回环免密码（#17958）
# ===========================================================================
class TestLoopbackBypass:
    @pytest.mark.parametrize(
        "host,expected",
        [
            ("127.0.0.1", True),
            ("127.5.4.3", True),
            ("::1", True),
            ("[::1]", True),
            ("::ffff:127.0.0.1", True),  # IPv4-mapped IPv6
            ("192.168.1.10", False),
            ("10.0.0.1", False),
            ("::ffff:192.168.1.10", False),
            ("fe80::1%lo", False),
            ("localhost", True),
            ("/tmp/uvicorn.sock", True),  # Unix domain socket
            ("", False),
            (None, False),
        ],
    )
    def test_is_loopback_host(self, host, expected):
        assert auth.is_loopback_host(host) is expected

    def test_loopback_bypasses_password(self, app: FastAPI, auth_file: Path):
        auth.set_password("hello123")
        c = TestClient(app, client=("127.0.0.1", 50000))
        assert c.get("/", follow_redirects=False).status_code == 200
        assert c.get("/api/data").status_code == 200
        # 已认证：/login 直接跳回主页
        assert c.get("/login", follow_redirects=False).status_code == 302
        r = c.get("/api/auth/status")
        assert r.json()["authenticated"] is True

    def test_non_loopback_still_requires_auth(self, app: FastAPI, auth_file: Path):
        auth.set_password("hello123")
        c = TestClient(app, client=("192.168.1.10", 50000))
        assert c.get("/", follow_redirects=False).status_code == 302
        assert c.get("/api/data").status_code == 401

    def test_x_forwarded_for_not_trusted(self, app: FastAPI, auth_file: Path):
        """伪造 X-Forwarded-For: 127.0.0.1 不能绕过（只看 TCP 直连地址）"""
        auth.set_password("hello123")
        c = TestClient(app, client=("192.168.1.10", 50000))
        r = c.get("/api/data", headers={"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"})
        assert r.status_code == 401

    def test_ipv6_loopback_bypasses(self, app: FastAPI, auth_file: Path):
        auth.set_password("hello123")
        c = TestClient(app, client=("::1", 50000))
        assert c.get("/api/data").status_code == 200


# ===========================================================================
# 调试通道（#17957：X-Peng-Debug = SHA256(SHA256(密码))，仅放行调试接口）
# ===========================================================================
class TestDebugChannel:
    def test_compute_debug_key_is_double_sha256(self):
        import hashlib

        pw = "hello123"
        expected = hashlib.sha256(hashlib.sha256(pw.encode()).hexdigest().encode()).hexdigest()
        assert auth.compute_debug_key(pw) == expected
        assert len(expected) == 64
        assert auth.compute_debug_key(pw) != auth.compute_debug_key("hello124")

    def test_debug_key_stored_on_set_and_cleared(self, auth_file: Path):
        assert auth.get_debug_key() == ""
        auth.set_password("hello123")
        assert auth.get_debug_key() == auth.compute_debug_key("hello123")
        auth.clear_password()
        assert auth.get_debug_key() == ""

    def test_verify_debug_key(self, auth_file: Path):
        auth.set_password("hello123")
        assert auth.verify_debug_key(auth.compute_debug_key("hello123"))
        assert not auth.verify_debug_key(auth.compute_debug_key("wrong"))
        assert not auth.verify_debug_key(None)
        assert not auth.verify_debug_key("")

    def test_is_debug_path(self):
        assert auth.is_debug_path("/api/webui/debug-webui")
        assert auth.is_debug_path("/api/webui/debug-eval")
        assert auth.is_debug_path("/api/nest/exec")
        assert not auth.is_debug_path("/api/webui/config")
        assert not auth.is_debug_path("/api/messages")
        assert not auth.is_debug_path("/")

    def test_app_debug_flow(self, client: TestClient, auth_file: Path):
        """debug 密钥：能访问调试接口、不能访问普通 API、不能当登录用、未设密码免认证"""
        # 未设密码：免认证
        assert client.get("/api/webui/debug").status_code == 200
        auth.set_password("hello123")
        key = auth.compute_debug_key("hello123")
        # 无头 → 401
        assert client.get("/api/webui/debug").status_code == 401
        # 错误 key → 401
        assert client.get("/api/webui/debug", headers={auth.DEBUG_HEADER: "bad"}).status_code == 401
        # 正确 key → 调试接口 200
        h = {auth.DEBUG_HEADER: key}
        r = client.get("/api/webui/debug", headers=h)
        assert r.status_code == 200
        assert "X-Peng-Debug" in r.json()["auth"]["header"]
        assert client.post("/api/webui/debug-eval", json={"code": "result=1+1"}, headers=h).status_code == 200
        # 正确 key 但非调试路径 → 401（最小权限）
        assert client.get("/api/data", headers=h).status_code == 401
        # debug key 不能用于登录
        r = client.post("/api/auth/login", json={"password": key})
        assert r.status_code == 401
        # debug key 不能当 cookie 会话
        assert not auth.verify_session_token(key)
        # 改密后旧 debug key 失效
        auth.set_password("newpass99")
        assert client.get("/api/webui/debug", headers=h).status_code == 401
        assert client.get("/api/webui/debug", headers={auth.DEBUG_HEADER: auth.compute_debug_key("newpass99")}).status_code == 200


# ===========================================================================
# 真实路径解析（不 mock，防止 get_path 键名错误）
# ===========================================================================
@pytest.mark.keep_cwd
class TestRealPathResolution:
    def test_auth_file_resolves_under_data_dir(self):
        """_auth_file_path 必须能通过真实的 get_path 解析到 data/ 目录"""
        from peng.config import get_path

        p = auth._auth_file_path()
        assert p.name == auth.AUTH_FILE_NAME
        assert p.parent == Path(get_path("data"))


# ===========================================================================
# fly 命令辅助
# ===========================================================================
class TestFlyHelpers:
    def test_setup_password_with_explicit_value(self, auth_file: Path, capsys):
        from peng.ui.fly import _setup_webui_password

        assert _setup_webui_password(password="abcd1234") is True
        assert auth.is_password_set()
        # 已设置且非 reset → 跳过
        assert _setup_webui_password(password="zzzz9999") is True
        assert auth.verify_password("abcd1234", auth.get_password_hash())
        # reset 覆盖
        assert _setup_webui_password(password="zzzz9999", reset=True) is True
        assert auth.verify_password("zzzz9999", auth.get_password_hash())

    def test_setup_password_skip(self, auth_file: Path):
        from peng.ui.fly import _setup_webui_password

        assert _setup_webui_password(skip=True) is False
        assert not auth.is_password_set()

    def test_generate_random_password(self):
        from peng.ui.fly import _generate_random_password

        pw = _generate_random_password()
        assert len(pw) == 12 and pw.isalnum()
        assert not set(pw) & set("0O1lI")
