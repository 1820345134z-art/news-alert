"""月末换仓单（云端版）：读打包快照 + 腾讯今日价 → 算 A/D 目标仓位 → 推微信 → 更新模拟盘。

- 只在「本月最后一个工作日」执行；休市日腾讯时间戳不是今天 → 自动跳过。
- 数据：data/etf_close.csv.gz（快照，宽表 date×code），今日收盘用腾讯行情补一行。
- 转债腿：云端没有全市场转债数据，保守按国债(511010)处理，并在推送里注明；
  真实转债腿以本地 `prod/lab_monthly.py` 结果为准。
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

import pandas as pd
import requests

DIR = Path(__file__).resolve().parent
DATA = DIR / "data"
STATE = DATA / "paper_account.json"
SNAP = DATA / "etf_close.csv.gz"

RISK = ["510300", "510500", "159915", "588000", "518880", "513100",
        "159920", "513520", "513500", "510880", "159985", "512400"]
BOND = "511010"
POOL = RISK + [BOND]
MA, LOOKBACK, TOPK = 200, 250, 6
LOT = 100
COMM, SLIP = 0.00005, 0.001
MIN_TRADE = 1000.0     # 单只差额低于 1000 元不动（省手续费与操作）
MIN_WEIGHT = 0.02      # 或低于 2% 仓位不动
CAPITAL = {"A": 100_000.0, "D": 300_000.0}

NAMES = {"510300": "沪深300ETF", "510500": "中证500ETF", "159915": "创业板ETF", "588000": "科创50ETF",
         "518880": "黄金ETF", "513100": "纳指ETF", "159920": "恒生ETF", "513520": "日经ETF",
         "513500": "标普500ETF", "510880": "红利ETF", "159985": "豆粕ETF", "512400": "有色ETF",
         "511010": "国债ETF"}


def prefix(code: str) -> str:
    return "sh" if code[0] in "56" or code.startswith("11") else "sz"


def quotes(codes: list[str]) -> dict[str, dict]:
    q = ",".join(prefix(c) + c for c in codes)
    r = requests.get(f"https://qt.gtimg.cn/q={q}", timeout=15)
    r.encoding = "gbk"
    out = {}
    for line in r.text.split(";"):
        if "=" not in line:
            continue
        f = line.split("=", 1)[1].strip().strip('"').split("~")
        if len(f) < 33:
            continue
        out[f[2]] = {"name": f[1], "price": float(f[3]), "time": f[30]}
    return out


def last_weekday_of_month(d: date) -> date:
    nxt = d + timedelta(days=1)
    while nxt.month == d.month:
        if nxt.weekday() < 5:
            break
        d = nxt
        nxt = d + timedelta(days=1)
    return d


def load_px() -> pd.DataFrame:
    df = pd.read_csv(SNAP, parse_dates=["date"]).set_index("date")
    df.columns = [str(c) for c in df.columns]
    return df.sort_index().astype(float)


def signal(px: pd.DataFrame) -> tuple[dict, dict, list, list]:
    ma200 = px.rolling(MA, min_periods=MA).mean()
    d = px.index[-1]
    gated = [c for c in px.columns if c != BOND and bool(px.loc[d, c] > ma200.loc[d, c])]
    mom = px.loc[d] / px.shift(LOOKBACK).loc[d] - 1
    a_sel = [c for c in mom[gated].sort_values(ascending=False).index[:TOPK]
             if pd.notna(mom[c]) and mom[c] > 0]
    ua = 1.0 / 6
    wa = {c: ua for c in a_sel}
    wa[BOND] = wa.get(BOND, 0.0) + max(0.0, 1.0 - ua * len(a_sel))
    ub = 1.0 / 12
    wb = {c: ub for c in gated}
    wb[BOND] = wb.get(BOND, 0.0) + max(0.0, 1.0 - ub * len(gated))
    wc = {BOND: 1.0}                       # 转债腿：云端保守取国债
    wd: dict = {}
    for w, k in ((wa, 0.2), (wb, 0.3), (wc, 0.5)):
        for c, x in w.items():
            wd[c] = wd.get(c, 0.0) + k * x
    return wa, wd, gated, a_sel


def rebalance(weights: dict, capital: float, price: dict) -> tuple[dict, float, list]:
    pos, cash, orders = {}, capital, []
    for c, w in sorted(weights.items(), key=lambda kv: -kv[1]):
        tgt = capital * w
        n = int(tgt // (price[c] * LOT)) * LOT
        if n <= 0:
            continue
        pos[c] = n
        cash -= n * price[c] * (1 + COMM) + n * price[c] * SLIP
        orders.append(f"买 {NAMES.get(c, c)}({c}) {n} 份 × {price[c]:.3f}")
    return pos, round(max(cash, 0.0), 2), orders


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略「月末最后一个工作日」判断（测试用）")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    bj = datetime.now(timezone(timedelta(hours=8)))
    today = bj.date()
    if not args.force and last_weekday_of_month(today) != today:
        print(f"{today} 不是本月最后一个工作日，跳过")
        return

    px = load_px()
    q = quotes(POOL)
    day = max(x["time"][:8] for x in q.values() if len(x["time"]) >= 8)
    if day != today.strftime("%Y%m%d"):
        print(f"行情日期 {day} ≠ 今天 {today}（休市），跳过")
        return
    row = {c: q[c]["price"] for c in POOL if c in q}
    px.loc[pd.Timestamp(today)] = pd.Series(row)
    px = px.ffill()
    pd.DataFrame({"date": px.index, **{c: px[c].values for c in POOL}}) \
        .tail(1200).to_csv(SNAP, index=False, compression="gzip")

    wa, wd, gated, a_sel = signal(px)
    price = {c: q[c]["price"] for c in POOL}
    print(f"信号日 {today}：站上MA200 {len(gated)} 只（{','.join(gated) or '无'}）；A腿选 {a_sel}")

    state = json.loads(STATE.read_text(encoding="utf-8"))
    lines = [f"## 🔁 月末换仓单 {today}", f"信号日 {today} 收盘 · 次一交易日开盘照此执行", ""]
    if state.get("cb_gate_on"):
        lines += ["⚠️ 转债闸门当前为「开」：云端不计算转债腿（按国债处理），请开机跑一次本地版核对。", ""]
    for key, w in (("A", wa), ("D", wd)):
        old = {p["代码"]: p["份数"] for p in state[key].get("positions", [])}
        # 用「当前净值」而不是固定本金做基数，避免涨跌之后权重漂移
        nav = sum(n * price[c] for c, n in old.items() if c in price) + float(state[key].get("cash", 0.0))
        tgt, _, _ = rebalance(w, nav, price)
        # 最小调仓阈值：差额不到 1000 元或 2% 仓位就不动，省手续费和操作
        pos, traded = {}, 0.0
        for c in set(old) | set(tgt):
            want, have = tgt.get(c, 0), old.get(c, 0)
            diff_val = abs(want - have) * price.get(c, 0)
            keep = have if diff_val < min(MIN_TRADE, MIN_WEIGHT * nav) else want
            if keep > 0:
                pos[c] = keep
            if keep != have:
                traded += abs(keep - have) * price.get(c, 0)
        cost = traded * (COMM + SLIP)
        cash = round(nav - sum(n * price[c] for c, n in pos.items()) - cost, 2)
        val = round(sum(n * price[c] for c, n in pos.items()) + cash, 2)
        steps = []
        for c in old:
            if c not in pos:
                steps.append(f"卖 {NAMES.get(c, c)}({c}) {old[c]} 份（清仓）")
        for c, n in pos.items():
            if c not in old:
                steps.append(f"买 {NAMES.get(c, c)}({c}) {n} 份")
            elif old[c] != n:
                d = n - old[c]
                steps.append(f"{'加' if d > 0 else '减'} {NAMES.get(c, c)}({c}) {abs(d)} 份（{old[c]} → {n}）")
        lines += [f"**{key} {'进攻' if key == 'A' else '组合'}**：净值 {val:,.0f}，现金 {cash:,.0f}"]
        lines += (["> " + s for s in steps] or ["> 与目标一致（差额不足 1000 元/2%，不动）"]) + [""]
        state[key]["positions"] = [{"代码": c, "名称": NAMES.get(c, c), "组": key,
                                    "份数": n, "现价": price[c]} for c, n in pos.items()]
        state[key]["cash"] = cash
        nh = [h for h in state[key].get("nav_history", []) if h["date"] != today.isoformat()]
        nh.append({"date": today.isoformat(), "nav": round(val, 2)})
        state[key]["nav_history"] = nh[-500:]
        state[key]["nav"] = round(val, 2)

    state["last_rebalance"] = today.isoformat()
    nxt = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    state["next_rebalance"] = last_weekday_of_month(nxt).isoformat()
    state["price_asof"] = today.isoformat()

    text = "\n".join(lines)
    print(text[:900])
    if args.dry:
        return
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    key = os.environ.get("SERVERCHAN_KEY", "")
    if key:
        r = requests.post(f"https://sctapi.ftqq.com/{key}.send",
                          data={"title": f"月末换仓单 {today}", "desp": text}, timeout=20).json()
        print("push", r.get("code"), r.get("message"))


if __name__ == "__main__":
    main()
