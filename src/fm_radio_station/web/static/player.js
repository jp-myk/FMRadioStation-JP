// ============================================================
// 常駐ラジオプレーヤー（全ページで生存）
// ------------------------------------------------------------
// プレーヤー DOM（#playerDock）は layout.html に置き data-turbo-permanent で
// ページ遷移をまたいで保持される。本スクリプトは <head> から一度だけ評価され、
// 必要な関数を window に公開する（カードの onclick やサイドバーの再起動ボタン、
// 字幕トグルから呼ばれる）。ASR の状態/可否は /api/asr で自己初期化する。
// ============================================================
(function () {
  let _streamRequestId = 0;    // 各 playStream 呼び出しに一意なID
  let _activeStationId = null; // 現在アクティブなステーション（接続中含む）
  let _lastStation = null;     // 最後に再生したステーション情報（再起動用）
  // スマホは回線やバッファの都合で音が出るまで時間がかかる。つながらない・途中で切れた
  // ときは、この時間まで自動でつなぎ直し、それでもだめなら諦める。
  const CONNECT_TIMEOUT_MS = 10 * 60 * 1000;
  const RETRY_MAX_MS = 10 * 1000;
  // 再生の途中で音がこの時間まったく進まず、データも届かなければ、つなぎ直す。
  // 回線が黙って切れたときは、ブラウザがなかなかエラーを知らせないため。
  const NO_DATA_MS = 60 * 1000;
  // サーバーがこの画面からの再接続を見分け、前の配信を引き継ぐための ID
  // （crypto.randomUUID は http の LAN では使えない）。タブを再読み込みしても変えない。
  const _clientId = (() => {
    const fresh = Date.now().toString(36) + Math.random().toString(36).slice(2);
    try {
      const saved = sessionStorage.getItem('streamClientId') || fresh;
      sessionStorage.setItem('streamClientId', saved);
      return saved;
    } catch (_) { return fresh; }
  })();
  let _retryTimer = null;
  let _dataWatch = null;
  let _transcriptTimer = null; // 字幕ポーリングの interval
  let _transcriptStation = null;
  let _asrCursor = 0;          // 取得済みセグメント数
  let _asrEnabled = false;     // 自動字幕 ON/OFF（/api/asr で同期）
  let _asrAvailable = false;   // 音声認識が利用可能か（モデル/CLI 有無）

  const byId = (id) => document.getElementById(id);

  function renderAsrToggle() {
    const wrap = byId('asrToggleWrap');
    const toggle = byId('asrToggle');
    const label = byId('asrToggleLabel');
    if (wrap) wrap.classList.toggle('d-none', !_asrAvailable);
    if (!toggle || !label) return;
    toggle.checked = _asrEnabled;
    label.textContent = _asrEnabled ? 'ON' : 'OFF';
    label.className = _asrEnabled ? 'text-info' : 'text-secondary';
  }

  function showAsrOff() {
    const panel = byId('transcriptPanel');
    const body = byId('transcriptBody');
    if (panel && !panel.classList.contains('d-none') && body) {
      body.innerHTML = '<div class="transcript-empty">自動字幕はオフです</div>';
    }
  }

  function toggleAsr(enabled) {
    const toggle = byId('asrToggle');
    const next = typeof enabled === 'boolean' ? enabled : !_asrEnabled;
    if (toggle) toggle.disabled = true;
    fetch('/api/asr', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: next, station_id: _activeStationId }),
    })
      .then((r) => r.json())
      .then((data) => {
        _asrEnabled = data.enabled;
        renderAsrToggle();
        if (_activeStationId) {
          if (_asrEnabled) startTranscript(_activeStationId);
          else { stopTranscript(); showAsrOff(); }
        }
      })
      .catch(() => { renderAsrToggle(); })
      .finally(() => { if (toggle) toggle.disabled = false; });
  }

  function syncAsrState() {
    // 別タブでの変更等に追従して状態/可否を同期する。
    fetch('/api/asr')
      .then((r) => r.json())
      .then((data) => {
        _asrEnabled = !!data.enabled;
        _asrAvailable = !!data.available;
        renderAsrToggle();
      })
      .catch(() => {});
  }

  function startTranscript(stationId) {
    if (!_asrEnabled || !_asrAvailable) return;
    if (_transcriptTimer && _transcriptStation === stationId) return;
    stopTranscript();
    _transcriptStation = stationId;
    _asrCursor = 0;
    const panel = byId('transcriptPanel');
    const body = byId('transcriptBody');
    if (!panel || !body) return;
    body.innerHTML = '<div class="transcript-empty">認識待機中...</div>';
    panel.classList.remove('d-none');
    const myRequestId = _streamRequestId;
    let unavailableShown = false;
    let hasText = false;

    const poll = () => {
      if (myRequestId !== _streamRequestId) { stopTranscript(); return; }
      // Turbo 遷移で body が差し替わるため、参照はキャッシュせず毎回引き直す。
      const body = byId('transcriptBody');
      if (!body) return;
      fetch('/api/transcript/' + stationId + '?since=' + _asrCursor)
        .then((r) => r.json())
        .then((data) => {
          if (myRequestId !== _streamRequestId) return;
          if (data.enabled === false) {
            if (!unavailableShown) { showAsrOff(); unavailableShown = true; }
            return;
          }
          if (data.available === false) {
            if (!unavailableShown) {
              body.innerHTML = '<div class="transcript-empty">音声認識は利用できません</div>';
              unavailableShown = true;
            }
            return;
          }
          unavailableShown = false;
          // 再接続でサーバー側の字幕が最初からになったら、読み取り位置も戻す
          if (data.cursor < _asrCursor) { _asrCursor = 0; return; }
          if (data.segments && data.segments.length) {
            if (!hasText) { body.innerHTML = ''; hasText = true; }
            for (const s of data.segments) {
              const line = document.createElement('div');
              line.className = 'transcript-line';
              // 話者を推定するモデルのときだけ付く（asr_core の format_speaker_text と同じ形式）
              line.textContent = s.speaker != null ? `話者${s.speaker}：${s.text}` : s.text;
              body.appendChild(line);
            }
            _asrCursor = data.cursor;
            body.scrollTop = body.scrollHeight;
          }
        })
        .catch(() => {});
    };
    poll();
    _transcriptTimer = setInterval(poll, 1500);
  }

  function stopTranscript() {
    if (_transcriptTimer) { clearInterval(_transcriptTimer); _transcriptTimer = null; }
    _transcriptStation = null;
  }

  function clearStreamTimers() {
    if (window._streamTimeout) { clearTimeout(window._streamTimeout); window._streamTimeout = null; }
    if (_retryTimer) { clearTimeout(_retryTimer); _retryTimer = null; }
    if (_dataWatch) { clearInterval(_dataWatch); _dataWatch = null; }
  }

  function clearAudioHandlers(audio) {
    audio.onerror = null;
    audio.oncanplay = null;
    audio.onplaying = null;
    audio.onwaiting = null;
    audio.onstalled = null;
    audio.onended = null;
  }

  function playStreamFromCard(cardEl, btnEl) {
    const d = cardEl.dataset;
    playStream(d.stationId, d.stationName, d.title, d.isRecording === 'true', btnEl);
  }

  function playStream(stationId, stationName, title, isRecording, btnEl) {
    const myRequestId = ++_streamRequestId;
    const wasActive = _activeStationId !== null;
    _activeStationId = stationId;
    _lastStation = { id: stationId, name: stationName, title, isRecording };

    const audio = byId('streamAudio');
    const bar = byId('nowPlayingBar');
    const spinner = byId('connectingSpinner');
    const statusText = byId('connectingStatus');
    const errMsg = byId('streamError');
    const badge = byId('nowPlayingBadge');

    if (!audio.paused) { audio.pause(); }
    clearStreamTimers();
    clearAudioHandlers(audio);
    let retries = 0;
    audio.removeAttribute('src');
    audio.load();

    const playLabel = isRecording ? '録音から再生' : '再生';
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.innerHTML = '<span class="spinner-border spinner-border-sm me-1" role="status"></span>接続中...';
    }
    function resetBtn() {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.innerHTML = '<i class="bi bi-play-fill me-1"></i>' + playLabel;
      }
    }

    function showError(message) {
      if (myRequestId !== _streamRequestId) return;
      clearStreamTimers();
      clearAudioHandlers(audio);
      audio.pause();
      audio.removeAttribute('src');
      audio.load();  // 接続を閉じ、サーバーにチューナーを解放させる
      spinner.classList.add('d-none');
      statusText.textContent = '';
      bar.classList.remove('bar-connecting');
      errMsg.innerHTML = '<i class="bi bi-exclamation-triangle me-1"></i>' + message;
      errMsg.className = 'text-danger small';
      _activeStationId = null;
      stopTranscript();
      byId('transcriptPanel').classList.add('d-none');
      resetBtn();
      window._streamTimeout = setTimeout(() => {
        bar.classList.add('d-none');
        window._streamTimeout = null;
      }, 4000);
    }

    function onConnected() {
      if (myRequestId !== _streamRequestId) return;
      clearStreamTimers();
      if (!isRecording) watchData();
      spinner.classList.add('d-none');
      statusText.textContent = '';
      bar.classList.remove('bar-connecting');
      errMsg.className = 'd-none';
      resetBtn();
      // 再生中は字幕枠を常に表示し、トグルへ常に到達できるようにする
      // （ASR OFF で再生開始しても ON に戻せる）。
      byId('transcriptPanel').classList.remove('d-none');
      if (_asrEnabled) startTranscript(stationId);
      else showAsrOff();
    }

    byId('nowPlayingTitle').textContent = title;
    byId('nowPlayingStation').textContent = stationName;
    badge.innerHTML = isRecording
      ? '<i class="bi bi-record-fill"></i> REC'
      : '<i class="bi bi-broadcast-pin"></i> LIVE';
    errMsg.className = 'd-none';
    errMsg.innerHTML = '';
    spinner.classList.remove('d-none');
    statusText.textContent = 'ストリーム確認中...';
    bar.classList.remove('d-none');
    bar.classList.add('bar-connecting');

    // CONNECT_TIMEOUT_MS の間に一度も音が出なければ諦める。つながると解除される。
    function armTimeout() {
      if (window._streamTimeout) return;
      window._streamTimeout = setTimeout(() => {
        if (myRequestId !== _streamRequestId) return;
        showError('接続タイムアウト（ストリーミングが開始されませんでした）');
      }, CONNECT_TIMEOUT_MS);
    }

    // 再生位置か受信済みの末尾が進んでいるかを見る。遅くても届いている間は待ち続ける。
    // （Chrome は長さの決まらない配信で buffered を更新しないので、再生位置も要る）
    function watchData() {
      let last = '';
      let since = Date.now();
      _dataWatch = setInterval(() => {
        if (myRequestId !== _streamRequestId) return;
        const ranges = audio.buffered;
        const now = audio.currentTime + '/' + (ranges.length ? ranges.end(ranges.length - 1) : 0);
        if (now !== last || audio.paused) { last = now; since = Date.now(); return; }
        if (Date.now() - since >= NO_DATA_MS) reconnect();
      }, 1000);
    }

    // 切れたり断られたりしたら、間隔を空けてつなぎ直す。
    function reconnect() {
      if (myRequestId !== _streamRequestId || _retryTimer) return;
      clearAudioHandlers(audio);
      if (_dataWatch) { clearInterval(_dataWatch); _dataWatch = null; }
      armTimeout();
      spinner.classList.remove('d-none');
      bar.classList.add('bar-connecting');
      statusText.textContent = '再接続しています...';
      _retryTimer = setTimeout(() => {
        _retryTimer = null;
        startFetch();
      }, Math.min(1000 * 2 ** retries++, RETRY_MAX_MS));
    }

    const startFetch = () => {
      if (myRequestId !== _streamRequestId) return;
      armTimeout();
      fetch('/api/stream-status/' + stationId)
        .then((r) => r.json())
        .then((status) => {
          if (myRequestId !== _streamRequestId) return;
          if (!status.available) { showError(status.reason); return; }
          statusText.textContent = retries ? '再接続しています...' : '接続中...';

          audio.onerror = reconnect;
          // 生放送に終わりはないので、終わったなら途中で切れている。録音からの再生は終わりがある。
          audio.onended = isRecording ? null : reconnect;
          audio.onwaiting = function () {
            if (myRequestId !== _streamRequestId) return;
            spinner.classList.remove('d-none');
            statusText.textContent = 'バッファリング中...';
          };
          audio.onstalled = function () {
            if (myRequestId !== _streamRequestId) return;
            spinner.classList.remove('d-none');
            statusText.textContent = '接続が遅延しています...';
          };
          audio.oncanplay = function () { onConnected(); };
          audio.onplaying = function () { retries = 0; onConnected(); };

          audio.src = '/stream/' + stationId + '?asr=' + (_asrEnabled ? '1' : '0') + '&client=' + _clientId;
          const playPromise = audio.play();
          if (playPromise !== undefined) {
            playPromise.catch((err) => {
              if (err.name === 'AbortError') return;
              if (myRequestId !== _streamRequestId) return;
              // ブラウザが再生を許可しないときは、つなぎ直しても変わらない
              if (err.name === 'NotAllowedError') showError('再生エラー: ' + err.message);
              else reconnect();
            });
          }
        })
        .catch(reconnect);
    };

    if (wasActive) {
      fetch('/api/stop-stream', { method: 'POST' }).finally(() => startFetch());
    } else {
      startFetch();
    }
  }

  function stopStream() {
    ++_streamRequestId;
    _activeStationId = null;
    _lastStation = null;
    const audio = byId('streamAudio');
    clearStreamTimers();
    clearAudioHandlers(audio);
    audio.pause();
    audio.src = '';
    const bar = byId('nowPlayingBar');
    bar.classList.add('d-none');
    bar.classList.remove('bar-connecting');
    byId('connectingStatus').textContent = '';
    stopTranscript();
    byId('transcriptPanel').classList.add('d-none');
    fetch('/api/stop-stream', { method: 'POST' }).catch(() => {});
  }

  function restartStream() {
    if (!_lastStation) {
      fetch('/api/stop-stream', { method: 'POST' }).catch(() => {});
      return;
    }
    const { id, name, title, isRecording } = _lastStation;
    fetch('/api/stop-stream', { method: 'POST' })
      .finally(() => playStream(id, name, title, isRecording, null));
  }

  // 固定 dock の高さ分だけ本文の下に余白を確保し、最終行のカードが dock に隠れない
  // ようにする。dock の高さは状態（空／バーのみ／バー＋字幕）で変わるため動的に追従する。
  function applyDockPadding() {
    const dock = byId('playerDock');
    const main = byId('mainContent');
    if (dock && main) main.style.paddingBottom = dock.offsetHeight + 'px';
  }

  // ---- 公開（inline onclick / 他ページ / サイドバーから呼ぶ） ----
  window.playStream = playStream;
  window.playStreamFromCard = playStreamFromCard;
  window.stopStream = stopStream;
  window.restartStream = restartStream;
  window.toggleAsr = toggleAsr;
  window.syncAsrState = syncAsrState;

  // 初期化（初回・Turbo 遷移ごとにトグル状態を同期＋本文余白を再計算）。dock は
  // permanent なのでハンドラの再バインドは不要だが、mainContent は遷移で差し替わる。
  function init() {
    syncAsrState();
    applyDockPadding();
    // Turbo 遷移後、再生中なら字幕レンダラを現在の DOM ノードへ貼り直す。
    // startTranscript が cursor=0 にリセットしサーバから全セグメントを再描画する。
    if (_activeStationId && _asrEnabled && _asrAvailable && _transcriptStation) {
      stopTranscript();
      startTranscript(_activeStationId);
    }
  }
  document.addEventListener('turbo:load', init);
  if (document.readyState !== 'loading') init();
  else document.addEventListener('DOMContentLoaded', init);

  // ページを離れてもブラウザは「戻る」に備えて接続を保つことがあり、チューナーが
  // 使用中のままになる。離れるときに切り、戻ってきたらつなぎ直す。
  window.addEventListener('pagehide', () => {
    if (!_activeStationId) return;
    ++_streamRequestId;
    const audio = byId('streamAudio');
    clearStreamTimers();
    clearAudioHandlers(audio);
    audio.pause();
    audio.removeAttribute('src');
    audio.load();
  });
  window.addEventListener('pageshow', (e) => {
    if (!e.persisted || !_activeStationId || !_lastStation) return;
    const { id, name, title, isRecording } = _lastStation;
    playStream(id, name, title, isRecording, null);
  });

  // dock の高さ変化（再生開始/停止・字幕表示・ウィンドウ幅変更）に追従。
  if (window.ResizeObserver) {
    const dock = byId('playerDock');
    if (dock) new ResizeObserver(applyDockPadding).observe(dock);
  }
  window.addEventListener('resize', applyDockPadding);
})();
