import copy
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from test_router import r, CONFIG, req, or_text, gem_text, grok_text, provider
from claude_free.core import context_optimizer as c


CONTENT = '1: export const value = 42;\n' * 180


def history():
    p = req('Inspect the project')
    for i in range(4):
        p['messages'] += [
            {'role':'assistant','content':[{'type':'tool_use','name':'Read','id':'read'+str(i),'input':{'file_path':'/project/main.ts'}}]},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':'read'+str(i),'content':CONTENT}]}]
    p['messages'] += [{'role':'assistant','content':'done'}, {'role':'user','content':'Next task'},
                      {'role':'assistant','content':'done'}, {'role':'user','content':'Latest task'},
                      {'role':'assistant','content':'done'}, {'role':'user','content':'Current task'}]
    return p


class ContextTests(unittest.TestCase):
    def test_exact_duplicates_anchor_and_recent(self):
        p=history(); original=copy.deepcopy(p)
        out,n,saved=c.deduplicate_reads(p)
        self.assertEqual(n,3); self.assertGreater(saved,10000)
        self.assertEqual(p,original)
        self.assertEqual(out['messages'][2],p['messages'][2])
        self.assertEqual(out['messages'][-6:],p['messages'][-6:])
        self.assertEqual(len(out['messages']),len(p['messages']))
        self.assertEqual(saved,len(c.encoded(p))-len(c.encoded(out)))
        for idx in (4,6,8):
            result=out['messages'][idx]['content'][0]
            self.assertIn('read0',result['content'])
            self.assertEqual(result['tool_use_id'],p['messages'][idx]['content'][0]['tool_use_id'])
        self.assertEqual(c.deduplicate_reads(out)[1],0)

    def test_changed_content_and_arguments_retained(self):
        p=history()
        p['messages'][3]['content'][0]['input']['offset']=1
        p['messages'][6]['content'][0]['content']+='changed'
        out,n,_=c.deduplicate_reads(p)
        self.assertEqual(n,1)
        self.assertEqual(out['messages'][4],p['messages'][4])
        self.assertEqual(out['messages'][6],p['messages'][6])

    def test_no_errors_or_mixed_media_or_other_tools(self):
        p=history()
        p['messages'][4]['content'][0]['is_error']=True
        p['messages'][6]['content'][0]['content']=[{'type':'text','text':CONTENT},{'type':'image','source':{}}]
        p['messages'][7]['content'][0]['name']='Bash'
        out,n,_=c.deduplicate_reads(p)
        self.assertIs(out,p); self.assertEqual(n,0)

    def test_recent_tool_loop_not_touched(self):
        p=history(); p['messages']=p['messages'][:9]
        self.assertEqual(c.deduplicate_reads(p)[1],0)
        p=history(); p['messages']=p['messages'][:9]+[{'role':'assistant','content':'ok'},{'role':'user','content':'new'}]
        out,_,_=c.deduplicate_reads(p)
        self.assertEqual(out['messages'][-6:],p['messages'][-6:])

    def test_ambiguous_ids_never_referenced(self):
        p=history(); p['messages'][3]['content'][0]['id']='read0'; p['messages'][4]['content'][0]['tool_use_id']='read0'
        out,n,_=c.deduplicate_reads(p)
        self.assertEqual(n,1)
        self.assertIn('read2',out['messages'][8]['content'][0]['content'])
        self.assertEqual(out['messages'][2],p['messages'][2])

    def test_short_results_unchanged(self):
        p=history()
        for m in p['messages']:
            if isinstance(m['content'],list) and m['content'][0]['type']=='tool_result': m['content'][0]['content']='short'
        self.assertIs(c.deduplicate_reads(p)[0],p)

    def test_same_text_blocks_match(self):
        p=history(); p['messages'][4]['content'][0]['content']=[{'type':'text','text':CONTENT}]
        self.assertEqual(c.deduplicate_reads(p)[1],3)

    def test_client_count_ignores_wire_and_output_metadata(self):
        p=req('üñ世界',system='rules')
        self.assertEqual(c.client_tokens(p),c.client_tokens(dict(p,max_tokens=9000,stream=True,metadata={'large':'x'*9000})))
        self.assertGreater(c.client_tokens(dict(p,tools=[{'name':'Read','input_schema':{'description':'x'*600}}])),c.client_tokens(p))

    def test_count_endpoint_stable_and_no_api(self):
        with tempfile.TemporaryDirectory() as d:
            router=r.Router(CONFIG,d,lambda *a,**kw:self.fail('unexpected API call'))
            p=history()
            with r.gateway(router) as (url,token):
                for data in (json.dumps(p),json.dumps(p,indent=2,ensure_ascii=False)):
                    request=urllib.request.Request(url+'/v1/messages/count_tokens',data=data.encode(),headers={'Authorization':'Bearer '+token})
                    with urllib.request.urlopen(request,timeout=4) as resp: self.assertEqual(json.load(resp)['input_tokens'],c.client_tokens(p))
            self.assertEqual(sum(v['requests_24h'] for v in router.ledger.status(router.providers).values()),0)

    def test_per_provider_estimates_and_quota(self):
        with tempfile.TemporaryDirectory() as d:
            l=r.Ledger(d,clock=lambda:100000)
            providers=r.active(dict(CONFIG,routing={'openrouter':{'tpm':500},'gemini':{'tpm':500}}))
            name,ticket,_=l.reserve(providers,{'grok'},preferred='openrouter',estimate={'openrouter':501,'gemini':300})
            self.assertEqual(name,'gemini')
            self.assertEqual(l.status(providers)['gemini']['estimated_reserved_tokens_60s'],300)
            l.outcome('gemini',usage={'input_tokens':100,'output_tokens':20},ticket=ticket)
            self.assertEqual(l.status(providers)['gemini']['estimated_reserved_tokens_60s'],120)

    def test_route_uses_adapted_payload_for_reservation(self):
        with tempfile.TemporaryDirectory() as d:
            observed=[]
            def send(url,key,p,**kw):
                name=provider(url)
                observed.append((name,c.provider_tokens(p),route.ledger.status(route.providers)[name]['estimated_reserved_tokens_60s']))
                return {'openrouter':or_text,'gemini':gem_text,'grok':grok_text}[name]()
            route=r.Router(CONFIG,d,send)
            for name in route.providers: route.route(req('x',metadata={'unused':'z'*100000}),forced=name)
            self.assertTrue(all(estimated==reserved and estimated<1000 for _,estimated,reserved in observed))

    def test_opt_in_on_all_providers_and_no_mutation(self):
        p=history(); original=copy.deepcopy(p)
        for enabled in (False,True):
            with tempfile.TemporaryDirectory() as d:
                observed=[]
                def send(url,key,p,**kw):
                    name=provider(url); observed.append(c.encoded(p))
                    return {'openrouter':or_text,'gemini':gem_text,'grok':grok_text}[name]()
                router=r.Router(dict(CONFIG,compact_historical_reads=enabled),d,send)
                for name in router.providers: router.route(p,forced=name)
                for payload in observed:
                    self.assertEqual(payload.count(b'historical Read result'),3 if enabled else 0)
                    self.assertEqual(payload.count(b'export const value'),180 if enabled else 720)
                self.assertEqual(p,original)

    def test_default_and_exact_opt_in(self):
        with tempfile.TemporaryDirectory() as d:
            for value in (None,False,'true',1):
                self.assertFalse(r.Router(dict(CONFIG,compact_historical_reads=value),d).compact_reads)
            self.assertTrue(r.Router(dict(CONFIG,compact_historical_reads=True),d).compact_reads)
