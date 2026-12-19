"""Offline Chromium UI integration test with isolated HTTP/SSE fixtures.
Install playwright and Chromium; run with --out NEW_DIRECTORY. No vendor apps/LLM.
"""
import argparse,json,mimetypes,shutil,threading,time
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs
from playwright.sync_api import sync_playwright,expect
ROOT=Path(__file__).resolve().parents[1]/'webui/static'
SPEC={'analysis':'static_linear','unit_system':'N-mm-MPa-tonne','material':{'name':'steel','E_mpa':210000.,'nu':.3,'rho_t_mm3':7.85e-9},'seed_mm':2.,'elem_type':'C3D10','study':False,'defaults':[],'load':{'kind':'concentrated_force','force_n':[0,-100,0]},'fixed_region':{'kind':'extreme','face':'xmin'},'loaded_region':{'kind':'vertex','point_mm':[40,20,10]}}
SEL={'fixed_selection':[{'index':0,'area_mm2':200,'point_on_mm':[0,13.333333,3.333333]}],'loaded_selection':[{'index':7,'point_on_mm':[40,20,10]}],'load':SPEC['load'],'reference_point':None,'coupling':None,'bbox_mm':[0,0,0,40,20,10],'volume_mm3':8000,'bc_fallback':False,'selection_tolerance_mm':4e-5}
STEPS=[{'n':1,'label':'长方体 40 × 20 × 10 mm','kind':'mcp','calls':[['create_sketch',{'plane':'Front'}],['draw_rectangle',{'x1':0,'y1':0,'x2':40,'y2':20,'unit':'mm'}],['extrude_sketch',{'depth':10,'unit':'mm'}]]}]
PLAN={'intent':'build','card_text':'建立单实体长方体，原点位于全局坐标角点。\n验收体积 8000 mm³，容差 0.5%。','requirement':'新建单实体长方体 40×20×10 mm，施加顶点集中力。','steps':STEPS}
MEASURE={'abaqus_ready':True,'bodies':1,'volume_mm3':8000,'bbox_mm':[0,0,0,40,20,10]}
RESULT={'rc':0,'spec':SPEC,'elem_type':'C3D10','family_label':'二阶四面体','study':False,'measured':{'max_mises_mpa':237.8,'max_u_mm':.00551,'elements':6917,'nodes':10678,'load':SPEC['load'],'reaction_vector_n':[0,100,0]}}
WIRE='<svg viewBox="0 0 220 130" xmlns="http://www.w3.org/2000/svg"><path stroke="currentColor" fill="none" d="M25 46 138 18 195 50 82 79Z M25 46v41l57 32V79 M82 119l113-28V50 M138 18v41L25 87 M138 59l57 32"/></svg>'
class State:
    def __init__(self):self.sessions={};self.runs={};self.posts=[];self.confirmations=[];self.reconnects=[];self.probes=0;self.busy=False
    def session(self,sid):
        s=self.sessions[sid];t=s['turns'];return {'id':sid,'title':s['title'],'dir':'<mock>/sessions/'+sid,'turn':len(t),'turns':t,'tree':{'script_steps':STEPS} if t else {},'current_file':{'step':'part.step'} if t else {},'last_measured':MEASURE if t else {},'svg':WIRE if t else ''}
class Server(ThreadingHTTPServer):daemon_threads=True
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def js(self,d,c=200):
        b=json.dumps(d,ensure_ascii=False).encode();self.send_response(c);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
    def do_GET(self):
        st=self.server.state;u=urlsplit(self.path);p=u.path
        if p in ('/','/legacy') or p.startswith('/static/'):
            f=self.server.root/('model.html' if p=='/' else 'index.html' if p=='/legacy' else p.split('/')[-1]);b=f.read_bytes();self.send_response(200);self.send_header('Content-Type',(mimetypes.guess_type(f)[0] or 'text/plain')+'; charset=utf-8');self.end_headers();self.wfile.write(b);return
        if p=='/api/sw/events':return self.stream(parse_qs(u.query)['turn_id'][0])
        if p=='/api/status':return self.js({'sw_bridge':'unknown','bridge':'alive','sw_busy':st.busy,'busy':False})
        if p=='/api/sw/status':st.probes+=1;return self.js({'sw_bridge':'alive','sw_busy':st.busy})
        if p=='/api/sw/sessions':return self.js({'sessions':[{'id':i,'title':s['title'],'turn':len(s['turns']),'steps':1 if s['turns'] else 0,'script':True} for i,s in reversed(list(st.sessions.items()))]})
        if p.startswith('/api/sw/session/'):return self.js(st.session(p.split('/')[-1]))
        if p=='/api/sw/gallery':return self.js({'cases':[{'id':i,'title':s['title'],'turn':len(s['turns']),'svg':WIRE,'volume_mm3':8000} for i,s in st.sessions.items() if s['turns']]})
        if p=='/api/sw/model':return self.js({'model':'mock-model','base_url':'http://mock.invalid/v1','has_key':True})
        return self.js({})
    def do_POST(self):
        st=self.server.state;p=urlsplit(self.path).path;b=json.loads(self.rfile.read(int(self.headers.get('Content-Length',0))) or '{}')
        if p=='/api/sw/session':
            i='demo-'+str(len(st.sessions)+1);st.sessions[i]={'title':'工程验证 '+str(len(st.sessions)+1),'turns':[]};return self.js({'id':i})
        if p=='/api/sw/turn':
            st.posts.append(b);i='mock-turn-'+str(len(st.posts));st.runs[i]={'body':b,'decisions':{},'cancelled':False};st.busy=True;time.sleep(.12);return self.js({'turn_id':i})
        if p=='/api/sw/confirm':
            i,k=b['token'].rsplit(':',1);r=st.runs[i]
            if k in r['decisions']:return self.js({'reason':'duplicate'},409)
            st.confirmations.append(b);r['decisions'][k]=b['decision'];return self.js({'ok':True})
        if p=='/api/sw/stop':st.runs[b.get('turn_id') or next(reversed(st.runs))]['cancelled']=True;return self.js({'cancelled':True})
        return self.js({'ok':True})
    def stream(self,i):
        st=self.server.state;r=st.runs[i];last=int(self.headers.get('Last-Event-ID','0'));st.reconnects.append(last);self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Cache-Control','no-cache');self.end_headers()
        def e(n,t,**d):
            self.wfile.write(('id: %s\nretry: 100\ndata: %s\n\n'%(n,json.dumps({'seq':n,'type':t,'run_id':i,**d},ensure_ascii=False))).encode());self.wfile.flush()
        def wait(k):
            for _ in range(600):
                if r['cancelled']:return 'cancel'
                if k in r['decisions']:return r['decisions'][k]
                time.sleep(.02)
            return 'timeout'
        def end(n,status='done'):st.busy=False;e(n,'sw.finished',status=status)
        try:
            if not last:
                e(1,'sw.plan.start',turn=1,thinking=False);e(2,'sw.plan',**PLAN);e(3,'sw.confirm',**PLAN,token=i+':cad',options=['approve','revise','abort'])
                v=wait('cad')
                if v!='approve':
                    if v=='cancel':e(4,'sw.fail',where='cancel',reason='已取消');end(5,'cancelled')
                    else:e(4,'sw.done',status='aborted');end(5,'aborted')
                    return
                e(4,'sw.confirmed');e(5,'sw.build.start',turn=1,n_steps=1);e(6,'sw.measure',**MEASURE);e(7,'sw.done',status='built',turn=1,measured=MEASURE);return
            if last==7:
                e(7,'sw.done',status='built',turn=1,measured=MEASURE) # deliberately repeated on reconnect
                if 'FAIL' in r['body']['sentence']:e(8,'sw.solve.fail',rc=8,reason='only linear static analysis is supported');end(9);return
                e(8,'sw.solve.progress',text='正在提取并校验仿真工况');e(9,'sw.solve.confirm',spec=SPEC,token=i+':spec',options=['approve','abort'])
                if wait('spec')!='approve':end(10,'aborted');return
                e(10,'sw.solve.start',family_label='二阶四面体');e(11,'sw.solve.confirm',selection=SEL,token=i+':selection',options=['approve','abort'])
                if wait('selection')!='approve':end(12,'aborted');return
                e(12,'sw.solve.progress',text='求解作业运行中');time.sleep(.4)
                st.sessions[r['body']['session']]['turns'].append({'n':1,'status':'built','user':r['body']['sentence'],'steps':STEPS,'card_text':PLAN['card_text'],'requirement':PLAN['requirement'],'measured':MEASURE,'solve':RESULT})
                e(13,'sw.solve.done',**RESULT);end(14)
        except (BrokenPipeError,ConnectionResetError):pass

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--out',type=Path,required=True);ap.add_argument('--chromium',default=shutil.which('chromium'));ap.add_argument('--before-root',type=Path);a=ap.parse_args();a.out.mkdir(parents=True,exist_ok=False)
    server=Server(('127.0.0.1',0),Handler);server.state=State();server.root=ROOT;threading.Thread(target=server.serve_forever,daemon=True).start();url='http://127.0.0.1:%d'%server.server_port;st=server.state;checks=[];errors=[]
    def ok(n):checks.append(n);print('PASS',n,flush=True)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=a.chromium or None,headless=True,args=['--no-sandbox']);page=browser.new_page(viewport={'width':1440,'height':900});page.on('pageerror',lambda e:errors.append(str(e)));page.set_default_timeout(5000)
        def shot(n):page.screenshot(path=str(a.out/n))
        def btn(n):return page.get_by_role('button',name=n,exact=True).and_(page.locator('button:enabled'))
        if a.before_root:server.root=a.before_root;page.goto(url);page.wait_for_timeout(250);shot('00-before.png');server.root=ROOT;st.probes=0
        page.goto(url);expect(page.locator('#welcome')).to_be_visible();expect(page.locator('#btn-send')).to_be_enabled();assert st.probes==0;shot('01-home.png');ok('welcome; no automatic SolidWorks probe')
        page.locator('#theme-toggle').click();expect(page.locator('html')).to_have_attribute('data-theme','dark');shot('02-dark.png');page.reload();expect(page.locator('html')).to_have_attribute('data-theme','dark');page.locator('#theme-toggle').click();ok('theme persistence')
        page.locator('#toggle-right').click();expect(page.locator('#right')).to_be_visible();page.locator('#close-right').click();expect(page.locator('#right')).not_to_be_visible();page.locator('#toggle-left').click();expect(page.locator('#left')).not_to_be_visible();page.locator('#toggle-left').click();ok('panel controls')
        page.locator('[data-solve=true]').click();expect(page.locator('#quick-solve')).to_have_attribute('aria-pressed','true');expect(page.locator('#mode-detail')).to_contain_text('C3D10');page.locator('#btn-model').click();expect(page.locator('#model-menu')).to_be_visible();expect(page.locator('#btn-study')).to_have_attribute('aria-pressed','false');shot('03-settings.png');page.keyboard.press('Escape');expect(page.locator('#model-menu')).not_to_be_visible();assert not st.posts;ok('example fills input; settings; no automatic submission')
        page.locator('#sentence').fill('F01 fixture: 40×20×10 mm, vertex force -Y 100 N, C3D10, static_linear, study=false');page.locator('#btn-send').evaluate('(b)=>{b.click();b.click()}');expect(btn('✓ 授权建模')).to_be_visible();assert len(st.posts)==1 and st.posts[0]['solve'] and st.posts[0]['elem_type']=='C3D10' and not st.posts[0]['study'];expect(page.locator('#btn-send')).to_be_disabled();expect(page.locator('#btn-new-sess')).to_be_disabled();shot('04-cad-approval.png');ok('send dedup; explicit CAD approval; locked session')
        btn('✓ 授权建模').click();expect(btn('授权求解')).to_be_visible(timeout=10000);assert 7 in st.reconnects;assert page.get_by_text('建成（第 1 轮）',exact=False).count()==1;expect(page.locator('#btn-send')).to_be_disabled();page.locator('.approval-raw summary').click();expect(page.locator('.approval-raw pre')).to_contain_text('static_linear');page.locator('.approval-raw summary').click();shot('05-spec-approval.png');ok('native SSE reconnect; CAD completion not terminal; dedup; exact spec')
        btn('授权求解').evaluate('(b)=>{b.click();b.click()}');expect(btn('确认选区并提交')).to_be_visible();assert len(st.confirmations)==2;shot('06-selection-approval.png');btn('确认选区并提交').click();expect(page.locator('.result-card')).to_be_visible();expect(page.locator('#btn-send')).to_be_enabled();assert len(st.confirmations)==3;expect(page.locator('.result-card')).to_contain_text('6,917');page.locator('#toggle-right').click();expect(page.locator('#part-svg svg')).to_be_visible();shot('07-results.png');ok('all three approvals exactly once; results; inspector')
        page.reload();expect(page.locator('.result-card')).to_be_visible();ok('history restored');page.locator('#btn-new-sess').click();expect(page.locator('#welcome')).to_be_visible();page.locator('#session-list li').last.click();expect(page.locator('.result-card')).to_be_visible();ok('new and switch sessions')
        page.locator('#sentence').fill('reject this plan');page.locator('#btn-send').click();expect(btn('⛔ 不建')).to_be_visible();btn('⛔ 不建').click();expect(page.locator('#btn-send')).to_be_enabled();assert st.confirmations[-1]['decision']=='abort';ok('reject and unlock')
        page.locator('#sentence').fill('cancel this task');page.locator('#btn-send').click();expect(btn('✓ 授权建模')).to_be_visible();page.locator('#btn-cancel').click();expect(page.locator('#btn-send')).to_be_enabled();ok('cancel and unlock')
        page.locator('#sentence').fill('FAIL');page.locator('#btn-send').click();expect(btn('✓ 授权建模')).to_be_visible();btn('✓ 授权建模').click();expect(page.get_by_text('结束：仿真未通过（几何可能已保存）')).to_be_visible(timeout=10000);expect(page.locator('#btn-send')).to_be_enabled();ok('solve failure not mislabeled success')
        page.set_viewport_size({'width':1024,'height':768});page.locator('#btn-new-sess').click();expect(page.locator('#welcome')).to_be_visible();assert page.evaluate('document.documentElement.scrollWidth<=innerWidth');shot('08-1024.png');page.set_viewport_size({'width':390,'height':844});expect(page.locator('#left')).not_to_be_visible();assert page.evaluate('document.documentElement.scrollWidth<=innerWidth');shot('09-narrow.png');ok('1024 and narrow viewport')
        page.set_viewport_size({'width':1440,'height':900});page.goto(url+'/legacy');expect(page.locator('#input')).to_be_visible();expect(page.get_by_role('link',name='返回工程工作台')).to_be_visible();shot('10-legacy.png');ok('legacy navigation');assert not errors,errors;ok('no uncaught page errors');browser.close()
    server.shutdown();(a.out/'browser_results.json').write_text(json.dumps({'mode':'isolated_mock_HTTP_SSE_Chromium','passed':checks,'count':len(checks),'page_errors':errors,'turn_posts':len(st.posts),'confirmation_posts':len(st.confirmations),'reconnect_last_event_ids':st.reconnects},ensure_ascii=False,indent=2));print('TOTAL',len(checks),'PASS')
if __name__=='__main__':main()
