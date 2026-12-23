# StoryStudio

A lightweight, 100% local 3-step AI Storyboard & Short-Film Studio built for the EVO-X2 + RTX 5090 LAN setup.  
Zero external cloud APIs, Python standard library only (`server.py`), single-page dark UI (`static/index.html`), running on **port `5200`**.

---

## 1. How It Works (Architecture)

StoryStudio orchestrates your two local machines in an **audio-first, shot-based pipeline**:

```
[Browser UI :5200]
       │
       ▼
[StoryStudio server.py :5200]  (EVO-X2 — 192.168.0.104)
  ├── 1. Script & Storyboard ──► llama-server (:8081) — qwen4-35b-a3b (JSON mode)
  ├── 2. Voices & Timing     ──► QwenMovieStudio (:4000/api/tts) — Kokoro TTS (28 voices)
  ├── 3. Keyframe Painting   ──► RTX 5090 ComfyUI (192.168.0.17:8188) — Flux Schnell + Flux Redux
  ├── 4. Shot Animation      ──► RTX 5090 ComfyUI (192.168.0.17:8188) — Wan 2.2 5B / Sonic / LTX / Ken Burns
  └── 5. FX, Audio & Stitch  ──► local FFmpeg (speed ramps, impact shake, SFX, subtitles → H.264 MP4)
```

### The 3-Step Workflow

1. **Step 1 — Pitch**
   - Pick a **Pacing Mode** (*Story Mode* vs. *Action Sequence*), **Genre**, **Visual Style** (*Painterly Storybook, Anime Cinema, Graphic Novel, Stylized 3D, Watercolor Indie, Neo-Noir*), and **Shot Count** (4–12 shots).
   - `qwen4-35b-a3b` writes a structured JSON storyboard containing:
     - **Style Bible** (locked art direction + color/lighting palette applied to every keyframe)
     - **Cast** (repeatable character visual traits + auto-assigned Kokoro voices)
     - **Shot List** (`shotType`, `camera`, `visualPrompt`, `motionPrompt`, `speaker`, `dialogue`, `durationHint`, `pauseAfter`, `speed`, `shake`, `sfx`, `motionMode`).
   - Uses `response_format: json_object` and `enable_thinking: false` so storyboards generate cleanly and quickly even while sharing `:8081` with QwenGravity.

2. **Step 2 — Storyboard**
   - **Audio-first timing:** Clicking **All Voices** synthesizes every line via Kokoro TTS first, locking in exact per-shot durations before any video is rendered.
   - **Keyframe Painting:** Clicking **All Keyframes** (or **Paint Frame** / **Re-roll Frame** per shot) runs 4-step `flux1-schnell-fp8` (`832×480`, 16:9) on the RTX 5090. Shot 1 is automatically uploaded as a **Flux Redux** (`strength: 0.24`) reference image for Shots 2..N to keep visual style and palette consistent.
   - **Per-shot controls:** Edit any dialogue, visual prompt, motion prompt, camera move, engine (`Wan 2.2 5B`, `Sonic Lipsync`, `Ken Burns`, `LTX Video`), playback speed (`0.65x Slow-Mo`, `1x Normal`, `1.3x Fast`), impact `Shake`, or `SFX` (with instant audio preview).

3. **Step 3 — Screening Room (Render Movie)**
   - Background worker animates each shot using its selected engine (with automatic fallback chain: `Sonic → Wan 2.2 → Ken Burns`).
   - FFmpeg applies per-shot **speed ramps** (`setpts`), **impact camera shake + 2-frame flash**, mixes **dialogue + SFX** (`44.1 kHz` stereo AAC), concatenates all segments, optionally burns in clean subtitles, and outputs `projects/<id>/out/movie.mp4` (`H.264 yuv420p`, `-movflags +faststart`).

---

## 2. What We've Built So Far

### Project Files (`C:\Projects\StoryStudio\`)
- `server.py` — HTTP API, LLM director, Kokoro TTS client, ComfyUI workflow builder (Flux Schnell/Redux, Wan 2.2 5B, Sonic, LTX-Video), local Action SFX synthesizer, FFmpeg compositor, and Range-enabled video server.
- `static/index.html` — Single-page dark-mode 3-step studio UI with live service status pills, saved project switcher, interactive storyboard grid, and Screening Room player.
- `launch_storystudio.vbs` — One-click Windows launcher (starts `server.py` if not already running and opens `http://127.0.0.1:5200/`).
- `sfx/` — 5 built-in synthesized action SFX (`impact`, `explosion`, `sword_clang`, `laser_blast`, `heartbeat`), automatically merged with the 8 `QwenMovieStudio` SFX (`whoosh`, `vine_boom`, `alert`, `record_scratch`, `funk_drop`, `pop`, `ding`, `rimshot`).
- `projects/<id>/` — Self-contained per-project folders (`project.json`, `frames/`, `audio/`, `clips/`, `out/movie.mp4`).

### Key Milestones Completed
- **v1 Core Studio:** End-to-end Pitch → Storyboard → Render pipeline wired to EVO-X2 + RTX 5090.
- **Face Quality Upgrade:** Replaced `ltx-video-2b-v0.9.5` as the default with **`wan2.2_ti2v_5B_fp16`** (dramatically cleaner faces and brushwork) + **`SONICNativeLoader`** for audio-synced talking close-ups.
- **Action Sequence Mode:** Added fast-cut kinetic directing (1.4–2.4s beats, tight pauses, dynamic framing), per-shot speed ramps (`0.65x` / `1x` / `1.3x`), impact camera shake + flash, and 13 auto-tagged/mixable SFX.
- **LLM Reliability Fix:** Switched to native `json_object` response format + `enable_thinking: false` + 300s timeout so storyboard generation stays fast and reliable alongside QwenGravity.

### Real Observed Render Benchmarks (RTX 5090 Laptop)
- **Flux Schnell + Redux keyframes:** ~4.2 seconds per frame (~51s for a 12-shot storyboard).
- **Wan 2.2 5B (Action Mode, 1.5–2.4s cuts):** ~25–35 seconds per shot after initial model load (~7 minutes total for a 12-shot, ~23-second action sequence).
- **Wan 2.2 5B (Story Mode, 4–5s shots):** ~1m 45s–1m 55s per shot.
- **FFmpeg final assembly + FX + subtitles:** ~1–2 seconds.
- **Projected mini-series scaling:** ~18–20 minutes per finished minute at 100% Wan 2.2 (20 steps) → ~55–60 minutes for a 3-minute episode, or ~30–35 minutes when mixing Wan 2.2 with Ken Burns establishing/pause shots.

---

## 3. Future Upgrades Roadmap

### High-Impact Quality & Storytelling
1. **Background Music Beds (Auto-Ducked):** Add mood-tagged music loops (*Action, Tension, Drama, Comedy, Sci-Fi, Wholesome*) mixed underneath the full movie and automatically ducked (`sidechaincompress` / volume envelope) whenever characters speak.
2. **Per-Character Reference Portraits (Flux Redux / IP-Adapter):** Generate a dedicated character sheet portrait per cast member once, then condition each shot on the *speaking/featured character's* portrait instead of only Shot 1—keeping faces, hair, and outfits rock-solid across 20+ shots.
3. **J-Cuts & L-Cuts in FFmpeg:** Overlap dialogue audio by 0.25–0.4s across shot boundaries so conversations and transitions flow like edited cinema.
4. **Multi-Scene "Mini-Series" Builder:** Group 3–5 scenes into an Episode with a shared Cast + Style Bible, unattended overnight/background batch rendering, and chapter transitions.

### Speed & 5090 Optimization
5. **Wan 2.2 Step Control & 4-Step Distilled LoRA (LightX2V / CausVid):** Expose a quality/speed slider (`Fast 12 steps` / `Balanced 16 steps` / `Quality 20 steps`), plus optional 4-step LoRA support for **~4× faster** Wan 2.2 renders (~12–15 minutes for a full 3-minute episode).
6. **Smart Auto-Mix Preset:** Let the LLM automatically assign `Ken Burns` to wide establishing shots and quick reaction holds while reserving `Wan 2.2` / `Sonic` for hero movement and close-ups.
7. **Shape-Shifter Auto-Switch Integration:** Automatically ping the 5090 Node Agent (`192.168.0.17:4400/mode`) to switch the 5090 into `movie` mode (ComfyUI) if it happens to be in `coder` mode when a render starts.

### Workflow & Studio Integration
8. **One-Click Publish to BartFlix (`:4200`):** Copy finished `.mp4` + title/thumbnail directly into BartFlix so new shorts and mini-series episodes appear on the living room TV automatically.
9. **Drag-and-Drop Shot Reordering & Shot Duplication:** Quickly rearrange pacing or duplicate a shot's framing for reverse-angle continuity.
10. **5090 Dual-Engine Lipsync (`:5350`) Integration:** Optional fast Wav2Lip / MuseTalk v1.5 pass on top of Wan 2.2 medium/close-up clips for crisp lip-sync with full body motion.

### Multi-Platform Content Pipeline (YouTube / TikTok / Companion Website)
11. **YouTube Publishing Kit (per Episode):** Auto-generate a high-contrast `1280×720` thumbnail (Flux Schnell), SEO title/description, and exact chapter timestamps straight from `episode.json`.
12. **Auto-Shorts / TikTok Slicer (9:16 Vertical via FFmpeg):** Automatically extract the top 4–6 `[action]` and cliffhanger scenes from each finished episode into 30–60s vertical `9:16` clips with bold burned-in captions and a *"Watch full episode on YouTube"* end-card (~5 seconds total, zero extra GPU rendering).
13. **Companion Website ("Bonus Context" Export):** Export each episode's Cast Reference Portraits (`refs/*.png`), world lore/cultivation codex, behind-the-scenes keyframe gallery, and an LLM-expanded illustrated light-novel chapter as a static JSON/Markdown bundle ready to publish to a central fan/membership site.

