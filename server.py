"""
StoryStudio - Fast 3-step AI Storyboard & Short-Film Studio.

1. Pitch an idea -> Local LLM (Qwen4-35B on :8081) writes Style Bible, characters, and shot list.
2. Storyboard -> Generate Kokoro TTS voices (:4000) + Flux Schnell/Redux keyframes on RTX 5090 (:8188).
3. Render Movie -> Animate shots via LTX-Video I2V on RTX 5090 (or instant Ken Burns) + stitch with FFmpeg.

Python stdlib only. Port: 5200.
"""

import hashlib
import json
import math
import mimetypes
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import music_gen
import producer

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(ROOT, "static")
PROJECTS_DIR = os.path.join(ROOT, "projects")
EPISODES_DIR = os.path.join(ROOT, "episodes")
SFX_DIR = os.path.join(ROOT, "sfx")
MUSIC_DIR = os.path.join(ROOT, "music")
os.makedirs(PROJECTS_DIR, exist_ok=True)
os.makedirs(EPISODES_DIR, exist_ok=True)
os.makedirs(SFX_DIR, exist_ok=True)
os.makedirs(MUSIC_DIR, exist_ok=True)

PORT = int(os.environ.get("STORYSTUDIO_PORT", "5200"))
LLM_URL = os.environ.get("STORYSTUDIO_LLM_URL", "http://127.0.0.1:8081/v1/chat/completions")
LLM_MODELS_URL = os.environ.get("STORYSTUDIO_LLM_MODELS", "http://127.0.0.1:8081/v1/models")
QMS_BASE = os.environ.get("STORYSTUDIO_QMS_URL", "http://127.0.0.1:4000").rstrip("/")
COMFY_URL = os.environ.get("STORYSTUDIO_COMFY_URL", "http://192.168.0.17:8188").rstrip("/")

FFMPEG_CANDIDATES = [
    os.environ.get("FFMPEG_PATH", ""),
    r"C:\Projects\QwenMovieStudio\node_modules\ffmpeg-static\ffmpeg.exe",
    shutil.which("ffmpeg") or "",
]
FFMPEG = next((p for p in FFMPEG_CANDIDATES if p and os.path.isfile(p)), "")

FRAME_W = 832
FRAME_H = 480

STYLE_PRESETS = {
    "painterly": "warm painterly storybook illustration, rich brushwork, expressive faces, cinematic lighting, cohesive color palette, no text, no watermark",
    "donghua": "high-budget Chinese donghua xianxia animation still, luminous qi energy, flowing silk martial robes, misty jade peaks, dramatic volumetric lighting, sharp expressive faces, no text, no watermark",
    "ink_wash": "dramatic East Asian wuxia sumi-e ink-wash and watercolor animation frame, bold calligraphic brushwork, crimson and gold accents, swirling mist, cinematic composition, no text, no watermark",
    "anime": "high-budget Japanese anime film still, Makoto Shinkai and Studio Ghibli inspired, crisp linework, luminous atmosphere, expressive characters, no text, no watermark",
    "graphic_novel": "modern graphic novel illustration, clean ink outlines, bold cel shading, dramatic cinematic framing, rich atmospheric colors, no speech bubbles, no text",
    "pixar3d": "stylized 3D animated short film still, soft subsurface lighting, appealing expressive character design, shallow depth of field, cinematic composition, no text",
    "watercolor": "hand-painted watercolor and ink animation frame, delicate textures, warm indie short film aesthetic, expressive poses, no text, no watermark",
    "noir": "stylized neo-noir graphic illustration, high contrast chiaroscuro lighting, moody rain-slicked atmosphere, sharp cinematic composition, no text",
}

DEFAULT_VOICES = [
    {"id": "af_heart", "label": "Heart (US F)"},
    {"id": "af_bella", "label": "Bella (US F)"},
    {"id": "af_nova", "label": "Nova (US F)"},
    {"id": "af_sky", "label": "Sky (US F)"},
    {"id": "am_adam", "label": "Adam (US M)"},
    {"id": "am_echo", "label": "Echo (US M)"},
    {"id": "am_fenrir", "label": "Fenrir (US M)"},
    {"id": "am_michael", "label": "Michael (US M)"},
    {"id": "am_puck", "label": "Puck (US M)"},
    {"id": "bf_emma", "label": "Emma (UK F)"},
    {"id": "bm_george", "label": "George (UK M)"},
    {"id": "bm_lewis", "label": "Lewis (UK M)"},
]

_jobs_lock = threading.RLock()
_jobs = {}  # project_id -> {state, step, progress, message, error, movieUrl, updatedAt}
_model_cache = None
_comfy_caps_cache = None


# ---------------------------------------------------------------- helpers

def safe_id(raw):
    s = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw or ""))
    return s[:48]


def project_dir(pid):
    return os.path.join(PROJECTS_DIR, safe_id(pid))


def project_json_path(pid):
    return os.path.join(project_dir(pid), "project.json")


def load_project(pid):
    p = project_json_path(pid)
    if not os.path.isfile(p):
        return None
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def save_project(proj):
    pid = safe_id(proj["id"])
    pdir = project_dir(pid)
    for sub in ("frames", "audio", "clips", "out", "refs"):
        os.makedirs(os.path.join(pdir, sub), exist_ok=True)
    proj["updatedAt"] = time.time()
    tmp = project_json_path(pid) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(proj, f, indent=2)
    os.replace(tmp, project_json_path(pid))
    return proj


def list_projects():
    out = []
    for name in os.listdir(PROJECTS_DIR):
        p = os.path.join(PROJECTS_DIR, name, "project.json")
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                out.append({
                    "id": d.get("id", name),
                    "title": d.get("title", "Untitled"),
                    "genre": d.get("genre", ""),
                    "style": d.get("style", ""),
                    "shotCount": len(d.get("shots", [])),
                    "movieUrl": d.get("movieUrl"),
                    "updatedAt": d.get("updatedAt", 0),
                })
            except Exception:
                pass
    out.sort(key=lambda x: x.get("updatedAt", 0), reverse=True)
    return out


def set_job(pid, **kwargs):
    with _jobs_lock:
        cur = _jobs.get(pid, {})
        cur.update(kwargs)
        cur["updatedAt"] = time.time()
        _jobs[pid] = cur
        return dict(cur)


def get_job(pid):
    with _jobs_lock:
        return dict(_jobs.get(pid, {"state": "idle", "progress": 0, "message": ""}))


def http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


# ---------------------------------------------------------------- LLM

def get_llm_model():
    global _model_cache
    if _model_cache:
        return _model_cache
    try:
        data = http_json(LLM_MODELS_URL, timeout=5)
        models = data.get("data") or []
        if models:
            _model_cache = models[0].get("id", "qwen4-35b-a3b")
            return _model_cache
    except Exception:
        pass
    return "qwen4-35b-a3b"


def extract_json_object(text):
    text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip()
    # Strip markdown code fences if present
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start:end + 1]
    return json.loads(text)


def _write_wav(path, samples, sr=44100):
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        raw = b"".join(struct.pack("<h", max(-32767, min(32767, int(s * 32767)))) for s in samples)
        wf.writeframes(raw)


def ensure_action_sfx():
    """Synthesize punchy local action SFX WAVs on startup (zero external deps)."""
    sr = 44100
    rng = random.Random(42)

    def gen_impact():
        n = int(sr * 0.75)
        out = []
        for i in range(n):
            t = i / sr
            freq = 140 * math.exp(-t * 14) + 36
            thump = math.sin(2 * math.pi * freq * t) * math.exp(-t * 6.5)
            crack = (rng.uniform(-1, 1)) * math.exp(-t * 28) * 0.65
            out.append(0.85 * thump + crack)
        return out

    def gen_explosion():
        n = int(sr * 1.6)
        out = []
        lp = 0.0
        for i in range(n):
            t = i / sr
            noise = rng.uniform(-1, 1)
            lp = lp * 0.92 + noise * 0.08
            sub = math.sin(2 * math.pi * (55 * math.exp(-t * 1.8) + 22) * t) * math.exp(-t * 2.1)
            env = math.exp(-t * 2.0) * (1.0 - math.exp(-t * 80))
            out.append((lp * 3.8 * env + sub * 0.7) * 0.8)
        return out

    def gen_sword_clang():
        n = int(sr * 0.9)
        out = []
        freqs = (1180, 1730, 2640, 3890, 5120)
        for i in range(n):
            t = i / sr
            ring = sum(math.sin(2 * math.pi * f * t + 0.4 * math.sin(2 * math.pi * 120 * t)) for f in freqs) / len(freqs)
            hit = rng.uniform(-1, 1) * math.exp(-t * 60) * 0.5
            out.append(ring * math.exp(-t * 5.2) * 0.75 + hit)
        return out

    def gen_laser_blast():
        n = int(sr * 0.55)
        out = []
        phase = 0.0
        for i in range(n):
            t = i / sr
            freq = 1600 * math.exp(-t * 9.5) + 110
            phase += 2 * math.pi * freq / sr
            env = math.exp(-t * 5.5) * (1.0 - math.exp(-t * 120))
            out.append((math.sin(phase) * 0.7 + 0.3 * math.sin(phase * 2.0)) * env * 0.8)
        return out

    def gen_heartbeat():
        n = int(sr * 1.1)
        out = []
        for i in range(n):
            t = i / sr
            b1 = math.sin(2 * math.pi * 55 * t) * math.exp(-((t - 0.12) / 0.06) ** 2)
            b2 = math.sin(2 * math.pi * 48 * t) * math.exp(-((t - 0.36) / 0.07) ** 2) * 0.75
            out.append((b1 + b2) * 0.9)
        return out

    makers = {
        "impact": gen_impact,
        "explosion": gen_explosion,
        "sword_clang": gen_sword_clang,
        "laser_blast": gen_laser_blast,
        "heartbeat": gen_heartbeat,
    }
    for name, fn in makers.items():
        p = os.path.join(SFX_DIR, f"{name}.wav")
        if not os.path.isfile(p):
            _write_wav(p, fn(), sr)


def fetch_sfx():
    ensure_action_sfx()
    found = {}
    for fname in sorted(os.listdir(SFX_DIR)):
        if fname.lower().endswith(".wav"):
            name = os.path.splitext(fname)[0]
            found[name] = {"name": name, "wavUrl": f"/sfx/{fname}", "source": "local"}
    try:
        data = http_json(f"{QMS_BASE}/api/sfx", timeout=3)
        for item in data.get("sfx") or []:
            name = item.get("name")
            if name and name not in found:
                found[name] = {"name": name, "wavUrl": f"{QMS_BASE}{item['wavUrl']}", "source": "qms"}
    except Exception:
        pass
    return list(found.values())


def resolve_sfx_path(sfx_name):
    if not sfx_name:
        return None
    clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(sfx_name))
    if not clean:
        return None
    local = os.path.join(SFX_DIR, f"{clean}.wav")
    if os.path.isfile(local):
        return local
    # Try fetching from QwenMovieStudio SFX cache
    try:
        url = f"{QMS_BASE}/cache/sfx/{clean}.wav"
        with urllib.request.urlopen(url, timeout=10) as r:
            with open(local, "wb") as f:
                f.write(r.read())
        return local
    except Exception:
        return None


def pick_smart_motion(shot, is_action=False):
    st = (shot.get("shotType") or "medium").lower()
    dlg = (shot.get("dialogue") or "").strip()
    if st in ("establishing", "reaction") and not shot.get("shake"):
        return "kenburns"
    if not is_action and st == "closeup" and dlg:
        return "sonic"
    try:
        if get_comfy_caps().get("wan14TurboReady"):
            return "wan14"  # 14B FP8 + LightX2V 4-step LoRAs: ~4x faster than 5B @ 16 steps
    except Exception:
        pass
    return "wan22"


def generate_storyboard_llm(premise, genre, style_key, shot_count, voices, pacing="story"):
    style_desc = STYLE_PRESETS.get(style_key, STYLE_PRESETS["painterly"])
    voice_ids = [v["id"] for v in voices[:16]]
    sfx_names = [x["name"] for x in fetch_sfx()]
    is_action = (pacing == "action")

    if is_action:
        pacing_rules = (
            "ACTION SEQUENCE RULES (CRITICAL):\n"
            "- Direct this like a kinetic high-budget action scene: Setup -> Anticipation -> Lunge/Chase -> Impact -> Reaction/Aftermath.\n"
            "- Use FAST CUTS: most shots should be 1.4 to 2.4 seconds long (`durationHint`), with `pauseAfter` between 0.0 and 0.15.\n"
            "- Keep 60-80% of shots SILENT pure visual action (empty `speaker` and `dialogue`). When a character does speak, keep it to a punchy 2-6 word shout or one-liner.\n"
            "- Use dynamic cinema framing in `visualPrompt`: low-angle hero shots, dutch tilts, over-the-shoulder chases, flying sparks/debris, extreme close-ups on eyes or weapons.\n"
            "- Write intense physical kinetic verbs in `motionPrompt`: fast handheld tracking camera, whip pan, explosive lunge forward, sparks erupting, cape whipping, shockwave.\n"
            "- Set `speed` to 1.3 on fast chase/lunge shots, 0.65 on the climax impact shot (dramatic slow-mo), and 1.0 on normal shots.\n"
            "- Set `shake` to true on impacts, collisions, explosions, or hard landings (2-4 shots total).\n"
            f"- Tag key beats with `sfx` chosen ONLY from: {', '.join(sfx_names)} (or empty string).\n"
        )
    else:
        pacing_rules = (
            "STORYTELLING RULES:\n"
            "- Open with a strong establishing shot that sets the world.\n"
            "- Include at least one brief silent reaction or visual beat where dialogue is empty and durationHint is 1.8.\n"
            "- Keep dialogue punchy, natural, and under 18 words per shot so each shot runs 2.5 to 5 seconds.\n"
            "- Set `speed` to 1.0, `shake` to false (unless there is a dramatic impact), and optional `sfx` from: "
            f"{', '.join(sfx_names)} (or empty string).\n"
        )

    system = (
        "You are an acclaimed animated film director and storyboard artist. "
        "Given a premise, genre, pacing mode, and visual style, write a tight, vivid storyboard.\n"
        "Respond ONLY with valid JSON (no commentary, no markdown outside the JSON) matching this schema:\n"
        "{\n"
        '  "title": "Short punchy title",\n'
        '  "styleBible": "1-2 sentences describing the exact visual art style, color palette, and lighting used in every shot",\n'
        '  "characters": [\n'
        '    {"name": "Name", "appearance": "Concise repeatable visual description (age, hair, outfit, colors)", "voice": "voice_id"}\n'
        "  ],\n"
        '  "shots": [\n'
        "    {\n"
        '      "shotType": "establishing | action | medium | closeup | reaction | impact",\n'
        '      "camera": "zoom-in | zoom-out | pan-left | pan-right | static",\n'
        '      "visualPrompt": "Detailed single-frame composition description including character appearance, expression, pose, setting, and lighting (NO speech bubbles or text)",\n'
        '      "motionPrompt": "Concrete description of physical motion and camera movement for this shot",\n'
        '      "speaker": "Character name or Narrator or empty string for silent action/reaction shots",\n'
        '      "dialogue": "Crisp spoken line, or empty string for a silent beat",\n'
        '      "durationHint": 2.0,\n'
        '      "pauseAfter": 0.2,\n'
        '      "speed": 1.0,\n'
        '      "shake": false,\n'
        '      "sfx": ""\n'
        "    }\n"
        "  ]\n"
        "}\n"
        + pacing_rules +
        "- Repeat each character's key outfit/visual traits in every visualPrompt where they appear so image generation stays consistent.\n"
        f"- Choose character voices ONLY from this list: {', '.join(voice_ids)}."
    )
    user = (
        f"Premise: {premise}\n"
        f"Genre/Tone: {genre}\n"
        f"Pacing Mode: {'HIGH-OCTANE ACTION SEQUENCE' if is_action else 'NARRATIVE STORY'}\n"
        f"Base Visual Style: {style_desc}\n"
        f"Target number of shots: {shot_count}\n"
    )
    payload = {
        "model": get_llm_model(),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
        "max_tokens": 4500,
        "temperature": 0.75,
    }
    res = http_json(LLM_URL, payload=payload, timeout=300)
    raw = res["choices"][0]["message"]["content"]
    parsed = extract_json_object(raw)

    chars = parsed.get("characters") or []
    valid_set = set(v["id"] for v in voices)
    for i, c in enumerate(chars):
        if c.get("voice") not in valid_set:
            c["voice"] = voice_ids[i % len(voice_ids)]

    valid_sfx = set(sfx_names)
    shots = []
    for idx, s in enumerate(parsed.get("shots") or []):
        st = s.get("shotType", "action" if is_action else "medium")
        dlg = str(s.get("dialogue", "")).strip()
        sfx_val = str(s.get("sfx") or "").strip()
        if sfx_val not in valid_sfx:
            sfx_val = ""
        spd = float(s.get("speed") or 1.0)
        if spd not in (0.65, 1.0, 1.3):
            spd = 0.65 if spd < 0.85 else (1.3 if spd > 1.15 else 1.0)
        shot_obj = {
            "id": f"shot_{idx+1}_{uuid.uuid4().hex[:5]}",
            "shotType": st,
            "camera": s.get("camera", "zoom-in"),
            "visualPrompt": str(s.get("visualPrompt", "")).strip(),
            "motionPrompt": str(s.get("motionPrompt", "dynamic kinetic motion")).strip(),
            "speaker": str(s.get("speaker", "")).strip(),
            "dialogue": dlg,
            "durationHint": round(max(1.0, min(5.0, float(s.get("durationHint") or (1.8 if is_action else 2.2)))), 2),
            "pauseAfter": round(max(0.0, min(2.0, float(s.get("pauseAfter") if s.get("pauseAfter") is not None else (0.05 if is_action else 0.4)))), 2),
            "speed": spd,
            "shake": bool(s.get("shake", False)),
            "sfx": sfx_val,
            "motionMode": "wan22",
            "seed": random.randint(1000, 999999),
            "frameUrl": None,
            "audioUrl": None,
            "clipUrl": None,
            "durationSec": 0.0,
        }
        shot_obj["motionMode"] = pick_smart_motion(shot_obj, is_action=is_action)
        shots.append(shot_obj)

    pid = uuid.uuid4().hex[:10]
    proj = {
        "id": pid,
        "title": str(parsed.get("title") or "Untitled Story").strip(),
        "premise": premise,
        "genre": genre,
        "pacing": pacing,
        "style": style_key,
        "styleBible": str(parsed.get("styleBible") or style_desc).strip(),
        "characters": chars,
        "shots": shots,
        "subtitles": not is_action,
        "musicTrack": music_gen.pick_default_music(premise, genre, pacing),
        "musicVolume": "balanced",
        "wanSteps": 16,
        "defaultMotion": "wan22",
        "movieUrl": None,
        "createdAt": time.time(),
        "updatedAt": time.time(),
    }
    return save_project(proj)


# ---------------------------------------------------------------- Kokoro TTS

def fetch_voices():
    try:
        data = http_json(f"{QMS_BASE}/api/voices", timeout=4)
        vs = data.get("voices") or []
        if vs:
            return [
                {"id": v["id"], "label": f"{v.get('label', v['id'])} ({v.get('accent','')}{' ' + v['gender'][0].upper() if v.get('gender') else ''})".strip()}
                for v in vs
            ]
    except Exception:
        pass
    return DEFAULT_VOICES


def generate_shot_tts(proj, shot):
    text = (shot.get("dialogue") or "").strip()
    if not text:
        shot["audioUrl"] = None
        shot["durationSec"] = max(1.5, float(shot.get("pauseAfter") or 1.8))
        return shot

    # Find voice for speaker
    voice = "af_heart"
    speaker = (shot.get("speaker") or "").strip().lower()
    for c in proj.get("characters") or []:
        if (c.get("name") or "").strip().lower() == speaker and c.get("voice"):
            voice = c["voice"]
            break
    if shot.get("voice"):
        voice = shot["voice"]

    data = http_json(f"{QMS_BASE}/api/tts", payload={"text": text, "voice": voice, "speed": 1.0}, timeout=60)
    wav_url = data.get("wavUrl", "")
    if wav_url.startswith("/"):
        wav_url = QMS_BASE + wav_url
    dur = float(data.get("durationSec") or 0)

    # Download wav into project audio/ folder so project is self-contained
    out_name = f"{shot['id']}.wav"
    out_path = os.path.join(project_dir(proj["id"]), "audio", out_name)
    with urllib.request.urlopen(wav_url, timeout=30) as r:
        with open(out_path, "wb") as f:
            f.write(r.read())

    shot["audioUrl"] = f"/projects/{proj['id']}/audio/{out_name}?t={int(time.time())}"
    shot["durationSec"] = round(dur, 2)
    return shot


# ---------------------------------------------------------------- ComfyUI (RTX 5090)

def get_comfy_caps(force=False):
    global _comfy_caps_cache
    if _comfy_caps_cache and not force:
        return _comfy_caps_cache
    try:
        ckpts = http_json(f"{COMFY_URL}/object_info/CheckpointLoaderSimple", timeout=4)
        ckpt_list = ckpts.get("CheckpointLoaderSimple", {}).get("input", {}).get("required", {}).get("ckpt_name", [[]])[0]
        clips = http_json(f"{COMFY_URL}/object_info/CLIPLoader", timeout=4)
        clip_list = clips.get("CLIPLoader", {}).get("input", {}).get("required", {}).get("clip_name", [[]])[0]
        style_models, clip_visions = [], []
        try:
            sm = http_json(f"{COMFY_URL}/object_info/StyleModelLoader", timeout=3)
            style_models = sm.get("StyleModelLoader", {}).get("input", {}).get("required", {}).get("style_model_name", [[]])[0]
            cv = http_json(f"{COMFY_URL}/object_info/CLIPVisionLoader", timeout=3)
            clip_visions = cv.get("CLIPVisionLoader", {}).get("input", {}).get("required", {}).get("clip_name", [[]])[0]
        except Exception:
            pass
        unets, vaes, loras = [], [], []
        try:
            un = http_json(f"{COMFY_URL}/object_info/UNETLoader", timeout=3)
            unets = un.get("UNETLoader", {}).get("input", {}).get("required", {}).get("unet_name", [[]])[0]
            va = http_json(f"{COMFY_URL}/object_info/VAELoader", timeout=3)
            vaes = va.get("VAELoader", {}).get("input", {}).get("required", {}).get("vae_name", [[]])[0]
            lr = http_json(f"{COMFY_URL}/object_info/LoraLoaderModelOnly", timeout=3)
            loras = lr.get("LoraLoaderModelOnly", {}).get("input", {}).get("required", {}).get("lora_name", [[]])[0]
        except Exception:
            pass
        sonic_ready = False
        try:
            sn = http_json(f"{COMFY_URL}/object_info/SONICNativeLoader", timeout=3)
            sonic_ready = bool(sn.get("SONICNativeLoader"))
        except Exception:
            pass
        save_video = False
        try:
            sv1 = http_json(f"{COMFY_URL}/object_info/CreateVideo", timeout=3)
            sv2 = http_json(f"{COMFY_URL}/object_info/SaveVideo", timeout=3)
            save_video = bool(sv1.get("CreateVideo") and sv2.get("SaveVideo"))
        except Exception:
            pass

        flux_ckpt = next((c for c in ckpt_list if "flux" in c.lower()), ckpt_list[0] if ckpt_list else None)
        ltx_ckpt = next((c for c in ckpt_list if "ltx" in c.lower()), None)
        svd_ckpt = next((c for c in ckpt_list if "svd" in c.lower()), None)
        t5_clip = next((c for c in clip_list if "t5" in c.lower() and "umt5" not in c.lower()), next((c for c in clip_list if "t5" in c.lower()), None))
        umt5_clip = next((c for c in clip_list if "umt5" in c.lower()), None)
        wan_unet = next((u for u in unets if "wan2.2" in u.lower() and "5b" in u.lower()), next((u for u in unets if "wan" in u.lower()), None))
        wan_vae = next((v for v in vaes if v.lower().startswith("wan2.2_vae")), next((v for v in vaes if "wan" in v.lower()), None))
        wan14_high = next((u for u in unets if "wan2.2" in u.lower() and "14b" in u.lower() and "high" in u.lower()), None)
        wan14_low = next((u for u in unets if "wan2.2" in u.lower() and "14b" in u.lower() and "low" in u.lower()), None)
        wan21_vae = next((v for v in vaes if "2.1_vae" in v.lower()), None)
        lora_high = next((l for l in loras if "lightx2v" in l.lower() and "high" in l.lower()), None)
        lora_low = next((l for l in loras if "lightx2v" in l.lower() and "low" in l.lower()), None)
        redux_style = next((s for s in style_models if "redux" in s.lower()), style_models[0] if style_models else None)
        redux_cv = next((c for c in clip_visions if "sigclip" in c.lower()), clip_visions[0] if clip_visions else None)

        _comfy_caps_cache = {
            "online": True,
            "fluxCkpt": flux_ckpt,
            "ltxCkpt": ltx_ckpt,
            "svdCkpt": svd_ckpt,
            "t5Clip": t5_clip,
            "umt5Clip": umt5_clip,
            "wanUnet": wan_unet,
            "wanVae": wan_vae,
            "wan14High": wan14_high,
            "wan14Low": wan14_low,
            "wan21Vae": wan21_vae,
            "loraHigh": lora_high,
            "loraLow": lora_low,
            "wan14TurboReady": bool(wan14_high and wan14_low and wan21_vae and umt5_clip and lora_high and lora_low),
            "sonicReady": sonic_ready,
            "reduxStyle": redux_style,
            "reduxCv": redux_cv,
            "saveVideo": save_video,
        }
        return _comfy_caps_cache
    except Exception:
        return {"online": False}


def upload_to_comfy(local_path, target_name):
    boundary = "----StoryStudioBoundary" + uuid.uuid4().hex[:12]
    with open(local_path, "rb") as f:
        file_bytes = f.read()
    low = target_name.lower()
    mime = "audio/wav" if low.endswith(".wav") else ("image/png" if low.endswith(".png") else "application/octet-stream")
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\ninput\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n".encode(),
        (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"image\"; filename=\"{target_name}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode() + file_bytes + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{COMFY_URL}/upload/image",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8", errors="replace"))
    return data.get("name") or target_name


def free_comfy_vram():
    """Ask ComfyUI on the 5090 to unload cached models and free VRAM before switching pipelines."""
    try:
        http_json(f"{COMFY_URL}/free", payload={"unload_models": True, "free_memory": True}, timeout=10)
        time.sleep(0.5)
    except Exception:
        pass


def run_comfy_workflow(workflow, timeout_sec=240, retry_oom=True):
    res = http_json(f"{COMFY_URL}/prompt", payload={"prompt": workflow}, timeout=30)
    prompt_id = res["prompt_id"]
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        time.sleep(0.8)
        hist = http_json(f"{COMFY_URL}/history/{prompt_id}", timeout=15)
        entry = hist.get(prompt_id)
        if not entry:
            continue
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            err_txt = str(status.get("messages"))
            if retry_oom and "OutOfMemoryError" in err_txt:
                print("[storystudio] ComfyUI OOM detected — freeing 5090 VRAM and retrying once...", flush=True)
                free_comfy_vram()
                return run_comfy_workflow(workflow, timeout_sec=timeout_sec, retry_oom=False)
            raise RuntimeError(f"ComfyUI error: {err_txt[:300]}")
        outputs = entry.get("outputs") or {}
        if outputs:
            for node_out in outputs.values():
                for key in ("videos", "gifs", "images", "latents"):
                    items = node_out.get(key)
                    if items:
                        return items
    raise TimeoutError("Timed out waiting for ComfyUI on 5090")


def download_comfy_file(meta, out_path):
    qs = urllib.parse.urlencode({
        "filename": meta["filename"],
        "subfolder": meta.get("subfolder", ""),
        "type": meta.get("type", "output"),
    })
    with urllib.request.urlopen(f"{COMFY_URL}/view?{qs}", timeout=60) as r:
        with open(out_path, "wb") as f:
            f.write(r.read())


def char_slug(name):
    return re.sub(r"[^a-z0-9]+", "_", str(name or "char").lower()).strip("_") or "char"


def generate_character_ref(proj, char_name, reroll=False):
    caps = get_comfy_caps()
    if not caps.get("online") or not caps.get("fluxCkpt"):
        raise RuntimeError(f"ComfyUI at {COMFY_URL} is offline or missing Flux checkpoint.")

    target = None
    for c in proj.get("characters") or []:
        if (c.get("name") or "").strip().lower() == (char_name or "").strip().lower():
            target = c
            break
    if not target:
        raise RuntimeError(f"Character not found: {char_name}")

    ckpt = caps["fluxCkpt"]
    is_flux = "flux" in ckpt.lower()
    style_bible = proj.get("styleBible") or STYLE_PRESETS.get(proj.get("style", "painterly"), "")
    appearance = target.get("appearance") or target.get("name")
    prompt = (
        f"Clean character reference portrait, waist-up three-quarter view facing camera, "
        f"clear face and outfit details, neutral studio lighting: {appearance}. Style: {style_bible}"
    )
    if reroll or not target.get("seed"):
        target["seed"] = random.randint(1000, 999999)
    seed = int(target["seed"])

    wf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "" if is_flux else "blurry, watermark, text, deformed", "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 640, "height": 640, "batch_size": 1}},
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 4 if is_flux else 20,
                "cfg": 1.0 if is_flux else 7.0,
                "sampler_name": "euler",
                "scheduler": "simple" if is_flux else "normal",
                "denoise": 1.0,
                "model": ["1", 0],
                "positive": ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["4", 0],
            },
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "storystudio_charref", "images": ["6", 0]}},
    }

    items = run_comfy_workflow(wf, timeout_sec=180)
    os.makedirs(os.path.join(project_dir(proj["id"]), "refs"), exist_ok=True)
    slug = char_slug(target.get("name"))
    out_name = f"{slug}.png"
    out_path = os.path.join(project_dir(proj["id"]), "refs", out_name)
    download_comfy_file(items[0], out_path)
    target["refUrl"] = f"/projects/{proj['id']}/refs/{out_name}?t={int(time.time())}"
    return target


def _pick_shot_ref(proj, shot):
    """Shot-type-aware Flux Redux conditioning:
    - action / impact / establishing / insert: NO Redux (0.0) so Flux paints wild, varied staging & backgrounds.
    - medium: ultra-light Redux (0.12) for outfit/color nudge without hijacking pose.
    - closeup / reaction: moderate Redux (0.22) to keep face/identity consistent."""
    st = (shot.get("shotType") or "medium").lower()
    if st in ("action", "impact", "establishing", "insert"):
        return None, 0.0, None

    strength = 0.22 if st in ("closeup", "reaction") else 0.12
    pdir = project_dir(proj["id"])
    speaker = (shot.get("speaker") or "").strip().lower()
    vis = (shot.get("visualPrompt") or "").lower()
    chars = proj.get("characters") or []

    # 1. Exact speaker match with existing ref
    if speaker and speaker != "narrator":
        for c in chars:
            if (c.get("name") or "").strip().lower() == speaker:
                p = os.path.join(pdir, "refs", f"{char_slug(c.get('name'))}.png")
                if os.path.isfile(p):
                    return p, strength, f"ss_cref_{proj['id']}_{char_slug(c.get('name'))}.png"
    # 2. Mentioned character in visualPrompt with existing ref
    for c in chars:
        cname = (c.get("name") or "").strip()
        if cname and cname.lower() != "narrator" and cname.lower() in vis:
            p = os.path.join(pdir, "refs", f"{char_slug(cname)}.png")
            if os.path.isfile(p):
                return p, strength, f"ss_cref_{proj['id']}_{char_slug(cname)}.png"
    return None, 0.0, None


def generate_shot_frame(proj, shot, use_style_ref=True):
    caps = get_comfy_caps()
    if not caps.get("online") or not caps.get("fluxCkpt"):
        raise RuntimeError(f"ComfyUI at {COMFY_URL} is offline or missing Flux checkpoint.")

    ckpt = caps["fluxCkpt"]
    is_flux = "flux" in ckpt.lower()
    style_bible = proj.get("styleBible") or STYLE_PRESETS.get(proj.get("style", "painterly"), "")
    scene_atmo = (proj.get("sceneAtmosphere") or "").strip()
    atmo_part = f" Setting & Lighting: {scene_atmo}." if scene_atmo else ""
    full_prompt = f"{shot.get('visualPrompt', '')}.{atmo_part} Art Style: {style_bible}"
    seed = int(shot.get("seed") or random.randint(1000, 999999))

    # Flux Redux: prefer character reference portrait (tight face/outfit lock), else Shot 1 style anchor
    ref_name = None
    ref_strength = 0.24
    if is_flux and use_style_ref and caps.get("reduxStyle") and caps.get("reduxCv"):
        ref_path, ref_strength, target_name = _pick_shot_ref(proj, shot)
        if ref_path:
            ref_name = upload_to_comfy(ref_path, target_name)

    wf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": full_prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "" if is_flux else "blurry, watermark, text, deformed", "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": FRAME_W, "height": FRAME_H, "batch_size": 1}},
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 4 if is_flux else 20,
                "cfg": 1.0 if is_flux else 7.0,
                "sampler_name": "euler",
                "scheduler": "simple" if is_flux else "normal",
                "denoise": 1.0,
                "model": ["1", 0],
                "positive": ["12", 0] if ref_name else ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["4", 0],
            },
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "storystudio_frame", "images": ["6", 0]}},
    }

    if ref_name:
        wf["8"] = {"class_type": "StyleModelLoader", "inputs": {"style_model_name": caps["reduxStyle"]}}
        wf["9"] = {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": caps["reduxCv"]}}
        wf["10"] = {"class_type": "LoadImage", "inputs": {"image": ref_name}}
        wf["11"] = {"class_type": "CLIPVisionEncode", "inputs": {"clip_vision": ["9", 0], "image": ["10", 0], "crop": "none"}}
        wf["12"] = {
            "class_type": "StyleModelApply",
            "inputs": {
                "conditioning": ["2", 0],
                "style_model": ["8", 0],
                "clip_vision_output": ["11", 0],
                "strength": ref_strength,
                "strength_type": "multiply",
            },
        }

    items = run_comfy_workflow(wf, timeout_sec=180)
    out_name = f"{shot['id']}.png"
    out_path = os.path.join(project_dir(proj["id"]), "frames", out_name)
    download_comfy_file(items[0], out_path)
    shot["frameUrl"] = f"/projects/{proj['id']}/frames/{out_name}?t={int(time.time())}"
    shot["clipUrl"] = None  # invalidate old clip when frame changes
    return shot


# ---------------------------------------------------------------- Animation & FFmpeg

def run_ffmpeg(args):
    if not FFMPEG:
        raise RuntimeError("FFmpeg not found on this machine.")
    proc = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg failed: {proc.stderr[-400:]}")


def animate_shot_kenburns(proj, shot, duration_sec):
    frame_path = os.path.join(project_dir(proj["id"]), "frames", f"{shot['id']}.png")
    if not os.path.isfile(frame_path):
        raise RuntimeError("Generate keyframe first.")
    out_name = f"{shot['id']}.mp4"
    out_path = os.path.join(project_dir(proj["id"]), "clips", out_name)
    fps = 24
    frames = max(24, int(round(duration_sec * fps)))
    cam = shot.get("camera", "zoom-in")

    # Smooth Ken Burns using high-res upscale then zoompan to avoid jitter
    if cam == "zoom-out":
        zp = f"zoompan=z='max(1.0,1.14-0.14*on/{frames})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={FRAME_W}x{FRAME_H}:fps={fps}"
    elif cam == "pan-left":
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(1-on/{frames})':y='ih/2-(ih/zoom/2)':d={frames}:s={FRAME_W}x{FRAME_H}:fps={fps}"
    elif cam == "pan-right":
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(on/{frames})':y='ih/2-(ih/zoom/2)':d={frames}:s={FRAME_W}x{FRAME_H}:fps={fps}"
    elif cam == "static":
        zp = f"zoompan=z='1.02':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={FRAME_W}x{FRAME_H}:fps={fps}"
    else:  # zoom-in
        zp = f"zoompan=z='min(1.14,1.0+0.14*on/{frames})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={FRAME_W}x{FRAME_H}:fps={fps}"

    vf = f"scale=1664:960:flags=lanczos,{zp},format=yuv420p"
    run_ffmpeg(["-y", "-loop", "1", "-i", frame_path, "-vf", vf, "-t", f"{duration_sec:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-movflags", "+faststart", out_path])
    shot["clipUrl"] = f"/projects/{proj['id']}/clips/{out_name}?t={int(time.time())}"
    return out_path


def extract_last_frame(clip_path, out_png_path):
    """Extract the exact final frame of a rendered shot clip to chain seamlessly into the next shot."""
    run_ffmpeg(["-y", "-sseof", "-0.08", "-i", clip_path, "-frames:v", "1", "-q:v", "2", out_png_path])


def _save_comfy_clip_to_mp4(proj, shot, items, src_fps, duration_sec):
    out_name = f"{shot['id']}.mp4"
    out_path = os.path.join(project_dir(proj["id"]), "clips", out_name)
    raw_mp4 = out_path + ".raw.mp4"

    first = items[0]
    if first["filename"].lower().endswith((".mp4", ".webm", ".mov")):
        download_comfy_file(first, raw_mp4)
    else:
        tmp_dir = os.path.join(project_dir(proj["id"]), "clips", f"_tmp_{shot['id']}")
        os.makedirs(tmp_dir, exist_ok=True)
        for i, meta in enumerate(items):
            download_comfy_file(meta, os.path.join(tmp_dir, f"f_{i:04d}.png"))
        run_ffmpeg(["-y", "-framerate", str(src_fps), "-i", os.path.join(tmp_dir, "f_%04d.png"),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", raw_mp4])
        shutil.rmtree(tmp_dir, ignore_errors=True)

    vf = f"scale={FRAME_W}:{FRAME_H}:force_original_aspect_ratio=increase,crop={FRAME_W}:{FRAME_H},tpad=stop_mode=clone:stop_duration=10,format=yuv420p"
    run_ffmpeg(["-y", "-i", raw_mp4, "-vf", vf, "-r", "24", "-t", f"{duration_sec:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-movflags", "+faststart", out_path])
    try:
        os.remove(raw_mp4)
    except OSError:
        pass
    shot["clipUrl"] = f"/projects/{proj['id']}/clips/{out_name}?t={int(time.time())}"
    return out_path


def animate_shot_wan14_turbo(proj, shot, duration_sec):
    """2-Pass Split-VRAM Wan 2.2 14B I2V FP8 + 4-step LightX2V LoRAs (fits cleanly in 24 GB VRAM).
    Pass 1 runs High-Noise 14B (steps 0..2) -> SaveLatent -> POST /free.
    Pass 2 runs Low-Noise 14B (steps 2..4) -> VAEDecode -> SaveVideo.
    """
    caps = get_comfy_caps()
    frame_path = os.path.join(project_dir(proj["id"]), "frames", f"{shot['id']}.png")
    img_name = upload_to_comfy(frame_path, f"ss_w14_{proj['id']}_{shot['id']}.png")
    w, h = 768, 448
    raw_frames = max(21, min(81, int(round(min(5.0, duration_sec) * 16))))
    length = ((raw_frames - 1) // 4) * 4 + 1
    seed = int(shot.get("seed") or 42)
    motion_prompt = f"{shot.get('motionPrompt') or 'dynamic natural cinematic motion, expressive face, steady camera'}. {shot.get('visualPrompt', '')[:160]}"
    neg_prompt = "distorted face, melting face, warped eyes, extra limbs, blurry, watermark, text"

    # Free any previous pipeline (Flux / Sonic / 5B) so Pass 1 gets the full 24 GB VRAM
    free_comfy_vram()

    # ---- PASS 1: High-Noise 14B (steps 0 -> 2) ----
    wf_high = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": caps["wan14High"], "weight_dtype": "fp8_e4m3fn_fast"}},
        "2": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": caps["loraHigh"], "strength_model": 1.0}},
        "3": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["2", 0], "shift": 5.0}},
        "5": {"class_type": "CLIPLoader", "inputs": {"clip_name": caps["umt5Clip"], "type": "wan"}},
        "6": {"class_type": "VAELoader", "inputs": {"vae_name": caps["wan21Vae"]}},
        "7": {"class_type": "LoadImage", "inputs": {"image": img_name}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"text": motion_prompt, "clip": ["5", 0]}},
        "9": {"class_type": "CLIPTextEncode", "inputs": {"text": neg_prompt, "clip": ["5", 0]}},
        "10": {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": ["8", 0],
                "negative": ["9", 0],
                "vae": ["6", 0],
                "width": w,
                "height": h,
                "length": length,
                "batch_size": 1,
                "start_image": ["7", 0],
            },
        },
        "11": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["3", 0],
                "add_noise": "enable",
                "noise_seed": seed,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["10", 0],
                "negative": ["10", 1],
                "latent_image": ["10", 2],
                "start_at_step": 0,
                "end_at_step": 2,
                "return_with_leftover_noise": "enable",
            },
        },
        "12": {"class_type": "SaveLatent", "inputs": {"samples": ["11", 0], "filename_prefix": f"latents/ss_w14_{proj['id']}_{shot['id']}"}},
    }
    lat_items = run_comfy_workflow(wf_high, timeout_sec=300)
    tmp_lat = os.path.join(project_dir(proj["id"]), "clips", f"_tmp_{shot['id']}.latent")
    os.makedirs(os.path.dirname(tmp_lat), exist_ok=True)
    download_comfy_file(lat_items[0], tmp_lat)
    try:
        lat_input_name = upload_to_comfy(tmp_lat, f"ss_w14_{proj['id']}_{shot['id']}.latent")
    finally:
        try:
            os.remove(tmp_lat)
        except OSError:
            pass

    # Completely unload High-Noise 14B before loading Low-Noise 14B!
    free_comfy_vram()

    # ---- PASS 2: Low-Noise 14B (steps 2 -> 4) ----
    wf_low = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": caps["wan14Low"], "weight_dtype": "fp8_e4m3fn_fast"}},
        "2": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": caps["loraLow"], "strength_model": 1.0}},
        "3": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["2", 0], "shift": 5.0}},
        "5": {"class_type": "CLIPLoader", "inputs": {"clip_name": caps["umt5Clip"], "type": "wan"}},
        "6": {"class_type": "VAELoader", "inputs": {"vae_name": caps["wan21Vae"]}},
        "7": {"class_type": "LoadImage", "inputs": {"image": img_name}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"text": motion_prompt, "clip": ["5", 0]}},
        "9": {"class_type": "CLIPTextEncode", "inputs": {"text": neg_prompt, "clip": ["5", 0]}},
        "10": {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": ["8", 0],
                "negative": ["9", 0],
                "vae": ["6", 0],
                "width": w,
                "height": h,
                "length": length,
                "batch_size": 1,
                "start_image": ["7", 0],
            },
        },
        "11": {"class_type": "LoadLatent", "inputs": {"latent": lat_input_name}},
        "12": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["3", 0],
                "add_noise": "disable",
                "noise_seed": seed,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["10", 0],
                "negative": ["10", 1],
                "latent_image": ["11", 0],
                "start_at_step": 2,
                "end_at_step": 4,
                "return_with_leftover_noise": "disable",
            },
        },
        "13": {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["6", 0]}},
    }
    if caps.get("saveVideo"):
        wf_low["14"] = {"class_type": "CreateVideo", "inputs": {"images": ["13", 0], "fps": 16.0}}
        wf_low["15"] = {"class_type": "SaveVideo", "inputs": {"video": ["14", 0], "filename_prefix": "storystudio_wan14", "format": "mp4", "codec": "h264"}}
    else:
        wf_low["14"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "storystudio_wan14_f", "images": ["13", 0]}}
    items = run_comfy_workflow(wf_low, timeout_sec=300)
    return _save_comfy_clip_to_mp4(proj, shot, items, 16, duration_sec)


def animate_shot_wan22(proj, shot, duration_sec):
    caps = get_comfy_caps()
    if not (caps.get("online") and caps.get("wanUnet") and caps.get("umt5Clip") and caps.get("wanVae")):
        return animate_shot_kenburns(proj, shot, duration_sec)

    frame_path = os.path.join(project_dir(proj["id"]), "frames", f"{shot['id']}.png")
    if not os.path.isfile(frame_path):
        raise RuntimeError("Generate keyframe first.")

    img_name = upload_to_comfy(frame_path, f"ss_wan_{proj['id']}_{shot['id']}.png")
    w, h = 768, 448
    raw_frames = max(21, min(81, int(round(min(5.0, duration_sec) * 16))))
    length = ((raw_frames - 1) // 4) * 4 + 1
    seed = int(shot.get("seed") or 42)
    wan_steps = max(8, min(30, int(proj.get("wanSteps") or 16)))
    motion_prompt = f"{shot.get('motionPrompt') or 'gentle natural cinematic motion, expressive eyes, steady camera'}. {shot.get('visualPrompt', '')[:160]}"

    wf = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": caps["wanUnet"], "weight_dtype": "fp8_e4m3fn_fast"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": caps["umt5Clip"], "type": "wan"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": caps["wanVae"]}},
        "4": {"class_type": "LoadImage", "inputs": {"image": img_name}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": motion_prompt, "clip": ["2", 0]}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "distorted face, melting face, warped eyes, extra limbs, extra fingers, flickering, blurry, watermark, text", "clip": ["2", 0]}},
        "7": {
            "class_type": "Wan22ImageToVideoLatent",
            "inputs": {
                "vae": ["3", 0],
                "width": w,
                "height": h,
                "length": length,
                "batch_size": 1,
                "start_image": ["4", 0],
            },
        },
        "8": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "seed": seed,
                "steps": wan_steps,
                "cfg": 5.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["5", 0],
                "negative": ["6", 0],
                "latent_image": ["7", 0],
                "denoise": 1.0,
            },
        },
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
    }

    if caps.get("saveVideo"):
        wf["10"] = {"class_type": "CreateVideo", "inputs": {"images": ["9", 0], "fps": 16.0}}
        wf["11"] = {"class_type": "SaveVideo", "inputs": {"video": ["10", 0], "filename_prefix": "storystudio_wan", "format": "mp4", "codec": "h264"}}
    else:
        wf["10"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "storystudio_wan_f", "images": ["9", 0]}}

    items = run_comfy_workflow(wf, timeout_sec=360)
    return _save_comfy_clip_to_mp4(proj, shot, items, 16, duration_sec)


def animate_shot_sonic(proj, shot, duration_sec):
    caps = get_comfy_caps()
    frame_path = os.path.join(project_dir(proj["id"]), "frames", f"{shot['id']}.png")
    audio_path = os.path.join(project_dir(proj["id"]), "audio", f"{shot['id']}.wav")
    if not (caps.get("online") and caps.get("sonicReady") and os.path.isfile(frame_path) and os.path.isfile(audio_path)):
        return animate_shot_wan22(proj, shot, duration_sec)

    img_name = upload_to_comfy(frame_path, f"ss_sonic_{proj['id']}_{shot['id']}.png")
    wav_name = upload_to_comfy(audio_path, f"ss_sonic_{proj['id']}_{shot['id']}.wav")
    svd_ckpt = caps.get("svdCkpt") or "svd_xt_1_1.safetensors"
    seed = int(shot.get("seed") or 42)
    talk_dur = max(1.0, min(15.0, float(shot.get("durationSec") or duration_sec)))

    wf = {
        "1": {"class_type": "LoadImage", "inputs": {"image": img_name}},
        "2": {"class_type": "LoadAudio", "inputs": {"audio": wav_name}},
        "3": {
            "class_type": "SONICNativeLoader",
            "inputs": {"svd_checkpoint": svd_ckpt, "sonic_unet": "unet.pth", "ip_audio_scale": 1.15, "dtype": "fp16"},
        },
        "4": {
            "class_type": "SONICNativePreData",
            "inputs": {
                "clip_vision": ["3", 2],
                "vae": ["3", 1],
                "audio": ["2", 0],
                "image": ["1", 0],
                "min_resolution": 384,
                "duration": talk_dur,
            },
        },
        "5": {
            "class_type": "SONICNativeSampler",
            "inputs": {
                "model": ["3", 0],
                "sonic_data": ["4", 0],
                "seed": seed,
                "steps": 12,
                "dynamic_scale": 1.1,
                "fps": 12.5,
                "appearance_guidance": 2.0,
                "audio_guidance": 7.5,
                "strength": 1.0,
            },
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["3", 1]}},
        "7": {"class_type": "SONICNativeRife", "inputs": {"images": ["6", 0], "fps": 12.5}},
    }

    if caps.get("saveVideo"):
        wf["8"] = {"class_type": "CreateVideo", "inputs": {"images": ["7", 0], "fps": 25.0}}
        wf["9"] = {"class_type": "SaveVideo", "inputs": {"video": ["8", 0], "filename_prefix": "storystudio_sonic", "format": "mp4", "codec": "h264"}}
    else:
        wf["8"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "storystudio_sonic_f", "images": ["7", 0]}}

    items = run_comfy_workflow(wf, timeout_sec=360)
    return _save_comfy_clip_to_mp4(proj, shot, items, 25, duration_sec)


def animate_shot_ltxv(proj, shot, duration_sec):
    caps = get_comfy_caps()
    if not caps.get("online") or not caps.get("ltxCkpt") or not caps.get("t5Clip"):
        return animate_shot_kenburns(proj, shot, duration_sec)

    frame_path = os.path.join(project_dir(proj["id"]), "frames", f"{shot['id']}.png")
    if not os.path.isfile(frame_path):
        raise RuntimeError("Generate keyframe first.")

    img_name = upload_to_comfy(frame_path, f"ss_anim_{proj['id']}_{shot['id']}.png")
    w, h = 768, 448
    raw_frames = max(33, min(121, int(round(min(5.0, duration_sec) * 24))))
    length = ((raw_frames - 1) // 8) * 8 + 1
    seed = int(shot.get("seed") or 42)
    motion_prompt = f"{shot.get('motionPrompt') or 'smooth cinematic motion'}, {shot.get('visualPrompt', '')[:160]}"

    wf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": caps["ltxCkpt"]}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": caps["t5Clip"], "type": "ltxv"}},
        "3": {"class_type": "LoadImage", "inputs": {"image": img_name}},
        "13": {"class_type": "LTXVPreprocess", "inputs": {"image": ["3", 0], "img_compression": 18}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": motion_prompt, "clip": ["2", 0]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "low quality, deformed, melting, distorted face, flickering, blurry, watermark, text", "clip": ["2", 0]}},
        "6": {"class_type": "LTXVConditioning", "inputs": {"positive": ["4", 0], "negative": ["5", 0], "frame_rate": 24.0}},
        "7": {
            "class_type": "LTXVImgToVideo",
            "inputs": {
                "positive": ["6", 0],
                "negative": ["6", 1],
                "vae": ["1", 2],
                "image": ["13", 0],
                "width": w,
                "height": h,
                "length": length,
                "batch_size": 1,
                "strength": 0.90,
            },
        },
        "8": {"class_type": "LTXVScheduler", "inputs": {"steps": 18, "max_shift": 2.05, "base_shift": 0.95, "stretch": True, "terminal": 0.1, "latent": ["7", 2]}},
        "9": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "10": {"class_type": "CFGGuider", "inputs": {"model": ["1", 0], "positive": ["7", 0], "negative": ["7", 1], "cfg": 3.0}},
        "14": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "11": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {"noise": ["14", 0], "guider": ["10", 0], "sampler": ["9", 0], "sigmas": ["8", 0], "latent_image": ["7", 2]},
        },
        "12": {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["1", 2]}},
    }

    if caps.get("saveVideo"):
        wf["15"] = {"class_type": "CreateVideo", "inputs": {"images": ["12", 0], "fps": 24.0}}
        wf["16"] = {"class_type": "SaveVideo", "inputs": {"video": ["15", 0], "filename_prefix": "storystudio_ltx", "format": "mp4", "codec": "h264"}}
    else:
        wf["15"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "storystudio_ltx_f", "images": ["12", 0]}}

    items = run_comfy_workflow(wf, timeout_sec=300)
    return _save_comfy_clip_to_mp4(proj, shot, items, 24, duration_sec)


def animate_shot_dispatch(proj, shot, mode, duration_sec):
    if mode == "sonic":
        try:
            return animate_shot_sonic(proj, shot, duration_sec)
        except Exception as e:
            print(f"[storystudio] Sonic failed ({e}), falling back to Wan 2.2", flush=True)
            mode = "wan22"
    if mode == "wan14":
        try:
            return animate_shot_wan14_turbo(proj, shot, duration_sec)
        except Exception as e:
            print(f"[storystudio] Wan 14B failed ({e}), falling back to Wan 2.2 5B", flush=True)
            mode = "wan22"
    if mode == "wan22":
        try:
            return animate_shot_wan22(proj, shot, duration_sec)
        except Exception as e:
            print(f"[storystudio] Wan 2.2 failed ({e}), falling back to Ken Burns", flush=True)
            return animate_shot_kenburns(proj, shot, duration_sec)
    if mode == "ltxv":
        try:
            return animate_shot_ltxv(proj, shot, duration_sec)
        except Exception as e:
            print(f"[storystudio] LTX failed ({e}), falling back to Ken Burns")
            return animate_shot_kenburns(proj, shot, duration_sec)
    return animate_shot_kenburns(proj, shot, duration_sec)


def write_srt(proj, shot_durations, srt_path):
    def fmt(t):
        h = int(t // 3600)
        m = int((t % 3600) // 60)
        s = int(t % 60)
        ms = int(round((t - int(t)) * 1000))
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines = []
    cur = 0.0
    idx = 1
    for shot, dur in zip(proj["shots"], shot_durations):
        dlg = (shot.get("dialogue") or "").strip()
        if dlg:
            spk = (shot.get("speaker") or "").strip()
            txt = f"{spk}: {dlg}" if spk and spk.lower() != "narrator" else dlg
            end = cur + max(0.8, (shot.get("durationSec") or dur))
            lines.append(f"{idx}\n{fmt(cur + 0.05)} --> {fmt(min(cur + dur - 0.05, end))}\n{txt}\n")
            idx += 1
        cur += dur
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def render_movie_worker(pid, motion_override=None, skip_music=False):
    try:
        proj = load_project(pid)
        if not proj or not proj.get("shots"):
            set_job(pid, state="error", error="Project has no shots.")
            return

        shots = proj["shots"]
        total_steps = len(shots) * 3 + 2
        step_done = 0

        def bump(msg):
            nonlocal step_done
            step_done += 1
            pct = min(98, int(step_done * 100 / total_steps))
            set_job(pid, state="running", progress=pct, message=msg)

        set_job(pid, state="running", progress=2, message="Preparing voices...", error=None)

        # 1. Voices first (so we know exact duration per shot)
        for i, shot in enumerate(shots):
            audio_file = os.path.join(project_dir(pid), "audio", f"{shot['id']}.wav")
            if (shot.get("dialogue") or "").strip() and (not os.path.isfile(audio_file) or not shot.get("durationSec")):
                set_job(pid, message=f"Generating voice {i+1}/{len(shots)}...")
                generate_shot_tts(proj, shot)
                save_project(proj)
            bump(f"Voice {i+1}/{len(shots)} ready")

        # 2. Keyframes (skip shots with flow='continue' — they inherit the exact last frame of the previous clip!)
        need_frames = any(
            not (i > 0 and s.get("flow") == "continue")
            and not os.path.isfile(os.path.join(project_dir(pid), "frames", f"{s['id']}.png"))
            for i, s in enumerate(shots)
        )
        if need_frames:
            free_comfy_vram()
        for i, shot in enumerate(shots):
            if i > 0 and shot.get("flow") == "continue":
                bump(f"Keyframe {i+1}/{len(shots)} (chained from Shot {i})")
                continue
            frame_file = os.path.join(project_dir(pid), "frames", f"{shot['id']}.png")
            if not os.path.isfile(frame_file):
                set_job(pid, message=f"Painting keyframe {i+1}/{len(shots)} on 5090...")
                generate_shot_frame(proj, shot)
                save_project(proj)
            bump(f"Keyframe {i+1}/{len(shots)} ready")

        # Free Flux from VRAM before loading Wan 2.2 / Sonic video models
        if need_frames:
            free_comfy_vram()

        # 3. Animate + mux per-shot segment (video + last-frame chaining + speed ramp + shake + dialogue/SFX)
        seg_paths = []
        shot_durations = []
        prev_clip_file = None
        for i, shot in enumerate(shots):
            is_chained = (i > 0 and shot.get("flow") == "continue" and prev_clip_file and os.path.isfile(prev_clip_file))
            next_is_chained = (i + 1 < len(shots) and shots[i + 1].get("flow") == "continue")
            # Keep seam tight (0.05s) when chaining into the next shot so motion flows seamlessly
            default_pause = 0.05 if next_is_chained else 0.4
            pause = max(0.0, float(shot.get("pauseAfter") if shot.get("pauseAfter") is not None else default_pause))
            if next_is_chained:
                pause = min(pause, 0.08)

            has_dlg = bool((shot.get("dialogue") or "").strip())
            audio_file = os.path.join(project_dir(pid), "audio", f"{shot['id']}.wav")
            if has_dlg and os.path.isfile(audio_file):
                dur = max(1.2, float(shot.get("durationSec") or 2.0) + pause)
            else:
                dur = max(1.0, float(shot.get("durationHint") or shot.get("pauseAfter") or 1.8))
            shot_durations.append(dur)

            speed = float(shot.get("speed") or 1.0)
            shake = bool(shot.get("shake", False))
            gen_dur = max(1.3, min(5.0, dur * speed))

            # If chained, extract exact last frame of previous shot's clip as our start_image!
            frame_file = os.path.join(project_dir(pid), "frames", f"{shot['id']}.png")
            if is_chained:
                extract_last_frame(prev_clip_file, frame_file)
                shot["frameUrl"] = f"/projects/{pid}/frames/{shot['id']}.png?t={int(time.time())}"
                mode = "wan22"  # Always use Wan 2.2 I2V to continue physical motion seamlessly
            elif motion_override == "smart":
                mode = pick_smart_motion(shot, is_action=(proj.get("pacing") == "action"))
                shot["motionMode"] = mode
            else:
                mode = motion_override or shot.get("motionMode") or proj.get("defaultMotion") or "wan22"

            clip_file = os.path.join(project_dir(pid), "clips", f"{shot['id']}.mp4")
            if not os.path.isfile(clip_file) or motion_override or is_chained:
                wan_steps = int(proj.get("wanSteps") or 16)
                tag = "Chained " if is_chained else ""
                labels = {"wan22": f"{tag}Wan 2.2 ({wan_steps} steps)", "wan14": f"{tag}Wan 14B Turbo (4 steps)", "sonic": "Sonic Lipsync", "ltxv": "LTX-Video", "kenburns": "Ken Burns (Instant)"}
                set_job(pid, message=f"Animating shot {i+1}/{len(shots)} ({labels.get(mode, mode)})...")
                animate_shot_dispatch(proj, shot, mode, gen_dur)
                save_project(proj)
            prev_clip_file = clip_file

            # Build video filter chain: speed ramp + optional impact shake & micro-flash
            v_filters = []
            if abs(speed - 1.0) > 0.02:
                v_filters.append(f"setpts=PTS/{speed:.3f}")
            if shake:
                v_filters.append(
                    f"scale={FRAME_W + 68}:{FRAME_H + 40}:flags=lanczos,"
                    f"crop={FRAME_W}:{FRAME_H}:34+18*sin(t*55)*exp(-t*4):20+14*cos(t*48)*exp(-t*4),"
                    f"eq=brightness='0.32*exp(-t*14)'"
                )
            else:
                v_filters.append(f"scale={FRAME_W}:{FRAME_H}:force_original_aspect_ratio=increase,crop={FRAME_W}:{FRAME_H}")
            v_filters.append("tpad=stop_mode=clone:stop_duration=4,format=yuv420p")
            vf_str = ",".join(v_filters)

            # Mux video + dialogue and/or SFX
            seg_path = os.path.join(project_dir(pid), "clips", f"seg_{i:03d}.mp4")
            sfx_path = resolve_sfx_path(shot.get("sfx"))
            has_audio = has_dlg and os.path.isfile(audio_file)

            if has_audio and sfx_path:
                run_ffmpeg([
                    "-y", "-i", clip_file, "-i", audio_file, "-i", sfx_path,
                    "-filter_complex",
                    f"[0:v]{vf_str}[v];"
                    f"[1:a]aresample=44100,aformat=channel_layouts=stereo,apad=whole_dur={dur:.2f}[a1];"
                    f"[2:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.55,apad=whole_dur={dur:.2f}[a2];"
                    f"[a1][a2]amix=inputs=2:duration=first:normalize=0[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-r", "24", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", seg_path,
                ])
            elif has_audio:
                run_ffmpeg([
                    "-y", "-i", clip_file, "-i", audio_file,
                    "-filter_complex",
                    f"[0:v]{vf_str}[v];"
                    f"[1:a]aresample=44100,aformat=channel_layouts=stereo,apad=whole_dur={dur:.2f}[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-r", "24", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", seg_path,
                ])
            elif sfx_path:
                run_ffmpeg([
                    "-y", "-i", clip_file, "-i", sfx_path,
                    "-filter_complex",
                    f"[0:v]{vf_str}[v];"
                    f"[1:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.80,apad=whole_dur={dur:.2f}[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-r", "24", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", seg_path,
                ])
            else:
                run_ffmpeg([
                    "-y", "-i", clip_file, "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                    "-filter_complex", f"[0:v]{vf_str}[v]",
                    "-map", "[v]", "-map", "1:a:0",
                    "-r", "24", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", seg_path,
                ])
            seg_paths.append(seg_path)
            bump(f"Shot {i+1}/{len(shots)} ready")

        # 4. Concatenate all segments
        set_job(pid, message="Stitching final movie...")
        out_dir = os.path.join(project_dir(pid), "out")
        concat_txt = os.path.join(out_dir, "concat.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for sp in seg_paths:
                f.write("file '" + sp.replace("\\", "/") + "'\n")

        raw_movie = os.path.join(out_dir, "movie_raw.mp4")
        final_movie = os.path.join(out_dir, "movie.mp4")
        run_ffmpeg(["-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-c", "copy", raw_movie])

        # Mix auto-ducked background music bed if selected (skipped when producer mixes continuous music across scenes)
        total_dur = sum(shot_durations)
        music_track = "none" if skip_music else (proj.get("musicTrack") or "none")
        music_file = music_gen.ensure_music_file(MUSIC_DIR, music_track) if music_track != "none" else None
        source_for_subs = raw_movie
        if music_file and os.path.isfile(music_file):
            set_job(pid, message="Mixing auto-ducked background music...")
            vol_map = {"subtle": 0.16, "balanced": 0.28, "bold": 0.44}
            base_vol = vol_map.get(str(proj.get("musicVolume") or "balanced"), 0.28)
            fade_out_start = max(0.5, total_dur - 1.5)
            music_movie = os.path.join(out_dir, "movie_music.mp4")
            try:
                run_ffmpeg([
                    "-y",
                    "-i", raw_movie,
                    "-stream_loop", "-1", "-i", music_file,
                    "-filter_complex",
                    f"[0:a]asplit=2[vox][sc];"
                    f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{total_dur:.2f},"
                    f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_start:.2f}:d=1.5,"
                    f"volume={base_vol:.2f}[bed];"
                    f"[bed][sc]sidechaincompress=threshold=0.04:ratio=5:attack=40:release=350:makeup=1[ducked];"
                    f"[vox][ducked]amix=inputs=2:duration=first:normalize=0[aout]",
                    "-map", "0:v:0", "-map", "[aout]",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "192k",
                    "-shortest", music_movie,
                ])
                source_for_subs = music_movie
            except Exception as e:
                print(f"[storystudio] Music mix skipped: {e}", flush=True)

        if proj.get("subtitles", True):
            srt_path = os.path.join(out_dir, "subtitles.srt")
            write_srt(proj, shot_durations, srt_path)
            # Escape Windows path for FFmpeg subtitles filter
            srt_esc = srt_path.replace("\\", "/").replace(":", "\\:")
            style = "FontName=Segoe UI,FontSize=17,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,MarginV=18"
            try:
                run_ffmpeg([
                    "-y", "-i", source_for_subs,
                    "-vf", f"subtitles='{srt_esc}':force_style='{style}'",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
                    "-c:a", "copy", "-movflags", "+faststart", final_movie,
                ])
            except Exception as e:
                print(f"[storystudio] Subtitle burn-in skipped: {e}", flush=True)
                shutil.copyfile(source_for_subs, final_movie)
        else:
            run_ffmpeg(["-y", "-i", source_for_subs, "-c", "copy", "-movflags", "+faststart", final_movie])

        movie_url = f"/projects/{pid}/out/movie.mp4?t={int(time.time())}"
        proj["movieUrl"] = movie_url
        save_project(proj)
        set_job(pid, state="done", progress=100, message="Movie ready!", movieUrl=movie_url)
    except Exception as e:
        print(f"[storystudio] render error: {e}")
        set_job(pid, state="error", error=str(e), message=f"Render failed: {e}")


# ---------------------------------------------------------------- HTTP Server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _serve_file(self, full_path):
        if not os.path.isfile(full_path):
            self._send_json(404, {"error": "not found"})
            return
        ctype, _ = mimetypes.guess_type(full_path)
        ctype = ctype or "application/octet-stream"
        size = os.path.getsize(full_path)

        # Support Range requests so HTML5 <video> seeking works smoothly
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                spec = rng[6:].split(",")[0].strip()
                start_s, end_s = spec.split("-")
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else size - 1
                end = min(end, size - 1)
                length = max(0, end - start + 1)
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with open(full_path, "rb") as f:
                    f.seek(start)
                    self.wfile.write(f.read(length))
                return
            except Exception:
                pass

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(full_path, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_GET(self):
        path = urllib.parse.unquote(self.path.split("?")[0])
        if path in ("/", "/index.html"):
            self._serve_file(os.path.join(STATIC_DIR, "index.html"))
        elif path == "/api/status":
            llm_ok = False
            try:
                http_json(LLM_MODELS_URL, timeout=2)
                llm_ok = True
            except Exception:
                pass
            tts_ok = False
            try:
                http_json(f"{QMS_BASE}/api/health", timeout=2)
                tts_ok = True
            except Exception:
                pass
            comfy = get_comfy_caps(force=True)
            self._send_json(200, {
                "llm": llm_ok,
                "tts": tts_ok,
                "comfy": bool(comfy.get("online")),
                "wanReady": bool(comfy.get("wanUnet") and comfy.get("umt5Clip") and comfy.get("wanVae")),
                "wan14TurboReady": bool(comfy.get("wan14TurboReady")),
                "sonicReady": bool(comfy.get("sonicReady")),
                "ltxReady": bool(comfy.get("ltxCkpt") and comfy.get("t5Clip")),
                "reduxReady": bool(comfy.get("reduxStyle") and comfy.get("reduxCv")),
                "ffmpeg": bool(FFMPEG),
                "styles": list(STYLE_PRESETS.keys()),
            })
        elif path == "/api/voices":
            self._send_json(200, {"voices": fetch_voices()})
        elif path == "/api/sfx":
            self._send_json(200, {"sfx": fetch_sfx()})
        elif path == "/api/music":
            self._send_json(200, {"tracks": music_gen.list_music_tracks(MUSIC_DIR)})
        elif path.startswith("/music/"):
            rel = os.path.basename(path[len("/music/"):])
            full = music_gen.ensure_music_file(MUSIC_DIR, rel)
            if full and os.path.normpath(full).startswith(MUSIC_DIR):
                self._serve_file(full)
            else:
                self._send_json(404, {"error": "music not found"})
        elif path.startswith("/sfx/"):
            rel = os.path.basename(path[len("/sfx/"):])
            full = os.path.normpath(os.path.join(SFX_DIR, rel))
            if full.startswith(SFX_DIR):
                self._serve_file(full)
            else:
                self._send_json(403, {"error": "forbidden"})
        elif path == "/api/produce":
            self._send_json(200, {"episodes": producer.list_episodes(ROOT)})
        elif path.startswith("/api/produce/"):
            ep_id = safe_id(path.strip("/").split("/")[2])
            ep = producer.load_episode(ROOT, ep_id)
            if not ep:
                self._send_json(404, {"error": "episode not found"})
            else:
                self._send_json(200, {"episode": ep})
        elif path.startswith("/episodes/"):
            rel = path[len("/episodes/"):].replace("/", os.sep)
            full = os.path.normpath(os.path.join(EPISODES_DIR, rel))
            if full.startswith(EPISODES_DIR):
                self._serve_file(full)
            else:
                self._send_json(403, {"error": "forbidden"})
        elif path == "/api/projects":
            self._send_json(200, {"projects": list_projects()})
        elif path.startswith("/api/projects/"):
            parts = path.strip("/").split("/")
            pid = safe_id(parts[2]) if len(parts) >= 3 else ""
            if len(parts) == 3:
                proj = load_project(pid)
                if not proj:
                    self._send_json(404, {"error": "project not found"})
                else:
                    self._send_json(200, {"project": proj, "job": get_job(pid)})
            elif len(parts) == 4 and parts[3] == "job":
                self._send_json(200, get_job(pid))
            else:
                self._send_json(404, {"error": "not found"})
        elif path.startswith("/projects/"):
            rel = path[len("/projects/"):].replace("/", os.sep)
            full = os.path.normpath(os.path.join(PROJECTS_DIR, rel))
            if full.startswith(PROJECTS_DIR):
                self._serve_file(full)
            else:
                self._send_json(403, {"error": "forbidden"})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.unquote(self.path.split("?")[0])
        body = self._read_json()

        try:
            if path == "/api/adapt-chapter":
                chapter_text = str(body.get("chapterText") or "").strip()
                if not chapter_text:
                    self._send_json(400, {"error": "chapterText is required"})
                    return
                ep = producer.start_chapter_adaptation(
                    sys.modules[__name__],
                    chapter_text=chapter_text,
                    title=str(body.get("title") or "").strip(),
                    style=str(body.get("style") or "donghua"),
                    genre=str(body.get("genre") or "Comedy"),
                    wan_steps=int(body.get("wanSteps") or 16),
                    music_track=("adventure_fantasy" if body.get("musicTrack") is True else ("none" if body.get("musicTrack") is False else body.get("musicTrack"))),
                    subtitles=bool(body.get("subtitles", True)),
                    narration=str(body.get("narration") or "cinematic").strip().lower(),
                )
                self._send_json(200, {"episode": ep})
                return

            if path == "/api/produce":
                prompt = str(body.get("prompt") or "").strip()
                if not prompt:
                    self._send_json(400, {"error": "prompt is required"})
                    return
                ep = producer.start_episode(
                    sys.modules[__name__],
                    prompt=prompt,
                    duration_minutes=float(body.get("durationMinutes") or 3),
                    style=str(body.get("style") or "donghua"),
                    genre=str(body.get("genre") or "Action"),
                    wan_steps=int(body.get("wanSteps") or 12),
                    music_track=("adventure_fantasy" if body.get("musicTrack") is True else ("none" if body.get("musicTrack") is False else body.get("musicTrack"))),
                    subtitles=bool(body.get("subtitles", True)),
                )
                self._send_json(200, {"episode": ep})
                return

            if path.startswith("/api/produce/") and path.endswith("/resume"):
                ep_id = safe_id(path.strip("/").split("/")[2])
                ep = producer.resume_episode(sys.modules[__name__], ep_id)
                if not ep:
                    self._send_json(404, {"error": "episode not found"})
                else:
                    self._send_json(200, {"episode": ep})
                return

            if path == "/api/generate-script":
                premise = str(body.get("premise") or "").strip()
                if not premise:
                    self._send_json(400, {"error": "premise is required"})
                    return
                genre = str(body.get("genre") or "Comedy").strip()
                pacing = str(body.get("pacing") or "story").strip().lower()
                if pacing not in ("story", "action"):
                    pacing = "story"
                style = str(body.get("style") or "painterly").strip()
                shot_count = max(3, min(14, int(body.get("shotCount") or (8 if pacing == "action" else 6))))
                voices = fetch_voices()
                proj = generate_storyboard_llm(premise, genre, style, shot_count, voices, pacing=pacing)
                self._send_json(200, {"project": proj})
                return

            if path.startswith("/api/projects/"):
                parts = path.strip("/").split("/")
                pid = safe_id(parts[2]) if len(parts) >= 3 else ""
                proj = load_project(pid)
                if not proj:
                    self._send_json(404, {"error": "project not found"})
                    return

                action = parts[3] if len(parts) >= 4 else "save"
                if action == "save":
                    for k in ("title", "styleBible", "characters", "shots", "subtitles", "defaultMotion", "musicTrack", "musicVolume", "wanSteps"):
                        if k in body:
                            proj[k] = body[k]
                    save_project(proj)
                    self._send_json(200, {"project": proj})
                elif action == "tts":
                    shot_id = body.get("shotId")
                    targets = [s for s in proj["shots"] if not shot_id or s["id"] == shot_id]
                    for s in targets:
                        generate_shot_tts(proj, s)
                    save_project(proj)
                    self._send_json(200, {"project": proj})
                elif action == "character-ref":
                    name = body.get("name")
                    reroll = bool(body.get("reroll", False))
                    targets = [c["name"] for c in (proj.get("characters") or []) if not name or c["name"] == name]
                    for cname in targets:
                        generate_character_ref(proj, cname, reroll=reroll)
                        save_project(proj)
                    self._send_json(200, {"project": proj})
                elif action == "frame":
                    shot_id = body.get("shotId")
                    reroll = bool(body.get("reroll", False))
                    targets = [s for s in proj["shots"] if not shot_id or s["id"] == shot_id]
                    for s in targets:
                        if reroll:
                            s["seed"] = random.randint(1000, 999999)
                        generate_shot_frame(proj, s)
                        save_project(proj)
                    self._send_json(200, {"project": proj})
                elif action == "animate":
                    shot_id = body.get("shotId")
                    mode = body.get("mode")
                    targets = [s for s in proj["shots"] if not shot_id or s["id"] == shot_id]
                    for s in targets:
                        if (s.get("dialogue") or "").strip() and not os.path.isfile(os.path.join(project_dir(pid), "audio", f"{s['id']}.wav")):
                            generate_shot_tts(proj, s)
                        dur = max(2.0, float(s.get("durationSec") or 2.5) + float(s.get("pauseAfter") or 0.4))
                        m = mode or s.get("motionMode") or proj.get("defaultMotion") or "wan22"
                        animate_shot_dispatch(proj, s, m, dur)
                        save_project(proj)
                    self._send_json(200, {"project": proj})
                elif action == "render":
                    if get_job(pid).get("state") == "running":
                        self._send_json(409, {"error": "Render already in progress"})
                        return
                    motion_override = body.get("motionMode")
                    set_job(pid, state="running", progress=1, message="Starting render...", error=None)
                    threading.Thread(
                        target=render_movie_worker, args=(pid, motion_override), daemon=True
                    ).start()
                    self._send_json(200, {"ok": True, "job": get_job(pid)})
                else:
                    self._send_json(404, {"error": "unknown action"})
                return

            self._send_json(404, {"error": "not found"})
        except Exception as e:
            print(f"[storystudio] POST {path} failed: {e}", flush=True)
            self._send_json(500, {"error": str(e)})

    def do_DELETE(self):
        path = urllib.parse.unquote(self.path.split("?")[0])
        if path.startswith("/api/projects/"):
            pid = safe_id(path.strip("/").split("/")[2])
            pdir = project_dir(pid)
            if os.path.isdir(pdir):
                shutil.rmtree(pdir, ignore_errors=True)
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "not found"})


def main():
    ensure_action_sfx()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[storystudio] listening on http://127.0.0.1:{PORT}", flush=True)
    print(f"[storystudio] LLM={LLM_URL}  TTS={QMS_BASE}  COMFY={COMFY_URL}  FFMPEG={'OK' if FFMPEG else 'MISSING'}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
