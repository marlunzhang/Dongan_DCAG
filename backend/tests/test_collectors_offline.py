from __future__ import annotations

import io
import re

import openpyxl
import pytest

from app.collectors.ddl_parser import detect_ddl_dialect, parse_ddl
from app.collectors.dict_importer import (
    export_unstructured_template,
    import_dictionary,
    import_unstructured,
    inspect_tabular,
)
from app.collectors.sql_scripts import generate_readonly_sql, list_sql_dialects, parse_readonly_sql_csv
from app.store.project_manager import ProjectManager


def _make_xlsx(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for title, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title)
        ws.title = title
        first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_ddl_parser_handles_mysql_postgres_oracle_sqlserver_dm_and_kingbase():
    mysql_sql = """
    USE crm_db;
    DROP TABLE IF EXISTS `t_customer`;
    CREATE TABLE `crm_db`.`t_customer` (
        `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键编号',
        `sfzh` VARCHAR(18) NOT NULL COMMENT '居民身份证号',
        `mobile` VARCHAR(20) NULL COMMENT '手机号码',
        PRIMARY KEY (`id`)
    ) ENGINE=InnoDB COMMENT='客户主表';
    CREATE VIEW `crm_db`.`v_customer` AS SELECT id, mobile FROM `t_customer`;
    """
    res_mysql = parse_ddl(mysql_sql, dialect="auto", filename="crm.sql")
    assert res_mysql.summary["dialect"] == "mysql"
    assert not res_mysql.issues
    assert len(res_mysql.tables) == 2
    cust = res_mysql.tables[0]
    assert cust.schema_name == "crm_db"
    assert cust.table_name == "t_customer"
    assert cust.table_comment == "客户主表"
    assert [(f.column_name, f.is_pk, f.nullable, f.column_comment) for f in cust.fields] == [
        ("id", True, False, "主键编号"),
        ("sfzh", False, False, "居民身份证号"),
        ("mobile", False, True, "手机号码"),
    ]
    assert res_mysql.tables[1].asset_kind == "view"

    pg_sql = """
    CREATE TABLE app.orders (
        order_id BIGSERIAL NOT NULL,
        buyer_phone VARCHAR(32),
        amount NUMERIC(12, 2) NOT NULL
    );
    ALTER TABLE app.orders ADD CONSTRAINT pk_orders PRIMARY KEY (order_id);
    COMMENT ON TABLE app.orders IS '订单交易表';
    COMMENT ON COLUMN app.orders.buyer_phone IS '买家联系电话';
    """
    res_pg = parse_ddl(pg_sql, dialect="postgres")
    assert not res_pg.issues
    assert len(res_pg.tables) == 1
    orders = res_pg.tables[0]
    assert orders.table_comment == "订单交易表"
    assert orders.fields[0].is_pk is True and orders.fields[0].nullable is False
    assert orders.fields[1].column_comment == "买家联系电话"

    dm_sql = """
    CREATE TABLE "HR"."EMP_INFO" (
        "EMP_ID" NUMBER(12) NOT NULL,
        "ID_NO" VARCHAR2(18),
        NOT CLUSTER PRIMARY KEY("EMP_ID")
    ) STORAGE(ON "MAIN", CLUSTERBTR);
    COMMENT ON TABLE "HR"."EMP_INFO" IS '员工档案表';
    COMMENT ON COLUMN "HR"."EMP_INFO"."ID_NO" IS '身份证号';
    """
    assert detect_ddl_dialect(dm_sql) == "dm"
    res_dm = parse_ddl(dm_sql, dialect="dm")
    assert not res_dm.issues
    assert res_dm.tables[0].schema_name == "HR"
    assert res_dm.tables[0].table_name == "EMP_INFO"
    assert res_dm.tables[0].table_comment == "员工档案表"
    assert res_dm.tables[0].fields[0].is_pk is True
    assert res_dm.tables[0].fields[1].column_comment == "身份证号"

    tsql = """
    CREATE TABLE [dbo].[DriverTrack] (
        [TrackId] BIGINT PRIMARY KEY,
        [PlateNo] NVARCHAR(16) NOT NULL
    )
    GO
    EXEC sys.sp_addextendedproperty @name=N'MS_Description', @value=N'车辆轨迹表',
        @level0type=N'SCHEMA', @level0name=N'dbo', @level1type=N'TABLE', @level1name=N'DriverTrack'
    GO
    EXEC sys.sp_addextendedproperty @name=N'MS_Description', @value=N'车牌号',
        @level0type=N'SCHEMA', @level0name=N'dbo', @level1type=N'TABLE', @level1name=N'DriverTrack',
        @level2type=N'COLUMN', @level2name=N'PlateNo'
    GO
    """
    res_tsql = parse_ddl(tsql, dialect="sqlserver")
    assert not res_tsql.issues
    assert res_tsql.tables[0].table_comment == "车辆轨迹表"
    assert res_tsql.tables[0].fields[1].column_comment == "车牌号"

    kb_sql = """
    CREATE TABLE public.citizen (
        cid INT PRIMARY KEY,
        full_name VARCHAR(64)
    );
    COMMENT ON COLUMN public.citizen.full_name IS '居民姓名';
    """
    res_kb = parse_ddl(kb_sql, dialect="kingbase")
    assert not res_kb.issues
    assert res_kb.tables[0].fields[1].column_comment == "居民姓名"


def test_ddl_parser_quarantines_broken_statements_without_blocking_valid_tables():
    mixed_sql = """
    CREATE TABLE valid_first (
        id INT PRIMARY KEY,
        phone VARCHAR(20) COMMENT '手机号'
    ) COMMENT='正常表一';

    CREATE TABLE broken_syntax (
        id INT,
        bad_col VARCHAR(20) (( UNEXPECTED TOKENS HERE
    );

    COMMENT ON INVALID_TARGET foo IS '坏注释';

    CREATE TABLE valid_second (
        uid BIGINT PRIMARY KEY,
        email VARCHAR(128) COMMENT '电子邮箱'
    ) COMMENT='正常表二';
    """
    res = parse_ddl(mixed_sql.encode("gb18030"), dialect="mysql", filename="mixed_gbk.sql")
    assert [t.table_name for t in res.tables] == ["valid_first", "valid_second"]
    assert res.tables[0].fields[1].column_comment == "手机号"
    assert res.tables[1].fields[1].column_comment == "电子邮箱"
    assert len(res.issues) == 2
    assert res.issues[0].line_start is not None and res.issues[0].line_start >= 7
    assert "broken_syntax" in res.issues[0].statement_preview
    assert "COMMENT ON" in res.issues[1].statement_preview


def test_dictionary_importer_mapping_memory_fill_down_and_unstructured_template(tmp_path):
    project = ProjectManager(tmp_path / "projects").create_project("p1", "字典测试项目")

    xlsx = _make_xlsx({
        "数据字典": [
            ["项目数据字典导出说明"],
            ["库名", "数据表名", "表中文名", "字段英文名", "字段类型", "字段中文名", "主键", "是否必填", "估计行数"],
            ["crm", "t_user", "用户表", "user_id", "BIGINT", "用户编号", "是", "是", "12.5万"],
            ["", "", "", "id_card", "VARCHAR(18)", "身份证号", "否", "是", ""],
            ["", "", "", "phone", "VARCHAR(20)", "手机号", "否", "否", ""],
            ["crm", "t_bad", "缺字段行", "", "INT", "无效", "否", "否", "bad_num"],
        ]
    })

    inspected = inspect_tabular(xlsx, "xlsx", mode="dict", project_path=project.path)
    assert inspected["header_row"] == 2
    assert inspected["remembered_mapping"] is None
    assert inspected["suggested_mapping"]["table_name"] == "数据表名"
    assert inspected["suggested_mapping"]["column_name"] == "字段英文名"

    custom_mapping = {
        **inspected["suggested_mapping"],
        "column_comment": "字段中文名",
        "nullable": "是否必填",
    }
    imported = import_dictionary(
        xlsx,
        "xlsx",
        mapping=custom_mapping,
        header_row=inspected["header_row"],
        fill_down_table=True,
        filename="crm_dict.xlsx",
        project_path=project.path,
    )
    assert len(imported.tables) == 1
    user_tbl = imported.tables[0]
    assert user_tbl.table_name == "t_user"
    assert user_tbl.row_count_est == 125_000
    assert len(user_tbl.fields) == 3
    assert user_tbl.fields[0].is_pk is True and user_tbl.fields[0].nullable is False
    # "是否必填" == "是" -> nullable False; "否" -> nullable True
    assert user_tbl.fields[1].nullable is False
    assert user_tbl.fields[2].nullable is True
    assert len(imported.issues) == 1

    # Second inspection on a sheet with same headers recalls remembered mapping
    inspected_again = inspect_tabular(xlsx, "xlsx", mode="dict", project_path=project.path)
    assert inspected_again["remembered_mapping"] is not None
    assert inspected_again["remembered_mapping"]["nullable"] == "是否必填"

    # Unstructured template export + round-trip import
    tpl_bytes = export_unstructured_template()
    unstruct = import_unstructured(tpl_bytes, "xlsx", filename="assets_unstruct.xlsx", project_path=project.path)
    assert unstruct.origin == "unstructured"
    assert len(unstruct.tables) == 2
    assert {t.asset_kind for t in unstruct.tables} == {"file", "api"}
    assert all(not t.fields for t in unstruct.tables)
    assert unstruct.tables[0].mgmt_attrs["data_owner"] == "业务部门"


def test_readonly_sql_scripts_are_strictly_readonly_and_parse_csv_back():
    dialects = [item["dialect"] for item in list_sql_dialects()]
    assert set(dialects) == {
        "mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase_pg", "kingbase_oracle"
    }

    forbidden_write = re.compile(
        r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|MERGE|GRANT|REVOKE|EXEC|EXECUTE|CALL)\b",
        re.IGNORECASE,
    )
    for dialect in dialects:
        bundle = generate_readonly_sql(dialect, schemas=["app_core"])
        body_no_comments = "\n".join(
            line for line in bundle.sql.splitlines() if not line.lstrip().startswith("--")
        )
        assert not forbidden_write.search(body_no_comments), f"Write keyword found in {dialect}"
        assert "COUNT(*)" not in body_no_comments.upper()
        assert "SELECT" in body_no_comments.upper()
        assert "app_core" in body_no_comments or "APP_CORE" in body_no_comments

    with pytest.raises(ValueError):
        generate_readonly_sql("mysql", schemas=["app'; DROP TABLE x;--"])

    dba_csv = (
        "SCHEMA_NAME,TABLE_NAME,ASSET_KIND,TABLE_COMMENT,ROW_COUNT_EST,COLUMN_NAME,DATA_TYPE,COLUMN_COMMENT,IS_PK,NULLABLE\n"
        "APP,T_USER,table,用户表,50000,ID,BIGINT,主键,1,0\n"
        "APP,T_USER,table,用户表,50000,MOBILE,VARCHAR(20),\\N,0,1\n"
    ).encode("utf-8")
    parsed = parse_readonly_sql_csv(dba_csv, db_type="dm", filename="dm_export.csv")
    assert parsed.origin == "db"
    assert parsed.source_type == "dm"
    assert len(parsed.tables) == 1
    assert parsed.tables[0].row_count_est == 50000
    assert parsed.tables[0].fields[1].column_comment is None
    assert parsed.tables[0].fields[0].is_pk is True
