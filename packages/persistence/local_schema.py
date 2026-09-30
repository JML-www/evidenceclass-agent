"""启动期的 SQLite 结构自愈。

为什么需要它：本地模式用 ``Base.metadata.create_all()`` 建表，而
``create_all`` 只建**不存在**的表，**从不修改已存在表的结构**。于是模型一旦
演进，老库就停在旧结构上，而失败要等到真跑任务时才暴露。

这个模块处理两类漂移，二者都不能靠 ``create_all`` 解决：

1. **缺列**（最常见）：模型新增了字段，老库的表里没有这一列。
   写入时撞::

       OperationalError: table evidence_items has no column named timestamp_ms

   这类错误在界面上表现为「上传视频直接失败」，错误码却是 ``OperationalError``
   ——一个 Python 异常类名，指不到「库结构过期」这个真正原因。

2. **列约束漂移**：例如把 ``evidence_items.confidence`` 从 NOT NULL 改成可空。
   写入 NULL 时撞::

       IntegrityError: NOT NULL constraint failed: evidence_items.confidence

处理方式有意区分：

* 缺列 → ``ALTER TABLE ... ADD COLUMN``。轻量、不动数据、不重建。
* 约束漂移 → SQLite 不支持改列约束，只能重建表；重建过程保留全部数据。

两者都是幂等的：结构已对齐时什么都不做。

迁移在这里不适合用 Alembic：老库是 create_all 建的，没有 ``alembic_version``
记录，直接 upgrade 会把从建库起的所有迁移重放一遍而在「表已存在」上失败。
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from sqlalchemy.schema import CreateIndex, CreateTable

from .models import Base

logger = logging.getLogger(__name__)


def reconcile_sqlite_schema(engine: sa.Engine) -> list[str]:
    """把 SQLite 库的结构对齐到 metadata，返回实际做过的修正说明。

    非 SQLite（例如 Postgres）直接跳过：那条路径走 Alembic 正规迁移。
    """

    if engine.dialect.name != "sqlite":
        return []

    applied: list[str] = []
    unresolved: list[str] = []
    inspector = sa.inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue

        existing = {column["name"]: column for column in inspector.get_columns(table.name)}

        # 第一轮：约束漂移。需要重建表，而重建本身用的是 metadata 里的定义，
        # 因此顺带会把缺的列也建出来。
        drifted = [
            column
            for column in table.columns
            if column.name in existing
            and bool(existing[column.name]["nullable"]) != bool(column.nullable)
        ]
        if drifted:
            detail = ", ".join(
                "%s → %s" % (column.name, "可空" if column.nullable else "非空")
                for column in drifted
            )
            _rebuild_table(engine, table)
            message = "校正表 %s 的列约束：%s" % (table.name, detail)
            logger.warning("sqlite schema reconcile: %s", message)
            applied.append(message)
            # 表已被重建，缓存作废，重新读取真实结构再判断缺列。
            inspector = sa.inspect(engine)
            existing = {
                column["name"]: column for column in inspector.get_columns(table.name)
            }

        # 第二轮：缺列。这才是「模型演进后老库必炸」的主因，且不需要重建。
        for column in table.columns:
            if column.name in existing:
                continue
            note = _add_column(engine, table, column)
            if note is None:
                unresolved.append("%s.%s" % (table.name, column.name))
                continue
            message = "补建表 %s 的缺失列：%s" % (table.name, note)
            logger.warning("sqlite schema reconcile: %s", message)
            applied.append(message)

    if unresolved:
        # 启动期炸，而不是等到用户上传视频才炸。这一步的意义就在于把
        # 「运行几十分钟后报 OperationalError」提前成「启动时说清哪张表缺哪列」。
        raise RuntimeError(
            "SQLite 结构自愈未能补齐以下列，请改用 Alembic 迁移：%s"
            % ", ".join(unresolved)
        )

    return applied


def _add_column(engine: sa.Engine, table: sa.Table, column: sa.Column) -> str | None:
    """用 ``ALTER TABLE ADD COLUMN`` 补上一列，返回说明；无法安全补建时返回 None。

    SQLite 的 ``ADD COLUMN`` 有两条硬限制，这里必须正面处理，否则会在启动期
    抛出比缺列更难懂的错误：

    * ``NOT NULL`` 必须带 ``DEFAULT``（非空表不能凭空补一个非空列）；
    * 带 ``DEFAULT`` 的列在 SQLite 上不接受非常量表达式。

    因此：优先用列的 ``server_default``／Python 端默认值；两者都没有且列又
    非空时，只有表为空才能补建，否则如实报告需要正规迁移，而不是硬塞。
    """

    type_ddl = column.type.compile(dialect=engine.dialect)
    clause = "ALTER TABLE %s ADD COLUMN %s %s" % (
        _quote(table.name),
        _quote(column.name),
        type_ddl,
    )
    detail = "%s %s" % (column.name, type_ddl)

    default_ddl = _constant_default_ddl(column)
    if default_ddl is not None:
        clause += " DEFAULT %s" % default_ddl
        if not column.nullable:
            # 有默认值的非空列可以直接补建：SQLite 会用该默认值回填已有行。
            # NOT NULL 必须和 DEFAULT 一起加上，否则补出来的是可空列，下一轮
            # 启动会被判定成「约束漂移」而白白重建一次表。
            clause += " NOT NULL"
    elif not column.nullable:
        if not _table_is_empty(engine, table):
            logger.error(
                "sqlite schema reconcile: 表 %s 缺非空列 %s 且无默认值，已有数据无法安全补建，"
                "请改用 Alembic 迁移",
                table.name,
                column.name,
            )
            return None
        clause += " NOT NULL"

    with engine.begin() as connection:
        connection.exec_driver_sql(clause)
    return detail


def _constant_default_ddl(column: sa.Column) -> str | None:
    """取出可用于 SQLite ``DEFAULT`` 子句的字面量，取不到返回 None。

    两种 ``server_default`` 必须区别对待，否则会生成语法错误的 SQL：

    * ``server_default="observation"`` —— ``arg`` 是**普通字符串**，声明的是数据值，
      展开时必须加引号；不加就会变成 ``DEFAULT observation``，SQLite 报
      ``near ".": syntax error``（``contracts.v0.1`` 这种带点的值尤其明显）。
    * ``server_default=func.now()`` —— ``arg`` 是可编译的 SQL 表达式，原样展开。
    """

    if column.server_default is not None:
        argument = column.server_default.arg
        if isinstance(argument, str):
            return _literal(argument)
        if isinstance(argument, sa.sql.elements.TextClause):
            # 显式 sa.text(...)：带括号或保留常量按表达式处理，否则按字符串值。
            text = str(argument.text).strip()
            if text.upper() in _SQL_SENTINELS or "(" in text:
                return text
            return _literal(text)
        # func.now() 之类的可编译表达式：原样输出，不加引号。
        return str(argument)

    default = column.default
    if default is None or getattr(default, "is_scalar", False) is not True:
        return None
    return _literal(default.arg)


#: 出现在 ``server_default`` 里、必须原样展开而不是加引号的 SQL 常量。
_SQL_SENTINELS = frozenset(
    {"CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME", "NULL", "TRUE", "FALSE"}
)


def _literal(value: object) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    escaped = str(value).replace("'", "''")
    return "'%s'" % escaped


def _table_is_empty(engine: sa.Engine, table: sa.Table) -> bool:
    with engine.begin() as connection:
        count = connection.execute(
            sa.select(sa.func.count()).select_from(table)
        ).scalar_one()
    return int(count) == 0


def _rebuild_table(engine: sa.Engine, table: sa.Table) -> None:
    """用 metadata 里的定义重建一张表，原数据按列名搬过去。

    SQLite 不支持 ``ALTER COLUMN``，唯一的办法是「建新表 → 拷数据 → 换名」。
    拷贝时按列名取交集，metadata 里新加的列用默认值，已经删掉的列直接丢弃。

    新表的 DDL 直接取原表的建表语句并替换表名，而不是 ``to_metadata``：
    后者会把新表放进一个没有兄弟表的 metadata 里，外键目标解析不到，建表
    直接抛 ``NoReferencedTableError``。
    """

    staging_name = "%s__reconcile" % table.name
    ddl = str(CreateTable(table).compile(engine)).strip()
    body = ddl[ddl.index("(") :]

    with engine.begin() as connection:
        # 重建期间必须关掉外键约束，否则 DROP 旧表会被其它表的引用挡住。
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        try:
            connection.exec_driver_sql("DROP TABLE IF EXISTS %s" % _quote(staging_name))
            connection.exec_driver_sql(
                "CREATE TABLE %s %s" % (_quote(staging_name), body)
            )
            # 以建好的临时表为准取列名（同一连接上读 PRAGMA，另开连接看不到
            # 未提交的 CREATE TABLE）。两边不一致时取交集，才不会拼出引用
            # 不存在列的 SQL。
            staging_columns = {
                row[1]
                for row in connection.exec_driver_sql(
                    "PRAGMA table_info(%s)" % _quote(staging_name)
                ).fetchall()
            }
            shared = [
                column.name for column in table.columns if column.name in staging_columns
            ]
            column_list = ", ".join(_quote(name) for name in shared)
            if column_list:
                connection.exec_driver_sql(
                    "INSERT INTO %s (%s) SELECT %s FROM %s"
                    % (
                        _quote(staging_name),
                        column_list,
                        column_list,
                        _quote(table.name),
                    )
                )
            connection.exec_driver_sql("DROP TABLE %s" % _quote(table.name))
            connection.exec_driver_sql(
                "ALTER TABLE %s RENAME TO %s"
                % (_quote(staging_name), _quote(table.name))
            )
            # 索引随旧表一起 DROP 了，按 metadata 重建。
            for index in table.indexes:
                connection.execute(CreateIndex(index))
        finally:
            connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def _quote(identifier: str) -> str:
    return '"%s"' % identifier.replace('"', '""')
