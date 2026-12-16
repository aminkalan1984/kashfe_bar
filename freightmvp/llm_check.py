"""Health check for the optional LLM backend (spec §18).

Answers three questions in one command:
  1. Is the API key accepted?
  2. What does the account allow (free budget, rate limits) and which models are offered?
  3. Does one real chat call succeed, or does the provider refuse it (region, quota, bad key)?

  python -m freightmvp llm-check [--model gemini-3-8-flash] [--text "متن آزمایشی"]

The key is read from the environment variable named by `llm.api_key_env` (LLM_API_KEY by default).
It is never written to a file or printed.
"""
from __future__ import annotations

import json
import os

import requests

PROBE_TEXT = "Reply with the single word OK."


def _key(cfg: dict) -> str | None:
    return os.environ.get(cfg.get("api_key_env") or "LLM_API_KEY") or None


def _hdr(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "x-api-key": key}


def fetch_models(base: str, key: str | None, timeout: float = 20) -> tuple[int, list[dict]]:
    r = requests.get(base.rstrip("/") + "/models", headers=_hdr(key) if key else {}, timeout=timeout)
    try:
        return r.status_code, (r.json().get("data") or [])
    except ValueError:
        return r.status_code, []


def fetch_usage(base: str, key: str, timeout: float = 20) -> dict | None:
    try:
        r = requests.get(base.rstrip("/") + "/usage", headers=_hdr(key), timeout=timeout)
        return (r.json() or {}).get("data") if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def probe(base: str, key: str, model: str, timeout: float = 45, text: str = PROBE_TEXT,
          wire_api: str = "chat") -> tuple[int, str]:
    """One real model call (chat-completions or responses API). Returns (status, body text)."""
    from .llm import read_sse_text
    msgs = [{"role": "user", "content": text}]
    is_resp = (wire_api or "chat").lower() == "responses"
    if is_resp:
        url, body = base.rstrip("/") + "/responses", {"model": model, "input": msgs, "max_output_tokens": 16, "stream": True}
    else:
        url, body = base.rstrip("/") + "/chat/completions", {"model": model, "messages": msgs, "max_tokens": 16, "temperature": 0}
    try:
        r = requests.post(url, headers={**_hdr(key), "Content-Type": "application/json"},
                          json=body, timeout=timeout, stream=is_resp)
    except requests.RequestException as e:
        return 0, f"{type(e).__name__}: {e}"
    if r.status_code == 200 and is_resp:
        try:
            txt = read_sse_text(r)
        except Exception as e:  # noqa: BLE001 - report any stream error as a failed probe
            return 502, str(e)[:1000]
        return 200, (txt if txt is not None else "")
    return r.status_code, r.text[:1000]


def status_of(probe_status: int, probe_text: str) -> tuple[str, str]:
    """(state, human reason). state is one of: ready, region_blocked, bad_key, quota, offline, error."""
    t = (probe_text or "").lower()
    if probe_status == 200:
        return "ready", "the key works and the model answered"
    if "region_not_supported" in t or "not available to accounts created in your country" in t:
        return "region_blocked", "the provider blocks accounts registered in Iran"
    if probe_status == 401 or "invalid_api_key" in t or "no api key" in t:
        return "bad_key", "the key is missing, wrong or revoked"
    if probe_status in (402, 403) and ("quota" in t or "credit" in t or "limit" in t):
        return "quota", "the free daily budget is used up"
    if probe_status == 429:
        return "quota", "rate limit reached; try again later"
    if probe_status == 0:
        return "offline", "no network answer from the provider"
    return "error", f"HTTP {probe_status}"


def check(cfg: dict, model: str | None = None, text: str = PROBE_TEXT) -> dict:
    base = cfg.get("base_url") or ""
    model = model or cfg.get("model") or ""
    key = _key(cfg)
    out: dict = {"base_url": base, "model": model, "has_key": bool(key), "state": "offline", "reason": ""}
    if not base:
        out.update(state="error", reason="llm.base_url is not set in config.yaml")
        return out
    if not key:
        out.update(state="bad_key", reason=f"set the environment variable {cfg.get('api_key_env') or 'LLM_API_KEY'}")
        return out
    ms, models = fetch_models(base, key)
    out["models_status"] = ms
    out["models"] = [{"id": m.get("id"), "owner": m.get("owned_by"), "lifecycle": m.get("lifecycle"),
                      "ctx": m.get("context_length")} for m in models]
    out["usage"] = fetch_usage(base, key)
    if ms in (401, 403) and not models:
        # the catalogue is public on some providers; a closed list means the key was refused
        out["note"] = "the model list needed the key and was refused"
    ps, pt = probe(base, key, model, text=text, wire_api=cfg.get("wire_api") or "chat")
    out["probe_status"] = ps
    out["probe_body"] = pt
    out["state"], out["reason"] = status_of(ps, pt)
    out["model_listed"] = any(m["id"] == model for m in out["models"]) if out["models"] else None
    return out


def candidates(cfg: dict) -> list[str]:
    """Models to test, in preference order."""
    out = [str(m) for m in (cfg.get("candidates") or []) if m]
    if not out and cfg.get("model"):
        out = [str(cfg["model"])]
    return out


def check_all(cfg: dict, models: list[str] | None = None, text: str = PROBE_TEXT) -> dict:
    """Test every candidate model. Pick the first one that is ready, in preference order."""
    models = models or candidates(cfg)
    results = [check(cfg, m, text) for m in models]
    pick = next((r for r in results if r["state"] == "ready"), None)
    return {"results": results, "pick": pick, "has_key": bool(_key(cfg))}


def report(res: dict) -> str:
    L = [f"endpoint: {res['base_url']}", f"model: {res['model']}",
         f"key: {'found in environment' if res['has_key'] else 'MISSING'}",
         f"result: {res['state']} — {res['reason']}"]
    u = res.get("usage") or {}
    if u:
        lim = u.get("limits") or {}
        today = u.get("today") or {}
        L.append(f"account: enabled={u.get('enabled')} can_call={u.get('can_call')} "
                 f"budget=${lim.get('usd_per_day')}/day rpm={((lim.get('requests_per_minute') or {}).get('key'))} "
                 f"concurrency={lim.get('concurrency')} spent_today=${today.get('spent_usd')}")
    if res.get("models"):
        L.append(f"models offered: {len(res['models'])} (listed by the endpoint, not all usable from here)")
        if res.get("model_listed") is False:
            L.append(f"warning: {res['model']} is not in the list; fix llm.model")
    elif res.get("models_status"):
        L.append(f"models list: HTTP {res['models_status']} (not available)")
    L.append(f"probe: HTTP {res.get('probe_status')}")
    body = (res.get("probe_body") or "").strip()
    if body and res["state"] != "ready":
        try:
            err = json.loads(body).get("error") or {}
            msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
            if msg:
                L.append("message: " + msg)
        except ValueError:
            L.append("body: " + body[:300])
    return "\n".join(L)
