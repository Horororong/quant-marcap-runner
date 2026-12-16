"""Local boundary tests only: neither external credentials nor source requests."""
import base64, copy, gzip, io, json, os, tempfile, unittest, zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from ncav_actions_bridge import Journal, validate_envelope
from ncav_collection_queue import classify_response, run, fingerprint, key
from ncav_official_requests import validate, classify

def task(page='1'):
    return dict(endpoint='official',corp_code='00123456',request=dict(method='GET',url='https://opendart.fss.or.kr/api/list.json',
        params=dict(corp_code='00123456',bgn_de='20100502',end_de='20110430',last_reprt_at='N',page_count='100',page_no=page)))
def plan():
    return dict(grant_id='ncav-fixture',tasks=[task()],max_http=4,max_http_per_run=2,max_runs=2,retries=0,
        seconds_per_execution=600,financial_publication='HOLD',classification='RESEARCH_ONLY',
        cohort_corps=['00123456'],signal_date='2010-04-30',inventory_start='20090101',inventory_end='20110430',
        valid_from='2026-11-13T00:00:00+09:00',valid_until='2026-11-19T23:59:59+09:00',max_reviewed_followups=1)
def response(page=1,pages=1,count=1):
    return json.dumps(dict(status='000',page_no=page,total_page=pages,total_count=count,
        list=[dict(corp_code='00123456',rcept_no='20110331000001',rcept_dt='20110331')])).encode()

class Missing(Exception):pass
class FakeStore:
    def __init__(self,p):
        self.module=SimpleNamespace(PRIVATE='fixture/private',PUBLIC='fixture/public',PREFIX='test/',BRANCH='fixture',Missing=Missing)
        self.module.content=lambda api,repo,path,ref: self.read(path)
        self.files={'test/budget.json':json.dumps(dict(executions=[],requests=[{'preserve':'B history'}],
            additional_finite_grants={'fy-fixture':{'executions':[],'requests':[{'old':1}]}},
            prepared_ncav_plans={fingerprint(p):dict(approved=True,plan=p)})).encode()}
        self.versions={k:'1'for k in self.files};self.fail_cas=False;self.writes=0
    def read(self,path):
        if path not in self.files:raise Missing()
        return self.files[path],self.versions[path]
    def __call__(self,method,path,body=None):
        if method=='GET' and path=='/repos/fixture/private':return dict(full_name='fixture/private',private=True,permissions={'push':True})
        if method=='GET' and '/actions/runs/'in path:return {'status':'completed'}
        if method!='PUT':raise AssertionError('Unexpected network-like operation')
        name=path.split('/contents/')[1]
        if name in self.files:
            if body.get('sha')!=self.versions[name] or self.fail_cas:raise RuntimeError('CAS_CONFLICT')
        elif 'sha'in body:raise AssertionError('Invalid creation')
        self.writes += 1
        self.files[name] = base64.b64decode(body['content'])
        self.versions[name] = format(self.writes + 1, '040x')
        return {'content': {'sha': self.versions[name]}, 'commit': {'sha': format(self.writes, '040x')}}

class Operations(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.p=plan();self.store=FakeStore(self.p)
    def journal(self,sub='one'):
        return Journal(self.store,self.store.module,self.root/sub,fingerprint(self.p))
    def execute(self,j,transport,**kw):
        with patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
            return run(self.p,j.root,approved=True,transport=transport,acquire_shared_day=lambda *a:None,
                now=datetime(2026,11,13,tzinfo=timezone.utc),max_http=2,mirror=j.mirror,preserve=j.preserve,**kw)
    def test_remote_charge_before_source_and_preserve_other_grants(self):
        before=json.loads(self.store.files['test/budget.json']);j=self.journal()
        def source(t):
            x=json.loads(self.store.files['test/budget.json'])['additional_finite_grants']['ncav-fixture']['queue_state']
            self.assertEqual(x['used_http'],1);self.assertEqual(x['tasks'][key(t)]['status'],'SENDING')
            return classify(t,response())
        out=self.execute(j,source);self.assertEqual(out['http'],1)
        after=json.loads(self.store.files['test/budget.json'])
        self.assertEqual(before['requests'],after['requests']);self.assertEqual(before['additional_finite_grants']['fy-fixture'],after['additional_finite_grants']['fy-fixture'])
        fresh=self.journal('fresh');self.assertEqual(self.execute(fresh,lambda t:self.fail('duplicate source'))['http'],0)
    def test_cas_failure_stops_before_source(self):
        j=self.journal();self.store.fail_cas=True
        with self.assertRaisesRegex(RuntimeError,'CAS'):self.execute(j,lambda t:self.fail('source before durable charge'))
    def test_interrupted_runner_no_reissue(self):
        j=self.journal()
        def die(t):raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.execute(j,die)
        fresh=self.journal('fresh');fresh.reconcile_completed_runner(self.store)
        self.assertEqual(self.execute(fresh,lambda t:self.fail('uncertain request repeated'))['http'],0)
        s=json.loads((fresh.root/'ledger.json').read_text());self.assertEqual(s['used_http'],1);self.assertEqual(s['tasks'][key(task())]['status'],'UNKNOWN')
    def test_unapproved_envelope_and_cross_budget_block(self):
        with self.assertRaises(PermissionError):validate_envelope({'approved':False,'plan':self.p},fingerprint(self.p))
        self.p['grant_id']='fy20-existing'
        with self.assertRaises(ValueError):validate_envelope({'approved':True,'plan':self.p},fingerprint(self.p))
    def test_scope_keys_period_and_hosts(self):
        validate(task(),self.p)
        bad=task();bad['request']['params']['crtfc_key']='fixture'
        with self.assertRaises(ValueError):validate(bad,self.p)
        bad=task();bad['request']['url']='https://example.com/api/list.json'
        with self.assertRaises(ValueError):validate(bad,self.p)
    def test_pagination_and_empty_are_not_certification(self):
        one=classify(task(),response());self.assertFalse(one['metadata']['complete_evidence'])
        self.assertEqual(classify(task(),b'{"status":"013"}')['status'],'NO_DATA')
        with self.assertRaises(ValueError):classify(task(),b'{"status":"000","list":[]}')
        with self.assertRaises(ValueError):classify(task('2'),response())
    def test_page_two_skipped_if_only_one_page(self):
        second=task('2');second['page_parent']=key(task());self.p['tasks'].append(second);self.store=FakeStore(self.p)
        j=self.journal();seen=[]
        def source(t):seen.append(t);return classify(t,response())
        self.execute(j,source);self.assertEqual(len(seen),1)
    def test_old_resolved_followup_cannot_change(self):
        self.p['tasks']=[dict(endpoint='fnlttSinglAcntAll.json',corp_code='00123456',bsns_year='2026',reprt_code='11012',fs_div='CFS')]
        self.store=FakeStore(self.p);j=self.journal();j.followups=[task()]
        self.execute(j,lambda t:dict(status='STORED',body=b'fixture'),reviewed_tasks=[task()])
        fresh=self.journal('fresh')
        with self.assertRaisesRegex(ValueError,'disappeared'):self.execute(fresh,lambda t:self.fail('unexpected source'))
    def test_existing_other_grant_request_cannot_be_recollected(self):
        j=self.journal();j.outer['requests'].append({'request':task()['request'],'status':'COMPLETE'})
        with self.assertRaisesRegex(ValueError,'PRIOR_SOURCE'):j.verify_requests()
        self.assertEqual(self.store.writes,0)
    def test_invalid_per_run_caps(self):
        self.p['per_run_http_caps']=[2,9]
        with self.assertRaisesRegex(ValueError,'PER_RUN'):validate_envelope({'approved':True,'plan':self.p},fingerprint(self.p))
    def test_viewer_unbound_document_and_empty_market_blocked(self):
        d=task();d['request']={'method':'GET','url':'https://opendart.fss.or.kr/api/document.xml','params':{'rcept_no':'20110331000001'}}
        with self.assertRaisesRegex(ValueError,'BOUND'):validate(d,self.p)
        m={'endpoint':'official','role':'signal_market','request':{'method':'GET','url':'https://data-dbg.krx.co.kr/svc/apis/sto/stk_bydd_trd','params':{'basDd':'20100430'}}}
        validate(m,self.p)
        with self.assertRaisesRegex(ValueError,'EMPTY'):classify(m,b'{"OutBlock_1":[]}')
    def test_deadline_checkpoint_retains_unrequested_without_reset(self):
        self.p['tasks'].append({**task(),'request':{**task()['request'],'params':{**task()['request']['params'],'bgn_de':'20100503'}}})
        self.store=FakeStore(self.p);j=self.journal();ticks=iter([0,0,571])
        out=self.execute(j,lambda t:classify(t,response()),clock=lambda:next(ticks))
        self.assertEqual(out['status'],'CHECKPOINT_TIME');self.assertEqual(out['http'],1)
        self.assertEqual(out['remaining_unrequested'],1)
    def test_nonheld_followup_cannot_skip_selection_review(self):
        self.p['followup_roles']=['held_annual'];self.store=FakeStore(self.p);j=self.journal()
        t=task();t['role']='held_annual';t['source_binding']={'kind':'dart_list','sha256':'0'*64};j.followups=[t]
        with self.assertRaisesRegex(ValueError,'HOLDING_REVIEW_REQUIRED'):j.verify_requests()
    def test_exact_viewer_node_binding(self):
        from ncav_actions_bridge import digest
        body=b'''var node1 = {}; node1['rcpNo'] = "20100331000001"; node1['dcmNo'] = "123"; node1['eleId'] = "25"; node1['offset'] = "100"; node1['length'] = "200"; node1['dtd'] = "dart3.xsd";'''
        h=digest(body);t=task();t['source_binding']={'kind':'viewer_node','sha256':h}
        t['request']={'method':'GET','url':'https://dart.fss.or.kr/report/viewer.do','params':dict(rcpNo='20100331000001',dcmNo='123',eleId='25',offset='100',length='200',dtd='dart3.xsd')}
        self.p['tasks']=[t];self.store=FakeStore(self.p);name='test/raw/'+h+'.bin.gz';self.store.files[name]=gzip.compress(body);self.store.versions[name]='1'
        j=self.journal();j.verify_requests();j.plan['tasks'][0]['request']['params']['offset']='101'
        with self.assertRaisesRegex(ValueError,'NODE_NOT_IN'):j.verify_requests()

    def test_legacy_fy_no_document_is_terminal_and_next_receipt_resumes(self):
        receipts = ['20150331000001', '20150331000002']
        self.p.update(scope='arithmetic_coverage', tasks=[
            dict(endpoint='document.xml', receipt=receipt, legacy_fy_backfill=True)
            for receipt in receipts
        ])
        self.store = FakeStore(self.p)
        j = self.journal()
        missing = b'<result><status>014</status><message>File missing</message></result>'
        calls = []

        def source(request):
            receipt = request['receipt']
            calls.append(receipt)
            if receipt == receipts[0]:
                return classify_response(request, missing)
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, 'w') as document:
                document.writestr(receipt + '.xml', '<DOCUMENT/>')
            return classify_response(request, archive.getvalue())

        with patch.dict(os.environ, {'GITHUB_RUN_ID':'321'}):
            first = run(self.p, j.root, approved=True, transport=source,
                acquire_shared_day=lambda *args: None, mirror=j.mirror, preserve=j.preserve,
                max_http=1, now=datetime(2026, 11, 13, tzinfo=timezone.utc))
        self.assertEqual(first['http'], 1)
        self.assertEqual(first['status'], 'CHECKPOINT_HTTP')
        fresh = self.journal('fresh-day')
        self.assertEqual(self.execute(fresh, source)['http'], 1)
        self.assertEqual(calls, receipts)
        state = json.loads((fresh.root / 'ledger.json').read_text())
        self.assertEqual([state['tasks'][key(task)]['status'] for task in self.p['tasks']],
                         ['NO_DATA', 'STORED'])

    def test_legacy_fy_blocks_service_error_and_wrong_zip(self):
        request = dict(endpoint='document.xml', receipt='20150331000001', legacy_fy_backfill=True)
        with self.assertRaisesRegex(ValueError, 'UNEXPECTED_RESPONSE'):
            classify_response(request, b'<result><status>020</status></result>')
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as body:
            body.writestr('20150331000002.xml', '<DOCUMENT/>')
        with self.assertRaisesRegex(ValueError, 'RECEIPT_MISMATCH'):
            classify_response(request, buffer.getvalue())


class CampaignLimits(unittest.TestCase):
    def setUp(self):
        import ncav_fy2013_campaign as c
        self.c = c
        self.now = datetime.fromisoformat('2026-11-30T22:00:00+09:00')
        self.tasks = [dict(endpoint='document.xml', receipt=f'20140328{i:06d}',
                           corp_code='00000001', legacy_fy_backfill=True) for i in range(80)]
        self.plan = dict(grant_id=c.GRANT, campaign='FY2013_KOSDAQ_ANNUAL', scope='arithmetic_coverage',
                         tasks=self.tasks, valid_from=c.START, valid_until=c.END, classification='RESEARCH_ONLY',
                         financial_publication='HOLD', max_http=80, max_runs=84, max_http_per_run=40,
                         retries=0, seconds_per_execution=600, max_reviewed_followups=0,
                         pilot_fingerprint=c.PILOT_SHA, pilot_used_http=40)
        self.pilot = {'runs':[dict(day=self.now.isoformat(), http=40, status='NORMAL_EXIT')]}

    def test_exact_scope_and_time(self):
        p = self.plan
        e = dict(approved=True, plan=p)
        self.assertEqual(self.c.validate_campaign(e, fingerprint(p)), p)
        for changed in (dict(p, retries=1), dict(p, valid_until='2027-01-01T00:00:00+09:00'),
                        dict(p, grant_id='ncav-other')):
            with self.assertRaisesRegex(RuntimeError, 'CAMPAIGN_'):
                self.c.validate_campaign(dict(e, plan=changed), fingerprint(changed))
        self.assertTrue(self.c.inside_window(self.now))
        self.assertFalse(self.c.inside_window(datetime.fromisoformat('2026-12-07T21:07:16+09:00')))

    def test_same_day_seed_and_limits(self):
        p, c = self.plan, self.c
        first = {key(t):dict(status='STORED') for t in self.tasks[:39]}
        self.assertEqual(c.run_limit(p, self.pilot, dict(tasks=first), self.now), 1)
        first[key(self.tasks[39])] = dict(status='NO_DATA')
        blank = {'tasks':first}
        self.assertEqual(c.run_limit(p, self.pilot, blank, self.now), 40)
        complete = dict(blank, runs=[dict(day=self.now.isoformat(), http=40, status='CHECKPOINT_HTTP')]*11)
        self.assertEqual(c.run_limit(p, self.pilot, complete, self.now), 0)
        tomorrow = datetime.fromisoformat('2026-12-01T00:10:00+09:00')
        self.assertEqual(c.run_limit(p, self.pilot, complete, tomorrow), 40)

    def test_clean_partial_checkpoint_does_not_open_extra_scope(self):
        p, c = dict(self.plan, pilot_used_http=35), self.c
        queued = {key(t):dict(status='STORED') for t in self.tasks[:40]}
        self.assertEqual(c.run_limit(p, self.pilot, dict(tasks=queued), self.now), 5)
        queued.update({key(t):dict(status='STORED') for t in self.tasks[40:45]})
        self.assertEqual(c.run_limit(p, self.pilot, dict(tasks=queued), self.now), 35)

    def test_failed_slice_and_secondary_ceiling(self):
        c = self.c
        failed = dict(runs=[dict(day=self.now.isoformat(), http=1, status='STOP_FAILURE')])
        with self.assertRaisesRegex(RuntimeError, 'CAMPAIGN_PRIOR_RUN_HELD'):
            c.run_limit(self.plan, self.pilot, failed, self.now)
        from datetime import timedelta
        self.assertFalse(c.guard_hour([self.now-timedelta(minutes=m) for m in (0, 30, 69)], self.now))
        self.assertTrue(c.guard_hour([self.now-timedelta(minutes=m) for m in (0, 30, 70)], self.now))

    def reviewed_interruption(self):
        c = self.c
        failed, following = (dict(self.tasks[0], receipt=receipt)
                             for receipt in (c.UNAVAILABLE_RECEIPT, c.RESUME_RECEIPT))
        plan = dict(self.plan, tasks=[*self.tasks[:40], failed, following])
        held = dict(id="verified-incident", day=self.now.isoformat(), status="STOP_FAILURE", http=39,
                    remaining_unrequested=346, github_run_id=c.TIMEOUT_ACTION)
        tasks = {key(t): {"status": "STORED"} for t in self.tasks[:40]}
        tasks[key(failed)] = dict(status="FAILED", run_id=held["id"], error_class="TimeoutError")
        state = dict(plan_hash=fingerprint(plan), used_http=41, runs=[held], tasks=tasks)
        return plan, state, failed, following

    def test_reviewed_timeout_leaves_attempt_and_resumes_first_unrequested(self):
        c = self.c
        p, state, failed, following = self.reviewed_interruption()
        original = copy.deepcopy(state["tasks"][key(failed)])
        now = datetime.fromisoformat("2026-12-04T21:30:00+09:00")
        cap = c.run_limit(p, self.pilot, state, now)
        self.assertEqual(cap, 1)
        c.allow_predecessor({"status": "completed", "conclusion": "failure", "id": 47159867286}, state)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            path.write_text(json.dumps(state))
            called = []
            def source(request):
                called.append(request)
                b = io.BytesIO()
                with zipfile.ZipFile(b, "w") as z:
                    z.writestr(request["receipt"] + ".xml", "<DOCUMENT/>")
                return classify_response(request, b.getvalue())
            result = run(p, directory, approved=True, transport=source,
                         acquire_shared_day=lambda *_: None, now=now, max_http=cap)
            restored = json.loads(path.read_text())
            self.assertEqual(called, [following])
            self.assertEqual(restored["tasks"][key(failed)], original)
            self.assertEqual(restored["tasks"][key(following)]["status"], "STORED")
            self.assertEqual(result["total_http"], 42)
            self.assertEqual(result["remaining_unrequested"], 0)

    def test_unreviewed_errors_workflows_and_positions_remain_held(self):
        c = self.c
        p, state, failed, following = self.reviewed_interruption()
        with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_PRIOR_WORKFLOW_HELD"):
            c.allow_predecessor({"status": "completed", "conclusion": "failure", "id": 123}, state)
        with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_RESUME_POSITION"):
            unexpected = dict(following, receipt="20140331002079")
            c.run_limit(dict(p, tasks=[*p["tasks"][:-1], unexpected]), self.pilot, state, self.now)
        for changes in ({"error_class": "PermissionError"}, {"sha256": "9" * 64}, {"run_id": "different"}):
            with self.subTest(changes=changes):
                altered = copy.deepcopy(state)
                altered["tasks"][key(failed)].update(changes)
                with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_PRIOR_RUN_HELD"):
                    c.run_limit(p, self.pilot, altered, self.now)
        extra_failure = copy.deepcopy(state)
        extra_failure["runs"].append(dict(extra_failure["runs"][0], id="new-timeout"))
        with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_PRIOR_RUN_HELD"):
            c.run_limit(p, self.pilot, extra_failure, self.now)

    def test_extension_window_requires_exact_approved_record(self):
        c = self.c
        inside = datetime.fromisoformat("2026-12-17T00:10:00+09:00")
        self.assertTrue(c.inside_window(inside))
        self.assertFalse(c.inside_window(inside, extension=False))
        for outside in ("2026-12-10T12:00:00+09:00", "2026-12-24T00:00:00+09:00"):
            self.assertFalse(c.inside_window(datetime.fromisoformat(outside)))
        self.assertEqual(c.window_end(inside), datetime.fromisoformat(c.EXTENSION_END))
        self.assertEqual(c.window_end(self.now), datetime.fromisoformat(c.END))
        record = {"approved": True, "grant_id": c.GRANT, "plan_fingerprint": "a" * 64,
                  "valid_from": c.EXTENSION_START, "valid_until": c.EXTENSION_END,
                  "reviewed_stop_action": c.SECOND_STOP_ACTION}
        c.validate_extension({c.EXTENSIONS: {"x": record}}, "a" * 64)
        for ledger in ({}, {c.EXTENSIONS: {"x": dict(record, approved=False)}},
                       {c.EXTENSIONS: {"x": dict(record, valid_until="2026-12-31T23:59:59+09:00")}},
                       {c.EXTENSIONS: {"x": dict(record, plan_fingerprint="b" * 64)}},
                       {c.EXTENSIONS: {"x": dict(record, max_http=999)}},
                       {c.EXTENSIONS: {"x": record, "y": record}}):
            with self.subTest(ledger=ledger):
                with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_EXTENSION_NOT_APPROVED"):
                    c.validate_extension(ledger, "a" * 64)

    def second_interruption(self):
        c = self.c
        p, state, failed, following = self.reviewed_interruption()
        stopped, after = (dict(self.tasks[0], receipt=receipt)
                          for receipt in ("20140331009001", "20140331009002"))
        plan = dict(p, tasks=[*p["tasks"], stopped, after])
        second = dict(id="second-incident", day="2026-12-04T21:32:57+09:00", status="STOP_FAILURE",
                      http=18, remaining_unrequested=328, github_run_id=c.SECOND_STOP_ACTION)
        state = copy.deepcopy(state)
        state["tasks"][key(following)] = {"status": "STORED"}
        state["tasks"][key(stopped)] = dict(status="FAILED", run_id=second["id"], error_class="Stop")
        state["runs"].append(second)
        state.update(plan_hash=fingerprint(plan), used_http=43)
        return plan, state, (failed, stopped), after

    def test_second_reviewed_stop_resumes_after_its_receipt(self):
        c = self.c
        p, state, failures, after = self.second_interruption()
        originals = {key(f): copy.deepcopy(state["tasks"][key(f)]) for f in failures}
        now = datetime.fromisoformat("2026-12-17T00:10:00+09:00")
        cap = c.run_limit(p, self.pilot, state, now)
        self.assertEqual(cap, 1)
        for action in (c.SECOND_STOP_ACTION, 47709521932):
            c.allow_predecessor({"status": "completed", "conclusion": "failure", "id": action}, state)
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "ledger.json").write_text(json.dumps(state))
            called = []
            def source(request):
                called.append(request)
                b = io.BytesIO()
                with zipfile.ZipFile(b, "w") as z:
                    z.writestr(request["receipt"] + ".xml", "<DOCUMENT/>")
                return classify_response(request, b.getvalue())
            with self.assertRaisesRegex(PermissionError, "Outside approved window"):
                run(p, directory, approved=True, transport=source,
                    acquire_shared_day=lambda *_: None, now=now, max_http=cap)
            self.assertEqual(called, [])
            result = run(p, directory, approved=True, transport=source,
                         acquire_shared_day=lambda *_: None, now=now, max_http=cap,
                         window=(c.EXTENSION_START, c.EXTENSION_END))
            restored = json.loads(Path(directory, "ledger.json").read_text())
            self.assertEqual(called, [after])
            for k, original in originals.items():
                self.assertEqual(restored["tasks"][k], original)
            self.assertEqual(result["total_http"], 44)
            self.assertEqual(result["remaining_unrequested"], 0)

    def test_unreviewed_second_stop_remains_held(self):
        c = self.c
        p, state, failures, after = self.second_interruption()
        stopped = failures[1]
        for run_changes, task_changes in (({"github_run_id": "123"}, {}), ({"http": 19}, {}),
                                          ({"remaining_unrequested": 327}, {}), ({}, {"error_class": "ValueError"}),
                                          ({}, {"http_status": 500}), ({}, {"run_id": "other"})):
            with self.subTest(run=run_changes, task=task_changes):
                altered = copy.deepcopy(state)
                altered["runs"][-1].update(run_changes)
                altered["tasks"][key(stopped)].update(task_changes)
                with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_PRIOR_RUN_HELD"):
                    c.run_limit(p, self.pilot, altered, self.now)
        third = copy.deepcopy(state)
        third["runs"].append(dict(third["runs"][-1], id="third-incident"))
        with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_PRIOR_RUN_HELD"):
            c.run_limit(p, self.pilot, third, self.now)
        skipped = dict(p, tasks=[*p["tasks"][:-2], dict(after, receipt="20140331009003"), *p["tasks"][-2:]])
        with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_RESUME_POSITION"):
            c.run_limit(skipped, self.pilot, state, self.now)
        with self.assertRaisesRegex(RuntimeError, "CAMPAIGN_PRIOR_WORKFLOW_HELD"):
            c.allow_predecessor({"status": "completed", "conclusion": "failure", "id": 123}, state)

if __name__=='__main__':unittest.main()
