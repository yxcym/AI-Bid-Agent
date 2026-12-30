# AI-Bid-Agent | 招投标信息智能聚合 Agent

[![CI](https://github.com/yxcym/AI-Bid-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/yxcym/AI-Bid-Agent/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

一个基于自然语言驱动的招投标信息聚合引擎：一句话进，结构化 Word 出。覆盖「意图解析 → 多源抓取 → 清洗去重 → 文档生成 → 定时推送」全链路。

> 2026 AI 先锋未来人才大赛（飞书）参赛项目。真实站点抓取已接入（3 个可用站点、来自 2 个独立平台；exe 形态不含浏览器组件，实际可抓其中 1 个平台），指纹增量去重、cron 定时与邮件/飞书/钉钉三通道推送齐备；意图解析为 hybrid 模式（规则打底，LLM 补空缺字段，无 key 自动降级）；提供单文件 exe、一键离线 zip 包、Docker 双容器、源码脚本与隔离沙箱公网演示五种交付/访问形态。技术栈为 Python（FastAPI）＋ Vue 3，不含 Java。

> **v1.7.2（2026-12-30）更新**：新增入口区域一致性拦截（区域无匹配站点时 HTTP 400 拒绝抓站，杜绝「标上海出合肥公告」）、按查询命中统计 `query_stats`（保留全局指纹只提醒一次）、外置意图词表 `config/intent_lexicon.yaml` 与启动强校验、网宿类 WAF 动态质询自动取 Cookie 恢复；压测实测并发冲突 409 平均 14.3ms、受控模拟站吞吐 1846.2 轮/小时零错误（见 `docs/压测报告-2026-12-30.md`）；通过 `scripts/pub_tunnel.py` 上线隔离沙箱公网演示（实测公网 7.72s 跑通新主线并下载 Word，临时隧道随进程退出失效）。全量自动化测试 **367 项通过**。

## 快速开始（Docker，当前默认形态）

```powershell
# 1. 首次：构建前端（node 18+，产物在 frontend/dist）
cd frontend; npm install; npm run build; cd ..

# 2. 起两个容器：nginx(80) 托管前端并把 /api/ 反代到 app(内网8000)
docker compose -f deploy/docker-compose.yml up -d --build

# 3. 浏览器打开 http://127.0.0.1/ —— 点示例短语、点「执行全链路」、看统计与文档
```

**无外网/弱网**：前端不必现场构建，用 `release/frontend-dist-v1.7.2.tar.gz` 解出`frontend/dist`即可；后端镜像用离线包导入，免 pip、免浏览器下载——流程见`release/离线包说明.md`。

Docker Desktop 已设为登录自启，容器策略`restart: unless-stopped`——重开电脑后无需任何手动操作，等引擎起来约十几秒即可访问。停止：`docker compose -f deploy/docker-compose.yml down`（不动`data/`、`output/`）。

**无 Docker 的备选路径**：`.\run.ps1` 单进程直出，前端由 FastAPI 同源托管，访问 `http://127.0.0.1:8000/`。**两条路径共用`data/bidagent.db`，不可同时运行**（会出现两套调度器重复推送）。

同一句话立即再执行 → 新增 0、不产新文档：这就是增量推送语义。前端形态与 nginx/docker 取舍见`docs/前端与部署说明.md`。

app 容器以非 root 用户（`app`，uid 1000）运行。Linux 主机上若容器反复重启、`docker logs` 里有 `Permission denied`，是绑定挂载的`data/`、`output/`不属于 uid 1000：执行`sudo chown -R 1000:1000 data output`后重新`up -d`。Docker Desktop（Windows/macOS）下无此问题。

## 界面

![首页：一句话需求、运行趋势，头部是各渠道的就绪状态](docs/images/home.webp)

![执行结果：指标带、新增占比与来源分布、逐条列表](docs/images/result.webp)

**第一次打开（还没填凭据）长这样**：顶栏发黄不是故障，页面顶部直接把「缺哪项、去哪个文件的哪个键填」列出来，点「知道了」收起，之后不再出现。

![首次运行：配置引导条列出 5 项待填，并给出具体键名](docs/images/firstrun.webp)

## 一句话系统说明

用户输入自然语言（如上例），系统拆出**关键词＝充电桩、区域＝上海、时间＝最近3个月、频率＝每天9:00**；有频率就注册定时任务，没有就立即执行。抓取结果经规则清洗剥广告、SQLite指纹去重后，只把**新增**条目按`{用户的问题}_{时间}.docx`命名生成结构化Word（标题分级、原文链接可点击、同一秒出两份不互相覆盖）。指纹库是**全局**的：同一条公告不论出现在哪次查询里，只会计为新增一次（单用户工具的免打扰设计；需要各订阅独立去重时另建`db_path`）。

展示层按项目归并：同一项目的招标/更正/中标候选人/中标结果/见证书在界面与 Word 里并成一组（优先按抽取的项目编号 `no:<编号>` 归并，无编号退回归一化标题；行内按日期倒序列出各阶段，附「延期」「截止变更」标注）。只影响展示，不改指纹口径、不改推送计数，也不做跨组模糊匹配。

**区域一致性保护**：站点配置新增 `region`（合肥站为「合肥」，全国站为「全国」）。用户输入含区域词（如「上海」或「安徽省」）而未点名站点时：有地域相符专属站则只抓相符站（省与下辖市互相相容）；无相符专属站但有全国站则只交全国站并在 `notes` 明示区域仅作意图标注；若启用站全是地域专属站且无一匹配该区域，直接返回 **HTTP 400** 中文说明，本轮不抓站、不写指纹。显式指定站点跨区域时仅追加提示不硬拦。

**按查询命中统计 `query_stats`**：新增独立表 `query_hit_stat(query_key, fingerprint, last_hit)` 记录「哪个检索条件累计见过哪些公告」，结果返回 `matched_now`（本轮命中）与 `query_total`（该条件累计命中）并在前端 KPI 下方灰条展示。它只回答「这个词到底命中多少条」，**判新仍只看全局 `bid_fingerprint` 的 `INSERT OR IGNORE`，同一公告跨查询仍只提醒一次**。

**同一时间只跑一轮**：全链路是同步请求，单轮实测 11～160 秒（随站点可用性与网络波动）。上一轮还在执行时再点「执行全链路」，接口返回`409`并提示稍后再试；定时任务撞上进行中的一轮，则本轮跳过并记一条日志。这是单用户工具的取舍——不做排队，也不让两轮同时抓、同时推。

## 四模块架构

| 模块 | 目录 | 职责 | 关键决策 |
|---|---|---|---|
| 意图解析 | `app/intent/` | 原话 → 结构化意图 | 规则解析打底，LLM解析器预留且失败自动回退 |
| 多源采集 | `app/crawler/` | 站点列表页 → RawNotice | HTTP 直连优先、Playwright 渲染兜底；登录态站点明确报错不静默失败 |
| 清洗去重 | `app/pipeline/` | 剥广告、截断、指纹增量 | 标题＋归一化URL做MD5指纹 |
| 文档生成 | `app/docx_gen/` | 新增条目 → Word | 中文宋体、英文Times New Roman分开设；标题走 Heading 样式，原文链接是真超链接 |
| 前端 | `frontend/` | Vue3＋Vite＋TS单页仪表盘（ECharts可视化，按需分包） | 构建产物由 nginx 容器托管（`/api/` 反代到 app）；无 Docker 时退回后端同源托管 |

外加`app/schedule/`（APScheduler定时）与`app/api/`（FastAPI薄路由层）。设计细节见`docs/详设文档.md`，技术栈对比见`docs/架构选型对比.md`，前端与部署决策见`docs/前端与部署说明.md`，安全边界与门禁见`docs/安全边界与门禁.md`，逐轮进展见`docs/开发日志.md`。

## 接口一览

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/health` | 运行状态、站点清单、指纹数；也是容器的 healthcheck 探针 |
| POST | `/api/intent/parse` | 只解析不抓取，调解析规则用 |
| POST | `/api/pipeline/run` | 全链路：解析→抓取→清洗→意图过滤→去重→出Word→挂定时；支持 `intent.exclude_keywords`/`stage_filter` 与 `filtered` 筛除计数、`groups` 编号并组与时间线字段。返回附带 `query_stats`；输入缺关键词或区域无覆盖站点返回 `400`，上一轮未结束时返回`409` |
| GET | `/api/pipeline/progress` | 只读查询流水线真实阶段与抓取进度（流程轨道据此推进；空闲不轮询） |
| POST | `/api/fingerprints/clear` | 清空指纹库（演示“首次全量/二次增量”） |
| POST | `/api/fingerprints/retry` | 手动补推近 72 小时生成失败或未送达的公告（不清指纹、只补未收到的通道；演示模式禁用） |
| GET | `/api/tasks` | 查看定时任务（含 `cron`、`push_channels`、`next_run`、`paused`、上次运行摘要与 `missed_scheduled_at` 停机错过标记） |
| PATCH | `/api/tasks/{id}` | 修改订阅的频率 `cron`、查询原话 `query` 或推送通道 `push_channels`（不触发抓取、保留暂停态与任务 ID；演示模式禁用） |
| POST | `/api/tasks/{id}/pause`、`/resume`、`/run` | 暂停 / 恢复 / 立即执行一个订阅任务（立即执行沿用该订阅的通道选择；演示模式下 `/run` 禁用） |
| DELETE | `/api/tasks/{id}` | 删除定时任务 |
| GET | `/api/reminders/preview` | 只读预览截止提醒会筛出哪些条目（可选 `?date=YYYY-MM-DD` 看某天会推什么；不发送、不写提醒账本） |
| POST | `/api/reminders/test` | 发一条标明「【测试】」的截止提醒样例（不消耗正式提醒名额、不写提醒账本；演示模式禁用） |
| GET | `/api/history/recent`、`/api/history/recent/{run_id}` | 最近运行一页（`limit/offset/q/status`，回 `items/total/limit/offset`；`q` 匹配原话/关键词/区域）/ 取某轮快照回看，附 `doc_exists` 标记原始 Word 是否还在 |
| POST | `/api/history/recent/{run_id}/export` | 照快照重新导出一份 Word（不抓站、不改指纹、不推送；演示模式禁用） |
| GET | `/api/files`、`/api/files/{name}` | 列出/下载生成的Word |

## 当前进度与边界

- [x] 四模块骨架、规则解析、真实站点抓取、指纹增量、Word生成、cron定时持久化
- [x] Vue 3 前端仪表盘（nginx 托管 / 后端同源托管）
- [x] hybrid 意图解析（规则打底，LLM 补空缺；兼容 DeepSeek/火山方舟/千问/智谱等 OpenAI 兼容 API）
- [x] 邮件推送（SMTP，凭据走 secrets.yaml）
- [x] 群机器人推送（飞书 post / 钉钉 markdown，双通道各自开关，支持加签与聚合自测）
- [x] 模型摘要（新增条目里挑重点＋理由＋风险；只让模型输出编号，标题链接由代码回填防编造）
- [x] Docker 双容器门禁部署（secrets 只读挂载、审计脚本）
- [x] PyInstaller 单文件 exe（双击即用，无需 Python/Docker/Node）
- [x] 运行历史趋势（`run_history` 表＋`/api/history/daily` 按天聚合补零＋前端折线卡，按 Asia/Shanghai 计日）
- [x] 结果留存与历史回看（`run_history.result_json` 保存最近 100 轮完整结果快照；前端「最近运行」可点「回看」重新打开当轮结果卡，旧轮自动置空快照但保留计数）
- [x] 订阅任务可管理（列表带频率、下次执行、上次运行与推送通道标签；支持暂停 / 恢复 / 立即执行 / 编辑 / 删除；编辑弹窗可改查询原话、频率 cron 与订阅级推送通道「默认/邮件+群/仅邮件/仅群/只出文档」，改设置不触发抓取、任务 ID 不变，暂停态持久化并保留，重启后新配置仍生效；对停机期间错过且宽限期后仍无运行记录的 24 小时内计划，行内显示「今日计划错过（停机）」徽标，可点「立即执行」一键补跑；系统提醒任务不出现在用户列表且不可删除）
- [x] 公告关键字段抽取（预算 / 成交金额（仅结果公示）/ 投标截止 / 开标时间 / 采购人 / 采购方式：规则优先，抽不到留空；结果卡、Word、推送与摘要都带「关键信息」；结果公示等非招标阶段不进截止提醒，老库空缺字段自动回填）
- [x] 投标截止提醒与预览试发（`config.yaml` 的 `reminder` 段：默认每天 08:30 按 7/3/1/0 天档位提醒，`days=0` 文案为「今天截止」；停机错过档位 t 时次日剩余 t-1 天且 t 未成功送达会补发一次，其他非档位日不乱发；按通道去重写入 `deadline_reminder_log`，同一天同一通道只提醒一次且发送成功后才记账；设置面板支持只读「截止提醒预览」（可看今天或指定日期，不发送不写账本）与「提醒试发」（发标明【测试】的样例，不消耗正式提醒名额））
- [x] 投递追踪与手动补推（指纹表新增 `doc_ready`、`pushed_channels`，Word 生成失败不再抛崩丢件；飞书/钉钉按单群机器人独立发送与记账，互不因一方失败而漏发另一方；界面在 72 小时内有未生成或未送达条目时显示「补推未送达（N 条）」，用库存正文重新生成 Word 只补发未送达通道、不清指纹；升级前老库历史行与「只看界面不产 Word」轮次默认不纳入，防止误报）
- [x] 详情补抓时间预算（`crawler.detail_site_budget_seconds` 默认 45 秒：单站详情补抓总耗时超预算即停止剩余补抓、收窄单请求超时，并写中性提示说明多少条沿用列表摘要，避免个别慢站逐条卡满超时拖垮整轮）
- [x] 时区口径统一（`app/common/tz.py`：用户可见日期时间、「今天/本周」解析、摘要 prompt、邮件/群消息生成时间、定时与落库时间全部走 `config.schedule.timezone` 默认 `Asia/Shanghai`，修复容器 UTC 下时间慢 8 小时与凌晨日期算到前一天的问题）
- [x] 演示模式（`app.demo_mode`：禁推送自测/提醒试发/清指纹/手动补推/改删与暂停恢复任务/立即执行任务/历史补导出/定时注册，前端显示只读药丸，对应按钮禁用并提示，只读预览仍可用）
- [x] 工程底座加固（流程轨道接后端真实阶段与抓取进度、409 提示「上一轮进行中」；SQLite `busy_timeout=10s` 统一与连接句柄 `closing` 释放；配置时区/提醒时刻/提前天数 0–30 中文强校验，提前天数空列表不注册提醒 job；新增写路由自动登记门禁测试防漏演示禁用；ECharts 按 `zrender`/`echarts` 拆包消除 500KB 构建告警；日志支持按需开启按天滚动保留 7 天、exe 2MB×3 滚动、Docker json-file 10MB×3 限额）
- [x] 构建提速与运维发版工具（`Dockerfile` 浏览器层位于 `COPY app` 前且保持 `app` 用户安装，改代码重建命中缓存且镜像仍约 2.08GB；`scripts/check_sites.py` 演示前手动巡检启用站列表与少量详情、纯内存不碰库；`scripts/housekeeping.py` 支持清理超期提醒账本与无快照历史计数行（默认只报告）；`scripts/publish_release.py` 幂等核对并上传四附件与三行 LF 校验和）
- [x] 公网演示就绪包（`scripts/pub_demo.py` 一键初始化/预检/启停回退；`BIDAGENT_DEMO_MODE` 环境变量强制沙箱模式：每轮独立临时沙箱账本不污染正式指纹库、代码强制免推送与后台任务静默、只挂独立空推送凭据文件物理隔离；nginx 默认拒绝接口白名单、全链路/解析限速与 403/429 JSON；支持回环隧道回源、云服务器 IP 与自有域名 HTTPS 三种形态，见 `docs/公网演示部署指南.md`）
- [x] 评委自助离线包（`scripts/make_offline_bundle.py` 一键出 zip：单文件 exe ＋ 评委版预设 `config/config.offline.yaml`（演示模式/不推送/停用单文件形态跑不了的站点，首次运行自动落为 `config/config.yaml`）＋ `使用说明.txt` ＋ `常见问题与报错对照.txt` ＋ `诊断.bat`／`check.ps1` 四项自检，支持 `--neutral-name` 换包名应对计设文件名禁忌；源码形态 `run.ps1`/`启动.bat` 去硬编码解释器并按 `py`→`python`→`python3` 探测，见 `docs/评委版使用说明.md`）
- [x] 竞赛演示脚本与预检（`docs/演示脚本.md`：5 分钟逐秒口播主线、3 分钟录屏分镜、400 输入拒绝/规则速览兜底/单站故障 partial 降级三类实测、非演示订阅与去重加餐、Top 10 救场与 16 张实拍图；`scripts/demo_rehearse.py` 演示前预检与候选池打分推荐，默认只在 `demo_mode=true` 下试跑；首屏默认示例同步为合肥实测词，随下一版 exe 生效）
- [x] Playwright 渲染引擎（`engine: playwright`，中国政府采购网已启用并实测过 WAF；exe 形态缺包自动降级为 warning）
- [x] Basic Auth 局域网形态（`docker-compose.auth.yml`＋`nginx-auth.conf`）＋容器镜像离线包（590.3MB，另附前端产物包，见`release/离线包说明.md`）
- [x] 详情页正文抽取（三层降级：站点选择器 → 常见命名 → 文本密度；只对新增且出文档的条目补抓，每站限 24 条、预算优先给列表摘要最短的条目，正文按 600 字截断入档且截断落在换行/句末边界；选择器失效时会退回外层容器，此时 `warnings` 提示「详情正文 N/M 条带站点元数据样板行」，用于尽早发现站点改版）
- [x] 时间窗落到抓取（提问里的时间拼进站点参数：合肥两站 `ggstartdate/ggenddate`、ccgp `start_time/end_time&timeType=6`；单站 20 条上限截断时 `notes` 明说，Word 头部附「数据覆盖」列出每站真实日期区间）
- [x] 日志落盘（exe 形态写同目录 `data/app.log`，2MB×3 滚动；`/api/health` 的 `log_file` 给出路径）
- [x] 读侧项目聚合（`app/pipeline/aggregate.py`：同一项目的多条公告并成一组，接口返回 `groups`、Word 同项目一条 Heading、前端一项目一行带阶段徽标；真库回测 293 条 → 228 组，32 个多条目组）
- [x] 项目编号归并与时间线变更标注（`project_no` 规则抽取并归一括号/横线/尾「号」，有编号优先按 `no:编号` 并组、无编号退回原标题规则，只动读侧归并不动指纹；多阶段组展示「最早招标/最新更正」时间线摘要、「延期」标签与阶段徽标旁「截止变更」，单组无多余标签，截止 chip 按最新公告截止显示；真站回测项目编号命中率 18/19）
- [x] 结果卡读侧筛选与排序（纯前端筛选片「仅招标中 / 有预算 / 7 天内截止」支持叠加，排序支持截止升序与预算从高到低/从低到高；不改原始 `result`，激活时提示「筛选显示 X/Y」与 KPI 口径说明，一键清空恢复原顺序；「仅关注」片预留钩子待第05轮可选 S13 星标落地联动；顺手把结果表 ≤640px 卡片化修掉存量窄屏横向溢出）
- [x] 意图排除词与阶段偏好（原话如「最近1个月合肥服务器采购，只要招标公告，排除中标、废标」「只要招标公告不要中标」解析出 `exclude_keywords` 与 `stage_filter`，默认空完全保持现状；在指纹判新之前按标题排除词与 `classify_stage` 阶段过滤，不占已见指纹、不改全局指纹归属；意图卡展示筛选条件与本轮筛除数；真站回测 19 条里筛除 10 条留下 9 条全是招标中且与对照组招标集合一致）
- [x] 输出成色（Word 关键信息从分号长文本改成「标签 | 值」两列浅底纹小表，只列抽到值的字段、无值不出空表；邮件正文改四列表（项目/预算/投标截止/采购人），缺字段补「—」且所有动态文本转义防破版；群消息每条由四行压成三行「截止｜预算｜日期·来源｜链接」）
- [x] 无模型规则速览（没配 LLM key 或模型调用失败时，按字段完整度取前 5 条摆关键字段，卡片与 Word 页均标明「规则整理（未使用模型）」、不含模型式理由与风险；一条字段都没抽到就不出卡，绝不冒充模型判断）
- [x] 历史补导出与筛选分页（最近运行可按原话/关键词/区域搜索、按状态过滤、上一页/下一页并显示 `共 N 条 · 第 x/y 页`；回看时若原始 Word 已被清理，下载入口改提示「原文档已不在产物目录」并可「重新导出」，照快照重出一份、不抓站不改指纹不推送）
- [x] 站点口径（`SiteConfig.placeholder` 标注占位站，`demo_login` 明确为登录态占位演示；health 暴露该字段，前端顶栏改按「已校准可用 = 启用且不需登录且非占位」计数，tooltip 分组列清已校准 / 默认停用 / 占位未接入 / 需登录未接）
- [x] 并发保护（同一时间只跑一轮：进行中再触发返回`409`，定时任务撞上则本轮跳过；实测 20 路并发 1×200+19×409，409 平均 14.3ms）
- [x] 入口区域一致性拦截（`SiteConfig.region` 与省市隶属相容判断；地域专属站不覆盖查询区域时返回 400，不抓站、不写指纹、不写命中统计；全国站兜底与显式指定站点均在 `notes` 明示口径）
- [x] 按查询命中统计 `query_stats`（独立表 `query_hit_stat`，`INSERT OR IGNORE` 累计命中；接口返回 `matched_now/query_total/fresh_global`，前端 KPI 下方展示灰条并注明全局指纹去重口径不变）
- [x] 规则意图词表外置与强校验（`config/intent_lexicon.yaml`：区域词、锚点、噪声词、排除词与阶段规则独立成 YAML，改词不改代码；Pydantic `extra="forbid"` 禁未知字段、正则编译检查、阶段名限定 7 个合法值，写错启动即给中文报错；首次运行自动复制到 exe 旁 `config/` 方便修改；随 PyInstaller `--add-data` 与 Docker 镜像打包）
- [x] WAF 动态质询自动恢复（JSON 接口返回 HTML 反爬质询页时，开启 `crawler.waf_auto_cookie` 后自动用无头 Chromium 过一次质询取 Cookie 重试一次；无浏览器或恢复失败返回明确中文失败原因并保留其余站 `partial`，不静默当 0 命中）
- [x] 配置路径环境变量 `BIDAGENT_CONFIG_PATH`（压测、多实例故障演练与公网隔离沙箱无需改默认 `config.yaml`）
- [x] 压测脚本与实测报告（`scripts/load_test.py` + `docs/压测报告-2026-12-30.md`：本地受控 80ms 模拟站 20 轮满负荷 20/20 成功、错误率 0.0%、折算吞吐 1846.2 轮/小时；20 路并发闸门 409 均时 14.3ms；冷启动 1.83s；落盘 docx 23/23 有效）
- [x] 公网一键沙箱隧道（`scripts/pub_tunnel.py`：免 Docker 拉起独立 `demo_mode=True` 沙箱子进程 + 口令 Cookie 白名单反代 + 单 IP/全局滑动窗口限流，默认走 localtunnel 免注册出 HTTPS 链接，支持 cloudflared；自动公网黑盒验证；2026-12-30 实测公网跑通主线 `最近3个月的合肥云平台采购` 并下载 Word）
- [x] Word 成色（标题分级可进导航窗格、原文链接可点击、文件名带秒防覆盖、正文不再被强加句号）
- [x] 提示三档（结果不完整 / 功能降级 / 中性说明，接口分字段返回、界面分色）
- [x] 运行状态留痕（`run_history` 增 `status`/`error`：`ok`/`partial`/`failed`/`skipped`，老库启动时幂等补列；`/api/health` 暴露 `last_run` 与 `consecutive_failures`；界面在失败/部分/跳过时给一行说明；连续 3 次失败经推送通道破一次「免打扰」——「今天没有公告」和「三个站全挂」不再同形）
- [x] 容器加固（非 root 运行、healthcheck、`/api` 反代超时 300s）
- [x] 界面信息密度（列表默认 12 行＋「展开全部」、来源短名固定宽、日期不折行、零信息量图表降级成一行、空态收一行、KPI「—」语义）
- [x] 工程化（`npm run typecheck` 覆盖 `.vue`、GitHub Actions 跑单测与构建、推 tag 时自动核对版号一致性、推 tag 时在 windows-latest 重建 exe 并附校验和写 Release 草稿）
- [ ] 登录态站点真接入（`demo_login` 为占位域名并在 `config.yaml` 标 `placeholder: true`，只演示对 `needs_login` 的处理；经核查"至少1个登录站点"出自方案稿自设指标，非赛题硬性要求，按可选增强处理，见`docs/进度与选型.md`第六节）

明确边界：默认仅绑 127.0.0.1 回环地址；正式模式无鉴权、单用户定位（同一时间只跑一轮），**不支持多人账号权限隔离（多人账本分区方案 D4 已明确驳回）**。切勿将正式实例裸暴露公网；给评委提供公网入口请使用隔离沙箱形态 `scripts/pub_tunnel.py` 或 Docker 形态 `scripts/pub_demo.py`（每轮独立临时账本、强制免推送、口令白名单与限流），局域网访问可启用 Basic Auth 叠加层。

## 抓取边界与礼貌

这个项目会去别人的网站上取数据，所以把「抓什么、不抓什么、抓多快」写清楚，比堆功能重要。

**目标站点**：默认只开三个——中国政府采购网（`ccgp`）、合肥公共资源交易中心工程建设与政府采购（`hefei_gc`／`hefei_cg`）。`ggzy`（全国公共资源交易平台）默认关闭，需要时在 `config/config.yaml` 里手动启用。

**robots.txt**：上述两站的 `/robots.txt` 在 2026-12-11 实测均返回 404，即站点未公开声明爬虫规则。项目据此只抓**公开可匿名访问**的列表页与详情页，不越过任何登录墙。

**明确不做**：

- 不绕过登录、不识别或破解验证码、不伪造 Cookie 与 Referer 以外的身份信息；
- 不抓采购人联系人与个人手机号（列表页里混着这类字段，抽取时只取公告正文）；
- 不做全站镜像，不做超出提问时间窗的历史全量回溯；
- 不在被拒绝后反复重试——403 与 WAF 拦截记为「站点失败」，交给界面提示，不硬撞。

**限速与用量**（`config/config.yaml` 的 `crawler` 段）：

| 项 | 默认值 | 说明 |
| --- | --- | --- |
| `max_pages` | 2 | 每站每轮最多翻 2 页列表 |
| `max_items_per_site` | 20 | 每站每轮最多取 20 条，撞上限会在 `notes` 里说明 |
| `detail_max_per_site` | 24 | 详情页补抓上限，只对新增条目做 |
| `detail_delay_seconds` | 0.25 | 详情请求之间的间隔 |
| `detail_site_budget_seconds` | 45 | 单站详情补抓总时间预算（秒），超预算停止剩余补抓并写中性提示 |
| `timeout_seconds` | 20（ccgp 15） | 单请求超时 |

全部请求**串行**，没有并发抓取。按默认配置跑一轮，对单个站点的请求量是个位到二十几条量级。

**UA**：固定为 Chrome/122，与普通浏览器一致——伪装 UA 只是为了不被 WAF 误判成脚本流量，不是为了隐藏身份。若你维护的站点不希望被访问，把该站 `enabled` 改成 `false` 即可。

**停止抓取**：容器形态 `docker compose -f deploy/docker-compose.yml down`；本地或 exe 直接关进程；定时任务在界面「定时任务」里逐条删除。

**数据去向**：抓到的内容只落本机 `data/`（指纹库）与 `output/`（Word 文档），不上传任何第三方服务；接了模型摘要时，只有标题与摘要片段会发给你自己配置的模型接口。

## 数据与留存

存储用的是 **SQLite**（Python 标准库自带，没有独立的数据库服务进程）：整个库就是一个文件 `data/bidagent.db`，里面四张表——`bid_fingerprint`（指纹库）、`bid_job`（定时任务，含暂停态与订阅推送通道 `push_channels`）、`run_history`（运行历史与最近 100 轮结果快照）、`deadline_reminder_log`（截止提醒去重账本）。不需要装 MySQL／PostgreSQL，也不需要连库账号。

运行一阵之后本机只会多三样东西，规则写清楚，免得靠猜：

| 位置 | 内容 | 规则 | 怎么处理 |
| --- | --- | --- | --- |
| `output/*.docx` | 每次运行生成的 Word 文档 | 建议保留 30 天，超出可删（文件本身就是全部信息，删了不影响去重） | `python scripts\housekeeping.py` 只列出超期文档；加 `--output-days 30 --apply` 才真删 |
| `data/bidagent.db` | 运行历史、定时任务、指纹库 | 用 sqlite3 在线备份接口做一致性快照，`data/backups/` 默认留最近 7 份 | `python scripts\housekeeping.py --backup` |
| `data/bid_fingerprint` 表 | 「这条公告推过没有」的账本 | **不自动清理**：每条几十字节（293 条约 20KB），删掉会把旧公告当新增再推一遍 | 真要重来，界面「指纹库」有清空按钮（`/api/fingerprints/clear`） |

`scripts\housekeeping.py` 默认只体检、不删除；`--apply` 只在明确传参时才动手。除输出文档（默认 30 天）外，还支持按 `--reminder-days 90` 清理超期截止提醒账本行、按 `--history-days 180` 清理超期**且无快照**的历史计数行（`result_json` 非空的快照行保留）。`bid_fingerprint` 指纹表永不自动清理（脚本前后核对条数不变）。备份与清理都只碰本机 `data/`、`output/`，不联网。

演示前想确认站点还能不能抓，可手动跑 `python scripts/check_sites.py`（只抓每启用站第 1 页列表与最多 2 条详情，输出可达性、正文长度中位数与 5 个关键字段命中率表格；纯内存不碰指纹库不推送；可用 `--site hefei_gc` 指定站点）。所有受检站全挂时退出码为 1，部分异常退出码为 0 但末尾列出异常站点名。刻意不进 CI，避免外网波动卡住流水线。

## 开发与测试

```powershell
# 后端单测（项数以 pytest 实际收集为准，全程假客户端：不启浏览器、不碰外网）
.venv\Scripts\python.exe -m pytest tests -q

# 前端类型检查（含 .vue）与构建
cd frontend; npm run typecheck; npm run build

# 版号自洽：app/__init__.py 是唯一来源，改完再核对 README / 离线包说明 / tag
python scripts\check_version.py --ref refs/tags/v1.7.2
python scripts\bump_version.py 1.4.2      # 一处改版号，对外落点跟着走
```

CI（`.github/workflows/ci.yml`）在每次推送与 PR 上跑「后端单测 + 前端 typecheck/build」，推 `v*` tag 时额外跑版号一致性，并在 `windows-latest` 上从同一提交重建 `AI-Bid-Agent.exe`（`scripts/build_exe.ps1`），产物连同 `SHA256SUMS.txt` 作为 artifact 上传（保留 30 天），同时自动建一份 Release 草稿挂上这两个附件——镜像包与前端产物包体量大，仍手工上传后发布。`workflow_dispatch` 可手动跑一遍 exe job 验证脚本没坏。

## License

本项目以 Apache License 2.0 开源，详见 [`LICENSE`](LICENSE)。依赖组件均为宽松许可或带分发例外条款。

## Code signing policy

- 当前 Release 附带的 `AI-Bid-Agent.exe` 未做 Authenticode 签名；
- 签名计划：拟通过 SignPath Foundation 开源项目免费签名计划完成签名；
- 发布二进制与 Tag 一一对应：推 tag 时由 CI 在 `windows-latest` 上从同一提交构建并附 `SHA256SUMS.txt`；本地也可用 `scripts\build_exe.ps1` 重建。下载后请核对 Release 页附带的 SHA-256 哈希。
