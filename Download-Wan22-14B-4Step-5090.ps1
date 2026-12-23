# Run this PowerShell script on the RTX 5090 laptop (192.168.0.17).
# Downloads the official Comfy-Org Wan 2.2 14B I2V FP8 models + 4-step LightX2V LoRAs (~28.9 GB total).
# Safe to run while ComfyUI is rendering (uses network/disk only, supports resume via curl -C -).

param(
    [string]$ComfyDir = "C:\Projects\ComfyUI"
)

$ErrorActionPreference = "Stop"
$DiffDir = Join-Path $ComfyDir "models\diffusion_models"
$LoraDir = Join-Path $ComfyDir "models\loras"
New-Item -ItemType Directory -Force -Path $DiffDir, $LoraDir | Out-Null

$Base = "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main"

$Files = @(
    @{ Url = "$Base/split_files/diffusion_models/wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors"; Out = (Join-Path $DiffDir "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors") },
    @{ Url = "$Base/split_files/diffusion_models/wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors";  Out = (Join-Path $DiffDir "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors")  },
    @{ Url = "$Base/split_files/loras/wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors";    Out = (Join-Path $LoraDir "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors") },
    @{ Url = "$Base/split_files/loras/wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors";     Out = (Join-Path $LoraDir "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors")  }
)

foreach ($f in $Files) {
    $name = Split-Path $f.Out -Leaf
    Write-Host "`nDownloading $name ..." -ForegroundColor Cyan
    & curl.exe -L -C - --retry 5 --retry-delay 5 -o $f.Out $f.Url
    if ($LASTEXITCODE -ne 0) { throw "Download failed for $name (exit $LASTEXITCODE)" }
}

Write-Host "`nAll 4 Wan 2.2 14B FP8 + LightX2V 4-Step LoRA files ready!" -ForegroundColor Green
Write-Host "Note: wan_2.1_vae.safetensors and umt5_xxl_fp8_e4m3fn_scaled.safetensors are already installed." -ForegroundColor Gray
