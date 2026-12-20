"""cost-panel 后端：今日新增用量（快照差分）+ 累计 + 近 7 天 + DeepSeek 余额。

挂载点：/api/plugins/cost-panel/（桌面面板用 ctx.rest('/summary') 取数）。

数据来源：
  1. state.db 的 session_model_usage —— 按 (会话, 模型, provider, task) 的**累计**行（只读）
  2. 本插件自有 data/usage_snapshots.db —— 每次轮询把累计增量落到当天，日切因此精确
  3. DeepSeek 官方 /user/balance —— 余额

为什么非要 2：session_model_usage 只存每会话累计 + first_seen/last_seen，跨零点的会话
整行累计无法切天（实测 11-25 12:03 开的会话把 382 次全算进 26 号）；messages.token_count
全部为 NULL，也切不了。所以"今天烧了多少"只能靠自记快照，历史上的天追不回来。

契约：处理器**绝不把异常抛给客户端**，失败也要返回可渲染的 JSON。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter

router = APIRouter()

HTTP_TIMEOUT = 5.0
# 「今天」一律按北京时间零点切，不跟主机时区设置走（主机换时区/夏令时也不漂）
CN_TZ = timezone(timedelta(hours=8))
DATA_DB = Path(__file__).resolve().parent.parent / "data" / "usage_snapshots.db"
TICK_CAP = 300  # ponytail: 单次快照最多认 5 分钟覆盖；面板长期没开就按"未观测"算

DDL = """
CREATE TABLE IF NOT EXISTS snap(
    k TEXT PRIMARY KEY, calls INTEGER, tin INTEGER, tout INTEGER, tcache INTEGER, cost REAL);
CREATE TABLE IF NOT EXISTS daily(
    day TEXT, model TEXT, provider TEXT, task TEXT,
    calls INTEGER DEFAULT 0, tin INTEGER DEFAULT 0, tout INTEGER DEFAULT 0,
    tcache INTEGER DEFAULT 0, cost REAL DEFAULT 0,
    PRIMARY KEY(day, model, provider, task));
CREATE TABLE IF NOT EXISTS cover(day TEXT PRIMARY KEY, sec INTEGER DEFAULT 0, blind INTEGER DEFAULT 0,
    est INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def _hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env)
    cand = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "hermes"
    return cand if (cand / "state.db").exists() else Path.home() / ".hermes"


def _get_json(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _now() -> datetime:
    return datetime.now(CN_TZ)


def _today() -> str:
    return _now().date().isoformat()


def _ledger() -> sqlite3.Connection:
    DATA_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DATA_DB, timeout=5)
    con.executescript(DDL)
    return con


def _source_rows() -> list[tuple]:
    db = _hermes_home() / "state.db"
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        return con.execute(
            """
            SELECT session_id, COALESCE(model,'?'), COALESCE(billing_provider,'?'), COALESCE(task,''),
                   SUM(api_call_count), SUM(input_tokens), SUM(output_tokens),
                   SUM(cache_read_tokens), SUM(COALESCE(estimated_cost_usd,0)), MIN(first_seen)
              FROM session_model_usage
             GROUP BY 1,2,3,4
            """
        ).fetchall()
    finally:
        con.close()


def _msg_shares(t0: float) -> dict[str, float]:
    """每个会话里「零点之后的消息」占比，用来把跨日行的累计按比例估给今天。"""
    db = _hermes_home() / "state.db"
    if not db.exists():
        return {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        return {
            sid: a / n
            for sid, n, a in con.execute(
                "SELECT session_id, COUNT(*), SUM(CASE WHEN timestamp >= ? THEN 1 ELSE 0 END)"
                " FROM messages GROUP BY session_id",
                (t0,),
            )
            if n
        }
    finally:
        con.close()


def _tick() -> None:
    """把累计增量落到当天；空档秒数记进 cover.blind。"""
    rows = _source_rows()
    now = int(time.time())
    day = _today()
    lg = _ledger()
    try:
        prev = {r[0]: r[1:] for r in lg.execute("SELECT k,calls,tin,tout,tcache,cost FROM snap")}
        lk = lg.execute("SELECT v FROM meta WHERE k='last_tick'").fetchone()
        boot = lk is None  # 首次只建基线，不把历史累计算进今天
        gap = max(now - int(lk[0]), 0) if lk else 0
        covered = min(gap, TICK_CAP)
        # 空档（面板关着、或跨夜没开）里的增量无法切天，只能整段落给今天；如实记下有多少秒没人看
        blind = max(gap - TICK_CAP, 0)

        cur: dict[str, tuple] = {}
        adds: list[tuple] = []
        est = 0
        if boot:
            # 建基线这一轮：今天已经用掉的部分按「零点后消息占比」估一次，
            # 否则装完/重启当天要从 0 起算，今天的账就丢了。
            t0 = _now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            shares = _msg_shares(t0)
            for sid, model, prov, task, calls, tin, tout, tcache, cost, fs in rows:
                share = 1.0 if (fs or 0) >= t0 else shares.get(sid, 0.0)
                if share <= 0:
                    continue
                adds.append((day, model, prov, task,
                             round((calls or 0) * share), round((tin or 0) * share),
                             round((tout or 0) * share), round((tcache or 0) * share),
                             float(cost or 0) * share))
                est = 1
        for sid, model, prov, task, calls, tin, tout, tcache, cost, _fs in rows:
            k = f"{sid}|{model}|{prov}|{task}"
            cur[k] = (
                int(calls or 0), int(tin or 0), int(tout or 0), int(tcache or 0), float(cost or 0),
            )
            if boot:
                continue
            p = prev.get(k, (0, 0, 0, 0, 0.0))
            d = tuple(max(0.0, c - pv) for c, pv in zip(cur[k], p))
            if any(d):
                adds.append((day, model, prov, task, *d))

        with lg:
            for a in adds:
                lg.execute(
                    """INSERT INTO daily(day,model,provider,task,calls,tin,tout,tcache,cost)
                       VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(day,model,provider,task) DO UPDATE SET
                         calls=calls+excluded.calls, tin=tin+excluded.tin,
                         tout=tout+excluded.tout, tcache=tcache+excluded.tcache,
                         cost=cost+excluded.cost""",
                    a,
                )
            if covered or blind or est:
                lg.execute(
                    "INSERT INTO cover(day,sec,blind,est) VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET"
                    " sec=sec+excluded.sec, blind=blind+excluded.blind, est=MAX(est,excluded.est)",
                    (day, covered, blind, est),
                )
            # 只 UPSERT、不清理：某行短暂消失（会话被删又恢复）时旧基线还在，不会把整段历史重算一遍。
            # ponytail: 孤儿行会留到下次重装；上限=历史会话数(几百行)，够用
            lg.executemany(
                "INSERT INTO snap(k,calls,tin,tout,tcache,cost) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(k) DO UPDATE SET calls=excluded.calls, tin=excluded.tin,"
                " tout=excluded.tout, tcache=excluded.tcache, cost=excluded.cost",
                [(k, *v) for k, v in cur.items()],
            )
            lg.execute(
                "INSERT INTO meta(k,v) VALUES('last_tick',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (str(now),),
            )
    finally:
        lg.close()


def _usage_today() -> list[dict]:
    lg = _ledger()
    try:
        rows = lg.execute(
            """SELECT model, group_concat(DISTINCT provider),
                      SUM(calls), SUM(tin), SUM(tout), SUM(tcache), SUM(cost)
                 FROM daily WHERE day=? GROUP BY model ORDER BY SUM(tin)+SUM(tout) DESC""",
            (_today(),),
        ).fetchall()
    finally:
        lg.close()
    return [
        {
            "model": m,
            "provider": p,
            "calls": int(c or 0),
            "in": int(ti or 0),
            "out": int(to or 0),
            "cache": int(tc or 0),
            "cost": round(float(co or 0), 4),
            "paid": float(co or 0) > 0,  # 只有真记到钱才算收费，其余一律免费/未知价
        }
        for m, p, c, ti, to, tc, co in rows
    ]


def _tasks_today() -> list[dict]:
    lg = _ledger()
    try:
        rows = lg.execute(
            """SELECT task, SUM(calls), SUM(tin+tout) FROM daily
                WHERE day=? GROUP BY 1 ORDER BY 2 DESC""",
            (_today(),),
        ).fetchall()
    finally:
        lg.close()
    return [{"task": t or "对话", "calls": int(c or 0), "tok": int(k or 0)} for t, c, k in rows]


def _week() -> list[dict]:
    lg = _ledger()
    try:
        rows = lg.execute(
            """SELECT day, SUM(calls), SUM(tin+tout), SUM(tcache) FROM daily
                GROUP BY 1 ORDER BY 1 DESC LIMIT 7"""
        ).fetchall()
    finally:
        lg.close()
    return [
        {"date": d, "calls": int(c or 0), "tok": int(k or 0), "cache": int(tc or 0)}
        for d, c, k, tc in reversed(rows)
    ]


def _covered() -> dict:
    lg = _ledger()
    try:
        r = lg.execute("SELECT sec, blind, est FROM cover WHERE day=?", (_today(),)).fetchone()
        since = lg.execute("SELECT min(day) FROM daily").fetchone()
    finally:
        lg.close()
    sec, blind, est = (int(r[0] or 0), int(r[1] or 0), int(r[2] or 0)) if r else (0, 0, 0)
    now = _now()
    elapsed = (now - now.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()
    return {
        "sec": sec,
        "pct": round(min(100.0, sec / elapsed * 100), 0) if elapsed > 0 else 0,
        "blind": blind,  # 未观测空档秒数：这段里的增量整块算在今天，数字因此是上限
        "est": est,      # 1=含启用当天的估算（按零点后消息占比折算的历史）
        "since": (since[0] if since else None),
    }


def _total() -> dict:
    """全期累计（直接读 state.db，不受快照启用时间限制）。"""
    con = sqlite3.connect(f"file:{_hermes_home() / 'state.db'}?mode=ro", uri=True, timeout=5)
    try:
        calls, tin, tout, tcache = con.execute(
            "SELECT SUM(api_call_count), SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens)"
            " FROM session_model_usage"
        ).fetchone()
    finally:
        con.close()
    return {
        "calls": int(calls or 0),
        "in": int(tin or 0),
        "out": int(tout or 0),
        "cache": int(tcache or 0),
    }


def _balance() -> dict:
    key = None
    try:  # 插件取凭证的正规口子
        from agent.secret_scope import get_secret

        key = get_secret("DEEPSEEK_API_KEY")
    except Exception:
        key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:  # 兜底：进程 environ 没注入时直接读 .env（面板进程常拿不到 secret scope）
        for line in (_hermes_home() / ".env").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("DEEPSEEK_API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    if not key:
        return {"ok": False, "error": "no_key"}
    d = _get_json(
        "https://api.deepseek.com/user/balance",
        headers={"Authorization": f"Bearer {key}"},
    )
    info = (d.get("balance_infos") or [{}])[0]
    return {
        "ok": True,
        "currency": info.get("currency", "CNY"),
        "balance": round(float(info.get("total_balance") or 0), 2),
    }


@router.get("/summary")
async def summary() -> dict:
    out: dict = {"ok": True, "at": _now().strftime("%H:%M:%S"), "day": _today()}
    try:
        _tick()
    except Exception as exc:  # 快照失败不影响读今日已落库的数字
        out["tick_error"] = type(exc).__name__
    for key, fn in (("usage", _usage_today), ("tasks", _tasks_today), ("week", _week),
                    ("cover", _covered), ("total", _total)):
        try:
            out[key] = fn()
        except Exception as exc:  # 契约：不外抛
            out[key] = None
            out[f"{key}_error"] = type(exc).__name__
    try:
        out["balance"] = _balance()
    except Exception as exc:
        out["balance"] = {"ok": False, "error": type(exc).__name__}
    return out


if __name__ == "__main__":  # 自检：python plugin_api.py
    import asyncio

    a = asyncio.run(summary())
    b = asyncio.run(summary())
    assert a["ok"] and b["ok"], "summary 必须返回 ok"
    for k in ("usage", "tasks", "week", "cover", "total"):
        assert a.get(k) is not None, f"{k} 缺失: {a.get(k + '_error')}"
    assert a["cover"]["sec"] <= TICK_CAP * 2, "覆盖秒数不该暴涨"
    su = sum(u["calls"] for u in a["usage"])
    su2 = sum(u["calls"] for u in b["usage"])
    assert su2 >= su, "调用数只能增不能减"
    assert su2 - su <= 40, f"两次紧邻调用不该多出这么多: {su}->{su2}"
    assert b["total"]["calls"] > 0, "全期累计应大于 0"
    print("OK", json.dumps(
        {"today_calls": su, "week_days": len(b["week"]), "cover": b["cover"],
         "total_calls": b["total"]["calls"],
         "models": [(u["model"], u["calls"], u["paid"]) for u in b["usage"]]},
        ensure_ascii=False))
