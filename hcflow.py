#!/usr/bin/env python3
"""health-content-flow：健康科普内容工作流骨架（只用 Python 标准库）。

选题日历 → 知识库限定引用起草（图文 + 口播稿 + 分镜）→ 引用/敏感词体检
→ 三审留痕（防篡改审计链）→ AI 生成内容显式/隐式标识 → 发布包导出 → 数据复盘。

视频生成、数字人口播只做接口适配层：内置 MockProvider 生成渲染计划和带标识的
标题卡 SVG，接真实服务时实现 VideoProvider.render() 即可（账号和费用由使用方自理）。
"""
import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import urllib.request

__version__ = '0.1.0'

STAGES = {
    1: ('初审', {'editor', 'chief'}),
    2: ('复审（医学）', {'medical'}),
    3: ('终审', {'chief'}),
}
CHARS_PER_SEC = 4.5          # 中文口播语速，约 4～5 字/秒
LABEL_MIN_SECONDS = 2.0      # 视频起始画面显式标识的最短显示时长（GB 45438-2025，请以原文为准）
LABEL_MIN_HEIGHT_RATIO = 0.05  # 显式标识文字高度不低于画面最短边的 5%（同上）
WEEKDAYS = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6}
CITE_RE = re.compile(r'\[((?:KB|R)-?[\w-]+)\]')
NUM_RE = re.compile(r'\d+(?:\.\d+)?%?')
SENT_SPLIT_RE = re.compile(r'(?<=[。！？!?；;])')
SENT_WITH_TAGS_RE = re.compile(r'[^。！？!?；;\[]*(?:\[[^\]]*\][^。！？!?；;\[]*)*[。！？!?；;]?(?:\[[^\]]+\])*')


# ---------------------------------------------------------------- 基础读写

def read_csv(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def read_text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def write_text(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def write_json(path, obj):
    write_text(path, json.dumps(obj, ensure_ascii=False, indent=1) + '\n')


def sha256_text(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def now_iso():
    return dt.datetime.now().replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- 工作区（多租户）

class Workspace:
    """ws/<租户代码>/ 下放 jobs/、audit.jsonl。每个租户的数据互不可见。"""

    def __init__(self, root, tenant_conf):
        self.tenant = tenant_conf
        self.code = tenant_conf['org_code']
        self.root = os.path.join(root, self.code)
        self.jobs_dir = os.path.join(self.root, 'jobs')
        self.audit_path = os.path.join(self.root, 'audit.jsonl')
        os.makedirs(self.jobs_dir, exist_ok=True)

    # 成员与权限
    def member(self, user):
        for m in self.tenant.get('members', []):
            if m['user'] == user:
                return m
        raise PermissionError(f'用户 {user} 不是租户 {self.code} 的成员')

    # 审计链：每条记录带上一条的哈希，改动任何一条都会断链
    def audit(self, actor, action, job='', **extra):
        prev = '0' * 64
        if os.path.exists(self.audit_path):
            lines = [l for l in read_text(self.audit_path).splitlines() if l.strip()]
            if lines:
                prev = json.loads(lines[-1])['hash']
        rec = {'ts': extra.pop('ts', now_iso()), 'tenant': self.code, 'actor': actor,
               'action': action, 'job': job, **extra, 'prev': prev}
        rec['hash'] = sha256_text(prev + json.dumps(rec, ensure_ascii=False, sort_keys=True))
        with open(self.audit_path, 'a', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        return rec

    def verify_audit(self):
        """返回 (是否完好, 第一处断点行号或 None, 记录条数)。"""
        if not os.path.exists(self.audit_path):
            return True, None, 0
        prev = '0' * 64
        n = 0
        for i, line in enumerate(read_text(self.audit_path).splitlines(), 1):
            if not line.strip():
                continue
            rec = json.loads(line)
            h = rec.pop('hash', '')
            if rec.get('prev') != prev or sha256_text(prev + json.dumps(rec, ensure_ascii=False, sort_keys=True)) != h:
                return False, i, n
            prev = h
            n += 1
        return True, None, n

    def job_dir(self, job_id):
        if not re.fullmatch(r'[\w.-]+', job_id):
            raise ValueError('任务编号只能是字母数字和 . _ -')
        return os.path.join(self.jobs_dir, job_id)

    def load_job(self, job_id):
        meta = read_json(os.path.join(self.job_dir(job_id), 'job.json'))
        if meta is None:
            raise FileNotFoundError(f'没有任务 {job_id}')
        return meta

    def save_job(self, meta):
        write_json(os.path.join(self.job_dir(meta['id']), 'job.json'), meta)


# ---------------------------------------------------------------- 选题日历

def resolve_date(row, year):
    m = int(row['month'])
    rule = (row.get('rule') or '').strip()
    if not rule:
        return dt.date(year, m, int(row['day']))
    kind, *rest = rule.split(':')
    if kind == 'nth':
        n, wd = int(rest[0]), WEEKDAYS[rest[1]]
        d = dt.date(year, m, 1)
        d += dt.timedelta(days=(wd - d.weekday()) % 7)
        return d + dt.timedelta(weeks=n - 1)
    if kind == 'last':
        wd = WEEKDAYS[rest[0]]
        nxt = dt.date(year + (m == 12), m % 12 + 1, 1)
        d = nxt - dt.timedelta(days=1)
        return d - dt.timedelta(days=(d.weekday() - wd) % 7)
    raise ValueError(f'看不懂的日期规则：{rule}')


def plan(calendar_rows, start, days):
    """返回 [{name, date, draft_due, theme}]，按开稿日期排序。开稿日 = 节日 - 提前天数。"""
    end = start + dt.timedelta(days=days)
    out = []
    for row in calendar_rows:
        for y in (start.year, start.year + 1):
            d = resolve_date(row, y)
            due = d - dt.timedelta(days=int(row.get('lead_days') or 14))
            if start <= d <= end:
                out.append({'name': row['name'], 'date': d.isoformat(), 'draft_due': due.isoformat(),
                            'theme': row.get('theme', ''), 'overdue': due < start})
    return sorted(out, key=lambda r: r['draft_due'])


# ---------------------------------------------------------------- 知识库

def load_kb(path):
    rows = read_csv(path)
    return {r['id']: r for r in rows}


def pick_refs(kb, topic, ids=None):
    """只用 status=approved 的条目；指定 ids 时逐个校验，否则按标签匹配主题。"""
    if ids:
        out = []
        for i in ids:
            r = kb.get(i)
            if r is None:
                raise KeyError(f'知识库没有 {i}')
            if r.get('status') != 'approved':
                raise ValueError(f'{i} 状态是 {r.get("status")}，不能引用')
            out.append(r)
        return out
    return [r for r in kb.values() if r.get('status') == 'approved'
            and any(t and (t in topic or topic in t) for t in r.get('tags', '').split('|'))]


def split_sentences(text):
    return [s.strip() for s in SENT_SPLIT_RE.split(text or '') if s.strip()]


# ---------------------------------------------------------------- 起草

def draft_offline(topic, refs, tenant):
    """不调模型：摘取式起草，每句保留原文并标注出处。连接句标 [编]，表示编辑撰写、无事实陈述。"""
    if not refs:
        raise ValueError('没有可引用的知识库条目，不能起草（宁可不写，不许编）')
    sents = []
    for r in refs:
        for s in split_sentences(r['excerpt']):
            sents.append({'text': s, 'refs': [r['id']]})
    title = f'{topic}：这些要点请记住'
    intro = {'text': f'今天是{topic}，我们整理了几条有出处的要点。', 'refs': [], 'editorial': True}
    outro = {'text': '有疑问请咨询专业医生。', 'refs': [], 'editorial': True}
    return {'title': title, 'sentences': [intro] + sents + [outro]}


def llm_call(messages, base=None, key=None, model=None, timeout=60):
    base = base or os.environ.get('HC_LLM_BASE')
    key = key or os.environ.get('HC_LLM_KEY')
    model = model or os.environ.get('HC_LLM_MODEL')
    if not (base and key and model):
        raise RuntimeError('没配 HC_LLM_BASE / HC_LLM_KEY / HC_LLM_MODEL')
    req = urllib.request.Request(
        base.rstrip('/') + '/chat/completions',
        data=json.dumps({'model': model, 'messages': messages, 'temperature': 0.2}).encode(),
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())['choices'][0]['message']['content']


def draft_llm(topic, refs, tenant, call=llm_call):
    """让模型只依据给定资料改写成通俗科普；返回结构同 draft_offline。模型输出过不了引用体检就退回摘取式。"""
    ref_text = '\n'.join(f'[{r["id"]}] {r["excerpt"]}' for r in refs)
    messages = [
        {'role': 'system', 'content': (
            '你是健康科普编辑。只能使用用户给的资料，不得补充资料外的事实、数字、药名。'
            '输出 JSON：{"title": 标题, "sentences": [{"text": 一句话, "refs": [资料编号]}]}。'
            '每句事实都要在 refs 里写出处编号；纯过渡句 refs 留空并加 "editorial": true。'
            '不得出现治愈、根治、有效率、无副作用等承诺。')},
        {'role': 'user', 'content': f'主题：{topic}\n资料：\n{ref_text}'},
    ]
    raw = call(messages)
    m = re.search(r'\{.*\}', raw, re.S)
    try:
        d = json.loads(m.group(0)) if m else None
        assert d and isinstance(d.get('sentences'), list) and d.get('title')
    except Exception:
        return draft_offline(topic, refs, tenant), '模型输出不是合法 JSON，已退回摘取式'
    probe = check_citations(d['sentences'], refs)
    if probe['errors']:
        return draft_offline(topic, refs, tenant), '模型输出有无出处的事实：' + '；'.join(probe['errors'][:3])
    return d, ''


def render_article_md(d, refs, tenant):
    label = tenant['ai_label']['explicit_text']
    lines = [f'# {d["title"]}', '', f'> 【{label}】', '']
    for s in d['sentences']:
        tag = ''.join(f'[{i}]' for i in s.get('refs', [])) or ('[编]' if s.get('editorial') else '')
        lines.append(s['text'] + tag)
    lines += ['', tenant.get('disclaimer', ''), '', '## 参考资料', '']
    for r in refs:
        lines.append(f'- [{r["id"]}] {r["title"]}，{r["publisher"]}，{r["date"]}，{r["url"]}')
    lines += ['', f'> 【{label}】', '']
    return '\n'.join(lines)


def parse_article_md(text, skip=()):
    """从（可能被人工改过的）文章正文里解析句子和引用，体检用这个，不信任 job.json 里的旧结构。
    skip：固定文案（免责声明等），不当事实陈述检查。"""
    body, sents = [], []
    for line in text.splitlines():
        if line.startswith('## 参考资料'):
            break
        if not line.strip() or line.startswith('#') or line.startswith('>') or line.strip() in skip:
            continue
        body.append(line)
    for line in body:
        for s in SENT_WITH_TAGS_RE.findall(line):
            refs = CITE_RE.findall(s)
            editorial = '[编]' in s
            clean = CITE_RE.sub('', s).replace('[编]', '').strip()
            if clean:
                sents.append({'text': clean, 'refs': refs, 'editorial': editorial})
    return sents


def make_script(sentences, disclaimer=''):
    """口播稿：去掉出处标记，按语速估时长。"""
    lines = [CITE_RE.sub('', s['text']).replace('[编]', '').strip() for s in sentences]
    if disclaimer:
        lines.append(disclaimer)
    lines = [l for l in lines if l]
    return [{'n': i + 1, 'text': t, 'seconds': round(max(1.5, len(t) / CHARS_PER_SEC), 1)}
            for i, t in enumerate(lines)]


VISUAL_HINTS = [
    (('检查', '尿常规', '血肌酐', '体检'), '检查单/化验单特写（不出现真实患者信息）'),
    (('饮食', '食盐', '盐', '腌制', '加工肉'), '餐桌与盐勺，信息图标出数字'),
    (('就医', '医生', '水肿', '症状'), '医生讲解近景或数字人口播'),
    (('高血压', '糖尿病', '血压'), '血压计/血糖仪画面'),
]


def make_storyboard(script, label_text):
    shots = []
    t = 0.0
    for i, line in enumerate(script):
        visual = next((v for kws, v in VISUAL_HINTS if any(k in line['text'] for k in kws)), '数字人口播中景')
        nums = NUM_RE.findall(line['text'])
        if nums:
            visual += f'；屏幕大字：{"、".join(nums)}'
        dur = line['seconds']
        overlay = '角标：AI生成'
        if i == 0:
            dur = max(dur, LABEL_MIN_SECONDS)
            overlay = f'起始画面显式标识：{label_text}（≥{LABEL_MIN_SECONDS:g} 秒，字高≥画面短边 {LABEL_MIN_HEIGHT_RATIO:.0%}）'
        shots.append({'shot': i + 1, 'start': round(t, 1), 'seconds': dur, 'voice': line['text'],
                      'subtitle': line['text'], 'visual': visual, 'label_overlay': overlay})
        t += dur
    return shots


# ---------------------------------------------------------------- 体检

def check_citations(sentences, refs):
    """errors：引用了没选的资料、含数字却无出处、数字在出处里找不到；warnings：无出处的非编辑句。"""
    by_id = {r['id']: r for r in refs}
    errors, warnings = [], []
    for s in sentences:
        text = CITE_RE.sub('', s['text'])
        ids = s.get('refs') or []
        bad = [i for i in ids if i not in by_id]
        if bad:
            errors.append(f'引用了未选定的资料 {",".join(bad)}：{text}')
            continue
        nums = NUM_RE.findall(text)
        if not ids:
            if nums:
                errors.append(f'含数字但没有出处：{text}')
            elif not s.get('editorial'):
                warnings.append(f'没有出处，请医学审核确认：{text}')
            continue
        pool = ''.join(by_id[i]['excerpt'] for i in ids)
        pool_nums = set(NUM_RE.findall(pool))
        miss = [n for n in nums if n not in pool_nums]
        if miss:
            errors.append(f'数字 {",".join(miss)} 在出处 {",".join(ids)} 里找不到：{text}')
    return {'errors': errors, 'warnings': warnings}


def load_sensitive(path):
    return read_csv(path)


def check_sensitive(text, words):
    hits = []
    for w in words:
        start = 0
        while True:
            i = text.find(w['word'], start)
            if i < 0:
                break
            ctx = text[max(0, i - 8): i + len(w['word']) + 8].replace('\n', ' ')
            hits.append({'word': w['word'], 'level': w['level'], 'reason': w['reason'],
                         'suggest': w.get('suggest', ''), 'context': ctx})
            start = i + len(w['word'])
    return hits


def content_hash(job_path):
    parts = []
    for name in ('article.md', 'script.json', 'storyboard.json'):
        p = os.path.join(job_path, name)
        parts.append(read_text(p) if os.path.exists(p) else '')
    return sha256_text('\x00'.join(parts))


def run_check(ws, job_id, kb, words):
    path = ws.job_dir(job_id)
    meta = ws.load_job(job_id)
    article = read_text(os.path.join(path, 'article.md'))
    refs = [kb[i] for i in meta['refs'] if i in kb]
    retired = [i for i in meta['refs'] if kb.get(i, {}).get('status') != 'approved']
    cit = check_citations(parse_article_md(article, skip={ws.tenant.get('disclaimer', '')}), refs)
    if retired:
        cit['errors'].insert(0, f'引用的资料已失效或不存在：{",".join(retired)}')
    script_text = '\n'.join(x['text'] for x in read_json(os.path.join(path, 'script.json'), []))
    sens = check_sensitive(article + '\n' + script_text, words)
    label = ws.tenant['ai_label']['explicit_text']
    label_ok = article.count(label) >= 1
    blocking = cit['errors'] + [f'禁用词「{h["word"]}」：{h["context"]}（{h["reason"]}）'
                                for h in sens if h['level'] == 'block']
    if not label_ok:
        blocking.append('正文缺少 AI 生成内容显式标识')
    rep = {'job': job_id, 'checked_at': now_iso(), 'content_hash': content_hash(path),
           'citation_errors': cit['errors'], 'citation_warnings': cit['warnings'],
           'sensitive': sens, 'label_ok': label_ok, 'pass': not blocking, 'blocking': blocking}
    write_json(os.path.join(path, 'check.json'), rep)
    return rep


# ---------------------------------------------------------------- 三审

def refresh_approvals(ws, meta):
    """内容在审核后被改过，旧的审核签字全部作废，退回待初审。"""
    h = content_hash(ws.job_dir(meta['id']))
    if meta.get('approvals') and any(a['content_hash'] != h for a in meta['approvals']):
        ws.audit('system', 'approvals_reset', meta['id'], reason='内容在审核后被修改', content_hash=h)
        meta['approvals'] = []
        meta['state'] = 'draft'
        ws.save_job(meta)
    return meta


def review(ws, job_id, user, stage, approve, note=''):
    meta = refresh_approvals(ws, ws.load_job(job_id))
    m = ws.member(user)
    name, roles = STAGES[stage]
    if not roles & set(m['roles']):
        raise PermissionError(f'{m["name"]} 没有{name}权限（需要 {"/".join(sorted(roles))}）')
    done = [a['stage'] for a in meta['approvals']]
    if done != list(range(1, stage)):
        raise ValueError(f'{name}之前的审核还没走完（已完成：{done or "无"}）')
    if stage > 1 and user == meta['author']:
        raise PermissionError('作者不能复审、终审自己的稿子')
    if any(a['user'] == user for a in meta['approvals']):
        raise PermissionError('同一个人不能审两道')
    chk = read_json(os.path.join(ws.job_dir(job_id), 'check.json'), {})
    h = content_hash(ws.job_dir(job_id))
    if approve and (chk.get('content_hash') != h or not chk.get('pass')):
        raise ValueError('体检没通过或内容改过后没重新体检，先运行 check')
    if approve:
        meta['approvals'].append({'stage': stage, 'user': user, 'at': now_iso(), 'note': note, 'content_hash': h})
        meta['state'] = 'approved' if stage == 3 else f'stage{stage}_ok'
    else:
        meta['approvals'] = []
        meta['state'] = 'rejected'
    ws.save_job(meta)
    ws.audit(user, 'approve' if approve else 'reject', job_id, stage=stage, note=note, content_hash=h)
    return meta


# ---------------------------------------------------------------- AI 标识

def aigc_metadata(tenant, produce_id, propagator=None, propagate_id=None):
    """GB 45438-2025 附录 E 的隐式标识：字段名含 AIGC，值是 7 个键的 JSON。
    首次写入时传播方字段与生成方一致（标准要求），二次传播由平台改写这两个字段。"""
    lab = tenant['ai_label']
    producer = lab['content_producer']
    return {'AIGC': {'Label': '1', 'ContentProducer': producer, 'ProduceID': produce_id,
                     'ReservedCode1': '', 'ContentPropagator': propagator or producer,
                     'PropagateID': propagate_id or produce_id, 'ReservedCode2': ''}}


def sign_aigc(meta_obj, secret):
    """可选：用 ReservedCode1 存一个 HMAC 摘要，防标识被篡改（标准附录 F 思路，具体算法自定）。"""
    import hmac
    body = dict(meta_obj['AIGC'])
    body['ReservedCode1'] = ''
    mac = hmac.new(secret.encode(), json.dumps(body, sort_keys=True, ensure_ascii=False).encode(), 'sha256')
    meta_obj['AIGC']['ReservedCode1'] = mac.hexdigest()[:32]
    return meta_obj


def md_to_html(md, aigc):
    out = ['<!doctype html>', '<html lang="zh-CN"><head><meta charset="utf-8">',
           f'<meta name="AIGC" content="{html.escape(json.dumps(aigc["AIGC"], ensure_ascii=False))}">']
    title = ''
    body = []
    for line in md.splitlines():
        if line.startswith('# '):
            title = line[2:]
            body.append(f'<h1>{html.escape(title)}</h1>')
        elif line.startswith('## '):
            body.append(f'<h2>{html.escape(line[3:])}</h2>')
        elif line.startswith('> '):
            body.append(f'<p class="aigc-label"><strong>{html.escape(line[2:])}</strong></p>')
        elif line.startswith('- '):
            body.append(f'<li>{html.escape(line[2:])}</li>')
        elif line.strip():
            body.append(f'<p>{html.escape(line)}</p>')
    out.append(f'<title>{html.escape(title)}</title></head><body>')
    return '\n'.join(out + body + ['</body></html>', ''])


def srt_time(sec):
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f'{h:02d}:{m:02d}:{s:02d},{ms:03d}'


def make_srt(shots, label_text):
    out = []
    for i, s in enumerate(shots, 1):
        text = s['subtitle'] if i > 1 else f'{label_text}\n{s["subtitle"]}'
        out.append(f'{i}\n{srt_time(s["start"])} --> {srt_time(s["start"] + s["seconds"])}\n{text}\n')
    return '\n'.join(out)


# ---------------------------------------------------------------- 视频适配层

class VideoProvider:
    name = 'base'

    def render(self, shots, out_dir, label_text, size=(1080, 1920)):
        raise NotImplementedError


class MockProvider(VideoProvider):
    """不调任何接口：写渲染计划，并给每个镜头出一张带 AI 标识的 SVG 标题卡，方便甲方先审画面结构。"""
    name = 'mock'

    def render(self, shots, out_dir, label_text, size=(1080, 1920)):
        w, h = size
        fs = max(int(min(w, h) * LABEL_MIN_HEIGHT_RATIO) + 1, 12)
        os.makedirs(out_dir, exist_ok=True)
        files = []
        for s in shots:
            label = label_text if s['shot'] == 1 else 'AI生成'
            lfs = fs if s['shot'] == 1 else max(fs // 2, 12)
            svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}">'
                   f'<rect width="100%" height="100%" fill="#f4f8fb"/>'
                   f'<text x="40" y="{lfs + 30}" font-size="{lfs}" fill="#c00">{html.escape(label)}</text>'
                   f'<text x="40" y="{h // 2}" font-size="{int(fs * 0.9)}" fill="#222">{html.escape(s["subtitle"][:24])}</text>'
                   f'<text x="40" y="{h // 2 + fs * 2}" font-size="{int(fs * 0.6)}" fill="#666">{html.escape(s["visual"][:30])}</text>'
                   f'</svg>')
            p = os.path.join(out_dir, f'shot_{s["shot"]:02d}.svg')
            write_text(p, svg)
            files.append(os.path.basename(p))
        plan_obj = {'provider': self.name, 'size': [w, h], 'label_font_px': fs,
                    'total_seconds': round(sum(s['seconds'] for s in shots), 1), 'shots': shots, 'frames': files}
        write_json(os.path.join(out_dir, 'render_plan.json'), plan_obj)
        return plan_obj


PROVIDERS = {'mock': MockProvider}


# ---------------------------------------------------------------- 任务

def create_job(ws, job_id, topic, refs, author, use_llm=False, call=llm_call):
    ws.member(author)
    path = ws.job_dir(job_id)
    if os.path.exists(os.path.join(path, 'job.json')):
        raise FileExistsError(f'任务 {job_id} 已存在')
    note = ''
    if use_llm:
        d, note = draft_llm(topic, refs, ws.tenant, call=call)
    else:
        d = draft_offline(topic, refs, ws.tenant)
    write_text(os.path.join(path, 'article.md'), render_article_md(d, refs, ws.tenant))
    script = make_script(d['sentences'], ws.tenant.get('disclaimer', ''))
    write_json(os.path.join(path, 'script.json'), script)
    write_json(os.path.join(path, 'storyboard.json'), make_storyboard(script, ws.tenant['ai_label']['explicit_text']))
    meta = {'id': job_id, 'tenant': ws.code, 'topic': topic, 'refs': [r['id'] for r in refs],
            'author': author, 'created': now_iso(), 'state': 'draft', 'approvals': [],
            'mode': 'llm' if use_llm and not note else 'offline', 'note': note}
    ws.save_job(meta)
    ws.audit(author, 'create', job_id, topic=topic, refs=meta['refs'], mode=meta['mode'])
    return meta


def export_job(ws, job_id, out_dir, provider='mock', secret=None):
    meta = refresh_approvals(ws, ws.load_job(job_id))
    if meta['state'] != 'approved' or [a['stage'] for a in meta['approvals']] != [1, 2, 3]:
        raise PermissionError(f'没走完三审（当前 {meta["state"]}），不能导出发布包')
    path = ws.job_dir(job_id)
    md = read_text(os.path.join(path, 'article.md'))
    shots = read_json(os.path.join(path, 'storyboard.json'))
    script = read_json(os.path.join(path, 'script.json'))
    label = ws.tenant['ai_label']['explicit_text']
    produce_id = f'{ws.code}-{job_id}-{content_hash(path)[:12]}'
    aigc = aigc_metadata(ws.tenant, produce_id)
    if secret:
        sign_aigc(aigc, secret)
    os.makedirs(out_dir, exist_ok=True)
    write_text(os.path.join(out_dir, 'article.md'), md)
    write_text(os.path.join(out_dir, 'article.html'), md_to_html(md, aigc))
    voice = '\n'.join(x['text'] for x in script)
    write_text(os.path.join(out_dir, 'voiceover.txt'), f'{label}。\n{voice}\n{label}。\n')
    with open(os.path.join(out_dir, 'storyboard.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        wr = csv.DictWriter(f, fieldnames=list(shots[0].keys()))
        wr.writeheader()
        wr.writerows(shots)
    write_text(os.path.join(out_dir, 'subtitles.srt'), make_srt(shots, label))
    PROVIDERS[provider]().render(shots, os.path.join(out_dir, 'video'), label)
    write_json(os.path.join(out_dir, 'aigc_metadata.json'), aigc)
    write_json(os.path.join(out_dir, 'review_record.json'),
               {'job': job_id, 'topic': meta['topic'], 'refs': meta['refs'], 'approvals': meta['approvals']})
    files = {}
    for root, _, names in os.walk(out_dir):
        for n in sorted(names):
            if n == 'manifest.json':
                continue
            p = os.path.join(root, n)
            files[os.path.relpath(p, out_dir).replace('\\', '/')] = sha256_file(p)
    write_json(os.path.join(out_dir, 'manifest.json'),
               {'job': job_id, 'tenant': ws.code, 'produce_id': produce_id, 'exported': now_iso(), 'files': files})
    meta['state'] = 'exported'
    meta['produce_id'] = produce_id
    ws.save_job(meta)
    ws.audit('system', 'export', job_id, produce_id=produce_id, files=len(files))
    return produce_id


# ---------------------------------------------------------------- 数据复盘

def stats(rows):
    agg = {}
    for r in rows:
        k = (r['topic'], r['channel'])
        a = agg.setdefault(k, {'views': 0, 'likes': 0, 'shares': 0, 'comments': 0})
        for f in a:
            a[f] += int(r.get(f) or 0)
    out = []
    for (topic, ch), a in sorted(agg.items(), key=lambda kv: -kv[1]['views']):
        eng = (a['likes'] + a['shares'] + a['comments']) / a['views'] if a['views'] else 0
        out.append({'topic': topic, 'channel': ch, **a, 'engagement': round(eng, 4)})
    return out


# ---------------------------------------------------------------- 命令行

def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description='健康科普内容工作流：选题→限定引用起草→体检→三审→AI 标识→发布包')
    ap.add_argument('--tenant', default=os.path.join(here, 'sample', 'tenant.json'))
    ap.add_argument('--ws', default='ws')
    ap.add_argument('--kb', default=os.path.join(here, 'sample', 'kb.csv'))
    ap.add_argument('--sensitive', default=os.path.join(here, 'sample', 'sensitive.csv'))
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('plan', help='按健康日历排选题和开稿日')
    p.add_argument('--calendar', default=os.path.join(here, 'sample', 'calendar.csv'))
    p.add_argument('--from', dest='start', default=dt.date.today().isoformat())
    p.add_argument('--days', type=int, default=90)
    p = sub.add_parser('draft', help='限定引用起草图文、口播稿、分镜')
    p.add_argument('job')
    p.add_argument('--topic', required=True)
    p.add_argument('--refs', default='', help='逗号分隔的知识库编号；不填按标签匹配')
    p.add_argument('--author', required=True)
    p.add_argument('--llm', action='store_true')
    p = sub.add_parser('check', help='引用、敏感词、AI 标识体检')
    p.add_argument('job')
    p = sub.add_parser('review', help='三审')
    p.add_argument('job')
    p.add_argument('--as', dest='user', required=True)
    p.add_argument('--stage', type=int, choices=[1, 2, 3], required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--approve', action='store_true')
    g.add_argument('--reject', action='store_true')
    p.add_argument('--note', default='')
    p = sub.add_parser('export', help='导出发布包（必须三审通过）')
    p.add_argument('job')
    p.add_argument('--out', required=True)
    p.add_argument('--provider', default='mock', choices=sorted(PROVIDERS))
    p.add_argument('--secret', default=os.environ.get('HC_AIGC_SECRET'))
    sub.add_parser('audit', help='校验审计链有没有被改过')
    p = sub.add_parser('stats', help='发布数据复盘')
    p.add_argument('csv')
    a = ap.parse_args(argv)

    tenant = read_json(a.tenant)
    ws = Workspace(a.ws, tenant)
    try:
        if a.cmd == 'plan':
            rows = plan(read_csv(a.calendar), dt.date.fromisoformat(a.start), a.days)
            print('开稿日       节日日期     节日              主题')
            for r in rows:
                flag = '（已过开稿日，抓紧）' if r['overdue'] else ''
                print(f'{r["draft_due"]}  {r["date"]}  {r["name"]:<12}  {r["theme"]}{flag}')
        elif a.cmd == 'draft':
            kb = load_kb(a.kb)
            ids = [x.strip() for x in a.refs.split(',') if x.strip()]
            refs = pick_refs(kb, a.topic, ids or None)
            meta = create_job(ws, a.job, a.topic, refs, a.author, use_llm=a.llm)
            print(f'已起草 {a.job}（{meta["mode"]}，引用 {",".join(meta["refs"])}）{meta["note"]}')
            print(f'文件在 {ws.job_dir(a.job)}，可以直接改 article.md，改完重新 check')
        elif a.cmd == 'check':
            rep = run_check(ws, a.job, load_kb(a.kb), load_sensitive(a.sensitive))
            print('体检通过' if rep['pass'] else '体检不通过')
            for x in rep['blocking']:
                print('  ✗', x)
            for x in rep['citation_warnings']:
                print('  ! ', x)
            for h in rep['sensitive']:
                if h['level'] == 'warn':
                    print(f'  ! 提示词「{h["word"]}」：{h["context"]}（{h["suggest"]}）')
            return 0 if rep['pass'] else 2
        elif a.cmd == 'review':
            meta = review(ws, a.job, a.user, a.stage, a.approve, a.note)
            print(f'{a.job} 当前状态：{meta["state"]}')
        elif a.cmd == 'export':
            pid = export_job(ws, a.job, a.out, a.provider, a.secret)
            print(f'已导出到 {a.out}，内容编号 {pid}')
        elif a.cmd == 'audit':
            ok, line, n = ws.verify_audit()
            print(f'审计链完好，共 {n} 条' if ok else f'审计链在第 {line} 行断开，记录被改过')
            return 0 if ok else 3
        elif a.cmd == 'stats':
            for r in stats(read_csv(a.csv)):
                print(f'{r["topic"]}\t{r["channel"]}\t阅读 {r["views"]}\t互动率 {r["engagement"]:.1%}')
    except (PermissionError, ValueError, KeyError, FileNotFoundError, FileExistsError) as e:
        print('错误：', e, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
