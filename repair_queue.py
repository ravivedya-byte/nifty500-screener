"""
repair_queue.py  (run once, before the first v3.0 run)

v2.9 recorded Anthropic API errors as verdict FAIL / score 0 and marked those
stocks "assessed", so they were never queued again. This removes those fake
verdicts so the next screening run re-queues the stocks if they still qualify.
Genuine verdicts are untouched. A backup is written first.
"""
import json, shutil
from datetime import date

PATH = "ai_queue.json"

def is_poisoned(a: dict) -> bool:
    text = f"{a.get('snapshot', '')} {a.get('reasoning', '')}".lower()
    return (a.get("verdict") == "FAIL" and not a.get("score")) or \
           "assessment unavailable" in text or "error code" in text

def repair(queue: dict) -> list:
    bad = [s for s, a in queue.get("assessed", {}).items() if is_poisoned(a)]
    for s in bad:
        queue["assessed"].pop(s)
    return bad

if __name__ == "__main__":
    shutil.copy(PATH, f"ai_queue.backup-{date.today()}.json")
    q = json.load(open(PATH))
    bad = repair(q)
    json.dump(q, open(PATH, "w"), indent=2)
    print(f"Removed {len(bad)} error-based verdicts: {', '.join(bad) or 'none'}")
    print(f"{len(q['assessed'])} genuine assessments kept, {len(q['pending'])} pending.")
