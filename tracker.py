"""主流程：抓 → 去重 → 研判 → 写 latest.json + reports/YYYY-MM-DD.md → 更新 state。

报告结构严格对齐 IMA 每日投资简报（6 大板块骨架）：
  ① 持仓追踪  ② 今日总览  ③ 本次结果  ④ 今日发言聚合  ⑤ 投资风格分析  ⑥ 昵称映射表
持仓/风格/昵称 从 state.json / investor_profile.json / nickname_rules 自动填充；
今日总览/发言聚合 由 LLM 从当日发言提取。LLM 的持仓/昵称产出仅作【待确认建议】，不污染 state。
"""
import copy
import datetime
import json
import os
import re

import requests

from config import (DATA_DIR, REPORT_DIR, STATE_FILE, RECENT_N,
                    AGGREGATE_THRESHOLD, USER_HINTS, SCRAPE_MODE, KEEP_IMG_DAYS)
from scraper import scrape_user
from analyzer import (daily_summary, analyze_positions_and_nicknames,
                      build_daily_overview, load_investor_profile,
                      update_investor_profile, get_last_backend,
                      detect_profile_drift)   # 档位A：画像漂移监测
from nickname_rules import load_nickname_rules, rules_to_text
from query_stock import query_stock

CST = datetime.timezone(datetime.timedelta(hours=8))


# ============ 状态管理（增量游标 + 昵称 + 持仓 + 累计数）============
def _load_json_tolerant(fh):
    """宽容加载 JSON（去尾随逗号，沿用 douban_speaker_bot 实战验证）。"""
    import re as _re
    text = fh.read()
    text = _re.sub(r',\s*}', '}', text)
    text = _re.sub(r',\s*\]', ']', text)
    return json.loads(text)


# 个股收益表只由本机 Qoder 反推流程（模式 B）写入 state.json；CI 侧一律只读。
# 载入时留底、落盘前强制还原，防止后续任何环节（含 LLM 建议回写）误改这两个键。
_PNL_KEYS = ("stock_pnl", "stock_pnl_note")
_PNL_READONLY = None


def load_state():
    global _PNL_READONLY
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = _load_json_tolerant(f)
    except Exception:
        st = {}
    st.setdefault("updated_at", "")
    st.setdefault("last_cursor", "")          # 上次最新发言时间游标（去重用）
    st.setdefault("total_archived", 0)        # 累计存档发言数（本次结果展示）
    st.setdefault("nickname_map", {})
    st.setdefault("positions", {"positions": []})
    _PNL_READONLY = copy.deepcopy({k: st[k] for k in _PNL_KEYS if k in st})
    return st


def save_state(st):
    if _PNL_READONLY is not None:
        for k in _PNL_KEYS:
            if k in _PNL_READONLY:
                if st.get(k) != _PNL_READONLY[k]:
                    print("🔒 %s 被改动，已还原为载入时的原值（个股收益表只由本机反推流程维护）" % k)
                    st[k] = copy.deepcopy(_PNL_READONLY[k])
            else:
                st.pop(k, None)               # 载入时没有的键，CI 不许凭空造出来
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


# ============ 实时查价（复用 query_stock：腾讯主/天天基金主）============
def enrich_prices(positions):
    """对每条有 code 的持仓查最新价，写入 p['current_price']（含涨跌幅）。
    查不到静默降级为 '暂无'；失败不影响主流程。
    """
    pos_list = positions.get("positions", [])
    if not pos_list:
        return
    # 批量：股票类一次性拼腾讯，基金类逐只走天天基金（query_stock 已按 code 自动路由）
    results = {}
    for p in pos_list:
        code = p.get("code", "")
        if not code:
            continue
        try:
            q = query_stock(code)
        except Exception as e:
            print(f"[查价] {p.get('name','?')}({code}) 异常: {e}")
            q = None
        if q and q.get("price"):
            chg = q.get("change", "")
            txt = q["price"]
            if chg:
                txt += f"（{chg}%）"
            results[p["name"]] = txt
            print(f"[查价] {p.get('name','?')}({code}) → {txt} 源={q.get('source','')}")
        else:
            results[p["name"]] = "暂无"
    for p in pos_list:
        p["current_price"] = results.get(p["name"], "暂无")


# ============ 发言图片下载（方案B：绕过豆瓣防盗链，入库同源加载）============
def _download_image(url, img_dir, cookie=""):
    """下载单张图片到 img_dir/<当天日期>/ 子目录，返回 data/images/YYYY-MM-DD/xxx.jpg 或 None。

    日期子目录（2026-08-20）：清理按目录名判断，不依赖 mtime
    （git checkout 会刷新文件 mtime，旧版按 mtime 清理在 CI 里永不生效）。
    """
    import hashlib
    try:
        today = datetime.datetime.now(CST).strftime("%Y-%m-%d")
        day_dir = os.path.join(img_dir, today)
        os.makedirs(day_dir, exist_ok=True)
        ext = ".jpg"
        m = re.search(r"\.([a-zA-Z0-9]+)(?:\?|$)", url)
        if m:
            ext = "." + m.group(1).lower()[:4]
        fname = hashlib.md5(url.encode()).hexdigest() + ext
        fpath = os.path.join(day_dir, fname)
        # 已存在且非空则跳过下载（幂等，避免重复请求）
        if os.path.exists(fpath) and os.path.getsize(fpath) > 1024:
            return f"data/images/{today}/{fname}"
        headers = {
            "Referer": "https://www.douban.com/",
            "User-Agent": "Mozilla/5.0",
        }
        if cookie:
            headers["Cookie"] = cookie
        r = requests.get(url, headers=headers, timeout=20)
        if r.status_code != 200 or len(r.content) < 1024:
            print(f"[图片下载] 跳过（HTTP {r.status_code}, {len(r.content)}B）: {url[:50]}")
            return None
        with open(fpath, "wb") as f:
            f.write(r.content)
        return f"data/images/{today}/{fname}"
    except Exception as e:
        print(f"[图片下载] 失败: {url[:50]} → {e}")
        return None


def download_post_images(posts, data_dir):
    """遍历发言中的 ![图片](url)，下载到 data/images/ 并原地改写为本地路径。
    返回改写条数。下载失败保留原 URL（前端退化为链接文字）。
    """
    cookie = os.getenv("DOUBAN_COOKIE", "")
    img_dir = os.path.join(data_dir, "images")
    count = 0
    cache = {}
    for p in posts:
        content = p.get("content", "")
        if "![图片]" not in content:
            continue

        def _repl(m):
            url = m.group(1)
            if url in cache:
                return f"![图片]({cache[url]})"
            local = _download_image(url, img_dir, cookie)
            if local:
                cache[url] = local
                return f"![图片]({local})"
            return m.group(0)

        new_content = re.sub(r"!\[图片\]\((.*?)\)", _repl, content)
        if new_content != content:
            p["content"] = new_content
            count += 1
    return count


def cleanup_old_images(data_dir, keep_days=30):
    """删除 data/images 下超过 keep_days 天的日期子目录；根目录散文件（旧版遗留）一并清理。

    2026-08-20 重写：改为按目录名 YYYY-MM-DD 判断，不依赖 mtime——
    git checkout 会把所有文件 mtime 刷成当前时间，旧版 mtime 方案在 CI 永不生效（图片无限累积）。
    """
    import shutil
    img_dir = os.path.join(data_dir, "images")
    if not os.path.isdir(img_dir):
        return 0
    cutoff = datetime.datetime.now(CST).date() - datetime.timedelta(days=keep_days)
    removed = 0
    for entry in os.listdir(img_dir):
        fp = os.path.join(img_dir, entry)
        if os.path.isdir(fp):
            try:
                d = datetime.datetime.strptime(entry, "%Y-%m-%d").date()
            except ValueError:
                continue  # 非日期目录（理论上没有）跳过
            if d < cutoff:
                shutil.rmtree(fp, ignore_errors=True)
                removed += 1
        elif os.path.isfile(fp):
            # 根目录散文件 = 旧版（无日期子目录）遗留，一律清理
            try:
                os.remove(fp)
                removed += 1
            except Exception:
                pass
    return removed


# ============ 持仓字段提纯（防 LLM 写长文本，让提及列格式统一）============
def _clean_cost_price(raw):
    """把任意成本描述压成简洁形态：约xx元 / 约xx-x元 / 约x万元；无明确数则『暂无』。"""
    if not raw or "暂无" in str(raw):
        return "暂无"
    s = str(raw)
    # 约xx万元
    m = re.search(r'约\s*(\d+(?:\.\d+)?)\s*万元', s)
    if m:
        return f"约{m.group(1)}万元"
    # 约xx元 或 xx-x元（可能带『可能/偏高』等前缀，直接抓数字段）
    m = re.search(r'约?\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*元', s)
    if m:
        return f"约{m.group(1)}-{m.group(2)}元"
    m = re.search(r'约?\s*(\d+(?:\.\d+)?)\s*元', s)
    if m:
        return f"约{m.group(1)}元"
    return "暂无"


def _clean_last_note(raw, limit=25):
    """当日动态截断/清空：超长或含分析腔（观点/分享/提及作为）直接清空，保持提及列简洁。"""
    if not raw:
        return ""
    s = str(raw).strip()
    # 分析腔（LLM 观点描述，非操作动态）→ 清空
    if re.search(r'(观点|分享|提及作为|属\b|逻辑|潜在标的|未明确|仅观点|仅供参考)', s):
        return ""
    # 超长截断
    if len(s) > limit:
        return s[:limit] + "…"
    return s


# ============ 持仓追踪动态更新（复用今日操作板块 + 严格阀门）============
def parse_today_actions(overview):
    """解析 overview.today_actions 表格，返回 [{action, target, detail}]。
    操作列 emoji：✅=买入/加仓/建仓；❌=卖出/清仓；⏭️=持有/观察无动作。
    无 emoji 或无法识别的行直接丢弃（阀门：只认显式买卖信号）。
    """
    raw = (overview or {}).get("today_actions", "") or ""
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("|") or "---" in line or line.startswith("| 操作"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        op, target, detail = cells[0], cells[1], cells[2]
        if "✅" in op:
            act = "买入"
        elif "❌" in op:
            act = "卖出"
        elif "⏭️" in op or "➖" in op:
            act = "持有"
        else:
            continue  # 阀门：无明确 emoji 的信号一律排除
        rows.append({"action": act, "target": target, "detail": detail})
    return rows


def _match_position(positions, target, nickname_map):
    """按标的名/昵称匹配持仓条目，返回索引或 None。"""
    pos_list = positions.get("positions", [])
    # 正向：标的名包含 target 或 target 包含标的名
    for i, p in enumerate(pos_list):
        nm = p.get("name", "")
        if not nm:
            continue
        if nm == target or nm in target or target in nm:
            return i
    # 昵称反查：target 可能是昵称（如 小浦），映射到真实标的
    real = nickname_map.get(target)
    if real:
        for i, p in enumerate(pos_list):
            if p.get("name", "") == real:
                return i
    return None


def _is_valid_stock_target(target, nickname_map):
    """阀门加强：新增持仓的标的必须是『已知标的/昵称』或『符合代码格式』，否则拒绝。
    避免 LLM 把策略/板块/模糊词（如『观察策略』『科技基金』）当持仓写入。
    """
    t = (target or "").strip()
    if not t:
        return False
    # 已是已知昵称或持仓名
    if t in nickname_map or t in nickname_map.values():
        return True
    # 股票代码格式：6 位纯数字（A股/港股） / 含 ETF / 含 QDII / 含 (LOF) / 含 基金
    if (len(t) == 6 and t.isdigit()) or "ETF" in t or "QDII" in t or "LOF" in t or "基金" in t:
        return True
    # 已知持仓名子串（如『浦银安盛全球智能科技』匹配『浦银安盛全球智能科技(QDII)A』）
    if any(t in v or v in t for v in nickname_map.values()):
        return True
    return False


# ============ 成本价明确提及自动填充（严格阀门：仅填明确提及）============
_COST_PATTERNS = [
    # 成本/建仓价/本/买入价 + 数字 + 元（或万元）
    re.compile(r'(?:成本|建仓[价价]|买入价|我的本|本钱|我的成本|持仓成本)[约在是]?\s*[:：]?\s*'
               r'(\d+(?:\.\d+)?)\s*(万元|万|元)?', re.IGNORECASE),
    re.compile(r'(?:成本|本|建仓)\s*(\d+(?:\.\d+)?)\s*(万元|万|元)?', re.IGNORECASE),
    re.compile(r'(\d+(?:\.\d+)?)\s*(万元|万|元)\s*(?:的成本|的本|建仓|买入)'),
]


def parse_cost_mentions(overview):
    """从今日操作表格的『详情/关键动态』列抽取「明确成本价表述」。
    返回 [(target_text, cost_str)]，仅围栏明确提及价格的行（阀门：无数字价格不要）。
    """
    found = []
    raw = (overview or {})
    for key in ("today_actions",):
        blob = raw.get(key, "") or ""
        if not blob:
            continue
        for line in blob.splitlines():
            line = line.strip()
            if not line.startswith("|") or "---" in line or line.startswith("| 操作") \
               or line.startswith("| 标的"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 2:
                continue
            # 操作表：列=[操作, 标的, 详情]
            target = cells[1] if key == "today_actions" else cells[0]
            detail = cells[-1]  # 详情 / 关键动态 列
            for pat in _COST_PATTERNS:
                m = pat.search(detail)
                if m:
                    num = m.group(1)
                    unit = m.group(2) or "元"
                    found.append((target, f"约{num}{unit}"))
                    break
    return found


def _apply_cost_mentions(st, overview, today):
    """把明确提及的成本价写入对应持仓 cost_price（仅当命中已有持仓标的）。
    返回 [(变更描述)] 供审计。不编造、未命中不填。
    """
    nickname_map = st.get("nickname_map", {})
    changes = []
    for target, cost in parse_cost_mentions(overview):
        idx = _match_position(st["positions"], target, nickname_map)
        if idx is None:
            continue  # 阀门：未命中任何已知持仓/昵称，拒绝填写（避免误填）
        p = st["positions"]["positions"][idx]
        # 仅当原 cost_price 为空/"暂无" 或 本次更明确时覆盖；已有人工/历史值保留
        old = p.get("cost_price", "") or ""
        if old and "暂无" not in old:
            changes.append(f"⏭️ 成本价已存在跳过：{p['name']}（{old}）")
            continue
        p["cost_price"] = f"约{cost[1:]}"  # cost 形如 '约xx元'，统一存 '约xx元'
        if cost.endswith("万元"):
            p["cost_price"] = cost
        changes.append(f"💰 填充成本价：{p['name']} → {p['cost_price']}（依据：{target}）")
    return changes, bool(changes)


MENTION_KEEP_DAYS = 3

# 持仓三列规范（2026-12-08 起）：status ∈ 持有/当日买入/当日卖出；category 用固定枚举；
# mentions 只保留最近 MENTION_KEEP_DAYS 个交易日的原话（防止流水账膨胀，人工端同规则）。
CATEGORY_ENUM = ("红利底仓", "冰雪", "电影", "传媒", "游戏", "探针",
                 "华为链", "次新", "打野", "场内QDII", "场外QDII", "场外债基", "场外美债")


def _trim_mentions(p):
    ms = p.get("mentions") or []
    seen, out = [], []
    for m in ms:
        d = (m or {}).get("d")
        if d not in seen:
            seen.append(d)
        if len(seen) <= MENTION_KEEP_DAYS:
            out.append(m)
    p["mentions"] = out[:12]


def _push_mention(p, d, text):
    t = (text or "").strip()
    if not t:
        return
    if len(t) > 60:
        t = t[:60]
    ms = p.setdefault("mentions", [])
    if ms and ms[0].get("d") == d:
        if t not in (ms[0].get("t") or ""):
            ms[0]["t"] = ((ms[0].get("t") or "") + "；" + t)[:120]
    else:
        ms.insert(0, {"d": d, "t": t})
    _trim_mentions(p)


def _norm_category(c):
    c = (c or "").strip()
    return c if c in CATEGORY_ENUM else (c or "")


def apply_position_updates(st, overview, today):
    """依据今日操作表更新 state.positions。返回 (changes, blocked) 供审计。

    状态机（date-driven，对齐人工心智）：
      ✅ 买入/加仓：
         - 无记录            → 新建（action=买入, first_seen=今日）
         - 有记录且今日建仓  → 维持 买入（展示"今日买入"）
         - 有记录且历史建仓  → 自动转 持有（first_seen≠今日）
      ⏭️ 持有：仅更新 last_note；若此前被标 卖出 → 恢复 持有（撤销卖出/移出）
      ❌ 卖出：
         - 首次命中 → 标 action=卖出 且记 sell_date=今日（保留痕迹）
         - 次日仍无 买入/持有 回购信号 → 自动移出（不依赖 LLM 重发卖出）

    说明：原 new_count>5 熔断为"假回滚"（pos_list 是 st 引用，变更已就地写入），
          现予移除——输入受今日操作表行数天然限制，且每条新增过 _is_valid_stock_target 校验。
    """
    rows = parse_today_actions(overview)
    positions = st.setdefault("positions", {"positions": []})
    pos_list = positions["positions"]
    nickname_map = st.get("nickname_map", {})
    changes = []
    today_md = today[5:] if today else ""   # MM-DD

    # —— 阶段一：处理 买入/持有/卖出 信号（先打标，不在此阶段移出）——
    for r in rows:
        idx = _match_position(positions, r["target"], nickname_map)
        if r["action"] == "买入":
            if idx is None:
                if not _is_valid_stock_target(r["target"], nickname_map):
                    changes.append(f"🚫 拒增（非标的/策略词）：{r['target']}")
                    continue
                pos_list.append({
                    "name": r["target"], "code": "", "action": "买入", "status": "当日买入",
                    "category": "", "cost_price": "暂无", "market_value": "暂无",
                    "note": r["detail"], "last_note": r["detail"],
                    "mentions": [{"d": today_md, "t": r["detail"][:60]}],
                    "first_seen": today_md,
                })
                changes.append(f"➕ 新增持仓：{r['target']}（依据：{r['detail'][:40]}）")
            else:
                p = pos_list[idx]
                if p.get("first_seen") == today_md:
                    p["action"] = "买入"
                    p["status"] = "当日买入"
                    p["last_note"] = r["detail"]
                    _push_mention(p, today_md, r["detail"])
                    changes.append(f"🔄 更新买入（今日建仓）：{p['name']}")
                else:
                    p["action"] = "持有"
                    p["status"] = "持有"
                    p["last_note"] = r["detail"]
                    _push_mention(p, today_md, r["detail"])
                    changes.append(f"🔄 转入持有（历史建仓）：{p['name']}")
        elif r["action"] == "卖出":
            # 2026-12-14 代码护栏：LLM 把「挂单/条件单/盘后单/明天卖」误判成已成交卖出
            # （12-11 晚把「大连把今天涨停单子修改为39.34回落卖出／幸福1584不变」判成卖出，次日大连/幸福被误移出）→ 这里直接忽略这类信号
            _dt = str(r.get("detail") or "")
            if any(k in _dt for k in ("挂单", "条件单", "盘后", "明天", "明日", "定价", "回落", "单子", "不变", "等待", "接了")):
                changes.append(f"⏭️ 忽略卖出信号（疑似未成交的挂单/条件单）：{r['target']} | {_dt[:40]}")
                continue
            if idx is not None:
                p = pos_list[idx]
                if p.get("action") == "卖出":
                    p["last_note"] = r["detail"]
                    _push_mention(p, today_md, r["detail"])
                    changes.append(f"⚠️ 再次确认卖出（待移出）：{p['name']}")
                else:
                    p["action"] = "卖出"
                    p["status"] = "当日卖出"
                    p["sell_date"] = today_md
                    p["last_note"] = r["detail"]
                    _push_mention(p, today_md, r["detail"])
                    changes.append(f"⚠️ 标记卖出（待次日移出）：{p['name']}")
            # 若 state 无此标的，卖出信号无对应持仓，忽略
        elif r["action"] == "持有":
            if idx is not None:
                p = pos_list[idx]
                p["last_note"] = r["detail"]
                _push_mention(p, today_md, r["detail"])
                if p.get("action") == "卖出":
                    p["action"] = "持有"
                    p["status"] = "持有"
                    p.pop("sell_date", None)
                    changes.append(f"♻️ 恢复持有（卖出信号撤销）：{p['name']}")

    # —— 阶段二：卖出次日自动移出（不依赖 LLM 重发卖出）——
    # 仅对"无今日回购信号"且 sell_date≠今日 的 卖出 条目移出
    buyback_idx = set()
    for r in rows:
        if r["action"] in ("买入", "持有"):
            i = _match_position(positions, r["target"], nickname_map)
            if i is not None:
                buyback_idx.add(i)
    survivors = []
    for i, p in enumerate(pos_list):
        if p.get("action") == "卖出" and p.get("sell_date") and p["sell_date"] != today_md:
            if i in buyback_idx:
                survivors.append(p)   # 今日有回购信号，阶段一已恢复为持有
                continue
            changes.append(f"➖ 移出持仓（卖出次日自动移出）：{p['name']}")
        else:
            survivors.append(p)
    pos_list[:] = survivors

    # 提及过期清理（最近 3 个交易日以外一律删除；每日执行）
    for p in pos_list:
        _trim_mentions(p)
        if p.get("category"):
            p["category"] = _norm_category(p["category"])

    # 成本价明确提及自动填充（仅绑定已命中持仓标的、仅当原值缺失）
    cost_changes, _ = _apply_cost_mentions(st, overview, today)
    for c in cost_changes:
        changes.append(c)

    return changes, False

# ============ 发言聚合（>阈值按标的聚类）============
def aggregate_posts(posts, nickname_map, positions):
    """将大量发言按标的/话题自动归类聚合（沿用 douban_speaker_bot 思路）。"""
    keywords = {}
    for nick, target in nickname_map.items():
        keywords[nick] = target
    for p in positions.get("positions", []):
        nm = p.get("name", "")
        if nm:
            keywords[nm] = nm
    # 最长优先匹配，避免部分命中
    kws = sorted(keywords.keys(), key=len, reverse=True)
    groups = {}
    total = len(posts) or 1
    for post in posts:
        text = post.get("content", "")
        hit = None
        for kw in kws:
            if kw in text:
                hit = keywords[kw]
                break
        label = hit or "其他讨论"
        g = groups.setdefault(label, {"count": 0, "times": [], "samples": []})
        g["count"] += 1
        g["times"].append(post.get("time", ""))
        if len(g["samples"]) < 3:
            g["samples"].append(post.get("content", "")[:120])
    ranked = sorted(groups.items(), key=lambda x: x[1]["count"], reverse=True)
    # 附占比
    out = []
    for label, g in ranked:
        pct = round(g["count"] / total * 100)
        out.append((label, g, pct))
    return out


# ============ 报告渲染（IMA 同构 6 板块）============
def _is_stale(first_seen):
    """提及日期距今天数是否超过 5 天。first_seen 支持 MM-DD 或 YYYY-MM-DD。
    无法解析（或格式异常）时返回 False（不强制清空）。"""
    if not first_seen:
        return False
    s = str(first_seen).strip()
    m = re.match(r'(?:\d{4}-)?(\d{1,2})-(\d{1,2})', s)
    if not m:
        return False
    try:
        mm, dd = int(m.group(1)), int(m.group(2))
        today = datetime.datetime.now()
        # 以当前年补足年份，转成年内序数比较（忽略原始年份、假定同年）
        def _ord(mm_, dd_):
            return (datetime.date(today.year, mm_, dd_).toordinal()
                    if 1 <= mm_ <= 12 and 1 <= dd_ <= 31 else None)
        a = _ord(today.month, today.day)
        b = _ord(mm, dd)
        if a is None or b is None:
            return False
        return (a - b) > 5
    except Exception:
        return False


def _fmt_mention_date(d):
    """提及日期 MM-DD 或 YYYY-MM-DD → M.D（如 07-03 → 7.3，07-19 → 7.19）。
    超 5 天自动清空返回空串。"""
    if not d:
        return ""
    d = str(d).strip()
    # 兼容 YYYY-MM-DD 与 MM-DD
    m = re.match(r'(?:\d{4}-)?(\d{1,2})-(\d{1,2})', d)
    if m:
        if _is_stale(d):
            return ""
        return f"{int(m.group(1))}.{int(m.group(2))}"
    return d


def _cost_hint(cost_price):
    """成本价已事先由 _clean_cost_price 提纯为『约xx元/约xx-x元/约x万元』，
    此处无需再正则抽取，非『暂无』则直接返回。无有效成本返回空。"""
    if not cost_price or "暂无" in str(cost_price):
        return ""
    return str(cost_price).strip()


def _positions_table(positions):
    """持仓表 5 列：标的/状态/类型/现价/提及。
    现价=实时查价(current_price)；提及=日期(M.D)+当日动态+约xx成本价。
    """
    L = ["| 标的 | 状态 | 类型 | 现价 | 提及 |",
         "|------|------|------|------|------|"]
    for p in positions.get("positions", []):
        price = p.get("current_price") or "暂无"
        date = _fmt_mention_date(p.get("first_seen", ""))
        last = p.get("last_note") or ""
        cost = _cost_hint(p.get("cost_price"))
        # 提及栏：日期 + 当日动态 + 成本价提示
        parts = []
        if date:
            parts.append(date)
        if last:
            parts.append(last)
        if cost:
            parts.append(f"成本{cost}")
        mention = "；".join(parts) if parts else "暂无"
        L.append(f"| {p.get('name','')} | {p.get('action','')} | {p.get('category','')} | "
                 f"{price} | {mention[:60]} |")
    return "\n".join(L)


def _normalize_md_table(text):
    """为缺分隔行的 Markdown 表格补上分隔行（2026-09-17 新增）。

    背景：主力模型由 glm-4.5-air 换成 glm-4.7 后，输出 Markdown 表格时
      只给表头行 + 数据行、不再输出 |---|---| 分隔行。
      实测样本：08-22~09-15（glm-4.5-air）26 天 46/46 个表格均带分隔行；
      09-17（glm-4.7 首日）2/2 个表格全部缺失 —— 属模型行为差异。
    后果：标准 Markdown（含 GitHub / IMA / 本仓 docs/index.html 的
      isMdTable()）都要求分隔行才认表格，缺失即退化为纯文本，
      用户看到的是带管道符的源码。
    做法：在渲染层做归一化 —— 首行以 | 开头且列数 >=2、第 2 行不是分隔行时，
      按表头列数补一行 |---|---|。已有分隔行则原样返回（幂等）。
      归一化后无论模型给不给分隔行，产出恒为合法 Markdown，
      网页看板 / 仓库 .md 视图 / 其他消费者三处同时受益。
    """
    if not text or not isinstance(text, str):
        return text
    lines = text.strip().split("\n")
    if len(lines) < 2:
        return text
    head = lines[0].strip()
    # 表头行：以 | 开头且含 >=2 列（>=3 个 |）
    if not head.startswith("|") or head.count("|") < 3:
        return text
    # 已有分隔行 → 不动（幂等）
    if re.match(r'^\|[\s:|-]+\|$', lines[1].strip()):
        return text
    ncol = head.count("|") - 1
    if ncol < 2:
        return text
    sep = "|" + "|".join(["---"] * ncol) + "|"
    return "\n".join([lines[0], sep] + lines[1:])


def _normalize_md_list(text):
    """为「挤成一行」的无序列表补换行（2026-09-21 新增）。

    背景：与 _normalize_md_table 同源——主力模型换 glm-4.7 后，输出无序列表
      时不再用 \n 分隔条目，而是把 '- **板块**：理由' 直接首尾相接。
      实测 09-21：favored_sectors 5 条应有 4 个换行 → 实际 0 个；
                  risk_warnings 4 条应有 3 个换行 → 实际 0 个。
      字符级核对确认 '。- ' 之间零空格（U+3002 直接接 U+002D）。
    后果：mdLite()（网页看板）与标准 Markdown 均按 \n 切行，整段退
      化为单个 <li>，用户看到的是挤在一起的一大段。
    做法：仅将**行内**的 '- ' 断为行首 '- '，锚点限定为 - ** / - 「 两种
      （本仓两种列表的实际格式），正文中的连字符不受影响。幂等。

    ⚠️ 锚点故意保守：只认 '- **' 与 '- 「' 两种，不匹配裸 '- ' ——
      避免误伤正文里的连字符（如「新能源-光伏」）。
    """
    if not text or not isinstance(text, str):
        return text
    return "\n".join(
        re.sub(r'(\S)\s*-\s+(?=\*\*|「)', r'\1\n- ', ln)
        for ln in text.split("\n"))


def build_report(ts, name, summary, posts, analysis, overview, today_count, total_archived):
    """渲染 IMA 同构 6 板块日报 Markdown。"""
    L = [f"# 📋 楼主每日发言推送",
         "",
         f"> **推送日期**：{ts[:10]} ｜ **执行时间**：{ts} ｜ **监控用户**：`{name}`",
         f"> **追踪模式**：`{SCRAPE_MODE}`"
         f"（{'用户主页广播·豆瓣话题' if SCRAPE_MODE == 'topic' else '小组话题'}）",
         ""]

    # ① 持仓追踪
    L.append("## 📊 持仓追踪")
    L.append(f"> 上次更新：{ts[:10]} ｜ 基于楼主发言持续追踪（共 {len(analysis) and ''}{_pos_count()} 项）")
    L.append("")
    L.append(_positions_table(load_state_positions()))
    L.append("")
    L.append("> ⚠️ 执行任务时如发现新操作，请更新 `state.json` 的 `positions`。成本价和市值有数据才填，没有则保留「暂无」。")
    L.append("")

    # ② 今日总览（5 子板块）
    L.append("## 🌅 今日总览")
    # 渲染兜底：无论是否有内容都输出小节标题；为空时给占位提示，
    # 避免 LLM 空响应导致"整段消失"被误判为漏跑（latest.json 仍保留空值便于人工识别）。
    _ov_titles = [
        ("market_background", "### 📌 市场背景"),
        ("today_actions", "### 📌 今日操作"),
        ("discussion_topics", "### 📌 今日议题"),
        ("favored_sectors", "### 📌 看好板块/方向"),
        ("risk_warnings", "### 📌 风险提示"),
    ]
    for _key, _title in _ov_titles:
        L.append(_title)
        _val = (overview.get(_key) or "").strip()
        # 表格归一化（2026-09-17）：glm-4.7 起不输出 |---|---| 分隔行，
        # 不补则 GitHub / 网页看板均退化为纯文本。幂等，已有分隔行不受影响。
        _val = _normalize_md_table(_val)
        _val = _normalize_md_list(_val)   # 2026-09-21：无序列表归一化
        L.append(_val if _val else "（本次 LLM 未产出，建议重跑）")
        L.append("")

    # ③ 本次结果
    L.append("## 📊 本次结果")
    L.append(f"- **今日发言**：{today_count} 条")
    L.append(f"- **累计存档**：{total_archived} 条")
    L.append("")

    # ④ 发言聚合（新模式抓该最新广播全部发言，旧模式抓当日）
    agg_title = "今日发言聚合" if SCRAPE_MODE == "group" else "该最新广播作者发言聚合"
    L.append(f"## 📝 {agg_title}（共 {today_count} 条）")
    if today_count > AGGREGATE_THRESHOLD:
        # ① 聚合概览：用真实昵称映射/持仓做关键词（与网页数据源同参，修复"全归其他讨论"bug）
        agg_groups = aggregate_posts(posts, load_state_nicknames(), load_state_positions())
        for label, g, pct in agg_groups:
            tr = (g["times"][0] if g["times"] else "")
            L.append(f"### {label}（提及 {g['count']} 次，占比 {pct}%）{tr}")
            for s in g["samples"]:
                L.append(f"- {s}")
            L.append("")
        # ② 全量发言逐条展示（与网页端 docs/index.html 完全一致：posts 全量、内容不截断）
        L.append(f"### 📄 全部发言（共 {today_count} 条）")
        for p in posts:
            pic = " [图]" if "![图片]" in p.get("content", "") else ""
            q = f"  ⊳ {p['quote']}" if p.get("quote") else ""
            L.append(f"- ({p.get('time','')}){pic} {p.get('content','')}{q}")
            L.append("")
    else:
        # 非聚合（≤阈值）：全量逐条，去掉 300 字截断，与网页一致
        for p in posts:
            pic = " [图]" if "![图片]" in p.get("content", "") else ""
            q = f"  ⊳ {p['quote']}" if p.get("quote") else ""
            L.append(f"- ({p.get('time','')}){pic} {p.get('content','')}{q}")
            L.append("")

    # ⑤ 投资风格分析（读 investor_profile.json）
    prof = load_investor_profile()
    if prof:
        L.append("## 🧠 投资风格分析")
        L.append("> 📏 增量更新指引：仅当今日发言确有新依据时才修订对应维度，无变化不强行重写；单维度修订建议 ≤150 字。")
        L.append("")
        L.append(prof)
        L.append("")
        L.append("> ⚠️ 本板块由 Actions 全自动增量更新（复用当日发言与今日总览），每次仅在内容足够支撑时才改动。")
        L.append("")

    # ⑥ 昵称映射表（规律 + 映射）
    L.append("## 🏷️ 昵称映射表")
    rules = rules_to_text()
    if rules:
        L.append("### 📖 昵称规律（供 AI 判断新昵称时参考）")
        L.append(rules)
        L.append("")
    L.append("### 📋 已收录映射")
    L.append("| 昵称 | 对应名称 |")
    L.append("|------|----------|")
    for k, v in load_state_nicknames().items():
        L.append(f"| {k} | {v} |")
    L.append("")

    # 待确认建议区（LLM 产出，不自动写 state）
    L.append("> ⚠️ 以下为 LLM **建议**，未自动写入状态文件。请人工确认后，本地编辑 `state.json` 的 `nickname_map` / `positions`，或 `nickname_rules.json` 的 `rules` 并 push 生效。")
    L.append("")
    if analysis.get("new_positions"):
        L.append("## 持仓建议（待你确认）")
        for p in analysis["new_positions"]:
            L.append(f"- **{p.get('name','?')}**（{p.get('code','无代码')}）"
                     f"〔{p.get('action','?')}〕— 依据：{p.get('evidence','')}")
        L.append("")
    if analysis.get("new_nicknames"):
        L.append("## 新昵称映射建议（待你确认）")
        for k, v in analysis["new_nicknames"].items():
            L.append(f"- `{k}` = {v}")
        L.append("")
    if analysis.get("new_rules"):
        L.append("## 新昵称规律建议（待你确认）")
        for r in analysis["new_rules"]:
            L.append(f"- 【{r.get('type','?')}】{r.get('rule','')} ｜示例：{r.get('examples','')} ｜依据：{r.get('evidence','')}")
        L.append("")

    L.append(f"\n*🤖 自动生成于 {ts} ｜ 豆瓣楼主发言追踪*")
    md = "\n".join(L)
    # 图片相对路径 → 公网绝对 URL（仓库 md 渲染可用；commit 后即生效，无 404 窗口）
    md = re.sub(r'!\[([^\]]*)\]\((data/images/[^)]+)\)',
                r'![\1](https://raw.githubusercontent.com/homjanon/douban-tracker/main/\2)',
                md)
    return md


# 缓存在 main 中注入，避免重复 load_state
_STATE_CACHE = {}


def load_state_positions():
    return _STATE_CACHE.get("positions", {"positions": []})


def load_state_nicknames():
    return _STATE_CACHE.get("nickname_map", {})


def _pos_count():
    return len(_STATE_CACHE.get("positions", {}).get("positions", []))


# ============ 主流程 =========
def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(REPORT_DIR, exist_ok=True)

    st = load_state()
    _STATE_CACHE["positions"] = st["positions"]
    _STATE_CACHE["nickname_map"] = st["nickname_map"]
    print(f"[状态] 上次游标: {st['last_cursor'][:16] or '无'} ｜ 昵称 {len(st['nickname_map'])} ｜ 持仓 {len(st['positions']['positions'])}")

    # 1. 抓取
    posts = scrape_user()
    print(f"[抓取] 总 {len(posts)} 条（已按当日 date 过滤，方案A：每日0点起当日全量）")

    # 2. 当日全量展示：scrape_user 已按 date==today 过滤，直接采用全量
    #    （不再用 last_cursor 二次裁剪，避免丢弃 0 点至上次运行之间的当日发言）
    display = posts
    showing_fallback = (len(display) == 0) and bool(posts)

    # 2.5 发言图片下载（方案B：绕过豆瓣防盗链，入库同源加载）
    img_n = download_post_images(display, DATA_DIR)
    if img_n:
        print(f"[图片] 已下载/引用 {img_n} 张到 data/images/")

    # 3. 研判（纯文本，无图片识别）
    name = os.getenv("DOUBAN_TARGET_USER", "楼主")
    summary = daily_summary({"name": name, "posts": display})
    print(f"[归纳] {summary}")
    analysis = analyze_positions_and_nicknames(display, st["nickname_map"], st["positions"])
    overview = build_daily_overview(display, st["nickname_map"], st["positions"])
    # 查价：对研判出的标的补实时价格
    for p in analysis["new_positions"]:
        if p.get("code"):
            q = query_stock(p["code"])
            if q:
                p["price"] = q.get("price", "")
                p["change"] = q.get("change", "")
                p["price_source"] = q.get("source", "")

    # 4. 持仓追踪动态更新（复用今日操作板块 + 阀门 + 卖出两阶段）
    today = now.strftime("%Y-%m-%d") if False else datetime.datetime.now(CST).strftime("%Y-%m-%d")
    pos_changes, pos_blocked = apply_position_updates(st, overview, today)
    if pos_blocked:
        print(f"[持仓更新] 🚫 熔断触发，本次持仓变更未回写（{pos_changes}）")
    else:
        for c in pos_changes:
            print(f"[持仓更新] {c}")

    # 5. 投资风格画像全自动增量更新（复用今日总览输出里的 profile_updates，有依据才改）
    prof_changes = update_investor_profile(overview, display, today)
    # 消费后立即移除内部字段，避免 profile_updates 泄露进 latest.json/前端
    overview.pop("profile_updates", None)
    # 污染护栏结果单独取出（不放进 overview，避免 5 子板块结构被前端误渲染）
    overview_warnings = overview.pop("overview_warnings", []) or []
    for c in prof_changes:
        print(f"[画像更新] {c}")

    # 5.1 画像演化观测（2026-09-21 新增）：读 investor_history.json 输出逐日演化
    # 指标。纯 Python 计算，不调 LLM、不消耗额度、不阻断主流程。
    # 必须在 update_investor_profile() 之后调用——它刚把今日快照写入 history，
    # 置于此处可让本次运行的结果也纳入窗口，反映的是最新状态。
    # 只记录、不告警（画像本就是重写式修订，长度变化不等于故障）。
    profile_drift = detect_profile_drift()

    # 6. 累计存档数更新（基于发言 id 跨运行去重，只累加本次新见到的，避免同日重复计）
    seen_ids = set(st.get("_seen_ids", []))
    fresh = [p for p in display if p.get("id") and p["id"] not in seen_ids]
    st["total_archived"] = st.get("total_archived", 0) + len(fresh)
    # 保留最近 500 个 id 用于去重，防止无限膨胀
    st["_seen_ids"] = list((seen_ids | {p["id"] for p in display if p.get("id")}))[-500:]

    # 6.5 实时查价注入持仓（腾讯/天天基金，复用 query_stock）
    enrich_prices(st["positions"])

    # 6.6 持仓字段提纯（防 LLM 写长文本，统一提及列格式：成本→约xx；动态→截断/清空）
    for p in st["positions"]["positions"]:
        p["cost_price"] = _clean_cost_price(p.get("cost_price", ""))
        p["last_note"] = _clean_last_note(p.get("last_note", ""))

    # 7. 写 latest.json（6 板块结构；持仓/画像已自动增量更新并透明记录）
    now = datetime.datetime.now(CST)
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    latest = {
        "fetched_at": ts,
        # 本轮实际生效的 LLM 后端（2026-09-17 新增）：None 表示四个后端全失败、已回退摘录。
        # 用途：08-26/09-13/09-16 三次全空故障时无法从产物反查故障方，此项即为追溯入口。
        "llm_backend": get_last_backend(),
        "user": {"name": name, "count": len(display)},
        "today_count": len(display),
        "total_archived": st["total_archived"],
        "showing_fallback": showing_fallback,
        "daily_summary": summary,
        "overview": overview,                       # 今日总览 5 子板块
        "overview_warnings": overview_warnings,     # 画像污染预警（空=正常；非空表示 LLM 疑似复述画像）
        "positions": st["positions"],              # 持仓追踪（已动态更新）
        "investor_profile": load_investor_profile(),  # 投资风格分析（已增量更新）
        "nickname_rules": load_nickname_rules(),      # 昵称规律（结构化列表）
        "nickname_map": st["nickname_map"],           # 已收录映射
        # 个股收益（2026-11-11 新增）：由人工反推写入 state.json，此处只透传，不参与 LLM 生成。
        # 键集是固定的，漏了这一行 CI 重建 latest.json 时字段会静默丢失，前端折叠区就空了。
        "stock_pnl": st.get("stock_pnl", []),
        "stock_pnl_note": st.get("stock_pnl_note", ""),
        "pending_positions": analysis["new_positions"],    # 待确认（LLM 研判辅助参考）
        "pending_nicknames": analysis["new_nicknames"],    # 待确认
        "pending_rules": analysis["new_rules"],            # 待确认（昵称规律建议）
        "applied_position_changes": [] if pos_blocked else pos_changes,  # 本次自动持仓变更（审计）
        "applied_profile_update": prof_changes,      # 本次自动画像变更（审计）
        "profile_drift": profile_drift,              # 画像演化指标（纯观测，不告警）
        "mentions": analysis["mentions"],
        "aggregated": aggregate_posts(display, st["nickname_map"], st["positions"]) if len(display) > AGGREGATE_THRESHOLD else None,
        "posts": display,
    }
    with open(f"{DATA_DIR}/latest.json", "w", encoding="utf-8") as f:
        json.dump(latest, f, ensure_ascii=False, indent=2)

    # 8. 写 reports（6 板块）
    md = build_report(ts, name, summary, display, analysis, overview, len(display), st["total_archived"])
    with open(f"{REPORT_DIR}/{now.strftime('%Y-%m-%d')}.md", "w", encoding="utf-8") as f:
        f.write(md)

    # 9. 更新游标 + 累计数 + 持仓/画像（已在上游自动回写）
    if display:
        st["last_cursor"] = max((p.get("date", "") + p.get("sortable_time", "") for p in display))
    st["updated_at"] = ts
    save_state(st)

    # 9.5 清理超过 KEEP_IMG_DAYS 天的旧图片目录（按日期子目录，不依赖 mtime）
    removed = cleanup_old_images(DATA_DIR, keep_days=KEEP_IMG_DAYS)
    if removed:
        print(f"[图片] 清理 {removed} 个超过 {KEEP_IMG_DAYS} 天的旧图片目录/文件")

    print(f"[完成] data/latest.json(6板块) + reports/{now.strftime('%Y-%m-%d')}.md 已生成；"
          f"昵称→{len(st['nickname_map'])} 持仓→{len(st['positions']['positions'])}"
          f"｜ 持仓变更 {len(pos_changes)} 条（{'熔断' if pos_blocked else '已回写'}）"
          f"｜ 画像变更 {len(prof_changes)} 项")


if __name__ == "__main__":
    main()
