"""Seal meta from the battle archive: how common each seal is on opponent cards, and how much opponents
holding it win beyond what deck strength predicts. Read-only.

Run on the VPS before a release and paste the last line into SEAL_META in arena.py:
    python3 seal_meta.py arena_battles.sqlite3"""
import json
import math
import sqlite3
import sys
import zlib
from collections import defaultdict

db = sys.argv[1]
c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
rows = []
for (blob,) in c.execute("select payload from battles where is_win is not null"):
    d = json.loads(zlib.decompress(blob))
    own = d.get("own_side")
    cards = d.get("cards") or {}
    opp = "defender" if own == "attacker" else "attacker"
    oc, mc = cards.get(opp) or [], cards.get(own) or []
    if len(oc) != 4 or len(mc) != 4:
        continue
    pw = lambda cs: sum(x["attack"] for x in cs) * sum(x["max_hp"] for x in cs)
    try:
        x = math.log(pw(oc) / pw(mc))
    except (ValueError, ZeroDivisionError, KeyError, TypeError):
        continue
    rows.append((x, 0 if d["is_win"] else 1, [x.get("seal_code") for x in oc]))

# one-feature logistic regression by Newton's method: P(opponent wins) = sigmoid(a + b*x)
a = b = 0.0
for _ in range(30):
    ga = gb = haa = hab = hbb = 0.0
    for x, y, _ in rows:
        p = 1 / (1 + math.exp(-(a + b * x)))
        ga += y - p; gb += (y - p) * x
        w = p * (1 - p); haa += w; hab += w * x; hbb += w * x * x
    det = haa * hbb - hab * hab
    a += (hbb * ga - hab * gb) / det
    b += (haa * gb - hab * ga) / det

cards_total = 0
count = defaultdict(int)
resid = defaultdict(list)
for x, y, seals in rows:
    p = 1 / (1 + math.exp(-(a + b * x)))
    cards_total += len(seals)
    for s in set(seals):
        if s:
            resid[s].append(y - p)
    for s in seals:
        if s:
            count[s] += 1

out = {}
for s, r in sorted(resid.items(), key=lambda kv: -count[kv[0]]):
    n = len(r)
    mean = sum(r) / n
    sd = math.sqrt(sum((v - mean) ** 2 for v in r) / max(1, n - 1))
    se = sd / math.sqrt(n)
    verdict = ("сильнее" if mean > 0 else "слабее") if abs(mean) > 2 * se and abs(mean) >= 0.015 else ""
    out[s] = (round(100 * count[s] / cards_total, 1), round(100 * mean, 1), verdict)
    print(f"{s:14} share {100 * count[s] / cards_total:5.1f}%  effect {100 * mean:+5.1f} pp  ±{200 * se:4.1f}  fights {n:6}  {verdict}")
print(f"fights {len(rows)}  a={a:.3f} b={b:.3f}")
print(json.dumps(out, ensure_ascii=False))
