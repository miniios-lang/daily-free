#!/usr/bin/env python3
"""福利推荐采集：羊毛线报局 ximilo / 反斗限免 / V2EX / 曜拾 SunSift。

口径（用户 2026-12-26 确认）:
  - 只收官方活动送永久会员/终身版/软件限免/真免费领取。
  - 排除折扣、自动续费试用、绑卡、eSIM/VPS/返现、破解、抽奖、地区限定（仅美国等）。
  - 入库只取官方领取链接，剥推广参数（ref/aff/utm 等）；网盘链接不收。
  - 曜拾作发现层：回溯原始来源，官方直链才入库（聚合站链接不入库）。
  - 近 7 天去重（common.find_recent_dup，与 oodata 等渠道同口径）。
  - 每天福利总上限 6 条：ximilo ≤4、反斗 ≤3、V2EX ≤2、曜拾 ≤2，
    按今日刊已有同源条目计数，channels 每 2 小时跑也不会超。
由 channels_collect.py 以 source=welfare 并入（all 轮次自动跑），无需新 yml。
"""
import datetime, html, re
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse, urljoin

import collect as C
import common

DAILY_TOTAL_CAP = 6
SOURCE_CAPS = {"羊毛线报局": 4, "反斗限免": 3, "V2EX": 2, "曜拾": 2}
FEEDS = {
    "羊毛线报局": "https://ximilo.com/feed.xml",
    "反斗限免": "http://free.apprcn.com/feed/",
    "曜拾": "https://taiyangsol.com/feed",
}
V2EX_FEEDS = ["https://www.v2ex.com/feed/deals.xml",
              "https://www.v2ex.com/feed/create.xml"]

# 排除：折扣/续费/绑卡/违规类目/地区限定/抽奖
EXCLUDE = re.compile(
    r"折扣|优惠价|特价|秒杀|首月|绑卡|绑定信用卡|需信用卡|需要信用卡|自动续费|自动扣费|"
    r"到期续费|之后\s*\$|试用|eSIM|VPS|返现|破解|激活工具|绿色版|抽奖|话费|红包|网盘.*空间|"
    r"仅限美国|美国用户|仅限.*地区|付费席位|须付费|需要付费|邀请奖励|aff\b", re.I)
# 免绑卡/不自动续费是正面信息，先摘掉再判排除
SAFE_PHRASES = re.compile(r"未注明是否需要绑卡|是否需要绑卡未注明|免绑卡|无需绑卡|不用绑卡|不绑卡|不自动续费|不会自动续费|"
                          r"无自动续费|免信用卡|无需信用卡")
# 正面：真免费领取
POSITIVE = re.compile(
    r"永久会员|永久特别会员|终身|限免|限时免费|免费领|免费送|免费获取|免费领取|"
    r"0\s*元|→\s*0|\$\d+(?:\.\d+)?\s*→\s*0|会员.*免费|免费.*会员|"
    r"lifetime\s+free|free\s+lifetime|100%\s*(?:off|discount)", re.I)
# 聚合/中间站域名：不作官方领取链接（sharewareonsale 是授权赠送领取页，保留）
AGG_HOSTS = ("ximilo.com", "apprcn.com", "taiyangsol.com", "v2ex.com",
             "pan.quark.cn", "pan.baidu.com", "dtm-sale.com", "wzyp.cn",
             "t.me", "nodeloc.com", "linux.do", "nodeseek.com", "weibo.com", "x.com", "twitter.com")
PROMO_PARAMS = {"ref", "aff", "affiliate", "utm_source", "utm_medium",
                "utm_campaign", "utm_term", "utm_content", "from", "invite",
                "inviter", "share_id", "tracking_id"}


def strip_promo(url):
    u = urlparse(html.unescape(url or "").strip())
    path = re.sub(r"/ref/[^/]+/?$", "/", u.path)  # creativefabrica /ref/xxx
    q = [(k, v) for k, v in parse_qsl(u.query) if k.lower() not in PROMO_PARAMS]
    return urlunparse((u.scheme, u.netloc, path, "", urlencode(q), ""))


def is_official(url):
    host = urlparse(url or "").netloc.lower()
    return bool(host) and not any(host == h or host.endswith("." + h)
                                  for h in AGG_HOSTS)


def clean_text(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_deadline(text, now):
    """标题/简介里抠截止日：2026-12-28 / 12月28日截止 / 1月4日前。抠不到返回 ''。"""
    t = text or ""
    m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?\s*(?:截止|前|止|到期)", t)
    if not m:
        m = re.search(r"截止[^0-9]{0,6}(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", t)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)),
                                 int(m.group(3))).isoformat()
        except ValueError:
            return ""
    m = re.search(r"(\d{1,2})月(\d{1,2})日\s*(?:截止|前|止|到期)", t) or \
        re.search(r"截至\s*(?:20\d{2}年)?(\d{1,2})月(\d{1,2})日", t)
    if m:
        try:
            d = datetime.date(now.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return ""
        if d < now.date() - datetime.timedelta(days=30):
            d = d.replace(year=now.year + 1)
        return d.isoformat()
    return ""


def qualifies(title, desc):
    text = SAFE_PHRASES.sub("", f"{title} {desc}")
    if EXCLUDE.search(text):
        return f"排除词[{EXCLUDE.search(text).group(0)}]"
    if not POSITIVE.search(f"{title} {desc}"):
        return "无真免费信号"
    return ""


def rss_items(xml_text):
    root = ET.fromstring(xml_text)
    ns = {"c": "http://purl.org/rss/1.0/modules/content/"}
    out = []
    for it in root.findall(".//item"):
        g = lambda t: (it.findtext(t) or "").strip()
        out.append({
            "title": clean_text(g("title")), "link": g("link"),
            "desc": clean_text(g("description")),
            "content": it.findtext("c:encoded", namespaces=ns) or g("description"),
            "cats": [c.text or "" for c in it.findall("category")],
            "pub": g("pubDate"),
        })
    return out


def pub_age_days(pub, now):
    try:
        dt = parsedate_to_datetime(pub.strip())
    except (ValueError, TypeError, AttributeError):
        try:
            dt = datetime.datetime.fromisoformat(pub.strip().replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return 999
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now.tzinfo)
    return (now - dt.astimezone(now.tzinfo)).days


def detail_links(page):
    """详情页外链 [(url, 锚文本)]，已剥推广参数。"""
    out = []
    for href, txt in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
        href = strip_promo(href)
        if href.startswith("http"):
            out.append((href, clean_text(txt)))
    return out


def official_from_detail(url):
    """打开聚合详情页，取官方领取链接。ximilo 认「前往官方页面」锚文本；
    其余取第一个非聚合外链。失败返回 ''。"""
    try:
        page = C.fetch(url)
    except Exception as ex:
        print(f"跳过 [详情页抓取失败 {ex}] {url}")
        return ""
    links = detail_links(page)
    for href, txt in links:
        if "官方" in txt and is_official(href):
            return href
    for href, _txt in links:
        if is_official(href):
            return href
    return ""


def make_entry(title, desc, claim, source_label, free_until):
    e = C.blank()
    name = re.sub(r"\[[^\]]*\]", "", title).strip()
    name = re.sub(r"^限时免费获取", "", name).strip()
    e.update(platform="web", source=source_label, type="网页推荐",
             category="软件福利", price="免费", claimUrl=claim,
             name=C.trunc(name, 60), description=C.trunc(desc, 180),
             freeUntil=free_until)
    m = re.search(r"(永久[^，。；]{0,8}|终身[^，。；]{0,8}|限时免费[^，。；]{0,10}|"
                  r"免费送[^，。；]{0,12}|免费领[^，。；]{0,10})", title)
    e["deal"] = m.group(1) if m else "限时免费领取"
    if free_until:
        e["deal"] += f" · {free_until[5:].replace('-', '/')}截止"
    return e


def verify_official(claim):
    """官方页可达性 + 图标。不可达返回 None。"""
    try:
        page = C.fetch(claim)
    except Exception as ex:
        print(f"跳过 [官方页不可达 {ex}] {claim}")
        return None
    icon = C.og(page, "image")
    return urljoin(claim, icon) if icon else ""


class Welfare:
    def __init__(self, data, now):
        self.data, self.now = data, now
        self.today = now.strftime("%Y-%m-%d")
        day = next((d for d in data.get("days", []) if d["date"] == self.today), None)
        self.today_welfare = [a for a in (day or {}).get("apps", [])
                              if a.get("platform") == "web"]
        self.counts = {s: sum(1 for a in self.today_welfare
                              if a.get("source") == s) for s in SOURCE_CAPS}
        self.fresh = []
        self.stats = {}

    def room(self, source_label):
        return (len(self.today_welfare) + len(self.fresh) < DAILY_TOTAL_CAP
                and self.counts.get(source_label, 0)
                + sum(1 for e in self.fresh if e["source"] == source_label)
                < SOURCE_CAPS[source_label])

    def try_add(self, source_label, title, desc, claim, free_until):
        if not self.room(source_label):
            print(f"跳过 [今日福利达上限] {title[:50]}")
            return False
        if "apps.apple.com" in claim:
            print(f"跳过 [App Store 本体/内购限免归 iOS 渠道] {title[:50]}")
            return False
        if free_until and free_until < self.today:
            print(f"跳过 [已截止 {free_until}] {title[:50]}")
            return False
        core = re.sub(r"[\s\W_]+", "", title).lower()[:16]
        for day in self.data.get("days", []):
            if not common.in_dedup_window(day.get("date"), self.today):
                continue
            for a in day.get("apps", []):
                ac = re.sub(r"[\s\W_]+", "", a.get("name") or "").lower()
                if core and ac.startswith(core):
                    print(f"跳过 [近7天同名已收录] {title[:50]}")
                    return False
        dup = common.find_recent_dup(self.data, claim, self.today)
        if dup or any(common.dedup_keys(claim) & common.dedup_keys(e["claimUrl"])
                      for e in self.fresh):
            print(f"跳过 [近7天已收录] {title[:50]}")
            return False
        icon = verify_official(claim)
        if icon is None:
            return False
        e = make_entry(title, desc, claim, source_label, free_until)
        e["icon"] = icon
        self.fresh.append(e)
        self.stats[source_label]["added"] += 1
        print(f"新增 [福利/{source_label}] {e['name']} -> {claim}")
        return True

    def run_rss(self, source_label, cat_filter=None):
        st = self.stats[source_label] = {"found": 0, "qualified": 0, "added": 0}
        try:
            items = rss_items(C.fetch(FEEDS[source_label]))
        except Exception as ex:
            print(f"[告警] {source_label} RSS 失败: {ex}，跳过本源")
            return
        st["found"] = len(items)
        for it in items:
            if not self.room(source_label):
                break
            if cat_filter and not cat_filter(it):
                continue
            if pub_age_days(it["pub"], self.now) > 7:
                continue
            bad = qualifies(it["title"], it["desc"])
            if bad:
                print(f"跳过 [{bad}] {it['title'][:60]}")
                continue
            st["qualified"] += 1
            claim = self.resolve_claim(source_label, it)
            if not claim:
                print(f"跳过 [无官方领取链接] {it['title'][:60]}")
                continue
            self.try_add(source_label, it["title"], it["desc"], claim,
                         parse_deadline(it["title"] + it["desc"], self.now))

    def resolve_claim(self, source_label, it):
        if source_label == "反斗限免":
            # content:encoded 里已有外链，官方/授权领取页优先，网盘排除
            for href, _ in detail_links(it["content"]):
                if is_official(href):
                    return href
            return ""
        if source_label == "曜拾":
            # 发现层：详情页找原始来源，回溯聚合站再取官方；直达官方也可
            try:
                page = C.fetch(it["link"])
            except Exception as ex:
                print(f"跳过 [曜拾详情失败 {ex}] {it['title'][:50]}")
                return ""
            origin = ""
            for href, txt in detail_links(page):
                if "原始来源" in txt or "打开原文" in txt:
                    origin = href
                    break
            if not origin:
                return ""
            if is_official(origin):
                return origin
            if any(h in origin for h in ("apprcn.com", "ximilo.com")):
                return official_from_detail(origin)
            return ""  # dtm-sale/小铺等非官方来源不入库
        return official_from_detail(it["link"])  # ximilo

    def run_v2ex(self):
        label = "V2EX"
        st = self.stats[label] = {"found": 0, "qualified": 0, "added": 0}
        ns = {"a": "http://www.w3.org/2005/Atom"}
        seen_titles = set()
        for feed in V2EX_FEEDS:
            try:
                root = ET.fromstring(C.fetch(feed))
            except Exception as ex:
                print(f"[告警] V2EX feed 失败 {feed}: {ex}")
                continue
            for en in root.findall("a:entry", ns):
                if not self.room(label):
                    return
                title = clean_text(en.findtext("a:title", namespaces=ns))
                if title in seen_titles:
                    continue
                seen_titles.add(title)
                st["found"] += 1
                pub = en.findtext("a:published", namespaces=ns) or ""
                if pub_age_days(pub.replace("Z", "+0000"), self.now) > 7:
                    continue
                content = en.findtext("a:content", namespaces=ns) or ""
                desc = clean_text(content)
                # 严过滤：标题须明说永久/终身/限免，正文排除词照常
                if not re.search(r"永久会员|终身|限免|限时免费|免费送.*会员", title):
                    continue
                if re.search(r"终身码|兑换码|激活码|送\s*\d+\s*个", title):
                    print(f"跳过 [V2EX 限量码抢完失效] {title[:60]}")
                    continue
                bad = qualifies(title, desc)
                if bad:
                    print(f"跳过 [V2EX {bad}] {title[:60]}")
                    continue
                claim = next((h for h, _ in detail_links(content)
                              if is_official(h)), "")
                if not claim:
                    print(f"跳过 [V2EX 无官方外链] {title[:60]}")
                    continue
                st["qualified"] += 1
                self.try_add(label, title, desc, claim,
                             parse_deadline(title + desc, self.now))


def collect_welfare(data, now):
    w = Welfare(data, now)
    print(f"今日福利已有 {len(w.today_welfare)} 条（上限 {DAILY_TOTAL_CAP}），"
          f"分源计数 {w.counts}")
    # ximilo 只收正版软件·会员限免（AI额度/eSIM/VPS/游戏不进福利）
    w.run_rss("羊毛线报局",
              cat_filter=lambda it: any("会员限免" in c for c in it["cats"]))
    w.run_rss("反斗限免")
    w.run_v2ex()
    # 曜拾发现层：只看限时免费/终身/永久/授权类标题
    w.run_rss("曜拾", cat_filter=lambda it: bool(re.search(
        r"限时免费|终身|永久|正版授权|会员", it["title"])))
    for s, st in w.stats.items():
        print(f"[福利统计] {s}: 发现{st['found']} 合格{st['qualified']} "
              f"入库{st['added']}")
    return w.fresh
