// ============================================================
// 再生中プレーヤーの Picture-in-Picture（字幕つき小窓）
// ------------------------------------------------------------
// 局名・番組名・字幕を canvas に描き、その映像を <video> に流して PiP に出す。
// 要素をそのまま小窓に出せる Document PiP は HTTPS / localhost 限定でスマホにも無いため、
// LAN 内の http 接続でも動く動画用 PiP を使う。小窓は表示専用で、音声は #streamAudio のまま。
//
// 表示内容は player.js が更新する #playerDock の DOM から読む（MutationObserver で追従）。
// ============================================================
(function () {
  const WIDTH = 640;
  const HEIGHT = 360;
  const PADDING = 22;
  const HEADER_HEIGHT = 92;
  const LINE_HEIGHT = 48;
  const FONT = '"Hiragino Kaku Gothic ProN", "Noto Sans CJK JP", "Noto Sans JP", sans-serif';
  // 折り返しの単位。英単語は途中で切らず、句読点や閉じ括弧は行頭に来ないよう前の文字に付ける。
  const TOKENS = /[A-Za-z0-9'’-]+[,.!?;:]*|\s+|.[、。，．！？」』）ー]*/gsu;

  let _ctx = null;
  let _video = null;
  let _active = false;       // 小窓を表示中か
  let _unsupported = false;  // 要求して初めて非対応と分かった場合に立てる
  let _redrawTimer = null;
  let _dock = null;
  let _left = false;         // 別のページへ移動した後か

  const byId = (id) => document.getElementById(id);
  const textOf = (id) => (byId(id)?.textContent || '').trim();
  const isShown = (id) => !!byId(id) && !byId(id).classList.contains('d-none');

  const isConnecting = () => !!byId('nowPlayingBar')?.classList.contains('bar-connecting');

  function isSupported() {
    if (_unsupported || !HTMLCanvasElement.prototype.captureStream) return false;
    const proto = HTMLVideoElement.prototype;
    return (
      (!!document.pictureInPictureEnabled && 'requestPictureInPicture' in proto) ||
      'webkitSetPresentationMode' in proto
    );
  }

  // ---- 描画 ----
  function ellipsize(text, maxWidth) {
    if (_ctx.measureText(text).width <= maxWidth) return text;
    const chars = Array.from(text);
    while (chars.length && _ctx.measureText(chars.join('') + '…').width > maxWidth) chars.pop();
    return chars.join('') + '…';
  }

  function wrap(text, maxWidth) {
    const lines = [];
    let line = '';
    for (const token of text.match(TOKENS) || []) {
      if (line && _ctx.measureText(line + token).width > maxWidth) {
        lines.push(line.trimEnd());
        line = token.trimStart();
      } else {
        line += token;
      }
    }
    if (line.trim()) lines.push(line.trimEnd());
    return lines;
  }

  // 本文に出す段落（古い順）。color は最新の段落だけ明るくして追いやすくする。
  function currentParagraphs() {
    if (isShown('streamError')) return [{ text: textOf('streamError'), color: '#ff8a80' }];
    // 接続中は、前の局の字幕がまだ DOM に残っているので出さない。
    if (isConnecting()) {
      return [{ text: textOf('connectingStatus') || '接続中...', color: '#9e9e9e' }];
    }
    const nodes = Array.from(byId('transcriptBody')?.children || []).slice(-8);
    return nodes.map((node, i) => ({
      text: node.textContent.trim(),
      color: node.classList.contains('transcript-empty') || i < nodes.length - 1 ? '#9e9e9e' : '#ffffff',
    }));
  }

  function draw() {
    if (!_ctx) return;
    const maxWidth = WIDTH - PADDING * 2;
    _ctx.fillStyle = '#161616';
    _ctx.fillRect(0, 0, WIDTH, HEIGHT);
    _ctx.textBaseline = 'middle';

    // 本文: 最新の行が必ず見えるよう下から積み、あふれた古い行はヘッダーで隠す。
    _ctx.font = '34px ' + FONT;
    let y = HEIGHT - PADDING - LINE_HEIGHT / 2;
    for (const { text, color } of currentParagraphs().reverse()) {
      _ctx.fillStyle = color;
      for (const line of wrap(text, maxWidth).reverse()) {
        if (y > HEADER_HEIGHT) _ctx.fillText(line, PADDING, y);
        y -= LINE_HEIGHT;
      }
    }

    // ヘッダー: 1 段目にバッジと局名、2 段目に番組名（再生途中のバッファリング中はその状態）。
    _ctx.fillStyle = '#242424';
    _ctx.fillRect(0, 0, WIDTH, HEADER_HEIGHT);
    _ctx.fillStyle = '#e53935';
    _ctx.fillRect(0, HEADER_HEIGHT - 3, WIDTH, 3);
    _ctx.font = 'bold 22px ' + FONT;
    const badge = textOf('nowPlayingBadge');
    const badgeWidth = _ctx.measureText(badge).width + 18;
    _ctx.fillRect(PADDING, 12, badgeWidth, 32);
    _ctx.fillStyle = '#ffffff';
    _ctx.fillText(badge, PADDING + 9, 29);
    _ctx.font = 'bold 26px ' + FONT;
    _ctx.fillText(
      ellipsize(textOf('nowPlayingStation'), maxWidth - badgeWidth - 14),
      PADDING + badgeWidth + 14,
      29
    );
    _ctx.font = '24px ' + FONT;
    _ctx.fillStyle = '#c8c8c8';
    const status = isConnecting() ? '' : textOf('connectingStatus');
    _ctx.fillText(ellipsize(status || textOf('nowPlayingTitle'), maxWidth), PADDING, 66);
  }

  // ---- 映像の準備と PiP の開始・終了 ----
  function ensureVideo() {
    if (_video) return;
    const canvas = document.createElement('canvas');
    canvas.width = WIDTH;
    canvas.height = HEIGHT;
    _ctx = canvas.getContext('2d');
    _video = document.createElement('video');
    _video.id = 'pipVideo';
    _video.className = 'pip-video';
    _video.muted = true;
    _video.playsInline = true;
    _video.setAttribute('aria-hidden', 'true');
    _video.srcObject = canvas.captureStream();
    _video.addEventListener('loadedmetadata', sync);
    _video.addEventListener('enterpictureinpicture', () => setActive(true));
    _video.addEventListener('leavepictureinpicture', () => setActive(false));
    _video.addEventListener('webkitpresentationmodechanged', () => {
      setActive(_video?.webkitPresentationMode === 'picture-in-picture');
    });
    // Turbo の遷移で差し替わる body の外に置く（DOM から外れると小窓が閉じるため）。
    document.documentElement.appendChild(_video);
  }

  // 小窓を × で閉じるとブラウザが映像を止めるので、必要なときに再開する。
  function keepVideoPlaying() {
    if (_video.paused) _video.play().catch(() => {});
  }

  function setActive(active) {
    if (active === _active) return;
    _active = active;
    clearInterval(_redrawTimer);
    _redrawTimer = null;
    if (active) {
      // 裏に回っても動くよう requestAnimationFrame ではなくタイマーで描き直す。
      _redrawTimer = setInterval(() => { keepVideoPlaying(); draw(); }, 1000);
    }
    sync();
  }

  function showMessage(message) {
    const el = byId('pipMessage');
    if (!el) return;
    el.textContent = message;
    clearTimeout(showMessage.timer);
    if (message) showMessage.timer = setTimeout(() => { el.textContent = ''; }, 6000);
  }

  function closePip() {
    if (!_active) return;
    if (document.pictureInPictureElement === _video) {
      document.exitPictureInPicture().catch(() => {});
    } else if (_video.webkitSetPresentationMode) {
      _video.webkitSetPresentationMode('inline');
    }
  }

  // ユーザー操作の直後でないと拒否されるため、要求より前に await を挟まないこと。
  async function openPip() {
    showMessage('');
    keepVideoPlaying();
    draw();
    try {
      if (document.pictureInPictureEnabled && _video.requestPictureInPicture) {
        await _video.requestPictureInPicture();
      } else {
        _video.webkitSetPresentationMode('picture-in-picture');
      }
    } catch (err) {
      if (err.name === 'NotSupportedError') _unsupported = true;
      showMessage(
        _unsupported ? 'このブラウザは小窓表示に対応していません' : '小窓を開けませんでした'
      );
      sync();
    }
  }

  function togglePip() {
    if (_active) closePip();
    else if (_video) openPip();
  }

  // ---- プレーヤーの状態への追従 ----
  function sync() {
    if (_left) return;
    const playing = isShown('nowPlayingBar');
    const supported = isSupported();
    if (playing && supported) {
      ensureVideo();
      draw();
      keepVideoPlaying();
    } else if (!playing && _video) {
      closePip();
      _video.pause();
    }
    const btn = byId('pipBtn');
    if (btn) {
      btn.classList.toggle('d-none', !supported);
      // 映像の情報が読めるまでは要求しても拒否される。
      btn.disabled = !_video || _video.readyState < HTMLMediaElement.HAVE_METADATA;
      const label = _active ? '小窓を閉じる' : '小窓で表示';
      if (btn.title !== label) {
        btn.title = label;
        btn.setAttribute('aria-label', label);
        btn.querySelector('i').className = _active ? 'bi bi-pip-fill' : 'bi bi-pip';
        btn.querySelector('span').textContent = label;
      }
    }
    _dock?.classList.toggle('pip-active', _active);
  }

  const observer = new MutationObserver(sync);

  // canvas の映像が生きていると、ブラウザは「戻る」用にページを残さず、戻っても再生が
  // 再開しない（player.js の pageshow）。離れるときに片付け、戻ったら作り直す。
  window.addEventListener('pagehide', () => {
    _left = true;
    if (!_video) return;
    clearInterval(_redrawTimer);
    _redrawTimer = null;
    _active = false;
    _dock?.classList.remove('pip-active');
    _video.srcObject.getTracks().forEach((track) => track.stop());
    _video.srcObject = null;
    _video.remove();
    _video = null;
    _ctx = null;
  });
  window.addEventListener('pageshow', () => {
    _left = false;
    sync();
  });

  function init() {
    const dock = byId('playerDock');
    if (dock && dock !== _dock) {
      _dock = dock;
      observer.disconnect();
      observer.observe(dock, {
        childList: true,
        characterData: true,
        subtree: true,
        attributes: true,
        attributeFilter: ['class'],
      });
    }
    sync();
  }

  window.togglePip = togglePip;
  document.addEventListener('turbo:load', init);
  if (document.readyState !== 'loading') init();
  else document.addEventListener('DOMContentLoaded', init);
})();
