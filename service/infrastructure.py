"""本机专用数据服务，独立目录与端口，拒绝复用未知进程或覆盖现有数据。"""
from pathlib import Path
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".fm_state"
EXT = Path(os.getenv("FM_EXTENSIONS", "D:/phpstudy/phpstudy_pro/Extensions"))
MYSQL = EXT/"MySQL8.0.12"/"bin"/"mysqld.exe"
REDIS = EXT/"redis3.0.504"/"redis-server.exe"
COMPOSE = ["docker","compose","-f",str(ROOT/"compose.vector.yml"),"-p","fengmao-vector"]


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1",port),timeout=.8):
            return True
    except OSError:
        return False


def spawn(args,log,port):
    with (STATE/log).open("ab") as f:
        p = subprocess.Popen([str(x) for x in args],cwd=STATE,stdout=f,stderr=f,
                             stdin=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(100):
        if p.poll() is not None:
            raise RuntimeError(f"{port} 服务启动失败，查看 .fm_state/{log}")
        if listening(port):
            return
        time.sleep(.3)
    raise RuntimeError(f"{port} 未就绪")


def init_services():
    import pymysql
    import redis
    STATE.mkdir(exist_ok=True)
    if not MYSQL.is_file() or not REDIS.is_file():
        raise RuntimeError("缺少本机 MySQL 或 Redis，请配置 FM_EXTENSIONS")
    key=STATE/"local.key"
    datadir=STATE/"mysql"
    if not key.exists():
        if datadir.exists():
            raise RuntimeError("已有数据目录缺少凭据，不自动重置")
        with key.open("x",encoding="ascii") as f:
            f.write(secrets.token_hex(24))
    pw=key.read_text(encoding="ascii").strip()
    if len(pw)!=48 or not pw.isalnum():
        raise RuntimeError("本地凭据格式无效")
    os.environ.update(MYSQL_PASSWORD=pw,REDIS_PASSWORD=pw)
    if not listening(23307):
        cmd=[str(MYSQL),"--no-defaults",f"--basedir={MYSQL.parents[1]}",
             f"--datadir={datadir}","--bind-address=127.0.0.1","--port=23307",
             "--mysqlx=OFF","--default-time-zone=+08:00","--innodb-buffer-pool-size=64M",
             "--character-set-server=utf8mb4","--skip-log-bin","--secure-file-priv=NULL"]
        if not (datadir/"mysql").is_dir():
            with (STATE/"mysql-init.log").open("ab") as log:
                subprocess.run(cmd+["--initialize-insecure"],check=True,timeout=130,cwd=STATE,
                               stdout=log,stderr=log)
            (STATE/"first.pending").touch()
        init=STATE/"first.sql"
        if (STATE/"first.pending").exists():
            init.write_text("ALTER USER 'root'@'localhost' IDENTIFIED WITH mysql_native_password BY '"+pw+"';\n",encoding="ascii")
            cmd.append(f"--init-file={init}")
        try:
            spawn(cmd,"mysql.log",23307)
        finally:
            init.unlink(missing_ok=True)
    with pymysql.connect(host="127.0.0.1",port=23307,user="root",password=pw,
                         connect_timeout=4,autocommit=True) as db:
        with db.cursor() as c:
            c.execute("SELECT @@datadir,1")
            if Path(c.fetchone()[0]).resolve()!=datadir.resolve():
                raise RuntimeError("端口冲突，拒绝访问非本项目实例")
            c.execute("CREATE DATABASE IF NOT EXISTS rules_rag CHARACTER SET utf8mb4")
    (STATE/"first.pending").unlink(missing_ok=True)
    if not listening(26379):
        conf=STATE/"redis.conf"
        conf.write_text(f'bind 127.0.0.1\nport 26379\nrequirepass {pw}\nsave ""\nmaxmemory 64mb\nmaxmemory-policy allkeys-lru\n',encoding="ascii")
        spawn([REDIS,"redis.conf"],"redis.log",26379)
    redis.Redis(host="127.0.0.1",port=26379,password=pw,socket_timeout=2).ping()


def seed_once():
    import common
    from api import schema
    from pipeline.build_store import SCHEMA
    if common.backend()!="mysql":
        raise RuntimeError("MySQL 未就绪")
    for sql in SCHEMA.split(";"):
        if sql.strip():
            common.execute(sql)
    schema.init_schema()
    schema._migrate()
    schema.init_rule_import()
    schema._migrate_rule_identity()
    schema._add_column("t_order","buyer_id","INT NULL")
    for name,ddl in [("category","VARCHAR(128) NULL"),("effective_to","DATE NULL"),
                     ("verified","INT DEFAULT 0"),("file_hash","VARCHAR(128) NULL")]:
        schema._add_column("t_rule_doc",name,ddl)
    if common.fetch_all("SELECT COUNT(*) AS n FROM t_clause")[0]["n"]:
        return
    # 只在全新的空实例导入。业务数据库所有 DML 共用一个事务。
    src=sqlite3.connect("file:data/rules.db?mode=ro",uri=True)
    src.execute("BEGIN")
    db=common.conn()
    try:
        db.begin()
        with db.cursor() as c:
            c.execute("SHOW TABLES")
            tables={r[0] for r in c}
            required={"t_rule_doc","t_clause","t_clause_version","t_order","t_order_item","t_user","t_faq"}
            if required-tables:
                raise RuntimeError("缺少核心表")
            for t in sorted(tables):
                if not t.startswith("t_") or not t.replace("_","").isalnum():
                    continue
                c.execute(f"SELECT COUNT(*) FROM {t}")
                if c.fetchone()[0]:
                    raise RuntimeError(f"发现非空表 {t}，拒绝覆盖")
                src_cols=[r[1] for r in src.execute(f"PRAGMA table_info({t})")]
                c.execute(f"SHOW COLUMNS FROM {t}")
                types={r[0]:r[1].lower() for r in c}
                fields=[k for k in types if k in src_cols]
                if not fields:
                    continue
                names=",".join(f"\x60{x}\x60" for x in fields)
                query=src.execute(f"SELECT {names} FROM {t}")
                if t == "t_clause_version":
                    query=src.execute("SELECT "+",".join("v."+k for k in fields)+
                                      ",c.content_hash FROM t_clause_version v JOIN t_clause c ON c.id=v.clause_id")
                    names+=",content_hash"
                    fields.append("content_hash")
                insert=f"INSERT INTO {t} ({names}) VALUES ("+",".join(["%s"]*len(fields))+")"
                while rows:=query.fetchmany(500):
                    cleaned=[tuple(None if v=="" and types[k].startswith(("date","timestamp")) else v
                                   for k,v in zip(fields,row)) for row in rows]
                    c.executemany(insert,cleaned)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        src.close()
        db.close()


def prepare():
    subprocess.run(COMPOSE+["up","-d","--wait","--wait-timeout","100"],check=True,timeout=220)
    init_services()
    seed_once()
    import common
    version=ROOT/"data/rule_version_mysql.json"
    if not version.exists() and (ROOT/"data/rule_version.json").exists():
        version.write_bytes((ROOT/"data/rule_version.json").read_bytes())
    from pipeline import build_milvus
    from retrieval.vector_store import VectorIndex
    source=VectorIndex()
    if not source.load() or set(source.ids)!={r["id"] for r in common.load_clauses()}:
        raise RuntimeError("规则与向量 ID 不一致，请先重建索引")
    result=build_milvus.build()
    if result["count"]!=len(source.ids):
        raise RuntimeError("Milvus 条款数异常，未重建已有集合")
    print("  MySQL 连接检查通过 · Redis PING 通过 · Milvus",result["count"],"条",flush=True)


def stop_dependencies():
    """只操作认证通过的本地专属服务，不按端口强杀进程。"""
    import pymysql
    import redis
    pw=(STATE/"local.key").read_text(encoding="ascii").strip()
    if listening(26379):
        r=redis.Redis(host="127.0.0.1",port=26379,password=pw,socket_timeout=3)
        r.ping()
        r.shutdown(nosave=True)
    if listening(23307):
        with pymysql.connect(host="127.0.0.1",port=23307,user="root",password=pw,connect_timeout=4) as db:
            with db.cursor() as c:
                c.execute("SELECT @@datadir")
                if Path(c.fetchone()[0]).resolve()==(STATE/"mysql").resolve():
                    c.execute("SHUTDOWN")
    subprocess.run(COMPOSE+["stop"],check=True,timeout=90)

