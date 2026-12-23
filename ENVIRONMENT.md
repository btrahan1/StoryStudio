# Bart's Local AI Studio Environment (StoryStudio Reference)

This file documents the local two-machine hardware, network endpoints, and installed models that **StoryStudio** (`C:\Projects\StoryStudio`) connects to, so future sessions have immediate system awareness.

---

## Machines & Network

### 1. Command & Control PC — GMKTec EVO-X2 (`192.168.0.104` / `127.0.0.1`)
- **Hardware:** 128 GB unified RAM, Radeon 8060S, silent 24/7 host.
- **Services on this machine:**
  - **StoryStudio:** `http://127.0.0.1:5200` (`C:\Projects\StoryStudio\server.py`)
  - **Galatea (Talking TV Persona):** `http://127.0.0.1:5100` (`C:\Projects\Galatea\server.py`)
  - **Local LLM (`llama-server`):** `http://127.0.0.1:8081/v1/chat/completions`
    - Model: `qwen4-35b-a3b` (`parallel=2`, Vision mmproj, supports `response_format: json_object` and `chat_template_kwargs: {"enable_thinking": false}`).
  - **QwenMovieStudio (Kokoro TTS + SFX + Bridge):** `http://127.0.0.1:4000` (`C:\Projects\QwenMovieStudio`)
    - TTS: `POST /api/tts` (`{ text, voice, speed }` → `{ wavUrl, durationSec }`)
    - Voices: `GET /api/voices` (28 Kokoro voices)
    - SFX: `GET /api/sfx` (8 cached `.wav` effects at `/cache/sfx/<name>.wav`)
    - FFmpeg binary used by StoryStudio: `C:\Projects\QwenMovieStudio\node_modules\ffmpeg-static\ffmpeg.exe`
  - **Other Studio Services on EVO-X2:**
    - `3DModelGenerator`: `:4100`
    - `BartFlix Theater`: `:4200`
    - `Mission Control / StudioMonitor`: `:4300`
    - `DreamDesk`: `:4500`
    - `PartyCast TV`: `:3000`
    - `QwenGravity` (.NET 9 + WebView2 Chief of Staff): `C:\Projects\QwenGravity`

### 2. GPU Worker — MSI Stealth A18 AI+ (`192.168.0.17`)
- **Hardware:** RTX 5090 Laptop (24 GB GDDR7, Blackwell `sm_120`, CUDA 12.8).
- **Services on `192.168.0.17`:**
  - **Shape-Shifter Node Agent:** `http://192.168.0.17:4400`
    - `GET /status` — reports `mode` (`movie` vs `coder`), ComfyUI queue, and VRAM usage.
    - `POST /mode` (`{"mode": "movie"}` or `{"mode": "coder"}`) — switches between ComfyUI (`:8188`) and CUDA `llama-server` (`:8081`).
  - **ComfyUI CUDA (`movie` mode):** `http://192.168.0.17:8188`
    - **Image Checkpoints:** `flux1-schnell-fp8.safetensors` (4-step Flux Schnell)
    - **Style Consistency (Flux Redux):** `flux1-redux-dev.safetensors` + `sigclip_vision_patch14_384.safetensors`
    - **Video (TI2V / I2V):**
      - `wan2.2_ti2v_5B_fp16.safetensors` (`UNETLoader`) + `wan2.2_vae.safetensors` (`VAELoader`) + `umt5_xxl_fp8_e4m3fn_scaled.safetensors` (`CLIPLoader`, `type="wan"`)
      - `ltx-video-2b-v0.9.5.safetensors` + `t5xxl_fp8_e4m3fn.safetensors` (`type="ltxv"`)
      - `svd_xt_1_1.safetensors`
    - **Audio-Driven Talking Portraits:** `SONICNativeLoader` / `SONICNativePreData` / `SONICNativeSampler` / `SONICNativeRife`
    - **MP4 Transport:** Native `CreateVideo` + `SaveVideo` nodes enabled (transfers single H.264 MP4s over LAN instead of hundreds of PNGs).
  - **Dual-Engine Lipsync Server:** `http://192.168.0.17:5350` (Wav2Lip + MuseTalk v1.5, used by Galatea at `POST /api/speak`).

---

## StoryStudio Folder Layout (`C:\Projects\StoryStudio\`)

```
C:\Projects\StoryStudio\
├── server.py               # Python stdlib server (port 5200)
├── launch_storystudio.vbs  # Double-click launcher (starts server + opens browser)
├── README.md               # Architecture, benchmarks, and future upgrades roadmap
├── ENVIRONMENT.md          # This file (two-machine hardware, ports, models)
├── static\
│   └── index.html          # 3-step Storyboard & Screening Room UI
├── sfx\                    # Auto-generated local Action SFX WAVs
└── projects\
    └── <project_id>\       # Per-story project.json, frames/, audio/, clips/, out/movie.mp4
```

### Environment Variable Overrides (Optional)
- `STORYSTUDIO_PORT` (default `5200`)
- `STORYSTUDIO_LLM_URL` (default `http://127.0.0.1:8081/v1/chat/completions`)
- `STORYSTUDIO_QMS_URL` (default `http://127.0.0.1:4000`)
- `STORYSTUDIO_COMFY_URL` (default `http://192.168.0.17:8188`)
- `FFMPEG_PATH` (auto-detects `QwenMovieStudio`'s `ffmpeg-static\ffmpeg.exe` or system `PATH`)
