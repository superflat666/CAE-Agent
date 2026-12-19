"""Real Chromium DOM test with in-page API/EventSource doubles (no network).
Run: python scripts/webui_dom_check.py --out NEW_DIR [--chromium PATH].
Does not validate native transport or invoke any industrial software.
"""
import argparse, json, re, shutil
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from webui_browser_check import ROOT, SPEC, SEL, STEPS, PLAN, MEASURE, RESULT, WIRE
FIXTURE = r'''
const st=window.fixture={sessions:{},posts:[],confirmations:[],streams:[],probes:0,busy:false};
const delay=ms=>new Promise(r=>setTimeout(r,ms));
const res=(data,status=200)=>({status,ok:status<400,json:()=>Promise.resolve(data)});
let current=null;let count=0;
function session(id){let s=st.sessions[id],t=s.turns;return {id,title:s.title,dir:'<mock>/sessions/'+id,turn:t.length,turns:t,tree:t.length?{script_steps:DATA.steps}:{},current_file:t.length?{step:'part.step'}:{},last_measured:t.length?DATA.measure:{},svg:t.length?DATA.wire:''};}
window.fetch=async function(path,opt={}){let p=String(path).split('?')[0],b=opt.body?JSON.parse(opt.body):{};
 if(p==='/api/status')return res({sw_bridge:'unknown',bridge:'alive',sw_busy:st.busy,busy:false});
 if(p==='/api/sw/status'){st.probes++;return res({sw_bridge:'alive',sw_busy:st.busy});}
 if(p==='/api/sw/sessions')return res({sessions:Object.keys(st.sessions).reverse().map(id=>({id,title:st.sessions[id].title,turn:st.sessions[id].turns.length,steps:st.sessions[id].turns.length?1:0,script:true}))});
 if(p.startsWith('/api/sw/session/'))return res(session(p.split('/').pop()));
 if(p==='/api/sw/gallery')return res({cases:Object.keys(st.sessions).filter(i=>st.sessions[i].turns.length).map(id=>({id,title:st.sessions[id].title,turn:1,volume_mm3:8000,svg:DATA.wire}))});
 if(p==='/api/sw/model')return res({model:'mock-model',base_url:'https://mock.invalid/v1',has_key:true});
 if(p==='/api/sw/session'){let id='demo-'+(Object.keys(st.sessions).length+1);st.sessions[id]={title:'工程验证 '+id,turns:[]};await delay(70);return res({id});}
 if(p==='/api/sw/turn'){st.posts.push(b);current={id:'mock-turn-'+(++count),body:b,decisions:{}};st.busy=true;await delay(70);return res({turn_id:current.id});}
 if(p==='/api/sw/confirm'){let k=b.token.split(':').pop();if(current.decisions[k])return res({reason:'duplicate'},409);st.confirmations.push(b);current.decisions[k]=b.decision;setTimeout(()=>current.es.advance(k,b.decision),20);return res({ok:true});}
 if(p==='/api/sw/stop'){setTimeout(()=>{current.es.emit(90,'sw.fail',{where:'cancel',reason:'已取消'});current.es.end(91,'cancelled')},20);return res({cancelled:true});}
 return res({});};
window.EventSource=class {constructor(url){this.id=new URL(url,'http://mock.invalid').searchParams.get('turn_id');this.closed=false;current.es=this;st.streams.push(this.id);setTimeout(()=>{if(this.onopen)this.onopen();this.emit(1,'sw.plan.start',{turn:1,thinking:false});this.emit(2,'sw.plan',DATA.plan);this.emit(3,'sw.confirm',{...DATA.plan,token:this.id+':cad',options:['approve','revise','abort']})},20)}
 emit(seq,type,x={}){if(!this.closed&&this.onmessage)this.onmessage({data:JSON.stringify({seq,type,run_id:this.id,...x}),lastEventId:String(seq)});}
 close(){this.closed=true;}
 end(n,status='done'){st.busy=false;this.emit(n,'sw.finished',{status});}
 advance(k,v){if(v!=='approve'){this.emit(40,'sw.done',{status:'aborted'});this.end(41,'aborted');return;}
 if(k==='cad'){this.emit(4,'sw.confirmed');this.emit(5,'sw.build.start',{turn:1,n_steps:1});this.emit(6,'sw.measure',DATA.measure);this.emit(7,'sw.done',{status:'built',turn:1,measured:DATA.measure});if(this.onerror)this.onerror();setTimeout(()=>{if(this.onopen)this.onopen();this.emit(7,'sw.done',{status:'built',turn:1,measured:DATA.measure});if(current.body.sentence.includes('FAIL')){this.emit(8,'sw.solve.fail',{rc:8,reason:'only linear static analysis is supported'});this.end(9);return;}this.emit(8,'sw.solve.progress',{text:'正在提取并校验仿真工况'});this.emit(9,'sw.solve.confirm',{spec:DATA.spec,token:this.id+':spec',options:['approve','abort']});},100);}
 if(k==='spec'){this.emit(10,'sw.solve.start',{family_label:'二阶四面体'});this.emit(11,'sw.solve.confirm',{selection:DATA.sel,token:this.id+':selection',options:['approve','abort']});}
 if(k==='selection'){this.emit(12,'sw.solve.progress',{text:'求解作业运行中'});setTimeout(()=>{st.sessions[current.body.session].turns.push({n:1,status:'built',user:current.body.sentence,steps:DATA.steps,card_text:DATA.plan.card_text,requirement:DATA.plan.requirement,measured:DATA.measure,solve:DATA.result});this.emit(13,'sw.solve.done',DATA.result);this.end(14)},150);}}
};
// about:blank has no origin storage. A memory stand-in is only for DOM tests.
Object.defineProperty(window,'localStorage',{value:{getItem:k=>window.__savedTheme||null,setItem:(k,v)=>window.__savedTheme=v}});
'''
def html(root,legacy=False):
    name='index.html' if legacy else 'model.html';s=(root/name).read_text(encoding='utf-8');s=re.sub(r'<link rel="stylesheet" href="/static/([^?\"]+)[^\"]*">',lambda m:'<style>'+ (root/m[1]).read_text(encoding='utf-8')+'</style>',s);s=re.sub(r'<script src="/static/[^\"]+"></script>','',s);return s

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--out',type=Path,required=True);ap.add_argument('--chromium',default=shutil.which('chromium'));ap.add_argument('--before-root',type=Path);a=ap.parse_args();a.out.mkdir(parents=True,exist_ok=False);checks=[];errors=[]
    def ok(n):checks.append(n);print('PASS',n,flush=True)
    data=dict(spec=SPEC,sel=SEL,steps=STEPS,plan=PLAN,measure=MEASURE,result=RESULT,wire=WIRE)
    with sync_playwright() as p:
        b=p.chromium.launch(executable_path=a.chromium or None,headless=True,args=['--no-sandbox']);page=b.new_page(viewport={'width':1440,'height':900});page.on('pageerror',lambda e:errors.append(str(e)));page.set_default_timeout(5000)
        def shot(n):page.screenshot(path=str(a.out/n))
        def load(root=ROOT,legacy=False):
            page.goto('about:blank');page.set_content(html(root,legacy));page.add_script_tag(content='const DATA='+json.dumps(data,ensure_ascii=False)+';'+FIXTURE);page.add_script_tag(content=(root/('app.js' if legacy else 'model.js')).read_text(encoding='utf-8'));page.wait_for_timeout(100)
        def btn(n):return page.get_by_role('button',name=n,exact=True).and_(page.locator('button:enabled'))
        if a.before_root:load(a.before_root);shot('00-before.png')
        load();expect(page.locator('#welcome')).to_be_visible();assert page.evaluate('fixture.probes')==0;shot('01-home.png');ok('welcome; no automatic SW probe')
        page.locator('#theme-toggle').click();expect(page.locator('html')).to_have_attribute('data-theme','dark');shot('02-dark.png');page.locator('#theme-toggle').click();ok('theme toggle')
        page.locator('#toggle-right').click();expect(page.locator('#right')).to_be_visible();page.locator('#close-right').click();expect(page.locator('#right')).not_to_be_visible();page.locator('#toggle-left').click();expect(page.locator('#left')).not_to_be_visible();page.locator('#toggle-left').click();ok('panel controls')
        page.locator('[data-solve=true]').click();expect(page.locator('#quick-solve')).to_have_attribute('aria-pressed','true');expect(page.locator('#mode-detail')).to_contain_text('C3D10');page.locator('#btn-model').click();expect(page.locator('#model-menu')).to_be_visible();expect(page.locator('#btn-study')).to_have_attribute('aria-pressed','false');shot('03-settings.png');page.keyboard.press('Escape');expect(page.locator('#model-menu')).not_to_be_visible();assert page.evaluate('fixture.posts.length')==0;ok('example fills input; settings; no automatic submission')
        page.locator('#sentence').fill('F01 测试：40×20×10 mm 长方体，顶点 (40,20,10) 施加 -Y 100 N，C3D10 单档静力分析');page.locator('#btn-send').evaluate('(b)=>{b.click();b.click()}');expect(btn('✓ 授权建模')).to_be_visible();assert page.evaluate('fixture.posts.length===1 && fixture.posts[0].solve && fixture.posts[0].elem_type==="C3D10" && !fixture.posts[0].study');expect(page.locator('#btn-send')).to_be_disabled();expect(page.locator('#btn-new-sess')).to_be_disabled();shot('04-cad-approval.png');ok('send dedup; CAD approval; session locked')
        btn('✓ 授权建模').click();expect(btn('授权求解')).to_be_visible();assert page.get_by_text('建成（第 1 轮）',exact=False).count()==1;expect(page.locator('#btn-send')).to_be_disabled();page.locator('.approval-raw summary').click();expect(page.locator('.approval-raw pre')).to_contain_text('static_linear');page.locator('.approval-raw summary').click();shot('05-spec-approval.png');ok('simulated disconnect/replay; sw.done not terminal; dedup; exact spec')
        btn('授权求解').evaluate('(b)=>{b.click();b.click()}');expect(btn('确认选区并提交')).to_be_visible();assert page.evaluate('fixture.confirmations.length')==2;shot('06-selection-approval.png');btn('确认选区并提交').click();expect(page.locator('.result-card')).to_be_visible();expect(page.locator('#btn-send')).to_be_enabled();assert page.evaluate('fixture.confirmations.length')==3;expect(page.locator('.result-card')).to_contain_text('6,917');page.locator('#toggle-right').click();expect(page.locator('#part-svg svg')).to_be_visible();shot('07-results.png');ok('three approvals exactly once; result; inspector')
        page.locator('#btn-new-sess').click();expect(page.locator('#welcome')).to_be_visible();page.locator('#session-list li').last.click();expect(page.locator('.result-card')).to_be_visible();ok('new, switch and restore history')
        page.locator('#sentence').fill('reject this plan');page.locator('#btn-send').click();expect(btn('⛔ 不建')).to_be_visible();btn('⛔ 不建').click();expect(page.locator('#btn-send')).to_be_enabled();assert page.evaluate('fixture.confirmations.at(-1).decision')=='abort';ok('reject and unlock')
        page.locator('#sentence').fill('cancel this task');page.locator('#btn-send').click();expect(btn('✓ 授权建模')).to_be_visible();page.locator('#btn-cancel').click();expect(page.locator('#btn-send')).to_be_enabled();ok('cancel and unlock')
        page.locator('#sentence').fill('FAIL');page.locator('#btn-send').click();expect(btn('✓ 授权建模')).to_be_visible();btn('✓ 授权建模').click();expect(page.get_by_text('结束：仿真未通过（几何可能已保存）')).to_be_visible();expect(page.locator('#btn-send')).to_be_enabled();ok('solve failure not mislabeled success')
        page.locator('#close-right').click();page.set_viewport_size({'width':1024,'height':768});page.locator('#btn-new-sess').click();expect(page.locator('#welcome')).to_be_visible();assert page.evaluate('document.documentElement.scrollWidth<=innerWidth');shot('08-1024.png');page.set_viewport_size({'width':390,'height':844});expect(page.locator('#left')).not_to_be_visible();assert page.evaluate('document.documentElement.scrollWidth<=innerWidth');shot('09-narrow.png');ok('1024 and narrow viewport')
        page.set_viewport_size({'width':1440,'height':900});load(legacy=True);expect(page.locator('#input')).to_be_visible();expect(page.get_by_role('link',name='返回工程工作台')).to_be_visible();shot('10-legacy.png');ok('legacy UI navigation control');assert not errors,errors;ok('no uncaught page errors');b.close()
    (a.out/'browser_results.json').write_text(json.dumps({'mode':'Chromium DOM with in-page API/EventSource doubles','passed':checks,'count':len(checks),'page_errors':errors},ensure_ascii=False,indent=2),encoding='utf-8');print('TOTAL',len(checks),'PASS')
if __name__=='__main__':main()
