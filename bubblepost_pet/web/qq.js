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
  let lastState = null;
  let editingPassword = false;
  let promptedChallenge = '';
  let openingVerification = false;
  const verificationDialog = document.getElementById('qq-verification-dialog');
  const verificationButton = document.getElementById('qq-verification');
  const verificationLink = document.getElementById('qq-verification-link');
  const verificationOpen = document.getElementById('qq-verification-open');
  const verificationScan = document.getElementById('qq-verification-scan');
  const verificationLater = document.getElementById('qq-verification-later');
  const verificationError = document.getElementById('qq-verification-error');
  const passwordInput = document.getElementById('qq-password');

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
    if (!state || !state.ok || !Number.isInteger(state.request_generation) || state.request_generation < generation) return;
    lastState = state;
    generation = state.request_generation;
    text('qq-status-chip', state.status_label || '状态未知');
    const chip = document.getElementById('qq-status-chip');
    chip.className = 'chip ' + (state.phase === 'online' ? 'chip-green' :
      (['offline', 'error', 'password_failed', 'login_limited'].includes(state.phase) ? 'chip-red' : 'chip-violet'));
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
    renderPassword(state);
  }

  function renderPassword(state) {
    const login = state.password_login || {};
    const stored = login.credentials || {};
    const task = login.task && login.task.generation === state.request_generation ? login.task : {};
    const available = login.available && login.connection_allowed;
    const cooling = stored.cooldown_until > Date.now() / 1000;
    text('qq-password-saved', stored.saved ? '已保存登录凭据 · ' + (stored.uin || '账号暂不可读') +
      (stored.saved_at ? ' · ' + new Date(stored.saved_at * 1000).toLocaleString() : '') : '尚未保存登录凭据');
    text('qq-password-reason', login.reason || (cooling && !login.busy && !state.is_login ?
      '再次提交密码还需等 ' + Math.ceil(stored.cooldown_until - Date.now() / 1000) + ' 秒。' : ''));
    text('qq-password-transport', login.secure_transport ? '' : '当前使用 HTTP，登录传输未加密；服务器中的凭据会加密保存。');
    const savedLabels = {saved: '本次凭据已保存', failed: '本次凭据保存失败', not_verified: '本次凭据未保存', not_saved: '本次凭据未保存', not_requested: task.using_saved ? '' : '本次未选择保存'};
    text('qq-password-progress', [task.label, task.message, savedLabels[task.save_result]].filter(Boolean).join(' · '));
    const loginPending = ['reconnecting', 'restarting', 'qrcode_scanned', 'initializing', 'ready'].includes(state.phase);
    document.getElementById('qq-password-fields').disabled = !available || login.busy || actionInFlight || state.is_login || loginPending || cooling;
    document.getElementById('qq-password-form').hidden = stored.saved && !editingPassword;
    document.getElementById('qq-saved-login').disabled = !available || !stored.saved || login.busy || actionInFlight || loginPending;
    document.getElementById('qq-update-password').disabled = login.busy || actionInFlight;
    document.getElementById('qq-forget-password').disabled = !stored.saved || actionInFlight;
    document.getElementById('qq-password-cancel').hidden = !login.busy;
    renderVerification(task, login.connection_allowed && !state.is_login && (task.challenge_id || !loginPending));
    verificationScan.disabled = Boolean(login.busy || actionInFlight || !state.configured || loginPending);
    document.querySelectorAll('[data-qq-action="start"], #qq-quick').forEach(b => {
      b.disabled = Boolean(login.busy || actionInFlight || !state.configured || loginPending || state.is_login);
    });
    document.querySelector('[data-qq-action="restart"]').disabled = Boolean(login.busy || actionInFlight || !state.configured);
    if (login.busy) refreshButton.disabled = true;
  }

  function showVerificationDialog() {
    if (verificationDialog.open) return;
    if (typeof verificationDialog.showModal === 'function') verificationDialog.showModal();
    else verificationDialog.setAttribute('open', '');
  }

  function closeVerificationDialog() {
    if (typeof verificationDialog.close === 'function') verificationDialog.close();
    else verificationDialog.removeAttribute('open');
  }

  function renderVerification(task, allowed) {
    const issue = task.verification_issue;
    const id = allowed && (task.challenge_id || (issue && task.id));
    verificationButton.hidden = !id;
    if (!id || id !== promptedChallenge) clearVerificationLink();
    if (!id) {
      if (verificationDialog.open) closeVerificationDialog();
      promptedChallenge = '';
      return;
    }
    if (id === promptedChallenge || document.hidden) return;
    promptedChallenge = id;
    verificationError.hidden = true;
    verificationButton.textContent = issue ? '查看验证提示' : '继续人工验证';
    verificationOpen.hidden = Boolean(issue);
    verificationScan.hidden = issue !== 'captcha' && issue !== 'device';
    verificationLater.textContent = issue ? '关闭' : '稍后处理';
    if (issue) {
      text('qq-verification-title', task.label);
      const nextStep = verificationScan.hidden ? '' : ' 可以改用手机 QQ 扫码登录。';
      text('qq-verification-help', task.message + nextStep);
    } else {
      const device = task.stage === 'device';
      text('qq-verification-title', device ? 'QQ 需要确认新设备' : 'QQ 需要滑块验证');
      text('qq-verification-help', device ?
        '打开设备二维码，用本人手机 QQ 扫描并确认登录。' : '请在验证页完成腾讯滑块，完成后会继续本次登录。');
      verificationOpen.textContent = device ? '查看设备二维码' : '打开滑块验证';
    }
    showVerificationDialog();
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

  function postAction(name, values) {
    return requestJSON(actionURL, {
      method: 'POST', body: new URLSearchParams(Object.assign({ action: name }, values || {})),
      headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8', 'Accept': 'application/json', 'X-QQ-CSRF': root.dataset.csrf },
    });
  }

  async function action(name, values) {
    if (actionInFlight) return;
    actionInFlight = true;
    if (lastState) renderPassword(lastState);
    document.querySelectorAll('[data-qq-action], #qq-quick, #qq-disable-auto').forEach(function (button) {
      button.disabled = true;
    });
    try {
      const state = await postAction(name, values);
      render(state);
      if ((name === 'start' || name === 'refresh') && currentQR && !loginCard.hidden) loginCard.focus();
      if (name === 'cancel') notice('已取消本次登录任务；仍会查询实际在线状态，已取消任务不会保存凭据。', false);
      else if (name === 'quick' && state.phase === 'quick_login') notice('快速登录请求已提交，正在等待 QQ 上线。', false);
      else if (name === 'auto') notice('自动登录设置已更新。', false);
      else if (name === 'restart') notice('NapCat 重启请求已提交，请等待状态恢复。', false);
      return state;
    } catch (error) {
      if (name === 'password_login' && error.code === 'account_change_confirmation' &&
          values && !values.confirm_replace && window.confirm(error.message)) {
        actionInFlight = false;
        return await action(name, Object.assign({}, values, {confirm_replace: '1'}));
      }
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

  document.getElementById('qq-password-submit').addEventListener('click', function () {
    if (!lastState || !lastState.password_login.available || !lastState.password_login.connection_allowed) {
      passwordInput.value = ''; notice('密码登录暂不可用，请查看上方原因。', true); return;
    }
    const account = document.getElementById('qq-password-uin').value.trim();
    if (!/^[1-9][0-9]{4,11}$/.test(account) || !passwordInput.value) {
      notice('请输入有效的 QQ 号和密码。', true); return;
    }
    const values = {account: account, password: passwordInput.value, save: document.getElementById('qq-password-save').checked ? '1' : '0'};
    passwordInput.value = '';
    action('password_login', values).finally(function () { values.password = ''; });
  });
  document.getElementById('qq-saved-login').addEventListener('click', function () { action('saved_login'); });
  document.getElementById('qq-update-password').addEventListener('click', function () {
    editingPassword = true; passwordInput.value = ''; if (lastState) renderPassword(lastState);
  });
  document.getElementById('qq-forget-password').addEventListener('click', function () {
    if (window.confirm('确认清除服务器上保存的 QQ 登录凭据？正在进行的登录任务也将失效；QQ 在线状态和 NapCat 历史票据保持不变。')) {
      action('forget_password', {confirm: '1'});
    }
  });
  document.getElementById('qq-password-cancel').addEventListener('click', function () { action('cancel'); });
  function clearVerificationLink() {
    verificationLink.hidden = true;
    verificationLink.removeAttribute('href');
  }
  function currentChallengeId() {
    const task = lastState && lastState.password_login && lastState.password_login.task;
    return task && task.generation === lastState.request_generation && !lastState.is_login && task.challenge_id;
  }
  async function openVerification() {
    const id = currentChallengeId();
    if (!id || openingVerification) return;
    const fromDialog = verificationDialog.open;
    openingVerification = true;
    verificationButton.disabled = verificationOpen.disabled = true;
    verificationError.hidden = true;
    clearVerificationLink();
    let popup;
    try {
      // 在点击时打开空白页，先切断 opener，让验证页拥有独立的浏览历史。
      if (!android) {
        popup = window.open('about:blank', '_blank');
        if (popup) {
          popup.opener = null;
          popup.document.title = 'QQ 人工验证';
          popup.document.body.textContent = '正在打开 QQ 验证…';
        }
      }
      const result = await postAction('verification_link', {challenge_id: id});
      if (currentChallengeId() !== id || (fromDialog && !verificationDialog.open) || (popup && popup.closed)) return;
      if (!/^\/qq\/verify\?entry=[A-Za-z0-9_-]{43}$/.test(result.url)) throw new Error('验证入口无效，请重试。');
      if (verificationDialog.open) closeVerificationDialog();
      if (android) window.location.assign(result.url);
      else if (popup) {
        popup.location.replace(new URL(result.url, window.location.origin).href);
        popup = null;
      } else {
        verificationLink.href = result.url;
        verificationLink.hidden = false;
        verificationLink.focus();
      }
    } catch (error) {
      if (currentChallengeId() === id && (!fromDialog || verificationDialog.open)) {
        verificationError.textContent = error.message;
        verificationError.hidden = false;
        showVerificationDialog();
      }
      loadStatus();
    } finally {
      if (popup && !popup.closed) popup.close();
      openingVerification = false;
      verificationButton.disabled = verificationOpen.disabled = false;
    }
  }
  verificationOpen.addEventListener('click', openVerification);
  verificationButton.addEventListener('click', function () {
    if (currentChallengeId()) openVerification();
    else showVerificationDialog();
  });
  verificationLink.addEventListener('click', () => window.setTimeout(clearVerificationLink, 0));
  verificationScan.addEventListener('click', function () {
    closeVerificationDialog();
    action('start');
  });
  verificationLater.addEventListener('click', closeVerificationDialog);
  window.addEventListener('pagehide', function () { passwordInput.value = ''; });
  window.addEventListener('focus', loadStatus);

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
