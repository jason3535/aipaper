#!/usr/bin/env python3
"""add_article.py — 把 Anthropic/OpenAI 等机构官网的研究文章做成站内双语全文。

现有 add_paper.py 只支持 arXiv/ar5iv;本脚本用 Jina Reader(r.jina.ai)把任意文章页
渲染成干净 markdown → 解析分节/段落 → 复用 add_paper 的 DeepSeek 逐段翻译 + 贡献/局限。
写 data/<id>.json(含 srcUrl/srcLabel,无 arxiv/cites) + 插入 index.html 的 PAPERS[]。

用法:
  python add_article.py --url https://openai.com/index/deliberative-alignment/ \
    --pid openai --org OpenAI --label "OpenAI Research" --fields safety [--slug deliberative-alignment] [--title "..."]
注意:--pid 必须已在 PEOPLE 中(openai/anthropic/deepseek 等机构号已存在)。需 DEEPSEEK_API_KEY。
"""
import argparse, json, re, sys, gzip, urllib.request
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from add_paper import call, translate_section, INS_SYS, meta_zh, load_papers, ROOT, HTML, OPX
from zh_space import space_obj

def fetch_md(url):
    req = urllib.request.Request("https://r.jina.ai/" + url,
                                 headers={"User-Agent": "Mozilla/5.0", "X-Return-Format": "markdown"})
    r = OPX.open(req, timeout=120); raw = r.read()
    if r.headers.get("Content-Encoding") == "gzip": raw = gzip.decompress(raw)
    return raw.decode("utf-8", "ignore")

# 已知坑:deepmind.google 的页面开头会带产品导航菜单(Genie/Gemini/Gemma 连写的短语段),
# Jina 抓下来像正文。收录 DeepMind 后务必人工检查 full[0] 是否导航垃圾,是则整节删除并重建 absEn/absZh。
STOP = re.compile(r"^#{1,4}\s+(related|footnotes?|references|acknowledg|read the (full|rest|original|paper|report|article|blog|post)\b|share\b|citation|appendix|more news|sign up|subscribe|policy memo|authors?|contributors?|further reading|explore more|стать|more recent articles|monthly briefing|discussion about this post|our mission\b|log in\s*$)", re.I)
# read the 只认「Read the full/paper…」:裸 read the 截断过 Zvi「Read The Message Board」之后全文。share\b:裸 share 会命中「Shares of Many Classes」把 Zvi S-1 后 90% 截掉(2026-11-08)。后三个:Willison 个人站页脚(近期文章列表/$10 赞助月报)与 Substack 评论区。2026-10-25 全库清出 15 篇带这些节

"""Substack/Newsletter 站的页面骨架(订阅框、站标图、页脚版权)会被 Jina 当正文抓下来,
   而且往往正好落在第一节 —— 于是 absEn(取首节前 3 段)变成"Discover more from…/
   By subscribing you agree…",线上出现过 4 篇这样的假摘要。这里在翻译前先剥掉。"""
CHROME_SEC = re.compile(
    r"^\s*!?\[?Image\b|substackcdn\.com|substack-post-media|^\s*Ready for more\?\s*$|"
    r"^\s*Discover more from\b|\(https?://",   # 标题里带 URL 的一律是站标/订阅框(正文小标题不会这样)
    re.I)
# 2026-11 anthropic.com 改版:正文里夹「相关文章」卡片 →「Nov 6, 2026 Teaching AI to build scientific models」
# 这种「日期 + 别篇标题」的短行(无句读、≤140 字)。整行匹配,真正以日期开头的正文句子有句读/更长,不受影响。
RELATED_CARD = re.compile(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}, \d{4} [A-Z][^.!?。]{3,120}$")
CHROME_PARA = re.compile(
    r"^\s*(Discover more from\b|By subscribing,? you agree\b|Thanks for reading\b|Share this post\b|"
    r"Subscribe\s*$|Continue reading\b|©\s*\d{4}[^\n]{0,80}(Privacy|Terms|Substack)|"
    r"This site requires JavaScript|Type your email|Already have an account\?|Posted \d{1,2}(st|nd|rd|th) \w+ \d{4} at |"
    r"([a-z][\w.-]* \d[\d,]*,? ){2,}[a-z][\w.-]* \d[\d,]*\s*$|"
    r"\*\s+0[1-9]\s+\S.{0,160}$)", re.I)   # 末项(2026-12-05):anthropic.com 新版文内目录「* 02 Advantages of loss…」(补零编号 01–09 的列表项;不认 * 99/* 2024);倒数第三项:Willison 文末「Posted … · Follow me on Mastodon」;倒数第二项:Willison 标签计数行「history 42, ai 2,339, …」

def _ptext(p):
    """paras 在翻译前是纯字符串、翻译后是 {en,zh} dict —— strip_chrome 两个阶段都会被调,
    必须兼容两种形态(2026-08-09 教训:只按 dict 写,主流程翻译前调用直接 AttributeError,
    而当时的回归验证拿的是翻译后的数据,形态不对等于没验)。"""
    return p if isinstance(p, str) else (p.get("en") or "")

_NAME = lambda x: re.sub(r"\s+", " ", (x or "").replace("’", "'").strip().lower())
TOC_SEC = re.compile(r"^\s*(table of )?contents\s*$", re.I)
TOC_LINE = re.compile(r"^\s*\d+[.)]\s.{0,160}$")

def strip_masthead(secs, org_names=()):
    """2026-11-21:Substack 新版页头 = 「# 刊名」+ 一句刊物口号(Zvi「A world made of gears…」、
    Mollick「Trying to understand the implications of AI…」),后面没跟订阅框,CHROME_PARA 认不出,
    于是首节标题成了刊名、首段是口号(Zvi 5 篇 + Mollick 1 篇上线后才发现)。
    规则:首节标题 == 刊名(--org/--label,撇号归一)→ 标题改回 Overview,首段 <300 字就丢(口号)。
    另:整节全是「1. xxx」编号行的「Table of Contents」节丢掉 —— 阅读页自带章节导航,目录是重复的。
    非纯编号的 Contents 节(Dario/Thariq/Narayanan 的目录里混着正文或要点)不动。"""
    names = {_NAME(n) for n in org_names if n}
    out = []
    for i, s in enumerate(secs):
        key = "paras" if "paras" in s else "items"
        ps = s.get(key) or []
        txt = [_ptext(p).strip() for p in ps if not (isinstance(p, dict) and p.get("t") == "fig") and not str(_ptext(p)).startswith(FIG_TAG)]
        if TOC_SEC.match(s.get("sec") or "") and txt and all(TOC_LINE.match(t) for t in txt):
            continue
        if not out and names and _NAME(s.get("sec")) in names:
            s = {**s, "sec": "Overview"}
            if "secZh" in s: s["secZh"] = "概述"
            if ps and len(_ptext(ps[0])) < 300:
                if len(ps) == 1 and i + 1 < len(secs): continue   # 整节只有口号(Mollick)→ 整节丢
                if len(ps) > 1:
                    s[key] = ps[1:]
                    if "q" in s: s["q"] = s["q"][1:]
        out.append(s)
    return out or secs

def strip_chrome(secs, org_names=()):
    secs = strip_masthead(secs, org_names)
    cleaned = []   # (标题是不是站标/订阅框, 剥过段落的节)
    for s in secs:
        qs = s.get("q") or [0] * len(s["paras"])
        pairs = list(zip(s["paras"], qs))
        drop = set()
        for i, (p, _) in enumerate(pairs):
            t = _ptext(p).strip()
            if CHROME_PARA.match(t) or RELATED_CARD.match(t):
                drop.add(i)
                # Substack 订阅框上方那句刊物口号(「The cutting edge of AI… Read by leading engineers…」)一起去掉
                if re.match(r"By subscribing", t, re.I) and i > 0 and i <= 3 and len(_ptext(pairs[i - 1][0])) < 300:
                    drop.add(i - 1)
        keep = [pq for i, pq in enumerate(pairs) if i not in drop]
        if keep:
            s = {**s, "paras": [p for p, _ in keep]}
            if "q" in s: s["q"] = [q for _, q in keep]
            cleaned.append((bool(CHROME_SEC.search(s.get("sec") or "")), s))
    body = [s for chrome, s in cleaned if not chrome]
    if body: return body
    # 2026-11-21:Interconnects 单节文章整篇正文挂在站标标题「!Image 2: Interconnects AI(…)」下 ——
    # 以前整节丢弃 → 全被剥光 → 原样返回,订阅框跟着上线(audit 拦下)。现在保留内容、清掉假标题。
    # 标题不能留空:空标题行高度为 0,阅读页没有可见的节标题(verify_site 判渲染失败)
    if cleaned: return [{**s, "sec": "Main text"} for _, s in cleaned]
    return secs   # 全被剥光说明规则误伤,宁可原样返回

ABS_SYS = """你是技术编辑。基于给定文章正文,写一段英文摘要(abstract),3-5 句、120-200 词:
说清文章讲了什么、核心论点、给读者的结论。只依据正文,不杜撰,不写元评论,不用 markdown。
只输出 JSON: {"absEn":"..."}"""

def pick_abs(full):
    """摘要取"第一节前 3 段"太脆:首节常是目录/致谢/一句话导语。
    改成扫全篇,取头几段真正的散文(≥120 字、不是编号目录行)。"""
    toc = re.compile(r"^\s*\d+[.)]\s|^\s*(Table of Contents|Contents)\s*$", re.I)
    out = []
    for s in full:
        for p in s["paras"]:
            t = _ptext(p).strip()
            if t.startswith(FIG_TAG): continue
            if len(t) >= 120 and not toc.match(t):
                out.append(t)
                if len(out) == 3: return " ".join(out)[:1200]
    return (" ".join(out) or " ".join(p["en"] for p in full[0]["paras"][:3]))[:1200]

FIG_TAG = "\u2063FIG"   # 解析期图片占位(带图注);不送翻译,写盘前转成 items 里的 {t:"fig"}
FIGREPO = Path.home() / "CascadeProjects" / "aipaper-figs"   # 与 add_paper/backfill_figures 同一图床仓库
FIGHOST = "https://figs.jasonlin.tech/"
CAP_SYS = """把下面 JSON 数组里的英文图注逐条译成简洁准确的中文,等长一一对应。专有名词/模型名保留英文。只输出 JSON:{"zh":["..."]}"""

JUNK_URL = re.compile(r"avatar|logo|icon|wordmark|headshot|favicon|/badge|_store_|thumbnail|_preview\.|\.html?$|/gif$|-mobile[-.]|video_poster|transcoded-\d+\.png|type=javascript|resize:fill:\d{2,3}:\d{2,3}/", re.I)
JUNK_CAP = re.compile(r"^(share|subscribe|follow|play video|discover more\b.*|home ?archive|.*reply rules|video \d+|- \[[x ]\])$|\[\]\(|^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{1,2}, \d{4}$|^launching version|→\s*$|\blikes?\s*∙|product hunt|subscribe via|^rss!|× dall·e|^podcast:|newsguard", re.I)
def junk_fig(src, cap):
    """博客页里的非正文图:作者头像/评论区头像、站点 logo、RSS/分类小图标、分享/订阅按钮、商店广告、题图预览。
    2026-11-14 存量补图第一轮混进 ~30 张(Mollick/Lambert/Fadell 头像、ai-2027 分类 svg、WBW T 恤广告…)。"""
    if JUNK_URL.search(src or "") or JUNK_CAP.search(cap or ""): return True
    if re.search(r"_(\d{3,4})x\1\.", src or "") and len((cap or "").split()) <= 6 and not re.search(r"[.:;!?]$", cap or ""): return True   # Substack 方形图 + 短名(含「A and B」)= 头像
    if (src or "").lower().endswith(".svg") and len((cap or "").split()) <= 2: return True          # 单词图注的 svg = 分类图标
    if cap and len(cap.split()) <= 3 and cap.strip().lower() in PEOPLE_NAMES: return True            # 图注就是人名 = 作者头像
    if cap and len(cap.split()) <= 7 and re.fullmatch(r"[A-Z][\w.'-]+(?: [A-Z][\w.'-]+)* (?:and|&) [A-Z][\w.'-]+(?: [A-Z][\w.'-]+)*", cap.strip()): return True   # 「A and B」合著者头像
    if (cap or "").strip().lower() in ("work", "about", "contact", "home", "menu"): return True       # 个人站导航图
    return False

def _people_names():
    try:
        h = HTML.read_text(encoding="utf-8")
        i = h.find("const PEOPLE={"); j = h.find("\n};", i)
        return {m.lower() for m in re.findall(r"\{en:'([^']{3,40})'", h[i:j])}
    except Exception:
        return set()
PEOPLE_NAMES = _people_names() | {"ethan mollick", "nathan lambert", "tony fadell", "interconnects", "andrej karpathy blog"}

def is_fig(p):
    t = p if isinstance(p, str) else (p.get("en") or "")
    return t.startswith(FIG_TAG)

def host_fig(src):
    """下载原图 → 最长边 1400px、q86 WebP 写进图床仓库,文件名 md5(原图 URL)[:16](与论文图同规则)。失败返回 None(前端用 origSrc 兜底)。"""
    import hashlib, io
    try:
        from PIL import Image
        name = hashlib.md5(src.encode()).hexdigest()[:16] + ".webp"
        out = FIGREPO / name
        if not out.exists():
            raw = OPX.open(urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"}), timeout=60).read()
            im = Image.open(io.BytesIO(raw))
            if getattr(im, "is_animated", False): im.seek(0)
            im = im.convert("RGBA") if im.mode in ("P", "LA", "RGBA") else im.convert("RGB")
            if im.mode == "RGBA":   # 透明底图垫白,深色模式下也看得清
                bg = Image.new("RGB", im.size, (255, 255, 255)); bg.paste(im, mask=im.split()[3]); im = bg
            if max(im.size) > 1400: im.thumbnail((1400, 1400))
            im.save(out, "WEBP", quality=86)
        return FIGHOST + name
    except Exception as e:
        print(f"   ⚠️ 图片下载失败 {src[:80]}: {e}", file=sys.stderr)
        return None

def to_items(full):
    """含图的节转成 items 结构(与论文同构:para / fig);不含图的节保持 paras。图注批量译中文。"""
    figs = [json.loads(p["en"][len(FIG_TAG):]) for s in full for p in s["paras"] if is_fig(p)]
    if not figs: return full, 0, 0
    caps = [f["cap"] or f["alt"] for f in figs]
    zh = []
    for i in range(0, len(caps), 10):
        ch = caps[i:i + 10]
        z = ((call(CAP_SYS, json.dumps(ch, ensure_ascii=False), 6000) or {}).get("zh") or [])
        zh += (z + [""] * len(ch))[:len(ch)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        hosted = list(ex.map(lambda f: host_fig(f["src"]), figs))
    k = 0; ok = 0
    for s in full:
        if not any(is_fig(p) for p in s["paras"]): continue
        items = []
        for p in s["paras"]:
            if is_fig(p):
                f = figs[k]; h = hosted[k]; ok += bool(h)
                items.append({"t": "fig", "src": h or f["src"], "origSrc": f["src"], "capEn": caps[k], "capZh": zh[k]}); k += 1
            else:
                items.append({"t": "para", **p})
        s["items"] = items; del s["paras"]
    return full, len(figs), ok

def parse_md(md, title_hint=""):
    pub = ""
    mt = re.search(r"Published Time:\s*(\S+)", md)
    if mt: pub = mt.group(1)[:10]
    title = title_hint
    if not title:
        m = re.search(r"^Title:\s*(.+)$", md, re.M)
        # 2026-11 anthropic.com 改版后标题分隔符是反斜杠「… \\ Anthropic」
        if m: title = re.sub(r"\s*[|\-–—\\]\s*(OpenAI|Anthropic|Transformer Circuits).*$", "", m.group(1)).strip()
    idx = md.find("Markdown Content:")
    body = md[idx + len("Markdown Content:"):] if idx >= 0 else md
    secs = []; cur = {"sec": "Overview", "paras": [], "q": []}
    fig_pending = None
    last_qlen = 0   # 上一条引文行的原始长度(硬换行合并用)
    code = None   # 围栏代码块:整块作为一段 "```\n…\n```"(前端 mdHtml 渲染成 <pre>),不翻译。
    # 以前逐行当正文:短行被 40 字门槛丢掉、长行各成一段并被翻译,
    # 2026-11-13 Anthropic code-execution-with-mcp 一篇 31 段代码碎片(audit_filing 小写开头 FAIL)。
    for ln in body.split("\n"):
        if code is not None:
            if ln.strip().startswith("```"):
                txt = "\n".join(code).strip("\n")
                if txt.strip(): cur["paras"].append("```\n" + txt + "\n```"); cur["q"].append(0)
                code = None
            else: code.append(ln.rstrip())
            continue
        if ln.strip().startswith("```"): code = []; continue
        s = ln.strip()
        if not s: continue
        # 图片:`![alt](src)` 或 Jina 的嵌套 `[![alt](src)](link)`,紧跟的下一行短文字 = 图注。
        # 以前图片行一律丢弃、图注当普通段落 —— 博客类文章(Anthropic Engineering 一篇 16 张图)全变成纯文字。
        mi = re.match(r"^\[?!\[([^\]]*)\]\(([^\s)]+)(?:\s+\"[^\"]*\")?\)(?:\]\([^)]*\))?", s)
        if mi and not s.startswith(">"):
            fig_pending = {"src": mi.group(2), "alt": re.sub(r"^Image\s*\d+\s*:\s*", "", mi.group(1)).strip()}
            continue
        if fig_pending is not None:
            f, fig_pending = fig_pending, None
            if not re.match(r"^(#{1,6}\s|!\[|\[!\[|---|\*\*\*|>)", s) and len(s) < 700 and not re.match(r"^(Published|Posted|Updated)\b", s, re.I):
                cap = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s).strip("*_ ")
                if cap in ("#", "¶", "§", "[]"): cap = ""          # Willison 幻灯片下一行是 [#](永久链接),不是图注
                if junk_fig(f["src"], cap):
                    continue                                       # 头像/logo/图标/分享按钮:不收,这一行(多为按钮文字)也丢弃
                cur["paras"].append(FIG_TAG + json.dumps({"src": f["src"], "cap": cap, "alt": f["alt"]}, ensure_ascii=False)); cur["q"].append(0)
                continue
            # 没有图注(多为题图/装饰插画)→ 不收,这一行按正文继续处理
        # 引用块(> …)以前整行丢弃 —— Zvi 这类评论型文章一半以上是引文(推文/论文/新闻摘录),
        # 只收进原文 20–45%,读起来像在回应看不见的东西。现在每个非空 > 行作为一段收进来,标 q=1,
        # 前端渲染成左边线引用样式。嵌套 > > 一并剥掉;引文里的 # 不当节标题。
        isq = s.startswith(">")
        if isq:
            s = re.sub(r"^(>\s?)+", "", s).strip()
            s = re.sub(r"^#{1,6}\s+", "", s)
            if not s: continue
        h = None if isq else re.match(r"^(#{1,4})\s+(.+)$", s)
        if h:
            if STOP.match(s): break
            # 小标题里的链接先拆掉再判骨架:Willison 每个小标题带 `[#](永久链接)`、Substack 目录型小标题整个是
            # `[标题](站内锚点)`,以前原样进 sec → CHROME_SEC「标题带 URL=站标」整节丢弃。2026-11-08 Willison
            # vibe-game 一篇只剩导语 11 段、Zvi S-1 只剩首个小标题前 41 段(原文 ~500 行)。图片链接(含 !)不拆,照旧按骨架处理。
            hraw = re.sub(r"\[[#¶§]\]\([^)]*\)", "", h.group(2))
            hraw = re.sub(r"\[([^\[\]!]+)\]\(https?://[^)]*\)", r"\1", hraw)
            head = re.sub(r"[*_`\[\]]", "", hraw).strip()
            if h.group(1) == "#" and title and head.lower() == title.lower(): continue
            if not title and h.group(1) == "#": title = head; continue
            if cur["paras"]: secs.append(cur)
            cur = {"sec": head, "paras": [], "q": []}
            continue
        if s.startswith("![") or s in ("---", "***", "___") or s.startswith(("|", ">", "[](")) \
           or re.match(r"^\[[^\]]*\]\([^)]*\)$", s) \
           or re.search(r"twitter\.com/intent|linkedin\.com/share|facebook\.com/sharer|mailto:", s, re.I): continue
        t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
        t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)          # 链接留文字
        t = re.sub(r"__|`|^#+\s*|^>\s*", "", t).strip()   # 保留 **:列表条目的「粗体标签：」是结构信息(2026-11-02 Super-agent 一篇丢光了),前端 mdHtml 会渲染成 <strong>
        # 上面两条替换会把 Jina 的嵌套图片 `[![](img)](link)` 剥成 `[](link)` —— 锚文本为空,
        # `\[([^\]]+)\]` 匹配不上,而第 98 行的跳过检查在替换之前就跑完了,于是这行带着长 URL
        # 混进正文(len>40 拦不住)。2026-08-23 Raschka 两篇各混进 20+ 段这种壳。
        # 替换后再判一次:只剩空锚链接或裸 URL 的,不是正文。
        if re.fullmatch(r"\[\s*\]\(\S*\)|<?https?://\S+>?", t): continue
        # 硬换行引文接回上一段(2026-12-05 Zvi Riemann 一篇:数学家原文每行 ~80 字符一个 > 行,切成 9 段小写开头碎片,
        # audit_filing FAIL)。条件:上一段也是引文、上一行长度像折行宽度(60–100)、不以句末标点结尾、本行小写开头。
        # 短推文「Teortaxes: That is…」(<60)接小写回复不会被误并。
        if isq and cur["q"] and cur["q"][-1] == 1 and t[:1].islower() and 60 <= last_qlen <= 100 \
           and not re.search(r"[.!?:;\"”’)\]]\s*$", cur["paras"][-1]):
            cur["paras"][-1] += " " + t; last_qlen = len(t)
            continue
        last_qlen = len(t) if isq else 0
        # 引文多是推文/对话短句(「Jesus is real.」),门槛放低;正文仍按 40 字滤掉碎片
        if len(t) > (12 if isq else 40):
            cur["paras"].append(t); cur["q"].append(1 if isq else 0)
    if cur["paras"]: secs.append(cur)
    return title, pub, secs

def mark_quotes(secs, full):
    """翻译按位置一一对应(translate_section 保证等长),把解析期的 q 标记回填到 {en,zh} 上。"""
    for s, f in zip(secs, full):
        for p, q in zip(f["paras"], s.get("q") or []):
            if q: p["q"] = 1

# ---- 反向模式(中文原生内容):中文原文 → 英文译文 ----
TR_SYS_REV = """你是专业译者。输入是一篇中文文章某一节的若干中文段落(JSON 数组)。
逐段译成准确、通顺、地道的英文,**与输入等长、一一对应**。保留专有名词(人名/公司/产品,如 DeepSeek、AGI、AGI)。
另给该节的英文小标题 secEn。只输出 JSON:{"secEn":"...","en":["para1 English","para2 English",...]}"""

def translate_section_rev(sec):
    """中文段落 → 英文;返回 sec(英文标题)/secZh(中文原标题)/paras[{en:英译, zh:中文原文}]。"""
    paras = sec["paras"]
    if not paras: return {"sec": sec["sec"], "secZh": sec["sec"], "paras": []}
    BATCH = 8; en_out = []; secEn = None   # 分节差/长实录会出现一节上百段,分批防超 token 截断
    for i in range(0, len(paras), BATCH):
        chunk = paras[i:i+BATCH]
        r = call(TR_SYS_REV, f"节标题: {sec['sec']}\n段落: " + json.dumps(chunk, ensure_ascii=False), mx=12000)
        if secEn is None: secEn = r.get("secEn", sec["sec"])
        en = r.get("en", [])
        if len(en) != len(chunk): en = (en + [""] * len(chunk))[:len(chunk)]
        en_out.extend(en)
    return {"sec": secEn or sec["sec"], "secZh": sec["sec"],
            "paras": [{"en": e, "zh": z} for e, z in zip(en_out, paras)]}

def meta_rev(zh_title, en_abs):
    return call('你是编辑,输入一篇中文文章的中文标题与其英文摘要,产出 JSON:{"tEn":"精炼英文标题","sEn":"一句话英文核心 takeaway","sZh":"一句话中文核心 takeaway"}。只输出 JSON。',
                f"中文标题: {zh_title}\n英文摘要: {en_abs}")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True); ap.add_argument("--pid", required=True)
    ap.add_argument("--fields", required=True); ap.add_argument("--org", default="")
    ap.add_argument("--label", default=""); ap.add_argument("--slug", default="")
    ap.add_argument("--title", default=""); ap.add_argument("--date", default="")
    ap.add_argument("--reverse", action="store_true", help="中文原生内容:中文原文→英文译文(默认英文→中文)")
    ap.add_argument("--keep-meta", action="store_true", help="重收已有文章:只换正文 full 与贡献/局限,保留标题/摘要/日期/收录时间(addedAt 不变,首页不会把旧文当新文)")
    ap.add_argument("--md-file", default="", help="跳过 Jina,用本地已抓好的 markdown(Jina 对部分页面持续返回残缺渲染,curl r.jina.ai 手动抓全后从文件走)")
    a = ap.parse_args()
    url = a.url.strip()
    slug = a.slug or re.sub(r"[^a-z0-9-]", "", url.rstrip("/").split("/")[-1].lower())[:48]
    pid_id = f"{a.pid}-{slug}"
    if a.md_file:
        print(f"[1/4] 读本地 markdown {a.md_file}", file=sys.stderr)
        md = open(a.md_file, encoding="utf-8").read()
    else:
        print(f"[1/4] Jina Reader 抓取 {url}", file=sys.stderr)
        md = fetch_md(url)
    title, pub, secs = parse_md(md, a.title)
    n0 = sum(len(s["paras"]) for s in secs)
    secs = strip_chrome(secs, (a.org, a.label))
    n1 = sum(len(s["paras"]) for s in secs)
    if n1 < n0: print(f"   剥掉订阅框/页脚等骨架 {n0-n1} 段", file=sys.stderr)
    if pub and not re.match(r"^\d{4}-\d{2}-\d{2}$", pub):
        pub = ""                     # "Wed," 这类碎片宁可空掉走默认,别进库
    pub = a.date or pub or "2025-01-01"
    print(f"   标题: {title[:60]} | {pub} | {len(secs)} 节 / {sum(len(s['paras']) for s in secs)} 段", file=sys.stderr)
    if sum(len(s["paras"]) for s in secs) < 3:
        sys.exit("  ✗ 正文过短,抓取可能失败,放弃")
    print(f"[2/4] 逐段翻译{'(中→英 反向)' if a.reverse else '(英→中)'}", file=sys.stderr)
    _tf = translate_section_rev if a.reverse else translate_section
    def tf(sec):   # 代码段不送翻译,原样回填 en=zh
        isc = [str(x).startswith("```") or str(x).startswith(FIG_TAG) for x in sec["paras"]]
        if not any(isc): return _tf(sec)
        r = _tf({**sec, "paras": [x for x, c in zip(sec["paras"], isc) if not c]})
        it = iter(r["paras"])
        r["paras"] = [{"en": x, "zh": x} if c else next(it) for x, c in zip(sec["paras"], isc)]
        return r
    full = [None] * len(secs)
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(tf, s): i for i, s in enumerate(secs)}
        for f in as_completed(futs): full[futs[f]] = f.result()
    mark_quotes(secs, full)
    old_path = ROOT / "data" / f"{pid_id}.json"
    if a.keep_meta:
        if not old_path.exists(): sys.exit(f"  ✗ --keep-meta 但 data/{pid_id}.json 不存在")
        old = json.load(open(old_path, encoding="utf-8"))
        ctx = old.get("tEn", title) + "\n" + (old.get("absEn") or "") + "\n" + " ".join(p["en"] for s in full for p in s["paras"] if not is_fig(p))[:60000]
        old["insights"] = call(INS_SYS, ctx, mx=6000) or old.get("insights")
        full, nf, okf = to_items(full); old["srcFigs"] = nf
        if nf: print(f"   图片 {nf} 张(上图床 {okf})", file=sys.stderr)
        space_obj(full); old["full"] = full
        json.dump(old, open(old_path, "w"), ensure_ascii=False)
        print(f"完成(keep-meta): {pid_id} | {len(secs)} 节 / {sum(len(s.get('paras') or s.get('items') or []) for s in full)} 段", file=sys.stderr)
        return
    print(f"[3/4] 贡献/局限 + 元信息", file=sys.stderr)
    # 摘要:优先让模型基于正文写一段(启发式取前几段被 Substack 骨架/目录坑过两次),
    # 失败再退回 pick_abs 的"前几段散文"。
    _body = " ".join(p["en"] for s in full for p in s["paras"] if not is_fig(p))[:12000]
    try:
        absEn = (call(ABS_SYS, title + "\n" + _body, mx=1200).get("absEn") or "").strip() or pick_abs(full)
    except Exception:
        absEn = pick_abs(full)
    ctx = title + "\n" + absEn + "\n" + " ".join(p["en"] for s in full for p in s["paras"] if not is_fig(p))[:60000]
    ins = call(INS_SYS, ctx, mx=6000)
    fields = [x.strip() for x in a.fields.split(",") if x.strip()]
    if a.reverse:   # 中文原生:title 是中文,tEn 需生成,absZh=中文原文
        absZh = " ".join(p["zh"] for p in full[0]["paras"][:3])[:1200]   # 反向模式:中文原文即摘要
        m = meta_rev(title, absEn)
        tEn, tZh = m.get("tEn", title), title
    else:
        absZh = None; m = meta_zh(title, absEn); tEn, tZh = title, m.get("tZh", title)
    paper = {"id": pid_id, "pid": a.pid, "date": pub, "venue": a.label or "Research",
             "org": a.org, "fields": fields, "tEn": tEn, "tZh": tZh,
             "sEn": m.get("sEn", ""), "sZh": m.get("sZh", ""), "absEn": absEn,
             "absZh": absZh if a.reverse else m.get("absZh", ""),
             "insights": ins, "srcUrl": url, "srcLabel": a.label or a.org or "Article",
             "addedAt": __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime())}
    full, nf, okf = to_items(full)
    if nf: print(f"   图片 {nf} 张(上图床 {okf})", file=sys.stderr)
    space_obj(paper); space_obj(full)   # 中英文之间补空格(盘古之白),写盘/内联前统一做
    print(f"[4/4] 写 data/{pid_id}.json + index.html", file=sys.stderr)
    json.dump({**paper, "authors": [a.org] if a.org else [], "srcFigs": nf, "full": full},
              open(ROOT / "data" / f"{pid_id}.json", "w"), ensure_ascii=False)
    h = HTML.read_text(encoding="utf-8")
    if f"'{a.pid}'" not in h: print(f"  ⚠️ PEOPLE 里没有 '{a.pid}'", file=sys.stderr)
    papers, ai, bi = load_papers(h)
    papers = [p for p in papers if p.get("id") != pid_id] + [paper]
    papers.sort(key=lambda p: p.get("date", ""), reverse=True)
    h = h[:ai] + "const PAPERS = " + json.dumps(papers, ensure_ascii=False) + ";\n/* PAPERS_END */" + h[bi + len("/* PAPERS_END */"):]
    HTML.write_text(h, encoding="utf-8")
    import subprocess as _sp; _sp.run([sys.executable, str(ROOT / "pipeline" / "slim_index.py")], check=False)  # 首屏瘦身(剥重复字段)
    print(f"完成: {pid_id} | {len(secs)} 节 | 贡献{len(ins.get('contrib',[]))}/局限{len(ins.get('limits',[]))}", file=sys.stderr)

if __name__ == "__main__":
    main()
