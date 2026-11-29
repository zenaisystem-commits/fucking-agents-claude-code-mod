import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from test_router import r, req, or_text, TOOL

class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.config={'OPENROUTER_API_KEY':'sk-or-test'}
    def test_http_date_retry(self):
        self.assertEqual(r.retry_seconds('Thu, 01 Jan 1970 00:02:00 GMT',now=60),60)
        self.assertEqual(r.retry_seconds('invalid'),0)
        self.assertEqual(r.retry_seconds('999999999'),86400)
    def test_quota_wait_and_expiry(self):
        now=[100000.0]; l=r.Ledger(self.base,clock=lambda:now[0])
        p=r.active(dict(self.config,routing={'openrouter':{'rpm':1,'rpd':2}}))
        self.assertEqual(l.reserve(p,set())[0],'openrouter')
        self.assertEqual(l.reserve(p,set()),(None,None,60))
        now[0]+=60
        self.assertEqual(l.reserve(p,set())[0],'openrouter')
        self.assertEqual(l.reserve(p,set()),(None,None,86340))
    def test_token_reconciliation_is_ticket_specific(self):
        l=r.Ledger(self.base,clock=lambda:100000)
        p=r.active(dict(self.config,routing={'openrouter':{'tpm':1000}}))
        _,a,_=l.reserve(p,set(),estimate=400); _,b,_=l.reserve(p,set(),estimate=400)
        l.outcome('openrouter',usage={'input_tokens':30,'output_tokens':20},ticket=b)
        self.assertEqual(l.status(p)['openrouter']['estimated_reserved_tokens_60s'],450)
        l.outcome('openrouter',usage={'input_tokens':0,'output_tokens':0},ticket=a)
        self.assertEqual(l.status(p)['openrouter']['estimated_reserved_tokens_60s'],450)
    def test_old_ledger_compatible(self):
        l=r.Ledger(self.base,clock=lambda:100000)
        l.path.write_text(json.dumps({'openrouter':{'calls':[99999],'cooldown':0,'failures':0,'reservations':[[99999,20]]}}))
        p=r.active(self.config); _,ticket,_=l.reserve(p,set(),estimate=100)
        l.outcome('openrouter',usage={'input_tokens':10,'output_tokens':10},ticket=ticket)
        self.assertEqual(l.status(p)['openrouter']['estimated_reserved_tokens_60s'],40)
    def test_rate_limit_http_header(self):
        router=r.Router(dict(self.config,routing={'openrouter':{'rpm':1}}),self.base,lambda *a,**kw:or_text())
        router.route(req())
        with r.gateway(router) as (url,token):
            request=urllib.request.Request(url+'/v1/messages',data=json.dumps(req()).encode(),headers={'Authorization':'Bearer '+token})
            with self.assertRaises(urllib.error.HTTPError) as e: urllib.request.urlopen(request,timeout=4)
            self.assertEqual(e.exception.code,429); self.assertGreater(int(e.exception.headers['Retry-After']),0)
    def test_all_upstream_rate_limited(self):
        def fail(*a,**kw): raise r.Failure(429,'quota',120)
        router=r.Router(self.config,self.base,fail)
        with self.assertRaises(r.Failure) as e: router.route(req())
        self.assertEqual(e.exception.status,429); self.assertGreaterEqual(e.exception.retry_after,119)
        self.assertEqual(router.ledger.status(router.providers)['openrouter']['requests_24h'],1)
    def test_forced_missing_or_wrong_tool(self):
        for response in (or_text(),{'stop_reason':'tool_use','content':[{'type':'tool_use','id':'id','name':'other','input':{}}]}):
            with tempfile.TemporaryDirectory() as d:
                router=r.Router(self.config,d,lambda *a,**kw:response)
                with self.assertRaises(r.Failure): router.route(req(tools=[TOOL,dict(TOOL,name='other')],tool_choice={'type':'tool','name':'ping'}))
    def test_none_forbids_tool(self):
        response={'stop_reason':'tool_use','content':[{'type':'tool_use','id':'id','name':'ping','input':{}}]}
        router=r.Router(self.config,self.base,lambda *a,**kw:response)
        with self.assertRaises(r.Failure): router.route(req(tools=[TOOL],tool_choice={'type':'none'}))
    def test_invalid_choice_and_duplicates_before_dispatch(self):
        def fail(*a,**kw): self.fail('no upstream request allowed')
        router=r.Router(self.config,self.base,fail)
        for p in (req(tools=[TOOL,TOOL]), req(tools=[TOOL],tool_choice={'type':'tool','name':'unknown'}),req(tool_choice={'type':'any'})):
            with self.assertRaises(r.Unsupported):router.route(p)
    def test_expired_reservation_actual_usage(self):
        now=[100000.0]; l=r.Ledger(self.base,clock=lambda:now[0]); p=r.active(self.config)
        _,ticket,_=l.reserve(p,set(),estimate=400); now[0]+=100
        l.outcome('openrouter',usage={'input_tokens':50,'output_tokens':50},ticket=ticket)
        self.assertEqual(l.status(p)['openrouter']['estimated_reserved_tokens_60s'],100)
