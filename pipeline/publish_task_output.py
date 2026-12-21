"""Add one run to a dashboard task card (fred-dashboard/data/task-outputs/<task-id>.json) - deterministic, UTF-8 without BOM.

  python publish_task_output.py --task-id fred-skills-picks --label "Skills Picks" --schedule "Tue-Sat 8:20 AM" \
         --summary "3 picks, 2 gate PASS" --content-file path\to\skills-picks.md

Keeps the newest 14 runs. Writes only that one JSON file; it does not touch git (the calling task commits it).
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime

OUT = r"C:\Users\Mike\fred-dashboard\data\task-outputs"

ap = argparse.ArgumentParser()
ap.add_argument("--task-id", required=True)
ap.add_argument("--label", required=True)
ap.add_argument("--schedule", required=True)
ap.add_argument("--summary", required=True)
ap.add_argument("--content-file", required=True)
ap.add_argument("--icon", default="\U0001F9EA")
a = ap.parse_args()

path = os.path.join(OUT, f"{a.task_id}.json")
doc = {"taskId": a.task_id, "label": a.label, "schedule": a.schedule, "icon": a.icon, "runs": []}
if os.path.exists(path):
    try:
        raw = open(path, encoding="utf-8").read().lstrip("\ufeff")
        old = json.loads(raw)
        doc["runs"] = old.get("runs", [])
    except Exception:
        pass
content = open(a.content_file, encoding="utf-8").read().lstrip("\ufeff")
doc["runs"].insert(0, {"runAt": datetime.now().astimezone().isoformat(), "summary": a.summary, "picks": {}, "content": content[:6000]})
doc["runs"] = doc["runs"][:14]
os.makedirs(OUT, exist_ok=True)
with open(path, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=4, ensure_ascii=False)
print(f"wrote {path} ({len(doc['runs'])} runs)")
