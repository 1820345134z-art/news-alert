"""etf_config.py —— 云端模拟盘的代码表与策略参数（唯一常量来源）。

与本地仓库 prod/multiasset_plan.py v1.2（锁定版）保持一致：
- 风险资产 12 只 + 防御资产国债 ETF（511010）
- 动量 = 净值 250 日涨幅；过滤 = 净值 > MA200 且动量 > 0
- 取动量前 6 名各 1/6，名额不足用国债补足
- 溢价闸门：>3% 只买一半，>8% 不买、整份转国债（注意：不是 5%/10%，
  以 prod/multiasset_plan.py 的 PREMIUM_OK=0.03 / PREMIUM_HALF=0.08 为准，
  这组参数在实际持仓里已经生效过）
- 月末收盘出信号、次日开盘成交；100 份整手；佣金万 0.5、最低 0.1 元；滑点 0.1%
"""
from __future__ import annotations

from pathlib import Path

# ---------------------------------------------------------------- 标的
RISK = {
    "510300": "沪深300ETF",
    "510500": "中证500ETF",
    "159915": "创业板ETF",
    "588000": "科创50ETF",
    "518880": "黄金ETF",
    "513100": "纳指ETF",
    "159920": "恒生ETF",
    "513520": "日经ETF",
    "513500": "标普500ETF",
    "510880": "红利ETF",
    "159985": "豆粕ETF",
    "512400": "有色ETF",
}
DEFENSIVE = "511010"
DEFENSIVE_NAME = "国债ETF"
NAMES = {**RISK, DEFENSIVE: DEFENSIVE_NAME}

# ---------------------------------------------------------------- 策略参数
LOOKBACK = 250          # 动量窗口（交易日）
TOPK = 6                # 持仓只数
LOT = 100               # 最小交易单位（份）
COMM_RATE = 0.00005     # 佣金万 0.5
MIN_COMM = 0.1          # 单笔最低佣金（元）
SLIP = 0.001            # 滑点 0.1%
PREMIUM_OK = 0.03       # 溢价 ≤3% 正常买
PREMIUM_HALF = 0.08     # 溢价 3%~8% 只买一半，>8% 不买转国债

# ---------------------------------------------------------------- 账户
# icon 用在日报卡片标题上（A 蓝皮书 / B 绿皮书），short 用在顶部涨跌横幅
ACCOUNTS = [
    {"key": "100k", "label": "A计划（10万）", "capital": 100_000.0, "icon": "📘", "short": "A"},
    {"key": "300k", "label": "B计划（30万）", "capital": 300_000.0, "icon": "📗", "short": "B"},
]

# ---------------------------------------------------------------- 路径
# 全部相对脚本自身定位：云端仓库里是 paper/cloud_push.py + paper/data/*，本地是 out/cloud/paper/*
DIR = Path(__file__).resolve().parent
DATA_DIR = DIR / "data"
HISTORY = DATA_DIR / "history.csv"
NAV_DAILY = DATA_DIR / "nav_daily.csv"


def state_path(key: str) -> Path:
    """账户状态文件：data/paper_100k.json / data/paper_300k.json。"""
    return DATA_DIR / f"paper_{key}.json"
