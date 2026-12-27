import httpx
import json
import time

print("[MONITOR] Connected to Smart Gateway log stream. Watching for search requests...", flush=True)

with httpx.Client(base_url="http://127.0.0.1:4533", timeout=None) as client:
    with client.stream("GET", "/api/cadence/logs/stream") as response:
        for line in response.iter_lines():
            if line.startswith("data: "):
                try:
                    payload = json.loads(line[6:])
                    msg = payload.get("message", "")
                    logger = payload.get("logger", "")
                    ts = payload.get("ts", "")
                    # Log if it relates to search or requests
                    print(f"[{logger}] {msg}", flush=True)
                except Exception as e:
                    pass
