#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
漫剧雷达 · 数据自动更新脚本

流程：
  1. 抓取 SOURCE_URLS 里的榜单文章（逗号分隔）
  2. 交给 LLM 抽取「剧名 / 平台 / 热度 / 题材 / 这份榜单一共列了多少部」
  3. 聚合回题材结构，覆盖基线里的 count、samples、heat、trend
  4. 输出 data.json（App 远程端点直接读它）

设计原则：
  认剧名、归题材这种事交给模型；id、alias、naming 这些结构字段一律不动。
  模型只负责它擅长的那部分，输出才稳。

口径原则（2026-12 修正）：
  「TOP10 榜单」和「百强榜」不是一回事。以前两者的作品数量都被外推成 100 部，
  一篇 TOP10 里某题材占 2 席就被算成在榜 20 部，而供给空间占评分 25 分。
  现在只有 scope >= COUNT_SCOPE_MIN 的源参与 count 外推，小榜单只贡献样本与趋势。

环境变量：
  SOURCE_URLS  必填，榜单文章地址，多个用逗号分隔
  LLM_KEY      必填
  LLM_BASE     选填，默认 https://api.deepseek.com/v1
  LLM_MODEL    选填，默认 deepseek-chat
"""

import os
import re
import sys
import json
import time
import datetime
import urllib.request
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BASELINE = os.path.join(HERE, 'baseline.json')
OUTPUT = os.path.join(ROOT, 'data.json')

# 只有列出这么多个及以上的榜单，才被当作「百强口径」，参与供给（count）外推
COUNT_SCOPE_MIN = 50
# 单篇文章送进模型的字符上限。超了取「头 + 尾」：
# 榜单文章的门槛数据和趋势总结常在最后一屏，只截头会丢。
TEXT_LIMIT = 12000
# 合并后百强口径少于这么多部，就不动评分字段
MIN_WORKS = 40

GENRE_HINT = """
xuanhuan  玄幻仙侠（修真、仙魔、妖神、宗门、剑、上古）
shijing   市井生活流（家庭、邻里、同事、学区房、人情往来、中年生活）
niandai   年代穿越（七零、八零、六零、知青、下乡、供销社、高干）
chuanshu  穿书古言 / 宅斗（穿书、诰命、太子妃、宅斗、科举、宫廷、侯门）
jiating   家庭伦理 / 后妈带娃（后妈、继母、婆家、认亲、整顿全家、带娃）
mieshi    天灾末世 / 囤货（末世、暴雪、囤货、丧尸、废土、求生）
zhichang  职场反差（同事、老板、保安、甲方、打工人、升职）
chongsheng 重生逆袭 / 打脸（重生、逆袭、丑小鸭、替嫁、真假千金、赘婿）
lingyi    灵异 / 诡异（规则怪谈、诡异、灵异、副本、SSS 级）
keju      科举 / 知识逆袭（状元、寒门、书生、史料、制度、算术）
"""

PROMPT = """你是 AI 短剧行业分析师。下面是从一篇榜单文章里提取的正文，请抽取其中的作品信息。

对每一部作品输出四个字段：
- name：剧名，照抄原文，不要改写、不要补全
- platform："hongguo" 或 "douyin"（红果写 hongguo，抖音/端原生写 douyin）
- heat：热度，保留原文单位，比如 "11578万"、"21.84亿"；原文没写就填 ""
- genre：从下面的题材 id 里选一个最贴近的，只能选一个

题材 id 对照表：
%s

另外，根据文章对各个题材走向的描述，给出趋势判断：
- "trends"：形如 {"shijing": "rising"}，只填文章里明确提到趋势的题材
- 取值只能是 rising / stable / declining

再判断这份榜单覆盖多少部作品，这一条很重要：
- "scope"：这个榜单本身列了多少部（只填整数）。标题写「TOP10」「最火十部」就填 10，
  写「百强」「TOP100」填 100，写「TOP20」填 20。
- 如果文章只是零散提到若干部、并不是一份有明确名次的榜单，填 0。
- 不要猜，看不出来就填 0。

再抽一下榜单门槛（第 100 名的数据）：
- "benchmark"：形如 {"hongguo": {"value": 5868, "unit": "万"}, "douyin": {"value": 4.49, "unit": "亿"}}
- hongguo 填红果榜第 100 名的峰值热度，douyin 填抖音榜第 100 名的播放增量
- unit 只能用 "万" 或 "亿"，value 只填数字
- 文章里没明确写就别给这个字段，不要猜

硬性要求：
1. 只输出 JSON，不要任何解释文字
2. 不要编造文章里没有出现的作品
3. 拿不准题材的作品，genre 填 ""
4. heat 照抄原文，不要自己换算

输出格式：
{"works": [{"name": "...", "platform": "hongguo", "heat": "11578万", "genre": "xuanhuan"}], "trends": {}, "scope": 100, "benchmark": {"hongguo": {"value": 5868, "unit": "万"}, "douyin": {"value": 4.49, "unit": "亿"}}}

文章正文：
---
%s
---
""" % (GENRE_HINT, '%s')

LAST_USAGE = {}


class TextExtractor(HTMLParser):
    SKIP = {'script', 'style', 'nav', 'footer', 'header', 'aside', 'form'}

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.buf = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.depth += 1
        if tag in ('p', 'div', 'br', 'h1', 'h2', 'h3', 'li', 'tr'):
            self.buf.append('\n')

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if not self.depth:
            self.buf.append(data)

    def text(self):
        raw = ''.join(self.buf)
        raw = re.sub(r'[ \t\u3000]+', '', raw)
        raw = re.sub(r'\n{2,}', '\n', raw)
        return raw.strip()


def fetch(url):
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/122.0 Safari/537.36',
        'Accept-Language': 'zh-CN,zh;q=0.9',
    })
    with urllib.request.urlopen(req, timeout=40) as resp:
        raw = resp.read()
    for enc in ('utf-8', 'gb18030', 'gbk'):
        try:
            html = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        html = raw.decode('utf-8', 'ignore')

    p = TextExtractor()
    p.feed(html)
    return p.text()


def head_tail(text, limit=TEXT_LIMIT):
    """超长时取头 + 尾，中段省略。只截头会把门槛和趋势总结切掉。"""
    if len(text) <= limit:
        return text, False
    h = int(limit * 0.72)
    return text[:h] + '\n…（中段省略）…\n' + text[-(limit - h):], True


def ask_llm(text):
    """不依赖任何第三方库，直接用 urllib 打 OpenAI 兼容接口。"""
    key = os.environ.get('LLM_KEY')
    if not key:
        raise RuntimeError('缺少 LLM_KEY 环境变量')

    base = (os.environ.get('LLM_BASE') or 'https://api.deepseek.com/v1').rstrip('/')
    model = os.environ.get('LLM_MODEL') or 'deepseek-chat'

    payload = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': PROMPT % text}],
        'response_format': {'type': 'json_object'},
        'temperature': 0.1,
    }).encode('utf-8')

    req = urllib.request.Request(
        base + '/chat/completions',
        data=payload,
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        body = json.loads(resp.read().decode('utf-8'))

    u = body.get('usage') or {}
    LAST_USAGE.clear()
    LAST_USAGE.update({
        'prompt_tokens': int(u.get('prompt_tokens') or 0),
        'completion_tokens': int(u.get('completion_tokens') or 0),
    })
    return json.loads(body['choices'][0]['message']['content'])


def ask_llm_retry(text, tries=2):
    """失败重试一次。榜单文章偶尔会因为返回被截断而 JSON 解析失败。"""
    err = None
    for i in range(tries):
        try:
            return ask_llm(text)
        except Exception as e:
            err = e
            if i + 1 < tries:
                time.sleep(3)
    raise err


def parse_heat(s):
    """统一换算成「万」。解析不出来返回 0。"""
    if not s:
        return 0.0
    m = re.search(r'([\d.]+)\s*(亿|万)?', str(s))
    if not m:
        return 0.0
    v = float(m.group(1))
    if m.group(2) == '亿':
        v *= 10000
    return v


PUNCT = r'[\s\u3000·・:：\-—－_,，。、;；!！?？"“”\'‘’()（）\[\]【】《》<>/|]'


def norm_name(s):
    """归一化剧名，用于「原文里到底有没有这部」和跨源去重。
    去掉标点空格，并去掉结尾的「第X季 / 第X部」——不同源写法不一致。"""
    s = re.sub(PUNCT, '', str(s or ''))
    s = re.sub(r'第[一二三四五六七八九十百零\d]+[季部]$', '', s)
    return s


def appears_in(name, text_norm):
    """抽出来的剧名必须能在原文里找到，否则视为模型编造。"""
    n = norm_name(name)
    if not n:
        return False
    if n in text_norm:
        return True
    # 有些源会把长剧名截断显示，退一步用前 8 个字找
    return len(n) >= 8 and n[:8] in text_norm


def parse_scope(v):
    try:
        n = int(float(str(v).strip()))
    except (TypeError, ValueError):
        return 0
    return n if 0 <= n <= 1000 else 0


def load_previous():
    """优先读上一期结果（仓库根的 data.json），没有才回落到内置基线。"""
    path = OUTPUT if os.path.exists(OUTPUT) else BASELINE
    print('基准文件：%s' % path)
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def majority(values, fallback=None):
    """多源冲突时投票；没有过半就保留上一期的值。"""
    if not values:
        return fallback
    tally = {}
    for v in values:
        tally[v] = tally.get(v, 0) + 1
    best = max(tally.items(), key=lambda kv: kv[1])
    if best[1] * 2 > len(values):
        return best[0]
    return fallback


def write_summary(rows, extra):
    """把这次跑的细节写进 GitHub Actions 的步骤摘要。
    以前出问题只能翻日志里那句 70 字报错，现在一眼能看到每个源发生了什么。"""
    lines = ['## 数据管道本次运行', '',
             '| 源 | 字数 | 榜单覆盖 | 抽出 | 丢弃(原文无此剧) | 参与供给 | tokens |',
             '|---|---|---|---|---|---|---|']
    for r in rows:
        lines.append('| %s | %s | %s | %s | %s | %s | %s |' % (
            r['short'], r['chars'], r['scope'] or '—', r['kept'], r['dropped'],
            '✓' if r['trusted'] else '×', r['tokens'] or '—'))
    lines += ['', extra]
    md = '\n'.join(lines)
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        try:
            with open(path, 'a', encoding='utf-8') as f:
                f.write(md + '\n')
        except Exception:
            pass
    print('\n' + md)


def main():
    urls = [u.strip() for u in (os.environ.get('SOURCE_URLS') or '').split(',') if u.strip()]
    if not urls:
        print('没有配置 SOURCE_URLS，退出')
        sys.exit(1)

    base = load_previous()
    before = json.dumps({'g': base.get('genres'), 'b': base.get('benchmark')},
                        sort_keys=True, ensure_ascii=False)

    rows = []
    parsed = []

    for u in urls:
        short = re.sub(r'^https?://(www\.)?', '', u)[:38]
        row = {'short': short, 'chars': 0, 'scope': 0, 'kept': 0, 'dropped': 0,
               'trusted': False, 'tokens': 0}
        try:
            t = fetch(u)
        except Exception as e:
            print('抓取失败 %s：%s' % (short, str(e)[:60]))
            rows.append(row)
            continue

        row['chars'] = len(t)
        if len(t) < 200:
            print('正文太短，跳过：%s' % short)
            rows.append(row)
            continue

        body, cut = head_tail(t)
        if cut:
            print('正文 %d 字，超过上限，取头尾 %d 字' % (len(t), len(body)))

        try:
            r = ask_llm_retry(body)
            row['tokens'] = LAST_USAGE.get('prompt_tokens', 0) + LAST_USAGE.get('completion_tokens', 0)
        except Exception as e:
            print('  解析失败：%s' % str(e)[:70])
            rows.append(row)
            continue

        # 防幻觉：抽出的剧名必须能在原文里命中
        text_norm = norm_name(t)
        kept = []
        for w in (r.get('works') or []):
            if appears_in(w.get('name'), text_norm):
                kept.append(w)
            else:
                row['dropped'] += 1
                print('  丢弃（原文找不到）：%s' % str(w.get('name'))[:30])

        scope = parse_scope(r.get('scope'))
        row['scope'] = scope
        row['kept'] = len(kept)
        row['trusted'] = scope >= COUNT_SCOPE_MIN
        print('  抓 %d 字，scope=%s，抽 %d 部，丢弃 %d 部，%s' % (
            len(t), scope or '未知', len(kept), row['dropped'],
            '参与供给外推' if row['trusted'] else '只贡献样本/趋势'))

        if kept:
            r['works'] = kept
            r['scope'] = scope
            parsed.append(r)
        rows.append(row)

    if not parsed:
        print('所有源都解析失败，退出')
        write_summary(rows, '**结论：全部失败，未写入 data.json**')
        sys.exit(1)

    # 多源合并去重：归一化剧名 + 平台，同一部剧只算一次，热度取最大值
    works, index = [], {}
    for r in parsed:
        for w in (r.get('works') or []):
            key = (norm_name(w.get('name')), w.get('platform'))
            if key in index:
                old = works[index[key]]
                if parse_heat(w.get('heat')) > parse_heat(old.get('heat')):
                    old['heat'] = w.get('heat')
                if not old.get('genre') and w.get('genre'):
                    old['genre'] = w.get('genre')
                continue
            index[key] = len(works)
            works.append(w)

    # 只有百强口径的源才进供给统计
    trusted_keys = set()
    for r in parsed:
        if parse_scope(r.get('scope')) >= COUNT_SCOPE_MIN:
            for w in (r.get('works') or []):
                trusted_keys.add((norm_name(w.get('name')), w.get('platform')))

    is_trusted = lambda w: (norm_name(w.get('name')), w.get('platform')) in trusted_keys
    trusted_works = [w for w in works if is_trusted(w)]
    print('合并去重后 %d 部，其中百强口径 %d 部（来自 %d 个源）'
          % (len(works), len(trusted_works), len(parsed)))

    trends_by_genre = {}
    for r in parsed:
        for k, v in (r.get('trends') or {}).items():
            if v in ('rising', 'stable', 'declining'):
                trends_by_genre.setdefault(k, []).append(v)

    # 门槛：优先取覆盖范围最大的源
    bmv = {}
    for r in sorted(parsed, key=lambda x: -parse_scope(x.get('scope'))):
        for k in ('hongguo', 'douyin'):
            v = (r.get('benchmark') or {}).get(k) or {}
            if k not in bmv and isinstance(v.get('value'), (int, float)) and v['value'] > 0:
                bmv[k] = v
    for k in ('hongguo', 'douyin'):
        v = bmv.get(k) or {}
        val = v.get('value')
        if isinstance(val, (int, float)) and val > 0:
            unit = v.get('unit')
            base['benchmark'][k]['threshold'] = val
            if unit in ('万', '亿'):
                base['benchmark'][k]['unit'] = unit
            print('门槛更新 %s：%s%s' % (k, val, base['benchmark'][k]['unit']))

    if len(works) < 5:
        print('抽取结果太少（可能不是榜单页），放弃这次更新')
        write_summary(rows, '**结论：抽取结果太少，放弃更新**')
        sys.exit(1)

    by_id = {g['id']: g for g in base['genres']}

    counts = {'hongguo': {}, 'douyin': {}}
    heats = {'hongguo': {}, 'douyin': {}}
    by_genre = {'hongguo': {}, 'douyin': {}}

    for w in works:
        p, g = w.get('platform'), w.get('genre')
        if p not in counts or not g or g not in by_id:
            continue
        by_genre[p].setdefault(g, []).append(w)
        if is_trusted(w):
            counts[p][g] = counts[p].get(g, 0) + 1
            heats[p].setdefault(g, []).append(parse_heat(w.get('heat')))

    enough = len(trusted_works) >= MIN_WORKS
    update_counts = enough and any(sum(counts[p].values()) for p in counts)

    # 热度基准只用百强口径的作品算，否则 TOP10 的高热度会把整体压扁
    peak = 1.0
    for p in heats:
        for g, arr in heats[p].items():
            vals = [v for v in arr if v > 0]
            if vals:
                peak = max(peak, sum(vals) / len(vals))

    if not update_counts:
        print('百强口径样本不足（%d 部 < %d），本次只更新样本与趋势，不动评分字段'
              % (len(trusted_works), MIN_WORKS))

    tot_p = {p: (sum(counts[p].values()) or 1) for p in ('hongguo', 'douyin')}

    changed = 0
    for gid, g in by_id.items():
        if update_counts:
            for p in ('hongguo', 'douyin'):
                raw = counts[p].get(gid, 0)
                # 百强口径样本里一次都没出现，不代表它不在榜，保持原值
                if raw > 0:
                    g[p]['count'] = int(round(raw * 100.0 / tot_p[p]))

                vals = [v for v in heats[p].get(gid, []) if v > 0]
                if vals:
                    g[p]['heat'] = max(1, min(100, round(sum(vals) / len(vals) / peak * 100)))

        # 趋势用投票，冲突时保留上一期的判断
        if gid in trends_by_genre:
            t = majority(trends_by_genre[gid], None)
            if t:
                for p in ('hongguo', 'douyin'):
                    g[p]['trend'] = t

        # 样本优先取百强口径的，不够再用小榜单补
        pool = list(by_genre['hongguo'].get(gid, [])) + list(by_genre['douyin'].get(gid, []))
        pool.sort(key=lambda w: 0 if is_trusted(w) else 1)
        merged, used = [], set()
        for w in pool:
            nm = norm_name(w.get('name'))
            if nm in used:
                continue
            used.add(nm)
            merged.append({
                'n': w.get('name', ''),
                'p': '红果' if w.get('platform') == 'hongguo' else '抖音',
                'h': w.get('heat') or '—',
                'v': 1,
                'why': '',
            })
            if len(merged) >= 3:
                break
        if merged:
            g['samples'] = merged
            changed += 1

    after = json.dumps({'g': base.get('genres'), 'b': base.get('benchmark')},
                       sort_keys=True, ensure_ascii=False)

    tokens = sum(r['tokens'] for r in rows)
    verdict = ('百强口径 %d 部，%s' % (len(trusted_works), '已更新评分' if update_counts else '未改评分'))
    if before == after:
        print('抓到的还是同一批作品，数据无实质变化')
        print('跳过写入，updated 保持为 %s —— 新鲜度才不会被刷成假的' % base.get('updated'))
        write_summary(rows, '**结论：数据无实质变化，未写入** · tokens %d · %s' % (tokens, verdict))
        return

    base['updated'] = datetime.date.today().isoformat()
    with open(OUTPUT, 'w', encoding='utf-8') as f:
        json.dump(base, f, ensure_ascii=False, indent=2)

    print('已写入 %s，%d 个题材的样本有更新，日期改为 %s' % (OUTPUT, changed, base['updated']))
    write_summary(rows, '**结论：已写入** · 更新 %d 个题材 · tokens %d · %s'
                  % (changed, tokens, verdict))


if __name__ == '__main__':
    main()
