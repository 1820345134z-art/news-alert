"""A/D 模拟盘每日净值推送（云端 GitHub Actions 版，15:35 北京时间）。

状态文件：data/paper_account.json（由本地 prod/lab_start.py 首次生成；之后本脚本只更新 nav_history）
每日流程：腾讯行情取持有标的收盘价 → 按份数计价 → 净值 = 市值 + 现金 → 推微信 → 写回 nav_history
月末最后工作日：额外追加一行提醒「今天该出下月换仓单了」（单子本身在本地跑，云端不出单）

用法（本地自测）：
  set SERVERCHAN_KEY=xxx && python paper/ad_push.py --dry
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date as date_cls, datetime, timedelta
from pathlib import Path

import requests

DATA = Path(__file__).resolve().parent / "data"
ACC_FILE = DATA / "paper_account.json"
WEEK = "一二三四五六日"


def bj_now() -> datetime:
    return datetime.utcnow() + timedelta(hours=8)


def sec_prefix(code: str) -> str:
    """沪：5 开头 ETF、11 开头转债；深：其余。"""
    return "sh" if code[0] in ("5", "6", "9") or code.startswith("11") else "sz"


def fetch_quotes(codes: list[str], retries: int = 3) -> dict[str, dict]:
    url = "https://qt.gtimg.cn/q=" + ",".join(sec_prefix(c) + c for c in codes)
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
                    out[f[2]] = {"name": f[1], "px": float(f[3]), "prev": float(f[4]), "time": f[30]}
                except ValueError:
                    pass
            if out:
                return out
        except Exception as e:  # noqa: BLE001
            err = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"腾讯行情拉取失败：{err}")


def last_weekday(y: int, m: int) -> date_cls:
    d = (date_cls(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def next_rebalance(day: date_cls) -> date_cls:
    cand = last_weekday(day.year, day.month)
    if day >= cand:
        y, m = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
        cand = last_weekday(y, m)
    return cand


def push(subject: str, body: str) -> bool:
    key = os.environ.get("SERVERCHAN_KEY", "").strip()
    if not key:
        print("[push] 缺 SERVERCHAN_KEY，跳过推送")
        return False
    r = requests.post(f"https://sctapi.ftqq.com/{key}.send", data={"title": subject[:32], "desp": body}, timeout=20)
    print("[push]", r.text[:120])
    return r.status_code == 200


def main() -> int:
    dry = "--dry" in sys.argv
    now = bj_now()
    today = now.date()
    acc = json.loads(ACC_FILE.read_text(encoding="utf-8"))
    codes = sorted({p["代码"] for k in ("A", "D") for p in acc[k]["positions"]})
    q = fetch_quotes(codes)

    # 休市判断：行情时间戳不是今天 → 不推（节假日/周末）
    stamps = [v["time"][:8] for v in q.values() if len(v["time"]) >= 8]
    if stamps and max(stamps) != today.strftime("%Y%m%d"):
        print(f"[skip] 最新行情时间 {max(stamps)} ≠ 今天 {today}，休市不推")
        return 0

    L = [f"【A/D 模拟盘日报】{today:%Y-%m-%d}（{now:%H:%M}）", ""]
    for key, label in (("A", "A 进攻"), ("D", "D 组合")):
        a = acc[key]
        mv = 0.0
        chg = 0.0
        for p in a["positions"]:
            v = q.get(p["代码"])
            if not v:
                continue
            mv += p["份数"] * v["px"]
            chg += p["份数"] * (v["px"] - v["prev"])
        nav = mv + a["cash"]
        base = a.get("inception_nav", a["capital"])
        hist = a.setdefault("nav_history", [])
        prev_nav = hist[-1]["nav"] if hist else base
        day_pct = nav / prev_nav - 1 if prev_nav else 0.0
        tot_pct = nav / base - 1
        a["nav"] = round(nav, 2)
        hist.append({"date": str(today), "nav": round(nav, 2)})
        a["nav_history"] = hist[-500:]
        L.append(f"▍{label}：净值 {nav:,.0f}（今日 {day_pct:+.2%}，累计 {tot_pct:+.2%}）")
        top = sorted(a["positions"], key=lambda x: -x["份数"] * q.get(x["代码"], {}).get("px", 0))[:5]
        L.append("  " + " / ".join(f"{x['名称']}{x['份数']}份" for x in top))
        L.append("")

    nxt = next_rebalance(today)
    L.append(f"▍下次换仓：{nxt:%Y-%m-%d}（周{WEEK[nxt.weekday()]}）收盘后出单，次日开盘执行")
    if today == last_weekday(today.year, today.month):
        L.append("⚠️ 今天是本月最后一个工作日：请在电脑上跑 out/lab/rebalance_sheet.py 出下月单")
    L.append("")
    L.append("回测口径 A 13.5%/年、D 13.1%/年（2019-2026，扣成本）；仅模拟盘，不构成投资建议")
    msg = "\n".join(L)
    print(msg)
    if dry:
        return 0
    push(f"A/D 模拟盘日报 {today:%m-%d}", msg)
    ACC_FILE.write_text(json.dumps(acc, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
