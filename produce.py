"""
CLI trigger for StoryStudio's Autonomous Movie Producer.

Example:
  python produce.py "A 15 minute Isekai cultivation story about a modern engineer reborn in an outer sect" --minutes 15 --style donghua
"""

import argparse
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:5200"


def req_json(path, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description="Autonomously produce a multi-scene movie via StoryStudio")
    ap.add_argument("prompt", help="Movie premise / prompt")
    ap.add_argument("--minutes", type=float, default=3.0, help="Target duration in minutes (e.g. 3, 15, 60)")
    ap.add_argument("--style", default="donghua", help="Visual style preset (donghua, ink_wash, painterly, anime, etc.)")
    ap.add_argument("--genre", default="Action", help="Primary genre")
    ap.add_argument("--steps", type=int, default=12, help="Wan 2.2 steps (12=fast, 16=balanced, 20=max)")
    ap.add_argument("--wait", action="store_true", help="Poll until finished and print progress")
    args = ap.parse_args()

    res = req_json("/api/produce", {
        "prompt": args.prompt,
        "durationMinutes": args.minutes,
        "style": args.style,
        "genre": args.genre,
        "wanSteps": args.steps,
    })
    ep = res["episode"]
    print(f"Started Episode {ep['id']} ({args.minutes} min, style={args.style})")
    print(f"Track in browser: {BASE}/ (Auto-Producer tab)")
    print(f"Status API:       {BASE}/api/produce/{ep['id']}")

    if not args.wait:
        return

    last_msg = ""
    while True:
        time.sleep(5)
        st = req_json(f"/api/produce/{ep['id']}")["episode"]
        msg = f"[{st.get('progress', 0):3d}%] ({st.get('scenesDone', 0)}/{len(st.get('scenes') or [])}) {st.get('message', '')}"
        if msg != last_msg:
            print(msg, flush=True)
            last_msg = msg
        if st.get("state") in ("done", "error"):
            if st.get("moviePath"):
                print(f"\nFinished movie saved to: {st['moviePath']}")
            break


if __name__ == "__main__":
    main()
