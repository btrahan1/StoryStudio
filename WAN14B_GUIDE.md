# Wan 2.2 14B I2V (4-Step LightX2V) — Working 24 GB RTX 5090 Guide

This guide documents the verified, working **Wan 2.2 14B FP8 4-Step I2V** workflow for Bart's **RTX 5090 Laptop (24 GB GDDR7)** running ComfyUI at `http://192.168.0.17:8188`.

- **Verified Benchmark:** **55.8 seconds** end-to-end for a 3-second `768×448` 16fps clip (cold load of both 14B models + LightX2V LoRAs + UMT5 + VAE + H.264 MP4).
- **Reference Implementation:** `animate_shot_wan14_turbo()` in `C:\Projects\StoryStudio\server.py`.

---

## 1. Critical Prerequisite on the 5090 (`NORMAL_VRAM`)

ComfyUI on `192.168.0.17` **must NOT** be launched with `--highvram`:
- `--highvram` pins `UMT5-XXL` (~6.7 GB) and both `14B` models (~14.3 GB each) in GPU memory simultaneously, spilling into slow Windows WDDM Shared GPU Memory (up to 40.3 GiB) and causing 15+ minute stalls and `torch.OutOfMemoryError`.
- **Fixed in:** `C:\Projects\5090Laptop\Start-ComfyUI-CUDA.ps1` (removed `--highvram`).
- **Expected startup state:**
  - `Set vram state to: NORMAL_VRAM`
  - `DynamicVRAM support detected and enabled`
  - `Using async weight offloading with 2 streams`

---

## 2. Installed Models on the 5090 (`192.168.0.17:8188`)

| Component | Node | Exact Filename |
| :--- | :--- | :--- |
| High-Noise 14B UNET | `UNETLoader` (`fp8_e4m3fn_fast`) | `wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors` |
| Low-Noise 14B UNET | `UNETLoader` (`fp8_e4m3fn_fast`) | `wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors` |
| High-Noise 4-Step LoRA | `LoraLoaderModelOnly` (`strength_model: 1.0`) | `wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors` |
| Low-Noise 4-Step LoRA | `LoraLoaderModelOnly` (`strength_model: 1.0`) | `wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors` |
| Text Encoder | `CLIPLoader` (`type: "wan"`) | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` |
| Video VAE | `VAELoader` | `wan_2.1_vae.safetensors` |

> **Important Gotchas:**
> 1. **Do NOT use `wanBlockSwap`** — in ComfyUI `0.49.0`, `wanBlockSwap` is intercepted as a deprecated no-op stub.
> 2. **Always apply `ModelSamplingSD3` with `shift: 5.0`** after each `LoraLoaderModelOnly`.
> 3. **Always use `cfg: 1.0`, `steps: 4`, `sampler_name: "euler"`, `scheduler: "simple"`** for LightX2V 4-step LoRAs.
> 4. **Frame count (`length`)** must satisfy `(length - 1) % 4 == 0` (e.g., `21`, `33`, `49`, `65`, `81`).

---

## 3. Why 2-Pass Split-VRAM Works (Zero OOM)

Each 14B FP8 model (~14.3 GB) fits comfortably in 24 GB VRAM **by itself**, but loading both in a single ComfyUI graph risks peak VRAM spikes when transitioning from `KSamplerAdvanced` #1 to #2.

Splitting into **two sequential ComfyUI prompts** with `POST /free` between them guarantees zero OOM:

1. **Pre-clean:** `POST http://192.168.0.17:8188/free` with `{"unload_models": true, "free_memory": true}`.
2. **Upload Start Image:** `POST /upload/image` → returns `img_name`.
3. **Pass 1 (High-Noise, steps `0 → 2`):**
   - Runs `UNETLoader(high)` → `LoraLoaderModelOnly(high)` → `ModelSamplingSD3(shift=5.0)` → `KSamplerAdvanced(steps=4, start_at_step=0, end_at_step=2, add_noise="enable", return_with_leftover_noise="enable")` → `SaveLatent`.
   - **History output key:** Check `"latents"` in `entry["outputs"][node_id]` (not just `"images"` / `"videos"`!).
4. **Transfer Latent & Flush VRAM:**
   - Download the `.latent` file from `/view?filename=...&subfolder=latents&type=output`.
   - Upload it back into ComfyUI's `input/` folder via `POST /upload/image` → returns `lat_input_name`.
   - Call `POST /free` (`{"unload_models": true, "free_memory": true}`) to completely unload the High-Noise 14B model.
5. **Pass 2 (Low-Noise, steps `2 → 4`):**
   - Loads `LoadLatent(latent=lat_input_name)` + `WanImageToVideo` (for the start-image conditioning on `positive`/`negative`).
   - Runs `UNETLoader(low)` → `LoraLoaderModelOnly(low)` → `ModelSamplingSD3(shift=5.0)` → `KSamplerAdvanced(steps=4, start_at_step=2, end_at_step=4, add_noise="disable", return_with_leftover_noise="disable")` → `VAEDecode` → `CreateVideo(fps=16.0)` → `SaveVideo(format="mp4", codec="h264")`.

---

## 4. Exact ComfyUI JSON Graphs

### Pass 1: High-Noise (`0 → 2`) → `SaveLatent`

```json
{
  "1":  {"class_type": "UNETLoader", "inputs": {"unet_name": "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors", "weight_dtype": "fp8_e4m3fn_fast"}},
  "2":  {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors", "strength_model": 1.0}},
  "3":  {"class_type": "ModelSamplingSD3", "inputs": {"model": ["2", 0], "shift": 5.0}},
  "5":  {"class_type": "CLIPLoader", "inputs": {"clip_name": "umt5_xxl_fp8_e4m3fn_scaled.safetensors", "type": "wan"}},
  "6":  {"class_type": "VAELoader", "inputs": {"vae_name": "wan_2.1_vae.safetensors"}},
  "7":  {"class_type": "LoadImage", "inputs": {"image": "<IMG_NAME>"}},
  "8":  {"class_type": "CLIPTextEncode", "inputs": {"text": "<MOTION_PROMPT>", "clip": ["5", 0]}},
  "9":  {"class_type": "CLIPTextEncode", "inputs": {"text": "distorted face, melting face, warped eyes, extra limbs, blurry, watermark, text", "clip": ["5", 0]}},
  "10": {"class_type": "WanImageToVideo", "inputs": {"positive": ["8", 0], "negative": ["9", 0], "vae": ["6", 0], "width": 768, "height": 448, "length": 49, "batch_size": 1, "start_image": ["7", 0]}},
  "11": {"class_type": "KSamplerAdvanced", "inputs": {"model": ["3", 0], "add_noise": "enable", "noise_seed": 42, "steps": 4, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple", "positive": ["10", 0], "negative": ["10", 1], "latent_image": ["10", 2], "start_at_step": 0, "end_at_step": 2, "return_with_leftover_noise": "enable"}},
  "12": {"class_type": "SaveLatent", "inputs": {"samples": ["11", 0], "filename_prefix": "latents/wan14_pass1"}}
}
```

### Pass 2: Low-Noise (`2 → 4`) → `SaveVideo`

```json
{
  "1":  {"class_type": "UNETLoader", "inputs": {"unet_name": "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors", "weight_dtype": "fp8_e4m3fn_fast"}},
  "2":  {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors", "strength_model": 1.0}},
  "3":  {"class_type": "ModelSamplingSD3", "inputs": {"model": ["2", 0], "shift": 5.0}},
  "5":  {"class_type": "CLIPLoader", "inputs": {"clip_name": "umt5_xxl_fp8_e4m3fn_scaled.safetensors", "type": "wan"}},
  "6":  {"class_type": "VAELoader", "inputs": {"vae_name": "wan_2.1_vae.safetensors"}},
  "7":  {"class_type": "LoadImage", "inputs": {"image": "<IMG_NAME>"}},
  "8":  {"class_type": "CLIPTextEncode", "inputs": {"text": "<MOTION_PROMPT>", "clip": ["5", 0]}},
  "9":  {"class_type": "CLIPTextEncode", "inputs": {"text": "distorted face, melting face, warped eyes, extra limbs, blurry, watermark, text", "clip": ["5", 0]}},
  "10": {"class_type": "WanImageToVideo", "inputs": {"positive": ["8", 0], "negative": ["9", 0], "vae": ["6", 0], "width": 768, "height": 448, "length": 49, "batch_size": 1, "start_image": ["7", 0]}},
  "11": {"class_type": "LoadLatent", "inputs": {"latent": "<UPLOADED_LATENT_NAME>"}},
  "12": {"class_type": "KSamplerAdvanced", "inputs": {"model": ["3", 0], "add_noise": "disable", "noise_seed": 42, "steps": 4, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple", "positive": ["10", 0], "negative": ["10", 1], "latent_image": ["11", 0], "start_at_step": 2, "end_at_step": 4, "return_with_leftover_noise": "disable"}},
  "13": {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["6", 0]}},
  "14": {"class_type": "CreateVideo", "inputs": {"images": ["13", 0], "fps": 16.0}},
  "15": {"class_type": "SaveVideo", "inputs": {"video": ["14", 0], "filename_prefix": "wan14_out", "format": "mp4", "codec": "h264"}}
}
```

---

## 5. Optional Future Speedup
ComfyUI on the 5090 currently runs `PyTorch 2.11.0+cu128` and warns that Blackwell (`sm_120` / RTX 5090) benefits significantly from upgrading PyTorch in `C:\Projects\ComfyUI\venv` to a **CUDA 13.0 (`cu130`)** build.
