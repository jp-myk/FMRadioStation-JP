# asr_core — VAD + 音声認識（ASR）モジュール

ラジオの音声ストリームを **silero-vad（VAD）→ 発話セグメント化 → speech.cpp（ASR）**
の順で処理し、確定テキストを返す非同期モジュール。

```
audio stream (1s int16 PCM)
  → VAD (silero-vad / onnxruntime, 512 sample/frame)
  → SpeechSegmenter (無音終端 / 最大長で確定)
  → ASR (既定 Haas-ja-v1.5 via speech.cpp, 常駐ワーカー)
  → ASRResult (final)
```

入出力は既存パイプラインと同じ **16kHz / mono / int16 PCM**（`radio_core/transcoder.py`）。

## 使い方（WebUI 側）

```python
from fm_radio_station.asr_core import StreamingASRService, ASRConfig

asr = StreamingASRService(ASRConfig())
await asr.start()

await asr.push_audio(chunk)          # 1秒ごとの int16 PCM bytes を投入（即 return）
results = await asr.get_results()     # たまった list[ASRResult] を回収

await asr.aclose()
# または: async with StreamingASRService(ASRConfig()) as asr: ...
```

`ASRResult`: `segment_id`, `text`, `is_final`(現状常に True), `t_start`, `t_end`, `confidence`。

設計上、`push_audio`（音声入力）と ASR 推論は分離されている。`push_audio` は
キューに置くだけで即返り、内部の consumer タスクが VAD・セグメント化を行い、
確定セグメントの推論は `ThreadPoolExecutor(max_workers=1)` 上で順次実行される
（uvicorn のイベントループを塞がない）。

## 主な設定（`ASRConfig`）

VAD と区間分割の既定値は `config/vad.yaml` から読む。下表はリポジトリ同梱の値。

| 項目 | 既定 | 意味 |
|------|------|------|
| `sample_rate` | 16000 | 入力サンプルレート |
| `vad_frame_samples` | 512 | VAD フレーム長（16kHz で 32ms。silero 標準）|
| `vad_threshold` | 0.4 | speech 判定確率 |
| `silence_end_ms` | 300 | この無音で final 確定 |
| `min_speech_ms` | 250 | 未満は雑音として破棄 |
| `max_segment_sec` | 18 | 超過で強制 cut |
| `speech_pad_ms` | 30 | 検出区間の前後に付ける余白 |
| `context_sec` | 0.5 | セグメント先頭の前方文脈 |
| `live_fallback_segment_sec` | 10.0 | ライブで VAD が発話を検出しないとき、この長さで区切って認識する。発話の途中では働かない |
| `live_fallback_min_rms` | 300.0 | 上の固定区切りの対象にする最低音量（RMS）|
| `asr_model` | `config/asr.yaml` | 使用モデル（下表のキー）|
| `backend` | モデル由来 | ASR バックエンド種別（`speech_cpp`）|
| `speech_bin` / `speech_model` | env・モデル由来 | `speech` コマンド / GGUF のパス |
| `speech_language` / `speech_options` | モデル由来 | 言語（BCP-47 タグか `auto`）/ モデル別オプション |
| `speech_device` / `speech_threads` | `config/asr.yaml` | 実行デバイス（`auto`）/ CPU スレッド数（0 で自動）|
| `asr_timeout_sec` | 120 | 1 区間の認識・モデル読み込みそれぞれの上限 |

### ASR モデルの選択（`config/asr.yaml`）

使用モデルは `config/asr.yaml` の `model:` で選ぶ。各モデルのプロファイルは同ファイルの
`models:` で定義する（`config/vad.yaml` と同じ流儀。`ASR_CONFIG` env でパス上書き可）。
`ASRConfig(asr_model="…")` でコードからも切替でき、GGUF パスや言語が自動で派生する。

| モデル | 備考 |
|--------|------|
| `haas-ja-v1.5` | **既定**。日本語専用・句読点つき。`transcript_mode` と `keywords` に対応 |
| `parakeet-tdt-0.6b-ja` | 日本語専用 |
| `nemotron-3.5-asr-streaming-0.6b` | 多言語 |
| `qwen3-asr-1.7b` | 多言語。`prompt` に対応。1.7B のため他より重い |

`options:` には speech.cpp の要求オプションを書く。使えるものは `speech info <GGUF>` で一覧できる。
モデルに無いオプションを書くと、認識のたびに `unsupported` エラーになる。Haas-ja-v1.5 の主なもの:

- `transcript_mode`: `verbatim`（言ったとおり）/ `intended`（フィラーや言い直しを除く）
- `keywords`: 固有名詞の補正。1 行に 1 語、`表記=読み,読み`（例 `Haas=ハース`）

> Haas と Parakeet は、複数の文を含む長い区間では文を丸ごと落とすことがある（モデルの性質）。
> 区間の長さは VAD（`config/vad.yaml`）とライブ用フォールバック（`live_fallback_segment_sec`）で決まる。

> モデルの比較と旧構成からの移行は [docs/asr_models.md](../../../docs/asr_models.md)、
> 測定結果は [docs/asr_benchmark.md](../../../docs/asr_benchmark.md) を参照。

### バックエンドの動作（`asr/speech_cpp.py`）

`speech worker <GGUF>` を 1 プロセス起動し、モデルを保持したまま各区間を
[JSON Lines](https://github.com/nyosegawa/speech.cpp/blob/v0.20.1/docs/worker.md) で渡す。

- サービス開始時に裏で読み込みを始める。配信の開始は待たせない。
- ワーカーはセッションごと（ライブ）・ファイルごと（字幕生成）に 1 つで、終わると終了させる。
- タイムアウトや異常終了では次の区間で起動し直す。起動に 3 回続けて失敗したら ASR を無効化する。
- バイナリや GGUF が無ければ ASR だけを無効化し、放送再生は継続する。

## セットアップ

### 1. Python 依存

```
pip install -e .   # onnxruntime, numpy を含む
```

### 2. silero-vad ONNX モデル

VAD・ASR のモデルは **`data/models/`** に揃えて置く（`MODELS_DIR` で一括変更、
個別は `SILERO_VAD_ONNX` / `SPEECH_CPP_MODEL` で上書き可）。GGUF はイメージに
焼かず `./data` をマウントして供給するため、小さな VAD onnx も同じ場所に統一している。

```bash
mkdir -p data/models
# silero-vad リポジトリ等から v5 の ONNX を取得して data/models/silero_vad.onnx に配置
#   入出力: input[1,576]（直前 64 + フレーム 512 sample）, state[2,1,128], sr(int64) → output[1,1], stateN
```

### 3. ASR ランタイム（speech.cpp）＋ GGUF モデル

```bash
./scripts/install_speech_cli.sh   # → .cache/speech.cpp/bin/speech（自動検出される）
./scripts/install_models.sh       # → data/models/speech.cpp/*.gguf（と silero_vad.onnx）
```

不要なモデルは `INSTALL_PARAKEET_JA=0` / `INSTALL_NEMOTRON=0` / `INSTALL_QWEN_ASR=0` /
`INSTALL_HAAS=0` で省ける。GGUF は speech.cpp 用に変換されたもの（`sakasegawa/*-GGUF`）を使う。
parakeet.cpp・llama.cpp・CrispASR 用の GGUF は形式が異なり読み込めない。

> Docker では `DockerFile` の `asr-builder` ステージで `speech` をビルドして
> `/usr/local/bin/speech` へコピーし（`docker-compose.yaml` の `SPEECH_CPP_BIN`）、GGUF は
> `./data/models` をマウントして供給する（イメージには焼かない）。

## エンドツーエンド手動確認（モデル配置後）

既存録音 WAV（`recordings/*.wav`, 16kHz mono）を 1 秒ずつ流して final テキストを見る:

```python
import asyncio
from fm_radio_station.asr_core import StreamingASRService, ASRConfig
from fm_radio_station.asr_core.wav_io import read_wav_int16

async def main(path):
    samples, sr = read_wav_int16(path)
    async with StreamingASRService(ASRConfig()) as asr:
        step = sr  # 1秒
        for i in range(0, len(samples), step):
            await asr.push_audio(samples[i:i+step].tobytes())
            for r in await asr.get_results():
                print(f"[{r.t_start:6.1f}-{r.t_end:6.1f}] {r.text}")
            await asyncio.sleep(0)
        # 終端で flush された分も回収
        for r in await asr.get_results():
            print(f"[{r.t_start:6.1f}-{r.t_end:6.1f}] {r.text}")

asyncio.run(main("recordings/xxxx.wav"))
```

## テスト

```
pytest tests/
```

VAD の実モデルや speech.cpp のバイナリは不要（偽のワーカーとフェイクを使う）。
`SileroVad` の実モデルを使うテストはモデル未配置時 skip される。
