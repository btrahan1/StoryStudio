"""
Zero-dependency stereo background music bed generator for StoryStudio.

Synthesizes seamless 16-second stereo WAV loops cached in StoryStudio/music/,
and also discovers any custom .mp3 / .wav / .ogg files dropped into music/.
"""

import math
import os
import random
import struct
import wave

SAMPLE_RATE = 44100
LOOP_SEC = 16  # 8 bars @ 120 BPM (or 4 slow bars)

BUILTIN_MOODS = [
    {"id": "xianxia_action", "label": "Xianxia / Martial Action"},
    {"id": "epic_action", "label": "Epic Action / Chase"},
    {"id": "adventure_fantasy", "label": "Heroic Fantasy"},
    {"id": "drama_emotional", "label": "Emotional Drama"},
    {"id": "noir_mystery", "label": "Noir / Mystery"},
    {"id": "upbeat_comedy", "label": "Upbeat Comedy"},
]


def _midi_hz(m):
    return 440.0 * (2.0 ** ((m - 69.0) / 12.0))


def _write_stereo_wav(path, left, right, sr=SAMPLE_RATE):
    n = min(len(left), len(right))
    buf = bytearray(n * 4)
    pack = struct.pack_into
    for i in range(n):
        l = max(-32767, min(32767, int(left[i] * 32767)))
        r = max(-32767, min(32767, int(right[i] * 32767)))
        pack("<hh", buf, i * 4, l, r)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf)


def pick_default_music(premise="", genre="", pacing="story"):
    hay = f"{premise} {genre}".lower()
    if any(k in hay for k in ("samurai", "kungfu", "kung fu", "xianxia", "wuxia", "cultivat", "sect", "qi", "bamboo", "katana", "shaolin", "dynasty", "sword", "dragon")):
        return "xianxia_action"
    if pacing == "action":
        return "epic_action"
    g = genre.lower()
    if "comedy" in g:
        return "upbeat_comedy"
    if "mystery" in g or "noir" in hay:
        return "noir_mystery"
    if "drama" in g or "wholesome" in g:
        return "drama_emotional"
    return "adventure_fantasy"


def _synthesize_loop(mood):
    """Render a seamless 16-second stereo loop (22050Hz upsampled or 44100Hz direct)."""
    # Render at 22050Hz then write at 22050Hz (2x faster synthesis, FFmpeg resamples to 44100Hz cleanly)
    sr = 22050
    n = LOOP_SEC * sr
    left = [0.0] * n
    right = [0.0] * n
    rng = random.Random(hash(mood) & 0xFFFFFFFF)

    def add_pluck(start_s, freq, dur_s, amp, pan=0.0, bright=1.0):
        i0 = int(start_s * sr)
        length = int(dur_s * sr)
        gl = amp * (0.5 - 0.5 * pan) * 1.4
        gr = amp * (0.5 + 0.5 * pan) * 1.4
        w = 2.0 * math.pi * freq / sr
        for k in range(length):
            idx = (i0 + k) % n
            t = k / sr
            env = math.exp(-t * (4.5 / max(0.15, dur_s))) * (1.0 - math.exp(-t * 220.0))
            val = (
                0.65 * math.sin(w * k)
                + 0.25 * bright * math.sin(w * k * 2.0) * math.exp(-t * 6.0)
                + 0.10 * bright * math.sin(w * k * 3.0) * math.exp(-t * 10.0)
            ) * env
            left[idx] += val * gl
            right[idx] += val * gr

    def add_drum(start_s, f_start, f_end, dur_s, amp, noise_amt=0.15):
        i0 = int(start_s * sr)
        length = int(dur_s * sr)
        phase = 0.0
        for k in range(length):
            idx = (i0 + k) % n
            t = k / sr
            f = f_end + (f_start - f_end) * math.exp(-t * 24.0)
            phase += 2.0 * math.pi * f / sr
            env = math.exp(-t * (5.5 / max(0.1, dur_s)))
            val = (math.sin(phase) * (1.0 - noise_amt) + rng.uniform(-1, 1) * noise_amt * math.exp(-t * 30.0)) * env * amp
            left[idx] += val
            right[idx] += val

    def add_pad_bar(bar_idx, bar_sec, midi_notes, amp, warmth=0.22):
        i0 = int(bar_idx * bar_sec * sr)
        length = int(bar_sec * sr)
        freqs = [_midi_hz(m) for m in midi_notes]
        for ni, f in enumerate(freqs):
            pan = -0.35 + 0.7 * (ni / max(1, len(freqs) - 1))
            gl = (amp / len(freqs)) * (1.0 - pan * 0.4)
            gr = (amp / len(freqs)) * (1.0 + pan * 0.4)
            w = 2.0 * math.pi * f / sr
            w2 = 2.0 * math.pi * (f * 1.003) / sr  # gentle stereo chorus detune
            for k in range(length):
                idx = (i0 + k) % n
                u = k / length
                # Smooth crossfade envelope so bars blend seamlessly
                env = math.sin(math.pi * min(1.0, u * 5.0) * 0.5) * math.sin(math.pi * min(1.0, (1.0 - u) * 5.0) * 0.5)
                s1 = math.sin(w * k) + warmth * math.sin(w * k * 2.0)
                s2 = math.sin(w2 * k) + warmth * math.sin(w2 * k * 2.0)
                left[idx] += s1 * env * gl
                right[idx] += s2 * env * gr

    if mood == "xianxia_action":
        # D minor pentatonic (D, F, G, A, C) guzheng plucks + taiko drums + misty drone
        chords = [[38, 45, 50, 57], [34, 41, 46, 53], [36, 43, 48, 55], [38, 45, 50, 57]]
        scale = [62, 65, 67, 69, 72, 74, 77, 79]  # D4..G5 pentatonic
        for b, ch in enumerate(chords):
            add_pad_bar(b, 4.0, ch, 0.28, warmth=0.25)
        # Driving taiko rhythm (every 0.5s with accents)
        for beat in range(32):
            t = beat * 0.5
            if beat % 4 == 0:
                add_drum(t, 130, 46, 0.42, 0.42, noise_amt=0.18)
            elif beat % 4 == 2:
                add_drum(t, 110, 52, 0.30, 0.28, noise_amt=0.25)
            elif beat % 2 == 1:
                add_drum(t, 170, 80, 0.16, 0.14, noise_amt=0.35)
        # Expressive pentatonic guzheng melody
        pattern = [0, 3, 4, 3, 5, 4, 2, 0, 1, 2, 3, 5, 6, 5, 3, 2]
        for step in range(32):
            if step % 4 == 3 and step % 8 != 7:
                continue
            note = scale[pattern[step % len(pattern)]]
            add_pluck(step * 0.5, _midi_hz(note), 0.75, 0.26, pan=-0.35 if step % 2 == 0 else 0.35, bright=1.2)
            if step % 8 == 0:
                add_pluck(step * 0.5, _midi_hz(note - 12), 1.1, 0.22, pan=0.0, bright=0.8)

    elif mood == "epic_action":
        # High-energy 120 BPM dark chase synth bass + punchy kick/snare + brassy chords
        chords = [[45, 52, 57, 60], [41, 48, 53, 57], [43, 50, 55, 59], [40, 47, 52, 56]]  # Am F G E
        bass_roots = [33, 29, 31, 28]
        for b, ch in enumerate(chords):
            add_pad_bar(b, 4.0, ch, 0.26, warmth=0.35)
            for s in range(16):
                t = b * 4.0 + s * 0.25
                add_pluck(t, _midi_hz(bass_roots[b] + (12 if s % 4 == 2 else 0)), 0.22, 0.28, pan=0.0, bright=1.3)
        for beat in range(32):
            t = beat * 0.5
            if beat % 2 == 0:
                add_drum(t, 145, 42, 0.28, 0.45, noise_amt=0.10)
            else:
                add_drum(t, 220, 110, 0.18, 0.28, noise_amt=0.55)

    elif mood == "drama_emotional":
        # Warm cinematic piano/Rhodes arpeggios + lush strings pad
        chords = [[48, 55, 60, 64], [45, 52, 57, 60], [41, 48, 53, 57], [43, 50, 55, 59]]  # C Am F G
        for b, ch in enumerate(chords):
            add_pad_bar(b, 4.0, ch, 0.30, warmth=0.15)
            arp = [ch[0] + 12, ch[1] + 12, ch[2] + 12, ch[3] + 12, ch[2] + 12, ch[1] + 12, ch[3] + 12, ch[2] + 12]
            for s, m in enumerate(arp):
                add_pluck(b * 4.0 + s * 0.5, _midi_hz(m), 1.3, 0.18, pan=-0.25 + 0.5 * (s / 7.0), bright=0.6)

    elif mood == "noir_mystery":
        # Moody jazz Dm9 - G13 - Cmaj9 - Am7 + brushed low bass
        chords = [[50, 57, 60, 64], [43, 53, 59, 64], [48, 55, 59, 62], [45, 52, 55, 60]]
        bass = [38, 41, 43, 40, 31, 35, 38, 36, 36, 40, 43, 41, 33, 36, 40, 39]
        for b, ch in enumerate(chords):
            add_pad_bar(b, 4.0, ch, 0.28, warmth=0.18)
        for i, m in enumerate(bass):
            add_pluck(i * 1.0, _midi_hz(m), 0.9, 0.28, pan=-0.1, bright=0.4)
            add_drum(i * 1.0 + 0.5, 190, 90, 0.12, 0.10, noise_amt=0.75)

    elif mood == "upbeat_comedy":
        # Playful bouncy pizzicato + light woodblock pulse
        chords = [[48, 55, 60, 64], [43, 50, 55, 59], [45, 52, 57, 60], [41, 48, 53, 57]]
        for b, ch in enumerate(chords):
            add_pad_bar(b, 4.0, ch, 0.20, warmth=0.15)
            for s in range(8):
                t = b * 4.0 + s * 0.5
                note = ch[s % len(ch)] + (12 if s % 2 == 1 else 0)
                add_pluck(t, _midi_hz(note), 0.28, 0.24, pan=-0.3 if s % 2 == 0 else 0.3, bright=0.9)
                if s % 2 == 1:
                    add_drum(t, 420, 260, 0.08, 0.14, noise_amt=0.25)

    else:  # adventure_fantasy
        chords = [[48, 55, 60, 67], [43, 50, 55, 62], [45, 52, 57, 64], [41, 48, 53, 60]]
        for b, ch in enumerate(chords):
            add_pad_bar(b, 4.0, ch, 0.30, warmth=0.22)
            for s in range(8):
                t = b * 4.0 + s * 0.5
                add_pluck(t, _midi_hz(ch[s % len(ch)] + 12), 0.9, 0.20, pan=-0.3 + 0.6 * (s / 7.0), bright=0.8)
            add_drum(b * 4.0, 120, 48, 0.45, 0.26, noise_amt=0.15)

    # Soft limiter so peaks never clip
    peak = max(max(abs(x) for x in left), max(abs(x) for x in right), 0.001)
    scale_g = 0.85 / peak if peak > 0.85 else 1.0
    if scale_g < 1.0:
        left = [x * scale_g for x in left]
        right = [x * scale_g for x in right]
    return left, right, sr


def list_music_tracks(music_dir):
    os.makedirs(music_dir, exist_ok=True)
    tracks = []
    seen = set()
    for m in BUILTIN_MOODS:
        tracks.append({"id": m["id"], "label": m["label"], "url": f"/music/{m['id']}.wav", "builtin": True})
        seen.add(m["id"])
    # Also expose any custom .mp3 / .wav / .ogg dropped into music/
    for fname in sorted(os.listdir(music_dir)):
        low = fname.lower()
        if not low.endswith((".mp3", ".wav", ".ogg", ".m4a")):
            continue
        stem = os.path.splitext(fname)[0]
        if stem in seen:
            continue
        tracks.append({
            "id": fname,
            "label": f"Custom: {stem.replace('_', ' ').replace('-', ' ').title()}",
            "url": f"/music/{fname}",
            "builtin": False,
        })
    return tracks


def ensure_music_file(music_dir, track_id):
    if not track_id or track_id == "none":
        return None
    os.makedirs(music_dir, exist_ok=True)
    # Check custom file directly
    direct = os.path.join(music_dir, os.path.basename(track_id))
    if os.path.isfile(direct):
        return direct
    # Check built-in mood wav
    clean = os.path.splitext(os.path.basename(track_id))[0]
    wav_path = os.path.join(music_dir, f"{clean}.wav")
    if os.path.isfile(wav_path):
        return wav_path
    if any(m["id"] == clean for m in BUILTIN_MOODS):
        left, right, sr = _synthesize_loop(clean)
        _write_stereo_wav(wav_path, left, right, sr)
        return wav_path
    return None
