import os

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./cupping.db")

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        # 写者拿不到锁时最多等 15s，而不是立刻 SQLITE_BUSY
        cur.execute("PRAGMA busy_timeout=15000")
        # WAL：读不阻塞写、写不阻塞读；写之间仍由 BEGIN IMMEDIATE 串行
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()


def begin_write(db) -> None:
    """开启写事务，使多个服务进程共用同一个库时，登记/交杯/报错仍按各笔实际
    办成的先后串行。

    SQLite 下为 BEGIN IMMEDIATE：立刻持有写锁（配合 busy_timeout 等待竞争锁）。
    必须是该会话执行的第一条语句（此前不得有任何读操作）。
    其他数据库暂不支持该语法，退化为空操作——换 PostgreSQL 时需在此改用
    SELECT ... FOR UPDATE 或咨询锁（见 README"未完成项"）。"""
    if DATABASE_URL.startswith("sqlite"):
        db.execute(text("BEGIN IMMEDIATE"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()  # 事务内任何失败都整体回滚，杯码/组状态保持原样
        raise
    finally:
        db.close()
