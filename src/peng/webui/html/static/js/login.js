/**
 * {{ agent_name }} 登录页面 JavaScript（事务#4517：单密码模式）
 *
 * 功能：
 * - 密码显示/隐藏切换
 * - 提交到 /api/auth/login（成功后服务端下发会话 cookie，下次免输入）
 * - 限速提示：两次尝试间隔 ≥3 秒（按钮倒计时），每日最多 10 次错误
 * - 登录成功后跳回 next 参数指定的页面（默认 /）
 */

// ==================== 初始化 ====================

document.addEventListener('DOMContentLoaded', () => {
    initTheme();
    initPasswordToggle();
    initLoginForm();
    checkStatus();
    updateCountdownLabel();
});

// ==================== 主题管理 ====================

function initTheme() {
    const savedTheme = localStorage.getItem('peng-theme') || 'dark';
    document.body.className = savedTheme === 'dark' ? 'dark-theme' : 'light-theme';
}

// ==================== 密码显示/隐藏 ====================

function initPasswordToggle() {
    const toggleBtn = document.getElementById('password-toggle');
    const passwordInput = document.getElementById('password');

    if (toggleBtn && passwordInput) {
        toggleBtn.addEventListener('click', () => {
            const isPassword = passwordInput.type === 'password';
            passwordInput.type = isPassword ? 'text' : 'password';
            toggleBtn.textContent = isPassword ? '🙈' : '👁️';
            toggleBtn.title = isPassword ? '隐藏密码' : '显示密码';
        });
    }
}

// ==================== 登录表单处理 ====================

// 限速状态（由 /api/auth/status 与登录响应同步）
let _retryNotBefore = 0;   // 时间戳（ms）：此前不允许再次提交
let _blockedToday = false; // 今日错误次数已达上限

function initLoginForm() {
    const form = document.getElementById('login-form');
    const loginBtn = document.getElementById('login-btn');
    const errorDiv = document.getElementById('login-error');
    const infoDiv = document.getElementById('login-info');
    const passwordInput = document.getElementById('password');

    if (!form) return;

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        hideEl(infoDiv);

        if (_blockedToday) {
            showError(errorDiv, `今日密码错误已达上限，请明天再试或在服务器上执行 bin/fly password --reset 重置`);
            return;
        }
        const now = Date.now();
        if (now < _retryNotBefore) {
            showError(errorDiv, `尝试过于频繁，请在 ${Math.ceil((_retryNotBefore - now) / 1000)} 秒后重试`);
            return;
        }

        const password = passwordInput.value;
        if (!password) {
            showError(errorDiv, '请输入访问密码');
            return;
        }

        setLoading(true, loginBtn);
        hideEl(errorDiv);

        try {
            const response = await fetch('/api/auth/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                credentials: 'same-origin',
                body: JSON.stringify({ password })
            });

            let data = {};
            try { data = await response.json(); } catch (e) {}

            if (response.ok && data.ok) {
                showInfo(infoDiv, '✅ 密码正确，正在进入...');
                const next = getNextParam();
                // 下次访问免输入：会话 cookie 由服务端 Set-Cookie 下发（HttpOnly，30天）
                setTimeout(() => { window.location.href = next; }, 200);
                return;
            }

            // 限速（429）：两次尝试间隔 <3 秒
            if (response.status === 429) {
                if (data.retry_after) {
                    _retryNotBefore = Date.now() + data.retry_after * 1000;
                    showError(errorDiv, data.error || `尝试过于频繁，请稍后重试`);
                    startCountdown();
                } else {
                    // 每日上限
                    _blockedToday = true;
                    showError(errorDiv, data.error || '今日密码错误次数已达上限，请明天再试');
                }
                setLoading(false, loginBtn);
                return;
            }

            // 密码错误（401）：服务端已记录失败次数；下一次尝试需等 3 秒
            _retryNotBefore = Date.now() + 3000;
            const failed = data.login_failures;
            const limit = data.login_limit;
            const counter = (typeof failed === 'number' && typeof limit === 'number')
                ? `（今日已错误 ${failed}/${limit} 次）` : '';
            showError(errorDiv, `❌ ${data.error || '密码错误'}${counter}`);
            if (typeof failed === 'number' && typeof limit === 'number' && failed >= limit) {
                _blockedToday = true;
            }
            passwordInput.select();
            startCountdown();
        } catch (err) {
            showError(errorDiv, '网络错误，无法连接服务器');
        } finally {
            setLoading(false, loginBtn);
        }
    });
}

// ==================== 状态检查 ====================

async function checkStatus() {
    try {
        const response = await fetch('/api/auth/status', { credentials: 'same-origin' });
        if (!response.ok) return;
        const data = await response.json();
        if (!data.password_set || data.authenticated) {
            // 未设密码或已登录：直接进入主页
            window.location.href = getNextParam();
            return;
        }
        if (data.login_failures >= data.login_limit) {
            _blockedToday = true;
            showError(document.getElementById('login-error'),
                `今日密码错误已达 ${data.login_limit} 次，请明天再试或在服务器上执行 bin/fly password --reset 重置`);
        } else if (data.retry_after > 0) {
            _retryNotBefore = Date.now() + data.retry_after * 1000;
        }
    } catch (e) {}
}

function getNextParam() {
    const params = new URLSearchParams(window.location.search);
    const next = params.get('next');
    // 只允许站内相对路径，防开放重定向
    if (next && next.startsWith('/') && !next.startsWith('//') && !next.startsWith('/login')) {
        return next;
    }
    return '/';
}

// ==================== 倒计时 ====================

let _countdownTimer = null;

function startCountdown() {
    if (_countdownTimer) return;
    _countdownTimer = setInterval(updateCountdownLabel, 200);
}

function updateCountdownLabel() {
    const loginBtn = document.getElementById('login-btn');
    const btnText = loginBtn ? loginBtn.querySelector('.btn-text') : null;
    if (!btnText) return;
    const remain = Math.ceil((_retryNotBefore - Date.now()) / 1000);
    if (remain > 0) {
        loginBtn.disabled = true;
        btnText.textContent = `${remain} 秒后可重试`;
    } else {
        loginBtn.disabled = false;
        btnText.textContent = '进入';
        if (_countdownTimer) {
            clearInterval(_countdownTimer);
            _countdownTimer = null;
        }
    }
}

// ==================== UI 辅助 ====================

function setLoading(loading, loginBtn) {
    const btnText = loginBtn.querySelector('.btn-text');
    const btnLoading = loginBtn.querySelector('.btn-loading');
    if (loading) {
        loginBtn.disabled = true;
        if (btnText) btnText.style.display = 'none';
        if (btnLoading) btnLoading.style.display = 'flex';
    } else {
        loginBtn.disabled = false;
        if (btnText) btnText.style.display = '';
        if (btnLoading) btnLoading.style.display = 'none';
        updateCountdownLabel();
    }
}

function showError(errorDiv, message) {
    if (!errorDiv) return;
    errorDiv.textContent = message;
    errorDiv.style.display = 'block';
}

function showInfo(infoDiv, message) {
    if (!infoDiv) return;
    infoDiv.textContent = message;
    infoDiv.style.display = 'block';
}

function hideEl(el) {
    if (el) el.style.display = 'none';
}
