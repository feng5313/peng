// ==================== WebUI 密码认证（事务#4517） ====================
// 密码正确后浏览器持有会话 cookie，后续访问免输入；
// 会话失效（服务端改密 / cookie 过期）时 API 返回 401，WebSocket 以 4401 关闭，
// 本模块统一拦截并跳转到登录页。

/**
 * 跳转到登录页（带 next 参数，登录成功后回到当前页面）
 */
function redirectToLogin() {
  if (window.__pengRedirectingToLogin) return;
  window.__pengRedirectingToLogin = true;
  try { sessionStorage.setItem('peng-auth-lost', String(Date.now())); } catch (e) {}
  const next = window.location.pathname + window.location.search;
  window.location.href = '/login?next=' + encodeURIComponent(next);
}

/**
 * WebSocket 关码是否表示未认证（服务端 _ws_auth_ok 以 4401 关闭）
 */
function isAuthCloseCode(code) {
  return code === 4401;
}

/**
 * 处理 WebSocket 收到的消息：若为 auth_required 则跳转登录页并返回 true
 */
function handleAuthMessage(data) {
  if (data && data.type === 'auth_required') {
    redirectToLogin();
    return true;
  }
  return false;
}

/**
 * 处理 WebSocket 关闭事件：若为未认证则跳转登录页并返回 true（调用方应停止重连）
 */
function handleAuthClose(event) {
  if (event && isAuthCloseCode(event.code)) {
    redirectToLogin();
    return true;
  }
  return false;
}

// 🔐 全局 fetch 拦截：/api/* 返回 401 → 跳转登录页（登录接口本身除外）
(function installFetchAuthGuard() {
  const originalFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const response = await originalFetch(input, init);
    try {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      if (response.status === 401 && url.indexOf('/api/') !== -1 && url.indexOf('/api/auth/') === -1) {
        redirectToLogin();
      }
    } catch (e) {}
    return response;
  };
})();
