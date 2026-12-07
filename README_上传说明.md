# A/B 双模拟盘 · 云端每日推送（GitHub Actions）

把本地 `workbuddy-quant` 的「A计划(10万) / B计划(30万) 双模拟盘日报」搬到 GitHub Actions：
每天北京时间 15:35 自动拉一次 ETF 行情、更新两个账户、推一条微信卡片，并把最新状态 commit 回仓库。
**上线后云端就是唯一真相源，本机 `run_paper.bat` / `prod/paper_account.py` 不要再跑**，否则两边状态分叉。

---

## 1. 文件清单与上传位置

本目录 `out\cloud\` 就是「仓库根的镜像」，上传时保持同样的相对路径：

| 本地文件（本包） | 仓库内路径 | 作用 |
|---|---|---|
| `paper\cloud_push.py` | `paper/cloud_push.py` | 云端主脚本（自包含，只依赖 pandas + requests） |
| `paper\etf_config.py` | `paper/etf_config.py` | 13 只代码/名称 + 策略参数常量 |
| `paper\data\history.csv` | `paper/data/history.csv` | 历史日线（date,code,open,close,nav，13 只，约 400 个交易日） |
| `paper\data\paper_100k.json` | `paper/data/paper_100k.json` | A计划当前状态（从本地迁移，含持仓/净值历史） |
| `paper\data\paper_300k.json` | `paper/data/paper_300k.json` | B计划当前状态 |
| `paper\data\nav_daily.csv` | `paper/data/nav_daily.csv` | 账户每日净值流水（date,account,nav,cash,...） |
| `.github\workflows\paper-push.yml` | `.github/workflows/paper-push.yml` | 定时任务：每天 15:35 跑一次并提交状态 |
| `README_上传说明.md` | `paper/README_上传说明.md`（可选） | 本文件，仅供人看，脚本不读 |

> 注意：**不要**把 `out\cloud\` 这一层目录名带进仓库，`out\cloud\` 里面的内容才是仓库根。

## 2. 上传到哪个仓库

建议直接复用已有的 `1820345134z-art/news-alert`（同一个微信推送渠道、同一个 Server酱 key，最省事）：

1. 打开 `https://github.com/1820345134z-art/news-alert`。
2. 网页上传：`Add file → Upload files`，把 `paper/` 整个目录和 `.github/workflows/paper-push.yml` 拖进去；
   或本地：
   ```bat
   git clone https://github.com/1820345134z-art/news-alert.git
   :: 把 out\cloud\ 里的 paper\ 和 .github\ 拷进 clone 出来的目录（保持相对路径）
   git add -A && git commit -m "add paper push" && git push
   ```
3. 上传完确认仓库里存在这 4 个路径：`paper/cloud_push.py`、`paper/etf_config.py`、`paper/data/*`、`.github/workflows/paper-push.yml`。
   `paper/data/` 里的 4 个文件缺一不可（脚本启动就报 `history.csv 不存在`）。

## 3. 配置 SERVERCHAN_KEY（微信推送）

仓库 → `Settings` → 左侧 `Secrets and variables` → `Actions` → `New repository secret`

- Name：`SERVERCHAN_KEY`
- Secret：Server酱 SendKey，形如 `SCTxxxxxxxxxxxx`（`https://sct.ftqq.com/` 里「SendKey」那一串，
  **只填 key 本身，不要带 `https://sctapi.ftqq.com/` 前缀和 `.send` 后缀**）

配好后 workflow 里通过 `env: SERVERCHAN_KEY: ${{ secrets.SERVERCHAN_KEY }}` 注入。
**没配也不会报错**：脚本检测不到 key 就打一行 `[推送] 未配置 SERVERCHAN_KEY…` 继续跑完。

## 4. 手动测试（第一次务必做）

### 4.1 云端跑一次

仓库 → `Actions` → 左侧 `Paper Push` → 右上 `Run workflow` → `Run workflow`。

跑完点进这次 run，看 `python paper/cloud_push.py` 那一步的日志，正常会看到：

```
[行情] 13/13 只行情已更新到今天（最新 20261207150503）
## 模拟盘日报 · 12-07 收盘
...
[落盘] history.csv xxxx 行 / 账户 2 个 / nav_daily.csv x 行
[推送] 成功（HTTP 200）{"code":0,...}
```

最后一步 `提交状态` 会 commit 一条 `paper state YYYY-MM-DD`，仓库里 `paper/data/` 下 4 个文件随之更新。

想「只验证不推送、不改仓库」，把 workflow 里 `python paper/cloud_push.py` 临时改成
`python paper/cloud_push.py --dry`，验证完再改回来（`--dry` 不推送、不写文件）。

### 4.2 本地自测（不联网、不动状态）

```bat
cd D:\workbuddy-quant
.venv\Scripts\python.exe out\cloud\paper\cloud_push.py --dry --offline
```

`--offline` 把 `history.csv` 最后一行当「今天」的行情，`--dry` 不推送不落盘，用来核对卡片样式。
预期 A 净值 100,082.25 / B 净值 300,251.02（与本地 `prod/paper_100k.json` 的 nav 一致）。

## 5. 脚本每天做什么

1. `bj_now()`：GitHub runner 是 UTC，+8 小时得北京时间（中国无夏令时）。
2. 周末直接退出；非周末拉 `https://qt.gtimg.cn/q=sh510300,sz159915,...`（GBK 解码、`~` 分割，
   idx3 现价 / idx4 昨收 / idx5 今开 / idx30 时间戳）。
3. **交易日判定**：行情时间戳的最新日期不是「今天」→ 打印「休市或尚未开盘，本轮不推送」并退出。
4. 把今天一根日线追加进 `history.csv`；`nav` 用 **净值代理**：
   `nav_今日 = nav_上次 × 今收 / 上次收盘`（拿不到官方净值/IOPV，见第 7 节局限）。
5. 逐账户更新：昨天挂起的调仓在**今日开盘价**按 100 份整手、万 0.5 佣金（最低 0.1 元）、0.1% 滑点撮合；
   记今日净值；若今天是「本月最后一个工作日」则月末收盘出信号、挂到下一个交易日开盘执行。
   同一天重复运行会覆盖当天记录（幂等，不会重复买卖）。
6. 拼卡片消息 → Server酱 推送 → 写回 `history.csv` / `paper_*.json` / `nav_daily.csv`（workflow 负责 commit）。

## 6. 日常维护

- **改参数/换 ETF**：只改 `paper/etf_config.py`（代码、名称、LOOKBACK/TOPK/佣金/滑点/溢价阈值都在那）。
- **补跑某一天**：`Actions → Paper Push → Run workflow`。注意脚本只认「今天」，补跑不了历史日期；
  漏一天只会少一条 `nav_daily.csv` 记录，不影响累计净值。
- **看推送失败**：job 日志搜 `[推送]`；HTTP 非 200 或 `{"code":40001}` 多为 key 错/当天超免费额度。
- **状态文件冲突**：`git push` 失败（例如有人同时在网页改了文件）会让 job 报错，
  重新 Run 一次即可（脚本幂等，重复跑同一天不会重复交易）。

## 7. 已知局限（务必知道）

1. **ETF 净值是「价格推算」的代理**：云端只拿得到场内价，`nav = 上次nav × 今收/上次收盘`。
   对宽基、商品 ETF（510300/510500/159915/518880/510880/159985/512400 等）误差极小；
   对 **QDII（513100 纳指 / 513500 标普 / 513520 日经）溢价波动大，推算会偏**。
   好在策略的溢价闸门（>3% 减半、>8% 剔除）本身就不买高溢价品种，实际持仓很少碰到。
2. **节假日没有内置日历**：只靠「行情时间戳是不是今天」判断。所以十一/春节等休市日 cron 仍会触发，
   但脚本会打印原因后干净退出，不会写脏数据。若某年最后一天是休市日，月末信号会顺延到下个交易日。
3. **GitHub cron 会延迟**：`35 7 * * 1-5` = 北京 15:35，实际可能晚几分钟到一小时。收盘价不变，不影响结果；
   但极端延迟到次日则会被判成「今天没行情」而退出——需手动补跑。
4. **私有仓库 60 天无提交，schedule 会被自动停用**；本 workflow 每天 commit 状态，通常不会触发。
   Public 仓库无此问题。免费额度：public 不计费，private 每月 2000 分钟（本任务约 1 分钟/次）。
5. **股票观察盘不上云**：`prod` 里还有基于个股/指数的观察盘（`daily_push.py` 的股票部分），
   本包只搬了 A/B 两个 ETF 模拟盘，股票日报仍在本机跑。
6. **云端与本地不能同时跑**：两边各自 `git push` / 写 `paper_*.json` 会互相覆盖。上线后本地停跑，
   或只把云端当唯一真相源。
7. **升级 Python/pandas 大版本**需重新验证：脚本只用了 `pivot_table / ffill / concat / drop_duplicates` 等基础 API。

## 8. 上线检查清单

- [ ] 仓库里有 `paper/cloud_push.py`、`paper/etf_config.py`、`paper/data/`（4 个文件）、`.github/workflows/paper-push.yml`
- [ ] `Settings → Secrets → Actions` 里有 `SERVERCHAN_KEY`
- [ ] `Actions → Paper Push → Run workflow` 跑绿，微信收到卡片
- [ ] 跑完后仓库里出现 `paper state YYYY-MM-DD` 提交，`paper/data/history.csv` 末行是今天
- [ ] 本地 `run_paper.bat` 已停用（避免双写）
