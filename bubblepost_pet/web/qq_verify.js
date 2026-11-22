(function () {
  'use strict';
  const message = document.getElementById('verify-message');
  const start = document.getElementById('verify-start');
  const canvas = document.getElementById('verify-qr');
  const save = document.getElementById('verify-save');
  const retry = document.getElementById('verify-retry');
  let state, busy = false, finished = false;
  let displayedQR = '';
  function say(value) { message.textContent = value; }
  async function request(path, options) {
    const response = await fetch('/qq/verify/' + path, Object.assign({credentials: 'same-origin', cache: 'no-store', redirect: 'error'}, options));
    const value = await response.json();
    if (!response.ok || !value.ok) {
      const error = new Error(value.error || '验证不可用，请返回 QQ 页查询状态');
      error.code = value.code;
      throw error;
    }
    return value;
  }
  function stop(value) {
    finished = true; start.hidden = true; canvas.hidden = true; save.hidden = true; retry.hidden = true;
    document.getElementById('verify-device-help').hidden = true;
    say(value);
  }
  function afterSubmission(result, message) {
    if (result.verification_error) { stop(result.verification_error + ' 请返回 QQ 通道查看验证提示。'); return; }
    if (!result.next_url) { stop(message); return; }
    if (!/^\/qq\/verify\?entry=[A-Za-z0-9_-]{43}$/.test(result.next_url)) {
      stop('下一项验证的入口无效，请返回 QQ 通道点击“继续人工验证”。');
      return;
    }
    stop('正在打开本次登录的下一项验证…');
    window.location.replace(result.next_url);
  }
  async function submit(values) {
    return request('submit', {method: 'POST', headers: {'X-QQ-Nonce': state.nonce}, body: new URLSearchParams(values)});
  }
  function loadScript(url) {
    return new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = url; script.onload = resolve; script.onerror = reject;
      document.head.appendChild(script);
    });
  }
  async function openCaptcha() {
    if (busy || finished) return;
    if (Date.now() / 1000 >= state.expires_at) { stop('验证已过期，请返回 QQ 通道重新打开验证。'); return; }
    busy = true; start.disabled = true;
    say('正在打开腾讯滑块验证…');
    try {
      if (!window.TencentCaptcha) {
        await loadScript('https://turing.captcha.qcloud.com/TCaptcha.js');
      }
      if (!window.TencentCaptcha) throw new Error('验证码脚本加载失败，请重试');
      const captcha = new window.TencentCaptcha(state.aid, async function (result) {
        if (result.ret !== 0 || result.errorCode || !result.ticket || !result.randstr || /^(terror_|trerror_)/.test(result.ticket)) {
          busy = false; start.disabled = false; say('验证未完成，请本人重试。'); return;
        }
        try {
          const response = await submit({ticket: result.ticket, randstr: result.randstr});
          afterSubmission(response, '滑块结果已提交，请返回 QQ 通道查看登录结果。');
        } catch (error) { stop(error.message); }
        finally { result.ticket = ''; result.randstr = ''; }
      }, {type: 'popup', sid: state.sid, uin: state.uin, login_appid: state.login_appid, enableAged: true});
      captcha.show();
    } catch (_) {
      say('官方验证码加载失败，请检查网络后重试。未提交验证结果。');
      busy = false; start.disabled = false;
    }
  }
  start.addEventListener('click', openCaptcha);
  async function pollDevice() {
    if (busy || finished || !retry.hidden || document.hidden) return;
    busy = true;
    try {
      if (Date.now() / 1000 >= state.expires_at) { stop('验证已过期，请返回 QQ 页重新获取入口。'); return; }
      const result = await submit({poll: '1'});
      if (result.submitted || result.verification_error) { afterSubmission(result, '设备确认已提交，请返回 QQ 通道查看登录结果。'); return; }
      state = await request('state');
      if (state.qrcode) {
        if (displayedQR !== state.qrcode) {
          window.BubbleQR.render(canvas, state.qrcode);
          displayedQR = state.qrcode;
        }
        canvas.hidden = false; save.hidden = false;
        document.getElementById('verify-device-help').hidden = false;
        say(result.scanned ? '已扫码，请在手机 QQ 上确认。' : '等待本人扫码确认新设备。');
      } else {
        say('正在获取新设备验证二维码…');
      }
    } catch (error) {
      if (error.code === 'device_qr_unavailable' || error instanceof TypeError) {
        say((error.code ? error.message : '暂时无法连接面板。') + ' 可重新读取，也可返回 QQ 通道取消本次登录，再选择扫码登录。');
        retry.hidden = false;
      } else stop(error.message);
    }
    finally { busy = false; }
  }
  retry.addEventListener('click', function () { retry.hidden = true; pollDevice(); });
  save.addEventListener('click', function () {
    canvas.toBlob(function (blob) {
      if (!blob) return;
      const url = URL.createObjectURL(blob), link = document.createElement('a');
      link.href = url; link.download = 'QQ-device-verification.png'; link.click();
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    }, 'image/png');
  });
  request('state').then(function (value) {
    state = value;
    document.getElementById('verify-title').textContent = state.stage === 'captcha' ? 'QQ 滑块验证' : '用手机 QQ 确认新设备';
    if (state.stage === 'captcha') { start.hidden = false; openCaptcha(); }
    else { pollDevice(); window.setInterval(pollDevice, 2500); }
  }).catch(function (error) { stop(error.message); });
})();
