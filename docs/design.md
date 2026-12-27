# src/fm_radio_station/apps/webui.py — シーケンス図

## 画面

| 放送中 `/on-air` | 番組表 `/programs` | 予約 `/reservations` |
|:---:|:---:|:---:|
| ![放送中](../images/radio_on_air.png) | ![番組表](../images/radio_programs.png) | ![予約](../images/radio_reservations.png) |

| 録音済み `/recorded` | 詳細設定 `/settings` | 字幕の小窓（`static/pip.js`） |
|:---:|:---:|:---:|
| ![録音済み](../images/radio_recorded.png) | ![詳細設定](../images/radio_settings.png) | ![字幕の小窓](../images/radio_pip.png) |

下部の再生バーと字幕（`#playerDock`）は `layout.html` にあり、ページを移動しても残る。番組名はモザイク、字幕は説明用の内容。

## 配信フロー — シーケンス図

時系列での関数呼び出し順を示す。

> 起動ポートは `WEBUI_PORT`（無ければ `PORT`）で指定し、未指定時は 5000 番から 5010 番まで空きを自動探索する。

```mermaid
sequenceDiagram
    actor Browser as ブラウザ
    participant webui as apps/webui.py<br/>stream_audio() / api_stop_stream()
    participant receivers as radio_core/receivers.py<br/>StreamingFM/AMReceiver
    participant transcoder as radio_core/transcoder.py<br/>stream_fd_as_mp3()<br/>stream_growing_wav_as_mp3()
    participant ffmpeg as ffmpeg プロセス
    participant SDR as RTL-SDR ハードウェア<br/>(_sdr_lock 排他)
    participant FIFO as /tmp/radio_stream_*.pcm<br/>名前付き FIFO
    participant WAV as recordings/*.wav<br/>録音中ファイル
    participant asr as asr_core<br/>ThreadedASRSession<br/>(VAD→Segmenter→speech.cpp)

    Browser->>webui: GET /stream/{station_id}?asr=1&client=ID<br/>（asr=0 でこのリクエストの字幕を抑止）

    alt タイムシフト（同局が IN_PROGRESS にある場合）
        webui->>asr: _start_asr(station_id)（失敗しても配信継続）
        webui->>transcoder: stream_growing_wav_as_mp3(wav_path, is_still_recording, on_pcm=_on_pcm)
        transcoder->>ffmpeg: Popen(ffmpeg -f s16le -ar 16000 -ac 1 -i pipe:0 -f mp3 -b:a 64k -)
        transcoder->>transcoder: feed() daemon スレッド起動
        webui-->>Browser: StreamingResponse(generate(), media_type="audio/mpeg")
        loop feed() daemon スレッド
            transcoder->>WAV: open(wav_path).seek(44).read(4096)
            transcoder->>asr: on_pcm(pcm_chunk) → feed()/poll() → _asr_transcript 追記
            transcoder->>ffmpeg: stdin.write(pcm_chunk)
            ffmpeg-->>Browser: stdout.read(4096) → MP3 yield
        end
        Note over transcoder,WAV: is_still_recording() が False になると feed() 終了 → ffmpeg 完了 → _stop_asr()

    else ライブ（通常）
        webui->>webui: _claim_sdr(client)（同じ画面の古い配信を止め、_sdr_lock を取得）
        webui->>FIFO: os.mkfifo(fifo_path)
        webui->>FIFO: os.open(O_RDONLY|O_NONBLOCK) → rfd
        webui->>receivers: StreamingFMReceiver(freq, 2.4e6, fifo_path, desired_audio_rate=16000, gain=40)<br/>または StreamingAMReceiver(同シグネチャ)
        webui->>receivers: receiver.start()
        webui->>asr: _start_asr(station_id)（失敗しても配信継続）
        receivers->>SDR: osmosdr.source 初期化・IQ サンプル取得開始
        receivers-->>FIFO: int16 PCM 書き込み（連続）
        webui-->>Browser: StreamingResponse(generate(), media_type="audio/mpeg")
        Note over webui,Browser: generate() ジェネレータが走り始める
        webui->>transcoder: stream_fd_as_mp3(rfd, on_pcm=_on_pcm)
        transcoder->>ffmpeg: Popen(ffmpeg -f s16le -ar 16000 -ac 1 -i pipe:0 -f mp3 -b:a 64k -)
        transcoder->>transcoder: feed() daemon スレッド起動<br/>（先頭 3 秒は無音で GNU Radio 起動待ち）
        loop PCM → MP3 変換ループ
            FIFO-->>transcoder: read(4096) PCM チャンク
            transcoder->>asr: on_pcm(pcm_chunk) → feed()/poll() → _asr_transcript 追記
            transcoder->>ffmpeg: stdin.write(pcm_chunk)
            ffmpeg-->>Browser: stdout.read(4096) → MP3 yield
        end
    end

    Note over asr: ThreadedASRSession（feed/poll/stop）内: VAD(silero) → SpeechSegmenter<br/>→ speech.cpp の常駐ワーカー(別プロセス) → final テキストを _asr_transcript に蓄積

    par 自動字幕ポーリング（再生中、別リクエストで並行）
        loop 1.5 秒間隔（onConnected〜stopStream）
            Browser->>webui: GET /api/transcript/{station_id}?since=N
            webui-->>Browser: {station_id, available, enabled, active, segments[since:], cursor}
            Browser->>Browser: 新セグメントを字幕パネルへ追記・自動スクロール
        end
    end

    Browser->>webui: POST /api/stop-stream
    webui->>receivers: receiver.stop() / receiver.wait()
    webui->>receivers: del receiver → rtlsdr_close()
    webui->>asr: _stop_asr()（ThreadedASRSession.stop()）
    webui->>FIFO: os.unlink(fifo_path)
    webui->>webui: _sdr_lock.release()
```

### タイムシフト

- `stream_audio()` が `IN_PROGRESS_RECORDINGS` に同局を検出 → `stream_from_recording()` 経由で `stream_growing_wav_as_mp3()` を呼ぶ
- `feed()` daemon スレッドが WAV の 44 バイト目（PCM 本体）から 4096 B ずつ読んで ffmpeg stdin へ送り続ける
- `is_still_recording()` が `False` になった時点で `feed()` が終了 → ffmpeg が完了 → ストリーム終了

### ライブ

- `stream_audio()` が `_sdr_lock` を取得 → FIFO 作成 → `StreamingFMReceiver` / `StreamingAMReceiver` を生成・`.start()`
- GNU Radio（osmosdr）が RTL-SDR から IQ サンプルを取得し、復調・リサンプル後の int16 PCM を FIFO に書き込み続ける
- `stream_fd_as_mp3(rfd)` が ffmpeg を Popen し、`feed()` daemon スレッドが FIFO → ffmpeg stdin → MP3 → ブラウザへ yield する
- 先頭 3 秒は無音を ffmpeg stdin に流し、GNU Radio の起動遅延によるブラウザ側のバッファ枯渇を防ぐ

#### 配信経路は 2 系統（標準 / Safari）

`stream_audio()` はクライアント判定（`_needs_mp3`）で配信経路を分ける。タイムシフトの `stream_from_recording()` も同様。

- **標準経路** — 上記の通り `transcoder.stream_fd_as_mp3()`（ライブ）/ `stream_growing_wav_as_mp3()`（タイムシフト）を経由。ffmpeg は `-b:a 64k`、無音プリアンブルは 3 秒。
- **Safari など MP3 必須クライアント経路** — transcoder を介さず webui 内で直接 ffmpeg を Popen するインライン実装。エンコードは `-q:a 5`、無音プリアンブルは 2 秒。挙動（PCM タップ＝字幕、FIFO/WAV 読み出し）は標準経路と同等。

### 停止

- `POST /api/stop-stream` で `receiver.stop()/wait()` → `del receiver`（`rtlsdr_close()` 発火）→ `_stop_asr()` → FIFO 削除 → `_sdr_lock.release()`
- 切断（タブを閉じた、回線が切れたなど）は `CleanupStreamingResponse` が検知し、`_cleanup_stream(station_id, recv_ref, fifo_path)` を呼ぶ。receiver の `stop()/wait()` → `del`（`rtlsdr_close()` 発火）→ `_sdr_lock.release()` → FIFO 削除 → `_stop_asr()` までまとめて行う
  - Starlette の `StreamingResponse` は、切断時に同期ジェネレータを途中で放置する。`generate()` の `finally` だけに頼ると、チューナーを握ったままになる
  - 受け取り手がいなくなると FIFO が詰まり、GNU Radio は書き込みで止まって `wait()` から戻らない。`_stop_receiver()` が FIFO を読み捨てながら止める
- タイムシフトの `generate()` の `finally` は SDR / FIFO を持たないため `_stop_asr()` のみを呼ぶ

### 再接続

- ブラウザは音が出るまで最大 10 分待つ（`CONNECT_TIMEOUT_MS`）。エラーや切断では、1〜10 秒の間隔で自動的につなぎ直す。音が出ないまま 10 分たつと諦める
- 再生の途中で、再生位置も受信済みの範囲も 60 秒進まなければ、つなぎ直す（回線が黙って切れると、ブラウザはエラーを出さないことがある）
- iPhone の Safari などは、前の接続を閉じきる前に同じ URL へ再びつなぐことがある。`client`（タブごとの ID）が同じなら、409 にせず前の配信を止めて引き継ぐ。別の端末からの要求は 409 で断る
- ページを離れるとき（`pagehide`）は接続を切る。ブラウザが「戻る」用にページを残すと、接続も残ってチューナーが空かないため
- `<audio>` は `preload="none"`。Turbo がページ遷移で要素を複製するとき、複製側が配信を二重に要求するのを防ぐ

### 音声認識モデルの切り替え

- 「詳細設定」（`/settings`）が `GET/PUT /api/settings/asr` を使う。`PUT` は 202 を返し、切り替えは裏で進む
- `asr_core.ModelManager` を Web UI 全体で 1 つ持ち、ライブ字幕と録音の字幕生成が同じモデルを共有する。切り替えは、ライブ字幕の停止 → 今のモデルの解放完了 → 新しいモデルの読み込み → ライブ字幕の再開、の順
- 読み込みに失敗したら元のモデルに戻す。5 分使わなければ解放する
- 解放は `ASRBackend.release()` で確かめる。確かめられなければ変更を中止し、次のモデルを読み込まない（載ったままのモデルを使い続ける）
- 読み込みの直前にも、audio.cpp のサーバーに残っている別のモデルを解放する（`release_other_models()`）。Web UI だけが再起動すると、サーバーにはモデルが残るため
  - audio.cpp は、読み込みの途中で接続を切られても最後まで読み込み、その間に解放を頼まれると何もせずに 200 を返す。`_maybe_loading` で読み込み中の可能性を覚えておき、載るのを待って解放する

### 自動字幕（ASR）

- ライブ／タイムシフト両分岐で `_start_asr(station_id)` を呼び、`transcoder` に `on_pcm=_on_pcm` を渡す（リクエストの `asr=0` 指定時は渡さない）
- `feed()` が ffmpeg に送るのと同じ PCM チャンクを `_on_pcm` がタップ → `ThreadedASRSession.feed()` へ給餌し、`poll()` 結果を `_asr_transcript` に蓄積。`ThreadedASRSession` は背景 asyncio ループ上の `asr_core.StreamingASRService`（`push_audio()/get_results()/aclose()`）を駆動する同期ファサード
- `asr_core` 内部: silero-vad → `SpeechSegmenter`（無音 300ms / 最大 18s で確定。値は `config/vad.yaml`）→ speech.cpp の常駐ワーカー（既定 `haas-ja-v1.5`、`config/asr.yaml`）→ final テキスト
  - モデルは `config/asr.yaml` で切替可能（いずれも speech.cpp で動く。[asr_models.md](asr_models.md) 参照）。ワーカーは配信開始時に裏でモデルを読み込み、局の切替・停止時に終了する
  - VAD が発話を検出しない間は、一定以上の音量がある音声を 10 秒ごとに区切って認識する（`live_fallback_segment_sec`）。発話の途中では字幕が重複するため区切らない
- ブラウザは `onConnected` 後に `GET /api/transcript/{station_id}?since=N` を 1.5 秒間隔でポーリングし、新セグメントを下部の字幕パネルへ追記する（配信の MP3 ストリームとは別リクエスト）
  - レスポンスは `{station_id, available, enabled, active, segments, cursor}`。`available` は ASR セッション稼働中か、`enabled` は `ASR_ENABLED` の状態。要求局が現在の配信局と異なる場合は `active:false, segments:[], cursor:0` を返す
- 字幕の小窓（Picture-in-Picture）は `static/pip.js` が担う。局名・番組名・字幕を canvas に描き、`captureStream()` の映像を `<video>` に流して動画用 PiP に出す
  - 要素をそのまま小窓に出せる Document PiP は HTTPS / localhost 限定でスマホにも無いため、LAN 内の http 接続でも動くこの方式にした。小窓は表示専用で、音声は `#streamAudio` のまま
  - 表示内容は `player.js` が更新する `#playerDock` の DOM を `MutationObserver` で読む（`player.js` 側に PiP の処理は無い）。裏に回っても更新が続くよう、`requestAnimationFrame` は使わない
  - `<video>` は `<body>` の外（`<html>` 直下）に置く。Turbo の遷移で DOM から外れて小窓が閉じるのを防ぐため
  - ページを離れるとき（`pagehide`）は映像を止めて `<video>` を捨てる。canvas の映像が生きていると、ブラウザは「戻る」用にページを残さず、戻っても再生が再開しない（小窓を開いたまま離れた場合は、Chrome の制限で再開しない）
- `vibevoice-asr-streaming-7b` だけは VAD を使わず、`ContinuousASRService` が audio.cpp のサーバーへ音声を流し続ける。返ってくる差分テキストは `SpeakerLineAssembler` が話者ごとの行に組み立て、`segments` の `speaker` に番号を入れる
- silero モデル / speech.cpp バイナリ未設置や依存欠如では `_start_asr` が握りつぶされ、**字幕は出ないが配信は正常**（graceful degradation、`ASR_ENABLED=0` で無効化可）
