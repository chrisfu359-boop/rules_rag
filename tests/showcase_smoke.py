"""在临时 SQLite 备份中验证权限、检索与追问，不请求外部服务。"""
from pathlib import Path
import os, sqlite3, tempfile, sys
ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0,str(ROOT))
import run
run.configure("local")
os.environ["LLM"]="off"
from fastapi.testclient import TestClient
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    copy = Path(tmp)/"check.db"
    src = sqlite3.connect("file:data/rules.db?mode=ro",uri=True)
    dst = sqlite3.connect(copy)
    src.backup(dst)
    src.close()
    dst.close()
    os.environ["SQLITE_PATH"]=str(copy)
    import app
    with TestClient(app.app) as c:
     print("READY", c.get('/api/health').json())
     assert c.get('/api/ready').json()['ready']
     assert c.get('/api/admin/metrics').status_code==401
     for role,pwd in [('admin','Admin@12345'),('fengxia','123456'),('lichen','123456'),('ops','Ops@12345')]:
      login=c.post('/api/auth/login',json={'username':role,'password':pwd})
      print(role,login.status_code)
      assert login.status_code==200
      expected=200 if role=='admin' else 403
      assert c.get('/api/admin/metrics').status_code==expected
      p=c.post('/api/admin/retrieval-probe',json={'query':'网络购物七天无理由退货有哪些例外？'})
      assert p.status_code==expected,p.text[:150]
      if role=='admin':
       print("PROBE",p.json()['channels'],p.json()['reranked'],p.json()['hits'][0]['label'])
       assert p.json()['channels']['vector']>0 and p.json()['reranked']
      if role=='lichen':
       q={'query':'退货退款的条件有哪些？'}
       a=c.post('/api/chat/ask',json=q)
       print("ASK",a.status_code,a.json().get('trace'))
       assert a.status_code==200 and a.json()['order'] is None and a.json()['trace']['reranked']
       j=c.post('/api/chat/ask',json={'session_id':a.json()['session_id'],'query':'那运费呢？'}).json()
       print("FOLLOWUP",j.get('history_rounds'),j.get('cache_hit'))
       assert j['history_rounds']==1 and not j['cache_hit']
       assert c.post('/api/chat/ask',json={'query':'查订单 99999999999999999'}).status_code==404
     print('PASS')
    
