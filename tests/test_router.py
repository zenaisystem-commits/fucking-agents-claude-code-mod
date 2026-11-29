import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from claude_free.core import router as r
from claude_free.cli import launcher as app

CONFIG={'OPENROUTER_API_KEY':'sk-or-test','GEMINI_API_KEY':'gem-test','XAI_API_KEY':'xai-test','gemini_free_project_confirmed':True,'grok_credit_opt_in':True}
TOOL={'name':'ping','description':'return value','input_schema':{'type':'object','properties':{'value':{'type':'string'}}}}

def req(prompt='hello',**kwargs):
    return dict(model=r.MODEL,max_tokens=256,messages=[{'role':'user','content':prompt}],**kwargs)

def or_text(text='done'):
    return {'stop_reason':'end_turn','content':[{'type':'text','text':text}],'usage':{'input_tokens':7,'output_tokens':3}}

def gem_text(text='done'):
    return {'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':text}]}}],'usageMetadata':{'promptTokenCount':7,'candidatesTokenCount':3}}

def grok_text(text='done'):
    return {'status':'completed','output':[{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}],'usage':{'input_tokens':7,'output_tokens':3}}

def provider(url):
    return 'gemini' if 'googleapis.com' in url else 'grok' if 'api.x.ai' in url else 'openrouter'

class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.base=Path(self.tmp.name)
        self.calls=[]
    def transport(self,url,key,p,**kwargs):
        name=provider(url); self.calls.append((name,key,p,kwargs)); return {'openrouter':or_text,'gemini':gem_text,'grok':grok_text}[name]()
    def router(self,config=None,transport=None): return r.Router(CONFIG if config is None else config,self.base,transport or self.transport)
    def test_explicit_cost_opt_in(self):
        cfg=dict(CONFIG,gemini_free_project_confirmed=False,grok_credit_opt_in=False)
        self.assertEqual(list(r.active(cfg)),['openrouter'])
        self.assertEqual(set(r.active(CONFIG)),{'openrouter','gemini','grok'})
    def test_model_allowlist(self):
        for name,model in [('openrouter','paid'),('gemini','gemini-paid'),('grok','grok-other')]:
            with self.assertRaises(r.Failure): r.active(dict(CONFIG,routing={name:{'model':model}}))
    def test_rotation_and_persistence(self):
        router=self.router()
        for _ in range(12): router.route(req())
        seen={n for n,_,_,_ in self.calls}; self.assertEqual(seen,{'openrouter','gemini','grok'})
        status=self.router().ledger.status(router.providers)
        self.assertEqual(sum(v['requests_24h'] for v in status.values()),12)
        self.assertEqual(sum(v['reported_input_tokens_24h'] for v in status.values()),84)
    def test_quality_hint(self):
        self.assertEqual(r.task_preference(req('Bitte prüfe die Architektur')), 'grok')
        self.assertEqual(r.task_preference(req('Plane eine Migration')), 'gemini')
        self.router().route(req('Bitte prüfe die Architektur'))
        self.assertEqual(self.calls[0][0],'grok')
    def test_fallback_rate_limit(self):
        def transport(url,key,p,**kw):
            name=provider(url); self.calls.append(name)
            if name=='openrouter': raise r.Failure(429,'quota',120)
            return gem_text() if name=='gemini' else grok_text()
        router=self.router(transport=transport); router.route(req()); router.route(req())
        self.assertEqual(self.calls.count('openrouter'),1)
        self.assertGreaterEqual(router.ledger.status(router.providers)['openrouter']['cooldown_seconds'],119)
    def test_no_retry_after_refusal(self):
        def refuse(url,key,p,**kw): self.calls.append(provider(url)); raise r.Failure(422,'refused')
        with self.assertRaisesRegex(r.Failure,'refused'): self.router(transport=refuse).route(req())
        self.assertEqual(len(self.calls),1)
    def test_all_limits_fail_closed(self):
        cfg=dict(CONFIG,routing={n:{'rpm':1,'rpd':1} for n in r.DEFAULTS})
        router=self.router(cfg)
        for _ in range(3): router.route(req())
        with self.assertRaises(r.Failure) as ctx: router.route(req())
        self.assertEqual(ctx.exception.status,429); self.assertEqual(len(self.calls),3)
    def test_token_reservation(self):
        cfg={'OPENROUTER_API_KEY':'sk-or-test','routing':{'openrouter':{'tpm':100}}}
        with self.assertRaises(r.Failure) as ctx: self.router(cfg).route(req())
        self.assertEqual(ctx.exception.status,429); self.assertFalse(self.calls)
    def test_concurrent_reservations(self):
        router=self.router({'OPENROUTER_API_KEY':'sk-or-test','routing':{'openrouter':{'rpm':3,'rpd':3}}})
        out=[]; lock=threading.Lock()
        def attempt():
            try: router.route(req()); result=True
            except r.Failure: result=False
            with lock: out.append(result)
        threads=[threading.Thread(target=attempt) for _ in range(12)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(out.count(True),3)
    def test_paid_and_server_tools_blocked(self):
        router=self.router()
        for p in (dict(req(),model='paid'),req(tools=[{'type':'web_search_20250305','name':'web_search'}])):
            with self.assertRaises(r.Failure): router.route(p)
        self.assertFalse(self.calls)
    def test_openrouter_strips_routing_extensions(self):
        router=self.router(); router.route(req(provider={'allow_fallbacks':True},models=['paid'],plugins=[{'id':'web'}],tools=[TOOL]),forced='openrouter')
        sent=self.calls[0][2]; self.assertEqual(sent['model'],r.MODEL)
        for field in ('provider','models','plugins'): self.assertNotIn(field,sent)
    def test_gemini_tool_loop_and_signature(self):
        def transport(url,key,p,**kw):
            self.calls.append((provider(url),p,kw))
            if len(self.calls)==1:
                return {'candidates':[{'finishReason':'STOP','content':{'parts':[{'functionCall':{'id':'native-id','name':'ping','args':{'value':'ok'}},'thoughtSignature':'real-signature'}]}}]}
            self.assertEqual(p['contents'][1]['parts'][0]['thoughtSignature'],'real-signature')
            self.assertEqual(p['contents'][2]['parts'][0]['functionResponse']['id'],'native-id')
            self.assertEqual(p['contents'][2]['parts'][0]['functionResponse']['response']['result'],'test-value')
            return gem_text('test-value')
        router=self.router(transport=transport); first=req(tools=[TOOL]); answer=router.route(first,forced='gemini'); call=answer['content'][0]
        follow=dict(first,messages=first['messages']+[{'role':'assistant','content':answer['content']},{'role':'user','content':[{'type':'tool_result','tool_use_id':call['id'],'content':'test-value'}]}])
        self.assertEqual(router.route(follow)['content'][0]['text'],'test-value'); self.assertEqual([x[0] for x in self.calls],['gemini','gemini'])
    def test_grok_tool_loop_encrypted_reasoning(self):
        def transport(url,key,p,**kw):
            self.calls.append(p)
            if len(self.calls)==1:
                return {'status':'completed','output':[{'type':'reasoning','summary':[],'encrypted_content':'cipher'},{'type':'function_call','call_id':'call-1','name':'ping','arguments':'{"value":"ok"}'}]}
            self.assertIn({'type':'reasoning','summary':[],'encrypted_content':'cipher'},p['input'])
            self.assertIn({'type':'function_call_output','call_id':'call-1','output':'yes'},p['input'])
            self.assertFalse(p['store']); return grok_text('yes')
        router=self.router(transport=transport); first=req(tools=[TOOL]); answer=router.route(first,forced='grok')
        follow=dict(first,messages=first['messages']+[{'role':'assistant','content':answer['content']},{'role':'user','content':[{'type':'tool_result','tool_use_id':'call-1','content':'yes'}]}])
        self.assertEqual(router.route(follow)['content'][0]['text'],'yes')
    def test_cross_provider_tool_handoff(self):
        def transport(url,key,p,**kw):
            name=provider(url); self.calls.append((name,p))
            if name=='gemini': raise r.Failure(429,'quota')
            if name=='grok':
                self.assertIn({'type':'function_call_output','call_id':'toolu_old','output':'value'},p['input']); return grok_text()
            self.assertEqual(p['messages'][-1]['content'][0]['content'],'value'); return or_text()
        router=self.router(transport=transport); router.affinity.put('toolu_old','gemini')
        p=req(tools=[TOOL]); p['messages'] += [{'role':'assistant','content':[{'type':'tool_use','id':'toolu_old','name':'ping','input':{'value':'ok'}}]},{'role':'user','content':[{'type':'tool_result','tool_use_id':'toolu_old','content':'value'}]}]
        self.assertEqual(router.route(p)['content'][0]['text'],'done'); self.assertEqual(self.calls[0][0],'gemini'); self.assertNotEqual(self.calls[-1][0],'gemini')
    def test_unknown_tool_rejected(self):
        def bad(url,key,p,**kw): return {'stop_reason':'tool_use','content':[{'type':'tool_use','id':'bad','name':'unknown','input':{}}]}
        with self.assertRaises(r.Failure): self.router(transport=bad).route(req(tools=[TOOL]),forced='openrouter')
    def test_http_gateway_stream_count_and_auth(self):
        router=self.router({'OPENROUTER_API_KEY':'sk-or-test'})
        with r.gateway(router) as (url,token):
            def post(path,p,auth=token):
                return urllib.request.urlopen(urllib.request.Request(url+path,data=json.dumps(p).encode(),headers={'Authorization':'Bearer '+auth,'Content-Type':'application/json'}),timeout=4)
            with self.assertRaises(urllib.error.HTTPError) as ctx: post('/v1/messages',req(),auth='wrong')
            self.assertEqual(ctx.exception.code,401)
            with post('/v1/messages/count_tokens',req()) as resp: self.assertGreater(json.load(resp)['input_tokens'],0)
            self.assertFalse(self.calls)
            with post('/v1/messages',req(stream=True)) as resp:
                data=resp.read().decode(); self.assertIn('text/event-stream',resp.headers['Content-Type']); self.assertIn('event: message_stop',data); self.assertIn('done',data)
            self.assertEqual(len(self.calls),1)
    def test_sse_tool_events(self):
        msg=r.message([{'type':'tool_use','id':'id','name':'ping','input':{'value':'ok'}}],'tool_use')
        frames=list(r.events(msg)); self.assertEqual(frames[0]['type'],'message_start'); self.assertEqual(frames[-1]['type'],'message_stop'); self.assertEqual(json.loads(frames[2]['delta']['partial_json']),{'value':'ok'})
    def test_real_keys_not_in_agent_environment(self):
        env=app.env_for('local',{'XAI_API_KEY':'secret','GEMINI_API_KEY':'secret','OPENROUTER_API_KEY':'secret','GOOGLE_API_KEY':'secret','ANTHROPIC_AUTH_TOKEN':'secret'},gateway_url='http://127.0.0.1:1234')
        self.assertNotIn('secret',env.values()); self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'],'local'); self.assertIn('127.0.0.1',env['NO_PROXY'])
    def test_wire_no_redirect_sanitized(self):
        err=urllib.error.HTTPError('https://api.x.ai/v1/responses',429,'secret-key',{'Retry-After':'120'},None)
        with patch('urllib.request.OpenerDirector.open',side_effect=err):
            with self.assertRaises(r.Failure) as ctx:r.wire('https://api.x.ai/v1/responses','secret-key',{})
        self.assertEqual(ctx.exception.retry_after,120); self.assertNotIn('secret-key',str(ctx.exception))

if __name__=='__main__': unittest.main()
