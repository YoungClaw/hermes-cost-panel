"""cost-panel 后端口径自检：python test_plugin_api.py

只测会算错账的那条路径——累计值 → 快照差 → 当天账。用假数据源，不碰 state.db。
"""

import importlib.util
import sqlite3
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("cp_api", HERE / "dashboard" / "plugin_api.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

mod.DATA_DB = Path(tempfile.mkdtemp()) / "ledger.db"
ROWS: list[tuple] = []
mod._source_rows = lambda: ROWS  # (sid, model, provider, task, calls, in, out, cache, cost, first_seen)
SHARES: dict[str, float] = {}
mod._msg_shares = lambda t0: SHARES  # 跨日行按消息占比折算


def q(sql, *a):
    con = sqlite3.connect(mod.DATA_DB)
    try:
        return con.execute(sql, a).fetchone()
    finally:
        con.close()


def daily():
    return q("SELECT SUM(calls), SUM(tin), SUM(tout), SUM(tcache) FROM daily WHERE day=?", mod._today())


def cover():
    return q("SELECT sec, blind, est FROM cover WHERE day=?", mod._today())


T0 = int(mod._now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

# 1) 建基线这一轮：当天开的会话全额计入，跨日会话按零点后消息占比折算
ROWS += [
    ("s1", "m", "p", "", 10, 100, 50, 1000, 0.0, T0),          # 今天开的 → 全额
    ("s2", "m", "p", "", 100, 1000, 500, 9000, 0.0, T0 - 86400),  # 跨日 → 20%
]
SHARES["s2"] = 0.2
mod._tick()
assert daily() == (30, 300, 150, 2800), daily()          # 10+20, 100+200, 50+100, 1000+1800
assert cover()[2] == 1, cover()                          # 标记"含启用前估算"

# 2) 之后的增量精确落地，不把基线重算一遍
ROWS[0] = ("s1", "m", "p", "", 25, 300, 120, 2000, 0.0, T0)
mod._tick()
assert daily() == (45, 500, 220, 3800), daily()

# 3) 无变化不重复累加
mod._tick()
assert daily()[0] == 45, daily()

# 4) 会话行消失→回来，基线还在，不补历史
ROWS.clear()
mod._tick()
ROWS.append(("s1", "m", "p", "", 25, 300, 120, 2000, 0.0, T0))
mod._tick()
assert daily()[0] == 45, daily()

# 5) 计数器回退（行被重置）不得算成负数
ROWS[0] = ("s1", "m", "p", "", 5, 10, 10, 10, 0.0, T0)
mod._tick()
assert daily()[0] == 45 and daily()[1] == 500, daily()

# 6) 同模型跨 provider 合并、按 task 分桶、paid 只认真花了钱
ROWS.append(("s1", "m", "p2", "vision", 3, 30, 9, 0, 0.002, T0))
mod._tick()
u = mod._usage_today()
assert len(u) == 1 and u[0]["model"] == "m", u
assert u[0]["calls"] == 48 and u[0]["paid"] is True, u
assert [t["task"] for t in mod._tasks_today()] == ["对话", "vision"], mod._tasks_today()

# 7) 空档如实记：超过 5 分钟没观测的部分单独计数
con = sqlite3.connect(mod.DATA_DB)
con.execute("UPDATE meta SET v=? WHERE k='last_tick'", (str(int(time.time()) - 3600),))
con.commit()
con.close()
ROWS[0] = ("s1", "m", "p", "", 8, 20, 20, 10, 0.0, T0)
mod._tick()
sec, blind, _est = cover()
assert sec == mod.TICK_CAP, (sec, blind)
assert 3000 <= blind <= 3700, (sec, blind)

# 8) 日切钉在 UTC+8：拿 UTC 现算一遍北京日期来对，不看本机时区设置
import datetime as _dt

beijing_today = _dt.datetime.now(_dt.timezone.utc).astimezone(mod.CN_TZ).date().isoformat()
assert mod._today() == beijing_today, (mod._today(), beijing_today)
assert mod._now().utcoffset() == _dt.timedelta(hours=8), mod._now().utcoffset()

# 9) summary 契约：异常不外抛，缺数也要有壳
out = __import__("asyncio").run(mod.summary())
assert out["ok"] is True and out["usage"] is not None, out.keys()
assert out["cover"]["blind"] >= 3000, out["cover"]

print("OK 9/9 通过:", {"daily": daily(), "cover": cover(), "usage": u})
