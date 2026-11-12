(function () {
  'use strict';
  const root = document.getElementById('qq-channel');
  if (!root) return;
  const statusURL = root.dataset.statusUrl;
  const diagnosticsURL = root.dataset.diagnosticsUrl;
  const actionURL = root.dataset.actionUrl;
  const canvas = document.getElementById('qq-canvas');
  const loginCard = document.getElementById('qq-login-card');
  const refreshButton = document.getElementById('qq-refresh');
  const cancelButton = document.getElementById('qq-cancel');
  const historySelect = document.getElementById('qq-history');
  const uinInput = document.getElementById('qq-uin');
  const remember = document.getElementById('qq-remember');
  const message = document.getElementById('qq-message');
  const android = window.BubblePostAndroid || null;
  let generation = -1;
  let currentQR = '';
  let statusInFlight = false;
  let actionInFlight = false;

  function text(id, value) {
    const element = document.getElementById(id);
    if (element) element.textContent = value == null ? '' : String(value);
  }

  function notice(value, isError) {
    message.textContent = String(value || '');
    message.hidden = !value;
    message.classList.toggle('qq-error', Boolean(isError));
  }

  function clearQR() {
    currentQR = '';
    loginCard.hidden = true;
    const context = canvas.getContext('2d');
    if (context) context.clearRect(0, 0, canvas.width, canvas.height);
  }

  function showQR(value) {
    if (!value) { clearQR(); return; }
    if (value === currentQR && !loginCard.hidden) return;
    try {
      window.BubbleQR.render(canvas, value);
      currentQR = value;
      loginCard.hidden = false;
    } catch (_error) {
      clearQR();
      notice('二维码暂时无法渲染，请刷新后重试。', true);
    }
  }

  function render(state) {
    if (!state || !state.ok || state.request_generation < generation) return;
    generation = state.request_generation;
    text('qq-status-chip', state.status_label || '状态未知');
    const chip = document.getElementById('qq-status-chip');
    chip.className = 'chip ' + (state.phase === 'online' ? 'chip-green' :
      (state.phase === 'offline' || state.phase === 'error' ? 'chip-red' : 'chip-violet'));
    const processNames = { running: '运行中', unreachable: '不可达', stopped: '未启动', unknown: '检查中' };
    text('qq-process', processNames[state.process] || '未知');
    const onebot = state.onebot || {};
    text('qq-onebot', onebot.ok ? '可用' : ({ offline: '离线', unreachable: '不可达' }[onebot.state] || '等待检查'));
    text('qq-auto', state.auto_login && state.auto_login.configured ?
      '已配置 · ' + state.auto_login.uin : '未配置');
    const account = state.account || {};
    const accountText = state.is_login ? ('当前账号：' + (account.nickname || 'QQ') + ' · ' + (account.uin || '账号未知')) : '';
    text('qq-account', accountText);
    document.getElementById('qq-account').hidden = !accountText;
    if (state.message) notice(state.message, true);
    else if (!actionInFlight) message.hidden = true;
    refreshButton.disabled = actionInFlight || !state.configured || !state.can_refresh;
    cancelButton.disabled = actionInFlight || !state.can_cancel;
    const selected = historySelect.value;
    historySelect.replaceChildren();
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = state.quick_accounts && state.quick_accounts.length ? '选择历史账号' : '暂无可用历史账号';
    historySelect.appendChild(placeholder);
    (state.quick_accounts || []).forEach(function (account) {
      const option = document.createElement('option');
      option.value = account.id;
      option.textContent = (account.nickname ? account.nickname + ' · ' : '') + account.uin;
      historySelect.appendChild(option);
    });
    if (Array.from(historySelect.options).some(function (option) { return option.value === selected; })) {
      historySelect.value = selected;
    }
    showQR(state.qrcode || '');
  }

  async function requestJSON(url, options) {
    const response = await fetch(url, Object.assign({
      cache: 'no-store', credentials: 'same-origin', redirect: 'error',
      headers: { 'Accept': 'application/json' },
    }, options || {}));
    let data;
    try { data = await response.json(); } catch (_error) {
      throw new Error('面板返回了无效响应，请重新读取状态。');
    }
    if (!response.ok || !data.ok) {
      const error = new Error(data.error || ('操作失败（HTTP ' + response.status + '）'));
      error.code = data.code || '';
      throw error;
    }
    return data;
  }

  async function loadStatus() {
    if (statusInFlight || document.hidden) return;
    statusInFlight = true;
    try {
      render(await requestJSON(statusURL));
      if (document.querySelector('.qq-diagnostics').open) await loadDiagnostics();
    } catch (error) {
      notice(error.message, true);
    } finally {
      statusInFlight = false;
    }
  }

  async function loadDiagnostics() {
    try {
      const data = await requestJSON(diagnosticsURL);
      delete data.qrcode;
      text('qq-diagnostics', JSON.stringify(data, null, 2));
    } catch (error) {
      text('qq-diagnostics', error.message);
    }
  }

  async function action(name, values) {
    if (actionInFlight) return;
    actionInFlight = true;
    document.querySelectorAll('[data-qq-action], #qq-quick, #qq-disable-auto').forEach(function (button) {
      button.disabled = true;
    });
    try {
      const body = new URLSearchParams(Object.assign({ action: name }, values || {}));
      const state = await requestJSON(actionURL, {
        method: 'POST', body: body,
        headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8', 'Accept': 'application/json' },
      });
      render(state);
      if (name === 'cancel') notice('已取消本次扫码；后台状态检查仍会保留。', false);
      else if (name === 'quick') notice('快速登录请求已提交，正在等待 QQ 上线。', false);
      else if (name === 'auto') notice('自动登录设置已更新。', false);
      else if (name === 'restart') notice('NapCat 重启请求已提交，请等待状态恢复。', false);
    } catch (error) {
      notice(error.message, true);
      await loadStatus();
    } finally {
      actionInFlight = false;
      document.querySelectorAll('[data-qq-action], #qq-quick, #qq-disable-auto').forEach(function (button) {
        button.disabled = false;
      });
      await loadStatus();
    }
  }

  document.querySelectorAll('[data-qq-action]').forEach(function (button) {
    button.addEventListener('click', function () {
      const confirmation = button.dataset.confirm;
      if (confirmation && !window.confirm(confirmation)) return;
      action(button.dataset.qqAction);
    });
  });
  document.getElementById('qq-quick').addEventListener('click', function () {
    const account = uinInput.value.trim() || historySelect.value;
    if (!account) { notice('请选择历史账号，或输入 QQ 号。', true); return; }
    action('quick', { account: account, remember: remember.checked ? '1' : '0' });
  });
  document.getElementById('qq-disable-auto').addEventListener('click', function () {
    action('auto', { account: '' });
  });
  document.querySelector('.qq-diagnostics').addEventListener('toggle', loadDiagnostics);

  document.getElementById('qq-save').addEventListener('click', function () {
    if (!currentQR || loginCard.hidden) { notice('当前没有可保存的二维码。', true); return; }
    canvas.toBlob(function (blob) {
      if (!blob) { notice('二维码图片生成失败，请重试。', true); return; }
      if (android && typeof android.saveQRCode === 'function') {
        const reader = new FileReader();
        reader.onload = function () {
          try { notice(android.saveQRCode(String(reader.result)), false); }
          catch (_error) { notice('保存到系统相册失败，请检查系统权限或改用双设备扫码。', true); }
        };
        reader.onerror = function () { notice('二维码图片读取失败。', true); };
        reader.readAsDataURL(blob);
        return;
      }
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'BubblePost-QQ-login.png';
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      notice('二维码 PNG 已保存。', false);
    }, 'image/png');
  });

  if (android && typeof android.openQQ === 'function') {
    document.getElementById('qq-open-qq').hidden = false;
    document.getElementById('qq-app-hint').hidden = false;
    document.getElementById('qq-open-qq').addEventListener('click', function () {
      if (!currentQR || loginCard.hidden) { notice('请先获取并保存当前登录二维码。', true); return; }
      const confirmed = window.confirm('接下来只负责打开手机 QQ，不会自动授权。请在手机 QQ 中手动进入「扫一扫 → 右上角相册」，选择刚保存的二维码并确认登录，然后返回本页面。');
      if (!confirmed) return;
      try {
        const opened = android.openQQ();
        notice(opened ? '已请求打开手机 QQ，请在「扫一扫 → 相册」中选择刚保存的二维码。' : '未检测到手机 QQ，请安装后重试。', !opened);
      } catch (_error) {
        notice('无法打开手机 QQ，请手动打开后使用相册扫码。', true);
      }
    });
  }

  document.addEventListener('visibilitychange', function () { if (!document.hidden) loadStatus(); });
  loadStatus();
  window.setInterval(loadStatus, 2500);
})();
