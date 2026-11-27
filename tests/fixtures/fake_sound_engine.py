"""A stand-in for library/sound_engine/engine.py that obeys the same stdin/stdout contract.

Standard library only, so any Python runs it. It "listens" to a file by reading
its first line, `audio:<token>`; everything after that line is "tags", which a
retag may change without changing the sound. The embedding is a fixed pseudo-
random vector derived from the token (and, for a probe, the start), so:

- a retag (same token) probes identical to what was stored;
- a replacement (different token) probes nothing like it.

Special tokens: CRASH exits mid-request without answering, HANG never answers,
FAIL answers with status failed. Every request line is appended to the file in
FAKE_ENGINE_LOG, with the process id, so tests can see what was asked and how
many engine processes there were. FAKE_ENGINE_BASIC=1 forces basic mode, as
--basic does.
"""

import base64
import json
import os
import random
import struct
import sys
import time

VALUES = 1280


def vector(token: str, start) -> str:
    rng = random.Random(f"{token}:{start}")
    values = [rng.uniform(-1.0, 1.0) for _ in range(VALUES)]
    return base64.b64encode(struct.pack(f"<{VALUES}e", *values)).decode()


def token_of(path: str) -> str:
    with open(path, "rb") as handle:
        first = handle.readline().decode("utf-8", "replace").strip()
    return first.split(":", 1)[1] if first.startswith("audio:") else "unknown"


def main() -> None:
    basic = "--basic" in sys.argv or os.environ.get("FAKE_ENGINE_BASIC") == "1"
    log = os.environ.get("FAKE_ENGINE_LOG")
    print(json.dumps({"ready": True, "mode": "basic" if basic else "full",
                      "engine_version": "1", "reason": "--basic" if basic else None}), flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        if log:
            with open(log, "a") as handle:
                handle.write(json.dumps({"pid": os.getpid(), "op": request["op"], "path": request["path"]}) + "\n")
        try:
            token = token_of(request["path"])
        except OSError as exc:
            print(json.dumps({"id": request["id"], "status": "failed", "error": str(exc)}), flush=True)
            continue
        if token == "CRASH":
            os._exit(3)
        if token == "HANG":
            time.sleep(600)
        if token == "FAIL":
            print(json.dumps({"id": request["id"], "status": "failed", "error": "undecodable"}), flush=True)
            continue
        basics = {"tempo": 77.1, "tempo_conf": 0.6, "loudness": -11.2, "dynamics": 6.4,
                  "brightness": 1850.0, "onset_rate": 2.3}
        if request["op"] == "probe":
            print(json.dumps({"id": request["id"], "status": "ok", "error": None,
                              "embedding": vector(token, request["start"])}), flush=True)
        elif basic:
            print(json.dumps({"id": request["id"], "status": "basic", "error": None,
                              "duration": 200.0, "basics": basics}), flush=True)
        else:
            print(json.dumps({
                "id": request["id"], "status": "ok", "error": None, "duration": 200.0, "basics": basics,
                "intensity": 0.31, "mood": 0.22,
                "heads": {"mood_sad": 0.7, "moodtheme": {"dark": 0.3}, "styles": [["Electronic---Trip Hop", 0.6]]},
                "windows": [{"start": 24.5, "intensity": 0.2, "mood": 0.3, "heads": {}}],
                "embedding": vector(token, "mean"), "probe_start": 24.5,
                "probe_embedding": vector(token, 24.5),
            }), flush=True)


if __name__ == "__main__":
    main()
