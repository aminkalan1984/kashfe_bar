"""Adaptive crawl scheduling (spec §4-1, §4-2).

Every fetched URL is logged with "changed or not" (fetch_log). The change rate is estimated with
the Cho & Garcia-Molina estimator, smoothed with an EWMA, and turned into a visit interval so that
the chance of missing a change between two visits stays below `p` (default 5%). Sources are then
ordered by `importance * P(change since the last visit)`.

  python -m freightmvp schedule [--now ISO] [--init]
  python -m freightmvp crawl-due [--limit N] [--now ISO]
"""
from __future__ import annotations

import datetime as dt
import math

from .store import Store, utcnow

TIER_IMPORTANCE = {"A": 1.0, "B": 0.8, "C": 0.6, "D": 0.4, "E": 0.5, "EXT": 0.5}
TIER_LAMBDA = {"A": 0.10, "B": 0.05, "C": 0.20, "D": 2.0, "E": 0.02, "EXT": 0.05}   # changes per hour


def _dt(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def lambda_hat(n: int, x: int, mean_interval_h: float) -> float | None:
    """Cho & Garcia-Molina estimator; None when there is too little history."""
    if n <= 0 or mean_interval_h <= 0:
        return None
    frac = max(1e-9, (n - x + 0.5) / (n + 0.5))
    return -math.log(frac) / mean_interval_h


def interval_s(lam: float, p: float = 0.05, dt_min_s: float = 60.0, dt_max_s: float = 86_400.0) -> float:
    """Visit gap that keeps P(at least one missed change) <= p."""
    if lam <= 0:
        return dt_max_s
    return min(dt_max_s, max(dt_min_s, -math.log(1 - p) / lam * 3600.0))


def priority_now(importance: float, lam: float, since_last_s: float) -> float:
    return importance * (1.0 - math.exp(-lam * since_last_s / 3600.0))


def _ewma(old: float | None, new: float, alpha: float) -> float:
    return new if old is None else (1 - alpha) * old + alpha * new


def _key(url: str) -> str:
    """A trailing slash must not split one source into two rows."""
    return url.rstrip("/") or url


def rebuild(store: Store, cfg: dict, registry: dict | None = None, now: dt.datetime | None = None) -> list[dict]:
    """Recompute lambda, interval, priority and due time for every known URL."""
    now = now or dt.datetime.now(dt.timezone.utc)
    sc = cfg.get("schedule", {})
    p, dt_min, dt_max = float(sc.get("p", 0.05)), float(sc.get("dt_min_s", 60)), float(sc.get("dt_max_s", 86_400))
    alpha = float(sc.get("ewma_alpha", 0.5))
    meta = {s["id"]: s for s in (registry or {}).get("sources", [])}
    stats = {_key(u): v for u, v in store.visit_stats().items()}
    by_url: dict[str, dict] = {}
    for s in registry.get("sources", []) if registry else []:
        for u in s.get("urls") or []:
            by_url[_key(u)] = {"url": u, "source_id": s["id"], "tier": s.get("tier", "C"), "node": s.get("node", "any")}
    for u, st in stats.items():
        row = by_url.setdefault(u, {"url": u, "source_id": st["source_id"] or "", "tier": "C", "node": "any"})
        row["source_id"] = row.get("source_id") or st["source_id"]
    node = (registry or {}).get("node", "outside")
    access = {_key(r["url"]): r for r in _latest_access(store, node)}
    out = []
    for u, row in by_url.items():
        st = stats.get(u) or {}
        n, x = int(st.get("n") or 0), int(st.get("x") or 0)
        first, last = _dt(st.get("first")), _dt(st.get("last"))
        tier = row["tier"]
        mean_h = ((last - first).total_seconds() / 3600.0 / max(1, n - 1)) if first and last and n > 1 else 0.0
        raw = lambda_hat(n, x, mean_h) if mean_h > 0 else None
        old = store.db.execute("SELECT lambda_hat FROM crawl_schedule WHERE url=?", (u,)).fetchone()
        prior = TIER_LAMBDA.get(tier, 0.1)
        lam = _ewma(old["lambda_hat"] if old else None, raw, alpha) if raw is not None else prior
        iv = interval_s(lam, p, dt_min, dt_max)
        since = (now - last).total_seconds() if last else iv
        pr = priority_now(TIER_IMPORTANCE.get(tier, 0.5), lam, since)
        due = (last + dt.timedelta(seconds=iv)) if last else now
        verdict = (access.get(u) or {}).get("verdict")
        blocked = verdict if verdict in ("geo_blocked", "captcha", "unreachable", "blocked", "login_required") else None
        store.db.execute(
            "INSERT INTO crawl_schedule(url, source_id, node, lambda_hat, interval_s, priority, n_visits, n_changes,"
            " last_visit, due_at, blocked, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(url) DO UPDATE SET source_id=excluded.source_id, node=excluded.node,"
            " lambda_hat=excluded.lambda_hat, interval_s=excluded.interval_s, priority=excluded.priority,"
            " n_visits=excluded.n_visits, n_changes=excluded.n_changes, last_visit=excluded.last_visit,"
            " due_at=excluded.due_at, blocked=excluded.blocked, updated_at=excluded.updated_at",
            (u, row.get("source_id"), node, round(lam, 6), round(iv, 1), round(pr, 4), n, x,
             last.isoformat() if last else None, due.isoformat(), blocked, utcnow()))
        out.append({"url": u, "source_id": row.get("source_id"), "tier": tier, "lambda_hat": lam,
                    "interval_s": iv, "priority": pr, "n_visits": n, "n_changes": x,
                    "last_visit": last.isoformat() if last else None, "due_at": due.isoformat(), "blocked": blocked})
    stale = {r["url"] for r in store.db.execute("SELECT url FROM crawl_schedule")} - set(by_url)
    for u in stale:
        store.db.execute("DELETE FROM crawl_schedule WHERE url=?", (u,))
    store.db.commit()
    store.audit("scheduler", "rebuild", {"urls": len(out), "node": node})
    return out


def _latest_access(store: Store, node: str) -> list[dict]:
    return [dict(r) for r in store.db.execute(
        "SELECT a.* FROM source_access a JOIN (SELECT url, MAX(id) AS mid FROM source_access WHERE node=?"
        " GROUP BY url) b ON a.id = b.mid", (node,))]


def due(store: Store, now: dt.datetime | None = None, limit: int | None = None) -> list[dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = [dict(r) for r in store.db.execute(
        "SELECT * FROM crawl_schedule WHERE due_at <= ? AND blocked IS NULL ORDER BY priority DESC", (now.isoformat(),))]
    return rows[:limit] if limit else rows


def plan(store: Store, now: dt.datetime | None = None) -> list[dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    return [dict(r) for r in store.db.execute(
        "SELECT * FROM crawl_schedule ORDER BY blocked IS NOT NULL, due_at LIMIT 500")]
