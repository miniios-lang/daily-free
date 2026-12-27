#!/usr/bin/env python3
"""oodata 每日限免自动采集：抓 https://apps.oodata.net/rss.xml 当天新帖，
提取官方 App Store / 兑换 / Epic / Steam 游戏 / Google Play / TestFlight /
GitHub 仓库链接合并进 data.json 当天批次。

跳过规则:
  - 吐槽帖: 没有官方应用/兑换链接 (只有开发者页、纯文字吐槽等)
  - 汇总帖: 标题含汇总/合集/清单/回顾等, 或一篇含 9 个以上不同应用
    (oodata 正常批次一帖最多 4 个应用, 2026-12-27 两帖各 4 个本体限免
     被旧的 >=4 阈值整帖误杀漏采 8 条; 4-8 个逐个核实价格/内购后收)
  - 推广链接: 只认 apps.apple.com 应用/兑换、Epic/Steam 游戏、play.google.com、
    testflight.apple.com/join、github.com 仓库官方链接, kee.so/t.me/promies.net
    等第三方跳转与推广域名一律不采
  - TestFlight: 核实 join 页应用名与名额状态, 满员/暂不接受也收 (betaStatus 标签展示),
    已结束/过期/无应用名跳过, 按 join code 近7天去重
    (oodata 为中文源, 不受自动检索的中文过滤限制)
  - GitHub: 只取仓库根 (issues/releases 等子路径归一到仓库), 查 star/语言/许可证,
    按仓库全名近7天去重, 已归档或查不到的跳过
  - Steam: 核实现价免费且有原价 (限时免费), 长期免费/现价非 0 跳过, 按 app id 近7天去重
  - Epic: 认 /p/、/bundles/、/product/ 商品链接 (含语言前缀), 按 slug 近7天去重;
    查官方免费活动接口核实免费与截止, 核实不到的跳过 (商品页/GraphQL 对机房 IP 403,
    DLC 等不在免费活动接口内的条目无法核实, 不收)
  - 上述四类单轮各上限 5 条
  - 官网福利: 帖内非商店外链 (路径/标题含 offer/promo/giveaway/优惠码等) 打开核实,
    页面须同时有免费与优惠码/$0/原价对照, 合格进福利推荐 (platform=web), 单轮上限 3 条;
    kee.so/t.me/promies/apphunt 等已知第三方域名与查 key/反馈群类链接不采
  - 兑换链接: 核实应用本体价格 (iTunes Lookup 国区/美区), 价格不是 0 的跳过不收
类型判定: 标题 #内购限免/#IAP -> 内购限免; #本体限免/#LTF -> 本体限免;
  带兑换链接 -> 兑换链接 (同时标内购的按内购限免收, 领取链接用兑换链接)。
去重: 与近7天已有条目按稳定键去重（兑换新码例外）; 无新增不改文件。

用法: python3 oodata_collect.py [--dry-run] [--date YYYY-MM-DD]
"""
import datetime, html, json, re, sys
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import collect as C
import common

TZ = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).parent
RSS = "https://apps.oodata.net/rss.xml"
NS = {"c": "http://purl.org/rss/1.0/modules/content/"}
SUMMARY_WORDS = ("汇总", "合集", "清单", "回顾", "往日", "昨日限免", "今日限免汇总", "限免汇总")

APP_RE = re.compile(r"^https://apps\.apple\.com/(?:([a-z]{2})/)?app/(?:[^/]+/)?id(\d+)")
REDEEM_RE = re.compile(r"^https://apps\.apple\.com/redeem/?\?id=(\d+)&code=([A-Za-z0-9]+)")
EPIC_RE = re.compile(r"^https://store\.epicgames\.com/(?:[a-z]{2}(?:-[A-Za-z]{2,4})?/)?"
                     r"(p|bundles|product)/([A-Za-z0-9][A-Za-z0-9-]*)")
STEAM_RE = re.compile(r"^https://store\.steampowered\.com/app/(\d+)")
PLAY_RE = re.compile(r"^https://play\.google\.com/store/apps/details\?id=([A-Za-z0-9._]+)")
TF_RE = re.compile(r"^https://testflight\.apple\.com/join/([A-Za-z0-9]{6,})")
GH_RE = re.compile(r"^https://(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9._-]+?)(?:\.git)?(?:[/?#].*)?$")
# github.com 一级路径保留字, 不是仓库 owner
GH_RESERVED = {"settings", "marketplace", "explore", "topics", "trending", "search",
               "login", "signup", "features", "pricing", "about", "orgs", "users",
               "sponsors", "notifications", "pulls", "issues", "codespaces", "apps",
               "collections", "events", "gists", "new", "organizations", "site"}
MAX_NEW_EACH = 5  # TestFlight/GitHub/Steam/Epic 单轮各上限
MAX_NEW_WEB = 3   # 官网福利单轮上限
# 已知第三方/跳转/商店域名: 不是官网福利, 不走 web 补漏
WEB_SKIP_HOSTS = ("apps.apple.com", "testflight.apple.com", "github.com",
                  "store.epicgames.com", "store.steampowered.com", "play.google.com",
                  "kee.so", "t.me", "promies.net", "www.promies.net", "apphunt.app",
                  "apps.oodata.net", "oodata.net", "x.com", "twitter.com",
                  "cdn4.telesco.pe", "youtube.com", "www.youtube.com")
WEB_HINT_RE = re.compile(r"offer|promo|giveaway|freebie|优惠码|兑换码|福利|免费领|限时免费", re.I)


def fetch_posts():
    raw = C.fetch(RSS)
    root = ET.fromstring(raw.encode("utf-8"))
    posts = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(TZ)
        body = it.findtext("c:encoded", namespaces=NS) or it.findtext("description") or ""
        links = [html.unescape(u) for u in re.findall(r'href="([^"]+)"', html.unescape(body))]
        posts.append(dict(title=title, link=link, pub=pub, links=links,
                          hints=extract_hints(body)))
    return posts


def extract_hints(body):
    """从帖子正文提取每个链接前的中文说明: {url: 中文说明}
    正文格式: 应用名 中文说明 #标签 链接 应用名2 中文说明2 链接2 ..."""
    text = re.sub(r"<[^>]+>", " ", html.unescape(body or ""))
    text = re.sub(r"\s+", " ", text)
    hints = {}
    parts = re.split(r"(https?://\S+)", text)
    for i in range(1, len(parts), 2):
        url = parts[i].rstrip("）)。,，")
        seg = parts[i - 1] if i >= 1 else ""
        seg = seg.split("oO Links")[0]
        seg = re.sub(r"#[A-Za-z\u4e00-\u9fff]+", " ", seg)
        seg = re.sub(r"\[[^\]]*\]", " ", seg)
        seg = seg.replace("Redeem 限量兑换", " ").replace("Auto-Unlock 自动解锁", " ")
        seg = seg.split("...")[-1]  # 去掉站点标题前缀「限免应用 & ...」
        m = re.search(r"[\u4e00-\u9fff].*$", seg)
        if m:
            hint = re.sub(r"\s+", " ", m.group(0)).strip(" -·：:")
            if hint:
                hints[url] = hint
                # 同一应用的兑换/应用链接互通说明
                aid = re.search(r"(?:/id|id=)(\d{6,})", url)
                if aid:
                    hints.setdefault("id:" + aid.group(1), hint)
    return hints


def classify(post):
    """返回 (条目链接列表[(url,类型)], 跳过原因或None)"""
    apps, redeems, games, plays, betas, repos, webs = {}, {}, {}, {}, {}, {}, {}
    for u in post["links"]:
        m = EPIC_RE.match(u)
        if m:
            slug = m.group(2).lower()
            games["epic:" + slug] = f"https://store.epicgames.com/{m.group(1)}/{slug}"
            continue
        m = STEAM_RE.match(u)
        if m:
            games["steam:" + m.group(1)] = f"https://store.steampowered.com/app/{m.group(1)}"
            continue
        m = TF_RE.match(u)
        if m:
            betas[m.group(1)] = f"https://testflight.apple.com/join/{m.group(1)}"
            continue
        m = GH_RE.match(u)
        if m and m.group(1).lower() not in GH_RESERVED and m.group(2) not in (".", ".."):
            repos[f"{m.group(1)}/{m.group(2)}".lower()] = \
                f"https://github.com/{m.group(1)}/{m.group(2)}"
            continue
        m = PLAY_RE.match(u)
        if m:
            plays[m.group(1)] = f"https://play.google.com/store/apps/details?id={m.group(1)}"
            continue
        m = REDEEM_RE.match(u)
        if m:
            redeems[m.group(1)] = f"https://apps.apple.com/redeem?id={m.group(1)}&code={m.group(2)}"
            continue
        m = APP_RE.match(u)
        if m:
            # 保留地区段（港区/日区等链接别剥成无地区，否则地区判定丢失）
            seg = f"{m.group(1)}/" if m.group(1) else ""
            apps[m.group(2)] = f"https://apps.apple.com/{seg}app/id{m.group(2)}"
            continue
        # 官网福利候选: 非已知域名外链, 路径或标题带活动信号
        hm = re.match(r"^https://([^/]+)(/[^?#]*)?", u)
        if hm and hm.group(1).lower() not in WEB_SKIP_HOSTS:
            path = hm.group(2) or "/"
            if WEB_HINT_RE.search(path) or WEB_HINT_RE.search(post["title"]):
                if not re.search(r"/(find|search|login|signup|support|feedback)", path, re.I):
                    webs[u.split("#")[0]] = u.split("#")[0]
    ids = list(dict.fromkeys(list(apps) + list(redeems)))
    if ids:
        # 同帖已有应用/兑换链接时, 外链多为开发者站或帖内其他推广,
        # 再生成福利条目会与应用条目重复且链接对不上 (2026-12-27 Vape 脏条目两次被采回)
        webs = {}
    if not ids and not games and not plays and not betas and not repos and not webs:
        return [], "无官方应用/兑换链接（吐槽或推广帖）"
    if any(w in post["title"] for w in SUMMARY_WORDS):
        return [], "汇总帖"
    if len(ids) + len(games) + len(plays) + len(betas) + len(repos) >= 9:
        # 一帖多应用的兑换批次（如 APPRAVEN 一帖 4 个终身版兑换）不是汇总帖:
        # 只采其中的兑换链接，其余条目防汇总帖把过期旧条目带进来
        if not redeems:
            return [], "汇总帖"
        ids = [i for i in ids if i in redeems]
        games, plays, betas, repos, webs = {}, {}, {}, {}, {}
    if "内购限免" in post["title"] or "#IAP" in post["title"]:
        typ = "内购限免"
    elif "本体限免" in post["title"] or "#LTF" in post["title"]:
        typ = "本体限免"
    else:
        typ = None
    out = []
    for app_id in ids:
        if app_id in redeems:
            out.append((redeems[app_id], typ or "兑换链接", "ios"))
        else:
            out.append((apps[app_id], typ or "内购限免", "ios"))
    for url in games.values():
        out.append((url, "本体限免", "game"))
    for url in plays.values():
        out.append((url, typ or "本体限免", "android"))
    for url in betas.values():
        out.append((url, "内测", "testflight"))
    for url in repos.values():
        out.append((url, "开源推荐", "github"))
    for url in webs.values():
        out.append((url, "网页推荐", "web"))
    return out, None


# 用户确认兑换价格非 0、本体价核实不到的条目, 不再收录
SKIP_APP_IDS = {"6759488698"}  # AI Rizz & Dating Coach: Z


def redeem_price(app_id):
    """兑换链接应用本体价: 返回 (最高价, 显示价); 查不到返回 (None, "")"""
    best, label = None, ""
    for country in ("cn", "us"):
        r = C.lookup_one(app_id, country)
        if r:
            price = r.get("price") or 0
            if best is None or price > best:
                best, label = price, r.get("formattedPrice", "")
    return best, label


def app_id_of(url):
    m = re.search(r"(?:/id|id=)(\d{6,})", url or "")
    return m.group(1) if m else ""


def key_of(url):
    """去重键: TestFlight join code / GitHub 仓库全名 / Steam app id /
    Epic slug / Play 包名 / App Store id, 其余用链接本身。"""
    u = url or ""
    m = TF_RE.match(u)
    if m: return "tf:" + m.group(1)
    m = GH_RE.match(u)
    if m: return "gh:" + f"{m.group(1)}/{m.group(2)}".lower()
    m = STEAM_RE.match(u)
    if m: return "steam:" + m.group(1)
    m = EPIC_RE.match(u)
    if m: return "epic:" + m.group(2).lower()
    m = PLAY_RE.match(u)
    if m: return "play:" + m.group(1)
    if u.startswith("https://") and not app_id_of(u):
        return "web:" + u.rstrip("/").lower()
    return app_id_of(u) or u


def collect_testflight(url, hint):
    """核实 join 页: 返回条目或 (None, 跳过原因)。
    名额不限: 满员/暂不接受也收 (betaStatus 标签展示), 已结束/过期/无应用名跳过。"""
    try:
        page = C.fetch(url)
    except Exception as ex:
        return None, f"join 页打不开 {ex}"
    name = C.testflight_name(page)
    if not name:
        return None, "join 页无应用名（可能已关闭）"
    status = C.testflight_status(page)
    if status in ("expired", "ended"):
        return None, f"{name} 测试已结束/过期"
    e = C.blank()
    e.update(platform="testflight", source="TestFlight", type="内测", price="内测",
             claimUrl=url, deal="TestFlight 公开内测", name=name,
             betaStatus=status)
    icon = re.search(r"app-icon[^>]*background-image:\s*url\((https://[^)]+)\)", page)
    if icon:
        e["icon"] = icon.group(1)
    intro = C.og(page, "description")
    if C.has_cjk(hint):
        e["description"] = C.trunc(hint)
    elif intro and not re.match(r"^(适用于|Available for)\b", intro):
        e["description"] = C.trunc(intro)
    else:
        e["description"] = "TestFlight 内测，点链接在 TestFlight 里接受邀请即可安装，名额有限、满了就进不去。"
    return e, None


def collect_github(url, hint):
    """查 GitHub API 核实仓库: 返回条目或 (None, 跳过原因)。"""
    m = GH_RE.match(url)
    owner, repo = m.group(1), m.group(2)
    try:
        d = C.fetch_json(f"https://api.github.com/repos/{owner}/{repo}")
    except Exception as ex:
        return None, f"GitHub API 查不到仓库 {ex}"
    if d.get("archived"):
        return None, f"{owner}/{repo} 已归档"
    e = C.blank()
    lic = (d.get("license") or {}).get("spdx_id") or ""
    e.update(platform="github", source="GitHub", type="开源推荐", price="开源免费",
             claimUrl=f"https://github.com/{d.get('full_name') or owner + '/' + repo}",
             name=d.get("name") or repo, developer=(d.get("owner") or {}).get("login") or owner,
             icon=f"https://github.com/{owner}.png",
             rating=f"★ {d.get('stargazers_count', 0):,}",
             category=d.get("language") or "开源项目",
             deal=f"{lic} 开源" if lic and lic != "NOASSERTION" else "开源项目",
             description=C.trunc(d.get("description") or ""))
    if C.has_cjk(hint) and not C.has_cjk(e["description"]):
        e["description"] = C.trunc(hint)
    return e, None


def collect_web(url, hint, title):
    """官网福利核实: 打开活动页, 须同时有免费信号与优惠码/$0/原价对照。
    返回条目或 (None, 跳过原因)。"""
    try:
        page = C.fetch(url)
    except Exception as ex:
        return None, f"活动页打不开 {ex}"
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ",
                  re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)))
    text = html.unescape(text)
    if not re.search(r"free|免费|\$0\.00|0\s*元", text, re.I):
        return None, "活动页无免费信号"
    code_m = re.search(r"(?:promo code|优惠码|兑换码|code)[:：\s]*([A-Z0-9]{4,20})", text, re.I) \
        or re.search(r"(?:promo code|优惠码|兑换码)[:：\s]*([A-Z0-9]{4,20})", title, re.I)
    orig_m = re.search(r"(?:instead of|原价|regularly|was)\s*\$?([0-9]+(?:\.[0-9]{2})?)", text, re.I)
    if not code_m and "$0.00" not in text and not orig_m:
        return None, "活动页无优惠码/$0/原价对照, 无法核实福利"
    # 截止日: until 26 December 2026 / 2026-12-26 / 12月26日截止
    free_until = ""
    dm = re.search(r"until\s+(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{4})", text, re.I)
    if dm:
        months = {m: i + 1 for i, m in enumerate(
            ["January", "February", "March", "April", "May", "June", "July",
             "August", "September", "October", "November", "December"])}
        free_until = f"{dm.group(3)}-{months[dm.group(2).title()]:02d}-{int(dm.group(1)):02d}"
    else:
        dm = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", text)
        if dm:
            free_until = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
    # 名称: 帖子标题去标签/优惠码段, 兜底 og:title
    name = re.split(r"Promo Code|优惠码|兑换码", title)[0]
    name = re.sub(r"\[[^\]]*\]", " ", name)
    name = re.sub(r"#\S+", " ", name)  # 去掉 #IAP #内购限免 等帖子标签
    name = re.sub(r"\s+", " ", name).strip(" -·：:")
    if not name:
        name = C.og(page, "title") or url
    e = C.blank()
    host = re.match(r"^https://([^/]+)", url).group(1)
    deal = "官网限时免费"
    if code_m:
        deal = f"优惠码 {code_m.group(1).upper()} · 官网免费"
    if orig_m:
        deal += f"（原价 ${orig_m.group(1)}）"
    desc = hint if C.has_cjk(hint) else ""
    extra = []
    if code_m:
        extra.append(f"优惠码 {code_m.group(1).upper()}，结账时填入（或活动页已自动填好）")
    if free_until:
        extra.append(f"{free_until} 截止")
    extra.append("领取以官网活动页为准")
    description = (desc + "。" if desc else "") + "；".join(extra) + "。"
    e.update(platform="web", source="官网", type="网页推荐", price="免费",
             claimUrl=url, name=name[:60], deal=deal,
             originalPrice=f"${orig_m.group(1)}" if orig_m else "",
             freeUntil=free_until, description=C.trunc(description),
             icon=f"https://{host}/favicon.ico", category="福利推荐")
    if "mac" in (title + text[:500]).lower():
        e["devices"] = ["Mac"]
    return e, None


def find_hint(post, url):
    hints = post.get("hints", {})
    hint = hints.get(url) or hints.get("id:" + app_id_of(url), "")
    if hint:
        return hint
    # 帖内链接带子路径/参数时与归一链接互通说明
    return next((v for k, v in hints.items()
                 if k.startswith(url) or url.startswith(k.split("?")[0])), "")


def main():
    dry = "--dry-run" in sys.argv
    target = None
    if "--date" in sys.argv:
        target = sys.argv[sys.argv.index("--date") + 1]
    now = datetime.datetime.now(TZ)
    day_date = target or now.strftime("%Y-%m-%d")

    data = common.load_data()
    day = next((d for d in data.get("days", []) if d["date"] == day_date), None)
    # 全部板块统一去重口径：近 7 天（含今日）收录过就跳过，超 7 天才可再收；
    # 兑换链接新码例外（见 common.find_recent_dup）

    posts = fetch_posts()
    todo, seen_ids = [], set()
    for p in posts:
        # 跨午夜补漏: 昨日 23:30 后发的帖子赶不上当日最后一轮(:37)，
        # 次日首轮一并采进今日刊，去重防重复
        pub_date = p["pub"].strftime("%Y-%m-%d")
        yesterday = (datetime.date.fromisoformat(day_date)
                     - datetime.timedelta(days=1)).isoformat()
        if pub_date != day_date and not (
                pub_date == yesterday and p["pub"].hour == 23
                and p["pub"].minute >= 30):
            continue
        entries, skip = classify(p)
        if skip:
            print(f"跳过 [{skip}] {p['pub']:%H:%M} {p['title'][:60]}")
            continue
        for url, typ, board in entries:
            aid = key_of(url)
            if aid in seen_ids:
                print(f"跳过 [本轮重复] {url}")
                continue
            dup = common.find_recent_dup(data, url, day_date)
            if dup:
                print(f"跳过 [近7天已收录 {dup[0]}] {url}")
                continue
            seen_ids.add(aid)
            todo.append((url, typ, board, p))

    if not todo:
        # 轻量路径: 本轮只发了 1 次 RSS 请求, 无新帖直接退出, 不逐个核实
        print(f"{day_date} 无新增（仅 RSS 1 次请求），不改文件")
        return
    # 批量预查全部待采应用的国区/美区信息: 2 次请求代替逐个 2N 次
    ids = [app_id_of(u) for u, _, _, _ in todo if app_id_of(u)]
    if ids:
        C.lookup_many(ids, "cn"); C.lookup_many(ids, "us")
        print(f"批量 Lookup {len(ids)} 个应用（国区+美区共 2 次请求）")

    fresh = []
    capped = {"testflight": 0, "github": 0, "steam": 0, "epic": 0, "web": 0}
    for url, typ, board, p in todo:
        cap_key = board if board in capped else \
            ("steam" if STEAM_RE.match(url) else "epic" if EPIC_RE.match(url) else None)
        cap_max = MAX_NEW_WEB if cap_key == "web" else MAX_NEW_EACH
        if cap_key and capped[cap_key] >= cap_max:
            print(f"跳过 [单轮上限 {cap_max} 条，下轮再采] {url}")
            continue
        if "redeem" in url:
            aid = app_id_of(url)
            if aid in SKIP_APP_IDS:
                print(f"跳过 [兑换价格非0，用户确认不收] {url}")
                continue
            price, label = redeem_price(aid)
            if price:
                print(f"跳过 [兑换链接本体价格非0: {label}] {url}")
                continue
        hint = find_hint(p, url)
        if board == "testflight":
            e, why = collect_testflight(url, hint)
            if e is None:
                print(f"跳过 [TestFlight {why}] {url}")
                continue
        elif board == "web":
            e, why = collect_web(url, hint, p["title"])
            if e is None:
                print(f"跳过 [官网福利 {why}] {url}")
                continue
        elif board == "github":
            e, why = collect_github(url, hint)
            if e is None:
                print(f"跳过 [GitHub {why}] {url}")
                continue
        else:
            e = C.collect(url, board, typ if typ != "兑换链接" else None, desc_hint=hint)
            if e.get("_skip") == "内购清单无0元项" and re.search(
                    r"claim lifetime|领取终身|登录[^，。]{0,6}领|sign in[^，。]{0,20}claim|offer=",
                    p["title"] + " " + hint + " " + " ".join(p["links"]), re.I):
                # 应用内登录领取终身版 (如 Ambry ?offer=newyear): 商店内购清单
                # 本来就没有 0 元项, 靠帖子明示的领取方式核实, 不按无0元项跳过
                # (2026-12-27 Ambry 漏采根因)
                del e["_skip"]
                e["type"] = "内购限免"
                e["deal"] = "登录领取终身版（以应用内提示为准）"
                e["offerKind"] = "lifetime"
            if e.get("_skip"):
                print(f"跳过 [{e['_skip']}] {e.get('name')} {url}"); continue
        if "redeem" in url:  # redeem 结构一律标兑换链接，不按帖子内购标注
            e["source"] = "App Store"
            e["type"] = "兑换链接"
            e["deal"] = "点链接直接兑换，先到先得"
        if not e.get("name") or e["name"].startswith("（抓取失败"):
            print(f"跳过 [核实不到应用信息] {url}")
            continue
        if board == "android":
            if e.get("price") != "免费":
                print(f"跳过 [Play 现价非0: {e.get('price')}] {url}")
                continue
            if "海外" not in e.get("description", ""):
                e["description"] = (e["description"] + " 需海外 Google Play 账号领取。").strip()
        if STEAM_RE.match(url):
            # 只收限时免费: 现价 0 且有原价; 长期免费游戏无原价, 现价非 0 的折扣也不收
            if e.get("price") != "免费" or not e.get("originalPrice"):
                print(f"跳过 [Steam 非限时免费: 现价 {e.get('price')} 原价 {e.get('originalPrice') or '无'}] {url}")
                continue
            if C.has_cjk(hint) and not C.has_cjk(e.get("description", "")):
                e["description"] = C.trunc(hint)
        if EPIC_RE.match(url):
            # 只收官方免费活动接口核实到的免费游戏 (from_epic 已填截止日);
            # 核实不到可能是付费/折扣/DLC, 不冒充本体限免
            if not e.get("freeUntil"):
                print(f"跳过 [Epic 免费活动接口未核实到] {url}")
                continue
            if C.has_cjk(hint) and not C.has_cjk(e.get("description", "")):
                e["description"] = C.trunc(hint)
        if cap_key:
            capped[cap_key] += 1
        fresh.append(e)
        print(f"新增 [{e['platform']}/{e['type']}] {e['name']} <- {url}")

    if dry:
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        print(f"dry-run：将新增 {len(fresh)} 条，未写文件")
        return
    if not fresh:
        print("无可新增条目，不改文件")
        return

    if day is None:
        day = {"date": day_date, "updatedAt": "", "apps": []}
        data.setdefault("days", []).append(day)
    day["apps"] = fresh + day["apps"]
    day["updatedAt"] = now.strftime("%Y-%m-%d %H:%M")
    data["days"].sort(key=lambda d: d["date"], reverse=True)
    latest = data["days"][0]
    common.save_data(data)
    print(f"已写入 data.json：{day_date} 新增 {len(fresh)} 条，共 {len(day['apps'])} 条")


if __name__ == "__main__":
    main()
