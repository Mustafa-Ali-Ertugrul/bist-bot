/* BIST Bot – Login / Registration page logic (CSP-safe, no inline handlers) */
(function () {
  'use strict';

  // ── Auth mode switching ──
  function switchAuthMode(mode) {
    var loginForm = document.getElementById('auth-form-standard');
    var registerForm = document.getElementById('auth-form-register');
    var tabLogin = document.getElementById('tab-login');
    var tabRegister = document.getElementById('tab-register');
    var desc = document.getElementById('auth-context-desc');
    var activeCls = ['text-on-primary', 'bg-primary-container', 'font-semibold', 'shadow-[0_0_12px_rgba(16,185,129,0.3)]'];
    var idleCls = ['text-on-surface-variant'];
    if (mode === 'register') {
      loginForm.classList.add('hidden');
      registerForm.classList.remove('hidden');
      registerForm.classList.add('flex');
      tabLogin.classList.remove(...activeCls);
      tabLogin.classList.add(...idleCls);
      tabRegister.classList.add(...activeCls);
      tabRegister.classList.remove(...idleCls);
      if (desc) desc.textContent = 'E-postanızla kaydolun, 24 saat ücretsiz deneme hemen başlasın.';
    } else {
      registerForm.classList.add('hidden');
      registerForm.classList.remove('flex');
      loginForm.classList.remove('hidden');
      tabRegister.classList.remove(...activeCls);
      tabRegister.classList.add(...idleCls);
      tabLogin.classList.add(...activeCls);
      tabLogin.classList.remove(...idleCls);
      if (desc) desc.textContent = 'Tanımlı lisanslı operatör bilgilerinizle giriş yapın ve piyasa botlarını yönetin.';
    }
  }

  // ── Password visibility toggles ──
  function togglePasswordVisibility() {
    var passInput = document.getElementById('operator-password');
    var passIcon = document.getElementById('pass-icon');
    if (passInput.type === 'password') {
      passInput.type = 'text';
      passIcon.innerText = 'visibility_off';
    } else {
      passInput.type = 'password';
      passIcon.innerText = 'visibility';
    }
  }

  function toggleRegPasswordVisibility() {
    var passInput = document.getElementById('register-password');
    var passIcon = document.getElementById('reg-pass-icon');
    if (passInput.type === 'password') {
      passInput.type = 'text';
      passIcon.innerText = 'visibility_off';
    } else {
      passInput.type = 'password';
      passIcon.innerText = 'visibility';
    }
  }

  // ── Session establishment ──
  function establishSession(token) {
    return fetch('/api/auth/session', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token }
    }).then(function (res) {
      if (!res.ok) return null;
      return res.json().then(function (data) {
        return data.redirect_to || '/ui/screener';
      });
    }).catch(function () { return null; });
  }

  // ── Error display (XSS defence-in-depth) ──
  function showLoginError(msg, formId) {
    var form = document.getElementById(formId || 'auth-form-standard');
    var err = form.querySelector('#login-error-msg, #register-error-msg');
    if (!err) {
      err = document.createElement('div');
      err.id = formId === 'auth-form-register' ? 'register-error-msg' : 'login-error-msg';
      err.className = 'p-space-xs rounded-lg bg-error-container/30 border border-error/40 text-error font-body-sm text-body-sm flex items-center gap-space-xs';
      form.insertBefore(err, form.querySelector('button[type="submit"]'));
    }
    var safeMsg = String(msg).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
    err.innerHTML = '<span class="material-symbols-outlined text-[18px]">error</span><span>' + safeMsg + '</span>';
  }

  // ── Login handler ──
  function handleLogin(e) {
    e.preventDefault();
    var btn = document.getElementById('submit-btn');
    var email = document.getElementById('operator-email').value.trim();
    var password = document.getElementById('operator-password').value;
    var errDiv = document.getElementById('login-error-msg');
    if (errDiv) errDiv.remove();

    var originalContent = btn.innerHTML;
    btn.innerHTML = '<span class="material-symbols-outlined animate-spin text-[20px]">sync</span><span>Yetkilendiriliyor...</span>';
    btn.disabled = true;

    fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: email, password: password })
    }).then(function (res) {
      return res.json().then(function (data) {
        if (res.ok && data.status === 'ok') {
          localStorage.setItem('bistbot_token', data.access_token);
          localStorage.setItem('bistbot_email', email);
          var rememberBox = document.getElementById('remember-device');
          try {
            if (rememberBox && rememberBox.checked) {
              localStorage.setItem('bistbot_remember_email', email);
            } else {
              localStorage.removeItem('bistbot_remember_email');
            }
          } catch (_) { /* storage blocked */ }
          btn.innerHTML = '<span class="material-symbols-outlined text-[20px]">check_circle</span><span>Bağlantı Kuruldu</span>';
          establishSession(data.access_token).then(function (target) {
            if (!target) {
              btn.innerHTML = originalContent;
              btn.disabled = false;
              showLoginError('Oturum başlatılamadı. Lütfen tekrar deneyin.');
              return;
            }
            setTimeout(function () { window.location.href = target; }, 300);
          });
        } else {
          btn.innerHTML = originalContent;
          btn.disabled = false;
          showLoginError(data.message || 'Geçersiz kurumsal kimlik bilgileri.');
        }
      });
    }).catch(function (err) {
      btn.innerHTML = originalContent;
      btn.disabled = false;
      showLoginError('API sunucusuna erişilemedi: ' + err.message);
    });
  }

  // ── Registration handler ──
  function handleRegister(e) {
    e.preventDefault();
    var btn = document.getElementById('register-btn');
    var email = document.getElementById('register-email').value.trim();
    var password = document.getElementById('register-password').value;
    var confirm = document.getElementById('register-password-confirm').value;
    var acceptBox = document.getElementById('register-accept');
    var oldErr = document.getElementById('register-error-msg');
    if (oldErr) oldErr.remove();

    if (password !== confirm) {
      showLoginError('Şifreler eşleşmiyor.', 'auth-form-register');
      return;
    }
    if (password.length < 12) {
      showLoginError('Şifre en az 12 karakter olmalı.', 'auth-form-register');
      return;
    }

    var originalContent = btn.innerHTML;
    btn.innerHTML = '<span class="material-symbols-outlined animate-spin text-[20px]">sync</span><span>Hesap Oluşturuluyor...</span>';
    btn.disabled = true;

    fetch('/api/auth/register', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        email: email,
        password: password,
        accept_terms: !!(acceptBox && acceptBox.checked)
      })
    }).then(function (res) {
      return res.json().then(function (data) {
        if (res.ok && data.status === 'ok') {
          localStorage.setItem('bistbot_token', data.access_token);
          localStorage.setItem('bistbot_email', email);
          btn.innerHTML = '<span class="material-symbols-outlined text-[20px]">check_circle</span><span>Deneme Başlatıldı</span>';
          establishSession(data.access_token).then(function (target) {
            if (!target) {
              btn.innerHTML = originalContent;
              btn.disabled = false;
              showLoginError('Oturum başlatılamadı. Lütfen tekrar deneyin.', 'auth-form-register');
              return;
            }
            setTimeout(function () { window.location.href = target; }, 300);
          });
        } else {
          btn.innerHTML = originalContent;
          btn.disabled = false;
          showLoginError(data.message || 'Kayıt oluşturulamadı.', 'auth-form-register');
        }
      });
    }).catch(function (err) {
      btn.innerHTML = originalContent;
      btn.disabled = false;
      showLoginError('API sunucusuna erişilemedi: ' + err.message, 'auth-form-register');
    });
  }

  // ── Event delegation (CSP-safe: no inline onclick/onsubmit needed) ──
  document.addEventListener('DOMContentLoaded', function () {
    // Prefill the e-mail when the operator opted in on this device.
    try {
      var remembered = localStorage.getItem('bistbot_remember_email');
      var emailInput = document.getElementById('operator-email');
      if (remembered && emailInput && !emailInput.value) emailInput.value = remembered;
    } catch (_) { /* storage blocked */ }

    // Delegate all data-action clicks
    document.addEventListener('click', function (e) {
      var action = e.target.closest('[data-action]');
      if (!action) return;
      var act = action.getAttribute('data-action');
      if (act === 'switch-login') { switchAuthMode('login'); return; }
      if (act === 'switch-register') { switchAuthMode('register'); return; }
      if (act === 'toggle-pass') { togglePasswordVisibility(); return; }
      if (act === 'toggle-reg-pass') { toggleRegPasswordVisibility(); return; }
      if (act === 'password-reset') {
        e.preventDefault();
        // There is no self-service reset API yet; state that instead of
        // claiming an e-mail was sent.
        showLoginError('Otomatik şifre sıfırlama henüz yok. Lütfen yöneticinizle iletişime geçin.');
        return;
      }
    });

    // Delegate form submissions
    document.addEventListener('submit', function (e) {
      var action = e.target.closest('[data-action]');
      if (!action) return;
      var act = action.getAttribute('data-action');
      if (act === 'login-form') { handleLogin(e); return; }
      if (act === 'register-form') { handleRegister(e); return; }
    });
  });
})();
