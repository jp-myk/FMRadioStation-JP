English | [日本語](README.ja.md)

[![CI](https://github.com/jp-myk/FMRadioStation-JP/actions/workflows/ci.yml/badge.svg)](https://github.com/jp-myk/FMRadioStation-JP/actions/workflows/ci.yml)

# FM Radio Station JP

A program for managing FM radio listening and recording using SDR (Software-Defined Radio) devices.  
GNU Radio libraries(License: GPLv3) are used for radio reception with SDR.  
Uses the Radiko program guide API to schedule recordings by program.

## Web UI Preview

A Web UI lets you browse and play every station from your browser, and schedule recordings by program from the guide.

| On Air (play any station, auto-subtitles) | Program Guide (reserve by program) | Manage Reservations |
|:---:|:---:|:---:|
| ![On Air](images/radio_on_air.png) | ![Program Guide](images/radio_programs.png) | ![Reservations](images/radio_reservations.png) |

| Recordings (playback, subtitles) | Settings (choose the speech recognition model) | Subtitles in a small window (Picture-in-Picture) |
|:---:|:---:|:---:|
| ![Recordings](images/radio_recorded.png) | ![Settings](images/radio_settings.png) | ![Picture-in-Picture](images/radio_pip.png) |

<sub>Program names are pixelated. The subtitles and recordings shown are made-up examples.</sub>

## Key Features

- **📻 Works without internet** — Reception is done entirely by the SDR device over the airwaves, not by streaming. As long as the radio signal reaches your antenna, you can **listen and record even with no Wi‑Fi / internet connection**. The "On Air" page lists every station with a play button regardless of connectivity; only the Radiko program guide (titles/schedule) needs internet, and its absence simply hides the program names — playback and recording keep working.
- **🗓️ Program-based scheduled recording** via the Radiko program guide (when online).
- **📝 Automatic subtitles** for live playback and recordings using on-device speech recognition (optional).
- **🪟 Subtitles in a small window (Picture-in-Picture)** — keep reading live subtitles while you use other tabs or apps.

## Required Hardware

- USB SDR device compatible with OsmoSDR (e.g. RTL-SDR)

## Supported Stations

| Type | Station ID | Station Name |
|------|-----------|--------------|
| FM | FMT | TOKYO FM |
| FM | J-WAVE | J-WAVE |
| FM | NHK-FM | NHK-FM Tokyo |
| FM | NACK5 | NACK5 |
| FM | BAYFM | bayfm |
| FM | FMYOKOHAMA | FM Yokohama |
| FM | FMFUJI | FM FUJI |
| FM | INT | InterFM |
| FM | MUSASHINO | Musashino FM |
| FM | SETAGAYA | FM Setagaya |
| FM | COMFM | Community FM |
| FM | FM-TOSHIMA | FM Toshima |
| FM | KATSUSHIKA | Katsushika FM |
| FM | TAMALAKE | Tama Lakeside FM |
| FM | KAWASAKI | Kawasaki FM |
| FM | FM-TACHIKAWA | FM Tachikawa |
| FM | CHOFU | Chofu FM |
| AM | NHK-R2 | NHK Radio 2 |
| AM | AFN | AFN Eagle 810 |
| Wide FM | NHK-R1 | NHK Radio 1 (FM 91.5 MHz) |
| Wide FM | TBS | TBS Radio (FM 90.5 MHz) |
| Wide FM | BUNKA | Bunka Hoso (FM 91.6 MHz) |
| Wide FM | NIPPON | Nippon Hoso (FM 93.0 MHz) |
| Wide FM | RADIO-NIHON | Radio Nippon (FM 92.4 MHz) |

---

## Setup

### Using Docker (Recommended)

**Prerequisites**

- Docker / Docker Compose installed
- A Docker daemon is running via Docker Desktop, Colima, OrbStack, or similar
- Docker CLI buildx plugin is available (`docker buildx version`)
- SDR device connected to host USB port

On macOS, `failed to connect to the docker API at unix:///var/run/docker.sock` means the Docker daemon is not running. Start Docker Desktop or your Docker runtime, then retry.
If `Docker Compose requires buildx plugin to be installed` appears, install/enable the buildx plugin (it is normally bundled with Docker Desktop).

**Steps**

```bash
# Clone the repository
git clone <repository-url>
cd FMRadioStation-JP

# Create log, recording and data directories
mkdir -p log recordings data

# Initialize state.json (required for Web UI; mounted at /app/data)
echo '{"scheduled": [], "in_progress": [], "completed": []}' > data/state.json

# Build the image
docker compose build
```

### Running Locally

The local Python dependencies are managed by `uv`. SDR support depends on native GNU Radio packages, so install those with your OS package manager first.

#### Ubuntu / Debian

```bash
# Install GNU Radio and the OsmoSDR source block
sudo apt update
sudo apt install -y gnuradio gr-osmosdr ffmpeg

# Install uv if it is not already installed
curl -LsSf https://astral.sh/uv/install.sh | sh

# Create a venv that can see GNU Radio's system Python bindings, then sync Python dependencies
uv venv --clear --system-site-packages --python python3
uv sync

# Create runtime directories
mkdir -p log recordings data
printf '{"scheduled": [], "in_progress": [], "completed": []}\n' > data/state.json

# Start the Web UI
uv run radio-webui
```

Open the URL printed by Uvicorn, normally `http://localhost:5000`. To force a port, set `WEBUI_PORT`, for example:

```bash
WEBUI_PORT=5002 uv run radio-webui
```

#### macOS

```bash
# Install GNU Radio, RTL-SDR support, and the SoapySDR RTL-SDR driver
brew install gnuradio librtlsdr soapysdr soapyrtlsdr ffmpeg

# Install uv if it is not already installed
curl -LsSf https://astral.sh/uv/install.sh | sh

# Create a venv that can see GNU Radio's Homebrew Python bindings, then sync Python dependencies
uv venv --clear --system-site-packages --python /opt/homebrew/bin/python3.14
uv sync

# Create runtime directories
mkdir -p log recordings data
printf '{"scheduled": [], "in_progress": [], "completed": []}\n' > data/state.json

# Start the Web UI
uv run radio-webui
```

On macOS, port 5000 is sometimes already used by AirPlay Receiver / Control Center. The Web UI automatically tries the next free port up to 5010; check the Uvicorn output and open that URL. You can also choose the port explicitly:

```bash
WEBUI_PORT=5002 uv run radio-webui
```

To run the CLI scheduler locally instead of the Web UI:

```bash
uv run radio-scheduler --stations FMT,J-WAVE --rec-dir recordings --log-dir log
```

To run a direct SDR recording check with `radio-receiver` on macOS:

```bash
# Example: record TOKYO FM for 10 seconds
uv run radio-receiver \
  --mode fm \
  --station FMT \
  --duration 10 \
  --output recordings/test.wav \
  --sample_rate 2400000 \
  --audio_rate 24000 \
  --bit_rate 16 \
  --gain 40
```

`radio-receiver` accepts either `--station` or `--freq`; for example, `--freq 80e6` tunes 80.0 MHz directly. Run it from the repository root so `config/tunnels.yaml` can be found. If `uv: file not found` (or `uv: command not found`) appears after installing uv, open a new shell or add uv to your PATH, for example:

```bash
export PATH="$HOME/.local/bin:$PATH"
command -v uv
```

`uv sync` installs the Python dependencies declared in `pyproject.toml`. GNU Radio / SDR support still must be installed separately with Homebrew because those native packages are not Python packages in this project. If `No module named 'gnuradio'` appears under `uv run`, recreate `.venv` with `uv venv --clear --system-site-packages --python /opt/homebrew/bin/python3.14` and run `uv sync` again; a normal isolated uv venv cannot import Homebrew's GNU Radio bindings.

You do not need to run `source .venv/bin/activate` when using `uv run ...`; uv automatically runs the command inside the project environment. Activate `.venv` only if you want to run commands directly as `python ...` or inspect the environment interactively.

### Speech Recognition Models (for auto-subtitles)

The Web UI's auto-subtitle feature uses models placed under `data/models/`. Choose the model in the Web UI under 詳細設定 (Settings) → 字幕設定 (Subtitles). No restart is needed and playback keeps going. Only one model is in memory at a time: changing it unloads the current model before loading the new one. Until you choose one there, `model:` in `config/asr.yaml` is used.

<img src="images/radio_settings.png" alt="Choosing the speech recognition model on the settings page" width="640">

The models run on [speech.cpp](https://github.com/nyosegawa/speech.cpp), except [VibeVoice](#subtitles-with-speaker-numbers-vibevoice-optional), which tells speakers apart and uses audio.cpp.

| File | Model key | Notes |
|---|---|---|
| `silero_vad.onnx` | — | voice activity detection |
| `speech.cpp/Haas-629M-ja-v1.5-Q8_0.gguf` | `haas-ja-v1.5` (**default**) | Japanese with punctuation, 0.68 GB |
| `speech.cpp/parakeet-tdt_ctc-0.6B-ja-Q8_0.gguf` | `parakeet-tdt-0.6b-ja` | Japanese, 0.66 GB |
| `speech.cpp/nemotron-3.5-asr-streaming-0.6B-Q8_0.gguf` | `nemotron-3.5-asr-streaming-0.6b` | multilingual, 0.68 GB |
| `speech.cpp/Qwen3-ASR-1.7B-Q8_0.gguf` | `qwen3-asr-1.7b` | multilingual, 2.18 GB |

Install them with one script. It downloads ready-made GGUF files at pinned revisions and checks their SHA-256:

```bash
./scripts/install_models.sh

# Only the default model (Haas-ja-v1.5)
INSTALL_PARAKEET_JA=0 INSTALL_NEMOTRON=0 INSTALL_QWEN_ASR=0 ./scripts/install_models.sh
```

GGUF files made for parakeet.cpp or llama.cpp do not work with speech.cpp. If you have files from an earlier version directly under `data/models/` (`parakeet-tdt-0.6b-ja.gguf`, `nemotron-3.5-asr-streaming-0.6b.gguf`, `Qwen3-ASR-1.7B-Q8_0.gguf`, `mmproj-Qwen3-ASR-1.7B-Q8_0.gguf`), they are no longer used and can be deleted.

The models are mounted into the container via `./data:/app/data` (not baked into the image). Override the directory with `MODELS_DIR`, or individual paths with `SILERO_VAD_ONNX` / `SPEECH_CPP_MODEL`. If the model selected in `config/asr.yaml` is absent, recording/playback still works — only subtitles are disabled.

#### Subtitles with Speaker Numbers (VibeVoice, optional)

With `vibevoice-asr-streaming-7b`, each subtitle line starts with a speaker number, such as `話者0：こんばんは。`. This also applies to subtitles generated for recordings. It needs an **NVIDIA GPU with 8 GB of VRAM**, Docker, and the NVIDIA Container Toolkit. It uses up to about 7.3 GB of GPU memory, so close other programs that use the same GPU.

<img src="images/radio_speakers.png" alt="Subtitles with speaker numbers 0 and 1" width="640">

```bash
# Also download this model (5.86 GB), then start its server (7.7 GB image) and the Web UI together
INSTALL_VIBEVOICE=1 ./scripts/install_models.sh
docker compose up -d
```

The script writes `COMPOSE_PROFILES=vibevoice` to `.env`. From then on, `docker compose up -d` and `docker compose down` also cover this server. To stop using it, run `docker compose down` and then delete that line.

Then select VibeVoice in the settings page. Starting the server does not load the model by itself. If you run the Web UI locally, start only the server with `docker compose up -d audio-cpp`. Subtitles appear a few seconds late. The numbers are estimated from voices, and the same person's number can change during a long broadcast.

#### ASR runtime (local runs only)

The Docker image already contains the `speech` command. **When running locally without Docker, install it:**

```bash
./scripts/install_speech_cli.sh
```

On x86-64 Linux and Apple silicon macOS this downloads the official speech.cpp binary and checks its SHA-256. Elsewhere it builds from source, which needs `git`, a C++17 compiler and `cmake` (a `cmake` wheel is fetched via `uv` if it is missing). The Web UI auto-detects the result at `.cache/speech.cpp/bin/speech`; to use another build, export `SPEECH_CPP_BIN`.

On Linux the script picks the Vulkan build when the Vulkan loader is installed, and the CPU build otherwise (`SPEECH_BUILD=cpu|vulkan|source` overrides it). With `device: auto` in `config/asr.yaml`, a usable GPU is preferred. In our measurements a discrete GPU was 3 to 8 times faster than the CPU, while an integrated GPU ran at about half the CPU's speed. If you only have an integrated GPU, try `device: cpu` as well. The Docker image runs on the CPU.

See [docs/asr_models.md](docs/asr_models.md) for the models and how to migrate from earlier versions, and [docs/asr_benchmark.md](docs/asr_benchmark.md) for speed and accuracy measurements (both in Japanese).

---

## Starting and Stopping

The CLI scheduler and Web UI both occupy the same SDR device, so run **only one at a time**.

### Web UI Mode (Browse program guide and make reservations)

```bash
# Start
docker compose up -d

# Stop
docker compose down
```

If you installed [VibeVoice](#subtitles-with-speaker-numbers-vibevoice-optional), its server starts and stops together with the Web UI. Do not add `--profile`: it overrides `.env` and leaves that server out.

After starting, open `http://localhost:5001` in your browser. From a phone on the same LAN, open `http://<PC IP>:5001`.

<img src="images/radio_mobile.png" alt="The On Air page at phone width" width="260">

The player waits up to 10 minutes for playback to start. If the connection drops, it reconnects by itself until you press stop, and gives up after 10 minutes without a connection.

To run locally:

```bash
uv run radio-webui
```

#### Subtitles in a small window (Picture-in-Picture)

Press 小窓で表示 (icon only on phones) in the now-playing bar to move the station, program title and subtitles into a small window. The window is display-only: stop playback or toggle subtitles on the original page. Closing the window does not stop playback.

<img src="images/radio_pip.png" alt="Subtitles shown in a small window" width="640">

It also works over plain HTTP on your LAN (`http://<PC IP>:5001`). It has been tested in desktop Chrome, but not yet on real Android or iPhone devices. The button is hidden in browsers without video Picture-in-Picture.

### CLI Scheduler Mode (Headless automatic recording)

```bash
# Start (specify target stations with --stations)
docker compose up -d radio-scheduler

# Stop
docker compose down radio-scheduler
```

The default recording station is `FMT`. To change it, edit the `command` section in `docker-compose.yaml`.

To run locally:

```bash
uv run radio-scheduler --stations FMT,J-WAVE --rec-dir recordings --log-dir log
```

### Viewing Logs

```bash
# Docker
docker compose logs -f

# Log files
tail -f log/*.log
```

---

## CLI Options

Options available for `radio-scheduler`:

| Option | Default | Description |
|--------|---------|-------------|
| `--stations` | (required) | Comma-separated station IDs to record, e.g. `FMT,J-WAVE,NHK-R1` |
| `--rec-dir` | `radio_recordings` | Directory to save recording files |
| `--log-dir` | `log` | Directory to save log files |
| `--poll-interval` | `21600` (6 hours) | Interval for fetching program guide (seconds) |
| `--sample-rate` | `2400000` | SDR sample rate (Hz) |
| `--audio-rate` | `24000` | Output WAV sample rate (Hz) |
| `--bit-rate` | `16` | Output WAV bit depth (16 / 24 / 32) |
| `--gain` | `40` | SDR gain (sensitivity) |

---

## Directory Structure

```
FMRadioStation-JP/
├── docker-compose.yaml            # Docker Compose configuration
├── DockerFile                     # Docker image definition
├── pyproject.toml                 # Package metadata, deps, console scripts
├── src/fm_radio_station/          # Python package (installed via uv/pip)
│   ├── apps/                      # Entry points (console scripts)
│   │   ├── receiver.py            #   radio-receiver
│   │   ├── scheduler.py           #   radio-scheduler (CLI scheduler)
│   │   └── webui.py               #   radio-webui (FastAPI Web UI)
│   ├── radio_core/                # SDR receivers, Radiko, stations, transcode
│   ├── asr_core/                  # Speech recognition (subtitles) backends
│   ├── web/                       # Web UI assets (bundled with the package)
│   │   ├── templates/             #   Jinja2 templates
│   │   └── static/                #   JS/CSS
│   └── paths.py                   # Config/data/cache path resolution
├── config/                        # Runtime YAML (tunnels/asr/vad)
├── scripts/                       # Model/CLI install helpers (install_models.sh, install_speech_cli.sh)
├── docs/                          # design, REST API, ASR models and benchmarks
├── images/                        # Screenshots used in the README and docs
├── tests/                         # pytest suite
├── data/                          # Models (data/models) + state.json (mounted, not baked in)
├── log/                           # Log output directory
└── recordings/                    # Recording output directory
```

Run the apps as console scripts after `uv sync` (or `uv pip install .`): `radio-webui`, `radio-scheduler`, `radio-receiver` (e.g. `uv run radio-webui`).
