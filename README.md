# 豆瓣楼主发言追踪（douban-tracker）



基于 **Cloudflare Worker（qdii-dispatch）+ Pages** 的豆瓣楼主发言自动追踪工具。**工作日北京时间 11:00/20:00、周末 20:00** 自动触发（GitHub Actions 手动触发亦可即时运行），抓取楼主发言 → LLM 研判 → 生成结构化每日简报 → 推送至仓库并发布 Pages 看板。



> 借鉴 [`homjanon/xueqiu-tracker`](https://github.com/homjanon/xueqiu-tracker) 的 state 增量游标 / latest.json 双结构 / 三级 LLM 后端架构，并补回其已删除的「持仓入库」+「昵称映射」能力。



## 🔀 双模式抓取（重点）



本工具支持**两种抓取源**，通过 `SCRAPE_MODE` 一个变量切换，**代码零改动**：



| 模式 | `SCRAPE_MODE` | 抓取源 | 机制 | 状态 |
|------|---------------|--------|------|------|
| 用户主页广播（新） | `topic` | `DOUBAN_USER_STATUSES_URL`（主页 `…/statuses`） | 主页第一条广播(豆瓣话题) → rexxar API 拉评论 → 按作者 uid 过滤（只看作者） | ✅ 默认开启 |
| 小组话题（旧） | `group` | `DOUBAN_GROUP_URLS`（小组页） | 小组最新帖 → `?author=1` → 解析 `reply-doc`（静态 HTML） | 保留 / 休眠 |



### 如何切换



- **当前默认 `topic`（新模式开启、旧模式休眠）**——旧模式代码完整保留，只是不被调用。

- **切回旧小组模式（关闭新模式）**：

  1. 设环境变量 / Secret `SCRAPE_MODE=group`；

  2. 填 `DOUBAN_GROUP_URLS`（小组 URL，多组逗号分隔，恢复原值）；

  3. 重新运行即可——`scrape_user()` 按 `SCRAPE_MODE` 自动分派，无需改任何代码。

- **再切回新模式**：`SCRAPE_MODE=topic` + `DOUBAN_USER_STATUSES_URL` 指向主页广播页（`DOUBAN_GROUP_URLS` 留空也无妨）。

- 两模式共用 `DOUBAN_TARGET_USER`（楼主昵称）与 `DOUBAN_COOKIE`。



> 一句话：**切换 = 改 `SCRAPE_MODE` 一个值 + 对应填写 `DOUBAN_GROUP_URLS` / `DOUBAN_USER_STATUSES_URL`**。



### 新模式技术说明（豆瓣话题）



- 主页 `…/statuses` 里的"广播"实为**豆瓣话题(topic)** 动态，每条带 `data-aid`(话题 id) 与 `data-uid`(作者 uid)。

- 话题评论是 **AJAX 动态加载**，静态 HTML 无 `reply-doc`；真实接口为

  `https://m.douban.com/rexxar/api/v2/group/topic/{aid}/comments`（路径含 `group/topic`，非 `topic`）。

- "只看作者"的服务端参数（`user_id=` / `only_author=`）**不生效**，需在客户端按作者 `uid` 过滤。

- 请求需移动端 `User-Agent` + `Cookie` + `Referer` + `Accept: application/json`。

- 新模式**不做当日过滤**：每日只取"最新一条广播"下作者的全部发言（该用户每天发新广播，话题换新后自然切换）。

- **评论分页稳健性**：rexxar 的 `count` 参数服务端常截断（每页仅回 20–50 条而非 100）；翻页以"接口实际返回量"推进（`start += len(comments)`），遇空页即停，并设 `MAX_PAGES=200` 安全上限防死循环，**确保抓全该广播全部作者发言**（实测单广播 192 条、07:53→13:29 连续无漏）。



## 报告结构（6 大板块骨架）



Actions 每日产出的 `reports/YYYY-MM-DD.md` 与 Pages 看板（`docs/index.html`）遵循 **6 大板块骨架**，每日只需把抓取到的内容填入对应板块：



| # | 板块 | 数据来源 | 呈现方式 |
|---|------|---------|---------|
| ① | 📊 持仓追踪 | `state.json` 的 `positions`（权益持仓） | 5 列 Markdown/HTML 表格（标的/状态/类型/现价/提及） |
| ② | 🌅 今日总览 | LLM 单次调用产出 5 子板块 | 市场背景/今日操作/今日议题/看好方向/风险提示 |
| ③ | 📊 本次结果 | 运行时统计 | 今日发言数 + 累计存档数 |
| ④ | 📝 发言聚合 | 当日发言按标签聚类（>50 条做聚合，否则逐条） | 子板块 + 占比 |
| ⑤ | 🧠 投资风格分析 | `investor_profile.json`（4 维度 + 综合评估） | 表格 + 段落 |
| ⑥ | 🏷️ 昵称映射表 | `nickname_rules.json`（规则）+ `state.json`（映射） | 规则三列表格 + 映射表（**默认折叠**，点「展开（N）」显示全部） |



## 关键设计



### 持仓自动回写（带严格阀门）

`apply_position_updates` 复用「今日操作」板块，按 emoji 自动维护 `state.json` 的持仓：

- ✅ 买入/加仓 → 新增或更新；⏭️ 持有 → 仅更新动态；❌ 卖出 → 第一天标"卖出"保留痕迹、次日确认卖出再移出

- **阀门**：仅当发言命中已知持仓/昵称或符合代码格式才允许新增（拒绝"观察策略"等策略词）

- **成本阈值**：仅当发言明确提及价格且持仓原值为"暂无"时才写入，不编造、不覆盖已有值

- **字段提纯**：每次运行对 `cost_price` / `last_note` 自动归一（成本 → `约xx元`/`约xx-x元`/`约x万元`；动态 → 截断/清空分析腔）



> 无法确认的「新持仓/新昵称」才进 `latest.json` 的 `pending_positions` / `pending_nicknames`（建议区），待你人工确认后提交才生效。



### 投资风格画像全自动增量更新

`update_investor_profile` 复用「今日总览」内容，对 `investor_profile.json` 做增量修订：仅当今日发言确有新依据时才修订对应维度，无变化不强行重写；单维度修订建议 ≤300 字。

**`evolution` 同日幂等（2026-09-21 修复）**：`evolution` 字段原为**无条件追加**，同日多次触发（手动重跑 + 定时叠加）时会把同一日期重复累积——实测 **07-20 重复 9 次、07-19 重复 7 次、09-07 重复 5 次**，字段膨胀至 132 行 / 5121 字。现改为**末行已是今日记录则原地替换**，语义为「记录该日期最终的更新情况」。

> 画像的**跨天演化**（各维度改了多少、长度如何变化）由 `detect_profile_drift` 观测，详见上方「画像演化观测」章节。

**⚠️ 画像写入边界（2026-09-11 起，重要）**：画像只记录**稳定特质**——投资理念、风格偏好、风险态度、交易习惯、心理特质。

**禁止**将行情/阶段/资金流向类**时效性判断**写入画像（如「市场处于X阶段」「资金转向X」「X板块将轮动」「慢牛」等）。这类内容只属于当日报告，一旦写入画像就会被永久继承，造成"市场背景连续复读同一句"的污染（详见下方事故记录）。

> **事故记录（2026-09-11 修复）**：**「市场背景」曾连续 11 个报告日复读同一句**「市场处于拔网线后的情绪恢复阶段」。
>
> 溯源：8/25–8/27 楼主真实在讲"拔网线三天规律"，LLM 总结**正确**；该句被写入画像后，8/28 起楼主不再提及，但画像仍在 system prompt 中，LLM 便持续照抄，且 `new_text` 规则（"整合历史要点+今日新增"）又把它写回画像——**形成只增不减、无法自净的闭环**（污染期 8/28–9/11 共 11 天）。
>
> 根因：画像被当作"事实源"而非"风格背景"，且缺乏时效判断与内容类型限制。
>
> 修复：① 画像降级为「仅供理解表达习惯」并显式禁止引用到各字段；② `market_background` 增加硬约束（须引 ≥2 条今日原话，不足时如实写"今日发言未涉及整体市场判断"）；③ 修正 `new_text` 规则，禁止阶段类判断入画像；④ 输入放开截断（原 `posts[:40]` 仅覆盖 20% 发言）；⑤ 新增 `_detect_profile_leak` 污染护栏；⑥ 清理存量画像脏数据。详见 `analyzer.py` 相关注释。

### 污染护栏（`_detect_profile_leak`）

`build_daily_overview` 返回前会检测五个子板块是否与画像存在 **≥12 字连续重合**（用最长公共子串匹配，可捕捉"画像写『认为X』、产出写『X』"这类少字差异的复述）。

命中时：控制台打印 `⚠️ [污染预警]`，并写入 `data/latest.json` 的 `overview_warnings`（数组），看板「今日总览」卡片内会显示黄色预警框，便于及时发现复读回潮。

> 正常状态下 `overview_warnings` 为空数组。频繁出现预警说明画像又混入了时效判断，需检查并清理 `investor_profile.json`。

### 画像演化观测（`detect_profile_drift`，2026-09-21 起）

`investor_history.json` 自建立起**「只写不读」**——每日快照一直在追加归档，却从未被任何代码消费。本函数首次把它读起来，输出画像的逐日演化指标，落库到 `latest.json` 的 **`profile_drift`** 字段。

**纯 Python 计算，不调 LLM、不消耗额度、不阻断主流程。** 窗口默认 7 天，可用环境变量 `PROFILE_DRIFT_DAYS` 覆盖。

输出结构：

```json
{
  "window": ["09-15", "09-16", ...],        // 参与计算的日期窗口（MM-DD）
  "dims": {
    "心理特质": {
      "avg_sim": 0.699,                      // 相邻日平均相似度（1=完全没动）
      "changed_days": 2,                     // 显著调整天数（相似度 < 0.95）
      "samples": 6,                          // 相邻日对数
      "len_min": 40, "len_max": 144, "len_ratio": 3.6
    }
  },
  "summary": "近 7 天：心理特质 2 次显著调整（40~144 字）；…"
}
```

**⚠️ 设计定调：只观测，不告警。**

初版曾按「长度波动 ≥3 倍」判为异常并打印告警，**经真实数据 + git 历史复核后证明该判据不成立**，故已移除 `alert` / `unstable` 字段，`summary` 改为中性陈述：

- 32 天窗口的 9.9 倍波动绝大部分来自 **07 月「5 维 → 4 维」维度重构期**的残留；收窄到 5 天窗口即降至 1.5 倍，**剔除 09-19 单点后全部 ≤2.0 倍**；
- 09-19 的一次改写经 git patch 核对，是「把冗余描述压缩为精炼表述」的**正常优化**（commit 记录 `+4/-4`），改写后文本质量实际更高；
- 即：画像本就是**「重写式修订」模式**而非「增量修订」，**长度变化不等于故障**。

> **与污染护栏的分工（重要）**：
> · `_detect_profile_leak` 管 **【污染】**——单日产出是否复述画像，**需告警**（已有）；
> · `detect_profile_drift` 管 **【漂移】**——画像自身如何跨天演化，**只记录**。
> 两者互补守卫同一份画像数据，一个管对错、一个管观测。

### LLM 输入范围（2026-09-11 起）

`analyzer._posts_to_text` 统一拼装喂给 LLM 的发言文本：

- **全量输入**：不再做 `posts[:40]` 条数截断（实测单日 195 条仅 7475 字，主流模型上下文完全容得下），提升信息覆盖率并减少 LLM 因信息不足而"向画像借内容"的倾向
- **剥离图片 Markdown**：`![图片](data/images/...)` 本地路径对 LLM 无信息量，一律去除
- **跳过极短回复**：<4 字的纯表情/单词回复（如 `🤣🤣🤣`）不参与
- **兜底上限 20000 字**：仅防极端发言爆炸日撑爆上下文
- **纯文本研判**：LLM 不读图（图片仅供网页展示），`image_context` 死分支已删除



### LLM 四级后端（SenseNova 6.9 Flash 抢一级 + 6.8 Flash Lite 回落 + Agnes 3.0 + Gemini 3 Flash 兜底）

按顺序尝试，首个有 key 且成功即生效；**每日 3 次 LLM 调用**（摘要 / 持仓昵称研判 / 今日总览+画像修订合并，2026-08-20 优化，原先 4 次）：

1. **商汤 SenseNova 6.9 Flash** `sensenova-6.9-flash`（复用 `SENSENOVA_API_KEY`，商汤平台，一级；`reasoning_effort=low` + `max_tokens=12000`；带 `retry=2` 指数退避，见下方 2026-12-23 变更记录）

2. **商汤 SenseNova 6.8 Flash Lite** `sensenova-6.8-flash-lite`（**同 Key、同端点，仅模型 ID 不同**，一级被限流/失败时在此住下，不再外溢到第三方；同日实测同参数 200）

3. **Agnes AI** `agnes-3.0-flash`（免费多模态，三级）

4. **Google Gemini 3 Flash** `gemini-3-flash-preview`（`GEMINI_API_KEY`，免费，1500 RPD 独立配额桶，兜底）

   > ⚠️ 模型名**必须带 `-preview` 后缀**：实测无后缀 `gemini-3-flash` 会返回 **404**（2026-09-16 news-feed 仓验证）。



> **调用次数与稳定性（2026-08-20 优化）**：`analyzer.call_multi` 加 90s 总时限（后端全挂快速降级，不再逐后端叠加超时）；画像更新并入「今日总览」一次调用（`profile_updates` 字段），不再单独调 LLM。

> **模型链变更记录（2026-09-17）**：
> - **① 层**：`glm-4.5-air` → **`glm-4.7`**。动因：智谱官方文档明确「**GLM-4.5、GLM-4.5-X 模型即将下线**，建议选择最新旗舰文本模型 GLM-4.7」。接入参数完全兼容（Base URL / endpoint / `messages` / `thinking.type` 写法均不变），仅模型名变更。上下文由 128K 提升至 200K、最大输出由 96K 提升至 128K。
> - **③ 层**：`agnes-2.0-flash` → **`agnes-3.0-flash`**。动因：Agnes 官方已将 2.0 标记「已废弃」，2.5 为官方指定继任者（仅改模型名）。
> - **④ 层**：NVIDIA `z-ai/glm-5.2` → **Google `gemini-3-flash-preview`**。动因：NVIDIA 位近一个月不稳定且 429 限流频发（详见下条），改用已在 news-feed 验证稳定的 Gemini 3 Flash。
> - **顺带清理**：随 NVIDIA 位移除，其专用的 `PRIMARY_BASE_URL` / `PRIMARY_MODEL` / `PRIMARY_TIMEOUT` 环境变量一并删除，不留孤儿变量（避免「配了不生效」的困惑）。
>

> **模型链变更记录（2026-10-01）—— 后端链由四级精简为三级**：
>
> **变更后拓扑**：`deepseek-v4-flash`（① 一级）→ `agnes-3.0-flash`（② 二级）→ `gemini-3-flash-preview`（③ 兜底）
>
> - **移除①层智谱 GLM-4.7**（`zhipu-glm-4.7` / `ZHIPU_API_KEY`），原②③④层**整块上移**为①一级 / ②二级 / ③兜底。动因：不再使用智谱模型。
>   上移各层的 `base_url` / `model` / `timeout` / `max_tokens` / `extra`（商汤的 `reasoning_effort=low`）**参数原样保留**，未改动任何一项。
> - **同步清理**（不留孤儿配置）：
>   · `config.py` —— 删除智谱后端块；头部 docstring 与段标题注释更新为三级；
>   · `.env.example` —— 删除 `ZHIPU_API_KEY` / `ZHIPU_BASE_URL` / `ZHIPU_MODEL` 三行；标题「四级」→「三级」；
>   · `analyzer.py` —— 头部 docstring 后端链更新，「四级后端」→「三级后端」；`max_tokens`/`extra` 注释去掉「智谱关思考」举例；
>   · `README.md` —— 本章节标题与列表 4 条 → 3 条；环境变量表移除 `ZHIPU_API_KEY` 行并按新层级重排；`export` 示例行与 `llm_backend` 举例同步。
> - **有意保留（非配置，属故障溯源）**：`tracker.py` 中 `_normalize_md_table` / `_normalize_md_list` 的 glm-4.7 背景注释、`config.py` Gemini 块的「顶替 NVIDIA GLM-5.2」注记、本文件 2026-09-17 的变更记录与表格渲染故障段落。
>   保留理由：这些文字解释「为何存在这段防御代码」，删除会丢失根因上下文。**活跃配置中的 GLM 引用已清零**（`BACKENDS` 区块 0 处）。
> - ⚠️ **待人工处理**：GitHub Secrets 中的 `ZHIPU_API_KEY` 建议删除（代码已不读取；同批残留还有 `NVIDIA_API_KEY`、`IMA_API_KEY`、`IMA_CLIENT_ID`）。
> - **验证**：`py_compile` 通过；`BACKENDS` 3 项、顺序正确；降级链路 11 项冒烟测试全过（各级成功 / 逐级降级 / 全挂返回 None + `llm_backend` 留痕）；端点探测 DeepSeek 与 Agnes 均返回 401（端点正确，仅缺授权）。

> **模型链变更记录（2026-10-20）—— 一级后端 DeepSeek V4 Flash → DeepSeek V4.1 Flash**：
>
> **变更后拓扑**：`deepseek-flash`（① 一级）→ `agnes-3.0-flash`（② 二级）→ `gemini-3-flash-preview`（③ 兜底）
>
> - **Model ID 关键坑**：新模型 ID 是 **`deepseek-flash`**（**不带版本号**），不是 `deepseek-v4.1-flash`。商汤官方文档模型表与模型卡 `model_id:` 两处均为 `deepseek-flash` ↔「DeepSeek V4.1 Flash」；旧版「DeepSeek V4 Flash」（版本 0731 正式版，ID `deepseek-v4-flash`）在文档里与新版**并列在同一张模型表中**。这意味着按直觉填 `deepseek-v4-flash` 不会报错、只会**静默继续跑旧模型**，因此改动后务必以 `latest.json` 的 `llm_backend` 核对实际生效方。
> - **接入参数零改动**：`base_url` `https://token.sensenova.cn/v1`、`/chat/completions` 端点、`SENSENOVA_API_KEY` 鉴权（官方文档：与 OpenAI 兼容 / Anthropic / Responses 接口共用同一 Key）、`reasoning_effort=low`、`max_tokens=12000` 全部原样保留。**这两项已逐条核对过 V4.1 模型卡的参数表**（不是套用 V4 的说明）：`reasoning_effort` 原生档位为 `none`/`low`/`high`/`max`（默认 `high`，`medium`/`xhigh` 兼容映射到 `high`），`low` 是原生值、合法；`max_tokens` 取值区间 `[1, 393216]`、默认 `131072`，`12000` 在区间内，且高于官方「思考模式建议 ≥ 4096」的下限（思考内容与最终输出**共用**这一份额度，思维链超长会先截断思考过程）。对照组：V4 Flash 卡的 `max_tokens` 默认是 64K、档位含 `medium`，两节文字确有差异，故不能互抄。
> - ⚠️ **思考模式下 `temperature` 不生效（本次核对新发现，两代模型一致，非回归）**：V4.1 参数表明确「思考模式下 `temperature`、`presence_penalty`、`frequency_penalty` 不生效，传入不会报错」，V4 Flash 一节同句。`analyzer._post` 里统一带的 `temperature=0.3` 在 `reasoning_effort=low`（思考仍开启）时**是个空转参数**，研判输出的确定性实际由 `reasoning_effort` 决定。为兼容多家后端（Agnes/Gemini 无思考档）该写法**有意保留、不报错**，但别误以为调它能改变输出稳定性。
> - **保留决定的前提**：上述参数合法性来自官方文档核对；`low` + `12000` 在 **V4.1 上尚无本仓实测**（历史 12s→2.6s 那组数据是 V4 Flash 跑的）。若首轮 CI 出现「`llm_backend` 为 `deepseek-flash` 但 5 区块解析失败/内容偏短」，优先怀疑 12000 被思考链挤占，把 `max_tokens` 上调（区间上限 393216，余量充足）即可，无需换模型。
> - **新模型能力增量（本仓暂未使用）**：552B MoE、上下文最高 1M tokens、支持图片输入、`response_format` 在 `json_object` 之外还支持 `json_schema`。本仓仍走纯文本研判 + 现有 JSON 提取路径，未启用多模态与 `json_schema`。
> - **同步范围**：`config.py`（一级后端块 `name`/`model` 默认值 + 头部 docstring + 段标题）、`.env.example`、`analyzer.py` 头部 docstring、本文件（章节标题 / 后端列表 / Secrets 表 / `llm_backend` 举例）。环境变量名 `DEEPSEEK_MODEL` **未改**（仍是一级后端的模型名开关）；CI workflow 只注入 `SENSENOVA_API_KEY`、不设 `DEEPSEEK_MODEL`，故模型名由 `config.py` 默认值生效，无需改 Secrets。
> - **历史记录保持原样**：上方 2026-09-17 / 2026-10-01 两条记录及 `tracker.py`、`config.py` 中的历史注记里的 `deepseek-v4-flash` 属故障溯源留痕，不改写。
> - ⚠️ **验证状态（诚实记录）**：
>   · 已通过：`py_compile`（config / analyzer / tracker / scraper）；`import config` 断言 `BACKENDS` 仍 3 项、顺序为 `deepseek-flash` → `agnes-3.0-flash` → `gemini-3-flash-preview`，一级的 `extra={"reasoning_effort":"low"}`、`max_tokens=12000`、`base_url` 均未变。
>   · **未通过验证的部分**：**尚未做带真实 Key 的调用**。以 `Bearer sk-invalid-probe` 匿名 POST `/v1/chat/completions` 时，`deepseek-flash`、`deepseek-v4-flash`、以及故意编造的 `nonexistent-model-xyz` **三者返回完全一致**（HTTP 401 `{"error":{"code":16,"message":"Forbidden"}}`）——商汤侧**鉴权先于模型名校验**，故无 Key 时既探不通、也无法反证该 ID 是否被放行。端点连通性本身已确认。
>   · 首次 CI 运行后请核对 `data/latest.json` 的 `llm_backend`：为 `deepseek-flash` 即新模型已生效；若显示 `deepseek-v4-flash` 说明 Key 侧仍在跑旧 ID（需查 Secrets 是否覆盖了 `DEEPSEEK_MODEL`）；若降级为 `agnes-3.0-flash`/`gemini-3-flash`，说明新 ID 未被该 Key 放行，此时回退只需把 `config.py` 的 model/name 改回 `deepseek-v4-flash`。

> **模型链变更记录（2026-10-20 同日第二次）—— V4.1 Flash 抢不到，后端链扩为四级**：
>
> **变更后拓扑**：`deepseek-flash`（① 一级，`retry=2`）→ `deepseek-v4-flash`（② 同平台回落）→ `agnes-3.0-flash`（③ 三级）→ `gemini-3-flash-preview`（④ 兜底）
>
> - **触发事件**：当天首次手动触发 Actions（run `39431785927`，13:38 UTC）后，日志出现 3 条 `[analyzer] deepseek-flash 调用失败: 429 Client Error: Too Many Requests`，3 次调用**全部**落到 `agnes-3.0-flash`。任务状态仍是 `success`（降级链路按设计工作），但**主力模型被悄悄换掉了** —— 这正是 `llm_backend` 字段存在的意义。
> - **根因（用真实 Key 现场复现，非猜测）**：
>
>   | 模型 ID | 同一时刻实测结果 | 结论 |
>   |---|---|---|
>   | `deepseek-flash` | 8 次仅 1 次 200，其余 `429`，错误码分别为 `RateLimitExceeded.EndpointRPMExceeded`、`RateLimitExceeded.EndpointTPMExceeded`、`quota_exceeded_error: rps exhausted` | **新模型的全局共享速率池被打满**（0.25s 内即返回，与请求体大小无关） |
>   | `deepseek-v4-flash` | 3/3 全 200（同 Key、同端点、同参数） | 排除 Key 失效、参数非法、网络问题 |
>   | `sensenova-6.8-flash-lite` / `glm-5.2` | 均 200 | 排除账户整体权限 |
>   | `deepseek-v4.1-flash` | `403 model is not available in the current token plan` | 该 ID 存在但不在套餐内；**V4.1 的正式 ID 确为 `deepseek-flash`**（`GET /v1/models` 权限列表同时列出 `deepseek-flash` 与 `deepseek-v4.1-flash`，印证官方文档） |
>
>   即：**不是代码或参数问题**。`reasoning_effort=low` + `max_tokens=12000` 在两个商汤 DeepSeek 上都被验证可用（上一节已核对文档参数表）。
> - **处置（方案：抢一次 + 回落旧模型）**：
>   · `config.py` 新增② `deepseek-v4-flash` 后端块，与①共用 `SENSENOVA_API_KEY` / `SENSENOVA_BASE_URL`，模型名走新环境变量 `DEEPSEEK_LEGACY_MODEL`（默认 `deepseek-v4-flash`，**无需配 Secret**）；
>   · ①增加 `"retry": 2`，`analyzer._post` 支持该字段：仅对 **429/502/503** 按 `_RETRY_DELAYS=[1.5s, 4s]` 指数退避重试（官方文档错误表本身建议「速率/额度超限，指数退避重试」）；其余后端 `retry` 缺省为 0，**行为与改动前完全一致**；
>   · 净效果：抢到 V4.1 就用新模型，抢不到仍留在商汤同代旧模型，不再外溢到 Agnes/Gemini；最坏情况额外耗时 ≈5.5s/次调用，远低于 `call_multi` 的 90s 总时限。
> - **顺带记录两处文档与实测不一致**（本仓不受影响，仅备查）：`GET /v1/models` 元数据显示 `deepseek-flash` 的 `input_modalities` 仅 `["text"]`、`max_output_length` 为 65536，而模型卡文字称「支持图片输入」「`max_tokens` 上限 393216」。本仓是纯文本研判、且只用到 12000，两个口径都容得下。
> - **验证（已做，含真实调用）**：
>   · 离线桩测 17 项全过：429→429→200 恰好发 3 次请求、内置退避为 `1.5s / 4.0s`、重试请求体不变；三次全 429 只发 3 次即返回 `None` 交给下一级；**`retry` 缺省的②③④ 后端 429 时只发 1 次、零 sleep（行为与改动前一致）**；401 不触发重试；502 可重试；`call_multi` 逐级降级后 `llm_backend` 正确留痕为二级。注：**不读 `Retry-After` 响应头**，固定用内置延迟（当前实现如此，若日后要做尊重服务端 Retry-After 需另行改动）。
>   · **真实 Key 端到端 3 次调用**（与 CI 相同的 3 次调用节奏）：第 1 次 `deepseek-flash` 连续 429、退避用尽后由 `deepseek-v4-flash` 兜住（总耗时 8.0s）；第 2、3 次 `deepseek-flash` 直接命中（1.3s / 1.4s）。**3 次里 2 次用上新模型、0 次外溢到 Agnes/Gemini** —— 对比改动前"3 次全部 429 后全落 Agnes"，退避重试确实提高了抢中率。
>   · 单次抢中率仍偏低（本次 2/3、前节采样 1/8），说明该模型限流是**全局池、随时段波动**；若日后连续多日 `llm_backend` 都是 `deepseek-v4-flash`，说明新模型持续抢不到，可把①②顺序对调（改 `config.py` 里两个块的位置即可，不必动代码）。
>   · `py_compile` 通过；`import config` 断言 `BACKENDS` 4 项、顺序、`retry` 字段与①②共用 Key/端点均正确。

> **模型链变更记录（2026-12-23）—— 商汤平台换代为 SenseNova：V4.1 Flash → 6.9 Flash、V4 Flash → 6.8 Flash Lite**：
>
> **变更后拓扑**：`sensenova-6.9-flash`（① 一级，`retry=2`）→ `sensenova-6.8-flash-lite`（② 二级，同平台回落）→ `agnes-3.0-flash`（③ 三级）→ `gemini-3-flash-preview`（④ 兜底）
>
> - **改了什么**：① `deepseek-flash` → **`sensenova-6.9-flash`**；② `deepseek-v4-flash` → **`sensenova-6.8-flash-lite`**。两者仍在同一商汤端点、同一 `SENSENOVA_API_KEY`，只是模型 ID（与 `name`）不同；`reasoning_effort=low`、`max_tokens=12000`、`temperature=0.3`、`retry=2`（仅①）原样保留。
> - **Model ID 实测核对**：`GET /v1/models` 当前返回 7 个：`sensenova-6.9-flash`、`sensenova-6.8-flash-lite`、`sensenova-6.8-flash`、`sensenova-u1.6-lite`、`kimi-k3`、`glm-5.3`、`deepseek-flash`（旧 ID 仍在表内，填错不会报错、只会静默跑旧模型 —— 同 10-20 的坑，改完务必看 `llm_backend`）。
> - **真实 Key 实测（2026-12-23，与仓库同参数 `reasoning_effort=low` + `max_tokens=12000` + `temperature=0.3`）**：`sensenova-6.9-flash` 200（2.5s / 2.3s / 1.8s）、`sensenova-6.8-flash-lite` 200（冷启动一次 30.6s，复测 1.2s / 1.4s）；两者 `finish_reason=stop`、`content` 正常、`usage.completion_tokens_details.reasoning_tokens>0`（低档思考仍开，`reasoning_effort=low` 未报错）。JSON 指令下两者均返回纯 JSON（lite 偶尔带前置空白，本仓有 JSON 提取兜底）。
> - **环境变量改名**（旧名作废、不留兼容）：`DEEPSEEK_MODEL` → **`SENSENOVA_MODEL`**（默认 `sensenova-6.9-flash`）；`DEEPSEEK_LEGACY_MODEL` → **`SENSENOVA_FALLBACK_MODEL`**（默认 `sensenova-6.8-flash-lite`）。CI workflow 只注入 `SENSENOVA_API_KEY`、未设这两个变量 → 默认值生效，**无需改 Secrets**；本地 `.env` 若写过旧名请删掉或改名。
> - **同步范围**：`config.py`（docstring、段注释、①② 的 `name`/`model` 默认值与 env 名）、`analyzer.py`（头部 docstring、退避注释）、`.env.example`、本文件（本章节标题 / 后端列表 / Secrets 表 / 本记录；文件树里 config.py 的「三级」顺手改「四级」）。
> - **历史记录保持原样**：上方 09-17 / 10-01 / 10-20 记录里的 `deepseek-*` 属故障溯源留痕，不改写。
> - **验证**：`py_compile`（config / analyzer）；`import config` 断言 `BACKENDS` 4 项、顺序 `sensenova-6.9-flash` → `sensenova-6.8-flash-lite` → `agnes-3.0-flash` → `gemini-3-flash-preview`，① `retry=2` / `max_tokens=12000` / `extra={"reasoning_effort":"low"}`、② 无 `retry` 且与①共用 Key/端点。**首次 CI 运行后**看 `data/latest.json` 的 `llm_backend`：应为 `sensenova-6.9-flash`（若是 `sensenova-6.8-flash-lite` = ①被限流降级；若是 `agnes-3.0-flash` = ①②都失败，查 Key/模型权限）。

> **故障追溯能力新增（2026-09-17）**：产物 `latest.json` 新增 **`llm_backend`** 字段，记录本轮**实际生效的后端名**（如 `deepseek-flash`）；若三个后端全失败、已回退摘录，该字段为 `null`。

> 增设原因：`BACKENDS[].name` 原先**只用于日志打印、不落库**，导致 `2026-08-26` / `09-13` / `09-16` 三次「今日总览 5 区块全空」故障时**无法从产物反查是哪家模型挂的**，只能靠「全部后端全挂才可能全空」反推。现可直接查该字段定位。
> 语义说明：记录的是**本进程内最后一次成功**的后端。一日内多次调用若走了不同后端，取最后一次——足以判断「整体是否降级」，不追求逐次精确。
>
> **Markdown 表格渲染修复（2026-09-17，重要）**：
> - **问题**：`reports/*.md` 与 Pages 看板中「**今日操作**」「**今日议题**」两个表格**不再渲染为表格**，而是把带 `|` 的源码当纯文本显示。
> - **根因**：主力模型换 `glm-4.7` 后，输出 Markdown 表格时**只给表头行 + 数据行，不再输出 `|---|---|` 分隔行**。标准 Markdown（GitHub / 本仓 `docs/index.html` 的 `isMdTable()`）都要求分隔行才认定表格，缺失即退化为纯文本。
>   实测统计：`08-22 ~ 09-15`（`glm-4.5-air`）**26 天 46/46 个表格全部带分隔行**；`09-17`（`glm-4.7` 首日）**2/2 个表格全部缺失** —— 属模型行为差异，与调用是否成功无关（当日 `llm_backend` 落库为 `zhipu-glm-4.7`，5 区块内容均正常）。
> - **修复 ①（后端归一化，`tracker.py`）**：新增 `_normalize_md_table()`，在 `build_report()` 渲染 overview 各字段前调用。检测「首行以 `|` 开头且列数 ≥2、第 2 行非分隔行」即按表头列数补一行 `|---|---|`。**幂等**（已有分隔行原样返回），非表格文本不受影响。归一化后产出恒为合法 Markdown，**网页看板 / 仓库 `.md` 视图两处同时修复**，且不依赖模型今后是否改变输出习惯。
> - **修复 ②（前端双保险，`docs/index.html`）**：`isMdTable()` 改为两级判定 —— ①严格模式（有分隔行）；②宽松兜底（首行以 `|` 开头且 ≥2 列）。`mdTable()` 同步容错，无分隔行时按「首行为表头、其余为数据行」解析。
> - **修复 ③（区块渲染美化，`docs/index.html`）**：新增 `renderOvSection()` / `mdLite()` / `inlineMd()`。原先把「市场背景 / 看好板块 / 风险提示」等**非表格**字段直接塞进 `<pre>`，导致 `**加粗**` 与 `- 列表` 符号**原样暴露**给用户，观感同属「有 Markdown 格式但没渲染」。现改为轻量渲染：`**文字**` → `<strong>`、`- 项目` → `<ul><li>`、其余按段落输出。**所有文本先经 `esc()` 转义再做标签替换**，不存在 HTML 注入风险。

> **README 表格渲染修复（2026-09-17）**：本文件此前被某次编辑**在每一行之间插入了空行**，导致 **23 个 Markdown 表格行全部被割裂**、GitHub 上 3 个表格**全部渲染失败**（表格必须连续成块，行间空行会打断表格）。现已仅删除**表格块内部**的空行，段落之间的空行保持原样。同时修复了因编码问题损坏的 emoji（页面标题、板块图标、状态机符号等）。

> **说明：IMA 知识库同步已取消**。报告结构仍保持 6 大板块骨架，但**不再同步至 IMA**；相关表述已在 README 与代码注释中清理。报告消费方为：GitHub 仓库 `reports/*.md` 视图 + Pages 看板（`docs/index.html`）。



### 昵称规则固化（供 LLM 判断昵称）

`nickname_rules.py` / `nickname_rules.json` 将 47 条持仓映射反推出 **5 类命名规则**（拼音首字母 / 小名代指 / 绰号黑话 / 谐音取名 / 机构基金昵称），注入 LLM 提示。LLM 先按规则推断新昵称，再用 `config.USER_HINTS` 的确认映射校验，冲突以映射为准。



## 文件结构



```

douban-tracker/

├── .github/workflows/track.yml   # 由 Cloudflare qdii-dispatch 触发（工作日 11:00/20:00 · 周末 20:00 · 无 schedule）

├── config.py                     # 四级 LLM 后端 + 双模式抓取配置（SCRAPE_MODE / 两套 URL）

├── scraper.py                    # 豆瓣 HTTP+cookie 抓取（无 Playwright/WAF）

│                                #   topic 模式：find_latest_topic + fetch_topic_comments(API)

│                                #   group 模式：find_latest_post + fetch_posts + parse_reply_blocks(HTML)

├── analyzer.py                   # LLM 研判：归类 / 持仓昵称 / 今日总览，5 子板块

│                                #   _posts_to_text：发言→LLM文本（全量/去图/去短句）

│                                #   _detect_profile_leak：画像污染护栏（≥12字重合预警）

│                                #   detect_profile_drift：画像演化观测（纯计算，只记录不告警）

├── tracker.py                    # 主流程：抓→去重→研判→写 latest.json/reports

├── query_stock.py                # 股价查询：股票/ETF 腾讯主、基金天天基金主

├── nickname_rules.py/.json       # 昵称命名规则（5 类，判断昵称用）

├── investor_profile.json         # 楼主投资风格画像（4 维度，自动增量更新）

├── investor_history.json         # 画像每日快照归档（保留 90 天，供演化观测读取）

├── state.json                    # nickname_map + positions（权益持仓列表） + _seen_ids（去重游标）

├── data/latest.json              # 每日产物（Pages 读取）
├── data/images/YYYY-MM-DD/       # 发言图片（按下载日期分目录，保留 KEEP_IMG_DAYS=30 天，过期自动清理）

├── docs/index.html               # Pages 看板（6 板块卡片，持仓 5 列 + 涨跌颜色）

└── reports/YYYY-MM-DD.md         # 每日简报

```



## 配置（GitHub Secrets）



| Secret | 说明 |
|--------|------|
| `DOUBAN_COOKIE` | 豆瓣登录态 cookie（抓广播**必填**） |
| `DOUBAN_USER_STATUSES_URL` | 用户主页广播页 URL（topic 模式，如 `https://www.douban.com/people/295613619/statuses`） |
| `DOUBAN_GROUP_URLS` | 追踪的豆瓣小组 URL，逗号分隔（group 模式；topic 模式可留空） |
| `DOUBAN_TARGET_USER` | 楼主昵称（两种模式共用，用于过滤发言） |
| `SCRAPE_MODE` | `topic`（默认/开启）或 `group`（切回旧模式） |
| `SENSENOVA_API_KEY` | 商汤平台 key，**一级（SenseNova 6.9 Flash）与二级（6.8 Flash Lite）共用** |
| `AGNES_API_KEY` | 二级后端 key（agnes-3.0-flash） |
| `GEMINI_API_KEY` | 兜底后端 key（gemini-3-flash-preview） |
| `KEEP_IMG_DAYS` | 图片保留天数（默认 `30`；发言图片按日期分目录，过期自动清理） |



## 本地调试



```bash

pip install -r requirements.txt

export DOUBAN_COOKIE=... DOUBAN_USER_STATUSES_URL=... DOUBAN_TARGET_USER=... SCRAPE_MODE=topic

export SENSENOVA_API_KEY=... AGNES_API_KEY=... GEMINI_API_KEY=...

python tracker.py

```



## 注意

- **抓取范围**：topic 模式严格只取"最新一条广播"下作者的全部发言（不按当日过滤，因楼主每天发新广播）；group 模式保留原"仅当日"逻辑。

- `state.json` 的 `positions` 由 Actions **全自动维护**（买入/卖出/成本/字段提纯），`nickname_map` 为持仓映射，无法确认的新增项进 `pending` 建议区待你人工确认后提交才生效。

- `investor_profile.json` / `nickname_rules.json` 可直接编辑，无需改代码。

- 时区：所有时间均为北京时间（UTC+8）。

- **LLM 输入为纯文本**（2026-09-11 起）：不读图，图片仅供网页展示；`image_context` 死分支已删除。发言文本由 `_posts_to_text` 统一拼装——**全量不截断**、剥离图片 Markdown、跳过 <4 字极短回复。

- **画像污染护栏**（2026-09-11 起）：`overview_warnings` 非空表示产出与画像存在 ≥12 字重合，看板会显示黄色预警框。若频繁出现，检查 `investor_profile.json` 是否又混入了行情/阶段类时效判断。

- **图片保留规则（2026-08-20 起）**：发言图片存 `data/images/YYYY-MM-DD/<hash>.jpg`（按下载日期分子目录），每轮运行清理超过 `KEEP_IMG_DAYS`（默认 **30 天**，可用 Secret `KEEP_IMG_DAYS` 覆盖）的旧日期目录。按目录名判断、**不依赖 mtime**（git checkout 会刷新文件修改时间，旧版 mtime 方案在 CI 永不生效导致图片无限累积）。注意：超过保留期的旧报告中的图片链接（指向 GitHub raw）会 404。

- Pages 看板右上角「🔄 手动触发更新」按钮跳转 Actions 页面，点 Run workflow 即可即时运行（免密钥、安全）。

- **cookie 安全**：`DOUBAN_COOKIE` 为登录凭证，仅注入私仓 Secrets，勿提交；建议定期「设置 → 退出其他设备」轮换。

- **看板实时性**：`docs/index.html` 拉取 `data/latest.json` 时带 `cache: 'no-store'`，且 `<head>` 设 `no-cache` meta，浏览器不缓存数据，**每次打开即最新、无需手动清缓存**。

- **看板折叠区（2026-09-30）**：⑥「已收录映射」条数多（现 60+ 条），看板默认**收起**，标题右侧按钮显示条数「展开（N）」，点击就地铺开全部「昵称 → 对应名称」，再点变「收起」。实现为纯前端（`docs/index.html` 内 CSS + 一个 document 级点击委托），不改数据、不影响 `reports/*.md` 归档文本。新增长表时沿用同一套：`<div class="fold-hd">标题 + <button class="fold-btn" data-fold="<key>" data-n="N">` + `<div id="fold-<key>" style="display:none">`。



### 人工确认 SOP（pending 建议区）

LLM 拿不准、或未触达自动回写阀门的持仓/昵称，会进入 `latest.json` 的 `pending_positions` / `pending_nicknames`（**仅建议、绝不自动写库**），需你在 `state.json` 人工拍板后提交才生效。



**① 去哪看**

- Pages 看板底部黄色提示框「⚠️ 以下为 LLM 建议……」，分「持仓建议」「新昵称映射建议」「新昵称规律建议」三类，每条附「依据」。

- 或直接看 `data/latest.json` 的 `pending_positions`（数组：name/code/action/evidence/price）、`pending_nicknames`（字典）、`pending_rules`（数组：type/rule/examples/evidence，昵称规律建议）。



**② 认可 → 写入 `state.json`**

- 加持仓：在 `positions.positions` 数组追加一项（`name` 必填、`code` 有则填、`action` 填 买入/持有/卖出、`cost_price` 仅发言明确提及价才写 `约xx元` 否则 `"暂无"`、`first_seen` **留空**，由 Actions 下次运行自动写入当天 `MM-DD` 格式日期）。

- 加昵称：在 `nickname_map` 对象加 `"昵称": "真实标的"` 键值。

- 提交后下次运行即纳入已知数据，同名 pending 不再出现；系统写入的 `first_seen` 为 `MM-DD`，提及列渲染为 `M.D`，距今超 5 天自动清空日期。



**③ 不认可 / 误判 → 不用管**

`pending` 永不自动污染 `state.json`，忽略即可；重复出现的误判也不影响持仓表。



**④ 最小日常流程**

1. 看完板，扫一眼底部「待确认」区；2. 认可的本地改 `state.json` → `git commit && git push`；3. 不认可的忽略；4. 不确定的观察几天再定。



> 修正已自动入表的持仓：直接编辑 `state.json` 对应条目的字段即可，非"暂无"的成本价下次提纯会保留你写的值、不覆盖。

