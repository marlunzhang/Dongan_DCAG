export type DbEngine = "mysql" | "postgres" | "oracle" | "sqlserver" | "dm" | "kingbase";
export type DbDialect = "mysql" | "postgres" | "oracle" | "sqlserver" | "dm" | "kingbase_pg" | "kingbase_oracle";
export type DdlDialect = "auto" | DbEngine;

export type SystemItem = {
  id: string;
  name: string;
  business_line: string | null;
  mlps_level: string | null;
  deploy_mode: string | null;
  network_zone: string | null;
  vendor: string | null;
  owner_dept: string | null;
  owner_person: string | null;
  notes: string | null;
  source_count: number;
  table_count: number;
  active_table_count: number;
  field_count: number;
  active_field_count: number;
  diff_counts: { matched: number; mismatch: number; db_only: number; dict_only: number };
};

export type DriverInfo = {
  db_type: DbEngine;
  label: string;
  driver_name: string;
  tier: "builtin" | "external";
  available: boolean;
  platform_note: string;
  install_hint: string;
  detail: string;
  oracle_thick_available: boolean;
};

export type DataSourceItem = {
  id: string;
  system_id: string;
  source_type: string;
  display_target: string | null;
  sampling_enabled: number;
  scanned_at: string | null;
  summary_json: Record<string, unknown>;
};

export type AssetTableItem = {
  table_uid: string;
  system_id: string;
  source_id: string | null;
  asset_kind: "table" | "view" | "file" | "api" | "derived";
  schema_name: string | null;
  table_name: string;
  table_comment: string | null;
  asset_desc: string | null;
  row_count_est: number | null;
  storage_location: string | null;
  dict_diff_status: "matched" | "mismatch" | "db_only" | "dict_only" | null;
  excluded: number;
  exclude_reason: string | null;
  field_count: number;
  active_field_count: number;
  tagged_field_count: number;
};

export type AssetFieldItem = {
  field_uid: string;
  table_uid: string;
  system_id: string;
  schema_name?: string | null;
  table_name?: string;
  column_name: string;
  column_comment: string | null;
  data_type: string | null;
  is_pk: number;
  nullable: number | null;
  sample_pattern_tags: string[];
  dict_diff_status: "matched" | "mismatch" | "db_only" | "dict_only" | null;
  dict_comment: string | null;
  db_comment: string | null;
  dict_data_type: string | null;
  db_data_type: string | null;
  excluded: number;
  exclude_reason: string | null;
};

export type ParseIssueItem = {
  index: number;
  line_start: number | null;
  line_end: number | null;
  statement_preview: string;
  error: string;
};

export type CollectResponse = {
  status: "ok" | "driver_missing";
  detail?: string;
  install_hint?: string;
  fallback_sql?: string;
  fallback_filename?: string;
  instructions?: string;
  driver_name?: string;
  result?: {
    source_type: string;
    origin: string;
    display_target: string;
    sampling_enabled?: boolean;
    summary: Record<string, unknown>;
    warnings: string[];
    issues: ParseIssueItem[];
  };
  reconcile?: {
    source_id: string;
    origin: string;
    reconciled: boolean;
    tables_total: number;
    fields_total: number;
    tables_created: number;
    tables_updated: number;
    fields_created: number;
    fields_updated: number;
    table_diffs: Record<string, number>;
    field_diffs: Record<string, number>;
    soft_excluded_tables: number;
    soft_excluded_fields: number;
  };
};

export type TabularInspect = {
  sheets: string[];
  active_sheet: string;
  header_row: number;
  headers: string[];
  preview_rows: string[][];
  total_rows: number;
  suggested_mapping: Record<string, string | null>;
  remembered_mapping: Record<string, string | null> | null;
  effective_mapping: Record<string, string | null>;
};

export type SqlBundle = {
  dialect: DbDialect;
  db_type: DbEngine;
  title: string;
  filename: string;
  sql: string;
  instructions: string;
  expected_columns: string[];
};

export const DIFF_LABELS: Record<string, string> = {
  matched: "一致",
  mismatch: "有差异",
  db_only: "仅实库",
  dict_only: "仅字典",
};

export const KIND_LABELS: Record<string, string> = {
  table: "数据表",
  view: "视图",
  file: "非结构化文件",
  api: "数据接口",
  derived: "衍生数据集",
};

export const DEFAULT_PORTS: Record<DbEngine, number> = {
  mysql: 3306,
  postgres: 5432,
  oracle: 1521,
  sqlserver: 1433,
  dm: 5236,
  kingbase: 54321,
};

export const DICT_MAPPING_LABELS: [string, string, boolean][] = [
  ["table_name", "表名（必填）", true],
  ["column_name", "字段名（必填）", true],
  ["schema_name", "库名 / Schema", false],
  ["table_comment", "表注释 / 中文名", false],
  ["data_type", "字段类型", false],
  ["column_comment", "字段注释 / 说明", false],
  ["is_pk", "是否主键", false],
  ["nullable", "是否可空", false],
  ["row_count_est", "估计行数 / 数据量", false],
  ["storage_location", "存储位置", false],
  ["update_freq", "更新频率", false],
  ["retention_period", "保存期限", false],
];

async function req(
  path: string,
  options: { method?: string; body?: unknown; collectOptions?: Record<string, unknown> } = {},
) {
  const headers = new Headers();
  const isFile = options.body instanceof File || options.body instanceof Blob;
  if (options.body !== undefined) {
    headers.set("Content-Type", isFile ? "application/octet-stream" : "application/json");
  }
  if (options.collectOptions) {
    headers.set("X-Collect-Options", encodeURIComponent(JSON.stringify(options.collectOptions)));
  }
  const response = await fetch("/api" + path, {
    method: options.method || (options.body === undefined ? "GET" : "POST"),
    headers,
    cache: "no-store",
    mode: "same-origin",
    redirect: "error",
    body: isFile ? (options.body as BodyInit) : options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(payload?.detail || "本机请求失败，请检查输入参数");
  }
  return response;
}

export async function collectApi<T>(
  path: string,
  options: { method?: string; body?: unknown; collectOptions?: Record<string, unknown> } = {},
): Promise<T> {
  const res = await req(path, options);
  return res.json();
}

export function downloadTextFile(filename: string, content: string, mime = "text/plain;charset=utf-8") {
  const url = URL.createObjectURL(new Blob([content], { type: mime }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}

export async function downloadUnstructuredTemplate() {
  const res = await req("/collect/unstructured-template");
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = "unstructured_assets_template.xlsx";
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}
