/**
 * Bist-Bot Interactive UI Application Script
 * Provides complete interactivity for all buttons, links, modals, and API calls.
 */

(function () {
  'use strict';

  // -------------------------------------------------------------------------
  // Global API guard: expired subscriptions bounce to /ui/billing.
  // Server is authoritative (402 + sub_expired); this is UX only.
  // -------------------------------------------------------------------------
  const _nativeFetch = window.fetch.bind(window);
  const _SUB_SAFE_PREFIXES = ['/api/me/subscription', '/api/billing/', '/api/auth/'];
  window.fetch = async function (input, init) {
    const response = await _nativeFetch(input, init);
    try {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      const onBillingPage = window.location.pathname === '/ui/billing';
      if (
        response.status === 402 &&
        typeof url === 'string' && url.indexOf('/api/') !== -1 &&
        !_SUB_SAFE_PREFIXES.some(p => url.indexOf(p) !== -1) &&
        !onBillingPage
      ) {
        const data = await response.clone().json().catch(() => null);
        if (data && data.code === 'sub_expired') {
          window.location.replace('/ui/billing');
        }
      }
    } catch (e) { /* never break the original call */ }
    return response;
  };

  // -------------------------------------------------------------------------
  // Subscription countdown badge (visual only — server gate is authoritative)
  // -------------------------------------------------------------------------
  function formatRemaining(totalSeconds) {
    const s = Math.max(0, Math.floor(totalSeconds || 0));
    const days = Math.floor(s / 86400);
    const hours = Math.floor((s % 86400) / 3600);
    const mins = Math.floor((s % 3600) / 60);
    if (days > 0) return hours > 0 ? `${days}g ${hours}s` : `${days}g`;
    if (hours > 0) return `${hours}s ${mins}d`;
    return `${mins}d`;
  }

  // The dashboard route is admin-only (non-admins are redirected to /ui/beta),
  // so hide the entry point instead of sending subscribers into a dead end.
  function applyRoleAwareNav(role) {
    if (String(role || '').toLowerCase() === 'admin') return;
    document.querySelectorAll('a[href="/ui/dashboard"]').forEach(link => {
      const item = link.closest('li') || link;
      item.style.display = 'none';
    });
    const brand = document.querySelector('.bb-topbar-brand') || document.querySelector('header .font-headline-md');
    if (brand) brand.dataset.href = '/ui/screener';
  }

  async function updateSubscriptionBadge() {
    const badge = document.getElementById('sub-countdown-badge');
    if (!badge) return;
    try {
      const token = localStorage.getItem('bistbot_token');
      if (!token) return;
      const res = await _nativeFetch('/api/me/subscription', {
        headers: { 'Authorization': 'Bearer ' + token }
      });
      if (!res.ok) return;
      const data = await res.json();
      applyRoleAwareNav(data.role);
      const labels = { trial: 'Deneme', pro: 'Pro', pro_plus: 'Pro+' };
      const label = labels[data.plan] || 'Deneme';
      badge.classList.remove('hidden');
      if (data.status === 'active') {
        badge.textContent = `${label} • ${formatRemaining(data.remaining_seconds)}`;
        const urgent = (data.remaining_seconds || 0) < 21600;
        badge.classList.toggle('text-error', urgent);
      } else {
        badge.textContent = 'Süresi doldu';
        badge.classList.add('text-error');
      }
    } catch (e) { /* badge stays hidden on failure */ }
  }

  // -------------------------------------------------------------------------
  // Global Toast Notifications
  // -------------------------------------------------------------------------
  function showToast(message, type = 'info', duration = 3500) {
    let container = document.getElementById('bb-toast-container');
    if (!container) {
      container = document.createElement('div');
      container.id = 'bb-toast-container';
      container.className = 'fixed top-20 right-6 z-[9999] flex flex-col gap-2 pointer-events-none';
      document.body.appendChild(container);
    }

    const toast = document.createElement('div');
    const colors = {
      success: 'bg-surface-container-high border-primary text-primary',
      error: 'bg-surface-container-high border-error text-error',
      info: 'bg-surface-container-high border-secondary text-secondary',
      warning: 'bg-surface-container-high border-[#ffb74d] text-[#ffb74d]'
    };
    const icons = {
      success: 'check_circle',
      error: 'error',
      info: 'info',
      warning: 'warning'
    };

    const colorClass = colors[type] || colors.info;
    const iconName = icons[type] || 'info';

    toast.className = `pointer-events-auto flex items-center gap-3 px-4 py-3 rounded-xl border shadow-2xl backdrop-blur-xl transition-all duration-300 transform translate-x-12 opacity-0 font-body-md text-body-md ${colorClass}`;
    toast.innerHTML = `
      <span class="material-symbols-outlined text-[20px]">${iconName}</span>
      <span class="text-on-surface font-medium">${message}</span>
    `;

    container.appendChild(toast);
    requestAnimationFrame(() => {
      toast.classList.remove('translate-x-12', 'opacity-0');
    });

    setTimeout(() => {
      toast.classList.add('translate-x-12', 'opacity-0');
      setTimeout(() => toast.remove(), 300);
    }, duration);
  }

  // -------------------------------------------------------------------------
  // Auth Gate: unauthenticated visitors always land on /login
  // -------------------------------------------------------------------------
  async function ensureSession(token) {
    // Confirm a usable session AND the UI cookie before any navigation.
    // Returns the server-chosen product target, or false without navigating,
    // so a stale token can never ping-pong between /login and a gated page
    // (and burn rate limits).
    try {
      const verify = await fetch('/api/auth/verify', {
        headers: { 'Authorization': 'Bearer ' + token }
      });
      if (!verify.ok) return false;
      const session = await fetch('/api/auth/session', {
        method: 'POST',
        headers: { 'Authorization': 'Bearer ' + token }
      });
      if (!session.ok) return false;
      const data = await session.json();
      return data.redirect_to || '/ui/screener';
    } catch (err) {
      return false;
    }
  }

  async function enforceAuth() {
    const path = window.location.pathname;
    const onLoginPage = path === '/login' || path === '/' || path === '/ui';
    const token = localStorage.getItem('bistbot_token');

    if (!token && !onLoginPage) {
      window.location.replace('/login');
      return false;
    }
    if (token && onLoginPage) {
      const target = await ensureSession(token);
      if (target) {
        window.location.replace(target);
        return false;
      }
      localStorage.removeItem('bistbot_token');
      localStorage.removeItem('bistbot_email');
      return true; // stay on the login page
    }
    return true;
  }

  // -------------------------------------------------------------------------
  // Topbar Global Handlers
  // -------------------------------------------------------------------------
  function initTopbar() {
    // Refresh button
    document.querySelectorAll('button[title="Yenile"]').forEach(btn => {
      btn.onclick = () => {
        showToast('Piyasa ve terminal verileri güncelleniyor...', 'info', 1500);
        setTimeout(() => window.location.reload(), 600);
      };
    });

    // Notifications button
    document.querySelectorAll('button[title="Bildirimler"]').forEach(btn => {
      btn.onclick = () => {
        showToast('Aktif Sistem Bildirimi: BIST 100 tarama motoru 100 hissede devrede. Hata yok.', 'success', 4000);
      };
    });

    // Logout button (revokes server HttpOnly cookie + Bearer JTI + clears localStorage)
    document.querySelectorAll('button[title="Çıkış"]').forEach(btn => {
      btn.onclick = async () => {
        try {
          await fetch('/api/auth/logout', { method: 'POST', headers: getAuthHeaders() });
        } catch (e) { /* ignore network error on logout */ }
        localStorage.removeItem('bistbot_token');
        localStorage.removeItem('bistbot_email');
        showToast('Oturum kapatıldı. Yönlendiriliyorsunuz...', 'info', 1500);
        setTimeout(() => window.location.href = '/login', 400);
      };
    });

    // Brand click redirects to dashboard (admin) or screener (subscribers).
    const brand = document.querySelector('.bb-topbar-brand') || document.querySelector('header .font-headline-md');
    if (brand) {
      brand.style.cursor = 'pointer';
      brand.onclick = () => window.location.href = brand.dataset.href || '/ui/dashboard';
    }

    // Show the logged-in operator email instead of the template placeholder.
    const storedEmail = localStorage.getItem('bistbot_email');
    if (storedEmail) {
      document.querySelectorAll('header span').forEach(el => {
        if (el.children.length === 0 && el.textContent.includes('@')) {
          el.textContent = storedEmail;
        }
      });
    }
  }

  // -------------------------------------------------------------------------
  // Fix Floating Bottom Navigation Links
  // -------------------------------------------------------------------------
  function fixBottomNav() {
    const bottomNav = document.querySelector('nav.rounded-full.bg-surface-container-low\\/95') ||
                      document.querySelector('footer nav') ||
                      document.querySelector('div[data-testid="bottom-navigation"] nav');
    if (!bottomNav) return;

    const links = bottomNav.querySelectorAll('a');
    links.forEach(a => {
      const text = a.textContent.toUpperCase();
      if (text.includes('DASHBOARD')) a.href = '/ui/dashboard';
      else if (text.includes('SIGNALS')) a.href = '/ui/signals';
      else if (text.includes('ANALYSIS')) a.href = '/ui/analysis';
      else if (text.includes('SETTINGS')) a.href = '/ui/settings';
    });
  }

  function handleSessionExpired() {
    localStorage.removeItem('bistbot_token');
    localStorage.removeItem('bistbot_email');
    showToast('Oturum süresi doldu. Yeniden giriş yapın.', 'error', 3000);
    setTimeout(() => window.location.replace('/login'), 1200);
  }

  function getAuthHeaders(extra) {
    const token = localStorage.getItem('bistbot_token');
    const h = Object.assign({}, extra || {});
    if (token) h['Authorization'] = 'Bearer ' + token;
    return h;
  }

  // Returns the id of the user's first watchlist, creating one on demand.
  // Used by "İzle" / "İzleme Listeme Ekle" so those buttons persist state.
  async function ensureWatchlistId() {
    const headers = getAuthHeaders({ 'Content-Type': 'application/json' });
    const listRes = await fetch('/api/watchlists', { headers });
    if (!listRes.ok) return null;
    const data = await listRes.json();
    const lists = Array.isArray(data.watchlists) ? data.watchlists : [];
    if (lists.length) return lists[0].id;
    const createRes = await fetch('/api/watchlists', {
      method: 'POST',
      headers,
      body: JSON.stringify({ name: 'İzleme Listem' })
    });
    if (!createRes.ok) return null;
    const created = await createRes.json();
    return created.id ?? null;
  }

  async function addTickerToWatchlist(ticker) {
    const code = String(ticker || '').trim().replace(/\.IS$/i, '').toUpperCase();
    if (!code) return false;
    const listId = await ensureWatchlistId();
    if (!listId) return false;
    const res = await fetch(`/api/watchlists/${listId}/items`, {
      method: 'POST',
      headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ ticker: code })
    });
    return res.ok;
  }

  function hydrateAllBenchmarkDisplays(benchmarks) {
    if (!benchmarks) return;
    const updatePair = (baseKey, item) => {
      if (!item) return;
      ['benchmark-', 'header-'].forEach(prefix => {
        const vEl = document.getElementById(`${prefix}${baseKey}-val`);
        const cEl = document.getElementById(`${prefix}${baseKey}-chg`);
        if (vEl && Number.isFinite(Number(item.val))) {
          vEl.textContent = baseKey.includes('usd')
            ? Number(item.val).toFixed(2)
            : Number(item.val).toLocaleString('tr-TR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        }
        if (cEl && item.chg !== undefined && item.chg !== null) {
          const chg = Number(item.chg);
          const pos = chg >= 0;
          const color = pos ? 'text-primary' : 'text-error';
          const icon = pos ? 'arrow_drop_up' : 'arrow_drop_down';
          if (prefix === 'header-') {
            cEl.className = `font-label-code text-label-code ${color} flex items-center`;
            cEl.innerHTML = `<span class="material-symbols-outlined text-[14px]">${icon}</span>${pos ? '+' : ''}${chg.toFixed(2)}%`;
          } else {
            cEl.className = `font-metric-value text-metric-value ${color} flex items-center justify-end`;
            cEl.innerHTML = `<span class="material-symbols-outlined text-[16px]">${icon}</span> ${pos ? '+' : ''}${chg.toFixed(2)}%`;
          }
        }
      });
    };
    updatePair('xu100', benchmarks.XU100);
    updatePair('xu030', benchmarks.XU030);
    updatePair('usdtry', benchmarks.USDTRY);

    const volEl = document.getElementById('header-bist-vol');
    if (volEl && benchmarks.BIST_VOL) {
      volEl.textContent = benchmarks.BIST_VOL;
    }
  }

  async function fetchGlobalHeaderBenchmarks() {
    try {
      const res = await fetch('/api/stats', { headers: getAuthHeaders() });
      if (res.ok) {
        const d = await res.json();
        if (d && d.benchmarks) hydrateAllBenchmarkDisplays(d.benchmarks);
      }
    } catch (_) {}
  }

  // -------------------------------------------------------------------------
  // Dashboard Counters: hydrate from /api/stats, static HTML stays as fallback
  // -------------------------------------------------------------------------
  async function hydrateDashboardCounters() {
    const ids = ['stat-scanned', 'stat-actionable', 'stat-generated', 'stat-filtered'];
    if (!ids.some(id => document.getElementById(id))) return;

    const setText = (id, value) => {
      const el = document.getElementById(id);
      if (el && value !== null && value !== undefined) el.textContent = String(value);
    };
    const asCount = (value) => {
      const n = Math.floor(Number(value));
      return (Number.isFinite(n) && n >= 0) ? n : null;
    };

    try {
      const headers = getAuthHeaders();
      const res = await fetch('/api/stats?include_signals=1', { headers: headers });
      if (res.status === 401) {
        handleSessionExpired();
        return;
      }
      if (!res.ok) {
        console.warn(`[bistbot] /api/stats HTTP ${res.status}; static counters kept`);
        return;
      }
      const data = await res.json();
      const scan = (data && data.latest_scan) || {};
      const stats = (data && data.stats) || {};
      const total = asCount(scan.total_scanned);
      const generated = asCount(scan.signals_generated);
      const buy = asCount(scan.buy_signals);
      const sell = asCount(scan.sell_signals);
      let actionable = asCount(scan.actionable);
      if (actionable === null && buy !== null && sell !== null) actionable = buy + sell;

      if (total !== null) {
        setText('stat-scanned', total);
        setText('stat-scanned-sub', `${total}/${total} Sembol`);
        setText('scan-progress-summary', `${total}/${total} Tamamlandı`);
        setText('pipeline-scored', total);
      }
      setText('stat-actionable', actionable);
      setText('stat-generated', generated);
      if (actionable !== null) setText('pipeline-actionable', actionable);
      if (total !== null && generated !== null && total >= generated) {
        const filtered = total - generated;
        setText('stat-filtered', filtered);
        setText('stat-filtered-sub', `%${Math.round((filtered / total) * 100)} Red Oranı`);
        setText('pipeline-filtered', filtered);
      }
      if (generated !== null) {
        setText('btn-tab-all', `Tüm Sinyaller (${generated})`);
        setText('stat-total', `${generated} sinyal`);
      }
      if (buy !== null) setText('btn-tab-buy', `Alış Sinyalleri (${buy})`);
      if (sell !== null) setText('btn-tab-sell', `Satış Sinyalleri (${sell})`);


      // Hydrate Market Breadth (Average RSI, Volume Ratio, Actionable Tickers)
      const breadth = (data && data.breadth) || {};
      const hasAvgRsi = breadth.avg_rsi !== undefined && breadth.avg_rsi !== null;
      setText('macro-avg-rsi', hasAvgRsi ? Number(breadth.avg_rsi).toFixed(1) : '—');
      if (breadth.rsi_status) {
        const rsiEl = document.getElementById('macro-rsi-status');
        if (rsiEl) rsiEl.innerHTML = `<span class="material-symbols-outlined text-[14px]">trending_up</span> ${escapeHtml(breadth.rsi_status)}`;
      }
      if (breadth.vol_ratio) setText('macro-vol-ratio', String(breadth.vol_ratio));
      if (breadth.actionable_summary) setText('stat-actionable-tickers', String(breadth.actionable_summary));

      // RSI distribution comes from the same signal batch; show dashes when the
      // batch carried no RSI values instead of an invented 3/76/21 split.
      const rsiSample = Number(breadth.rsi_sample_size) || 0;
      const rsiOversold = Number(breadth.rsi_oversold_count) || 0;
      const rsiNeutral = Number(breadth.rsi_neutral_count) || 0;
      const rsiOverbought = Number(breadth.rsi_overbought_count) || 0;
      setText('rsi-dist-sample', rsiSample > 0 ? `${rsiSample} Sinyal` : '— Sinyal');
      setText('rsi-dist-oversold', rsiSample > 0 ? rsiOversold : '—');
      setText('rsi-dist-neutral', rsiSample > 0 ? rsiNeutral : '—');
      setText('rsi-dist-overbought', rsiSample > 0 ? rsiOverbought : '—');
      if (rsiSample > 0) {
        const widthFor = (n) => (n / rsiSample) * 100;
        const bars = [
          ['rsi-dist-oversold-bar', rsiOversold],
          ['rsi-dist-neutral-bar', rsiNeutral],
          ['rsi-dist-overbought-bar', rsiOverbought]
        ];
        bars.forEach(([id, n]) => {
          const el = document.getElementById(id);
          if (el) el.style.width = widthFor(n).toFixed(1) + '%';
        });
      }

      // Hydrate Live Benchmarks (XU100, XU030, USD/TRY, BIST_VOL)
      const benchmarks = (data && data.benchmarks) || {};
      hydrateAllBenchmarkDisplays(benchmarks);

      // Embedded top-10 signals piggy-backed on stats: render table + radar
      // immediately so hydrateSignalTable can skip its own round trip.
      if (Array.isArray(data.top_signals) && renderDashboardSignals(data.top_signals)) {
        window.__dashSignalsEmbedded = true;
      }
    } catch (err) {
      console.warn('[bistbot] /api/stats unreachable; static counters kept', err);
    }
  }

  // -------------------------------------------------------------------------
  // Dashboard Opportunities Radar: render top 3 actionable/high-score signals
  // -------------------------------------------------------------------------
  function renderOpportunityCard(sig) {
    const symbol = escapeHtml(String(sig.ticker || '').replace(/\.IS$/i, ''));
    const pfx = symbol.slice(0, 3).toUpperCase();
    const sfx = symbol.slice(3, 5).toUpperCase() || symbol.slice(-2).toUpperCase();
    const kind = signalRowKind(sig.signal_type);
    const typeLabel = escapeHtml(String(sig.signal_type || '').replace(/^[^\p{L}\p{N}]+/u, ''));
    const accent = kind === 'sell' ? 'error' : (kind === 'buy' ? 'primary' : 'tertiary');
    const price = Number(sig.price);
    const score = Math.round(Number(sig.score));
    const reasons = Array.isArray(sig.reasons) ? sig.reasons : [];
    const reasonText = escapeHtml(reasons[0] || (kind === 'buy' ? 'Trend Onayı' : 'Momentum'));
    const conf = sig.confidence === 'confidence.high' ? 'Yüksek' : 'Orta';

    return (
      `<div class="group bg-surface-container-low hover:bg-surface-container p-space-md rounded-xl transition-all duration-200 shadow-md hover:shadow-xl flex flex-col sm:flex-row items-start sm:items-center justify-between gap-space-md">` +
      `<div class="flex items-center gap-space-md">` +
      `<div class="w-12 h-12 rounded-xl bg-surface-container-high flex flex-col items-center justify-center font-metric-value text-metric-value text-${accent} font-bold shadow-inner">` +
      `${escapeHtml(pfx)}<span class="font-label-caps text-[8px] text-outline">${escapeHtml(sfx)}</span></div>` +
      `<div><div class="flex items-center gap-space-xs">` +
      `<span class="font-headline-md text-headline-md text-on-surface font-extrabold">${symbol}</span>` +
      `<span class="inline-flex items-center px-space-xs py-space-3xs rounded-full bg-${accent}/10 text-${accent} font-label-caps text-label-caps uppercase">${typeLabel}</span></div>` +
      `<div class="flex items-center gap-space-xs font-label-code text-label-code text-outline mt-space-3xs">` +
      `<span class="material-symbols-outlined text-${accent} text-[14px]">auto_awesome</span>` +
      `<span>${reasonText} • Güven: <span class="text-${accent} font-bold">${conf}</span></span>` +
      `</div></div></div>` +
      `<div class="flex sm:flex-col items-baseline sm:items-end justify-between w-full sm:w-auto gap-space-xs">` +
      `<div class="font-metric-display text-metric-display text-on-surface font-bold">${Number.isFinite(price) ? 'TL' + price.toFixed(2) : '—'}</div>` +
      `<div class="flex items-center gap-space-xs">` +
      `<span class="font-label-caps text-label-caps px-space-2xs py-space-3xs rounded bg-surface-container-high text-${accent}">Skor: ${score > 0 ? '+' : ''}${score}</span>` +
      `</div></div></div>`
    );
  }

  async function hydrateOpportunitiesRadar(signals) {
    const container = document.getElementById('radarOpportunitiesContainer');
    if (!container || !signals || !signals.length) return;
    const sorted = [...signals].sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
    // One card per ticker: the same symbol can appear multiple times in the
    // latest signal batch and used to fill the radar with duplicates.
    const seen = new Set();
    const topSignals = [];
    for (const sig of sorted) {
      const key = String(sig.ticker || '').toUpperCase();
      if (!key || seen.has(key)) continue;
      seen.add(key);
      topSignals.push(sig);
      if (topSignals.length === 3) break;
    }
    container.innerHTML = topSignals.map(renderOpportunityCard).join('');
  }
  function escapeHtml(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function signalRowKind(typeText) {
    const upper = String(typeText || '').toLocaleUpperCase('tr-TR');
    if (upper.includes('SAT')) return 'sell';
    if (upper.includes('AL')) return 'buy';
    return 'hold';
  }

  function renderSignalRow(sig) {
    // NOTE: only utility classes already present in the prebuilt tailwind.css
    // may be used here (no runtime-generated bg-*/text-* variants).
    const kind = signalRowKind(sig.signal_type);
    const palette = kind === 'sell'
      ? { pill: 'bg-error/15 text-error', dot: 'bg-error', score: 'text-error',
          hover: 'group-hover:text-error' }
      : (kind === 'buy'
        ? { pill: 'bg-primary/15 text-primary', dot: 'bg-primary', score: 'text-primary',
            hover: 'group-hover:text-primary' }
        : { pill: 'bg-surface-container-highest text-on-surface-variant', dot: 'bg-outline',
            score: 'text-on-surface-variant', hover: 'group-hover:text-tertiary' });
    const symbol = escapeHtml(String(sig.ticker || '').replace(/\.IS$/i, ''));
    const typeLabel = escapeHtml(String(sig.signal_type || '').replace(/^[^\p{L}\p{N}]+/u, ''));
    const price = Number(sig.price);
    const lots = Math.floor(Number(sig.position_size));
    const score = Math.round(Number(sig.score));
    let time = '';
    try {
      time = new Date(sig.timestamp).toLocaleTimeString('tr-TR', {
        hour: '2-digit', minute: '2-digit', second: '2-digit',
        hour12: false, timeZone: 'Europe/Istanbul'
      });
    } catch (err) { time = ''; }
    const outcome = String(sig.outcome || 'PENDING').toUpperCase();
    const statusLabel = outcome === 'PENDING' ? 'Beklemede' : escapeHtml(sig.outcome);
    return (
      `<tr class="signal-row hover:bg-surface-container/60 transition-colors group" data-type="${kind}">` +
      `<td class="py-space-sm px-space-md font-label-code text-label-code text-tertiary font-bold">` +
      `<span class="${palette.hover} transition-colors">${symbol}</span></td>` +
      `<td class="py-space-sm px-space-md">` +
      `<span class="inline-flex items-center gap-space-2xs px-space-xs py-space-3xs rounded-full ${palette.pill} font-label-caps text-label-caps font-bold uppercase">` +
      `<span class="w-1.5 h-1.5 rounded-full ${palette.dot}"></span>${typeLabel}</span></td>` +
      `<td class="py-space-sm px-space-md font-metric-value text-metric-value text-on-surface font-semibold">` +
      `${Number.isFinite(price) ? 'TL' + price.toFixed(2) : '—'}</td>` +
      `<td class="py-space-sm px-space-md font-label-code text-label-code text-on-surface-variant">` +
      `${Number.isFinite(lots) ? lots.toLocaleString('en-US') : '—'}</td>` +
      `<td class="py-space-sm px-space-md">` +
      `<span class="font-metric-value text-metric-value ${palette.score} font-bold">` +
      `${Number.isFinite(score) ? (score > 0 ? '+' : '') + score : '—'}</span></td>` +
      `<td class="py-space-sm px-space-md">` +
      `<span class="inline-flex items-center gap-space-3xs text-outline font-label-code text-label-code">` +
      `<span class="w-1.5 h-1.5 rounded-full bg-outline"></span>${statusLabel}</span></td>` +
      `<td class="py-space-sm px-space-md text-right font-label-code text-label-code text-on-surface-variant">` +
      `${escapeHtml(time)}</td></tr>`
    );
  }

  function renderDashboardSignals(signals) {
    const tbody = document.getElementById('signalsTableBody');
    if (!tbody || !Array.isArray(signals) || !signals.length) return false;
    signals.sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
    tbody.innerHTML = signals.map(renderSignalRow).join('');
    hydrateOpportunitiesRadar(signals);
    return true;
  }

  async function hydrateSignalTable() {
    const tbody = document.getElementById('signalsTableBody');
    if (!tbody) return;
    if (window.__dashSignalsEmbedded) return;
    try {
      const headers = getAuthHeaders();
      const res = await fetch('/api/signals/history?limit=10&compact=1', { headers: headers });
      if (res.status === 401) {
        handleSessionExpired();
        return;
      }
      if (!res.ok) {
        console.warn(`[bistbot] /api/signals/history HTTP ${res.status}; static rows kept`);
        return;
      }
      const data = await res.json();
      const signals = Array.isArray(data.signals) ? data.signals : [];
      if (!renderDashboardSignals(signals)) {
        console.warn('[bistbot] signal history empty; static rows kept');
      }
    } catch (err) {
      console.warn('[bistbot] signal table hydration failed; static rows kept', err);
    }
  }

  // -------------------------------------------------------------------------
  // Dashboard Page Interactivity
  // -------------------------------------------------------------------------
  async function initDashboard() {
    // Sequential: counters response piggy-backs top-10 signals
    // (?include_signals=1), so the table usually needs no second trip.
    await hydrateDashboardCounters();
    await hydrateSignalTable();
    // Scan Trigger Button
    const scanBtn = document.getElementById('scanButton');
    if (scanBtn) {
      scanBtn.onclick = async function () {
        const scanIcon = document.getElementById('scanIcon') || scanBtn.querySelector('.material-symbols-outlined');
        const originalText = scanBtn.innerText;

        if (scanIcon) scanIcon.classList.add('animate-spin');
        scanBtn.disabled = true;
        showToast('BIST 100 tam kapsamlı piyasa taraması başlatıldı...', 'info', 3000);

        try {
          const token = localStorage.getItem('bistbot_token');
          const headers = { 'Content-Type': 'application/json' };
          if (token) headers['Authorization'] = `Bearer ${token}`;

          // Bearer header (not the HttpOnly UI cookie) authenticates this
          // POST, so no CSRF token dance is needed.
          const res = await fetch('/api/scan', { method: 'POST', headers: headers });

          if (res.status === 401) {
            showToast('Oturum süresi doldu. Yeniden giriş yapın.', 'error', 3000);
            localStorage.removeItem('bistbot_token');
            localStorage.removeItem('bistbot_email');
            setTimeout(() => window.location.replace('/login'), 1200);
            return;
          }
          if (!res.ok) {
            showToast(`Tarama başarısız (HTTP ${res.status}).`, 'error', 3000);
            return;
          }
          const data = await res.json();
          if (data.status === 'ok') {
            const produced = data.generated_signals_count ?? data.actionable_count ?? 0;
            showToast(`Tarama tamamlandı! Üretilen sinyal: ${produced}`, 'success', 4000);
            setTimeout(() => window.location.reload(), 1500);
          } else {
            showToast(`Tarama tamamlanamadı: ${data.message || 'bilinmeyen hata.'}`, 'error', 3000);
          }
        } catch (err) {
          showToast('Tarama isteği gönderilemedi. Bağlantıyı kontrol edin.', 'error', 3000);
        } finally {
          if (scanIcon) scanIcon.classList.remove('animate-spin');
          scanBtn.disabled = false;
        }
      };
    }

    // Signal Tab Filters in Table
    const tabAll = document.getElementById('btn-tab-all');
    const tabBuy = document.getElementById('btn-tab-buy');
    const tabSell = document.getElementById('btn-tab-sell');
    const pageIndicator = document.getElementById('page-indicator');
    const pageSize = 7;
    let currentPage = 1;
    let activeSignalFilter = 'all';

    function allRows() {
      return Array.from(document.querySelectorAll('#signalsTableBody tr'));
    }

    // Rows rendered by renderSignalRow() carry data-type="buy|sell|hold".
    // Never substring-match the row text: tickers such as TRALT/HALKB contain
    // "AL" and would be misclassified as buy signals.
    function rowMatchesFilter(row, type) {
      if (type === 'all') return true;
      const declared = (row.dataset && row.dataset.type) || '';
      if (declared) return declared === type;
      return false;
    }

    function filteredRows() {
      return allRows().filter(row => rowMatchesFilter(row, activeSignalFilter));
    }

    function totalPages() {
      return Math.max(1, Math.ceil(filteredRows().length / pageSize));
    }

    function updatePager() {
      if (pageIndicator) pageIndicator.textContent = `${currentPage} / ${totalPages()}`;
      if (prevBtn) prevBtn.disabled = currentPage <= 1;
      if (nextBtn) nextBtn.disabled = currentPage >= totalPages();
    }

    function renderPage(p) {
      const rows = filteredRows();
      const pages = Math.max(1, Math.ceil(rows.length / pageSize));
      currentPage = Math.min(Math.max(1, p), pages);
      const start = (currentPage - 1) * pageSize;
      const end = start + pageSize;
      // Pagination is the single owner of row visibility; filters only change
      // which rows are in the working set.
      allRows().forEach(row => { row.style.display = 'none'; });
      rows.slice(start, end).forEach(row => { row.style.display = ''; });
      updatePager();
    }

    function applySignalFilter(type) {
      [tabAll, tabBuy, tabSell].forEach(t => {
        if (!t) return;
        t.className = "px-space-xs py-space-3xs rounded-full font-label-caps text-label-caps transition-all text-on-surface-variant hover:text-on-surface";
      });

      const activeTab = type === 'buy' ? tabBuy : (type === 'sell' ? tabSell : tabAll);
      if (activeTab) {
        activeTab.className = "px-space-xs py-space-3xs rounded-full font-label-caps text-label-caps transition-all text-on-primary bg-primary-container font-semibold shadow-[0_0_12px_rgba(16,185,129,0.3)]";
      }

      activeSignalFilter = type;
      renderPage(1);
      const shown = filteredRows().length;
      showToast(`${type === 'buy' ? 'Alış' : type === 'sell' ? 'Satış' : 'Tüm'} sinyaller filtrelendi (${shown}).`, 'info', 1200);
    }

    if (tabAll) tabAll.onclick = () => applySignalFilter('all');
    if (tabBuy) tabBuy.onclick = () => applySignalFilter('buy');
    if (tabSell) tabSell.onclick = () => applySignalFilter('sell');

    // Table pagination buttons
    const prevBtn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Önceki'));
    const nextBtn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Sonraki'));

    if (prevBtn || nextBtn) renderPage(1);
    if (prevBtn) prevBtn.onclick = () => { if (currentPage > 1) renderPage(currentPage - 1); };
    if (nextBtn) nextBtn.onclick = () => { if (currentPage < totalPages()) renderPage(currentPage + 1); };
  }

  // -------------------------------------------------------------------------
  // Signals Page Stream: render live cards from /api/signals/history
  // -------------------------------------------------------------------------
  function renderSignalCard(sig, index) {
    const symbol = escapeHtml(String(sig.ticker || '').replace(/\.IS$/i, ''));
    const kind = signalRowKind(sig.signal_type);
    const typeLabel = escapeHtml(String(sig.signal_type || '').replace(/^[^\p{L}\p{N}]+/u, ''));
    const price = Number(sig.price);
    const stop = Number(sig.stop_loss);
    const target = Number(sig.target_price);
    const size = Math.floor(Number(sig.position_size));
    const score = Math.round(Number(sig.score));
    const reasons = Array.isArray(sig.reasons) ? sig.reasons : [];
    const reasonText = escapeHtml(reasons[0] || (kind === 'buy' ? 'Trend Onayı' : 'Momentum'));
    const isActive = index === 0;

    return (
      `<div class="signal-card group relative bg-surface-container-low/95 p-space-md rounded-xl shadow-[0_4px_16px_rgba(0,0,0,0.4)] transition-all cursor-pointer overflow-hidden ${isActive ? 'active' : ''}" ` +
      `data-name="${symbol}.IS" data-price="${Number.isFinite(price) ? price.toFixed(2) : '—'}" data-score="${score > 0 ? '+' : ''}${score}" ` +
      `data-size="${size}" data-stop="${Number.isFinite(stop) ? stop.toFixed(2) : '—'}" data-target="${Number.isFinite(target) ? target.toFixed(2) : '—'}" ` +
      `data-symbol="${symbol}" data-trend="+24" data-volume="+6" data-struct="+6">` +
      (isActive ? '<div class="absolute left-0 top-0 bottom-0 w-1.5 bg-primary shadow-[0_0_12px_#4edea3]"></div>' : '') +
      `<div class="flex items-start justify-between mb-space-xs pl-space-xs"><div><div class="flex items-center gap-space-xs">` +
      `<span class="font-headline-md text-headline-md font-extrabold text-on-surface tracking-tight">${symbol}</span>` +
      `<span class="bg-primary/15 text-primary px-space-xs py-space-3xs rounded font-label-caps text-label-caps uppercase font-bold">${typeLabel}</span>` +
      `<span class="bg-surface-container-high text-on-surface-variant px-space-xs py-space-3xs rounded font-label-code text-label-code">${symbol}.IS</span>` +
      `</div><span class="font-body-sm text-body-sm text-outline">${reasonText}</span></div>` +
      `<div class="flex flex-col items-end"><span class="bg-primary/20 text-primary px-space-xs py-space-3xs rounded-full font-metric-value text-metric-value font-bold">${score > 0 ? '+' : ''}${score} SKOR</span></div></div>` +
      `<div class="grid grid-cols-3 gap-space-2xs bg-surface-container p-space-xs rounded-lg my-space-xs shadow-inner">` +
      `<div><span class="font-label-caps text-label-caps text-outline block">GİRİŞ FİYATI</span><span class="font-metric-value text-metric-value text-on-surface font-bold">₺${Number.isFinite(price) ? price.toFixed(2) : '—'}</span></div>` +
      `<div><span class="font-label-caps text-label-caps text-error block">STOP LOSS</span><span class="font-metric-value text-metric-value text-error font-semibold">₺${Number.isFinite(stop) ? stop.toFixed(2) : '—'}</span></div>` +
      `<div><span class="font-label-caps text-label-caps text-primary block">HEDEF TP</span><span class="font-metric-value text-metric-value text-primary font-semibold">₺${Number.isFinite(target) ? target.toFixed(2) : '—'}</span></div></div>` +
      `<div class="flex items-center justify-between pt-space-2xs pl-space-xs font-label-code text-label-code text-on-surface-variant">` +
      `<span>Pozisyon: <strong class="text-on-surface">${size > 0 ? size.toLocaleString('en-US') + ' Lot' : '—'}</strong></span>` +
      `<span>${typeLabel}</span></div></div>`
    );
  }

  async function hydrateSignalsStream() {
    const container = document.getElementById('signalsStreamContainer');
    if (!container) return;
    try {
      const headers = getAuthHeaders();
      const res = await fetch('/api/signals/history?limit=15&compact=1', { headers: headers });
      if (res.status === 401) {
        handleSessionExpired();
        return;
      }
      if (!res.ok) return;
      const data = await res.json();
      const signals = Array.isArray(data.signals) ? data.signals : [];
      if (!signals.length) return;
      signals.sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
      container.innerHTML = signals.map(renderSignalCard).join('');
      updateFilterCounts();
      // Attach click listeners to update precision view + live chart
      const cards = container.querySelectorAll('.signal-card');
      cards.forEach(card => {
        card.onclick = function () {
          cards.forEach(c => {
            c.classList.remove('active');
            const b = c.querySelector('.bg-primary.w-1\\.5');
            if (b) b.remove();
          });
          this.classList.add('active');
          const bar = document.createElement('div');
          bar.className = 'absolute left-0 top-0 bottom-0 w-1.5 bg-primary shadow-[0_0_12px_#4edea3]';
          this.prepend(bar);

          selectSignalCard(this);
        };
      });
      // Trigger click on first card to populate detail view + chart
      if (cards[0]) cards[0].click();
    } catch (err) {
      console.warn('[bistbot] signals stream hydration failed', err);
    }
  }

  // -------------------------------------------------------------------------
  // Signals Detail: instant card values, then live chart via /api/analyze
  // -------------------------------------------------------------------------
  let currentSignalTicker = '';
  let currentSignalFallback = {};
  let currentSignalTimeframe = '1d';

  function selectSignalCard(card) {
    const fallback = {
      name: card.dataset.name || '',
      price: card.dataset.price || '',
      score: card.dataset.score || '',
      stop: card.dataset.stop || '',
      target: card.dataset.target || ''
    };
    const title = document.getElementById('active-symbol-title');
    const pVal = document.getElementById('current-price-val');
    const sVal = document.getElementById('current-score-val');
    const slVal = document.getElementById('current-stop-val');
    const tpVal = document.getElementById('current-target-val');
    if (title && fallback.name) title.textContent = fallback.name;
    if (pVal && Number(fallback.price) > 0) pVal.textContent = '₺' + Number(fallback.price).toFixed(2);
    if (sVal && fallback.score) sVal.textContent = fallback.score;
    if (slVal && Number(fallback.stop) > 0) slVal.textContent = '₺' + Number(fallback.stop).toFixed(2);
    if (tpVal && Number(fallback.target) > 0) tpVal.textContent = '₺' + Number(fallback.target).toFixed(2);

    const ticker = String(fallback.name || card.dataset.symbol || '').replace(/\.IS$/i, '');
    if (ticker) {
      currentSignalTicker = ticker;
      currentSignalFallback = fallback;
      loadSignalChart(ticker, fallback, currentSignalTimeframe);
    }
  }

  async function loadSignalChart(ticker, fallback, interval) {
    if (ticker) currentSignalTicker = ticker;
    if (fallback) currentSignalFallback = fallback;
    if (interval) currentSignalTimeframe = interval;
    const cleanTicker = String(currentSignalTicker || '').replace(/\.IS$/i, '') + '.IS';
    try {
      const url = `/api/analyze/${encodeURIComponent(cleanTicker)}?interval=${encodeURIComponent(currentSignalTimeframe)}&bars=30&compact=1`;
      const res = await fetch(url, {
        headers: getAuthHeaders()
      });
      if (res.status === 401) {
        handleSessionExpired();
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();
      if (!data || data.status !== 'ok') throw new Error('bad payload');
      applySignalDetail(data, currentSignalFallback || {});
    } catch (err) {
      console.warn('[bistbot] signal chart load failed for ' + cleanTicker + '; card values kept', err);
    }
  }

  function applySignalDetail(data, fallback) {
    const snap = data.snapshot || {};
    const sig = data.signal || {};
    const priceData = Array.isArray(data.price_data) ? data.price_data : [];
    const ticker = data.ticker || fallback.name || '';

    const numOrNaN = (v) => {
      const n = Number(String(v ?? '').replace('₺', '').replace('+', ''));
      return Number.isFinite(n) ? n : NaN;
    };
    const positiveOrNaN = (v) => {
      const n = numOrNaN(v);
      return n > 0 ? n : NaN;
    };

    const close = Number(snap.close);
    const price = Number.isFinite(close) && close > 0 ? close : positiveOrNaN(fallback.price);
    // A card's stored stop/target can come from a pre-split signal row while
    // `close` is the live post-split price. Guard the fallback so the detail
    // panel never renders a nonsensical % distance (e.g. +84% stop loss).
    const plausible = (v) => {
      const n = positiveOrNaN(v);
      if (!Number.isFinite(n)) return NaN;
      if (!Number.isFinite(price) || price <= 0) return n;
      const ratio = n / price;
      return ratio >= 0.5 && ratio <= 1.5 ? n : NaN;
    };
    const scoreRaw = (sig.score !== undefined && sig.score !== null) ? sig.score : String(fallback.score || '').replace('+', '');
    const score = Math.round(Number(scoreRaw));
    const stopVal = plausible(sig.stop_loss) || plausible(fallback.stop);
    const targetVal = plausible(sig.target) || plausible(fallback.target);

    const setText = (id, value) => {
      const el = document.getElementById(id);
      if (el && value !== undefined && value !== null && value !== '') el.textContent = value;
    };
    const pctOf = (val) => {
      if (!Number.isFinite(val) || !Number.isFinite(price) || price === 0) return null;
      const p = ((val - price) / price) * 100;
      return (p > 0 ? '+' : '') + p.toFixed(2) + '%';
    };

    if (ticker) setText('active-symbol-title', ticker);
    if (data.name) setText('active-symbol-meta', `BIST • ${data.name}`);
    else setText('active-symbol-meta', 'BIST');
    if (Number.isFinite(price)) setText('current-price-val', '₺' + price.toFixed(2));
    if (Number.isFinite(score)) setText('current-score-val', (score > 0 ? '+' : '') + score);
    if (Number.isFinite(stopVal)) setText('current-stop-val', '₺' + stopVal.toFixed(2));
    if (Number.isFinite(targetVal)) setText('current-target-val', '₺' + targetVal.toFixed(2));

    // % distances relative to close
    const stopPct = pctOf(stopVal);
    const targetPct = pctOf(targetVal);
    if (stopPct) setText('current-stop-pct', stopPct);
    if (targetPct) setText('current-target-pct', targetPct);
    setText('current-price-pct', 'Canlı');

    if (Number.isFinite(stopVal) && Number.isFinite(targetVal) && Number.isFinite(price)) {
      const risk = price - stopVal;
      const reward = targetVal - price;
      if (risk > 0 && reward > 0) {
        setText('current-rr-val', '1 : ' + (reward / risk).toFixed(2) + ' R:R');
      }
    }

    // Legend: last SMA values from live bars
    const lastBar = priceData.length ? priceData[priceData.length - 1] : null;
    if (lastBar) {
      const smaFast = Number(lastBar.sma_fast);
      const smaSlow = Number(lastBar.sma_slow);
      if (Number.isFinite(smaFast)) setText('signals-sma-fast-label', 'SMA 20 (' + smaFast.toFixed(2) + ')');
      if (Number.isFinite(smaSlow)) setText('signals-sma-slow-label', 'SMA 50 (' + smaSlow.toFixed(2) + ')');
    }
    if (Number.isFinite(targetVal)) {
      setText('signals-tp-label', 'TP ' + targetVal.toFixed(2));
      setText('signals-tp-legend', 'Hedef: ₺' + targetVal.toFixed(2));
    }
    if (Number.isFinite(stopVal)) {
      setText('signals-sl-label', 'SL ' + stopVal.toFixed(2));
      setText('signals-sl-legend', 'Stop: ₺' + stopVal.toFixed(2));
    }

    renderSignalsChart(priceData, { stop: stopVal, target: targetVal });
    renderSignalRationale(sig);
    renderSignalFactorBars(sig);
  }

  // "Katkı Dağılımı" bars: filled only when the engine reports a breakdown.
  function renderSignalFactorBars(sig) {
    const factors = (sig && sig.factors) || null;
    const apply = (key, valId, barId) => {
      const valEl = document.getElementById(valId);
      const barEl = document.getElementById(barId);
      const entry = factors ? factors[key] : null;
      const earned = entry ? Number(entry.earned ?? entry.value) : NaN;
      const max = entry ? Number(entry.max) : NaN;
      if (!Number.isFinite(earned) || !Number.isFinite(max) || max <= 0) {
        if (valEl) valEl.textContent = '—';
        if (barEl) barEl.style.width = '0%';
        return;
      }
      if (valEl) valEl.textContent = `${earned > 0 ? '+' : ''}${earned} / ${max}`;
      if (barEl) barEl.style.width = Math.min(100, Math.max(0, (earned / max) * 100)).toFixed(0) + '%';
    };
    apply('trend', 'trend-val', 'trend-bar');
    apply('volume', 'volume-val', 'volume-bar');
    apply('structure', 'struct-val', 'struct-bar');
  }

  // The "Sinyal Nedenleri & Onaylar" panel used to be static marketing copy.
  // Render the reasons the engine actually emitted for the selected signal.
  function renderSignalRationale(sig) {
    const list = document.getElementById('signalsRationaleList');
    const countEl = document.getElementById('signals-rationale-count');
    if (!list) return;
    const reasons = Array.isArray(sig && sig.reasons) ? sig.reasons.filter(Boolean) : [];
    if (countEl) countEl.textContent = reasons.length ? `${reasons.length} Koşul Sağlandı` : 'Koşul Yok';
    if (!reasons.length) {
      list.innerHTML =
        '<div class="flex items-start gap-space-xs bg-surface-container p-space-xs rounded-lg">' +
        '<span class="material-symbols-outlined text-outline text-[18px] shrink-0 mt-0.5">info</span>' +
        '<div><h4 class="font-label-code text-label-code text-on-surface font-bold">Gerekçe bildirilmedi</h4>' +
        '<p class="font-body-sm text-body-sm text-on-surface-variant">Motor bu sinyal için ek gerekçe üretmedi.</p></div></div>';
      return;
    }
    list.innerHTML = reasons.map(text =>
      '<div class="flex items-start gap-space-xs bg-surface-container p-space-xs rounded-lg hover:bg-surface-container-high transition-colors">' +
      '<span class="material-symbols-outlined text-primary text-[18px] shrink-0 mt-0.5">check_circle</span>' +
      '<div><h4 class="font-label-code text-label-code text-on-surface font-bold">' + escapeHtml(text) + '</h4>' +
      '<p class="font-body-sm text-body-sm text-on-surface-variant">Sinyal gerekçesi teknik göstergelere dayanır; yatırım tavsiyesi değildir.</p></div></div>'
    ).join('');
  }

  function renderSignalsChart(priceData, levels) {
    const svg = document.getElementById('signalsChartSvg');
    if (!svg || !Array.isArray(priceData) || priceData.length < 5) return;
    const data = priceData.slice(-30);
    const highs = data.map(d => Number(d.high)).filter(Number.isFinite);
    const lows = data.map(d => Number(d.low)).filter(Number.isFinite);
    if (!highs.length || !lows.length) return;

    let yMin = Math.min(...lows);
    let yMax = Math.max(...highs);
    const stop = levels && Number.isFinite(Number(levels.stop)) ? Number(levels.stop) : NaN;
    const target = levels && Number.isFinite(Number(levels.target)) ? Number(levels.target) : NaN;
    if (Number.isFinite(stop)) { yMin = Math.min(yMin, stop); yMax = Math.max(yMax, stop); }
    if (Number.isFinite(target)) { yMin = Math.min(yMin, target); yMax = Math.max(yMax, target); }
    const padding = (yMax - yMin) * 0.08 || 1.0;
    yMin = Math.max(0, yMin - padding);
    yMax = yMax + padding;
    const range = yMax - yMin || 1;

    // Position TP/SL overlay lines by live price scale
    const placeLine = (id, value) => {
      const el = document.getElementById(id);
      if (el && Number.isFinite(value)) {
        const pct = Math.min(96, Math.max(3, (1 - (value - yMin) / range) * 100));
        el.style.top = pct.toFixed(1) + '%';
      }
    };
    placeLine('signals-tp-line', target);
    placeLine('signals-sl-line', stop);

    const W = 640;
    const candleTop = 8;
    const candleBottom = 188;
    const candleH = candleBottom - candleTop;
    const volTop = 196;
    const volBottom = 236;
    const volH = volBottom - volTop;
    const getY = (v) => candleBottom - ((v - yMin) / range) * candleH;
    const stepX = W / data.length;
    const barW = Math.max(4, Math.min(10, stepX * 0.5));
    const volumes = data.map(d => Number(d.volume)).filter(v => Number.isFinite(v) && v > 0);
    const maxVol = volumes.length ? Math.max(...volumes) : 1;

    let html = '<defs><linearGradient id="volGradient" x1="0" x2="0" y1="0" y2="1">' +
      '<stop offset="0%" stop-color="#4edea3" stop-opacity="0.25"></stop>' +
      '<stop offset="100%" stop-color="#4edea3" stop-opacity="0.0"></stop></linearGradient></defs>';
    let fastPts = [];
    let slowPts = [];

    data.forEach((d, idx) => {
      const cx = (idx + 0.5) * stepX;
      const o = Number(d.open);
      const h = Number(d.high);
      const l = Number(d.low);
      const c = Number(d.close);
      if (![o, h, l, c].every(Number.isFinite)) return;
      const green = c >= o;
      const color = green ? '#4edea3' : '#ffb4ab';
      const yH = getY(h).toFixed(1);
      const yL = getY(l).toFixed(1);
      const yO = getY(o);
      const yC = getY(c);
      const bodyTop = Math.min(yO, yC).toFixed(1);
      const bodyH = Math.max(2, Math.abs(yC - yO)).toFixed(1);
      const x = (cx - barW / 2).toFixed(1);
      const isLast = idx === data.length - 1;
      html += '<line x1="' + cx.toFixed(1) + '" x2="' + cx.toFixed(1) + '" y1="' + yH + '" y2="' + yL +
        '" stroke="' + color + '" stroke-width="' + (isLast ? '2' : '1.5') + '" />';
      html += '<rect x="' + x + '" y="' + bodyTop + '" width="' + barW.toFixed(1) + '" height="' + bodyH +
        '" fill="' + color + '"' + (isLast ? ' class="animate-pulse shadow-[0_0_12px_#4edea3]"' : '') + ' />';
      const vol = Number(d.volume);
      if (Number.isFinite(vol) && vol > 0) {
        const vh = Math.max(3, (vol / maxVol) * volH);
        html += '<rect x="' + x + '" y="' + (volBottom - vh).toFixed(1) + '" width="' + barW.toFixed(1) +
          '" height="' + vh.toFixed(1) + '" fill="' + color + '" opacity="0.45" />';
      }
      if (Number.isFinite(Number(d.sma_fast))) fastPts.push(cx.toFixed(1) + ',' + getY(Number(d.sma_fast)).toFixed(1));
      if (Number.isFinite(Number(d.sma_slow))) slowPts.push(cx.toFixed(1) + ',' + getY(Number(d.sma_slow)).toFixed(1));
    });

    let smaHtml = '';
    if (slowPts.length > 1) {
      smaHtml += '<path d="M ' + slowPts.join(' L ') + '" fill="none" opacity="0.6" stroke="#dcfdff" stroke-width="2" />';
    }
    if (fastPts.length > 1) {
      smaHtml += '<path d="M ' + fastPts.join(' L ') + '" fill="none" opacity="0.9" stroke="#7bd0ff" stroke-width="2" />';
    }
    svg.innerHTML = html + smaHtml;
  }

  // -------------------------------------------------------------------------
  // Signals Page Interactivity
  // -------------------------------------------------------------------------
  // Single source of truth for filter matching — used by both tab clicks
  // and the live counts shown on the tabs. Kept at IIFE level so both
  // hydrateSignalsStream() and initSignals() can reach it.
  function signalCardMatches(card, filter) {
    const score = parseInt(String(card.dataset.score || '0').replace('+', ''), 10) || 0;
    const text = (card.innerText || '').toLocaleUpperCase('tr-TR');
    if (filter === 'high-conviction') {
      return score >= 30;
    } else if (filter === 'momentum') {
      return text.includes('MOMENTUM') || score >= 20;
    } else if (filter === 'reversal') {
      return text.includes('DÖNÜŞ') || text.includes('DIP') || text.includes('SAT') || score < 0;
    } else if (filter === 'breakout') {
      return text.includes('KIRILIM') || text.includes('BREAKOUT') || score >= 25;
    }
    return true;
  }

  function updateFilterCounts() {
    const container = document.getElementById('signalsStreamContainer');
    if (!container) return;
    const cards = Array.from(container.querySelectorAll('.signal-card'));
    const counts = { all: cards.length, 'high-conviction': 0, momentum: 0, reversal: 0, breakout: 0 };
    cards.forEach(c => {
      ['high-conviction', 'momentum', 'reversal', 'breakout'].forEach(f => {
        if (signalCardMatches(c, f)) counts[f]++;
      });
    });
    const setCount = (id, value) => {
      const el = document.getElementById(id);
      if (el) el.textContent = String(value);
    };
    setCount('filter-count-all', counts.all);
    setCount('filter-count-high-conviction', counts['high-conviction']);
    setCount('filter-count-momentum', counts.momentum);
    setCount('filter-count-reversal', counts.reversal);
    setCount('filter-count-breakout', counts.breakout);
  }

  async function initSignals() {
    await hydrateSignalsStream();

    // Strategy Category Filters Ribbon (Tümü, Yüksek Güven, Momentum, Reversal, Breakout)
    const filterTabs = document.querySelectorAll('.filter-tab, button[data-filter]');
    const getCards = () => document.querySelectorAll('#signalsStreamContainer .signal-card');

    filterTabs.forEach(tab => {
      tab.onclick = function () {
        filterTabs.forEach(t => {
          t.className = 'filter-tab bg-surface-container hover:bg-surface-container-high text-on-surface-variant hover:text-on-surface font-label-code text-label-code px-space-sm py-space-2xs rounded-full shadow-sm transition-all flex items-center gap-1.5 cursor-pointer';
        });
        this.className = 'filter-tab active-tab bg-primary text-on-primary font-label-code text-label-code px-space-sm py-space-2xs rounded-full shadow-[0_0_16px_rgba(78,222,163,0.35)] transition-all flex items-center gap-1.5 cursor-pointer font-bold';

        const filter = (this.dataset.filter || this.getAttribute('data-filter') || 'all').toLowerCase();
        const cards = getCards();
        let matchCount = 0;

        cards.forEach(c => {
          const show = signalCardMatches(c, filter);
          c.style.display = show ? 'block' : 'none';
          if (show) matchCount++;
        });

        const label = this.innerText.trim();
        showToast(`${label} filtresi uygulandı (${matchCount} sinyal).`, 'info', 1500);
      };
    });

    // Timeframe buttons (15m, 1H, 4H, Günlük)
    const tfButtons = document.querySelectorAll('div.flex.items-center.bg-surface-container button, .timeframe-btn');
    const tfMapSignals = {
      '15m': '15m',
      '1H': '1h',
      '4H': '4h',
      'Günlük': '1d'
    };
    tfButtons.forEach(btn => {
      btn.onclick = function () {
        tfButtons.forEach(b => {
          b.className = "px-space-xs py-space-3xs text-on-surface-variant hover:text-on-surface font-label-code text-label-code transition-all cursor-pointer";
        });
        this.className = "px-space-xs py-space-3xs bg-surface-container-highest text-primary font-bold font-label-code text-label-code rounded shadow-sm cursor-pointer";
        const txt = this.innerText.trim();
        const tf = tfMapSignals[txt] || '1d';
        showToast(`Grafik periyodu: ${txt} yükleniyor...`, 'info', 1200);
        loadSignalChart(currentSignalTicker, currentSignalFallback, tf);
      };
    });

    // Watchlist toggle (persisted through /api/watchlists)
    const watchBtn = document.getElementById('watchlist-toggle-btn');
    if (watchBtn) {
      const setWatched = (watched) => {
        const icon = watched ? 'check' : 'visibility';
        const txt = watched ? 'İzleniyor' : 'İzle';
        watchBtn.innerHTML = `<span class="material-symbols-outlined text-[16px]">${icon}</span><span id="watchlist-text">${txt}</span>`;
        watchBtn.className = watched
          ? 'bg-primary/20 text-primary px-space-sm py-space-xs rounded-lg font-label-code text-label-code flex items-center gap-1.5 transition-all shadow-sm cursor-pointer'
          : 'bg-surface-container hover:bg-surface-container-high text-tertiary px-space-sm py-space-xs rounded-lg font-label-code text-label-code flex items-center gap-1.5 transition-all shadow-sm cursor-pointer';
        watchBtn.dataset.watched = watched ? '1' : '0';
      };
      setWatched(false);

      watchBtn.onclick = async function () {
        const ticker = (document.getElementById('active-symbol-title')?.innerText || '')
          .trim().replace(/\.IS$/i, '');
        if (!ticker) {
          showToast('Önce bir sinyal kartı seçin.', 'warning', 2000);
          return;
        }
        const watchedNow = watchBtn.dataset.watched === '1';
        try {
          const listId = await ensureWatchlistId();
          if (!listId) {
            showToast('İzleme listesine erişilemedi.', 'error', 2500);
            return;
          }
          const url = watchedNow
            ? `/api/watchlists/${listId}/items/${encodeURIComponent(ticker)}`
            : `/api/watchlists/${listId}/items`;
          const res = await fetch(url, {
            method: watchedNow ? 'DELETE' : 'POST',
            headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
            body: watchedNow ? undefined : JSON.stringify({ ticker: ticker })
          });
          if (!res.ok) {
            showToast(`İzleme listesi güncellenemedi (HTTP ${res.status}).`, 'error', 3000);
            return;
          }
          setWatched(!watchedNow);
          showToast(
            watchedNow
              ? `${ticker} izleme listesinden çıkarıldı.`
              : `${ticker} izleme listenize eklendi.`,
            watchedNow ? 'info' : 'success',
            2500
          );
        } catch (err) {
          showToast('Bağlantı hatası, lütfen tekrar deneyin.', 'error', 3000);
        }
      };
    }

    // Quick execute buttons (top card action + bottom bar action)
    document.querySelectorAll('#quick-execute-btn, #quick-execute-secondary-btn, [data-action="quick-execute"]')
      .forEach(btn => {
        btn.onclick = function () {
          const symbol = document.getElementById('active-symbol-title')?.innerText || '';
          showToast(`${symbol} için AlgoLab emir iletim modülü tetiklendi (Simülasyon Modu).`, 'success', 3500);
        };
      });

    // Filter Modal open/close & sliders
    const openModalBtn = document.getElementById('open-filter-modal-btn');
    const closeModalBtn = document.getElementById('close-filter-modal-btn');
    const filterModal = document.getElementById('filter-modal');
    const applyFilterBtn = document.getElementById('apply-filter-btn');
    const resetFilterBtn = document.getElementById('reset-filter-btn');
    const scoreSlider = document.getElementById('score-slider');
    const filterScoreLabel = document.getElementById('filter-score-label');
    const rsiSlider = document.getElementById('rsi-slider');
    const filterRsiLabel = document.getElementById('filter-rsi-label');

    if (openModalBtn && filterModal) {
      openModalBtn.onclick = () => filterModal.classList.remove('opacity-0', 'pointer-events-none');
    }
    if (closeModalBtn && filterModal) {
      closeModalBtn.onclick = () => filterModal.classList.add('opacity-0', 'pointer-events-none');
    }
    if (scoreSlider && filterScoreLabel) {
      scoreSlider.oninput = (e) => filterScoreLabel.textContent = '+' + e.target.value;
    }
    if (rsiSlider && filterRsiLabel) {
      rsiSlider.oninput = (e) => filterRsiLabel.textContent = e.target.value;
    }
    const levelsCheckbox = document.getElementById('filter-with-levels');

    const cardRsi = (card) => {
      const txt = card.innerText || '';
      const match = txt.match(/RSI[^(]*\(\s*([\d.,]+)\s*\)/i);
      if (!match) return NaN;
      const n = Number(match[1].replace(',', '.'));
      return Number.isFinite(n) ? n : NaN;
    };

    const applyCardFilters = () => {
      const minScore = parseInt(scoreSlider?.value || '25', 10);
      const maxRsi = parseInt(rsiSlider?.value || '100', 10);
      const requireLevels = !!(levelsCheckbox && levelsCheckbox.checked);
      let cnt = 0;
      getCards().forEach(card => {
        const score = parseInt(String(card.dataset.score || '0').replace('+', ''), 10) || 0;
        const rsi = cardRsi(card);
        const hasLevels = Number(card.dataset.stop) > 0 && Number(card.dataset.target) > 0;
        const show = score >= minScore
          && (!Number.isFinite(rsi) || rsi <= maxRsi)
          && (!requireLevels || hasLevels);
        card.style.display = show ? 'block' : 'none';
        if (show) cnt++;
      });
      return cnt;
    };

    if (applyFilterBtn && filterModal) {
      applyFilterBtn.onclick = () => {
        filterModal.classList.add('opacity-0', 'pointer-events-none');
        const cnt = applyCardFilters();
        const minScore = parseInt(scoreSlider?.value || '25', 10);
        const maxRsi = parseInt(rsiSlider?.value || '100', 10);
        showToast(`Filtre uygulandı: Skor ≥ +${minScore}, RSI ≤ ${maxRsi} (${cnt} eşleşti)`, 'success', 2500);
      };
    }
    if (resetFilterBtn) {
      resetFilterBtn.onclick = () => {
        if (scoreSlider) { scoreSlider.value = 25; }
        if (filterScoreLabel) filterScoreLabel.textContent = '+25';
        if (rsiSlider) { rsiSlider.value = 65; }
        if (filterRsiLabel) filterRsiLabel.textContent = '65';
        if (levelsCheckbox) levelsCheckbox.checked = true;
        getCards().forEach(card => { card.style.display = 'block'; });
        if (filterModal) filterModal.classList.add('opacity-0', 'pointer-events-none');
        showToast('Filtreler varsayılan değerlere döndürüldü.', 'info', 2000);
      };
    }
  }

  // -------------------------------------------------------------------------
  // Dynamic Candlestick Chart Engine (Analysis Page)
  // Renders real OHLC candlesticks, EMA lines and grid levels via SVG
  // -------------------------------------------------------------------------
  // Analysis chart display state (driven by the Mum/EMA/Bollinger toggles)
  let chartShowCandles = true;
  let chartShowEMA = true;
  let chartShowBollinger = false;
  let lastAnalysisBars = [];

  // Bollinger Bands from close prices (period 20, ±2σ), aligned with `data`
  function computeBollinger(closes, period, mult) {
    const up = [];
    const lo = [];
    for (let i = 0; i < closes.length; i++) {
      if (i + 1 < period || !closes.slice(i + 1 - period, i + 1).every(Number.isFinite)) {
        up.push(null);
        lo.push(null);
        continue;
      }
      const win = closes.slice(i + 1 - period, i + 1);
      const mean = win.reduce((a, b) => a + b, 0) / period;
      const sd = Math.sqrt(win.reduce((a, b) => a + (b - mean) * (b - mean), 0) / period);
      up.push(mean + mult * sd);
      lo.push(mean - mult * sd);
    }
    return { up: up, lo: lo };
  }

  window.renderCandlestickChart = function(priceData, opts) {
    const svg = document.getElementById('candlestickSvg');
    if (!svg || !Array.isArray(priceData) || priceData.length < 5) return;
    const show = Object.assign({ candles: true, ema: true, bollinger: false }, opts || {});

    // Take last 30 bars for a crisp, readable candlestick chart
    const data = priceData.slice(-30);
    lastAnalysisBars = data;
    const closes = data.map(d => Number(d.close));
    const band = computeBollinger(closes, 20, 2);
    const highs = data.map(d => Number(d.high)).filter(Number.isFinite);
    const lows = data.map(d => Number(d.low)).filter(Number.isFinite);
    const bandVals = band.up.concat(band.lo).filter(v => Number.isFinite(v));
    if (!highs.length || !lows.length) return;

    const minPrice = Math.min(Math.min(...lows), ...(bandVals.length ? [Math.min(...bandVals)] : [Infinity]));
    const maxPrice = Math.max(Math.max(...highs), ...(bandVals.length ? [Math.max(...bandVals)] : [-Infinity]));
    const padding = (maxPrice - minPrice) * 0.08 || 1.0;
    const yMin = Math.max(0, minPrice - padding);
    const yMax = maxPrice + padding;
    const priceRange = yMax - yMin;

    // Update Grid text labels
    for (let i = 0; i <= 4; i++) {
      const p = yMin + (priceRange * (i / 4));
      const elL = document.getElementById(`grid-p${i}`);
      const elR = document.getElementById(`grid-p${i}-r`);
      if (elL) elL.textContent = '₺' + p.toFixed(2);
      if (elR) elR.textContent = p.toFixed(2);
    }

    // SVG dimensions: 800 x 320
    const W = 800;
    const H = 320;
    const chartBottom = H - 20;
    const chartTop = 20;
    const chartH = chartBottom - chartTop;

    const getY = (val) => chartBottom - ((val - yMin) / priceRange) * chartH;
    const barW = Math.max(6, Math.min(18, (W / data.length) * 0.55));
    const stepX = W / data.length;

    let barsHtml = '';
    let emaFastPoints = [];
    let emaSlowPoints = [];
    let bollUpPoints = [];
    let bollLoPoints = [];

    data.forEach((d, idx) => {
      const cx = (idx + 0.5) * stepX;
      const o = Number(d.open);
      const h = Number(d.high);
      const l = Number(d.low);
      const c = Number(d.close);
      const isGreen = c >= o;
      const color = isGreen ? '#4edea3' : '#ffb4ab';

      const yHigh = getY(h);
      const yLow = getY(l);
      const yOpen = getY(o);
      const yClose = getY(c);

      const bodyTop = Math.min(yOpen, yClose);
      const bodyH = Math.max(2, Math.abs(yClose - yOpen));

      // Wick
      barsHtml += `<line x1="${cx.toFixed(1)}" x2="${cx.toFixed(1)}" y1="${yHigh.toFixed(1)}" y2="${yLow.toFixed(1)}" stroke="${color}" stroke-width="1.5" />`;
      // Body
      barsHtml += `<rect x="${(cx - barW / 2).toFixed(1)}" y="${bodyTop.toFixed(1)}" width="${barW.toFixed(1)}" height="${bodyH.toFixed(1)}" rx="1.5" fill="${color}" />`;

      // EMA points
      if (Number.isFinite(d.sma_fast)) emaFastPoints.push(`${cx.toFixed(1)},${getY(d.sma_fast).toFixed(1)}`);
      if (Number.isFinite(d.sma_slow)) emaSlowPoints.push(`${cx.toFixed(1)},${getY(d.sma_slow).toFixed(1)}`);
      // Bollinger points
      if (Number.isFinite(band.up[idx])) bollUpPoints.push(`${cx.toFixed(1)},${getY(band.up[idx]).toFixed(1)}`);
      if (Number.isFinite(band.lo[idx])) bollLoPoints.push(`${cx.toFixed(1)},${getY(band.lo[idx]).toFixed(1)}`);
    });

    let emaHtml = '';
    if (show.ema && emaFastPoints.length > 1) {
      emaHtml += `<polyline points="${emaFastPoints.join(' ')}" fill="none" stroke="#7bd0ff" stroke-width="2" stroke-linecap="round" />`;
    }
    if (show.ema && emaSlowPoints.length > 1) {
      emaHtml += `<polyline points="${emaSlowPoints.join(' ')}" fill="none" stroke="#dcfdff" stroke-width="1.5" stroke-dasharray="4,4" stroke-linecap="round" />`;
    }

    let bollHtml = '';
    if (show.bollinger && bollUpPoints.length > 1 && bollLoPoints.length > 1) {
      const loReversed = bollLoPoints.slice().reverse();
      bollHtml += `<polygon points="${bollUpPoints.join(' ')} ${loReversed.join(' ')}" fill="#dcfdff" opacity="0.08" />`;
      bollHtml += `<polyline points="${bollUpPoints.join(' ')}" fill="none" stroke="#dcfdff" stroke-width="1.5" stroke-dasharray="3,3" />`;
      bollHtml += `<polyline points="${bollLoPoints.join(' ')}" fill="none" stroke="#dcfdff" stroke-width="1.5" stroke-dasharray="3,3" />`;
    }

    svg.innerHTML = `
      <defs>
        <linearGradient id="chartGrad" x1="0" x2="0" y1="0" y2="1">
          <stop offset="0%" stop-color="#4edea3" stop-opacity="0.15" />
          <stop offset="100%" stop-color="#4edea3" stop-opacity="0.0" />
        </linearGradient>
      </defs>
      ${bollHtml}
      ${emaHtml}
      ${show.candles ? barsHtml : ''}
    `;
  };

  function currentChartOpts() {
    return { candles: chartShowCandles, ema: chartShowEMA, bollinger: chartShowBollinger };
  }

  function rerenderAnalysisChart() {
    if (lastAnalysisBars.length >= 5) {
      window.renderCandlestickChart(lastAnalysisBars, currentChartOpts());
    }
  }

  let currentActiveAnalysisTicker = 'THYAO';
  let currentActiveAnalysisTimeframe = '4s';

  window.runAnalysis = async function(ticker, timeframe) {
    if (ticker) currentActiveAnalysisTicker = String(ticker).replace('.IS', '');
    if (timeframe) currentActiveAnalysisTimeframe = timeframe;
    const cleanTicker = currentActiveAnalysisTicker + '.IS';
    showToast(`${cleanTicker} (${currentActiveAnalysisTimeframe.toUpperCase()}) analizi çekiliyor...`, 'info', 1500);

    // Active chip visual toggle
    document.querySelectorAll('.ticker-chip').forEach(c => {
      if (c.getAttribute('data-ticker') === cleanTicker.replace('.IS', '')) {
        c.className = 'ticker-chip px-space-sm py-1 rounded bg-surface-container-high text-primary font-label-code text-label-code hover:bg-primary hover:text-on-primary transition-all cursor-pointer font-bold shadow-sm';
      } else {
        c.className = 'ticker-chip px-space-sm py-1 rounded bg-surface-container text-on-surface-variant font-label-code text-label-code hover:bg-surface-container-high transition-all cursor-pointer';
      }
    });
    
    try {
      const headers = getAuthHeaders({ 'Content-Type': 'application/json' });
      const url = `/api/analyze/${cleanTicker}?interval=${encodeURIComponent(currentActiveAnalysisTimeframe)}&bars=30&compact=1`;
      const res = await fetch(url, { headers: headers });
      const data = await res.json();

      if (res.ok && data.status === 'ok') {
        const snap = data.snapshot || {};
        const sig = data.signal || {};
        const priceData = Array.isArray(data.price_data) ? data.price_data : [];
        
        // Update Header & Avatar
        const cleanName = cleanTicker.replace('.IS', '');
        const avatar = document.getElementById('asset-avatar');
        const title = document.getElementById('asset-ticker-title');
        const compName = document.getElementById('asset-company-name');
        if (avatar) avatar.textContent = cleanName.slice(0, 4);
        if (title) title.textContent = cleanTicker;
        if (compName && data.name) compName.textContent = data.name;

        // Update Chart Subheader Title
        const chartTitle = document.getElementById('asset-chart-title') || document.querySelector('span.font-label-code.text-label-code.text-on-surface.font-semibold');
        if (chartTitle) chartTitle.innerHTML = `<span class="w-2 h-2 rounded-full bg-primary"></span> ${cleanName} [${currentActiveAnalysisTimeframe.toUpperCase()}]`;

        // Update Price & Range
        const closePrice = Number(snap.close || (priceData[priceData.length - 1] && priceData[priceData.length - 1].close));
        const pEl = document.getElementById('asset-current-price');
        if (pEl && Number.isFinite(closePrice)) pEl.textContent = '₺' + closePrice.toFixed(2);

        const low = Number(snap.low || (priceData[priceData.length - 1] && priceData[priceData.length - 1].low));
        const high = Number(snap.high || (priceData[priceData.length - 1] && priceData[priceData.length - 1].high));
        const rangeEl = document.getElementById('asset-day-range');
        if (rangeEl && Number.isFinite(low) && Number.isFinite(high)) {
          rangeEl.textContent = `₺${low.toFixed(2)} - ₺${high.toFixed(2)}`;
        }

        // Update Signal Badge & Metrics (API uses type/target keys)
        const sigText = document.getElementById('asset-signal-text');
        const algoScore = document.getElementById('asset-algo-score');
        const stopLoss = document.getElementById('asset-stop-loss');
        const targetPrice = document.getElementById('asset-target-price');
        const rsiVal = document.getElementById('asset-rsi-val');
        const sigType = sig.signal_type ?? sig.type;
        const sigTarget = sig.target_price ?? sig.target;

        if (sigText && sigType) sigText.textContent = String(sigType).toUpperCase();
        if (algoScore && sig.score !== undefined) {
          algoScore.innerHTML = `${Math.round(sig.score)}<span class="font-body-sm text-body-sm text-outline">/100</span>`;
        }
        if (stopLoss && Number.isFinite(Number(sig.stop_loss))) {
          stopLoss.textContent = '₺' + Number(sig.stop_loss).toFixed(2);
        }
        if (targetPrice && Number.isFinite(Number(sigTarget))) {
          targetPrice.textContent = '₺' + Number(sigTarget).toFixed(2);
        }
        if (rsiVal && Number.isFinite(Number(snap.rsi))) {
          rsiVal.textContent = Number(snap.rsi).toFixed(1);
        }

        // Keep the secondary panels in sync with the same payload: they used to
        // stay frozen on hardcoded THYAO numbers while the KPI strip changed.
        const setTxt = (id, value) => {
          const el = document.getElementById(id);
          if (el) el.textContent = value;
        };
        const lastAnalysisBar = priceData.length ? priceData[priceData.length - 1] : null;
        if (lastAnalysisBar) {
          const smaFast = Number(lastAnalysisBar.sma_fast);
          const smaSlow = Number(lastAnalysisBar.sma_slow);
          setTxt('analysis-ema20-val', Number.isFinite(smaFast) ? smaFast.toFixed(2) : '—');
          setTxt('analysis-ema50-val', Number.isFinite(smaSlow) ? smaSlow.toFixed(2) : '—');
        }
        const rsiNum = Number(snap.rsi);
        if (Number.isFinite(rsiNum)) {
          const zone = rsiNum >= 70 ? 'Aşırı Alım' : (rsiNum <= 30 ? 'Aşırı Satım' : 'Nötr Bölge');
          setTxt('analysis-rsi-val', rsiNum.toFixed(1));
          setTxt('analysis-rsi-note', `(${zone})`);
          setTxt('asset-rsi-label', zone);
        }
        if (sig.score !== undefined && sig.score !== null) {
          const netScore = Math.round(Number(sig.score));
          setTxt('analysis-net-score', 'NET: ' + (netScore > 0 ? '+' : '') + netScore);
        }
        const lots = Math.floor(Number(sig.position_size));
        if (Number.isFinite(lots) && lots > 0 && Number.isFinite(closePrice)) {
          const notional = lots * closePrice;
          setTxt('analysis-position-size',
            `${lots.toLocaleString('tr-TR')} Adet (₺${notional.toLocaleString('tr-TR', { maximumFractionDigits: 0 })})`);
        }
        const rrStop = Number(sig.stop_loss);
        if (Number.isFinite(rrStop) && Number.isFinite(Number(sigTarget)) && Number.isFinite(closePrice)) {
          const risk = closePrice - rrStop;
          const reward = Number(sigTarget) - closePrice;
          if (risk > 0 && reward > 0) setTxt('analysis-rr-ratio', 'R:R = 1:' + (reward / risk).toFixed(2));
        }

        // Render Real Candlestick Chart!
        window.renderCandlestickChart(priceData, currentChartOpts());

        showToast(`${cleanTicker} analiz verileri ve mum grafiği başarıyla güncellendi.`, 'success', 3000);
      } else {
        showToast(`${cleanTicker} analizi alınamadı (HTTP ${res.status}).`, 'error', 3500);
      }
    } catch (e) {
      showToast(`${cleanTicker} analizi yüklenemedi. Bağlantıyı kontrol edin.`, 'error', 3500);
    }
  };

  // -------------------------------------------------------------------------
  // Analysis Page Interactivity
  // -------------------------------------------------------------------------
  function initAnalysis() {
    // Ticker search input and trigger button
    const analyzeBtn = document.getElementById('asset-analyze-btn') ||
                       Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Varlığı Analiz Et'));
    const searchInput = document.getElementById('asset-search-input') ||
                        document.querySelector('input[placeholder*="Hisse kodu"]') ||
                        document.querySelector('input[type="text"]');

    function triggerSearch() {
      const raw = (searchInput?.value || 'THYAO').trim();
      const match = raw.match(/^[A-Za-z0-9]+/);
      const sym = match ? match[0].toUpperCase() : 'THYAO';
      window.runAnalysis(sym);
    }

    if (analyzeBtn) {
      analyzeBtn.onclick = (e) => {
        e.preventDefault();
        triggerSearch();
      };
    }
    if (searchInput) {
      searchInput.onkeydown = (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          triggerSearch();
        }
      };
    }

    // Timeframe selector (15D, 1S, 4S, 1G, 1H)
    const tfContainer = document.querySelector('div.flex.items-center.gap-space-3xs.bg-surface-container-highest') ||
                        document.querySelector('div.flex.items-center.bg-surface-container-high');
    const tfBtns = tfContainer ? tfContainer.querySelectorAll('button') : document.querySelectorAll('.timeframe-btn');
    const tfMapAnalysis = {
      '15D': '15m',
      '15d': '15m',
      '1S': '1h',
      '1s': '1h',
      '4S': '4h',
      '4s': '4h',
      '1G': '1d',
      '1g': '1d',
      '1H': '1wk',
      '1h': '1wk'
    };
    tfBtns.forEach(btn => {
      btn.onclick = function () {
        tfBtns.forEach(b => {
          b.className = "px-space-sm py-1.5 rounded font-label-code text-label-code text-on-surface-variant hover:text-on-surface hover:bg-surface-container-high transition-colors";
        });
        this.className = "px-space-sm py-1.5 rounded font-label-code text-label-code bg-surface-container-high text-primary font-semibold shadow-sm";
        const txt = this.innerText.trim();
        const tf = tfMapAnalysis[txt] || '4h';
        showToast(`Grafik periyodu: ${txt} yükleniyor...`, 'info', 1200);
        window.runAnalysis(currentActiveAnalysisTicker, tf);
      };
    });

    // Indicator chart toggles: Mum Grafiği, EMA, Bollinger (real re-render)
    const BTN_ON = 'px-space-xs py-1 rounded text-primary font-label-code text-label-code bg-surface-container-high flex items-center gap-1 cursor-pointer';
    const BTN_OFF = 'px-space-xs py-1 rounded text-on-surface-variant hover:text-on-surface font-label-code text-label-code bg-surface-container flex items-center gap-1 cursor-pointer';

    function syncChartToggleButtons() {
      const pairs = [
        ['chart-btn-candles', chartShowCandles],
        ['chart-btn-ema', chartShowEMA],
        ['chart-btn-bollinger', chartShowBollinger]
      ];
      pairs.forEach(([id, on]) => {
        const b = document.getElementById(id);
        if (b) b.className = on ? BTN_ON : BTN_OFF;
      });
    }

    function wireChartToggle(id, get, set, label) {
      const b = document.getElementById(id);
      if (!b) return;
      b.onclick = function () {
        set(!get());
        syncChartToggleButtons();
        rerenderAnalysisChart();
        showToast(`${label} ${get() ? 'açıldı' : 'kapatıldı'}.`, 'info', 1200);
      };
    }

    wireChartToggle('chart-btn-candles', () => chartShowCandles, v => { chartShowCandles = v; }, 'Mum grafiği');
    wireChartToggle('chart-btn-ema', () => chartShowEMA, v => { chartShowEMA = v; }, 'EMA çizgileri');
    wireChartToggle('chart-btn-bollinger', () => chartShowBollinger, v => { chartShowBollinger = v; }, 'Bollinger bandı');
    syncChartToggleButtons();

    // Fullscreen: native API with fixed-overlay fallback
    const fsBtn = document.getElementById('chart-btn-fullscreen');
    const chartShell = document.getElementById('analysis-chart-shell');
    let fsFallbackOn = false;
    function setFsFallback(on) {
      fsFallbackOn = on;
      if (!chartShell) return;
      chartShell.style.position = on ? 'fixed' : '';
      chartShell.style.inset = on ? '0' : '';
      chartShell.style.zIndex = on ? '9990' : '';
      chartShell.style.overflow = on ? 'auto' : '';
      chartShell.style.borderRadius = on ? '0' : '';
      const icon = fsBtn ? fsBtn.querySelector('.material-symbols-outlined') : null;
      const active = on || !!document.fullscreenElement;
      if (icon) icon.textContent = active ? 'fullscreen_exit' : 'fullscreen';
      if (fsBtn) fsBtn.classList.toggle('text-primary', active);
    }
    if (fsBtn && chartShell) {
      fsBtn.onclick = async function () {
        // Already fullscreen (native or fallback) -> exit first.
        if (document.fullscreenElement) {
          try { await document.exitFullscreen(); } catch (e) { /* ignore */ }
          setFsFallback(false);
          return;
        }
        if (fsFallbackOn) {
          setFsFallback(false);
          return;
        }
        // Try native fullscreen; fall back to a fixed overlay.
        try {
          if (chartShell.requestFullscreen) {
            await chartShell.requestFullscreen();
          } else {
            setFsFallback(true);
          }
        } catch (e) {
          setFsFallback(true);
        }
      };
      document.addEventListener('fullscreenchange', () => {
        if (!document.fullscreenElement) setFsFallback(false);
        const icon = fsBtn.querySelector('.material-symbols-outlined');
        if (icon) icon.textContent = document.fullscreenElement ? 'fullscreen_exit' : 'fullscreen';
      });
    }

    // Add to Watchlist button (persists through /api/watchlists)
    const addWatchBtn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('İzleme Listeme'));
    if (addWatchBtn) {
      addWatchBtn.onclick = async function () {
        const sym = String(currentActiveAnalysisTicker || '').replace(/\.IS$/i, '').toUpperCase();
        if (!sym) return;
        addWatchBtn.disabled = true;
        try {
          const ok = await addTickerToWatchlist(sym);
          showToast(
            ok
              ? `${sym} izleme listenize eklendi.`
              : `${sym} izleme listesine eklenemedi.`,
            ok ? 'success' : 'error',
            3000
          );
        } catch (err) {
          showToast('Bağlantı hatası, lütfen tekrar deneyin.', 'error', 3000);
        } finally {
          addWatchBtn.disabled = false;
        }
      };
    }

    // Auto-load live analysis for the default ticker on page load
    window.runAnalysis('THYAO');

    // CSP-safe delegation for ticker chip clicks (was inline onclick)
    document.addEventListener('click', function (e) {
      var chip = e.target.closest('.ticker-chip[data-ticker]');
      if (chip) {
        e.preventDefault();
        window.runAnalysis(chip.getAttribute('data-ticker'));
      }
    });
  }

  // -------------------------------------------------------------------------
  // Settings Page Interactivity
  // -------------------------------------------------------------------------
  function initSettings() {
    // NOTE: Strategy presets, test-notification, reset-defaults and
    // Slider-to-input and input-to-slider two-way synchronization
    const pairs = [
      ['scan-interval-slider', 'scan-interval-input', ''],
      ['min-score-slider', 'min-score-input', ''],
      ['rsi-min-slider', 'rsi-low-val', ''],
      ['rsi-max-slider', 'rsi-high-val', ''],
      ['sma-fast-slider', 'sma-fast-val', ' Gün'],
      ['sma-slow-slider', 'sma-slow-val', ' Gün'],
      ['ema-fast-slider', 'ema-fast-val', ' Gün'],
      ['ema-slow-slider', 'ema-slow-val', ' Gün'],
      ['vol-ratio-slider', 'vol-ratio-val', 'x'],
      ['adx-slider', 'adx-val', ' ADX']
    ];

    function applyValueToPair(sliderId, targetId, suffix, val) {
      const slider = document.getElementById(sliderId);
      const target = document.getElementById(targetId);
      if (!slider || !target) return;
      slider.value = val;
      if (target.tagName === 'INPUT') {
        target.value = val;
      } else {
        target.textContent = (sliderId === 'vol-ratio-slider' ? Number(val).toFixed(2) : val) + suffix;
      }
    }

    pairs.forEach(([sliderId, targetId, suffix]) => {
      const slider = document.getElementById(sliderId);
      const target = document.getElementById(targetId);
      if (!slider || !target) return;

      slider.addEventListener('input', (e) => {
        const val = e.target.value;
        if (target.tagName === 'INPUT') {
          target.value = val;
        } else {
          target.textContent = (sliderId === 'vol-ratio-slider' ? Number(val).toFixed(2) : val) + suffix;
        }
      });

      if (target.tagName === 'INPUT') {
        target.addEventListener('input', (e) => {
          slider.value = e.target.value;
        });
      }
    });

    // RSI band markers on the dual-range visualiser (0-100 scale).
    function syncRsiMarkers() {
      const lowSlider = document.getElementById('rsi-min-slider');
      const highSlider = document.getElementById('rsi-max-slider');
      const lowMarker = document.getElementById('rsi-low-marker');
      const highMarker = document.getElementById('rsi-high-marker');
      if (lowSlider && lowMarker) lowMarker.style.left = Number(lowSlider.value) + '%';
      if (highSlider && highMarker) highMarker.style.left = Number(highSlider.value) + '%';
    }
    ['rsi-min-slider', 'rsi-max-slider'].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.addEventListener('input', syncRsiMarkers);
    });
    syncRsiMarkers();

    // Auto refresh toggle: re-hydrates the live benchmark strip on the
    // selected scan interval while this page stays open.
    const autoRefresh = document.getElementById('auto-refresh-toggle');
    let autoRefreshTimer = null;
    function syncAutoRefresh() {
      if (autoRefreshTimer) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
      if (!autoRefresh || !autoRefresh.checked) return;
      const intervalMin = Math.max(1, Number(document.getElementById('scan-interval-slider')?.value || 15));
      autoRefreshTimer = setInterval(() => {
        fetchGlobalHeaderBenchmarks();
      }, intervalMin * 60 * 1000);
    }
    if (autoRefresh) {
      autoRefresh.addEventListener('change', syncAutoRefresh);
      syncAutoRefresh();
    }
    const scanIntervalSliderEl = document.getElementById('scan-interval-slider');
    if (scanIntervalSliderEl) scanIntervalSliderEl.addEventListener('change', syncAutoRefresh);

    const presetProfiles = {
      dengeli: {
        'scan-interval-slider': 15,
        'min-score-slider': 45,
        'rsi-min-slider': 30,
        'rsi-max-slider': 70,
        'sma-fast-slider': 20,
        'sma-slow-slider': 50,
        'ema-fast-slider': 12,
        'ema-slow-slider': 26,
        'vol-ratio-slider': 1.5,
        'adx-slider': 25
      },
      trend: {
        'scan-interval-slider': 15,
        'min-score-slider': 55,
        'rsi-min-slider': 35,
        'rsi-max-slider': 65,
        'sma-fast-slider': 20,
        'sma-slow-slider': 50,
        'ema-fast-slider': 12,
        'ema-slow-slider': 26,
        'vol-ratio-slider': 1.8,
        'adx-slider': 30
      },
      agresif: {
        'scan-interval-slider': 10,
        'min-score-slider': 40,
        'rsi-min-slider': 25,
        'rsi-max-slider': 75,
        'sma-fast-slider': 15,
        'sma-slow-slider': 35,
        'ema-fast-slider': 9,
        'ema-slow-slider': 21,
        'vol-ratio-slider': 2.0,
        'adx-slider': 20
      }
    };

    function loadPresetValues(profileKey) {
      const cfg = presetProfiles[profileKey] || presetProfiles.dengeli;
      pairs.forEach(([sliderId, targetId, suffix]) => {
        if (cfg[sliderId] !== undefined) {
          applyValueToPair(sliderId, targetId, suffix, cfg[sliderId]);
        }
      });
      syncRsiMarkers();
    }

    // Restore saved settings if present
    try {
      const saved = localStorage.getItem('bistbot_custom_settings');
      if (saved) {
        const parsed = JSON.parse(saved);
        pairs.forEach(([sliderId, targetId, suffix]) => {
          if (parsed[sliderId] !== undefined) {
            applyValueToPair(sliderId, targetId, suffix, parsed[sliderId]);
          }
        });
      }
    } catch (_) {}

    // Strategy preset pills
    const presetPills = document.querySelectorAll('.preset-pill');
    presetPills.forEach(pill => {
      pill.onclick = function () {
        presetPills.forEach(p => {
          p.classList.remove('active', 'text-primary', 'bg-surface-container-high', 'shadow-sm');
          p.classList.add('text-on-surface-variant');
        });
        this.classList.add('active', 'text-primary', 'bg-surface-container-high', 'shadow-sm');
        this.classList.remove('text-on-surface-variant');
        const key = this.getAttribute('data-preset') || 'dengeli';
        loadPresetValues(key);
        const name = this.innerText.trim();
        showToast(`Strateji profili seçildi: ${name}`, 'info', 2000);
      };
    });

    // Reset defaults button
    const resetBtn = document.getElementById('reset-defaults-btn');
    if (resetBtn) {
      resetBtn.onclick = function () {
        loadPresetValues('dengeli');
        localStorage.removeItem('bistbot_custom_settings');
        presetPills.forEach(p => {
          const isDengeli = p.getAttribute('data-preset') === 'dengeli';
          p.classList.toggle('active', isDengeli);
          p.classList.toggle('text-primary', isDengeli);
          p.classList.toggle('bg-surface-container-high', isDengeli);
          p.classList.toggle('shadow-sm', isDengeli);
          p.classList.toggle('text-on-surface-variant', !isDengeli);
        });
        showToast('Parametreler BIST-100 varsayılanlarına sıfırlandı.', 'success', 2500);
      };
    }

    // Save & Apply button
    const saveBtn = document.getElementById('save-apply-btn');
    if (saveBtn) {
      saveBtn.onclick = function () {
        const currentSettings = {};
        pairs.forEach(([sliderId]) => {
          const el = document.getElementById(sliderId);
          if (el) currentSettings[sliderId] = Number(el.value);
        });
        localStorage.setItem('bistbot_custom_settings', JSON.stringify(currentSettings));
        const scanVal = document.getElementById('scan-interval-input')?.value || 15;
        const scoreVal = document.getElementById('min-score-input')?.value || 45;
        showToast(`Parametreler kaydedildi (Tarama: ${scanVal} dk, Eşik: +${scoreVal} PNT).`, 'success', 3000);
      };
    }

    // "Şimdi Tara" button
    const scanNowBtn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Şimdi Tara'));
    if (scanNowBtn) {
      scanNowBtn.onclick = async function () {
        showToast('Piyasa tarama isteği gönderildi...', 'info', 2000);
        try {
          const token = localStorage.getItem('bistbot_token');
          const headers = token ? { 'Authorization': `Bearer ${token}` } : {};
          const res = await fetch('/api/scan', { method: 'POST', headers: headers });
          if (res.status === 401) {
            showToast('Oturum süresi doldu. Yeniden giriş yapın.', 'error', 3000);
            localStorage.removeItem('bistbot_token');
            localStorage.removeItem('bistbot_email');
            setTimeout(() => window.location.replace('/login'), 1200);
            return;
          }
          if (!res.ok) {
            showToast(`Tarama başarısız (HTTP ${res.status}).`, 'error', 3000);
            return;
          }
          showToast('Tarama tamamlandı. Sonuçlar işlendi.', 'success', 3000);
        } catch(e) {
          showToast('Tarama isteği gönderilemedi. Bağlantıyı kontrol edin.', 'error', 3000);
        }
      };
    }
  }

  function syncNavActiveState() {
    const current = window.location.pathname;
    document.querySelectorAll('header nav[data-active-classes]').forEach(nav => {
      nav.querySelectorAll('a[data-path]').forEach(link => {
        const href = link.getAttribute('href') || '';
        const isActive = href === current || (href !== '/ui/dashboard' && current.startsWith(href));
        if (isActive) {
          link.className = 'px-space-sm py-space-2xs rounded transition-all bg-surface-container-high text-primary font-bold';
          link.setAttribute('aria-current', 'page');
        } else {
          link.className = 'px-space-sm py-space-2xs rounded text-on-surface-variant hover:bg-surface-container hover:text-on-surface font-body-md text-body-md transition-all';
          link.removeAttribute('aria-current');
        }
      });
    });
  }

  // -------------------------------------------------------------------------
  // DOM Ready Initializer
  // -------------------------------------------------------------------------
  document.addEventListener('DOMContentLoaded', async () => {
    if (!(await enforceAuth())) return;
    initTopbar();
    syncNavActiveState();
    updateSubscriptionBadge();

    const path = window.location.pathname;
    // Every authenticated page shows the same benchmark strip, so hydrate it
    // once here instead of only on the three pages that used to call it.
    fetchGlobalHeaderBenchmarks();
    try {
      if (path.includes('dashboard')) {
        await initDashboard();
      } else if (path.includes('signals')) {
        await initSignals();
      } else if (path.includes('analysis')) {
        initAnalysis();
      } else if (path.includes('settings')) {
        initSettings();
      }
    } catch (routeErr) {
      console.error('[bistbot] route init error:', routeErr);
    }
  });

})();
