"""海外重大消息扫描 + A股映射 + 标红推送。

设计原则：
- 独立模块，不依赖 DSA 项目
- 新闻源：免费 RSS（CNBC / MarketWatch），无需新闻API key
- AI：DeepSeek，判断重大性 + 映射到A股
- 推送：Server酱（复用现有 sendkey）
- 只预警不交易：所有推送都标注"仅预警，不构成交易指令"
- 本地/云端双模式：云端跑用 Secrets，本地跑用环境变量

用法：
    DEEPSEEK_API_KEY=sk-xxx SERVERCHAN_KEY=SCTxxx python news_alert/scanner.py --once
    python news_alert/scanner.py --dry        # 只打印不推送
    python news_alert/scanner.py --test-file news_alert/test_news.json   # 用历史新闻测试
"""
from __future__ import annotations
import os
import re
import json
import time
import argparse
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timezone, timedelta

import requests

# 自动识别运行位置：本地(D:\workbuddy-quant\news_alert) 或 云端仓库根目录
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent if HERE.name == "news_alert" else HERE
STATE = HERE / "alert_state.json"
LOG = HERE / "alerts.log"

# 免费新闻源（GitHub Actions 上可访问，无需 key）
FEEDS = [
    ("CNBC Top", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("CNBC Finance", "https://www.cnbc.com/id/15839135/device/rss/rss.html"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
]

# 关键词初筛：只把这些送进 AI，省钱省时间
HOT_WORDS = [
    "quantum", "post-quantum", "cryptography", "cybersecurity", "nato", "sanction",
    "tariff", "fed", "interest rate", "nonfarm", "jobs report", "cpi", "inflation",
    "ai ", "artificial intelligence", "chip", "semiconductor", "nvidia", "tsmc",
    "oil", "opec", "gold", "war", "ceasefire", "trade deal", "fda", "vaccine",
    "robot", "ev ", "battery", "spacex", "nuclear", "energy", "recession",
    "breakthrough", "ban", "export control", "blacklist", "elect", "president",
]
SKIP_WORDS = ["podcast", "watch live", "video", "audio", "horoscope"]

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
SERVERCHAN_URL = "https://sctapi.ftqq.com/{key}.send"

PROMPT = """你是A股投资策略分析师。判断以下海外新闻是否构成对A股特定板块的【重大利好或重大利空】。

新闻列表：
{news}

请严格按JSON格式输出（不要输出其他文字）：
{{
  "alerts": [
    {{
      "title": "新闻原标题",
      "verdict": "利好" 或 "利空",
      "importance": 1到5的整数（5=极重大，1=无关紧要）,
      "reason": "一句话说明理由，不超过30字",
      "a_share_sectors": ["受影响A股板块，如：量子科技、半导体、黄金、券商、创新药"],
      "a_share_codes": ["最相关的2-4只A股代码，如 688027；不确定就留空"],
      "timing": "已充分交易" 或 "可能未充分交易",
      "confidence": 0到1的小数
    }}
  ]
}}

严格标准：
1. importance >= 4 才值得预警。宏观数据（非农/CPI）只有大幅超预期才给4分。
2. 纯公司新闻、观点文章、重复报道 → importance 给 1-2 分。
3. timing 判断：如果新闻是昨晚/今天凌晨发布，A股尚未开盘反应，填"可能未充分交易"；
   如果新闻已发布超过1个交易日，填"已充分交易"。
4. a_share_codes 必须是有明确业务关联的真实A股代码，宁可留空也不要编造。
5. 【宏观数据铁律】非农/CPI/PMI/利率决议这类宏观数据，禁止推断"利好黄金/利好成长/降息预期升温"。
   原因：同一份数据在不同周期解读完全相反（2026年12月是加息周期，非农差=经济走弱=风险资产跌）。
   正确做法：verdict 填"待观察"，reason 只写事实（如"非农-6万vs预期+9万，大幅低于预期"），
   a_share_sectors 留空，importance 最多给3分。让人类判断方向，AI不猜。
6. 产业/政策/技术突破类新闻（如量子计算、芯片禁令、新药获批）可以做方向判断，但也必须在
   reason 里注明"需确认A股标的是否已充分交易"。
7. 【方向铁律】美股涨跌类新闻禁止直接映射成A股利好：
   - "美股AI股下跌/科技股回调/某板块暴跌" → 这是利空情绪，不是利好，importance 最多2分。
   - "某公司增长担忧/业绩不及预期" → 不适用A股板块利好判断，返回低分。
   - 禁止把"下跌"解读成"利好国产替代"这类牵强逻辑，除非新闻明确提到对中国企业的制裁/禁令。
8. 【置信度门槛】confidence < 0.6 的条目不要输出（宁可漏报，不可错报）。
9. 如果所有新闻都不重要，返回 {{"alerts": []}}。
"""


def fetch_feeds() -> list[dict]:
    """抓免费 RSS，返回最近24小时的条目。"""
    s = requests.Session()
    s.trust_env = False
    items = []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=30)
    for src, url in FEEDS:
        try:
            r = s.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            if r.status_code != 200:
                print(f"  {src}: HTTP {r.status_code}")
                continue
            root = ET.fromstring(r.text)
            for it in root.findall(".//item"):
                title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                desc = re.sub(r"<[^>]+>", "", it.findtext("description") or "")[:300]
                if not pub:
                    continue  # 无时间戳的新闻不要用（否则会被当成"最新"反复推送）
                try:
                    # Python strptime 不认 "GMT" 后缀，统一替换成 +0000
                    pub_norm = pub.replace("GMT", "+0000").replace("UTC", "+0000")
                    dt = datetime.strptime(pub_norm, "%a, %d %b %Y %H:%M:%S %z")
                except Exception:
                    try:
                        dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                    except Exception:
                        continue
                if dt < cutoff:
                    continue
                low = (title + " " + desc).lower()
                if any(w in low for w in SKIP_WORDS):
                    continue
                items.append({"src": src, "title": title, "link": link,
                              "time": dt.isoformat(), "desc": desc,
                              "hot": any(w in low for w in HOT_WORDS)})
        except Exception as e:
            print(f"  {src}: ERR {type(e).__name__} {str(e)[:60]}")
    return items


def judge(news: list[dict], api_key: str) -> list[dict]:
    """DeepSeek 判断重大性 + A股映射。"""
    payload = [
        {"title": n["title"], "time": n["time"], "desc": n["desc"][:150]}
        for n in news
    ]
    r = requests.post(
        DEEPSEEK_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": "deepseek-chat",
              "messages": [{"role": "user", "content": PROMPT.format(
                  news=json.dumps(payload, ensure_ascii=False))}],
              "max_tokens": 2000, "temperature": 0.1},
        timeout=90,
    )
    r.raise_for_status()
    txt = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        print("  AI返回无法解析:", txt[:300])
        return []
    data = json.loads(m.group(0))
    out = []
    for a in data.get("alerts", []):
        try:
            imp = int(a.get("importance", 0))
            conf = float(a.get("confidence", 0))
            # 硬门槛：重要性>=4 且 置信度>=0.6
            if imp >= 4 and conf >= 0.6:
                out.append(a)
        except Exception:
            continue
    return out


def load_state() -> set[str]:
    if STATE.exists():
        try:
            return set(json.loads(STATE.read_text(encoding="utf-8")).get("sent", []))
        except Exception:
            pass
    return set()


def save_state(sent: set[str]) -> None:
    STATE.write_text(json.dumps({"sent": sorted(sent)[-500:]}, ensure_ascii=False), encoding="utf-8")


def fmt_alert(a: dict) -> tuple[str, str]:
    """生成 Server酱 的 title 和 markdown body。"""
    emoji = "🔴" if a["verdict"] == "利好" else "🟢"
    imp = "★" * int(a["importance"])
    title = f"{emoji} 海外重大消息：{a['title'][:40]}"
    sectors = "、".join(a.get("a_share_sectors") or ["无明确板块"])
    codes = "、".join(a.get("a_share_codes") or ["无"])
    timing = a.get("timing", "未知")
    body = f"""## {emoji} {a['verdict']} · {imp}

**新闻**：{a['title']}

**理由**：{a['reason']}

**A股板块**：{sectors}

**相关标的**：{codes}

**价格状态**：{timing}

**置信度**：{a.get('confidence', 0):.0%}

---
> ⚠️ 仅预警，不构成交易指令。已涨过的板块追高风险大。
> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}
"""
    return title, body


def push(title: str, body: str, key: str) -> bool:
    try:
        r = requests.post(SERVERCHAN_URL.format(key=key),
                          data={"title": title, "desp": body, "channel": 9}, timeout=30)
        d = r.json()
        ok = d.get("code") == 0
        print(f"  推送 {'成功' if ok else '失败'}: {str(d)[:120]}")
        return ok
    except Exception as e:
        print(f"  推送 ERR {type(e).__name__} {str(e)[:80]}")
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="跑一次（默认）")
    ap.add_argument("--dry", action="store_true", help="只打印不推送")
    ap.add_argument("--test-file", help="用JSON文件测试（跳过抓新闻）")
    ap.add_argument("--force", action="store_true", help="忽略去重强制推送")
    args = ap.parse_args()

    # 本地开发：从 .env 读取；云端：由 GitHub Secrets 注入环境变量
    env_file = HERE / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

    key = os.environ.get("DEEPSEEK_API_KEY", "")
    sckey = os.environ.get("SERVERCHAN_KEY", "")
    if not key and not args.test_file:
        print("缺少 DEEPSEEK_API_KEY")
        return

    if args.test_file:
        news = json.loads(Path(args.test_file).read_text(encoding="utf-8"))
        print(f"测试模式：{len(news)} 条历史新闻")
    else:
        print("抓取海外新闻 RSS...")
        news = fetch_feeds()
        # 只送最近6小时的：避免反复分析旧新闻浪费token
        cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
        recent = []
        for n in news:
            try:
                dt = datetime.fromisoformat(n["time"])
                if dt >= cutoff:
                    recent.append(n)
            except Exception:
                continue
        hot = [n for n in recent if n["hot"]]
        print(f"  共 {len(news)} 条，6小时内 {len(recent)} 条，热点相关 {len(hot)} 条")
        news = hot[:20]
        if not news:
            print("  无新热点，退出")
            return

    print("DeepSeek 判断重大性...")
    alerts = judge(news, key)
    print(f"  重大事件 {len(alerts)} 条")

    sent = load_state()
    for a in alerts:
        title, body = fmt_alert(a)
        print(f"\n{title}")
        print(body[:300])
        if args.dry:
            continue
        fp = a["title"][:60]
        if fp in sent and not args.force:
            print("  已推送过，跳过")
            continue
        if sckey and push(title, body, sckey):
            sent.add(fp)
            with LOG.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat()} | {a['verdict']} | {a['importance']} | {a['title'][:80]}\n")
    if not args.dry:
        save_state(sent)


if __name__ == "__main__":
    main()
