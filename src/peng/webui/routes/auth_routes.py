"""
WebUI 认证路由（单密码模式）

- GET  /api/auth/status   是否已设置密码 / 是否已登录 / 限速状态
- POST /api/auth/login    校验密码，成功则下发会话 cookie（限速：3秒1次，每日10次）
- POST /api/auth/logout   清除会话 cookie
- POST /api/auth/password 修改密码（需已登录或内部凭证），旧会话立即失效
- GET  /login             登录页
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from peng.webui import auth

logger = logging.getLogger(__name__)

router = APIRouter()
# 根路径路由（/login 页面）：server.py 以无前缀方式注册
root_router = APIRouter()


class LoginRequest(BaseModel):
    password: str


class PasswordRequest(BaseModel):
    new_password: str
    old_password: str | None = None


def _login_page(request: Request, error: str = "", status_code: int = 200) -> HTMLResponse:
    import time

    from peng.webui.routes.pages import template_env

    template = template_env.get_template("login.html")
    html = template.render(
        request=request,
        agent_name=request.app.state.agent_name,
        error=error,
        cache_v=int(time.time()),
        year=time.strftime("%Y"),
    )
    response = HTMLResponse(content=html, status_code=status_code)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


def _set_session_cookie(response: JSONResponse, token: str) -> None:
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=auth.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )


def _authenticated(request: Request) -> bool:
    """请求是否已认证（含本机回环免密）"""
    client = request.client.host if request.client else None
    return auth.is_authenticated(request.cookies, request.headers, client_host=client)


@root_router.get("/login", response_class=HTMLResponse, response_model=None)
async def login_page(request: Request) -> HTMLResponse:
    """登录页"""
    if not auth.is_password_set():
        # 未设置密码：无需登录，直接进主页
        return HTMLResponse(status_code=302, headers={"Location": "/"})
    if _authenticated(request):
        return HTMLResponse(status_code=302, headers={"Location": "/"})
    return _login_page(request)


@router.get("/auth/status")
async def auth_status(request: Request) -> dict:
    """认证状态（无需登录）"""
    failed, limit, retry_after = auth.get_login_failure_state()
    return {
        "password_set": auth.is_password_set(),
        "authenticated": _authenticated(request),
        "login_failures": failed,
        "login_limit": limit,
        "retry_after": retry_after,
    }


@router.post("/auth/login")
async def login(request: Request, body: LoginRequest) -> JSONResponse:
    """
    密码登录。

    限速：两次尝试间隔 ≥3 秒，每日最多 10 次错误。
    """
    if not auth.is_password_set():
        return JSONResponse({"ok": True, "message": "未设置密码"}, status_code=200)
    if _authenticated(request):
        return JSONResponse({"ok": True, "message": "已登录"}, status_code=200)

    try:
        ok = auth.check_password_and_rate_limit(body.password)
    except auth.LoginThrottled as e:
        return JSONResponse(
            {"ok": False, "error": str(e), "retry_after": round(e.retry_after, 1)},
            status_code=429,
            headers={"Retry-After": str(int(e.retry_after) + 1)},
        )
    except auth.LoginLimitExceeded as e:
        return JSONResponse(
            {
                "ok": False,
                "error": str(e),
                "login_failures": e.failed,
                "login_limit": e.limit,
            },
            status_code=429,
        )

    if not ok:
        failed, limit, _ = auth.get_login_failure_state()
        return JSONResponse(
            {
                "ok": False,
                "error": "密码错误",
                "login_failures": failed,
                "login_limit": limit,
            },
            status_code=401,
        )

    token = auth.create_session_token()
    resp = JSONResponse({"ok": True})
    _set_session_cookie(resp, token)
    logger.info("🔐 WebUI 登录成功")
    return resp


@router.post("/auth/logout")
async def logout(request: Request) -> JSONResponse:
    """退出登录：服务端撤销当前会话 token + 清除浏览器 cookie"""
    auth.revoke_session_token(request.cookies.get(auth.COOKIE_NAME))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=auth.COOKIE_NAME, path="/")
    return resp


@router.post("/auth/password")
async def change_password(request: Request, body: PasswordRequest) -> JSONResponse:
    """
    修改密码（需已登录会话或内部凭证）。

    修改成功后轮换会话密钥：所有旧 cookie 立即失效，本请求重新下发新 cookie。
    """
    if not _authenticated(request):
        return JSONResponse({"ok": False, "error": "未认证"}, status_code=401)

    # 已登录会话修改时要求提供旧密码，防止他人借用已解锁的浏览器改密
    if not auth.verify_internal_secret(request.headers.get(auth.INTERNAL_HEADER)):
        if not body.old_password or not auth.verify_password(body.old_password, auth.get_password_hash()):
            return JSONResponse({"ok": False, "error": "原密码错误"}, status_code=401)

    if len(body.new_password) < auth.MIN_PASSWORD_LENGTH:
        return JSONResponse(
            {"ok": False, "error": f"新密码长度至少 {auth.MIN_PASSWORD_LENGTH} 位"},
            status_code=400,
        )
    auth.set_password(body.new_password)
    resp = JSONResponse({"ok": True, "message": "密码已更新，请使用新密码重新登录"})
    if not auth.verify_internal_secret(request.headers.get(auth.INTERNAL_HEADER)):
        resp.delete_cookie(key=auth.COOKIE_NAME, path="/")
    return resp
