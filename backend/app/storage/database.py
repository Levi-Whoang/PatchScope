"""SQLite WAL 数据库引擎与会话管理模块。

负责创建 SQLAlchemy 2.0 同步引擎，在每次底层连接建立时强制开启
WAL 并发日志模式、外键级联约束与锁等待超时，防止并发查询阻塞写入。
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    """全项目 ORM 实体声明基类。"""


def _configure_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
    """SQLite 连接初始化钩子：统一启用 WAL 模式与外键约束。

    参数:
        dbapi_connection: 底层 sqlite3 原生连接对象
        _connection_record: SQLAlchemy 连接池记录对象（未使用）
    返回值:
        None
    """
    cursor = dbapi_connection.cursor()
    try:
        # 开启 Write-Ahead Logging 模式，支持读多写少并发不互锁
        cursor.execute("PRAGMA journal_mode=WAL;")
        # 开启外键约束检查，保障级联删除与引用完整性
        cursor.execute("PRAGMA foreign_keys=ON;")
        # 设置 5000ms 忙等待超时，减少高并发写 Trace 时的 database is locked 报错
        cursor.execute("PRAGMA busy_timeout=5000;")
    finally:
        cursor.close()


class DatabaseManager:
    """SQLite 数据库生命周期与会话工厂管理器。

    属性:
        db_path: SQLite 数据库文件绝对路径（支持 `:memory:` 离线测试）
        engine: SQLAlchemy Engine 实例
        session_factory: 线程安全的 Session 工厂
    """

    def __init__(self, db_path: Path | str) -> None:
        """初始化数据库管理器并绑定连接钩子。

        参数:
            db_path: 数据库文件路径或 `:memory:` 内存库标识
        返回值:
            None
        """
        self.db_path = str(db_path)
        if self.db_path == ":memory:":
            url = "sqlite:///:memory:"
        else:
            resolved = Path(self.db_path).resolve()
            # 确保数据库所在父目录存在
            resolved.parent.mkdir(parents=True, exist_ok=True)
            url = f"sqlite:///{resolved.as_posix()}"

        # check_same_thread=False 允许 FastAPI 线程池与 CLI 共享连接池
        self.engine: Engine = create_engine(
            url,
            connect_args={"check_same_thread": False},
            future=True,
        )
        # 注册连接事件，确保每个新建 SQLite 连接都自动开启 WAL 与外键
        event.listen(self.engine, "connect", _configure_sqlite_pragma)
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )

    def init_tables(self) -> None:
        """根据 ORM 元数据创建所有缺失的业务表与索引。

        参数:
            无
        返回值:
            None
        """
        # 延迟导入 models 确保全部 8 张表的元数据已注册到 Base.metadata
        from app.storage import models as _models  # noqa: F401

        Base.metadata.create_all(bind=self.engine)

    @contextmanager
    def session_scope(self) -> Generator[Session, None, None]:
        """提供带自动提交与异常回滚的事务上下文管理器。

        参数:
            无
        返回值:
            Generator[Session, None, None]: SQLAlchemy 会话对象
        异常:
            Exception: 事务块内发生任何异常时自动回滚并重新抛出
        """
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def dispose(self) -> None:
        """释放底层数据库连接池资源。

        参数:
            无
        返回值:
            None
        """
        self.engine.dispose()
