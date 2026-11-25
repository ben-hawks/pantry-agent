"""What the household likes, learned from meal decisions and buying habits.

Signals:
* accepted meals (+1), meals rated after the fact (rating - 3), rejected (-1)
* products bought repeatedly (strong signal for staples and favorites)
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta

from .db import Database
from .inventory import PantryItem


def meal_scores(db: Database) -> dict[str, float]:
    scores: Counter[str] = Counter()
    for row in db.query("SELECT name, status, rating FROM meal_suggestions WHERE status IN ('accepted', 'rejected')"):
        if row["status"] == "rejected":
            scores[row["name"]] -= 1
        else:
            scores[row["name"]] += 1 + ((row["rating"] - 3) if row["rating"] else 0)
    return dict(scores)


def preference_summary(db: Database, pantry: list[PantryItem], top_n: int = 25) -> str:
    scores = meal_scores(db)
    liked = [n for n, s in sorted(scores.items(), key=lambda kv: -kv[1]) if s > 0][:15]
    disliked = [n for n, s in sorted(scores.items(), key=lambda kv: kv[1]) if s < 0][:15]
    staples = sorted((i for i in pantry if i.is_food), key=lambda i: -i.purchase_count)[:top_n]
    parts = [
        "Meals they liked: " + (", ".join(liked) or "(no feedback yet)"),
        "Meals they passed on: " + (", ".join(disliked) or "(none)"),
        "Foods they buy most (times bought): "
        + (", ".join(f"{i.name} ({i.purchase_count})" for i in staples if i.purchase_count > 1) or "(not enough history)"),
    ]
    return "\n".join(parts)


def recent_meals(db: Database, days: int = 14) -> str:
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = db.query("SELECT date, name FROM meal_suggestions WHERE status = 'accepted' AND date >= ? ORDER BY date",
                    (since,))
    return "\n".join(f"- {r['date']}: {r['name']}" for r in rows)
