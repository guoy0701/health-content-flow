import datetime as dt
import json
import os
import shutil
import tempfile
import unittest

import hcflow as h

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, 'sample')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.tenant = h.read_json(os.path.join(SAMPLE, 'tenant.json'))
        self.ws = h.Workspace(self.tmp, self.tenant)
        self.kb = h.load_kb(os.path.join(SAMPLE, 'kb.csv'))
        self.words = h.load_sensitive(os.path.join(SAMPLE, 'sensitive.csv'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def new_job(self, jid='J1', **kw):
        refs = h.pick_refs(self.kb, '世界肾脏日')
        return h.create_job(self.ws, jid, '世界肾脏日', refs, 'zhang', **kw)

    def article_path(self, jid='J1'):
        return os.path.join(self.ws.job_dir(jid), 'article.md')

    def edit(self, old, new, jid='J1'):
        p = self.article_path(jid)
        s = open(p, encoding='utf-8').read()
        self.assertIn(old, s)
        h.write_text(p, s.replace(old, new))

    def approve_all(self, jid='J1'):
        h.run_check(self.ws, jid, self.kb, self.words)
        h.review(self.ws, jid, 'zhang', 1, True)
        h.review(self.ws, jid, 'li', 2, True)
        return h.review(self.ws, jid, 'wang', 3, True)


class TestPlan(unittest.TestCase):
    def test_nth_and_last_weekday(self):
        self.assertEqual(h.resolve_date({'month': '3', 'rule': 'nth:2:thu'}, 2027), dt.date(2027, 3, 11))
        self.assertEqual(h.resolve_date({'month': '11', 'rule': 'nth:3:wed'}, 2027), dt.date(2027, 11, 17))
        self.assertEqual(h.resolve_date({'month': '1', 'rule': 'last:sun'}, 2027), dt.date(2027, 1, 31))
        self.assertEqual(h.resolve_date({'month': '12', 'rule': 'last:sun'}, 2026), dt.date(2026, 12, 27))

    def test_plan_window_and_overdue(self):
        rows = h.read_csv(os.path.join(SAMPLE, 'calendar.csv'))
        out = h.plan(rows, dt.date(2027, 2, 20), 30)
        names = [r['name'] for r in out]
        self.assertIn('世界肾脏日', names)
        self.assertNotIn('世界癌症日', names)
        kidney = next(r for r in out if r['name'] == '世界肾脏日')
        self.assertTrue(kidney['overdue'])          # 开稿日 02-18 已过
        self.assertEqual(out, sorted(out, key=lambda r: r['draft_due']))

    def test_plan_crosses_year(self):
        rows = h.read_csv(os.path.join(SAMPLE, 'calendar.csv'))
        out = h.plan(rows, dt.date(2026, 12, 20), 60)
        self.assertIn('世界癌症日', [r['name'] for r in out])


class TestKB(Base):
    def test_retired_refs_not_picked_or_allowed(self):
        refs = h.pick_refs(self.kb, '饮食')
        self.assertNotIn('KB-04', [r['id'] for r in refs])
        with self.assertRaises(ValueError):
            h.pick_refs(self.kb, '饮食', ['KB-04'])
        with self.assertRaises(KeyError):
            h.pick_refs(self.kb, '饮食', ['KB-99'])

    def test_no_refs_no_draft(self):
        with self.assertRaises(ValueError):
            h.create_job(self.ws, 'J0', '没有资料的主题', [], 'zhang')


class TestCheck(Base):
    def test_clean_draft_passes(self):
        self.new_job()
        rep = h.run_check(self.ws, 'J1', self.kb, self.words)
        self.assertTrue(rep['pass'], rep['blocking'])
        self.assertEqual(rep['citation_warnings'], [])

    def test_number_not_in_source_blocks(self):
        self.new_job()
        self.edit('不超过5克', '不超过3克')
        rep = h.run_check(self.ws, 'J1', self.kb, self.words)
        self.assertFalse(rep['pass'])
        self.assertTrue(any('3' in e and 'KB-03' in e for e in rep['citation_errors']))

    def test_uncited_number_and_unknown_ref_block(self):
        self.new_job()
        self.edit('有疑问请咨询专业医生。[编]', '约90%的人不知道自己有肾病。\n这是新说法。[KB-09]')
        rep = h.run_check(self.ws, 'J1', self.kb, self.words)
        errs = '\n'.join(rep['citation_errors'])
        self.assertIn('含数字但没有出处', errs)
        self.assertIn('KB-09', errs)

    def test_uncited_claim_is_warning(self):
        self.new_job()
        self.edit('有疑问请咨询专业医生。[编]', '多喝水对肾脏好。')
        rep = h.run_check(self.ws, 'J1', self.kb, self.words)
        self.assertTrue(rep['pass'])
        self.assertTrue(any('多喝水' in w for w in rep['citation_warnings']))

    def test_sensitive_block_and_warn(self):
        self.new_job()
        self.edit('有疑问请咨询专业医生。[编]', '这个方法能根治肾病，自行停药也没关系。[编]')
        rep = h.run_check(self.ws, 'J1', self.kb, self.words)
        self.assertFalse(rep['pass'])
        levels = {x['word']: x['level'] for x in rep['sensitive']}
        self.assertEqual(levels.get('根治'), 'block')
        self.assertEqual(levels.get('停药'), 'warn')

    def test_missing_label_blocks(self):
        self.new_job()
        self.edit(self.tenant['ai_label']['explicit_text'], '一段别的话')
        rep = h.run_check(self.ws, 'J1', self.kb, self.words)
        self.assertFalse(rep['label_ok'])
        self.assertFalse(rep['pass'])

    def test_citation_inside_sentence_parsed(self):
        sents = h.parse_article_md('甲[KB-01]和乙[KB-02]都重要。\n丙。[KB-03]\n')
        self.assertEqual(sents[0]['refs'], ['KB-01', 'KB-02'])
        self.assertEqual(sents[1]['refs'], ['KB-03'])


class TestReview(Base):
    def test_full_flow(self):
        self.new_job()
        meta = self.approve_all()
        self.assertEqual(meta['state'], 'approved')
        self.assertEqual([a['stage'] for a in meta['approvals']], [1, 2, 3])

    def test_must_check_first(self):
        self.new_job()
        with self.assertRaises(ValueError):
            h.review(self.ws, 'J1', 'zhang', 1, True)

    def test_order_roles_and_separation(self):
        self.new_job()
        h.run_check(self.ws, 'J1', self.kb, self.words)
        with self.assertRaises(ValueError):
            h.review(self.ws, 'J1', 'li', 2, True)           # 跳过初审
        with self.assertRaises(PermissionError):
            h.review(self.ws, 'J1', 'li', 1, True)           # 医生没有初审权限
        h.review(self.ws, 'J1', 'zhao', 1, True)
        with self.assertRaises(PermissionError):
            h.review(self.ws, 'J1', 'zhao', 2, True)         # 编辑没有医学复审权限
        h.review(self.ws, 'J1', 'li', 2, True)
        with self.assertRaises(PermissionError):
            h.review(self.ws, 'J1', 'zhang', 3, True)        # 作者不能终审

    def test_same_person_cannot_review_twice(self):
        self.tenant['members'].append({'user': 'boss', 'name': '全能', 'roles': ['editor', 'medical', 'chief']})
        self.new_job()
        h.run_check(self.ws, 'J1', self.kb, self.words)
        h.review(self.ws, 'J1', 'boss', 1, True)
        with self.assertRaises(PermissionError):
            h.review(self.ws, 'J1', 'boss', 2, True)

    def test_failed_check_cannot_be_approved(self):
        self.new_job()
        self.edit('有疑问请咨询专业医生。[编]', '包治百病。[编]')
        h.run_check(self.ws, 'J1', self.kb, self.words)
        with self.assertRaises(ValueError):
            h.review(self.ws, 'J1', 'zhang', 1, True)

    def test_edit_after_approval_resets(self):
        self.new_job()
        self.approve_all()
        self.edit('有疑问请咨询专业医生。', '有疑问请咨询医生。')
        meta = h.refresh_approvals(self.ws, self.ws.load_job('J1'))
        self.assertEqual(meta['approvals'], [])
        self.assertEqual(meta['state'], 'draft')
        with self.assertRaises(PermissionError):
            h.export_job(self.ws, 'J1', os.path.join(self.tmp, 'out'))

    def test_reject_clears(self):
        self.new_job()
        h.run_check(self.ws, 'J1', self.kb, self.words)
        h.review(self.ws, 'J1', 'zhang', 1, True)
        meta = h.review(self.ws, 'J1', 'li', 2, False, '高危人群表述不完整')
        self.assertEqual(meta['state'], 'rejected')
        self.assertEqual(meta['approvals'], [])

    def test_outsider_rejected(self):
        self.new_job()
        h.run_check(self.ws, 'J1', self.kb, self.words)
        with self.assertRaises(PermissionError):
            h.review(self.ws, 'J1', 'stranger', 1, True)


class TestExport(Base):
    def test_export_package(self):
        self.new_job()
        self.approve_all()
        out = os.path.join(self.tmp, 'out')
        pid = h.export_job(self.ws, 'J1', out, secret='k')
        man = h.read_json(os.path.join(out, 'manifest.json'))
        for rel, digest in man['files'].items():
            self.assertEqual(h.sha256_file(os.path.join(out, rel)), digest)
        aigc = h.read_json(os.path.join(out, 'aigc_metadata.json'))['AIGC']
        self.assertEqual(set(aigc), {'Label', 'ContentProducer', 'ProduceID', 'ReservedCode1',
                                     'ContentPropagator', 'PropagateID', 'ReservedCode2'})
        self.assertEqual(aigc['ProduceID'], pid)
        self.assertEqual(aigc['PropagateID'], aigc['ProduceID'])          # 首次写入传播方=生成方
        self.assertEqual(aigc['ContentPropagator'], aigc['ContentProducer'])
        self.assertTrue(aigc['ReservedCode1'])
        html_text = open(os.path.join(out, 'article.html'), encoding='utf-8').read()
        self.assertIn('<meta name="AIGC"', html_text)
        label = self.tenant['ai_label']['explicit_text']
        self.assertIn(label, html_text)
        self.assertTrue(open(os.path.join(out, 'voiceover.txt'), encoding='utf-8').read().startswith(label))
        srt = open(os.path.join(out, 'subtitles.srt'), encoding='utf-8').read()
        self.assertIn(label, srt.split('\n\n')[0])
        plan = h.read_json(os.path.join(out, 'video', 'render_plan.json'))
        self.assertGreaterEqual(plan['shots'][0]['seconds'], h.LABEL_MIN_SECONDS)
        self.assertGreaterEqual(plan['label_font_px'] / min(plan['size']), h.LABEL_MIN_HEIGHT_RATIO)
        self.assertEqual(self.ws.load_job('J1')['state'], 'exported')

    def test_signature_changes_with_content(self):
        a = h.sign_aigc(h.aigc_metadata(self.tenant, 'X1'), 's')
        b = h.sign_aigc(h.aigc_metadata(self.tenant, 'X2'), 's')
        self.assertNotEqual(a['AIGC']['ReservedCode1'], b['AIGC']['ReservedCode1'])

    def test_srt_time(self):
        self.assertEqual(h.srt_time(3725.5), '01:02:05,500')


class TestAudit(Base):
    def test_chain_and_tamper(self):
        self.new_job()
        self.approve_all()
        ok, line, n = self.ws.verify_audit()
        self.assertTrue(ok)
        self.assertGreaterEqual(n, 4)
        lines = open(self.ws.audit_path, encoding='utf-8').read().splitlines()
        rec = json.loads(lines[1])
        rec['note'] = '事后补的意见'
        lines[1] = json.dumps(rec, ensure_ascii=False)
        h.write_text(self.ws.audit_path, '\n'.join(lines) + '\n')
        ok, line, _ = self.ws.verify_audit()
        self.assertFalse(ok)
        self.assertEqual(line, 2)

    def test_tenants_isolated(self):
        other = dict(self.tenant, org_code='OTHER-01')
        ws2 = h.Workspace(self.tmp, other)
        self.new_job()
        with self.assertRaises(FileNotFoundError):
            ws2.load_job('J1')


class TestLLM(Base):
    def test_good_output_used(self):
        def fake(messages):
            return json.dumps({'title': '肾脏日', 'sentences': [
                {'text': '慢性肾脏病早期往往没感觉。', 'refs': ['KB-01']},
                {'text': '成年人每天吃盐别超过5克。', 'refs': ['KB-03']}]}, ensure_ascii=False)
        meta = self.new_job(use_llm=True, call=fake)
        self.assertEqual(meta['mode'], 'llm')
        self.assertTrue(h.run_check(self.ws, 'J1', self.kb, self.words)['pass'])

    def test_fabricated_number_falls_back(self):
        def fake(messages):
            return json.dumps({'title': 'x', 'sentences': [
                {'text': '每天吃盐别超过2克。', 'refs': ['KB-03']}]}, ensure_ascii=False)
        meta = self.new_job(use_llm=True, call=fake)
        self.assertEqual(meta['mode'], 'offline')
        self.assertIn('无出处', meta['note'])

    def test_garbage_falls_back(self):
        meta = self.new_job(use_llm=True, call=lambda m: '抱歉，我无法回答')
        self.assertEqual(meta['mode'], 'offline')

    def test_prompt_contains_only_given_refs(self):
        seen = {}

        def fake(messages):
            seen['m'] = messages
            return '{}'
        refs = [self.kb['KB-01']]
        h.draft_llm('世界肾脏日', refs, self.tenant, call=fake)
        user = seen['m'][1]['content']
        self.assertIn('KB-01', user)
        self.assertNotIn('KB-03', user)


class TestStats(unittest.TestCase):
    def test_stats(self):
        out = h.stats(h.read_csv(os.path.join(SAMPLE, 'metrics.csv')))
        self.assertEqual(out[0]['views'], 5400)
        self.assertAlmostEqual(out[0]['engagement'], (210 + 330 + 41) / 5400, places=4)


if __name__ == '__main__':
    unittest.main()
