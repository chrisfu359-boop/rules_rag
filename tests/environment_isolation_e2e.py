"""子批次 1C：生产环境隔离 Demo、旧版页面与旧版匿名接口。

每种 APP_ENV 必须用**独立子进程**启动（不能在同一进程里改环境变量再重复 import app，
那样模块级常量不会重新求值，测出来是假的）。

  A. 未配置 APP_ENV → 等同 production
  B. production     → 五个旧版/Demo 路由不存在（404），配了 API_KEY 也 404，登录后也 404
  C. development    → 与 production 相同的安全路由范围
  D. demo           → 旧版/Demo 路由可用；API Key / 限流 / 空问题按规则处理
  E. test           → 测试用旧接口已注册
  F. 未知 APP_ENV   → 进程启动失败（非 0 退出码），且不泄露密钥

用法（项目根目录）：
    python tests/environment_isolation_e2e.py
    ENVISO_KEEP_DB=1 python tests/environment_isolation_e2e.py   # 调试时保留测试库
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
TMP_DB = ROOT / "data" / "_enviso_e2e.db"
TMP_DB_W = ROOT / "data" / "_enviso_e2e_write.db"
KEEP_DB = os.getenv("ENVISO_KEEP_DB", "") == "1"

DEMO_PATHS = ["/demo", "/legacy", "/api/ask", "/api/demo/stats", "/api/demo/ask"]
PASS, FAIL = [], []

# 1C 验收要求：**同一个测试变量**贯穿「配置 → 请求头 → 响应检查 → 日志检查 → 启动失败输出检查」。
# 用明显不可能是真实密钥的标记，避免误判。
API_KEY_1C = "TEST_ONLY_ENVISO_KEY_1C"

# 登录态 Cookie 名（与 api/security.py:31 的 COOKIE_NAME 保持一致）
COOKIE_NAME = "rr_token"
# 确定存在的种子账号（data/rules.db 里 role=buyer）
SEED_USER, SEED_PASS = "lichen", "123456"

# service/cache.py::rate_ok() 的真实 Redis key 是 f"rl:{key}"，
# 因此本测试涉及的限流 key 只有这三类：
#   rl:ask:<ip>        /api/ask 的正常问答额度
#   rl:demo:<ip>       /api/demo/ask
#   rl:authfail:ask:<ip>  /api/ask 的错误 Key 尝试
REDIS_RATE_PATTERNS = ("rl:ask:*", "rl:demo:*", "rl:authfail:*")


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    return ok


# ---------------------------------------------------------------- 子进程服务器

class Server:
    """一个独立 APP_ENV 的应用子进程。

    log_level 默认 warning（大多数用例只关心状态码，不需要服务日志）；
    需要验证"日志内容"的用例（如 D2 的密钥泄露检查）必须显式传 info ——
    warning 级别下正常请求不会产生任何日志，对着空文件断言等于空转。
    """

    def __init__(self, port: int, db: Path, log_level: str = "warning", **env_over: str):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.log_level = log_level
        env = {**os.environ, "LLM": "off", "DB_BACKEND": "sqlite",
               "SQLITE_PATH": str(db), "PYTHONIOENCODING": "utf-8"}
        env.pop("APP_ENV", None)          # 先清空，再由调用方显式指定
        env.update({k: str(v) for k, v in env_over.items()})
        self.log_path = ROOT / "logs" / f"enviso_{port}.log"
        self.log = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", str(log_level)],
            cwd=str(ROOT), env=env, stdout=self.log, stderr=subprocess.STDOUT)

    def wait(self, timeout: int = 120) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if httpx.get(f"{self.base}/api/health", timeout=2,
                             trust_env=False).status_code == 200:
                    return True
            except Exception:
                pass
            if self.proc.poll() is not None:      # 进程已退出（例如 APP_ENV 非法）
                return False
            time.sleep(1)
        return False

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base, timeout=40, trust_env=False)

    def close(self) -> None:
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()
        finally:
            self.log.close()


def counts(db: Path) -> dict:
    c = sqlite3.connect(db)
    out = {}
    for t in ("t_cs_session", "t_ticket", "t_qa_log"):
        try:
            out[t] = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.Error:
            out[t] = -1
    c.close()
    return out


def clean_redis() -> str:
    """精确清理本测试用到的限流 key，返回一句可打印的状态。

    注意两点，都是上一版假通过的根因：
      · rate_ok 的真实格式是 `rl:<key>`，所以必须清 `rl:ask:*` / `rl:demo:*`，
        而不是 `ask:*` / `demo:*`（那样一个都清不掉，旧计数会让第 1、2 次就 429）；
      · 不能静默吞掉异常 —— 否则"清理失败"会伪装成"已清零"，测出来依旧是假结果。
    没有 Redis 时服务走进程内存计数，每个子进程独立，天然不会串。
    """
    try:
        import redis as _redis
        r = _redis.Redis(host=os.getenv("REDIS_HOST", "127.0.0.1"),
                         port=int(os.getenv("REDIS_PORT", "6379")),
                         password=os.getenv("REDIS_PASSWORD", "123456"),
                         socket_connect_timeout=2)
        r.ping()
        removed = 0
        for pat in REDIS_RATE_PATTERNS:
            for k in r.scan_iter(pat):
                r.delete(k)
                removed += 1
        left = [k for pat in REDIS_RATE_PATTERNS for k in r.scan_iter(pat)]
        if left:
            return f"redis:清理不彻底，残留 {left[:3]}"
        return f"redis:已清理 {removed} 个限流 key"
    except Exception as e:
        return f"memory:{type(e).__name__}，使用进程内限流"


# ---------------------------------------------------------------- 用例

def case_default_and_production() -> None:
    print("\n[A] 未配置 APP_ENV（默认等同 production）")
    s = Server(8031, TMP_DB)
    try:
        ok = s.wait()
        check("默认环境服务可启动", ok)
        if not ok:
            return
        c = s.client()
        for p in DEMO_PATHS:
            r = c.get(p) if p != "/api/ask" and p != "/api/demo/ask" else c.post(p, json={"query": "x"})
            check(f"默认环境 {p} 返回 404", r.status_code == 404, f"HTTP {r.status_code}")
        spec = c.get("/openapi.json")
        body = spec.text
        check("默认环境 OpenAPI 不含 Demo/旧版路径",
              all(p not in body for p in DEMO_PATHS), "、".join(
                  p for p in DEMO_PATHS if p in body) or "无")
        check("默认环境 /api/health 正常", c.get("/api/health").status_code == 200)
        check("默认环境 /login 正常", c.get("/login", follow_redirects=False).status_code in (200, 302))
        r = c.post("/api/auth/login", json={"username": SEED_USER, "password": SEED_PASS})
        check("默认环境种子账号可正常登录", r.status_code == 200, f"HTTP {r.status_code}")
        c.close()
    finally:
        s.close()

    print("\n[B] APP_ENV=production（即使配了 API_KEY、即使已登录，也全部 404）")
    s = Server(8032, TMP_DB, APP_ENV="production", API_KEY=API_KEY_1C)
    before = None
    try:
        ok = s.wait()
        check("production 服务可启动", ok)
        if not ok:
            return
        # 服务启动会跑一次演示数据播种，所以基线必须在启动完成之后取
        before = counts(TMP_DB)
        c = s.client()
        # 未登录
        for p in DEMO_PATHS:
            r = (c.post(p, json={"query": "会被罚多少钱"},
                        headers={"X-API-Key": API_KEY_1C})
                 if p in ("/api/ask", "/api/demo/ask") else c.get(p))
            check(f"production 未登录 {p} 返回 404", r.status_code == 404, f"HTTP {r.status_code}")
        # 用确定存在的种子账号登录，并确认真的拿到了登录态；
        # 登录失败就直接判失败，绝不把匿名请求当成"登录后请求"。
        r = c.post("/api/auth/login", json={"username": SEED_USER, "password": SEED_PASS})
        logged = (r.status_code == 200 and bool(c.cookies.get(COOKIE_NAME)))
        check("production 种子账号登录成功", r.status_code == 200, f"HTTP {r.status_code}")
        check(f"production 登录后已持有 {COOKIE_NAME} Cookie", logged,
              f"cookies={sorted(c.cookies.keys())}")
        if not logged:
            check("production 登录后旧版/Demo 路由仍 404", False,
                  "登录未成功，无法验证登录后行为")
        else:
            for p in DEMO_PATHS:
                r2 = (c.post(p, json={"query": "x"}) if p in ("/api/ask", "/api/demo/ask")
                      else c.get(p))
                check(f"production 登录后 {p} 仍返回 404", r2.status_code == 404,
                      f"HTTP {r2.status_code}")
        body = c.get("/openapi.json").text
        check("production OpenAPI 不含 Demo/旧版路径",
              all(p not in body for p in DEMO_PATHS))
        c.close()
    finally:
        s.close()
    if before is not None:
        after = counts(TMP_DB)
        diff = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
        check("production 调用前后 t_cs_session / t_ticket / t_qa_log 数量不变",
              not diff, str(diff))

    print("\n[C] APP_ENV=development（与 production 相同安全范围）")
    s = Server(8033, TMP_DB, APP_ENV="development")
    try:
        ok = s.wait()
        check("development 服务可启动", ok)
        if not ok:
            return
        c = s.client()
        for p in DEMO_PATHS:
            r = (c.post(p, json={"query": "x"}) if p in ("/api/ask", "/api/demo/ask")
                 else c.get(p))
            check(f"development {p} 返回 404", r.status_code == 404, f"HTTP {r.status_code}")
        c.close()
    finally:
        s.close()


def case_demo_and_test() -> None:
    print("\n[D] APP_ENV=demo（数据库副本，旧版/Demo 路由可用）")
    shutil.copy2(ROOT / "data" / "rules.db", TMP_DB_W)
    clean_redis()
    s = Server(8034, TMP_DB_W, APP_ENV="demo")
    try:
        ok = s.wait()
        check("demo 服务可启动", ok)
        if not ok:
            return
        c = s.client()
        check("demo /demo 返回 200", c.get("/demo").status_code == 200)
        check("demo /legacy 返回 200", c.get("/legacy").status_code == 200)
        check("demo /api/demo/stats 返回 200", c.get("/api/demo/stats").status_code == 200)
        r = c.post("/api/demo/ask", json={"query": "七天无理由退货运费谁承担"})
        check("demo /api/demo/ask 正常处理合法问题",
              r.status_code == 200 and bool(r.text), f"HTTP {r.status_code}")
        r = c.post("/api/demo/ask", json={"query": ""})
        check("demo 空问题返回 400", r.status_code == 400, f"HTTP {r.status_code}")
        r = c.post("/api/ask", json={"query": "什么时候发货"})
        check("demo /api/ask 已注册且可调用（未配 API_KEY）", r.status_code == 200,
              f"HTTP {r.status_code}")
        r = c.post("/api/ask", json={"query": ""})
        check("demo /api/ask 空问题返回 400", r.status_code == 400, f"HTTP {r.status_code}")
        c.close()
    finally:
        s.close()

    print("\n[D2] demo + 配置 API_KEY（同一测试变量贯穿配置/请求/泄露检查）")
    print("      测试 Key = 已配置（不回显）")
    print(f"      限流计数清理：{clean_redis()}")
    # 必须用 info：warning 级别下正常请求不产生任何日志，
    # "日志不泄露 API Key" 就成了对着 0 字节文件空转。
    s = Server(8035, TMP_DB_W, APP_ENV="demo", API_KEY=API_KEY_1C, log_level="info")
    try:
        ok = s.wait()
        check("demo+key 服务可启动", ok)
        if not ok:
            return
        c = s.client()
        r1 = c.post("/api/ask", json={"query": "什么时候发货"})
        check("配 Key 后无 Key 返回 401", r1.status_code == 401, f"HTTP {r1.status_code}")
        r2 = c.post("/api/ask", json={"query": "什么时候发货"},
                    headers={"X-API-Key": "WRONG-" + API_KEY_1C})
        check("配 Key 后错误 Key 返回 401", r2.status_code == 401, f"HTTP {r2.status_code}")
        r3 = c.post("/api/ask", json={"query": "什么时候发货"},
                    headers={"X-API-Key": API_KEY_1C})
        check("配 Key 后正确 Key 可调用", r3.status_code == 200, f"HTTP {r3.status_code}")
        check("响应不泄露 API Key",
              API_KEY_1C not in (r1.text + r2.text + r3.text))
        c.close()
    finally:
        # 先停进程、关闭日志文件，再读日志 —— 否则缓冲未刷新会得到假阴性
        s.close()
    log_bytes = s.log_path.stat().st_size
    log_txt = s.log_path.read_text(encoding="utf-8", errors="replace")
    print(f"      服务日志大小 = {log_bytes} 字节（--log-level {s.log_level}）")
    check("日志已实际产生内容（读日志的断言不是空转）", log_bytes > 0, f"{log_bytes} 字节")
    check("服务日志不泄露 API Key", API_KEY_1C not in log_txt)

    print("\n[D3] 限流（/api/ask 与 /api/demo/ask 使用不同 key）")
    print(f"      限流计数清理：{clean_redis()}")
    s = Server(8036, TMP_DB_W, APP_ENV="test", RATE_LIMIT="2")
    try:
        ok = s.wait()
        check("限流测试服务可启动", ok)
        if not ok:
            return
        c = s.client()
        codes = [c.post("/api/ask", json={"query": f"限流测试{i}"}).status_code for i in range(4)]
        print(f"      限流状态码序列 = {codes}")
        check("/api/ask 第 1 次返回 200", codes[0] == 200, str(codes))
        check("/api/ask 第 2 次返回 200", codes[1] == 200, str(codes))
        check("/api/ask 第 3 次返回 429", codes[2] == 429, str(codes))
        check("/api/ask 第 4 次仍返回 429", codes[3] == 429, str(codes))
        check("限流状态码序列严格等于 [200, 200, 429, 429]",
              codes == [200, 200, 429, 429], str(codes))
        r = c.post("/api/demo/ask", json={"query": "另一个接口不受影响"})
        check("/api/demo/ask 首次调用返回 200（限流 key 独立）",
              r.status_code == 200, f"HTTP {r.status_code}")
        c.close()
    finally:
        s.close()
    print(f"      测试结束清理：{clean_redis()}")

    print("\n[E] APP_ENV=test（旧接口已注册）")
    s = Server(8037, TMP_DB_W, APP_ENV="test")
    try:
        ok = s.wait()
        check("test 服务可启动", ok)
        if not ok:
            return
        c = s.client()
        check("test /api/demo/stats 已注册", c.get("/api/demo/stats").status_code == 200)
        check("test /api/ask 已注册", c.post("/api/ask", json={"query": "什么时候发货"}
                                            ).status_code == 200)
        c.close()
    finally:
        s.close()


def case_invalid_env() -> None:
    print("\n[F] 未知 APP_ENV 必须启动失败")
    for bad in ("prod", "staging", "abc"):
        env = {**os.environ, "LLM": "off", "DB_BACKEND": "sqlite",
               "SQLITE_PATH": str(TMP_DB), "APP_ENV": bad, "API_KEY": API_KEY_1C}
        p = subprocess.run(
            [sys.executable, "-c", "import app"],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120)
        out = (p.stdout or "") + (p.stderr or "")
        check(f"APP_ENV={bad} 进程非 0 退出", p.returncode != 0, f"exit={p.returncode}")
        check(f"APP_ENV={bad} 错误信息说明 APP_ENV 无效", "APP_ENV" in out, out.strip().splitlines()[-1][:80] if out.strip() else "")
        check(f"APP_ENV={bad} 不泄露密钥", API_KEY_1C not in out)


def main() -> int:
    src = ROOT / "data" / "rules.db"
    if not src.exists():
        print("缺少 data/rules.db，先跑一次 python run.py 生成基础库")
        return 2
    for db in (TMP_DB, TMP_DB_W):
        for p in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
    shutil.copy2(src, TMP_DB)      # 只读用例
    (ROOT / "logs").mkdir(exist_ok=True)

    try:
        case_default_and_production()
        case_demo_and_test()
        case_invalid_env()
    finally:
        if not KEEP_DB:
            for db in (TMP_DB, TMP_DB_W):
                for p in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
        else:
            print(f"[debug] 保留测试库: {TMP_DB} / {TMP_DB_W}")

    total = len(PASS) + len(FAIL)
    print(f"\n{'=' * 56}\n通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
