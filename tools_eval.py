"""只测规则检索，固定抽样，不走在线生成与业务写入。"""
from pathlib import Path
import csv, json, os, sys, time, statistics, sqlite3
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))
os.chdir(ROOT)
os.environ.update(LLM="off", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                  TOKENIZERS_PARALLELISM="false", OMP_NUM_THREADS="3",
                  OPENBLAS_NUM_THREADS="1", REDIS_MODE="off", DB_BACKEND="sqlite",TQDM_DISABLE="1")
from retrieval.vector_store import VectorIndex
from retrieval.bm25 import BM25
from retrieval.rerank import Reranker
from retrieval.hybrid import HybridRetriever
from nlp.router import detect
import service.cache as cache
from common import load_clauses

def main():
    docs=load_clauses()
    v=VectorIndex()
    if not v.load() or not v.encoder_ready():
        raise RuntimeError("向量模型或索引不可用")
    engine=HybridRetriever(BM25(docs), v, reranker=Reranker())
    with open("data/eval/eval_300.csv",encoding="utf-8-sig") as f:
        pool=[r for r in csv.DictReader(f) if r["group"]=="法规检索" and r["gold_clause_id"].isdigit()]
    selected=pool[::10]
    assert selected
    rows=[]
    for i,r in enumerate(selected,1):
        q=r["question"]
        t=time.perf_counter()
        hits=engine.search(q,5,detect(q)["scene"])
        ids=[int(d["id"]) for d,s in hits]
        elapsed=round((time.perf_counter()-t)*1000)
        if not engine.last_debug["reranked"] or not engine.last_debug["channels"]["vector"]:
            raise RuntimeError("链路降级，停止评测，不覆盖历史结果")
        gold=int(r["gold_clause_id"])
        pos=ids.index(gold)+1 if gold in ids else 0
        rows.append(dict(id=r["id"],gold=gold,rank=pos,ids=ids,ms=elapsed))
        print(f'{i}/{len(selected)} {r["id"]}: {pos or "miss"} | {elapsed} ms',flush=True)
    out={"date":time.strftime("%Y-%m-%d %H:%M"),"version":cache.rule_version(),
         "n":len(rows),"top3":sum(1<=r["rank"]<=3 for r in rows),
         "top5":sum(bool(r["rank"]) for r in rows),"rows":rows}
    folder=ROOT/"reports"
    folder.mkdir(exist_ok=True)
    file=folder/"showcase_eval.json"
    tmp=file.with_suffix(".tmp")
    tmp.write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding="utf-8")
    tmp.replace(file)
    print("Top3",out["top3"],"Top5",out["top5"],"n",out["n"])
if __name__=="__main__":
    main()
