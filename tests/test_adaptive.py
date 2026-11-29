import json
import tempfile
import threading
import unittest
from pathlib import Path
from test_router import r, CONFIG, TOOL, req, or_text, gem_text, provider


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name); self.now=2000000
        self.ledger=r.Ledger(self.base,clock=lambda:self.now)
        self.providers=r.active(CONFIG)
        self.bucket='implementation:plain'

    def record(self,name,result,elapsed=2,bucket=None,count=1,model=None):
        for _ in range(count):
            self.ledger.outcome(name,performance=(model or self.providers[name]['model'],bucket or self.bucket,result,elapsed))

    def test_cold_start_neutral(self):
        self.record('openrouter','ok',count=3)
        self.assertEqual(self.ledger.status(self.providers)['openrouter']['performance_14d'][self.bucket]['routing_bonus'],0)

    def test_learned_choice(self):
        self.record('openrouter','error',count=8)
        self.record('gemini','ok',count=8)
        selected,_,_=self.ledger.reserve(self.providers,{'grok'},preferred='openrouter',bucket=self.bucket,probe=True)
        self.assertEqual(selected,'gemini')

    def test_latency_tiebreak_and_bounded_score(self):
        fast=[[self.now,'ok',1]]*48
        slow=[[self.now,'ok',59]]*48
        self.assertGreater(r.adaptive_bonus(fast),r.adaptive_bonus(slow))
        self.assertLessEqual(abs(r.adaptive_bonus([[self.now,'error',0]]*48)),0.15)

    def test_affinity_wins(self):
        self.record('openrouter','error',count=8)
        self.record('gemini','ok',count=8)
        self.assertEqual(self.ledger.reserve(self.providers,set(),affinity='openrouter',bucket=self.bucket,probe=True)[0],'openrouter')

    def test_limits_win(self):
        self.record('gemini','ok',count=8)
        providers=r.active(dict(CONFIG,routing={'gemini':{'rpm':1,'rpd':1}}))
        self.ledger.reserve(providers,set(),forced='gemini')
        self.assertNotEqual(self.ledger.reserve(providers,set(),bucket=self.bucket,probe=True)[0],'gemini')

    def test_task_phase_and_model_separation(self):
        self.record('gemini','ok',count=4,bucket='analysis:tools')
        self.record('gemini','error',count=4,model='gemini-3.1-flash-lite')
        status=self.ledger.status(self.providers)['gemini']['performance_14d']
        self.assertEqual(set(status),{'analysis:tools'})
        changed=r.active(dict(CONFIG,routing={'gemini':{'model':'gemini-3.1-flash-lite'}}))
        self.assertEqual(set(self.ledger.status(changed)['gemini']['performance_14d']),{self.bucket})

    def test_retention_and_restart(self):
        self.record('openrouter','ok',count=60)
        new=r.Ledger(self.base,clock=lambda:self.now)
        self.assertEqual(new.status(self.providers)['openrouter']['performance_14d'][self.bucket]['samples'],48)
        self.now+=r.WINDOW+1
        self.assertEqual(new.status(self.providers)['openrouter']['performance_14d'],{})

    def test_no_forced_or_quota_samples(self):
        config={'OPENROUTER_API_KEY':'sk-or-test'}
        route=r.Router(config,self.base,lambda *a,**kw:or_text())
        route.route(req(),forced='openrouter')
        def limited(*a,**kw): raise r.Failure(429,'quota')
        route.transport=limited
        with self.assertRaises(r.Failure): route.route(req())
        self.assertEqual(route.ledger.status(route.providers)['openrouter']['performance_14d'],{})

    def test_success_and_truncation(self):
        route=r.Router({'OPENROUTER_API_KEY':'sk-or-test'},self.base,lambda *a,**kw:or_text())
        route.route(req('private prompt'))
        route.transport=lambda *a,**kw:dict(or_text(),stop_reason='max_tokens')
        route.route(req())
        stats=route.ledger.status(route.providers)['openrouter']['performance_14d'][self.bucket]
        self.assertEqual((stats['validated_responses'],stats['truncated']),(1,1))
        self.assertNotIn('private prompt',route.ledger.path.read_text())
        self.assertNotIn('sk-or-test',route.ledger.path.read_text())

    def test_invalid_tool_is_technical_error(self):
        route=r.Router({'OPENROUTER_API_KEY':'sk-or-test'},self.base,lambda *a,**kw:or_text())
        with self.assertRaises(r.Failure): route.route(req(tools=[TOOL],tool_choice={'type':'tool','name':'ping'}))
        stats=route.ledger.status(route.providers)['openrouter']['performance_14d']['implementation:tools']
        self.assertEqual(stats['technical_errors'],1)

    def test_tool_response_and_continuation_buckets(self):
        call={'type':'tool_use','id':'id','name':'ping','input':{}}
        route=r.Router({'OPENROUTER_API_KEY':'sk-or-test'},self.base,lambda *a,**kw:dict(or_text(),stop_reason='tool_use',content=[call]))
        p=req(tools=[TOOL]); route.route(p)
        route.transport=lambda *a,**kw:or_text()
        p['messages'] += [{'role':'assistant','content':[call]},{'role':'user','content':[{'type':'tool_result','tool_use_id':'id','content':'ok'}]}]
        route.route(p)
        stats=route.ledger.status(route.providers)['openrouter']['performance_14d']
        self.assertEqual(stats['implementation:tools']['tool_responses'],1)
        self.assertEqual(stats['implementation:continuation']['validated_responses'],1)

    def test_concurrent_recording(self):
        threads=[threading.Thread(target=self.record,args=('openrouter','ok')) for _ in range(12)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(self.ledger.status(self.providers)['openrouter']['performance_14d'][self.bucket]['samples'],12)

    def test_legacy_and_invalid_optional_telemetry(self):
        self.ledger.path.write_text(json.dumps({'openrouter':{'calls':[self.now],'cooldown':0,'failures':0,'performance':{'openrouter/free':{self.bucket:[['broken','ok',2],[self.now,'error',-1]]}}}}))
        self.assertEqual(self.ledger.status(self.providers)['openrouter']['performance_14d'],{})
        self.record('openrouter','ok')
        self.assertEqual(self.ledger.status(self.providers)['openrouter']['performance_14d'][self.bucket]['samples'],1)
        self.assertEqual(self.ledger.status(self.providers)['openrouter']['requests_24h'],1)
