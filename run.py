"""丰贸服务启动器。启动前明确数据源，就绪后打开浏览器，仅停止自己的实例。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
PORT = 8010 if ROOT.name.endswith("_showcase") else 8000
BASE = f"http://127.0.0.1:{PORT}"
LOG = ROOT / "logs"
MARK = LOG / "showcase.json"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")


def state():
    try:
        with HTTP.open(BASE + "/api/ready", timeout=2) as r:
            return json.load(r)
    except (OSError, ValueError):
        return {}


def stop():
    try:
        marker = json.loads(MARK.read_text(encoding="utf-8"))
        key = marker["instance"]
    except (OSError, ValueError, KeyError):
        print("未发现本副本的运行记录。")
        return 0
    if not isinstance(key, str) or len(key) != 32 or not key.isalnum():
        return 1
    if state().get("instance") != key:
        print("未确认端口上的实例身份。请在本副本的启动窗口按 Ctrl+C。")
        return 1
    (LOG / ("stop-" + key)).touch()
    for _ in range(60):
        if not MARK.exists():
            print("丰贸服务已停止。")
            return 0
        time.sleep(0.25)
    print("已请求退出，请等当前请求完成。")
    return 1


def announce(status, browser):
    print("\n[就绪]" if status.get("ready") else "\n[降级运行]", BASE)
    if status.get("issues"):
        print("  请检查：", "、".join(status["issues"]))
    print("  保持本窗口打开。按 Ctrl+C 或双击 stop.bat 退出。", flush=True)
    if browser:
        webbrowser.open(BASE)


def watch(server, key, browser):
    stop_file = LOG / ("stop-" + key)
    while not server.should_exit:
        if server.started:
            status = state()
            if status.get("instance") == key:
                announce(status, browser)
                break
        time.sleep(.5)
    while not server.should_exit:
        if stop_file.exists():
            server.should_exit = True
            stop_file.unlink(missing_ok=True)
            break
        time.sleep(.4)


def configure(mode):
    # 本地版和容器数据版都保留正式路由与权限，不开启旧的匿名 demo 接口。
    os.environ.update(FM_MODE=mode, FM_OFFLINE="1" if os.getenv("LLM")=="off" else "0", APP_ENV="production", RERANK="on",
                      CORS_ORIGINS=BASE+f",http://localhost:{PORT}",
                      HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      TOKENIZERS_PARALLELISM="false", HF_HUB_DISABLE_PROGRESS_BARS="1",
                      TQDM_DISABLE="1", OMP_NUM_THREADS="12", MKL_NUM_THREADS="12", OPENBLAS_NUM_THREADS="1",
                      FM_COOKIE=f"fm_{PORT}_{mode}")
    if mode == "local":
        os.environ.update(DB_BACKEND="sqlite", VECTOR_BACKEND="npz",
                          REDIS_MODE="off", SQLITE_PATH=str(ROOT/"data"/"rules.db"))
        if not Path(os.environ["SQLITE_PATH"]).is_file():
            raise RuntimeError("缺少 data/rules.db，不创建空库。")
    else:
        os.environ.update(DB_BACKEND="mysql", VECTOR_BACKEND="milvus",
                          MYSQL_PORT="23307", MILVUS_PORT="29530", REDIS_PORT="26379",
                          MYSQL_HOST="127.0.0.1", REDIS_HOST="127.0.0.1",
                          MILVUS_HOST="127.0.0.1", REDIS_MODE="required")
        print("  检查数据服务和 Milvus 容器。首次启动需要本机 Docker 及镜像。", flush=True)
        from service.infrastructure import prepare
        prepare()


def main():
    os.chdir(ROOT)
    cli = argparse.ArgumentParser()
    cli.add_argument("--mode", choices=("local", "full"), default="local")
    cli.add_argument("--no-browser", action="store_true")
    cli.add_argument("--stop-data",action="store_true")
    cli.add_argument("--stop", action="store_true")
    cli.add_argument("--check", action="store_true")
    args = cli.parse_args()
    if args.stop_data:
        if state().get("mode") == "full" or MARK.exists():
            print("请先停止完整版。")
            return 1
        from service.infrastructure import stop_dependencies
        stop_dependencies()
        return 0
    if args.stop:
        return stop()
    if args.check:
        s = state()
        print(json.dumps(s, ensure_ascii=False, indent=2) if s else "服务未响应，请先启动。")
        return 0 if s.get("ready") and s.get("product") == "fengmao" else 1
    print("="*55, "\n 丰贸电商平台   |   ", "本地模式" if args.mode=="local" else "独立数据服务版")
    print("="*55)
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", PORT))
        except OSError:
            s = state()
            if s.get("product") == "fengmao" and s.get("mode") == args.mode and s.get("offline")== (os.getenv("LLM")=="off"):
                announce(s, not args.no_browser)
                return 0
            if s.get("product")=="fengmao" and s.get("mode")=="full" and args.mode=="local" and os.getenv("LLM")!="off":
                print("完整模式正在运行，继续使用当前服务。如需切换请先运行 stop.bat。")
                announce(s, not args.no_browser)
                return 0
            print("当前端口已占用。未结束任何进程。如需切换模式，请先停止本副本。")
            return 1
    LOG.mkdir(exist_ok=True)
    print("[1/4] 选择数据源 · Python",sys.version.split()[0],flush=True)
    configure(args.mode)
    key = secrets.token_hex(16)
    os.environ["FM_INSTANCE"] = key
    print("[2/4] 检查服务、加载本地模型，首次加载请稍候。", flush=True)
    import uvicorn
    import app
    server = uvicorn.Server(uvicorn.Config(app.app, host="127.0.0.1", port=PORT,
                                           log_level="warning", access_log=False))
    MARK.write_text(json.dumps(dict(instance=key, pid=os.getpid())),encoding="utf-8")
    try:
        threading.Thread(target=watch,args=(server,key,not args.no_browser),daemon=True).start()
        server.run()
        return 0 if server.started else 1
    finally:
        if MARK.exists() and key in MARK.read_text(encoding="utf-8"):
            MARK.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print("启动未完成：",type(exc).__name__,str(exc)[:200])
        print("检查 .venv 和本地模型。容器异常时可直接双击 start.bat 切回本地版。")
        sys.exit(1)
