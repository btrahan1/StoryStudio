"""
StoryStudio Autonomous Movie Producer (Multi-Scene / Feature-Length Engine).

Takes a single high-level prompt + target duration (e.g. 3 min, 15 min, 60 min) and:
  1. Writes a Master Showrunner Bible (title, styleBible, recurring cast, scene-by-scene outline).
  2. Paints shared Cast Reference Portraits on the RTX 5090 (Flux Schnell) for cross-scene consistency.
  3. Produces each scene end-to-end (LLM storyboard -> Kokoro TTS -> Flux+Redux keyframes ->
     Smart Auto-Mix Wan 2.2 / Sonic / Ken Burns -> FFmpeg FX + SFX + auto-ducked music).
  4. Checkpoints after every scene so interrupted runs can resume cleanly from the next scene.
  5. Stitches all finished scenes into a single feature MP4 in episodes/<id>/out/<title>.mp4.
"""

import json
import os
import random
import re
import shutil
import threading
import time
import urllib.request
import uuid

import music_gen

NODE_AGENT_URL = os.environ.get("STORYSTUDIO_NODE_AGENT", "http://192.168.0.17:4400").rstrip("/")

_ep_lock = threading.RLock()
_ep_threads = {}


def episodes_dir(root):
    d = os.path.join(root, "episodes")
    os.makedirs(d, exist_ok=True)
    return d


def episode_path(root, ep_id):
    clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(ep_id or ""))[:48]
    return os.path.join(episodes_dir(root), clean)


def load_episode(root, ep_id):
    p = os.path.join(episode_path(root, ep_id), "episode.json")
    if not os.path.isfile(p):
        return None
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def save_episode(root, ep):
    ep_dir = episode_path(root, ep["id"])
    for sub in ("refs", "scenes", "out"):
        os.makedirs(os.path.join(ep_dir, sub), exist_ok=True)
    ep["updatedAt"] = time.time()
    p = os.path.join(ep_dir, "episode.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ep, f, indent=2)
    os.replace(tmp, p)
    return ep


def list_episodes(root):
    out = []
    edir = episodes_dir(root)
    for name in os.listdir(edir):
        p = os.path.join(edir, name, "episode.json")
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    ep = json.load(f)
                out.append({
                    "id": ep.get("id", name),
                    "title": ep.get("title", "Untitled Movie"),
                    "prompt": ep.get("prompt", ""),
                    "durationMinutes": ep.get("durationMinutes", 3),
                    "style": ep.get("style", "donghua"),
                    "state": ep.get("state", "queued"),
                    "progress": ep.get("progress", 0),
                    "message": ep.get("message", ""),
                    "scenesDone": ep.get("scenesDone", 0),
                    "scenesTotal": len(ep.get("scenes") or []),
                    "movieUrl": ep.get("movieUrl"),
                    "updatedAt": ep.get("updatedAt", 0),
                })
            except Exception:
                pass
    out.sort(key=lambda x: x.get("updatedAt", 0), reverse=True)
    return out


def ensure_5090_movie_mode(server_mod):
    """If the 5090 Shape-Shifter Node Agent is in coder mode, switch it to movie mode (ComfyUI)."""
    try:
        st = server_mod.http_json(f"{NODE_AGENT_URL}/status", timeout=4)
        if st.get("mode") != "movie" and not st.get("comfyUp"):
            print("[producer] Switching 5090 to movie mode (ComfyUI)...", flush=True)
            server_mod.http_json(f"{NODE_AGENT_URL}/mode", payload={"mode": "movie"}, timeout=90)
            server_mod.get_comfy_caps(force=True)
    except Exception:
        pass


def generate_master_bible(server_mod, prompt, duration_minutes, style_key, genre, voices):
    """Ask Qwen4-35B to design the full movie bible + scene outline."""
    # Each scene averages ~25 seconds (7-9 shots), so 1 min ~= 2.4 scenes, 15 min ~= 36 scenes
    scene_count = max(2, min(60, int(round(duration_minutes * 2.4))))
    style_desc = server_mod.STYLE_PRESETS.get(style_key, server_mod.STYLE_PRESETS["donghua"])
    voice_ids = [v["id"] for v in voices[:16]]
    music_ids = [m["id"] for m in music_gen.BUILTIN_MOODS]

    system = (
        "You are an elite anime/donghua showrunner and film director. "
        "Design a cohesive, gripping multi-scene movie bible from the user's premise.\n"
        "Respond ONLY with valid JSON matching this schema:\n"
        "{\n"
        '  "title": "Epic memorable movie title",\n'
        '  "logline": "One-sentence hook",\n'
        '  "styleBible": "2 sentences locking the exact visual art style, color palette, and lighting across the entire film",\n'
        '  "characters": [\n'
        '    {"name": "Name", "role": "protagonist | rival | mentor | ally", "appearance": "Detailed repeatable visual description (age, hair, eyes, exact outfit colors/details)", "voice": "voice_id"}\n'
        "  ],\n"
        '  "scenes": [\n'
        "    {\n"
        '      "sceneNum": 1,\n'
        '      "title": "Short scene title",\n'
        '      "pacing": "story | action",\n'
        '      "musicTrack": "music_id",\n'
        '      "shotCount": 8,\n'
        '      "charactersInScene": ["Name1", "Name2"],\n'
        '      "summary": "2-3 vivid sentences describing the exact beats, setting, dialogue focus, and emotional/action arc of this scene"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Rules:\n"
        f"- Create EXACTLY {scene_count} scenes forming a complete 3-act story arc (setup, rising trials, midpoint twist, climax battle/revelation, resolution).\n"
        "- Alternate between 'story' scenes (worldbuilding, tension, character banter) and 'action' scenes (fast-cut kinetic fights, breakthroughs, chases) so the pacing breathes.\n"
        "- Include 3 to 5 distinct main characters.\n"
        f"- Choose character voices ONLY from: {', '.join(voice_ids)}.\n"
        f"- Choose musicTrack ONLY from: {', '.join(music_ids)}."
    )
    user = (
        f"Movie Prompt: {prompt}\n"
        f"Target Duration: {duration_minutes} minutes ({scene_count} scenes)\n"
        f"Primary Genre: {genre}\n"
        f"Base Visual Style: {style_desc}\n"
    )
    payload = {
        "model": server_mod.get_llm_model(),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
        "max_tokens": 7000,
        "temperature": 0.75,
    }
    res = server_mod.http_json(server_mod.LLM_URL, payload=payload, timeout=300)
    parsed = server_mod.extract_json_object(res["choices"][0]["message"]["content"])

    valid_voices = set(v["id"] for v in voices)
    chars = parsed.get("characters") or []
    for i, c in enumerate(chars):
        if c.get("voice") not in valid_voices:
            c["voice"] = voice_ids[i % len(voice_ids)]

    valid_music = set(music_ids)
    scenes = []
    for idx, sc in enumerate(parsed.get("scenes") or []):
        pac = "action" if str(sc.get("pacing", "")).lower() == "action" else "story"
        mt = sc.get("musicTrack")
        if mt not in valid_music:
            mt = music_gen.pick_default_music(prompt + " " + str(sc.get("summary", "")), genre, pac)
        scenes.append({
            "sceneNum": idx + 1,
            "title": str(sc.get("title") or f"Scene {idx+1}").strip(),
            "pacing": pac,
            "musicTrack": mt,
            "shotCount": max(5, min(10, int(sc.get("shotCount") or (8 if pac == "action" else 6)))),
            "charactersInScene": sc.get("charactersInScene") or [c["name"] for c in chars[:2]],
            "summary": str(sc.get("summary") or "").strip(),
            "projectId": None,
            "clipPath": None,
            "done": False,
        })
    return {
        "title": str(parsed.get("title") or "Untitled Movie").strip(),
        "logline": str(parsed.get("logline") or "").strip(),
        "styleBible": str(parsed.get("styleBible") or style_desc).strip(),
        "characters": chars,
        "scenes": scenes,
    }


def _mix_continuous_music(server_mod, raw_mp4, final_mp4, music_track, music_vol="balanced"):
    """Mix one continuous, auto-ducked music bed across the entire stitched movie (no per-scene resets!)."""
    if not music_track or music_track == "none":
        shutil.copyfile(raw_mp4, final_mp4)
        return
    music_file = music_gen.ensure_music_file(server_mod.MUSIC_DIR, music_track)
    if not music_file or not os.path.isfile(music_file):
        shutil.copyfile(raw_mp4, final_mp4)
        return

    # Measure total duration using ffmpeg stderr probe
    import subprocess
    proc = subprocess.run([server_mod.FFMPEG, "-hide_banner", "-i", raw_mp4], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    total_dur = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 180.0
    vol_map = {"subtle": 0.15, "balanced": 0.25, "bold": 0.40}
    base_vol = vol_map.get(str(music_vol or "balanced"), 0.25)
    fade_out_start = max(1.0, total_dur - 2.0)

    try:
        server_mod.run_ffmpeg([
            "-y",
            "-i", raw_mp4,
            "-stream_loop", "-1", "-i", music_file,
            "-filter_complex",
            f"[0:a]asplit=2[vox][sc];"
            f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{total_dur:.2f},"
            f"afade=t=in:st=0:d=1.2,afade=t=out:st={fade_out_start:.2f}:d=2.0,"
            f"volume={base_vol:.2f}[bed];"
            f"[bed][sc]sidechaincompress=threshold=0.04:ratio=5:attack=40:release=350:makeup=1[ducked];"
            f"[vox][ducked]amix=inputs=2:duration=first:normalize=0[aout]",
            "-map", "0:v:0", "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", "-shortest", final_mp4,
        ])
    except Exception as e:
        print(f"[producer] Continuous music mix skipped: {e}", flush=True)
        shutil.copyfile(raw_mp4, final_mp4)


def adapt_chapter_to_episode(server_mod, chapter_text, title_hint, style_key, genre, voices, narration="cinematic"):
    """Script-First Chapter Adapter: converts book prose directly into 2-3 flowing continuous scenes.
    narration='cinematic' -> ZERO narrator (Show, Don't Tell: character dialogue + visual beats + SFX).
    narration='sparse'    -> Minimal narrator only for opening hook or comedy punchline.
    narration='full'      -> Continuous narrator voiceover + character dialogue."""
    style_desc = server_mod.STYLE_PRESETS.get(style_key, server_mod.STYLE_PRESETS["donghua"])
    voice_ids = [v["id"] for v in voices[:18]]
    sfx_names = [x["name"] for x in server_mod.fetch_sfx()]

    if narration == "cinematic":
        narr_rules = (
            "3. ZERO NARRATOR — SHOW, DON'T TELL (STRICT!): Do NOT include 'Narrator' in `characters` and NEVER set `speaker` to 'Narrator'! "
            "Translate all prose, descriptions, and inner thoughts into:\n"
            "   (a) Natural character dialogue, banter, or brief muttered lines (preserving the author's exact best dialogue verbatim), AND\n"
            "   (b) Crisp 1.6-2.4s WYSIWYG visual beats (empty `speaker` and `dialogue`, with clear physical action + `sfx`) where the viewer SEES the story happen (e.g. sipping coffee and wincing, flipping a physical switch, tapping a faded postcard, sliding a ship between cargo haulers).\n"
            "   Aim for ~65-75% spoken character dialogue shots and ~25-35% punchy visual/SFX beats (never more than 2 silent visual beats in a row).\n"
            "4. Include every speaking character (including disembodied AIs/voices) in `characters` with distinct voices.\n"
        )
        char_schema = '    {"name": "CharacterName", "role": "protagonist | rival | mentor | ally | ai", "appearance": "Detailed repeatable visual description (empty if disembodied voice)", "voice": "voice_id"}\n'
    elif narration == "sparse":
        narr_rules = (
            "3. SPARSE NARRATOR: Tell 80% of the story through character dialogue and visual action, using 'Narrator' ONLY for 2-3 sharpest comedic punchlines or opening/closing hooks.\n"
            "4. Include 'Narrator' (British 'bm_george' or 'bm_lewis') plus every speaking character in `characters`.\n"
        )
        char_schema = (
            '    {"name": "Narrator", "role": "narrator", "appearance": "", "voice": "bm_george"},\n'
            '    {"name": "CharacterName", "role": "protagonist | rival | mentor | ally | ai", "appearance": "Detailed repeatable visual description", "voice": "voice_id"}\n'
        )
    else:
        narr_rules = (
            "3. CONTINUOUS FLOWING AUDIO: Almost EVERY shot (85-90%) MUST have either a Narrator voiceover line or a character's spoken line so the story flows seamlessly from beat to beat.\n"
            "4. ALWAYS include 'Narrator' in `characters` (use 'bm_george' or 'bm_lewis') plus every speaking character.\n"
        )
        char_schema = (
            '    {"name": "Narrator", "role": "narrator", "appearance": "", "voice": "bm_george"},\n'
            '    {"name": "CharacterName", "role": "protagonist | rival | mentor | ally | ai", "appearance": "Detailed repeatable visual description", "voice": "voice_id"}\n'
        )

    system = (
        "You are an acclaimed film/anime director adapting an author's book chapter into a FLOWING cinematic episode.\n"
        "CRITICAL STORYTELLING RULES:\n"
        "1. PRESERVE THE AUTHOR'S EXACT VOICE, HUMOR, AND DIALOGUE! Pull the sharpest lines directly from the chapter—do NOT flatten or rewrite great lines.\n"
        "2. GROUP INTO 2 TO 3 CONTINUOUS SCENES (one scene per physical location, 7 to 9 shots per scene, ~18-22 shots total).\n"
        + narr_rules +
        "5. Keep each spoken `dialogue` to 1-2 punchy natural sentences (6-20 words) with tight `pauseAfter` (0.1 to 0.2s) so pacing feels alive and continuous.\n"
        "6. VISUAL VARIETY & STORYTELLING (CRITICAL): NEVER repeat the same camera angle or pose twice in a row! Alternate wide shots, over-the-shoulder, prop/environment `insert` shots, exterior views, and close-ups. Use simple, single-direction physical motion in `motionPrompt` (never mix competing forward/backward camera+subject directions!).\n"
        "7. PER-SCENE ENVIRONMENT (`sceneAtmosphere`): Give each scene its OWN accurate physical setting & lighting. Keep `styleBible` strictly about the *rendering/illustration medium* (linework, brushwork, shading), NOT a single location!\n"
        "8. CONTINUOUS CAMERA FLOW (`flow`: 'cut' | 'continue'): When 2 consecutive shots happen in the SAME unbroken camera movement, set `flow: 'continue'` on shot 2 so it chains directly from shot 1's last frame. Use `flow: 'cut'` for angle changes, inserts, and exterior cuts. Never chain more than 2-3 shots in a row, and Shot 1 of every scene MUST be `flow: 'cut'`.\n\n"
        "Respond ONLY with valid JSON matching this exact schema:\n"
        "{\n"
        '  "title": "Episode title",\n'
        '  "logline": "One-sentence hook",\n'
        '  "styleBible": "1-2 sentences describing ONLY the illustration/animation medium (linework, shading, brushwork)—never hardcode a location here",\n'
        '  "characters": [\n'
        + char_schema +
        "  ],\n"
        '  "scenes": [\n'
        "    {\n"
        '      "sceneNum": 1,\n'
        '      "title": "Location / Scene title",\n'
        '      "sceneAtmosphere": "Specific physical setting, architecture, props, and lighting palette for this scene",\n'
        '      "pacing": "story | action",\n'
        '      "shots": [\n'
        "        {\n"
        '          "flow": "cut | continue",\n'
        '          "shotType": "establishing | action | insert | medium | closeup | reaction | impact",\n'
        '          "camera": "zoom-in | zoom-out | pan-left | pan-right | static",\n'
        '          "visualPrompt": "Vivid single-frame composition (25-40 words, no text/speech bubbles)",\n'
        '          "motionPrompt": "Simple single-direction physical/camera motion (8-15 words)",\n'
        '          "speaker": "CharacterName (or empty string for visual WYSIWYG beats)",\n'
        '          "dialogue": "Crisp spoken line (or empty string for visual beats)",\n'
        '          "durationHint": 1.8,\n'
        '          "pauseAfter": 0.12,\n'
        '          "speed": 1.0,\n'
        '          "shake": false,\n'
        '          "sfx": ""\n'
        "        }\n"
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}\n"
        f"Available voices: {', '.join(voice_ids)}\n"
        f"Available sfx: {', '.join(sfx_names)} (or empty string)"
    )
    user = (
        f"Title hint: {title_hint or '(infer from chapter)'}\n"
        f"Genre: {genre}\n"
        f"Base Visual Style: {style_desc}\n\n"
        f"CHAPTER TEXT TO ADAPT:\n{chapter_text[:12000]}"
    )
    payload = {
        "model": server_mod.get_llm_model(),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
        "max_tokens": 8000,
        "temperature": 0.65,
    }
    res = server_mod.http_json(server_mod.LLM_URL, payload=payload, timeout=300)
    parsed = server_mod.extract_json_object(res["choices"][0]["message"]["content"])

    valid_voices = set(v["id"] for v in voices)
    valid_sfx = set(sfx_names)
    chars = parsed.get("characters") or []
    for i, c in enumerate(chars):
        if c.get("voice") not in valid_voices:
            c["voice"] = "bm_george" if (c.get("name", "").lower() == "narrator") else voice_ids[i % len(voice_ids)]

    scenes = []
    for idx, sc in enumerate(parsed.get("scenes") or []):
        pac = "action" if str(sc.get("pacing", "")).lower() == "action" else "story"
        raw_shots = sc.get("shots") or []
        norm_shots = []
        for sidx, s in enumerate(raw_shots):
            st = s.get("shotType", "medium")
            dlg = str(s.get("dialogue") or "").strip()
            spk = str(s.get("speaker") or "").strip()
            sfx_val = str(s.get("sfx") or "").strip()
            if sfx_val not in valid_sfx:
                sfx_val = ""
            spd = float(s.get("speed") or 1.0)
            if spd not in (0.65, 1.0, 1.3):
                spd = 0.65 if spd < 0.85 else (1.3 if spd > 1.15 else 1.0)
            flow_val = "continue" if (sidx > 0 and str(s.get("flow") or "").lower() == "continue") else "cut"
            sh = {
                "id": f"shot_{sidx+1}_{uuid.uuid4().hex[:5]}",
                "flow": flow_val,
                "shotType": st,
                "camera": s.get("camera", "zoom-in"),
                "visualPrompt": str(s.get("visualPrompt") or "").strip(),
                "motionPrompt": str(s.get("motionPrompt") or "expressive natural cinematic motion").strip(),
                "speaker": spk,
                "dialogue": dlg,
                "durationHint": round(max(1.0, min(4.0, float(s.get("durationHint") or 1.4))), 2),
                "pauseAfter": round(max(0.0, min(1.0, float(s.get("pauseAfter") if s.get("pauseAfter") is not None else 0.12))), 2),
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
            # Chained shots always use Wan 2.2 to continue smoothly from previous last frame
            is_narr = spk.lower() == "narrator"
            if flow_val == "continue":
                sh["motionMode"] = "wan22"
            elif st in ("establishing", "reaction", "insert") and not sh["shake"]:
                sh["motionMode"] = "kenburns"
            elif st == "closeup" and dlg and not is_narr and pac != "action":
                sh["motionMode"] = "sonic"
            else:
                sh["motionMode"] = "wan22"
            norm_shots.append(sh)

        scenes.append({
            "sceneNum": idx + 1,
            "title": str(sc.get("title") or f"Scene {idx+1}").strip(),
            "sceneAtmosphere": str(sc.get("sceneAtmosphere") or "").strip(),
            "pacing": pac,
            "shotCount": len(norm_shots),
            "prebuiltShots": norm_shots,
            "projectId": None,
            "clipPath": None,
            "done": False,
        })

    return {
        "title": str(parsed.get("title") or title_hint or "Adapted Chapter").strip(),
        "logline": str(parsed.get("logline") or "").strip(),
        "styleBible": str(parsed.get("styleBible") or style_desc).strip(),
        "characters": chars,
        "scenes": scenes,
    }


def _run_episode_worker(server_mod, ep_id):
    root = server_mod.ROOT
    ep = load_episode(root, ep_id)
    if not ep:
        return

    def update(**kwargs):
        ep.update(kwargs)
        save_episode(root, ep)

    try:
        ep_dir = episode_path(root, ep_id)
        voices = server_mod.fetch_voices()

        # Phase 1: Master Bible OR Script-First Chapter Adaptation
        if not ep.get("scenes"):
            if ep.get("chapterText"):
                update(state="running", progress=2, message="Adapting chapter into flowing multi-scene script...", error=None)
                bible = adapt_chapter_to_episode(
                    server_mod,
                    ep["chapterText"],
                    ep.get("titleHint", ""),
                    ep["style"],
                    ep["genre"],
                    voices,
                    narration=ep.get("narration") or "cinematic",
                )
            else:
                update(state="running", progress=2, message="Writing Master Showrunner Bible & scene outline...", error=None)
                bible = generate_master_bible(
                    server_mod,
                    ep["prompt"],
                    ep["durationMinutes"],
                    ep["style"],
                    ep["genre"],
                    voices,
                )
            ep["title"] = bible["title"]
            ep["logline"] = bible["logline"]
            ep["styleBible"] = bible["styleBible"]
            ep["characters"] = bible["characters"]
            ep["scenes"] = bible["scenes"]
            update(progress=6, message=f"Script ready: '{ep['title']}' ({len(ep['scenes'])} flowing scenes)")

        ensure_5090_movie_mode(server_mod)

        # Phase 2: Shared Cast Reference Portraits (skip Narrator, paint visual characters once)
        chars = ep.get("characters") or []
        visual_chars = [c for c in chars if (c.get("name") or "").strip().lower() != "narrator" and (c.get("appearance") or "").strip()]
        refs_dir = os.path.join(ep_dir, "refs")
        os.makedirs(refs_dir, exist_ok=True)
        ref_holder = {
            "id": f"ep_{ep_id}_refs",
            "style": ep["style"],
            "styleBible": ep["styleBible"],
            "characters": chars,
            "shots": [],
        }
        server_mod.save_project(ref_holder)
        for ci, c in enumerate(visual_chars):
            slug = server_mod.char_slug(c.get("name"))
            dst_ref = os.path.join(refs_dir, f"{slug}.png")
            if not os.path.isfile(dst_ref):
                update(progress=7 + int(ci * 4 / max(1, len(visual_chars))),
                       message=f"Painting cast reference {ci+1}/{len(visual_chars)}: {c.get('name')}...")
                server_mod.generate_character_ref(ref_holder, c["name"])
                src_ref = os.path.join(server_mod.project_dir(ref_holder["id"]), "refs", f"{slug}.png")
                if os.path.isfile(src_ref):
                    shutil.copyfile(src_ref, dst_ref)
                c["refPath"] = dst_ref
                save_episode(root, ep)

        # Phase 3: Scene-by-scene autonomous production (NO per-scene music resets!)
        scenes = ep["scenes"]
        total_scenes = len(scenes)
        scene_mp4s = []
        wan_steps = int(ep.get("wanSteps") or 12)
        subtitles = bool(ep.get("subtitles", True))

        for idx, sc in enumerate(scenes):
            base_pct = 12 + int((idx / max(1, total_scenes)) * 82)
            scene_out = os.path.join(ep_dir, "scenes", f"scene_{idx+1:03d}.mp4")

            if sc.get("done") and os.path.isfile(scene_out):
                scene_mp4s.append(scene_out)
                continue

            if sc.get("prebuiltShots"):
                # Chapter-adapted flowing shots are already written!
                pid = uuid.uuid4().hex[:10]
                proj = {
                    "id": pid,
                    "title": f"{ep['title']} - Sc{idx+1}: {sc['title']}",
                    "premise": ep.get("title", ""),
                    "genre": ep["genre"],
                    "pacing": sc["pacing"],
                    "style": ep["style"],
                    "styleBible": ep["styleBible"],
                    "sceneAtmosphere": sc.get("sceneAtmosphere", ""),
                    "characters": chars,
                    "shots": sc["prebuiltShots"],
                    "subtitles": subtitles,
                    "musicTrack": "none",
                    "musicVolume": ep.get("musicVolume") or "balanced",
                    "wanSteps": wan_steps,
                    "defaultMotion": "wan22",
                    "movieUrl": None,
                    "createdAt": time.time(),
                    "updatedAt": time.time(),
                }
                server_mod.save_project(proj)
            else:
                prev_recap = f"Previous scene ({scenes[idx-1]['title']}): {scenes[idx-1]['summary']}" if idx > 0 else "Opening scene of the movie."
                scene_prompt = (
                    f"Movie: {ep['title']} — {ep.get('logline', '')}\n"
                    f"{prev_recap}\n"
                    f"Current Scene {idx+1}/{total_scenes} — {sc['title']}: {sc['summary']}\n"
                    f"Characters in this scene: {', '.join(sc.get('charactersInScene') or [])}.\n"
                    "Do NOT repeat dialogue from the previous scene. Maintain exact character appearances:\n"
                    + "\n".join(f"- {c['name']}: {c.get('appearance', '')}" for c in visual_chars)
                )
                update(
                    progress=base_pct,
                    scenesDone=idx,
                    message=f"Scene {idx+1}/{total_scenes} ({sc['title']}): writing storyboard...",
                )
                proj = server_mod.generate_storyboard_llm(
                    scene_prompt,
                    ep["genre"],
                    ep["style"],
                    sc["shotCount"],
                    voices,
                    pacing=sc["pacing"],
                )
                proj["title"] = f"{ep['title']} - Sc{idx+1}: {sc['title']}"
                proj["styleBible"] = ep["styleBible"]
                proj["characters"] = chars
                proj["wanSteps"] = wan_steps
                proj["subtitles"] = subtitles
                proj["musicTrack"] = "none"
                server_mod.save_project(proj)

            # Copy shared episode character refs into this scene's refs/ folder for Flux Redux lock!
            p_refs = os.path.join(server_mod.project_dir(proj["id"]), "refs")
            os.makedirs(p_refs, exist_ok=True)
            for fname in os.listdir(refs_dir):
                if fname.endswith(".png"):
                    shutil.copyfile(os.path.join(refs_dir, fname), os.path.join(p_refs, fname))

            sc["projectId"] = proj["id"]
            save_episode(root, ep)

            update(
                progress=base_pct + 2,
                message=f"Scene {idx+1}/{total_scenes} ({sc['title']}): rendering {len(proj['shots'])} shots...",
            )
            # Render scene cleanly with skip_music=True so music flows continuously across the whole movie!
            server_mod.render_movie_worker(proj["id"], motion_override=None if sc.get("prebuiltShots") else "smart", skip_music=True)
            job = server_mod.get_job(proj["id"])
            if job.get("state") != "done":
                raise RuntimeError(f"Scene {idx+1} failed: {job.get('error', 'unknown')}")

            src_mp4 = os.path.join(server_mod.project_dir(proj["id"]), "out", "movie.mp4")
            shutil.copyfile(src_mp4, scene_out)
            sc["clipPath"] = scene_out
            sc["done"] = True
            scene_mp4s.append(scene_out)
            update(
                progress=12 + int(((idx + 1) / max(1, total_scenes)) * 82),
                scenesDone=idx + 1,
                message=f"Completed scene {idx+1}/{total_scenes}: {sc['title']}",
            )

        # Phase 4: Stitch all scenes + mix ONE continuous auto-ducked soundtrack across the entire film!
        update(progress=95, message=f"Stitching {len(scene_mp4s)} scenes & mixing continuous soundtrack...")
        out_dir = os.path.join(ep_dir, "out")
        os.makedirs(out_dir, exist_ok=True)
        concat_txt = os.path.join(out_dir, "scenes_concat.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for sp in scene_mp4s:
                f.write("file '" + sp.replace("\\", "/") + "'\n")

        safe_slug = re.sub(r"[^a-z0-9]+", "_", ep["title"].lower()).strip("_")[:50] or ep_id
        raw_mp4 = os.path.join(out_dir, f"{safe_slug}_raw.mp4")
        final_name = f"{safe_slug}.mp4"
        final_mp4 = os.path.join(out_dir, final_name)
        server_mod.run_ffmpeg([
            "-y", "-f", "concat", "-safe", "0", "-i", concat_txt,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", raw_mp4,
        ])
        _mix_continuous_music(server_mod, raw_mp4, final_mp4, ep.get("musicTrack"), ep.get("musicVolume") or "balanced")

        movie_url = f"/episodes/{ep_id}/out/{final_name}?t={int(time.time())}"
        update(
            state="done",
            progress=100,
            scenesDone=total_scenes,
            movieUrl=movie_url,
            moviePath=final_mp4,
            message=f"Feature film ready! ({total_scenes} scenes)",
        )
        print(f"[producer] DONE: {final_mp4}", flush=True)
    except Exception as e:
        print(f"[producer] Episode {ep_id} failed: {e}", flush=True)
        update(state="error", error=str(e), message=f"Paused/Error (can resume): {e}")


def start_episode(server_mod, prompt, duration_minutes=3, style="donghua", genre="Action",
                  wan_steps=12, music_track=None, subtitles=True):
    ep_id = uuid.uuid4().hex[:10]
    ep = {
        "id": ep_id,
        "title": "Planning Movie...",
        "prompt": prompt,
        "durationMinutes": max(0.5, min(60.0, float(duration_minutes or 3))),
        "style": style if style in server_mod.STYLE_PRESETS else "donghua",
        "genre": genre or "Action",
        "wanSteps": max(8, min(20, int(wan_steps or 12))),
        "musicTrack": music_track or music_gen.pick_default_music(prompt, genre, "action"),
        "musicVolume": "balanced",
        "subtitles": bool(subtitles),
        "styleBible": "",
        "characters": [],
        "scenes": [],
        "scenesDone": 0,
        "state": "running",
        "progress": 1,
        "message": "Queued for autonomous production...",
        "movieUrl": None,
        "moviePath": None,
        "error": None,
        "createdAt": time.time(),
        "updatedAt": time.time(),
    }
    save_episode(server_mod.ROOT, ep)
    t = threading.Thread(target=_run_episode_worker, args=(server_mod, ep_id), daemon=True)
    with _ep_lock:
        _ep_threads[ep_id] = t
    t.start()
    return ep


def start_chapter_adaptation(server_mod, chapter_text, title="", style="donghua", genre="Comedy",
                             wan_steps=16, music_track=None, subtitles=True, narration="cinematic"):
    ep_id = uuid.uuid4().hex[:10]
    ep = {
        "id": ep_id,
        "title": title or "Adapting Chapter...",
        "titleHint": title,
        "prompt": (title or "Chapter Adaptation") + " (adapted from book text)",
        "chapterText": chapter_text,
        "narration": narration if narration in ("cinematic", "sparse", "full") else "cinematic",
        "durationMinutes": 4.0,
        "style": style if style in server_mod.STYLE_PRESETS else "donghua",
        "genre": genre or "Comedy",
        "wanSteps": max(8, min(20, int(wan_steps or 16))),
        "musicTrack": music_track or music_gen.pick_default_music(chapter_text[:500], genre, "action"),
        "musicVolume": "balanced",
        "subtitles": bool(subtitles),
        "styleBible": "",
        "characters": [],
        "scenes": [],
        "scenesDone": 0,
        "state": "running",
        "progress": 1,
        "message": "Queued for script-first chapter adaptation...",
        "movieUrl": None,
        "moviePath": None,
        "error": None,
        "createdAt": time.time(),
        "updatedAt": time.time(),
    }
    save_episode(server_mod.ROOT, ep)
    t = threading.Thread(target=_run_episode_worker, args=(server_mod, ep_id), daemon=True)
    with _ep_lock:
        _ep_threads[ep_id] = t
    t.start()
    return ep


def resume_episode(server_mod, ep_id):
    ep = load_episode(server_mod.ROOT, ep_id)
    if not ep:
        return None
    with _ep_lock:
        old = _ep_threads.get(ep_id)
        if old and old.is_alive():
            return ep
    ep["state"] = "running"
    ep["error"] = None
    ep["message"] = "Resuming from last completed scene..."
    save_episode(server_mod.ROOT, ep)
    t = threading.Thread(target=_run_episode_worker, args=(server_mod, ep_id), daemon=True)
    with _ep_lock:
        _ep_threads[ep_id] = t
    t.start()
    return ep
