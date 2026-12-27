#!/usr/bin/env bash
# VAD(silero_vad.onnx) と ASR モデル（speech.cpp 用 GGUF）を data/models/ に揃える。
#
#   data/models/silero_vad.onnx   snakers4/silero-vad の v5 ONNX
#   data/models/speech.cpp/*.gguf speech.cpp の変換済み GGUF（Q8_0、Hugging Face の sakasegawa/*-GGUF）
#     - haas-ja-v1.5                     日本語・句読点つき（config/asr.yaml の既定モデル、0.68GB）
#     - parakeet-tdt-0.6b-ja             日本語（0.66GB）
#     - nemotron-3.5-asr-streaming-0.6b  多言語（0.68GB）
#     - qwen3-asr-1.7b                   多言語（2.18GB）
#   data/models/audio.cpp/*.gguf  audio.cpp の変換済み GGUF（Q4_K、Hugging Face の audio-cpp/*-GGUF）
#     - vibevoice-asr-streaming-7b       多言語・話者推定付き（5.86GB。既定では取得しない）
#
# GGUF をサブディレクトリに分けるのは、parakeet.cpp / llama.cpp 用の旧 GGUF と形式が異なり、
# 同名のファイル（Qwen3-ASR-1.7B-Q8_0.gguf）もあるため。
#
# リビジョンと SHA-256 を固定して検証する。既に存在するファイルはスキップする
# （再取得したいときは対象ファイルを削除してから実行）。中断したダウンロードは再開する。
#
# 環境変数で上書き可:
#   MODELS_DIR          出力先（既定 <repo>/data/models。config の MODELS_DIR と共有）
#   SILERO_VAD_URL      silero_vad.onnx の取得元 URL
#   HF_BASE             speech.cpp 用 GGUF の取得元（既定 https://huggingface.co/sakasegawa）
#   AUDIO_CPP_HF_BASE   audio.cpp 用 GGUF の取得元（既定 https://huggingface.co/audio-cpp）
#   INSTALL_HAAS / INSTALL_PARAKEET_JA / INSTALL_NEMOTRON / INSTALL_QWEN_ASR
#                       各モデルを取得するか（既定 1。0 でスキップ）
#   INSTALL_VIBEVOICE   vibevoice-asr-streaming-7b を取得するか（既定 0。1 で取得）。取得したら .env に
#                       COMPOSE_PROFILES=vibevoice を書き、docker compose up -d で一緒に起動させる
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODELS_DIR="${MODELS_DIR:-${REPO_ROOT}/data/models}"
GGUF_DIR="${MODELS_DIR}/speech.cpp"
AUDIO_CPP_DIR="${MODELS_DIR}/audio.cpp"
HF_BASE="${HF_BASE:-https://huggingface.co/sakasegawa}"
AUDIO_CPP_HF_BASE="${AUDIO_CPP_HF_BASE:-https://huggingface.co/audio-cpp}"
SILERO_VAD_URL="${SILERO_VAD_URL:-https://raw.githubusercontent.com/snakers4/silero-vad/master/src/silero_vad/data/silero_vad.onnx}"
VAD_OUT="${MODELS_DIR}/silero_vad.onnx"
ENV_FILE="${REPO_ROOT}/.env"

command -v curl >/dev/null 2>&1 || { echo "curl が必要です。" >&2; exit 1; }
mkdir -p "${GGUF_DIR}" "${AUDIO_CPP_DIR}"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# install_gguf <有効フラグ> <表示名> <リポジトリ> <リビジョン> <ファイル名> <SHA-256> [<取得元> <保存先>]
install_gguf() {
  local enabled="$1" name="$2" repo="$3" rev="$4" file="$5" expected="$6"
  local base="${7:-${HF_BASE}}" dir="${8:-${GGUF_DIR}}" actual
  local out="${dir}/${file}"
  if [ "${enabled}" = "0" ]; then
    echo "[install] skip ${name} (disabled)"
    return
  fi
  if [ -f "${out}" ]; then
    echo "[install] skip ${name} (already exists): ${out}"
    return
  fi
  echo "[install] downloading ${name} → ${out}"
  curl -fL --retry 3 -C - -o "${out}.part" "${base}/${repo}/resolve/${rev}/${file}"
  actual="$(sha256_of "${out}.part")"
  if [ "${actual}" != "${expected}" ]; then
    rm -f "${out}.part"
    echo "[install] SHA-256 が一致しません: ${file}" >&2
    echo "  expected ${expected}" >&2
    echo "  actual   ${actual}" >&2
    exit 1
  fi
  mv -f "${out}.part" "${out}"
}

# 1) VAD: silero_vad.onnx（v5）
if [ -f "${VAD_OUT}" ]; then
  echo "[install] skip VAD (already exists): ${VAD_OUT}"
else
  echo "[install] downloading silero_vad.onnx → ${VAD_OUT}"
  curl -fL --retry 3 -o "${VAD_OUT}.part" "${SILERO_VAD_URL}"
  mv -f "${VAD_OUT}.part" "${VAD_OUT}"
fi

# 2) ASR: speech.cpp の GGUF
install_gguf "${INSTALL_HAAS:-1}" haas-ja-v1.5 \
  Haas-ja-v1.5-GGUF ddee7137f2df76c246607664c136d2a29aba30a2 \
  Haas-629M-ja-v1.5-Q8_0.gguf \
  33e969d6609e7f511b2bdadbbe32630ce86ec68f179c9d8ee51639d07aea294b
install_gguf "${INSTALL_PARAKEET_JA:-1}" parakeet-tdt-0.6b-ja \
  parakeet-tdt_ctc-0.6b-ja-GGUF a9bbd064d7bfb57804f5a919bb0446292e600e0d \
  parakeet-tdt_ctc-0.6B-ja-Q8_0.gguf \
  6ff90c5240f0778dfb44816916eb3c8e634645e120170d6ae43c0f50a11d79d0
install_gguf "${INSTALL_NEMOTRON:-1}" nemotron-3.5-asr-streaming-0.6b \
  nemotron-3.5-asr-streaming-0.6b-GGUF 5f72d56237241c7618d141509aafc0aa7f041c73 \
  nemotron-3.5-asr-streaming-0.6B-Q8_0.gguf \
  31e92a211b3e7a2f13f050008472e756f15985fb2285adf6515b5d8b5c72a389
install_gguf "${INSTALL_QWEN_ASR:-1}" qwen3-asr-1.7b \
  Qwen3-ASR-1.7B-GGUF 0403ffb5f8dd48f1e8b8dfc21544a9f4ae98dee5 \
  Qwen3-ASR-1.7B-Q8_0.gguf \
  5f219b78a1d9c3b9e97da27708b36f8a0bc1bfc1650b541c0a6dbaf87c9a62d0

# 3) ASR（話者推定付き）: audio.cpp の GGUF
install_gguf "${INSTALL_VIBEVOICE:-0}" vibevoice-asr-streaming-7b \
  VibeVoice-ASR-Streaming-7B-GGUF f1c45856434b200afc049a57d1c986e8d30052db \
  vibevoice-asr-streaming-7b-q4_k.gguf \
  ab0be81dd7522903ab0b9dd2bfdb4c08ab59debe84f0c1231642fd5188de47f6 \
  "${AUDIO_CPP_HF_BASE}" "${AUDIO_CPP_DIR}"

# docker compose up -d / down に VibeVoice のサーバーを含める
if [ "${INSTALL_VIBEVOICE:-0}" != "0" ]; then
  if ! grep -qs '^COMPOSE_PROFILES=' "${ENV_FILE}"; then
    # 末尾に改行の無いファイルでも、前の行とつながらないようにする
    if [ -s "${ENV_FILE}" ] && [ -n "$(tail -c1 "${ENV_FILE}")" ]; then echo >> "${ENV_FILE}"; fi
    echo "COMPOSE_PROFILES=vibevoice" >> "${ENV_FILE}"
    echo "[install] ${ENV_FILE} に COMPOSE_PROFILES=vibevoice を書きました"
  elif ! grep -q '^COMPOSE_PROFILES=.*vibevoice' "${ENV_FILE}"; then
    echo "[install] ${ENV_FILE} の COMPOSE_PROFILES に vibevoice を足してください（カンマ区切り）" >&2
  fi
fi

echo "[install] done. models in ${MODELS_DIR}:"
ls -la "${MODELS_DIR}" "${GGUF_DIR}" "${AUDIO_CPP_DIR}"
