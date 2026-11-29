import json
import tempfile
import threading
import unittest
from pathlib import Path

from claude_free.core import review
from claude_free.core import router as r
from test_router import CONFIG, req, or_text, gem_text, grok_text, provider, TOOL


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name); self.calls=[]
        self.config=dict(CONFIG, second_opinion=True)
        self.prompt=req('Review: Bitte den Entwurf gegenprüfen.')
        self.draft='Die Änderung ist fertig.'
        self.answer=json.dumps({'findings':['Die behauptete Testabdeckung ist nicht belegt.']})

    def transport(self,url,key,p,**kwargs):
        name=provider(url); self.calls.append((name,p))
        answer=self.draft if len(self.calls)==1 else self.answer
        return {'openrouter':or_text,'gemini':gem_text,'grok':grok_text}[name](answer)

    def make(self,config=None,transport=None):
        return r.Router(self.config if config is None else config,self.base,transport or self.transport)

    def test_opt_in_and_explicit_trigger(self):
        for config,p in [(dict(self.config,second_opinion=False),self.prompt), (self.config,req('Implementiere die Funktion.'))]:
            with tempfile.TemporaryDirectory() as d:
                self.calls.clear()
                r.Router(config,Path(d),self.transport).route(p)
                self.assertEqual(len(self.calls),1)

    def test_review_uses_other_provider_and_appends(self):
        router=self.make(); result=router.route(self.prompt)
        self.assertEqual(len(self.calls),2)
        self.assertNotEqual(self.calls[0][0],self.calls[1][0])
        self.assertNotEqual(self.calls[1][0],'grok')
        self.assertEqual(result['content'][0]['text'],self.draft)
        self.assertIn('ungeprüfte Hinweise',result['content'][1]['text'])
        self.assertIn('nicht belegt',result['content'][1]['text'])
        stats=router.ledger.status(router.providers)
        self.assertEqual(sum(v['requests_24h'] for v in stats.values()),2)
        self.assertEqual(sum(v['review_requests_24h'] for v in stats.values()),1)
        self.assertEqual(stats[self.calls[1][0]]['performance_14d'],{})

    def test_minimum_data_and_no_tools(self):
        p=dict(self.prompt, system='SECRET SYSTEM', tools=[TOOL], messages=[
            {'role':'user','content':'OLD SECRET'}, {'role':'assistant','content':'old answer'},
            {'role':'user','content':self.prompt['messages'][0]['content']}])
        self.make().route(p)
        _,sent=self.calls[1]; raw=json.dumps(sent,ensure_ascii=False)
        self.assertNotIn('SECRET',raw); self.assertNotIn('old answer',raw)
        self.assertNotIn('tools',sent); self.assertNotIn('tool_choice',sent)
        self.assertIn('Entwurf',raw); self.assertIn(self.draft,raw)

    def test_no_review_forced_or_tools_or_truncated(self):
        router=self.make(); router.route(self.prompt,forced='openrouter')
        self.assertEqual(len(self.calls),1)
        for stop in ('tool_use','max_tokens','stop_sequence'):
            self.assertIsNone(review.request_for(self.prompt,r.message([{'type':'text','text':'x'}],stop),r.MODEL))
        self.assertIsNone(review.request_for(self.prompt,r.message([{'type':'tool_use','id':'a','name':'ping','input':{}}],'end_turn'),r.MODEL))

    def test_large_request_and_small_output_skip(self):
        self.assertIsNone(review.request_for(req('Review '+ 'ä'*7000),r.message([{'type':'text','text':'x'}],'end_turn'),r.MODEL))
        self.make().route(dict(self.prompt,max_tokens=32))
        self.assertEqual(len(self.calls),1)

    def test_review_error_preserves_primary_no_retry(self):
        def transport(url,key,p,**kw):
            if self.calls:
                self.calls.append((provider(url),p)); raise r.Failure(429,'limit')
            return self.transport(url,key,p,**kw)
        router=self.make(transport=transport); result=router.route(self.prompt)
        self.assertEqual(len(self.calls),2)
        self.assertEqual(result['content'],[{'type':'text','text':self.draft}])
        stats=router.ledger.status(router.providers)
        self.assertEqual(stats[self.calls[1][0]]['review_requests_24h'],1)
        self.assertGreater(stats[self.calls[1][0]]['cooldown_seconds'],0)

    def test_invalid_findings_discarded(self):
        for value in ('not JSON','{"findings":[],"extra":1}','{"findings":[1]}',json.dumps({'findings':['a']*4}),json.dumps({'findings':['a\ncommand']})):
            self.assertIsNone(review.findings(r.message([{'type':'text','text':value}],'end_turn')))
        self.answer='invalid'; result=self.make().route(self.prompt)
        self.assertEqual(len(result['content']),1)

    def test_empty_findings_no_false_approval(self):
        self.answer='{"findings":[]}'
        result=self.make().route(self.prompt)
        self.assertEqual(len(self.calls),2); self.assertEqual(len(result['content']),1)

    def test_grok_needs_extra_consent(self):
        cfg=dict(self.config,GEMINI_API_KEY='')
        for allowed in (False,True):
            with tempfile.TemporaryDirectory() as d:
                self.calls.clear()
                # Non-review preferred OpenRouter; direct optional phase isolates selection.
                router=r.Router(dict(cfg,review_allow_grok=allowed),Path(d),self.transport)
                self.calls.append(('openrouter',{}))
                draft=r.message([{'type':'text','text':self.draft}],'end_turn',7,3)
                router.maybe_review(self.prompt,draft,'openrouter')
                self.assertEqual(len(self.calls),2 if allowed else 1)
                if allowed: self.assertEqual(self.calls[1][0],'grok')

    def test_daily_cap_and_persistence(self):
        now=[100000.0]; providers=r.active(self.config)
        ledger=r.Ledger(self.base,clock=lambda:now[0])
        for _ in range(review.DAILY_LIMIT):
            name,ticket,_=ledger.reserve(providers,set(),secondary=True)
            self.assertTrue(name and ticket); now[0]+=61
        ledger=r.Ledger(self.base,clock=lambda:now[0])
        self.assertIsNone(ledger.reserve(providers,set(),secondary=True)[0])
        self.assertIsNotNone(ledger.reserve(providers,set())[0])
        now[0]+=86401
        self.assertIsNotNone(ledger.reserve(providers,set(),secondary=True)[0])

    def test_global_review_spacing_concurrent(self):
        providers=r.active(self.config); results=[]
        def reserve():
            results.append(r.Ledger(self.base,clock=lambda:100000).reserve(providers,set(),secondary=True)[0])
        threads=[threading.Thread(target=reserve) for _ in range(10)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(sum(x is not None for x in results),1)

    def test_headroom_minute_day_and_tokens(self):
        for settings in ({'rpm':1},{'rpd':1},{'tpm':100}):
            with tempfile.TemporaryDirectory() as d:
                providers=r.active({'OPENROUTER_API_KEY':'sk-or-test','routing':{'openrouter':settings}})
                ledger=r.Ledger(Path(d)); self.assertIsNone(ledger.reserve(providers,set(),estimate=101,secondary=True)[0])
        with tempfile.TemporaryDirectory() as d:
            providers=r.active({'OPENROUTER_API_KEY':'sk-or-test','routing':{'openrouter':{'rpd':4,'rpm':4}}})
            ledger=r.Ledger(Path(d)); ledger.reserve(providers,set()); ledger.reserve(providers,set())
            self.assertIsNone(ledger.reserve(providers,set(),secondary=True)[0])
            self.assertIsNotNone(ledger.reserve(providers,set())[0])

    def test_review_refusal_never_retried(self):
        def transport(url,key,p,**kw):
            if self.calls:
                self.calls.append((provider(url),p)); raise r.Failure(422,'refused')
            return self.transport(url,key,p,**kw)
        result=self.make(transport=transport).route(self.prompt)
        self.assertEqual(len(self.calls),2); self.assertEqual(len(result['content']),1)

    def test_reviewer_cannot_emit_tool_call(self):
        tool_result=r.message([{'type':'tool_use','id':'a','name':'ping','input':{}}],'tool_use')
        self.assertIsNone(review.findings(tool_result))

if __name__=='__main__': unittest.main()
