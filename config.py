"""配置：从环境变量读取，缺失时用默认值。

LLM 后端优先级（SenseNova 6.9 Flash 抢一级 + 6.8 Flash Lite 回落 + Agnes 3.0 + Gemini 3 Flash 兜底）：
  1) 商汤 SenseNova 6.9 Flash（sensenova-6.9-flash，复用 SENSENOVA_API_KEY）—— 一级（带退避重试）
  2) 商汤 SenseNova 6.8 Flash Lite（sensenova-6.8-flash-lite，同 Key 同平台）—— 二级回落（同日实测 200）
  3) Agnes AI agnes-3.0-flash —— 免费多模态，三级
  4) Google Gemini 3 Flash（gemini-3-flash-preview，GEMINI_API_KEY）—— 免费，兜底

抓取：豆瓣话题页 + DOUBAN_COOKIE 登录态（HTTP 直连，无 WAF/Playwright）。
状态：state.json 增量游标 + 昵称映射 + 持仓（每轮 commit 回仓库持久化）。
"""
import os

# ============ 豆瓣抓取配置 ============
DOUBAN_COOKIE = os.getenv("DOUBAN_COOKIE", "")
# 旧模式（可切回）：小组 URL 列表，逗号分隔支持多组；当前新模式开启，可留空
DOUBAN_GROUP_URLS = [x.strip() for x in
                     os.getenv("DOUBAN_GROUP_URLS", "").split(",") if x.strip()]
# 新模式（默认）：用户主页广播页（楼主现改为在本人主页发广播/话题）
DOUBAN_USER_STATUSES_URL = os.getenv("DOUBAN_USER_STATUSES_URL",
                                       "https://www.douban.com/people/295613619/statuses").strip()
# 目标楼主昵称（两种模式共用，用于过滤发言）
DOUBAN_TARGET_USER = os.getenv("DOUBAN_TARGET_USER", "楼主昵称")
# 模式切换：topic=用户广播(默认,开启) / group=小组话题(切回,开启)
SCRAPE_MODE = os.getenv("SCRAPE_MODE", "topic").strip().lower()

HEADLESS = os.getenv("HEADLESS", "false").lower() != "false"

# ============ LLM 后端（SenseNova 6.9 Flash 抢一级 + 6.8 Flash Lite 回落 + Agnes 3.0 + Gemini 3 Flash 兜底）============
BACKENDS = [
    {
        # ① 一级：商汤 SenseNova 6.9 Flash（复用 SENSENOVA_API_KEY，同商汤平台）
        #  2026-12-23：原 DeepSeek V4.1 Flash（deepseek-flash）换为 SenseNova 6.9 Flash（sensenova-6.9-flash）。
        #  reasoning_effort=low 轻思考 + max_tokens 给足；思考模式下 temperature/presence_penalty/frequency_penalty
        #    不生效（沿用商汤口径），analyzer._post 的 temperature=0.3 是兼容多家后端的空转参数；
        #    max_tokens 与思考链共用配额（真实 Key 实测 reasoning_tokens>0、content 正常）。
        #  retry=2：429/5xx 指数退避重试（analyzer._RETRY_DELAYS），失败即落到 ② 同平台 lite，不再掉到第三方后端。
        #    （历史：2026-10-20 实测原 deepseek-flash 全局限流池极小，8 次仅 1 次 200 → 故配 retry）
        "name": "sensenova-6.9-flash",
        "base_url": os.getenv("SENSENOVA_BASE_URL", "https://token.sensenova.cn/v1"),
        "api_key": os.getenv("SENSENOVA_API_KEY", ""),
        "model": os.getenv("SENSENOVA_MODEL", "sensenova-6.9-flash"),
        "timeout": int(os.getenv("SENSENOVA_TIMEOUT", "120")),
        "max_tokens": 12000,
        "extra": {"reasoning_effort": "low"},
        "retry": 2,        # 429/5xx 额外重试次数（指数退避，见 analyzer._RETRY_DELAYS）
    },
    {
        # ② 二级：商汤 SenseNova 6.8 Flash Lite —— 与①同 Key 同端点，仅模型 ID 不同；①被限流/失败时用它兜住主力档位
        #  2026-12-23：原 DeepSeek V4 Flash（deepseek-v4-flash）换为 SenseNova 6.8 Flash Lite（sensenova-6.8-flash-lite）
        "name": "sensenova-6.8-flash-lite",
        "base_url": os.getenv("SENSENOVA_BASE_URL", "https://token.sensenova.cn/v1"),
        "api_key": os.getenv("SENSENOVA_API_KEY", ""),
        "model": os.getenv("SENSENOVA_FALLBACK_MODEL", "sensenova-6.8-flash-lite"),
        "timeout": int(os.getenv("SENSENOVA_TIMEOUT", "120")),
        "max_tokens": 12000,
        "extra": {"reasoning_effort": "low"},
    },
    {
        # ③ 三级：Agnes AI 免费多模态
        #  2026-09-17：agnes-2.0-flash 已被官方标记「已废弃」，升级为 agnes-3.0-flash（仅改模型名）
        "name": "agnes-3.0-flash",
        "base_url": os.getenv("AGNES_BASE_URL", "https://apihub.agnes-ai.com/v1"),
        "api_key": os.getenv("AGNES_API_KEY", ""),
        "model": os.getenv("AGNES_MODEL", "agnes-3.0-flash"),
        "timeout": int(os.getenv("AGNES_TIMEOUT", "120")),
        "max_tokens": 12000,
    },
    {
        # ④ 兜底：Google Gemini 3 Flash（免费，1500 RPD 独立配额桶）
        #  2026-09-17 顶替被移除的 NVIDIA GLM-5.2：后者近一个月不稳定（08-26/09-13/09-16
        #    三次全部后端失败的日期高度相关），且 429 限流频发。
        #  ⚠️ 模型名必须带 -preview 后缀：实测无后缀 gemini-3-flash 会 404（2026-09-16 news-feed 验证）。
        "name": "gemini-3-flash",
        "base_url": os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai"),
        "api_key": os.getenv("GEMINI_API_KEY", ""),
        "model": os.getenv("GEMINI_MODEL", "gemini-3-flash-preview"),
        "timeout": int(os.getenv("GEMINI_TIMEOUT", "120")),
        "max_tokens": 12000,
    },
]

# 全局默认超时（各后端可用 BACKENDS[].timeout 覆盖）
TIMEOUT = int(os.getenv("TIMEOUT", "150"))

# ============ 昵称/黑话词典（USER_HINTS 范式，借鉴 xueqiu-tracker）============
# 楼主发言中出现的昵称 → 真实标的映射；作为轻量上下文注入 LLM 提升识别准确率。
# 研判时仍遵循"宽松原则"：宁可信其有入表、70%+ 把握即可写入。
USER_HINTS = {
    "default": """【楼主昵称/黑话提示，请严格据此正确解读发言——以下均为已确认的权威映射】
【A股/ETF】
- 招招/招商银行/招行 = 招商银行（SH600036，红利防御仓，7000股）
- 小惠 = 惠发食品（SH603536）
- 老莫 = 万家品质生活混合A（519195）基金经理莫海波
- 赵姨 = 兆易创新（SH603986，仅昵称线索）
- 露露 = 泸州老窖（SZ000568）
- 空调 = 格力电器（SZ000651）
- 万华 = 万华化学（SH600309）
- 保利发展/宝 = 保利发展（SH600048）
- 东百 = 东百集团（SH600693）
- 奶茶 = 易点天下（SZ301171，传媒进攻仓）
- YL/yl = 引力传媒（SH603598，传媒）
- ZY/zy = 掌阅科技（SH603533，传媒）
- SJ/sj = 视觉中国（SZ000681，传媒）
- 老师 = 中文在线（SZ300364，传媒）
- 蓝色 = 蓝色光标（SZ300058，传媒，奶茶的弟弟）
- C50/c50 = 创业板50ETF（SZ159949，约30%科技仓位）
- cc = 华安文体健康混合（001532，约30%科技仓位）
- 周经理 = 中欧新趋势混合(LOF)A（166001，约20%仓位，万华化学拖累）
- 张经理 = 信澳匠心回报混合A（015608，约20%仓位，化工方向）
- 小德 = 德明利（SZ001309，PCB/存储）
- 小远 = 华宝致远混合(QDII)C（008253，经常被网友批评）
- 华子 = 华泰保兴安悦债券（纯债基）
【QDII/美股基金】
- 小华 = 华夏全球科技先锋混合(QDII)A（005698，重仓光方向）
- 小华兄弟 = 华夏移动互联混合(QDII)（002891，重仓光方向）
- 小广 = 广发全球精选股票(QDII)A（270023）
- 小浦/浦银安盛 = 浦银安盛全球智能科技(QDII)A（005656）
- 网易云/音乐世家 = 富国全球科技互联网股票(QDII)A（006452，核心仓约10万）
- 讨饭/亚洲讨饭/建信新兴/国富亚洲 = 建信新兴市场混合(QDII)A（539002，主投亚洲）
- 国泰纳指 = 国泰纳斯达克100指数(QDII)
- 易方达全球 = 易方达全球成长精选混合(QDII)A
- 华宝 zy/华宝zy = 华宝致远混合(QDII)A
- 小广 = 广发全球精选股票(QDII)A
【板块/黑话】
- 卖国/PCB = PCB板块（英伟达AI产业链）
- 爱国 = 国产自主（半导体设备/芯片制造）
- 宇航员 = 航空航天板块
- 巨无霸 = 长鑫科技等重大IPO企业
- 昆仑万维/kun = 昆仑万维（SZ300418）
- 周经理 = 中欧新趋势混合(LOF)A
【其它】
- C50/k50 = 科创50
- xhxc = 新瀚新材；zxfc = 中欣氟材；yl = 引力传媒；zy = 掌阅科技；sj = 视觉中国
- 无法从上述映射推断的昵称，结合上下文合理推断；仍无法推断时跳过，不要强行映射。""",
}

# ============ 抓取/输出参数 ============
PAGES = int(os.getenv("PAGES", "3"))
RECENT_N = int(os.getenv("RECENT_N", "10"))          # 无新增时每人保留最近 N 条兜底展示
AGGREGATE_THRESHOLD = int(os.getenv("AGGREGATE_THRESHOLD", "50"))  # 发言>此数则聚合展示

DATA_DIR = os.getenv("DATA_DIR", "data")
REPORT_DIR = os.getenv("REPORT_DIR", "reports")
STATE_FILE = os.getenv("STATE_FILE", "state.json")

# 图片保留天数（2026-08-20 起：图片按日期子目录 data/images/YYYY-MM-DD/ 存储，
# 清理按目录名判断，不依赖 mtime——git checkout 会刷新 mtime 导致旧清理失效）。
# 默认 30 天：IMA/报告近一月配图正常，体积可控；可用 Secret KEEP_IMG_DAYS 覆盖。
KEEP_IMG_DAYS = int(os.getenv("KEEP_IMG_DAYS", "30"))
