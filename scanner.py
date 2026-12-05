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
import sys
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

# 模型选择：实测 deepseek-chat 走非推理通道（4 条新闻输出约 140 token 的正常 JSON）；
# 显式写 deepseek-flash 会进入推理模式，同样 4 条新闻烧掉约 2100 token 推理、正文为空。
# 因此这里保留别名，不要"改成显式模型名"，会显著变贵且返回空。
MODEL = "deepseek-chat"
COST_LOG = HERE / "cost_log.csv"
# 官方价（美元/百万 token，非高峰）
RATES = {
    "deepseek-flash": {"miss": 0.15, "hit": 0.003, "out": 0.60},
    "deepseek-v4-pro": {"miss": 0.66, "hit": 0.022, "out": 1.98},
}
PEAK_WINDOWS_UTC = [(1, 4), (6, 10)]     # 周一至周五，单价翻倍
USD_CNY = 7.1


def is_peak(now_utc: datetime) -> bool:
    if now_utc.weekday() >= 5:
        return False
    return any(a <= now_utc.hour < b for a, b in PEAK_WINDOWS_UTC)


def cost_of(usage: dict, model: str, now_utc: datetime) -> tuple[float, float]:
    """返回 (美元, 人民币)。缓存命中部分按缓存价，命中不了的部分按全价。"""
    r = RATES.get(model, RATES["deepseek-flash"])
    mult = 2.0 if is_peak(now_utc) else 1.0
    hit = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
    miss = int(usage.get("prompt_cache_miss_tokens", 0) or 0)
    if not hit and not miss:
        miss = int(usage.get("prompt_tokens", 0) or 0)
    out = int(usage.get("completion_tokens", 0) or 0)
    usd = (miss * r["miss"] + hit * r["hit"] + out * r["out"]) / 1_000_000 * mult
    return usd, usd * USD_CNY


def log_cost(usage: dict, model: str, usd: float, cny: float) -> None:
    """把每次调用的花费写进 cost_log.csv，便于累计。"""
    new = not COST_LOG.exists()
    with COST_LOG.open("a", encoding="utf-8", newline="") as f:
        if new:
            f.write("time,model,prompt_tokens,cache_hit,cache_miss,completion_tokens,usd,cny\n")
        f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')},{model},"
                f"{usage.get('prompt_tokens', 0)},{usage.get('prompt_cache_hit_tokens', 0)},"
                f"{usage.get('prompt_cache_miss_tokens', 0)},{usage.get('completion_tokens', 0)},"
                f"{usd:.8f},{cny:.6f}\n")

PROMPT = """你是A股投资策略分析师。判断文末列出的海外新闻，是否构成对A股特定板块的【重大利好或重大利空】。

严格标准：
1. importance >= 4 才值得预警。宏观数据（非农/CPI）只有大幅超预期才给4分。
2. 纯公司新闻、观点文章、重复报道 → importance 给 1-2 分。
3. timing 判断：如果新闻是昨晚/今天凌晨发布，A股尚未开盘反应，填"可能未充分交易"；
   如果新闻已发布超过1个交易日，填"已充分交易"。
4. a_share_codes 必须是有明确业务关联的真实A股代码，宁可留空也不要编造。
5. 【宏观数据铁律】非农/CPI/PMI/利率决议这类宏观数据，禁止推断"利好黄金/利好成长/降息预期升温"。
   原因：同一份数据在不同周期解读完全相反（2026年12月是加息周期，非农差=经济走弱=风险资产跌）。
   正确做法：verdict 填"待观察"，reason 只写事实（如"非农-6万vs预期+9万，大幅低于预期"），
   a_share_sectors 留空，importance 最多给3分；只有数据大幅超出市场一致预期、足以让市场重新定价
   时才可给4分（与第1条一致），此时 verdict 仍填"待观察"、a_share_sectors 仍留空。
   让人类判断方向，AI不猜。
6. 产业/政策/技术突破类新闻（如量子计算、芯片禁令、新药获批）可以做方向判断，但也必须在
   reason 里注明"需确认A股标的是否已充分交易"。
7. 【方向铁律】美股涨跌类新闻禁止直接映射成A股利好：
   - "美股AI股下跌/科技股回调/某板块暴跌" → 这是利空情绪，不是利好，importance 最多2分。
   - "某公司增长担忧/业绩不及预期" → 不适用A股板块利好判断，返回低分。
   - 禁止把"下跌"解读成"利好国产替代"这类牵强逻辑，除非新闻明确提到对中国企业的制裁/禁令。
8. 【置信度门槛】confidence < 0.6 的条目不要输出（宁可漏报，不可错报）。
9. 如果所有新闻都不重要，返回 {{"alerts": []}}。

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

待判定新闻列表：
{news}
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


_VALID_CACHE: dict = {}


def _themes_and_names() -> tuple[set[str], dict[str, set[str]] | None, set[str] | None]:
    """返回 (全部A股代码集合, 主题→成员, 全部已映射代码)。数据缺失时返回空集，调用方需 fail-open。"""
    if "names" not in _VALID_CACHE:
        names: set[str] = set()
        p = ROOT / "data" / "names.csv"
        if p.exists():
            import csv
            with p.open(encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    c = (row.get("code") or "").strip().zfill(6)
                    if c:
                        names.add(c)
        _VALID_CACHE["names"] = names

    if "themes" not in _VALID_CACHE:
        per: dict[str, set[str]] = {}
        q = ROOT / "data" / "theme_keywords.json"
        if q.exists():
            cfg = json.loads(q.read_text(encoding="utf-8"))
            for tname, t in (cfg.get("themes") or {}).items():
                codes: set[str] = set()
                st = t.get("stocks")
                if isinstance(st, dict) and ("core" in st or "related" in st or "concept" in st):
                    for tier in ("core", "related", "concept"):
                        codes |= {str(k).zfill(6) for k in (st.get(tier) or {})}
                codes |= {str(k).zfill(6) for k in (t.get("seed_stocks") or {})}
                if codes:
                    per[tname] = codes
        _VALID_CACHE["themes"] = per or None

    names = _VALID_CACHE["names"]
    per = _VALID_CACHE["themes"]
    union = set().union(*per.values()) if per else None
    return names, per, union


def validate_codes(codes: list[str], sectors: list[str] | None) -> tuple[list[str], list[dict]]:
    """校验 AI 给的 A 股代码。不改评分，只动代码字段。

    规则（数据缺失时自动跳过，宁可放行也不误杀）：
      1) 必须存在于 data/names.csv —— 否则 unknown_code
      2) 若板块能匹配到主题，则代码必须出现在"该主题成员"或"任一主题成员"中，否则 not_in_theme
     """
    if not codes:
        return [], []
    names, per, union = _themes_and_names()
    if not names:
        print("  ⚠ names.csv 缺失：代码校验跳过（fail-open），AI 给的代码将原样推送")
        return list(codes), []          # 没有名单库：fail-open，避免云端把全部标的清空
    if not per:
        print("  ⚠ theme_keywords.json 缺失：仅做名单校验，不做主题归属校验")

    kept: list[str] = []
    invalid: list[dict] = []
    theme_members: set[str] | None = None
    if per and sectors:
        hit = [m for name, m in per.items() if any(name in str(s) for s in sectors)]
        if hit:
            theme_members = set().union(*hit)

    for raw in codes:
        c = str(raw).strip().zfill(6)
        if not c.isdigit() or len(c) != 6:
            invalid.append({"code": str(raw), "reason": "bad_format"})
            continue
        if c not in names:
            invalid.append({"code": c, "reason": "unknown_code"})
            continue
        # 口径（2026-12-05 修正）：theme_members ⊆ union，旧条件里的 `c not in theme_members`
        # 恒为真的一部分，等价于只查 union —— 命中任一主题即放行。这里把死子句删掉并写明口径，
        # 行为不变，只是不再误导读者以为存在"该主题专属"的强校验。
        if theme_members is not None and union is not None and c not in union:
            invalid.append({"code": c, "reason": "not_in_theme"})
            continue
        kept.append(c)
    return kept, invalid


def judge(news: list[dict], api_key: str) -> list[dict]:
    """DeepSeek 判断重大性 + A股映射。"""
    payload = [
        {"title": n["title"], "time": n["time"], "desc": n["desc"][:150]}
        for n in news
    ]
    r = requests.post(
        DEEPSEEK_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": MODEL,
              "messages": [{"role": "user", "content": PROMPT.format(
                  news=json.dumps(payload, ensure_ascii=False))}],
              "max_tokens": 2000, "temperature": 0.1},
        timeout=90,
    )
    if r.status_code != 200:
        print(f"  API HTTP {r.status_code}：{r.text[:200]}")
    r.raise_for_status()
    body = r.json()
    usage = body.get("usage", {})
    usd, cny = cost_of(usage, MODEL, datetime.now(timezone.utc))
    log_cost(usage, MODEL, usd, cny)
    print(f"  token: 输入 {usage.get('prompt_tokens', 0)}"
          f"（缓存命中 {usage.get('prompt_cache_hit_tokens', 0)}）"
          f" 输出 {usage.get('completion_tokens', 0)}"
          f" | 本次花费 ${usd:.6f} ≈ ¥{cny:.4f}")
    txt = body["choices"][0]["message"]["content"]
    if body["choices"][0].get("finish_reason") == "length" or not (txt or "").strip():
        # 推理模式吃满 max_tokens 时会走到这里：不报警就会被误读成"没有重大新闻"
        print("  ⚠ 模型输出为空或被截断（finish_reason=length），本次判定不可信")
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
                orig = a.get("a_share_codes") or []
                kept, bad = validate_codes(orig, a.get("a_share_sectors"))
                if bad:
                    print(f"  代码校验剔除 {len(bad)} 个：{[b['code'] for b in bad]}")
                a["a_share_codes"] = kept
                a["invalid_codes"] = bad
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


def _mask(text: str, key: str) -> str:
    """日志脱敏：把 key 从任何字符串里抹掉，避免泄露到公开的 Actions 日志。"""
    if key and key in text:
        text = text.replace(key, "***MASKED***")
    return text


def push(title: str, body: str, key: str) -> bool:
    """推送。注意：任何输出都必须脱敏，仓库是 Public，Actions 日志所有人可见。"""
    try:
        r = requests.post(SERVERCHAN_URL.format(key=key),
                          data={"title": title, "desp": body, "channel": 9}, timeout=30)
        d = r.json()
        ok = d.get("code") == 0
        print(f"  推送 {'成功' if ok else '失败'}: {_mask(str(d)[:120], key)}")
        return ok
    except Exception as e:
        # 不能直接打印异常：requests 的报错里含完整 URL，而 URL 里就是 key
        msg = _mask(str(e), key)
        print(f"  推送 ERR {type(e).__name__} {msg[:80]}")
        return False


DECISION_LOG = HERE / "decision_log.jsonl"


def log_decision(rec: dict) -> None:
    """判定日志：只记录，不参与任何判断。每条输入新闻落一行，便于回溯'为什么没推'。"""
    full = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    full.update({"title": "", "importance": None, "confidence": None, "verdict": None,
                 "pushed": False, "decision": "", "reason": "",
                 "a_share_codes": [], "invalid_codes": [], "ledger_id": "",
                 # 结果闭环（2026-12-05 起）：由 tools/alert_outcome.py 回填 T+1/T+5 超额
                 "outcome": None, "outcome_note": None})
    full.update(rec)
    with DECISION_LOG.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(full, ensure_ascii=False) + "\n")


def main():
    # GBK 控制台（Windows 默认 936）无法编码 ¥/≈ 等字符会让整个程序在打印处崩溃；
    # 改成"替换"策略，云端（UTF-8）行为不变。
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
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

    # 判定日志：模型未返回的新闻（分数不达标/置信度不够）也要留痕，否则"没推"无从回溯
    returned = {a["title"] for a in alerts}
    for n in news:
        if n["title"] not in returned:
            log_decision({"title": n["title"], "pushed": False,
                          "decision": "below_threshold",
                          "reason": "模型未返回该条（重要性<4 或 置信度<0.6）"})

    sent = load_state()
    for a in alerts:
        title, body = fmt_alert(a)
        print(f"\n{title}")
        print(body[:300])
        base_rec = {"title": a["title"], "importance": a.get("importance"),
                    "confidence": a.get("confidence"), "verdict": a.get("verdict"),
                    "reason": a.get("reason", ""),
                    "a_share_codes": a.get("a_share_codes") or [],
                    "invalid_codes": a.get("invalid_codes") or []}
        if args.dry:
            log_decision({**base_rec, "pushed": False, "decision": "dry_run"})
            continue
        fp = a["title"][:60]
        if fp in sent and not args.force:
            print("  已推送过，跳过")
            log_decision({**base_rec, "pushed": False, "decision": "dedupe_skip"})
            continue
        if sckey and push(title, body, sckey):
            sent.add(fp)
            with LOG.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat()} | {a['verdict']} | {a['importance']} | {a['title'][:80]}\n")
            log_decision({**base_rec, "pushed": True, "decision": "pushed"})
        else:
            log_decision({**base_rec, "pushed": False, "decision": "push_failed"})
    if not args.dry:
        save_state(sent)


if __name__ == "__main__":
    main()
