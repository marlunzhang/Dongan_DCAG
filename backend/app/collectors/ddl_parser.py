"""Multi-dialect DDL parser using sqlglot with isolated malformed-statement quarantine."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from app.collectors.base import (
    CollectedField,
    CollectedTable,
    CollectionResult,
    OriginKind,
    ParseIssue,
    decode_text_bytes,
    normalize_identifier,
    sanitize_filename_target,
)

DdlDialect = Literal["auto", "mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase"]

_DIALECT_CHAIN: dict[str, tuple[str, ...]] = {
    "mysql": ("mysql",),
    "postgres": ("postgres",),
    "oracle": ("oracle",),
    "sqlserver": ("tsql",),
    "dm": ("oracle", "postgres"),
    "kingbase": ("postgres", "oracle"),
}

_DM_STORAGE_RE = re.compile(r"\bSTORAGE\s*\([^)]*\)", re.IGNORECASE)
_DM_CLUSTER_PK_RE = re.compile(r"\b(?:NOT\s+)?CLUSTER\s+PRIMARY\s+KEY\b", re.IGNORECASE)
_DM_IDENTITY_RE = re.compile(r"\bIDENTITY\s*\(\s*\d+\s*,\s*\d+\s*\)", re.IGNORECASE)
_ORACLE_STORAGE_TAIL_RE = re.compile(
    r"\b(?:PCTFREE|PCTUSED|INITRANS|MAXTRANS|TABLESPACE|LOGGING|NOLOGGING|NOCOMPRESS|COMPRESS)\b[\s\S]*$",
    re.IGNORECASE,
)
_TSQL_EXTPROP_RE = re.compile(
    r"(?:EXEC(?:UTE)?\s+)?(?:sys\.)?sp_addextendedproperty\b"
    r"[\s\S]*?@?name\s*=\s*N?'MS_Description'\s*,\s*"
    r"@?value\s*=\s*N?'((?:''|[^'])*)'\s*,"
    r"[\s\S]*?@?level0type\s*=\s*N?'SCHEMA'\s*,\s*@?level0name\s*=\s*N?'((?:''|[^'])*)'\s*,"
    r"[\s\S]*?@?level1type\s*=\s*N?'(?:TABLE|VIEW)'\s*,\s*@?level1name\s*=\s*N?'((?:''|[^'])*)'"
    r"(?:[\s\S]*?@?level2type\s*=\s*N?'COLUMN'\s*,\s*@?level2name\s*=\s*N?'((?:''|[^'])*)')?",
    re.IGNORECASE,
)
_TSQL_EXTPROP_POS_RE = re.compile(
    r"(?:EXEC(?:UTE)?\s+)?(?:sys\.)?sp_addextendedproperty\s+"
    r"N?'MS_Description'\s*,\s*N?'((?:''|[^'])*)'\s*,"
    r"\s*N?'SCHEMA'\s*,\s*N?'((?:''|[^'])*)'\s*,"
    r"\s*N?'(?:TABLE|VIEW)'\s*,\s*N?'((?:''|[^'])*)'"
    r"(?:\s*,\s*N?'COLUMN'\s*,\s*N?'((?:''|[^'])*)')?",
    re.IGNORECASE,
)
_COMMENT_ON_RE = re.compile(
    r"^\s*COMMENT\s+ON\s+(TABLE|COLUMN)\s+([^\s]+)\s+IS\s+N?'((?:''|[^'])*)'\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DDL_START_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+|GLOBAL\s+TEMPORARY\s+)?"
    r"(?:TABLE|VIEW)|COMMENT\s+ON\s+(?:TABLE|COLUMN)|ALTER\s+TABLE)\b",
    re.IGNORECASE,
)
_SKIP_START_RE = re.compile(
    r"^\s*(?:USE|SET|DROP|TRUNCATE|CREATE\s+(?:UNIQUE\s+)?(?:INDEX|SCHEMA|DATABASE|USER|ROLE|SEQUENCE|TRIGGER|FUNCTION|PROCEDURE)"
    r"|GRANT|REVOKE|INSERT|UPDATE|DELETE|BEGIN|COMMIT|ROLLBACK|START\s+TRANSACTION|LOCK|UNLOCK|DELIMITER|SHOW|ANALYZE)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _StatementChunk:
    index: int
    sql: str
    line_start: int
    line_end: int


def detect_ddl_dialect(sql_text: str) -> str:
    """Heuristically choose the primary sqlglot dialect for an uploaded DDL file."""
    sample = sql_text[:32768]
    if re.search(r"`[^`]+`|\bENGINE\s*=|\bAUTO_INCREMENT\b", sample, re.IGNORECASE):
        return "mysql"
    if re.search(r"\[dbo\]|\bNVARCHAR\b|\bsp_addextendedproperty\b|^\s*GO\s*$", sample, re.IGNORECASE | re.MULTILINE):
        return "sqlserver"
    if re.search(r"\bSTORAGE\s*\(\s*ON\b|\bCLUSTERBTR\b|\bNOT\s+CLUSTER\s+PRIMARY\s+KEY\b", sample, re.IGNORECASE):
        return "dm"
    if re.search(r"\bVARCHAR2\b|\bNUMBER\s*\(|\bNVARCHAR2\b|\bTABLESPACE\b", sample, re.IGNORECASE):
        return "oracle"
    if re.search(r"::[a-z_]+|\bBIGSERIAL\b|\bSERIAL\b|\bTIMESTAMPTZ\b|\bWITHOUT\s+TIME\s+ZONE\b", sample, re.IGNORECASE):
        return "postgres"
    return "mysql"


def split_sql_statements(sql_text: str) -> list[_StatementChunk]:
    """Split SQL text into statements while tracking 1-based line ranges and respecting quotes/comments."""
    text = sql_text.replace("\r\n", "\n").replace("\r", "\n")
    chunks: list[_StatementChunk] = []
    buf: list[str] = []
    stmt_start_line: int | None = None
    last_code_line = 1
    line = 1
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: str | None = None

    def flush(end_line: int) -> None:
        nonlocal buf, stmt_start_line
        raw = "".join(buf).strip()
        buf = []
        start = stmt_start_line or end_line
        stmt_start_line = None
        if raw:
            chunks.append(_StatementChunk(len(chunks) + 1, raw, start, max(start, end_line)))

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                if buf:
                    buf.append(ch)
                line += 1
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                if ch == "\n":
                    if buf:
                        buf.append(ch)
                    line += 1
                i += 1
            continue

        if dollar_tag is not None:
            if text.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                last_code_line = line
                continue
            buf.append(ch)
            if ch == "\n":
                line += 1
            else:
                last_code_line = line
            i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "\\" and nxt:
                buf.append(nxt)
                if nxt == "\n":
                    line += 1
                i += 2
                continue
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            if ch == "\n":
                line += 1
            else:
                last_code_line = line
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            if ch == "\n":
                line += 1
            else:
                last_code_line = line
            i += 1
            continue

        if in_backtick:
            buf.append(ch)
            if ch == "`":
                in_backtick = False
            if ch == "\n":
                line += 1
            else:
                last_code_line = line
            i += 1
            continue

        # Line / block comments outside quotes
        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "#" and (i == 0 or text[i - 1] in "\n\t "):
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue

        # Standalone T-SQL GO batch separator
        if (i == 0 or text[i - 1] == "\n"):
            go_match = re.match(r"[ \t]*GO[ \t]*(?:\n|$)", text[i:], re.IGNORECASE)
            if go_match:
                flush(last_code_line)
                matched = go_match.group(0)
                if matched.endswith("\n"):
                    line += 1
                i += len(matched)
                continue

        # Dollar-quoted string (PostgreSQL)
        if ch == "$":
            m = re.match(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$", text[i:])
            if m:
                if stmt_start_line is None:
                    stmt_start_line = line
                dollar_tag = m.group(0)
                buf.append(dollar_tag)
                i += len(dollar_tag)
                last_code_line = line
                continue

        if ch == ";":
            flush(last_code_line)
            i += 1
            continue

        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_backtick = True

        if not ch.isspace():
            if stmt_start_line is None:
                stmt_start_line = line
            last_code_line = line
            buf.append(ch)
        else:
            if buf:
                buf.append(ch)
            if ch == "\n":
                line += 1
        i += 1

    flush(last_code_line)
    return chunks


def _preprocess_dialect_sql(sql: str, dialect: str) -> str:
    cleaned = sql
    if dialect == "dm":
        cleaned = _DM_STORAGE_RE.sub("", cleaned)
        cleaned = _DM_CLUSTER_PK_RE.sub("PRIMARY KEY", cleaned)
        cleaned = _DM_IDENTITY_RE.sub("", cleaned)
    if dialect in ("oracle", "dm"):
        # Strip trailing Oracle physical storage attributes outside the closing paren of CREATE TABLE.
        last_paren = cleaned.rfind(")")
        if last_paren != -1:
            tail = cleaned[last_paren + 1 :]
            cleaned = cleaned[: last_paren + 1] + _ORACLE_STORAGE_TAIL_RE.sub("", tail)
    return cleaned.strip()


def _unquote(ident: str | None) -> str | None:
    if ident is None:
        return None
    text = ident.strip()
    if len(text) >= 2 and (
        (text[0] == '"' and text[-1] == '"')
        or (text[0] == "`" and text[-1] == "`")
        or (text[0] == "[" and text[-1] == "]")
    ):
        text = text[1:-1]
    return text.strip() or None


def _preview(sql: str) -> str:
    compact = re.sub(r"\s+", " ", sql).strip()
    return compact[:240] + ("…" if len(compact) > 240 else "")


def _parse_single_ast(sql: str, dialect: str) -> tuple[exp.Expression | None, str, str | None]:
    chain = _DIALECT_CHAIN.get(dialect, ("mysql",))
    last_error: str | None = None
    for target in chain:
        candidate = _preprocess_dialect_sql(sql, dialect)
        try:
            ast = sqlglot.parse_one(candidate, read=target)
            if ast is not None and not isinstance(ast, exp.Command):
                return ast, target, None
            last_error = "语句语法未能完整解析，可能存在非标准方言扩展或括号错误"
        except ParseError as exc:
            last_error = str(exc).splitlines()[0][:240]
        except Exception as exc:  # pragma: no cover - defensive guard for third-party parser bugs
            last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
    return None, chain[0], last_error or "SQL 解析失败"


def _extract_table_comment(create_expr: exp.Create) -> str | None:
    props = create_expr.args.get("properties")
    if isinstance(props, exp.Properties):
        for prop in props.expressions:
            if isinstance(prop, exp.SchemaCommentProperty):
                val = prop.this
                if isinstance(val, exp.Literal):
                    return str(val.this).strip() or None
                if val is not None:
                    return val.name.strip() or None
    return None


def _extract_primary_keys(schema_expr: exp.Schema) -> set[str]:
    pk_cols: set[str] = set()
    for item in schema_expr.expressions:
        if isinstance(item, exp.PrimaryKey):
            for col in item.expressions:
                name = _extract_pk_col_name(col)
                if name:
                    pk_cols.add(normalize_identifier(name))
        elif isinstance(item, exp.Constraint):
            for sub in item.expressions:
                if isinstance(sub, exp.PrimaryKey):
                    for col in sub.expressions:
                        name = _extract_pk_col_name(col)
                        if name:
                            pk_cols.add(normalize_identifier(name))
    return pk_cols


def _extract_pk_col_name(node: exp.Expression) -> str | None:
    if isinstance(node, exp.Ordered):
        node = node.this
    if isinstance(node, exp.Column):
        return _unquote(node.name)
    if isinstance(node, exp.Identifier):
        return _unquote(node.name)
    return _unquote(node.name) if getattr(node, "name", None) else None


def _extract_create_table(create_expr: exp.Create, sqlglot_dialect: str) -> CollectedTable | None:
    target = create_expr.this
    schema_expr: exp.Schema | None = None
    table_expr: exp.Table | None = None
    if isinstance(target, exp.Schema):
        schema_expr = target
        table_expr = target.this if isinstance(target.this, exp.Table) else None
    elif isinstance(target, exp.Table):
        table_expr = target

    if table_expr is None or not table_expr.name:
        return None

    schema_name = _unquote(table_expr.db) if table_expr.db else None
    table_name = _unquote(table_expr.name)
    if not table_name:
        return None

    kind = (create_expr.args.get("kind") or "TABLE").upper()
    asset_kind = "view" if "VIEW" in kind else "table"
    table_comment = _extract_table_comment(create_expr)

    fields: list[CollectedField] = []
    if schema_expr is not None:
        pk_set = _extract_primary_keys(schema_expr)
        for item in schema_expr.expressions:
            if not isinstance(item, exp.ColumnDef):
                continue
            col_name = _unquote(item.name)
            if not col_name:
                continue
            kind_node = item.args.get("kind")
            data_type = kind_node.sql(dialect=sqlglot_dialect) if kind_node is not None else None
            col_comment: str | None = None
            is_pk = normalize_identifier(col_name) in pk_set
            nullable: bool | None = None
            for constraint in item.args.get("constraints") or []:
                c_kind = constraint.kind if isinstance(constraint, exp.ColumnConstraint) else constraint
                if isinstance(c_kind, exp.CommentColumnConstraint):
                    val = c_kind.this
                    if isinstance(val, exp.Literal):
                        col_comment = str(val.this).strip() or None
                    elif val is not None:
                        col_comment = val.name.strip() or None
                elif isinstance(c_kind, exp.PrimaryKeyColumnConstraint):
                    is_pk = True
                    nullable = False
                elif isinstance(c_kind, exp.NotNullColumnConstraint):
                    allow_null = bool(c_kind.args.get("allow_null"))
                    nullable = True if allow_null else False
            if is_pk:
                nullable = False
            fields.append(
                CollectedField(
                    column_name=col_name,
                    data_type=data_type,
                    column_comment=col_comment,
                    is_pk=is_pk,
                    nullable=nullable,
                )
            )
    elif asset_kind == "view":
        select_expr = create_expr.expression
        if isinstance(select_expr, exp.Select):
            for proj in select_expr.expressions:
                if isinstance(proj, exp.Star):
                    continue
                alias = _unquote(proj.alias_or_name)
                if alias:
                    fields.append(CollectedField(column_name=alias))

    return CollectedTable(
        schema_name=schema_name,
        table_name=table_name,
        asset_kind=asset_kind,
        table_comment=table_comment,
        fields=fields,
    )


def _split_qualified_name(raw_name: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in raw_name.strip():
        if quote:
            if (quote == "[" and ch == "]") or ch == quote:
                quote = None
            else:
                buf.append(ch)
        else:
            if ch in ('"', "`", "["):
                quote = ch
            elif ch == ".":
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _extract_comment_on(sql: str) -> tuple[str, list[str], str] | None:
    m = _COMMENT_ON_RE.match(sql.strip())
    if not m:
        return None
    kind = m.group(1).upper()
    parts = _split_qualified_name(m.group(2))
    text = m.group(3).replace("''", "'").strip()
    if not parts:
        return None
    return kind, parts, text


def _extract_tsql_extended_property(sql: str) -> tuple[str, str, str | None, str] | None:
    for pattern in (_TSQL_EXTPROP_RE, _TSQL_EXTPROP_POS_RE):
        m = pattern.search(sql)
        if m:
            comment = m.group(1).replace("''", "'").strip()
            schema = m.group(2).replace("''", "'").strip()
            table = m.group(3).replace("''", "'").strip()
            column = m.group(4).replace("''", "'").strip() if m.group(4) else None
            return schema, table, column, comment
    return None


def _extract_alter_pks(alter_expr: exp.Alter) -> tuple[str | None, str, list[str]] | None:
    target = alter_expr.this
    if not isinstance(target, exp.Table) or not target.name:
        return None
    schema_name = _unquote(target.db) if target.db else None
    table_name = _unquote(target.name)
    if not table_name:
        return None
    pk_cols: list[str] = []
    for action in alter_expr.args.get("actions") or []:
        for pk in action.find_all(exp.PrimaryKey):
            for col in pk.expressions:
                name = _extract_pk_col_name(col)
                if name:
                    pk_cols.append(name)
    return (schema_name, table_name, pk_cols) if pk_cols else None


def parse_ddl(
    content: str | bytes,
    *,
    dialect: DdlDialect = "auto",
    origin: OriginKind = "dict",
    filename: str | None = None,
) -> CollectionResult:
    """Parse multi-dialect DDL SQL into standardized assets, quarantining broken statements."""
    sql_text = decode_text_bytes(content) if isinstance(content, (bytes, bytearray)) else content
    if not sql_text or not sql_text.strip():
        raise ValueError("DDL 文件内容为空")

    resolved_dialect = detect_ddl_dialect(sql_text) if dialect == "auto" else dialect
    chunks = split_sql_statements(sql_text)

    tables_by_key: dict[tuple[str, str], CollectedTable] = {}
    table_order: list[tuple[str, str]] = []
    pending_table_comments: list[tuple[str | None, str, str]] = []
    pending_col_comments: list[tuple[str | None, str, str, str]] = []
    pending_pks: list[tuple[str | None, str, list[str]]] = []
    issues: list[ParseIssue] = []
    skipped = 0

    for chunk in chunks:
        raw = chunk.sql
        # Fast-path T-SQL extended properties before general skip/parse
        if "sp_addextendedproperty" in raw.casefold():
            ext = _extract_tsql_extended_property(raw)
            if ext:
                sc, tb, col, cmt = ext
                if col:
                    pending_col_comments.append((sc, tb, col, cmt))
                else:
                    pending_table_comments.append((sc, tb, cmt))
                continue

        # Fast-path COMMENT ON TABLE / COLUMN (handles Oracle/PG/DM/Kingbase reliably)
        if re.match(r"^\s*COMMENT\s+ON\b", raw, re.IGNORECASE):
            parsed_comment = _extract_comment_on(raw)
            if parsed_comment:
                kind, parts, text = parsed_comment
                if kind == "TABLE" and len(parts) in (1, 2):
                    sc = parts[0] if len(parts) == 2 else None
                    tb = parts[-1]
                    pending_table_comments.append((sc, tb, text))
                    continue
                if kind == "COLUMN" and len(parts) in (2, 3):
                    sc = parts[0] if len(parts) == 3 else None
                    tb, col = parts[-2], parts[-1]
                    pending_col_comments.append((sc, tb, col, text))
                    continue
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=chunk.line_start,
                    line_end=chunk.line_end,
                    statement_preview=_preview(raw),
                    error="COMMENT ON 注释语句格式无法解析，已隔离跳过",
                )
            )
            continue

        if _SKIP_START_RE.match(raw):
            skipped += 1
            continue

        if not _DDL_START_RE.match(raw):
            skipped += 1
            continue

        ast, used_dialect, err = _parse_single_ast(raw, resolved_dialect)
        if ast is None:
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=chunk.line_start,
                    line_end=chunk.line_end,
                    statement_preview=_preview(raw),
                    error=f"建表语句解析失败：{err}",
                )
            )
            continue

        if isinstance(ast, exp.Create):
            table = _extract_create_table(ast, used_dialect)
            if table is None or (table.asset_kind == "table" and not table.fields):
                issues.append(
                    ParseIssue(
                        index=len(issues) + 1,
                        line_start=chunk.line_start,
                        line_end=chunk.line_end,
                        statement_preview=_preview(raw),
                        error="CREATE TABLE 未解析出有效表名或字段定义，已隔离至异常队列",
                    )
                )
                continue
            key = (normalize_identifier(table.schema_name), normalize_identifier(table.table_name))
            if key not in tables_by_key:
                table_order.append(key)
            tables_by_key[key] = table
        elif isinstance(ast, exp.Alter):
            pk_info = _extract_alter_pks(ast)
            if pk_info:
                pending_pks.append(pk_info)
            else:
                skipped += 1
        else:
            skipped += 1

    # Post-pass: resolve pending comments and ALTER TABLE PRIMARY KEYs
    def _find_table(schema: str | None, table_name: str) -> CollectedTable | None:
        exact = (normalize_identifier(schema), normalize_identifier(table_name))
        if exact in tables_by_key:
            return tables_by_key[exact]
        if not exact[0]:
            matches = [t for (sc, tb), t in tables_by_key.items() if tb == exact[1]]
            if len(matches) == 1:
                return matches[0]
        return None

    for sc, tb, cmt in pending_table_comments:
        target_tbl = _find_table(sc, tb)
        if target_tbl and cmt:
            target_tbl.table_comment = cmt

    for sc, tb, col, cmt in pending_col_comments:
        target_tbl = _find_table(sc, tb)
        if target_tbl and cmt:
            col_key = normalize_identifier(col)
            for field in target_tbl.fields:
                if normalize_identifier(field.column_name) == col_key:
                    field.column_comment = cmt
                    break

    for sc, tb, pk_cols in pending_pks:
        target_tbl = _find_table(sc, tb)
        if target_tbl:
            pk_keys = {normalize_identifier(c) for c in pk_cols}
            for field in target_tbl.fields:
                if normalize_identifier(field.column_name) in pk_keys:
                    field.is_pk = True
                    field.nullable = False

    tables = [tables_by_key[k] for k in table_order]
    field_count = sum(len(t.fields) for t in tables)
    return CollectionResult(
        source_type="ddl",
        origin=origin,
        display_target=sanitize_filename_target(filename, "schema.sql"),
        sampling_enabled=False,
        tables=tables,
        issues=issues,
        warnings=[f"共隔离 {len(issues)} 条异常建表/注释语句，其余表已正常导入"] if issues else [],
        summary={
            "dialect": resolved_dialect,
            "requested_dialect": dialect,
            "table_count": len(tables),
            "field_count": field_count,
            "issue_count": len(issues),
            "skipped_statements": skipped,
        },
    )
