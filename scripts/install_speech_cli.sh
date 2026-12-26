#!/usr/bin/env bash
# ローカル実行用に nyosegawa/speech.cpp の speech コマンドを導入する（ASR の speech_cpp backend 用）。
#
# 出力:
#   .cache/speech.cpp/bin/speech
#
# Linux x86-64 と macOS arm64 は公式リリースのバイナリを取得し、SHA-256 を検証して配置する。
# それ以外の環境ではソースからビルドする（C++17 コンパイラ・git・cmake が必要）。
#
# 環境変数で上書き可:
#   SPEECH_BUILD   auto（既定）| cpu | vulkan | source。cpu / vulkan は Linux x86-64 のみ。
#                  auto は Linux で Vulkan ローダ（libvulkan.so.1）があれば vulkan、無ければ cpu。
#   SPEECH_WORK    導入先（既定 <repo>/.cache/speech.cpp）
#   CMAKE_BIN      ソースビルドで使う cmake（未指定時は PATH 上の cmake、無ければ uv で取得）
set -euo pipefail

# 更新時は下の SHA-256 と DockerFile の SPEECH_REF も差し替える。
SPEECH_VERSION="0.20.1"
SHA256_LINUX_CPU="109af4a49ecb208b0e9e725ee2e64e1835319d469a4932335efceaa02727a15c"
SHA256_LINUX_VULKAN="b1a2efefd7887ccd2f1891a4e0e92a69b626ed6094a7d7bae32d3d86cf59002a"
SHA256_MACOS_ARM64="bb232656cb29c705590288d855c7182725324fa5dbc2852a921f301adfa4e690"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="${SPEECH_WORK:-${REPO_ROOT}/.cache/speech.cpp}"
OUT="${WORK}/bin/speech"
STAMP="${WORK}/bin/VERSION"
BUILD="${SPEECH_BUILD:-auto}"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# auto を実際の導入方法（cpu / vulkan / macos / source）へ解決する。
case "${BUILD}" in
  auto)
    case "$(uname -s)-$(uname -m)" in
      Linux-x86_64)
        # grep -q は早期終了で ldconfig を SIGPIPE にし pipefail で偽になるため使わない。
        if { ldconfig -p 2>/dev/null || /sbin/ldconfig -p 2>/dev/null; } | grep -F "libvulkan.so.1" >/dev/null; then
          BUILD=vulkan
        else
          BUILD=cpu
        fi
        ;;
      Darwin-arm64) BUILD=macos ;;
      *) BUILD=source ;;
    esac
    ;;
  cpu | vulkan)
    [ "$(uname -s)-$(uname -m)" = "Linux-x86_64" ] || {
      echo "SPEECH_BUILD=${BUILD} は Linux x86-64 専用です。" >&2
      exit 1
    }
    ;;
  source) ;;
  *)
    echo "SPEECH_BUILD は auto / cpu / vulkan / source のいずれかです: ${BUILD}" >&2
    exit 1
    ;;
esac

if [ -x "${OUT}" ] && [ "$(cat "${STAMP}" 2>/dev/null)" = "${SPEECH_VERSION}-${BUILD}" ]; then
  echo "[speech] already installed (${SPEECH_VERSION}-${BUILD}): ${OUT}"
  exit 0
fi

mkdir -p "${WORK}/bin"

install_release() {
  local platform="$1" expected="$2" archive tmp actual
  command -v curl >/dev/null 2>&1 || { echo "curl が必要です。" >&2; exit 1; }
  archive="speech-${SPEECH_VERSION}-${platform}.zip"
  tmp="$(mktemp -d "${WORK}/download.XXXXXX")"
  # shellcheck disable=SC2064  # tmp は関数ローカルなので、いま展開した値を登録する
  trap "rm -rf '${tmp}'" EXIT
  echo "[speech] downloading ${archive}"
  curl -fL --retry 3 -o "${tmp}/${archive}" \
    "https://github.com/nyosegawa/speech.cpp/releases/download/v${SPEECH_VERSION}/${archive}"
  actual="$(sha256_of "${tmp}/${archive}")"
  if [ "${actual}" != "${expected}" ]; then
    echo "[speech] SHA-256 が一致しません: ${archive}" >&2
    echo "  expected ${expected}" >&2
    echo "  actual   ${actual}" >&2
    exit 1
  fi
  # speech は ggml ごと静的リンクされた単体バイナリなので、これだけ取り出せばよい。
  if command -v unzip >/dev/null 2>&1; then
    unzip -q "${tmp}/${archive}" speech -d "${tmp}/out"
  else
    python3 -I -m zipfile -e "${tmp}/${archive}" "${tmp}/out"
  fi
  chmod 755 "${tmp}/out/speech"
  mv -f "${tmp}/out/speech" "${OUT}"
}

install_source() {
  local src="${WORK}/src-${SPEECH_VERSION}" cmake_bin
  command -v git >/dev/null 2>&1 || { echo "git が必要です。" >&2; exit 1; }
  if [ ! -d "${src}/.git" ]; then
    echo "[speech] cloning nyosegawa/speech.cpp@v${SPEECH_VERSION} → ${src}"
    git clone --depth 1 --branch "v${SPEECH_VERSION}" \
      https://github.com/nyosegawa/speech.cpp.git "${src}"
  fi
  # ggml は submodule。
  git -C "${src}" submodule update --init --recursive --depth 1

  if [ -n "${CMAKE_BIN:-}" ]; then
    cmake_bin="${CMAKE_BIN}"
  elif command -v cmake >/dev/null 2>&1; then
    cmake_bin="$(command -v cmake)"
  else
    command -v uv >/dev/null 2>&1 || {
      echo "cmake が PATH に無く、uv も見つかりません。cmake か uv を入れてください。" >&2
      exit 1
    }
    echo "[speech] cmake not found; installing cmake wheel into build venv"
    uv venv --allow-existing "${WORK}/.venv-build"
    uv pip install --python "${WORK}/.venv-build/bin/python" cmake
    cmake_bin="${WORK}/.venv-build/bin/cmake"
  fi

  echo "[speech] building from source"
  "${cmake_bin}" -S "${src}" -B "${src}/build" -DCMAKE_BUILD_TYPE=Release
  "${cmake_bin}" --build "${src}/build" --target speech-cli \
    -j "$(sysctl -n hw.ncpu 2>/dev/null || nproc 2>/dev/null || echo 4)"
  install -m 755 "${src}/build/speech" "${OUT}"
}

case "${BUILD}" in
  cpu) install_release linux-x64-cpu "${SHA256_LINUX_CPU}" ;;
  vulkan) install_release linux-x64-vulkan "${SHA256_LINUX_VULKAN}" ;;
  macos) install_release macos-arm64-metal "${SHA256_MACOS_ARM64}" ;;
  source) install_source ;;
esac

"${OUT}" --help >/dev/null
echo "${SPEECH_VERSION}-${BUILD}" >"${STAMP}"

echo "[speech] done (${SPEECH_VERSION}-${BUILD}): ${OUT}"
echo "[speech] local WebUI will auto-detect this path; alternatively export:"
echo "export SPEECH_CPP_BIN=${OUT}"
