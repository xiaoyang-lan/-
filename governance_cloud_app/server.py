"""Run locally with Python 3.10+. Bind to loopback by default."""
import argparse,base64,hashlib,hmac,json,mimetypes,os,re,secrets,sqlite3,sys,threading,time,urllib.error,urllib.parse,urllib.request,webbrowser
from ai_providers import Connection,PRESETS,AIError,normalize_config,generate,test_connection,list_models
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from http.cookies import SimpleCookie
from contextlib import contextmanager
from pathlib import Path
from engine import ROOT,RULES,ITEMS,ITEM_MAP,CATEGORIES,Retriever,read_pages,request_payload,validate_result,summarize,narrative
PUBLIC=ROOT/'public'; DATA=Path(os.environ.get('GOVERNANCE_DATA_DIR',str(ROOT/'.data'))).expanduser();JOBS={};LOCK=threading.RLock();APP_PORT=8765;PREVIEW=False;CLOUD=False;CONNECTIONS={};LOGIN_ATTEMPTS={};MODEL='gpt-6.2-sol'
def now():return time.strftime('%Y-%m-%dT%H:%M:%S%z')
@contextmanager
def db():
 DATA.mkdir(mode=0o700,parents=True,exist_ok=True)
 c=sqlite3.connect(DATA/'evaluations.sqlite',timeout=30);c.row_factory=sqlite3.Row
 c.execute('PRAGMA journal_mode=WAL');c.execute('PRAGMA synchronous=FULL');c.execute('PRAGMA busy_timeout=30000')
 c.execute("CREATE TABLE IF NOT EXISTS evaluations(id TEXT PRIMARY KEY,meta TEXT,results TEXT DEFAULT '{}',revision INTEGER DEFAULT 0,signature TEXT DEFAULT '',owner_id TEXT DEFAULT '')")
 cols={r['name'] for r in c.execute('PRAGMA table_info(evaluations)').fetchall()}
 if 'owner_id' not in cols:c.execute("ALTER TABLE evaluations ADD COLUMN owner_id TEXT DEFAULT ''")
 c.execute('CREATE INDEX IF NOT EXISTS idx_evaluations_owner ON evaluations(owner_id)')
 c.execute('CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY,evaluation_id TEXT,name TEXT,category TEXT,digest TEXT,pages TEXT,raw BLOB,uploaded_at TEXT)')
 try:
  yield c;c.commit()
 except Exception:
  c.rollback();raise
 finally:c.close()
def connection_for(owner):
 if not re.fullmatch(r'[a-f0-9]{32}',str(owner or '')):raise ValueError('登录状态无效，请重新登录')
 with LOCK:
  if owner not in CONNECTIONS:
   user_dir=DATA/'users'/owner;user_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
   CONNECTIONS[owner]=Connection(user_dir)
  return CONNECTIONS[owner]
def connection_health(owner):return connection_for(owner).public()
def ensure_owner(eid,owner):
 with db() as c:r=c.execute('SELECT owner_id FROM evaluations WHERE id=?',(eid,)).fetchone()
 if not r or r['owner_id']!=owner:raise ValueError('评价记录不存在或无权访问')
def secret_key():
 value=os.environ.get('GOVERNANCE_SECRET_KEY','')
 if len(value)<32:raise RuntimeError('请在部署环境设置至少32位的 GOVERNANCE_SECRET_KEY')
 return value.encode()
def make_session(owner):
 expires=int(time.time())+60*60*24*30;payload=f'{owner}.{expires}';sig=hmac.new(secret_key(),payload.encode(),hashlib.sha256).hexdigest();return f'{payload}.{sig}'
def session_owner(handler):
 try:
  jar=SimpleCookie();jar.load(handler.headers.get('Cookie',''));token=jar['governance_session'].value
  owner,expires,sig=token.split('.',2);payload=f'{owner}.{expires}'
  if not re.fullmatch(r'[a-f0-9]{32}',owner) or int(expires)<int(time.time()):return None
  expected=hmac.new(secret_key(),payload.encode(),hashlib.sha256).hexdigest()
  return owner if hmac.compare_digest(sig,expected) else None
 except Exception:return None
def login_page():
 return LOGIN_HTML.encode('utf-8')
def ensure_not_running():
 if any(j.get('state')=='running' for j in JOBS.values()):raise ValueError('请先暂停分析，等当前批次结束后再更换或清除连接')
def connection_config(payload,owner):
 data=dict(payload);current=connection_for(owner).get()
 if data.get('reuseKey') and not str(data.get('apiKey','')).strip() and current and current['provider']==data.get('provider') and current['baseUrl']==str(data.get('baseUrl','')).strip().rstrip('/'):
  data['apiKey']=current.get('apiKey','')
 return normalize_config(data)
def validate_id(v):
 if not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9_-]{6,100}',v):raise ValueError('评价标识不正确')
 return v
def documents(eid,full=False):
 with db() as c:rows=c.execute('SELECT id,name,category,digest,pages,uploaded_at FROM documents WHERE evaluation_id=? ORDER BY uploaded_at',(eid,)).fetchall()
 result=[]
 for row in rows:
  d=dict(row);pages=json.loads(d.pop('pages'));d.update(page_count=len(pages),characters=sum(len(p['text']) for p in pages))
  if full:d['pages']=pages
  result.append(d)
 return result
def load(eid):
 with db() as c:r=c.execute('SELECT * FROM evaluations WHERE id=?',(eid,)).fetchone()
 if not r:raise ValueError('评价记录不存在，请先填写企业信息')
 d=dict(r);return {**d,'meta':json.loads(d['meta']),'results':json.loads(d['results'])}
def save_results(eid,results,revision,signature):
 with db() as c:
  if c.execute('SELECT revision FROM evaluations WHERE id=?',(eid,)).fetchone()[0]!=revision:return False
  c.execute('UPDATE evaluations SET results=?,signature=? WHERE id=?',(json.dumps(results,ensure_ascii=False),signature,eid));return True
def signature(e):
 ds=documents(e['id']);meta={k:v for k,v in e['meta'].items() if k!='reviewer'};return hashlib.sha256(json.dumps({'meta':meta,'docs':[(d['digest'],d['category']) for d in ds],'rules':RULES['rule_version']},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
def api_request(payload,config):return generate(config,payload)
def wait_job(eid,job,revision,seconds,label):
 end=time.monotonic()+seconds
 while time.monotonic()<end:
  if job.get('stop') or load(eid)['revision']!=revision:
   job.update(state='paused',message='分析已暂停，已完成结果保留');return False
  remain=max(1,int(end-time.monotonic()+.99));job.update(message=f'{label}，约{remain}秒后继续',updated_at=now())
  time.sleep(min(1,max(0,end-time.monotonic())))
 return True
def run_job(eid,job,config):
 try:
  e=load(eid);sig=signature(e);results=e['results'] if e['signature']==sig else {};results={k:v for k,v in results.items() if v.get('analysis_state')=='done'}
  retriever=Retriever(documents(eid,True));pending=[i for i in ITEMS if i['code'] not in results];job.update(state='running',done=len(results),total=len(ITEMS),provider=PRESETS[config['provider']]['name'],model=config['model'])
  batch=config['batchSize']
  for pos in range(0,len(pending),batch):
   if job.get('stop') or load(eid)['revision']!=e['revision']:
    job.update(state='paused',message='已暂停，已完成结果保留');break
   if pos and not wait_job(eid,job,e['revision'],config['interval'],'批次间隔等待'):break
   group=pending[pos:pos+batch];evidence={i['code']:retriever.get(i) for i in group}
   payload=request_payload(e['meta'],group,evidence,config['model'])
   payload['max_output_tokens']=10000 if batch==1 else 14000
   raw=None
   for attempt in range(4):
    job.update(current=[i['code'] for i in group],message='正在核查 '+ '、'.join(i['code'] for i in group),updated_at=now())
    try:
     raw=api_request(payload,config);break
    except AIError as err:
     if not err.retryable or attempt>=3:raise
     delay=max(err.retry_after,20*(2**attempt))
     if delay>300:raise AIError('服务商要求较长等待，请稍后继续初评；已完成结果保留',err.code)
     if not wait_job(eid,job,e['revision'],delay,f'{err}，自动重试{attempt+1}/3'):break
   if raw is None:break
   if job.get('stop') or load(eid)['revision']!=e['revision']:
    job.update(state='paused',message='分析已暂停，当前批次未写入；已完成结果保留');break
   rows=raw.get('records',[])
   if not isinstance(rows,list) or not all(isinstance(r,dict) for r in rows) or len(rows)!=len(group) or {r.get('code') for r in rows}!={i['code'] for i in group}:raise AIError('AI返回的指标范围不完整，请重试本批次','OUTPUT_FORMAT')
   staged={r['code']:validate_result(r,ITEM_MAP[r['code']],evidence[r['code']]) for r in rows}
   for r in staged.values():r['ai_provider']=PRESETS[config['provider']]['name'];r['ai_model']=config['model']
   results.update(staged)
   if not save_results(eid,results,e['revision'],sig):job.update(state='paused',message='资料或企业信息已更新，请重新初评');break
   job.update(done=len(results),updated_at=now(),message='已完成 '+ '、'.join(staged))
  else:job.update(state='completed',message=f'{len(ITEMS)}项初评已完成',current=[])
 except AIError as err:job.update(state='error',message=str(err)[:600],error_code=err.code,current=[])
 except (ValueError,TypeError,KeyError,AttributeError):job.update(state='error',message='AI返回内容未通过评分规则校验；未写入当前批次，可调整模型或缩小批次后继续',error_code='VALIDATION',current=[])
 except Exception:job.update(state='error',message='分析未完成，已完成结果保留；请检查连接或更换模型后继续',error_code='UNEXPECTED',current=[])
 finally:job['updated_at']=now()
def state(eid):
 e=load(eid);fresh=e['signature']==signature(e);records=e['results'] if fresh else {};job=dict(JOBS.get(eid,{'state':'completed' if len(records)==104 else 'idle','done':len(records),'total':104,'current':[],'message':'初评已完成' if len(records)==104 else '等待开始AI初评'}))
 return {'id':eid,'meta':e['meta'],'documents':documents(eid),'records':records,'revision':e['revision'],'signature':e['signature'] if fresh else '', 'job':job,'summary':summarize(records),'narrative':narrative(records)}
LOGIN_HTML = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"><title>文化上市公司治理评价｜登录</title><style>*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f4f7f6;color:#20343c;font:16px/1.7 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}.panel{width:min(430px,calc(100% - 32px));padding:34px;background:#fff;border:1px solid #dfe6e8;border-radius:16px;box-shadow:0 16px 50px #20343c0b}.mark{width:46px;height:46px;border-radius:12px;background:#19534f;color:white;display:grid;place-items:center;font-size:22px;margin-bottom:20px}.eyebrow{font-size:12px;color:#74848b;letter-spacing:.08em}h1{font-size:23px;margin:7px 0 8px}.desc{font-size:13px;color:#74848b;margin:0 0 25px}.field{display:block;font-size:13px;font-weight:600;margin-bottom:8px}input{width:100%;border:1px solid #d2dfe2;border-radius:8px;padding:12px;font:inherit;font-size:15px}button{width:100%;margin-top:16px;border:0;border-radius:8px;background:#19534f;color:white;padding:12px;font:inherit;font-weight:600;cursor:pointer}button:disabled{opacity:.6}.msg{min-height:24px;margin-top:12px;font-size:12px;color:#a45b49}.foot{font-size:11px;color:#8b999e;margin-top:20px}</style></head><body><main class="panel"><div class="mark">治</div><div class="eyebrow">CULTURAL GOVERNANCE WORKBENCH</div><h1>文化上市公司治理评价</h1><p class="desc">AI辅助评价工作台 · 在线测试版</p><form id="login"><label class="field" for="password">访问密码</label><input id="password" type="password" autocomplete="current-password" required autofocus placeholder="请输入访问密码"><button id="submit" type="submit">进入评价工作台</button><div class="msg" id="msg" role="status"></div></form><div class="foot">本工具处于持续开发与测试阶段。请仅上传公开披露资料。</div></main><script>document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const b=document.getElementById('submit'),m=document.getElementById('msg');b.disabled=true;m.textContent='正在验证…';try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json','X-Governance-App':'v2'},body:JSON.stringify({password:document.getElementById('password').value})});const d=await r.json();if(!r.ok)throw new Error(d.error||'登录失败');location.replace('/');}catch(err){m.textContent=err.message;document.getElementById('password').select();}finally{b.disabled=false;}});</script></body></html>'''

class Handler(BaseHTTPRequestHandler):
 server_version='GovernanceWorkbench/3.1'
 def log_message(self,*args):pass
 def output(self,value,status=200,headers=None):
  raw=json.dumps(value,ensure_ascii=False).encode();self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
  for k,v in (headers or {}).items():self.send_header(k,v)
  self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
 def trusted(self,write=False):
  host=self.headers.get('Host','')
  origin=self.headers.get('Origin')
  if write and (not origin or urllib.parse.urlparse(origin).netloc!=host):return False
  if origin and urllib.parse.urlparse(origin).netloc!=host:return False
  return not write or self.headers.get('X-Governance-App')=='v2'
 def set_cookie(self,token=''):
  secure='; Secure' if CLOUD or os.environ.get('GOVERNANCE_COOKIE_SECURE','').lower()=='true' else ''
  if token:value=f'governance_session={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000{secure}'
  else:value=f'governance_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0{secure}'
  return {'Set-Cookie':value}
 def send_html(self,raw):
  self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
 def read_payload(self,limit=45_000_000):
  n=int(self.headers.get('Content-Length','0'))
  if not 0<n<=limit:raise ValueError('请求文件过大，单份文件限30MB')
  payload=json.loads(self.rfile.read(n))
  if not isinstance(payload,dict):raise ValueError('请求格式不正确')
  return payload
 def handle_login(self):
  if not self.trusted(True):return self.output({'error':'请求来源未获授权'},403)
  ip=self.client_address[0];now_ts=time.time();bucket=LOGIN_ATTEMPTS.get(ip,[])
  bucket=[t for t in bucket if now_ts-t<900]
  if len(bucket)>=8:return self.output({'error':'登录尝试过多，请15分钟后再试'},429)
  try:payload=self.read_payload(12000);expected=os.environ.get('GOVERNANCE_ACCESS_PASSWORD','')
  except Exception:return self.output({'error':'登录请求格式不正确'},400)
  if not expected:return self.output({'error':'网站尚未配置访问密码，请联系维护者'},503)
  if not isinstance(payload.get('password'),str) or not hmac.compare_digest(payload['password'],expected):
   bucket.append(now_ts);LOGIN_ATTEMPTS[ip]=bucket;return self.output({'error':'访问密码不正确'},401)
  LOGIN_ATTEMPTS.pop(ip,None);owner=secrets.token_hex(16);return self.output({'ok':True},200,self.set_cookie(make_session(owner)))
 def do_GET(self):
  path=urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
  if path=='/healthz':return self.output({'ok':True,'service':'governance-workbench'})
  owner=session_owner(self)
  if not owner:
   if path.startswith('/api/'):return self.output({'error':'登录状态已失效，请重新登录'},401)
   return self.send_html(login_page())
  if not self.trusted():return self.output({'error':'请求来源未获授权'},403)
  try:
   if path=='/api/health':return self.output({**connection_health(owner),'ownerId':owner})
   if path=='/api/evaluations':
    with db() as c:rows=c.execute('SELECT id,meta FROM evaluations WHERE owner_id=? ORDER BY rowid DESC LIMIT 1000',(owner,)).fetchall()
    return self.output({'evaluations':[{'id':r['id'],'meta':json.loads(r['meta'])} for r in rows]})
   m=re.fullmatch(r'/api/evaluations/([A-Za-z0-9_-]+)/state',path)
   if m:
    eid=validate_id(m[1]);ensure_owner(eid,owner);return self.output(state(eid))
   m=re.fullmatch(r'/api/evaluations/([A-Za-z0-9_-]+)/files/([A-Za-z0-9_-]+)',path)
   if m:
    eid=validate_id(m[1]);ensure_owner(eid,owner)
    with db() as c:r=c.execute('SELECT raw,name FROM documents WHERE evaluation_id=? AND id=?',(eid,validate_id(m[2]))).fetchone()
    if not r:return self.output({'error':'文件不存在'},404)
    raw=r['raw'];self.send_response(200);self.send_header('Content-Type',mimetypes.guess_type(r['name'])[0] or 'application/octet-stream');self.send_header('Content-Disposition',"inline; filename*=UTF-8''"+urllib.parse.quote(r['name']));self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw);return
   if path.startswith('/api/'):return self.output({'error':'接口不存在'},404)
   target=(PUBLIC/(path.lstrip('/') or 'index.html')).resolve()
   if not target.is_relative_to(PUBLIC.resolve()) or not target.is_file():return self.output({'error':'文件不存在'},404)
   raw=target.read_bytes();self.send_response(200);self.send_header('Content-Type',(mimetypes.guess_type(str(target))[0] or 'application/octet-stream')+('; charset=utf-8' if target.suffix in ('.html','.js','.css','.json') else ''));self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(raw)
  except ValueError as e:self.output({'error':str(e)},400)
  except Exception:self.output({'error':'读取失败，请重试'},500)
 def do_POST(self):
  path=urllib.parse.urlparse(self.path).path
  if path=='/api/login':return self.handle_login()
  owner=session_owner(self)
  if not owner:return self.output({'error':'登录状态已失效，请重新登录'},401)
  if not self.trusted(True):return self.output({'error':'请求来源未获授权'},403)
  if path=='/api/logout':return self.output({'ok':True},200,self.set_cookie())
  try:
   payload=self.read_payload();
   if path in ('/api/connection','/api/connection/reset','/api/connection/models'):
    if path=='/api/connection/models':
     config=connection_config(payload,owner)
     if config['provider']=='ollama' and CLOUD:raise ValueError('在线版暂不支持连接个人电脑上的本地Ollama，请选择云端AI服务商')
     return self.output({'models':list_models(config)})
    with LOCK:
     ensure_not_running()
     if path=='/api/connection/reset':
      connection_for(owner).clear();return self.output({**connection_health(owner),'ownerId':owner})
     config=connection_config(payload,owner)
     if config['provider']=='ollama' and CLOUD:raise ValueError('在线版暂不支持连接个人电脑上的本地Ollama，请选择云端AI服务商')
     if not config['model']:raise ValueError('请填写模型ID，或先读取可用模型')
     if payload.get('test',True):test_connection(config)
     connection_for(owner).set(config,payload.get('save') is True)
     return self.output({**connection_health(owner),'ownerId':owner})
   if path=='/api/evaluations':
    eid=validate_id(payload.get('id'));meta=payload.get('meta',{});meta={k:str(meta.get(k,''))[:500] for k in ['name','ticker','period','reviewer','cutoff','business','ownership']}
    if not meta['name'].strip() or not re.fullmatch(r'\d{4}',meta['period']):raise ValueError('请填写企业名称和四位评价年度')
    with db() as c:
     old=c.execute('SELECT meta,owner_id FROM evaluations WHERE id=?',(eid,)).fetchone()
     if not old:c.execute('INSERT INTO evaluations(id,meta,owner_id) VALUES(?,?,?)',(eid,json.dumps(meta,ensure_ascii=False),owner))
     else:
      if old['owner_id']!=owner:raise ValueError('评价记录不存在或无权访问')
      before=json.loads(old['meta']);changed=any(meta[k]!=before.get(k,'') for k in meta if k!='reviewer')
      c.execute('UPDATE evaluations SET meta=?,revision=revision+? WHERE id=? AND owner_id=?',(json.dumps(meta,ensure_ascii=False),int(changed),eid,owner))
    return self.output(state(eid))
   m=re.fullmatch(r'/api/evaluations/([A-Za-z0-9_-]+)/(documents|remove|analyze|pause)',path)
   if not m:return self.output({'error':'接口不存在'},404)
   eid=validate_id(m[1]);ensure_owner(eid,owner);action=m[2];e=load(eid)
   if action=='documents':
    name=Path(str(payload.get('name',''))).name[:250];category=payload.get('category')
    if category not in CATEGORIES:raise ValueError('资料类别不正确')
    try:raw=base64.b64decode(payload.get('data',''),validate=True)
    except Exception:raise ValueError('文件无法读取')
    if len(raw)>30_000_000:raise ValueError('单份文件限30MB，请拆分上传')
    digest=hashlib.sha256(raw).hexdigest()
    with db() as c:
     old=c.execute('SELECT id FROM documents WHERE evaluation_id=? AND digest=?',(eid,digest)).fetchone()
     if old:return self.output({'document':dict(old),'state':state(eid),'duplicate':True})
     usage=c.execute('SELECT COUNT(*),COALESCE(SUM(length(raw)),0) FROM documents WHERE evaluation_id=?',(eid,)).fetchone()
     if usage[0]>=40 or usage[1]+len(raw)>200_000_000:raise ValueError('本次评价最多40份资料、合计200MB')
    pages=read_pages(name,raw);did=secrets.token_hex(16)
    with db() as c:c.execute('INSERT INTO documents VALUES(?,?,?,?,?,?,?,?)',(did,eid,name,category,digest,json.dumps(pages,ensure_ascii=False),raw,now()));c.execute('UPDATE evaluations SET revision=revision+1 WHERE id=?',(eid,))
    return self.output({'state':state(eid),'document':{'id':did,'name':name}})
   if action=='remove':
    with db() as c:c.execute('DELETE FROM documents WHERE id=? AND evaluation_id=?',(validate_id(payload.get('id')),eid));c.execute('UPDATE evaluations SET revision=revision+1 WHERE id=?',(eid,))
    return self.output(state(eid))
   if action=='pause':
    with LOCK:
     if eid in JOBS:JOBS[eid]['stop']=True;JOBS[eid]['message']='将在当前批次完成后暂停'
    return self.output(state(eid))
   if action=='analyze':
    if not documents(eid):raise ValueError('请先上传并成功解析至少一份资料')
    with LOCK:
     config=connection_for(owner).get()
     if not config:return self.output({'error':'AI连接尚未配置，请选择服务商并保存连接','code':'AI_NOT_CONFIGURED'},409)
     running=JOBS.get(eid,{})
     if running.get('state')=='running':return self.output(state(eid))
     active=sum(j.get('state')=='running' for j in JOBS.values())
     if active>=1:return self.output({'error':'已有评价正在分析，请完成或暂停后再开始'},409)
     job={'id':secrets.token_hex(12),'state':'running','done':0,'total':104,'current':[],'message':'建立证据索引','updated_at':now(),'stop':False};JOBS[eid]=job
     threading.Thread(target=run_job,args=(eid,job,config),daemon=True).start()
    return self.output(state(eid),202)
  except AIError as e:self.output({'error':str(e),'code':e.code},400)
  except (ValueError,KeyError,json.JSONDecodeError) as e:self.output({'error':str(e)[:250]},400)
  except Exception:self.output({'error':'处理失败，原有资料及结果保留，请重试'},500)
def main():
 global APP_PORT,PREVIEW,CLOUD
 p=argparse.ArgumentParser();p.add_argument('--port',type=int,default=8765);p.add_argument('--host',default='127.0.0.1');p.add_argument('--preview',action='store_true');p.add_argument('--strictPort',action='store_true');p.add_argument('--open',action='store_true');p.add_argument('--cloud',action='store_true');a=p.parse_args();APP_PORT=a.port;PREVIEW=a.preview;CLOUD=a.cloud
 if a.cloud:
  if len(os.environ.get('GOVERNANCE_ACCESS_PASSWORD',''))<12:raise SystemExit('请设置至少12位的 GOVERNANCE_ACCESS_PASSWORD')
  secret_key();DATA.mkdir(mode=0o700,parents=True,exist_ok=True)
 elif a.host!='127.0.0.1' and not PREVIEW:raise SystemExit('本地版仅允许绑定127.0.0.1')
 server=ThreadingHTTPServer((a.host,a.port),Handler);url=f'http://127.0.0.1:{a.port}/' if a.host in ('127.0.0.1','localhost') else f'http://{a.host}:{a.port}/';print('治理评价工具已启动：'+url,flush=True)
 if a.open:threading.Timer(.8,lambda:webbrowser.open(url)).start()
 try:server.serve_forever()
 except KeyboardInterrupt:pass
 finally:server.server_close()
if __name__=='__main__':main()
