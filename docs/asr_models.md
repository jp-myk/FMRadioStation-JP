# 音声認識モデルと speech.cpp への移行

字幕生成に使う音声認識（ASR）モデルの一覧と選び方、旧構成からの変更点をまとめる。
速度と精度の測定結果は [asr_benchmark.md](asr_benchmark.md)、モジュールの内部構成は
[asr_core/README.md](../src/fm_radio_station/asr_core/README.md) を参照。

## 変更の概要（2026-12-27）

| 項目 | 変更前 | 変更後 |
|---|---|---|
| 既定モデル | `parakeet-tdt-0.6b-ja` | `haas-ja-v1.5` |
| ランタイム | parakeet.cpp と llama.cpp の 2 種類 | [speech.cpp](https://github.com/nyosegawa/speech.cpp) v0.20.1 に統一 |
| 実行方法 | 発話区間ごとに CLI を起動し、毎回モデルを読み込む | 常駐ワーカーがモデルを保持したまま順に認識する |
| モデルの用意 | parakeet-ja は手元で変換（torch / NeMo が必要） | すべて変換済み GGUF をダウンロードし、SHA-256 を検証 |
| 音声区間検出（VAD） | 発話を検出できず、字幕が 10 秒の固定区切りになっていた | 発話ごとに区切る（[下記](#vad-の修正)） |

以前から選べた 3 モデルも、同じキー名のまま speech.cpp で使える。

## モデル一覧

| キー（`config/asr.yaml` の `model:`） | 言語 | サイズ | ライセンス | 特徴 |
|---|---|---|---|---|
| `haas-ja-v1.5`（既定） | 日本語 | 0.68GB | Apache-2.0 | 句読点つき。固有名詞の登録とフィラー除去に対応 |
| `parakeet-tdt-0.6b-ja` | 日本語 | 0.66GB | CC-BY-4.0 | 旧既定モデル |
| `nemotron-3.5-asr-streaming-0.6b` | 多言語 | 0.68GB | OpenMDW-1.1 | 日本語以外も認識できる |
| `qwen3-asr-1.7b` | 多言語 | 2.18GB | Apache-2.0 | 出てきそうな用語を `prompt` で渡せる。ほかより重い |
| `vibevoice-asr-streaming-7b` | 多言語 | 5.86GB | MIT | 話者の番号つき。VRAM 8GB の NVIDIA GPU と専用サーバーが必要（[下記](#話者を区別するモデルvibevoice)） |

ライセンスは配布元の表記（2026-12-27 確認）。配布元:
[Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) /
[Parakeet](https://huggingface.co/nvidia/parakeet-tdt_ctc-0.6b-ja) /
[Nemotron](https://huggingface.co/nvidia/nemotron-3.5-asr-streaming-0.6b) /
[Qwen3-ASR](https://huggingface.co/Qwen/Qwen3-ASR-1.7B)。
VibeVoice は [本家](https://huggingface.co/microsoft/VibeVoice-ASR-Streaming-7B) と [GGUF](https://huggingface.co/audio-cpp/VibeVoice-ASR-Streaming-7B-GGUF)（q4_k）。
ほかの GGUF は [sakasegawa](https://huggingface.co/sakasegawa) の Q8_0 版を使い、取得するリビジョンは
`scripts/install_models.sh` で固定している。

## モデルの切り替えと設定

Web UI の「詳細設定」→「字幕設定」で選んで「変更」を押す。再起動は要らない。

<img src="../images/radio_settings.png" alt="字幕設定でモデルを選ぶ画面" width="640">

- 今のモデルを解放し終えてから、新しいモデルを読み込む。2 つが同時にメモリに載ることはない。
  解放を確かめられないとき（VibeVoice のサーバーが応答しないなど）は変更を中止し、画面に理由を出す。
  その場合は `docker compose restart audio-cpp` でサーバーを再起動してから、もう一度変更する。
- 再生中に変更しても音声は止まらず、それまでの字幕も残る。
- 録音の字幕を生成している間は変更できない。取得していないモデルは選べない。
- 読み込みに失敗すると、元のモデルに戻って理由を表示する。
- 選択は `data/settings.json` に保存され、`config/asr.yaml` の `model:` より優先される。
- 5 分使わないとモデルを解放し、次に使うときに読み込み直す。

画面で一度も選んでいなければ `config/asr.yaml` の `model:` を使う。変えたら Web UI を再起動する。

```yaml
asr:
  model: parakeet-tdt-0.6b-ja
  device: auto   # auto | gpu | cpu | `speech devices` が表示する名前
```

`device: auto` は使える GPU があれば GPU を選ぶ。選択肢は次のコマンドで確認できる。

```bash
.cache/speech.cpp/bin/speech devices
```

Haas-ja-v1.5 の `options:` で主に使うもの:

- `transcript_mode`: `verbatim` は言ったとおりに書く（既定）。`intended` はフィラーや言い直しを除く。
- `keywords`: 固有名詞の補正。1 行に 1 語、`表記=読み,読み` で書く。登録した語が話されていない箇所の
  文字も変わることがあるので、必要な語だけにする。

モデルごとの全オプションは `speech info <GGUF>` で表示できる。

## 話者を区別するモデル（VibeVoice）

`vibevoice-asr-streaming-7b` は、認識と同時に話者を推定する。字幕は `話者0：こんばんは。` の形になり、
API の `speaker` にも番号が入る。番号はモデルが付けた値で、0 から始まる。導入手順は
[README](../README.ja.md#話者を区別する字幕vibevoice任意) を参照。

<img src="../images/radio_speakers.png" alt="話者の番号がついた字幕（内容は説明用）" width="640">

speech.cpp が対応していないため、[audio.cpp](https://github.com/0xShug0/audio.cpp) のサーバーを別の
コンテナ（`docker-compose.yaml` の `audio-cpp`）で動かす。ほかのモデルと違い、VAD で区切らずに音声を
流し続ける。

- 約 3 秒ごとにまとめて結果が出るので、字幕は数秒遅れる。
- 結果に時刻が付かない。録音の字幕の時刻は、送った音声の位置から求めた約 3 秒単位の目安になる。
- 同時に扱える音声は 1 本。録音の字幕を生成している間、ライブ字幕は待つ。
- `[Noise]` のような音の印は、字幕には出さない。
- 過去の文脈は最大 4096 ステップ（発話約 10 分）まで使う。`config/audio_cpp_server.json` の
  `max_history_steps` を小さくすると、GPU メモリの使用量が減る。
- サーバーは `docker compose up -d` で Web UI と一緒に起動する（`.env` の `COMPOSE_PROFILES=vibevoice`）。
  起動しただけではモデルを読み込まない。
- サーバーに認証はない。このマシンの中からだけ接続できるようにしてある。
- 別の場所のサーバーを使う場合は、環境変数 `AUDIO_CPP_URL` で URL を指定する。

## 旧構成からの移行手順

1. ランタイムとモデルを入れる。Docker ではランタイムがイメージに入るので、1 行目の代わりに
   `docker compose build` を実行する。

   ```bash
   ./scripts/install_speech_cli.sh
   ./scripts/install_models.sh
   ```

2. `config/asr.yaml` を独自に編集していた場合は、新しい形式に直す。
   `backend: parakeet_cpp` / `llama_mtmd` は廃止した。残っていると `未知の ASR backend` エラーになり、
   字幕を生成できない。

   | 旧項目 | 新しい書き方 |
   |---|---|
   | `backend: parakeet_cpp` / `llama_mtmd` | `backend: speech_cpp` |
   | `filename: *.gguf` | `filename: speech.cpp/*.gguf`（speech.cpp 用のファイル） |
   | `decoder`、`mmproj` | 不要（削除する） |
   | `language: ja-JP` / `Japanese` | `language: ja` または `auto` |
   | `prompt: ...` | `options:` の下に `prompt: ...` |

3. 環境変数を使っていた場合は置き換える。

   | 旧 | 新 |
   |---|---|
   | `PARAKEET_CPP_BIN`、`LLAMA_MTMD_BIN` | `SPEECH_CPP_BIN` |
   | `PARAKEET_MODEL`、`QWEN_ASR_MODEL` | `SPEECH_CPP_MODEL` |
   | `QWEN_ASR_MMPROJ`、`PARAKEET_GGUF_URL`、`NEMOTRON_GGUF_FILE`、`NEMOTRON_GGUF_URL` | 廃止 |

4. 不要になったファイルを消す（任意）。`data/models/` 直下の旧 `*.gguf` と、
   `.cache/parakeet.cpp/`、`.cache/llama.cpp/` はもう使わない。

旧 GGUF は speech.cpp では読み込めない。`Qwen3-ASR-1.7B-Q8_0.gguf` は新旧で名前が同じだが中身が違うため、
新しいファイルは `data/models/speech.cpp/` に分けて置く。

## VAD の修正

- **発話を検出できない不具合**: Silero VAD は、512 サンプルの各フレームの前に直前 64 サンプルを付けた
  576 サンプルを入力に取る。以前は 512 サンプルだけを渡していた。エラーは出ないが発話確率が常に
  ほぼ 0 になり、発話が 1 つも見つからなかった。
- **ライブ字幕の重複**: VAD が動くようになると、長い発話の途中で 10 秒の固定区切り
  （`live_fallback_segment_sec`）も働き、同じ音声を二重に認識した。発話の途中では固定区切りを
  行わないようにした。

## 既知の制約

- VibeVoice は、短い発話や雑音の多い音声を外国語として認識することがある（[測定結果](asr_benchmark.md#vibevoice話者の推定)）。
- Haas と Parakeet は、複数の文を含む長い区間で文を丸ごと落とすことがある。文が欠ける場合は、
  `config/vad.yaml` の `max_speech_duration_s` か `min_silence_duration_ms` を小さくして区間を短くする。
- Web UI の Docker イメージは CPU 版で、GPU は使わない（VibeVoice のサーバーは GPU を使う）。
- 実放送の受信音声では、動作と認識精度をまだ確認していない。
