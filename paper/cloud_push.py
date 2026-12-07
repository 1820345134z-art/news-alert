#!/usr/bin/env python3
"""cloud_push.py —— A/B 双模拟盘每日微信日报（GitHub Actions 云端自包含版）。

云端跑、不依赖本机：读 paper/data/ 下 CSV/JSON，收盘后拉一次腾讯行情补一根日线，更新两个账户，
拼卡片消息，用 Server酱 推到微信，再把状态写回同一目录（由 workflow 提交）；只依赖 pandas+requests。
nav 拿不到官方净值/IOPV，按「上次 nav × 今收 / 上次收盘」推算；非交易日（周末、行情时间戳不是
今天）直接退出不推送；同一天重复跑覆盖当天记录（幂等）。

    python paper/cloud_push.py                  # 正常跑（北京 15:35，收盘后）
    python paper/cloud_push.py --dry            # 只打印，不推送、不落盘
    python paper/cloud_push.py --dry --offline  # 不联网，拿 history.csv 末行当今日（自测）
"""
from __future__ import annotations

import argparse, json, os, sys, time
from datetime import date as date_cls, datetime, timedelta, timezone

import pandas as pd
import requests

import etf_config as C

for _s in (sys.stdout, sys.stderr):          # Windows 控制台 GBK 会让 █░ / emoji 报错
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                        # noqa: BLE001
        pass

SCT_URL = "https://sctapi.ftqq.com/{key}.send"
WEEK = "一二三四五六日"
ALL_CODES = list(C.NAMES)

def bj_now() -> datetime:
    """GitHub runner 走 UTC，+8 小时即北京时间（中国无夏令时）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)

def last_weekday(year: int, month: int) -> date_cls:
    """本月最后一个工作日（只按周末算，法定节假日见 README 局限）。"""
    d = date_cls(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d

def next_rebalance(day: date_cls) -> str:
    """下一次月度调仓日：本月最后一个工作日未到就是它，否则算下个月。"""
    cand = last_weekday(day.year, day.month)
    if day >= cand:
        y, m = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
        cand = last_weekday(y, m)
    return f"{cand:%Y-%m-%d}（周{WEEK[cand.weekday()]}）"

def fetch_quotes(codes: list[str], retries: int = 3) -> dict[str, dict]:
    """腾讯行情快照：GBK 解码、'~' 分割，idx1 名称 / 3 现价 / 4 昨收 / 5 今开 / 30 时间戳
    （5 开头是沪市 sh，1/3 开头是深市 sz）。
    """
    url = "https://qt.gtimg.cn/q=" + ",".join(("sh" if c[0] == "5" else "sz") + c for c in codes)
    err = None
    for i in range(retries):
        try:
            r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            r.encoding = "gbk"
            out: dict[str, dict] = {}
            for line in r.text.split(";"):
                f = line.split("=", 1)[-1].strip().strip('"').split("~")
                if len(f) < 31:
                    continue
                try:
                    out[f[2]] = {"name": f[1], "px": float(f[3]), "prev": float(f[4]),
                                 "open": float(f[5]), "time": f[30]}
                except ValueError:              # 停牌 / 空字段
                    pass
            if out:
                return out
        except Exception as e:                  # noqa: BLE001
            err = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"腾讯行情拉取失败：{err}")

def check_market(quotes: dict[str, dict], today: date_cls) -> tuple[bool, str]:
    """A 股节假日脚本里没有日历，只能看行情时间戳是不是今天（停在上个交易日=休市）。"""
    ts = sorted(q["time"] for q in quotes.values() if len(q["time"]) >= 8)
    if not ts:
        return False, "行情里没有时间戳，无法判断是否开市"
    stamp, hits = today.strftime("%Y%m%d"), sum(1 for t in ts if t[:8] == today.strftime("%Y%m%d"))
    if ts[-1][:8] != stamp or hits == 0:
        return False, (f"行情时间戳最新为 {ts[-1]}，不是今天（{today:%Y-%m-%d}）"
                       "→ 休市或尚未开盘，本轮不推送")
    return True, f"{hits}/{len(ts)} 只行情已更新到今天（最新 {ts[-1]}）"

def offline_quotes(hist: pd.DataFrame) -> tuple[str, dict[str, dict]]:
    """自测用：把 history.csv 最后一天当「今天」，最后一根日线当行情快照。"""
    day = str(hist["date"].max())
    prev = hist[hist["date"] == hist.loc[hist["date"] < day, "date"].max()].set_index("code")
    last = hist[hist["date"] == day].set_index("code")
    q = {code: {"name": C.NAMES[code], "px": float(last.at[code, "close"]),
                "prev": float(prev.at[code, "close"]) if code in prev.index else float(last.at[code, "close"]),
                "open": float(last.at[code, "open"]), "time": day.replace("-", "") + "150000"}
         for code in ALL_CODES if code in last.index}
    return day, q

def load_history() -> pd.DataFrame:
    """长表 date,code,open,close,nav；date 用 'YYYY-MM-DD' 字符串，排序即时间序。"""
    df = pd.read_csv(C.HISTORY, dtype={"code": str, "date": str})
    df["code"] = df["code"].str.zfill(6)
    return df.sort_values(["date", "code"]).reset_index(drop=True)

def wide(df: pd.DataFrame, col: str) -> pd.DataFrame:
    """长表 → 宽表：index=date、columns=code。"""
    return df.pivot_table(index="date", columns="code", values=col, aggfunc="last").sort_index()

def merge_quotes(hist: pd.DataFrame, quotes: dict[str, dict], day: str) -> pd.DataFrame:
    """把今日一行并入长表；同日先删后写（幂等）。nav 是净值代理：云端拿不到官方净值/IOPV，
    按「nav_上次 × 今收 / 上次收盘价」推（假设净值与场内价格同比例变动）；宽基/商品 ETF 误差
    很小，QDII（513100/513500/513520）场内溢价波动大、代理会偏，见 README 已知局限。
    """
    before = hist[hist["date"] < day]
    if before.empty:
        raise RuntimeError(f"history.csv 里没有 {day} 之前的数据，无法推算净值")
    last_day = str(before["date"].max())
    px_last, nav_last = wide(before, "close").loc[last_day], wide(before, "nav").ffill().loc[last_day]
    rows = []
    for code in ALL_CODES:
        q = quotes.get(code) or {}
        close = float(q.get("px") or 0.0) or float(px_last.get(code) or 0.0)   # 停牌沿用上次
        open_ = float(q.get("open") or 0.0) or close
        base_px, base_nav = float(px_last.get(code) or 0.0), float(nav_last.get(code) or 0.0)
        nav = base_nav * close / base_px if base_px > 0 and base_nav > 0 else close
        rows.append({"date": day, "code": code, "open": open_, "close": close, "nav": nav})
    keep = hist[hist["date"] != day]
    return pd.concat([keep, pd.DataFrame(rows)], ignore_index=True).sort_values(["date", "code"])

def apply_premium_gate(w: dict, prem: dict) -> tuple[dict, dict]:
    """溢价太高不硬买：>3% 只买一半、>8% 整份转国债（同 prod/multiasset_plan.py）。"""
    adj, notes = {}, {}
    for code, wt in w.items():
        p = prem.get(code)
        if code == C.DEFENSIVE or p is None or p <= C.PREMIUM_OK:
            adj[code] = adj.get(code, 0.0) + wt
        elif p <= C.PREMIUM_HALF:
            adj[code] = adj.get(code, 0.0) + wt / 2
            adj[C.DEFENSIVE] = adj.get(C.DEFENSIVE, 0.0) + wt / 2
            notes[code] = f"溢价 {p * 100:.1f}% → 只买一半"
        else:
            adj[C.DEFENSIVE] = adj.get(C.DEFENSIVE, 0.0) + wt
            notes[code] = f"溢价 {p * 100:.1f}% → 不买转国债"
    return {k: v for k, v in adj.items() if v > 1e-9}, notes

def compute_signal(nav_w: pd.DataFrame, px_w: pd.DataFrame, day: str) -> dict:
    """按截止 day 的净值算动量/MA200，出目标权重（含溢价闸门）。与 prod 的差异：那边用「滞后
    1 日」的官方净值，云端 nav 由当日收盘价推出、天然对齐当日，所以不再 shift(1)。
    """
    navs, px = nav_w.ffill().loc[:day], px_w.loc[:day]
    info, prem = {}, {}
    for code in ALL_CODES:
        s = navs[code].dropna()
        if s.empty:
            continue
        nav_now = float(s.iloc[-1])
        mom = float(s.iloc[-1] / s.iloc[-C.LOOKBACK - 1] - 1) if len(s) > C.LOOKBACK else None
        ma200 = float(s.iloc[-200:].mean()) if len(s) >= 200 else None
        info[code] = {"nav": nav_now, "mom": mom, "above": bool(ma200 and nav_now > ma200)}
        p = float(px[code].dropna().iloc[-1]) if code in px.columns else 0.0
        if p > 0 and nav_now > 0:
            prem[code] = p / nav_now - 1                    # 场内溢价率
    # 过滤：净值站上 MA200 且 250 日动量为正；取动量前 6 名各 1/6，余下补国债
    cand = sorted(((info[c]["mom"], c) for c in C.RISK
                   if info.get(c, {}).get("above") and (info[c]["mom"] or 0.0) > 0), reverse=True)
    w = {c: 1.0 / C.TOPK for _, c in cand[:C.TOPK]}
    if 1.0 - sum(w.values()) > 1e-9:
        w[C.DEFENSIVE] = 1.0 - sum(w.values())
    adj, notes = apply_premium_gate(w, prem)                      # 溢价闸门
    return {"asof": day, "weights": adj, "premium": prem, "notes": notes}

def nav_of(st: dict, px: dict) -> float:
    return round(st["cash"] + sum(p["shares"] * float(px.get(c, 0.0))
                                  for c, p in st["positions"].items()), 2)

def max_dd(navs: list[float]) -> float:
    s = pd.Series(navs, dtype="float64")
    return float((s / s.cummax() - 1).min() * 100) if len(s) > 1 else 0.0

def execute(st: dict, open_px: dict, day: str) -> None:
    """按 pending 目标权重在今日开盘价调仓（照搬 prod/paper_account.py 的撮合逻辑）。"""
    fee = lambda g: max(C.MIN_COMM, g * C.COMM_RATE)         # noqa: E731  佣金万0.5 最低0.1
    w = st["pending"]["weights"]
    nav = nav_of(st, open_px)
    for code in set(list(w) + [c for c, p in st["positions"].items() if p["shares"] > 0]):
        px = float(open_px.get(code, 0.0))
        if not px > 0:
            continue
        target = int(nav * w.get(code, 0.0) / px // C.LOT * C.LOT)
        cur = st["positions"].get(code, {"shares": 0, "cost": 0.0})
        diff = target - cur["shares"]
        if diff == 0:
            continue
        if diff > 0:                                     # 买入：钱不够就一手一手往下减
            while diff > 0:
                gross = diff * px * (1 + C.SLIP)
                if gross + fee(gross) <= st["cash"]:
                    break
                diff -= C.LOT
            if diff <= 0:
                continue
            gross = diff * px * (1 + C.SLIP)
            st["cash"] = round(st["cash"] - gross - fee(gross), 2)
            new_sh = cur["shares"] + diff
            cur["cost"] = round((cur["cost"] * cur["shares"] + px * (1 + C.SLIP) * diff) / new_sh, 4)
            cur["shares"] = new_sh
        else:                                            # 卖出
            gross = -diff * px * (1 - C.SLIP)
            st["cash"] = round(st["cash"] + gross - fee(gross), 2)
            cur["shares"] += diff
        st["positions"][code] = cur
    st["positions"] = {k: v for k, v in st["positions"].items() if v["shares"] > 0}
    st["last_rebalance"], st["pending"] = day, None

def update_account(acc: dict, day: str, open_px: dict, close_px: dict,
                   prev_close: dict, sig: dict | None) -> dict:
    """更新单个账户：先执行挂起调仓，再记今日净值，月末再挂新信号。"""
    st = json.loads(C.state_path(acc["key"]).read_text(encoding="utf-8"))
    trades = []
    if st.get("pending") and st["pending"]["signal_date"] < day:      # 1) 执行昨日信号
        before = {c: p["shares"] for c, p in st["positions"].items()}
        execute(st, open_px, day)
        after = {c: p["shares"] for c, p in st["positions"].items()}
        for code in sorted(set(before) | set(after)):
            d = after.get(code, 0) - before.get(code, 0)
            if d:
                trades.append((code, "买入" if d > 0 else "卖出", abs(d), float(open_px.get(code, 0.0))))
    nav = nav_of(st, close_px)                                        # 2) 记净值（同日覆盖）
    hist = [h for h in st["nav_history"] if h["date"] != day]
    hist.append({"date": day, "nav": nav})
    hist.sort(key=lambda h: h["date"])
    st["nav_history"] = hist
    st["last_positions"] = {c: p["shares"] for c, p in st["positions"].items()}
    rebalance = ""                                                    # 3) 月末挂信号
    if sig and st.get("last_rebalance") != day:
        st["pending"] = {"weights": sig["weights"], "signal_date": day}
        rebalance = "月末信号：明日开盘调仓 → " + " / ".join(
            f"{C.NAMES[c]} {w * 100:.0f}%" for c, w in sig["weights"].items())
    prev_nav = (hist[-2]["nav"] if len(hist) >= 2 else acc["capital"]) or acc["capital"]
    rows, invested = [], 0.0
    for code, pos in st["positions"].items():
        px = float(close_px.get(code, 0.0))
        if pos["shares"] <= 0 or px <= 0:
            continue
        pre = float(prev_close.get(code) or pos["cost"])
        mv = pos["shares"] * px
        invested += mv
        rows.append({"code": code, "name": C.NAMES.get(code, code), "shares": pos["shares"],
                     "chg": (px / pre - 1) * 100 if pre else 0.0,
                     "w": mv / nav * 100 if nav else 0.0})
    rows.sort(key=lambda x: -x["w"])
    return {"key": acc["key"], "label": acc["label"], "icon": acc["icon"], "short": acc["short"],
            "nav": nav, "day_pct": (nav / prev_nav - 1) * 100 if prev_nav else 0.0,
            "day_pnl": nav - prev_nav, "cum_pct": (nav / acc["capital"] - 1) * 100,
            "cum_pnl": nav - acc["capital"], "cash": st["cash"],
            "cash_pct": st["cash"] / nav * 100 if nav else 0.0,
            "exposure": invested / nav * 100 if nav else 0.0, "rows": rows, "trades": trades,
            "rebalance": rebalance, "mdd": max_dd([h["nav"] for h in hist]), "days": len(hist),
            "_state": st}

def _bar(pct: float) -> str:
    n = int(round(max(0.0, min(100.0, pct)) / 10))       # 10 格条：█ 实心 / ░ 空心
    return "█" * n + "░" * (10 - n)

def build_message(res: list[dict], day: str, notes: dict[str, str]) -> tuple[str, str]:
    """拼 Server酱 的 (title, desp)，卡片样式沿用 prod/daily_push.py。"""
    d = date_cls.fromisoformat(day)
    banner = "　｜　".join(f"{r['short']} {r['day_pct']:+.2f}%" for r in res)
    subject = f"模拟盘收盘 {d:%m-%d}｜" + " / ".join(f"{r['short']} {r['day_pct']:+.2f}%" for r in res)
    L = [f"## 模拟盘日报 · {d:%m-%d} 收盘", "", "━━━━━━━━━━━━━━", "📊 " + banner,
         "━━━━━━━━━━━━━━", ""]
    for r in res:
        arrow = "📈" if r["day_pct"] >= 0 else "📉"
        L.append(f"### {r['icon']} {r['label']}　第 {r['days']} 个交易日")
        L += ["",
              f"净值 **{r['nav']:,.2f}** 元　今日 {arrow} **{r['day_pct']:+.2f}%**",
              f"累计 **{r['cum_pct']:+.2f}%**（{r['cum_pnl']:+,.0f} 元）　最大回撤 {r['mdd']:.1f}%",
              f"仓位 **{r['exposure']:.0f}%**　现金 {r['cash']:,.0f} 元（{r['cash_pct']:.0f}%）"]
        if r["rows"]:
            L += ["", "**持仓占比**"] + [
                f"▪ {x['name']} {_bar(x['w'])} **{x['w']:.1f}%**　今日 {x['chg']:+.2f}%"
                for x in r["rows"]]
        if r["trades"]:
            L += ["", "**今日调仓**"] + [
                f"▪ {s} {C.NAMES.get(c, c)}　{q:,} 份 @ {p:.3f}" for c, s, q, p in r["trades"]]
        if r["rebalance"]:
            L += ["", f"> {r['rebalance']}"]
        L.append("")
    if notes:                                            # 溢价闸门提示
        L += ["> ⚠️ 溢价闸门：" + "；".join(f"{C.NAMES.get(c, c)} {n}" for c, n in notes.items())]
    L += ["---", f"**下次调仓**：{next_rebalance(d)} 收盘后（月度调仓，其余时间不动）", "",
          "*ETF 规则：12 资产 250 日动量 + MA200 过滤，取前 6 名各 16.7%；100 份整手，"
          "佣金万 0.5 / 最低 0.1 元，滑点 0.1%*"]
    return subject, "\n".join(L)

def push(subject: str, body: str) -> bool:
    """Server酱 Turbo；没配 SERVERCHAN_KEY 只打印不报错（方便先跑通再配 key）。"""
    key = os.environ.get("SERVERCHAN_KEY", "").strip()
    if not key or key.startswith("你的"):
        print("[推送] 未配置 SERVERCHAN_KEY，本轮只打印不推送。")
        return False
    try:
        r = requests.post(SCT_URL.format(key=key), data={"title": subject, "desp": body}, timeout=20)
        txt = r.text[:300]
        ok = ('"code":0' in txt) or ('"errno":0' in txt) or ("success" in txt.lower())
        print(f"[推送] {'成功' if ok else '失败'}（HTTP {r.status_code}）{txt}")
        return ok
    except Exception as e:                               # noqa: BLE001
        print(f"[推送] 异常：{type(e).__name__}: {e}")
        return False

def save_all(hist: pd.DataFrame, res: list[dict], day: str) -> None:
    """写回 history.csv、两个账户 json、nav_daily.csv（同一天先删后写）。"""
    out = hist.assign(date=hist["date"].astype(str))
    out.to_csv(C.HISTORY, index=False, encoding="utf-8", float_format="%.4f")
    for r in res:
        C.state_path(r["key"]).write_text(json.dumps(r["_state"], ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    rows = [{"date": day, "account": r["key"], "nav": r["nav"], "cash": r["cash"],
             "exposure_pct": round(r["exposure"], 2), "day_pct": round(r["day_pct"], 4),
             "cum_pct": round(r["cum_pct"], 4), "day_pnl": round(r["day_pnl"], 2),
             "cum_pnl": round(r["cum_pnl"], 2)} for r in res]
    old = pd.read_csv(C.NAV_DAILY, dtype={"account": str}) if C.NAV_DAILY.exists() else pd.DataFrame()
    df = pd.concat([old, pd.DataFrame(rows)], ignore_index=True)
    df = df.drop_duplicates(subset=["date", "account"], keep="last").sort_values(["date", "account"])
    df.to_csv(C.NAV_DAILY, index=False, encoding="utf-8")
    print(f"[落盘] history.csv {len(out)} 行 / 账户 {len(res)} 个 / nav_daily.csv {len(df)} 行")

def main() -> int:
    ap = argparse.ArgumentParser(description="A/B 双模拟盘云端日报")
    ap.add_argument("--dry", action="store_true", help="只打印，不推送、不落盘")
    ap.add_argument("--offline", action="store_true", help="不联网，用 history.csv 末行当今日")
    args = ap.parse_args()
    today, hist = bj_now().date(), load_history()
    if args.offline:
        day, quotes = offline_quotes(hist)
        print(f"[模式] --offline 自测：把 {day} 当成今日，不联网、不落盘")
    else:
        if today.weekday() >= 5:                         # 周末直接退出
            print(f"[跳过] {today} 是周{WEEK[today.weekday()]}，周末非交易日，不推送。")
            return 0
        day = today.isoformat()
        try:
            quotes = fetch_quotes(ALL_CODES)
        except RuntimeError as e:
            print(f"[错误] {e}")
            return 1
        ok, why = check_market(quotes, today)
        print(f"[行情] {why}")
        if not ok:
            return 0

    # 1) 并入今日行情，得到最新价格/净值
    hist = merge_quotes(hist, quotes, day)
    px_w, open_w = wide(hist, "close"), wide(hist, "open")
    close_px = {c: float(px_w.at[day, c]) for c in ALL_CODES if c in px_w.columns}
    open_px = {c: float(open_w.at[day, c]) for c in ALL_CODES if c in open_w.columns}
    prev_close = px_w.loc[px_w.index < day].ffill().iloc[-1].to_dict()

    # 2) 月末收盘算一次信号，两个账户共用
    sig, notes, d0 = None, {}, date_cls.fromisoformat(day)
    if d0 == last_weekday(d0.year, d0.month):             # 今天是本月最后一个工作日
        sig = compute_signal(wide(hist, "nav"), px_w, day)
        notes = sig["notes"]
        print(f"[信号] {day} 月末收盘：" + " / ".join(
            f"{C.NAMES[c]} {w * 100:.0f}%" for c, w in sig["weights"].items()))
        if notes:
            print("[信号] 溢价闸门：" + "；".join(f"{C.NAMES[c]} {n}" for c, n in notes.items()))

    # 3) 逐账户更新（内存里改，写盘统一在最后）
    res = [update_account(acc, day, open_px, close_px, prev_close, sig) for acc in C.ACCOUNTS]
    subject, body = build_message(res, day, notes)
    print("\n" + body + "\n")
    for r in res:
        print(f"[核对] {r['label']} 净值 {r['nav']:,.2f} 元（今日 {r['day_pct']:+.2f}%，"
              f"累计 {r['cum_pct']:+.2f}%）")
    if args.dry or args.offline:                         # 自测模式一律不落盘，避免污染真实状态
        flags = " ".join(f for f, on in (("--dry", args.dry), ("--offline", args.offline)) if on)
        print(f"[落盘] 已跳过写文件（{flags}）。")
        return 0
    save_all(hist, res, day)
    push(subject, body)
    return 0

if __name__ == "__main__":
    sys.exit(main())