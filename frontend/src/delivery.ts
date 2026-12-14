export type ReviewFieldRow = {
  field_uid: string;
  table_uid: string;
  system_id: string;
  system_name: string;
  schema_name: string | null;
  table_name: string;
  table_comment: string | null;
  column_name: string;
  column_comment: string | null;
  data_type: string | null;
  sample_pattern_tags: string[];
  dict_diff_status: string | null;
  excluded: number;
  cat_l1: string | null;
  cat_l2: string | null;
  cat_l3: string | null;
  cat_code: string | null;
  is_pi: number;
  is_sensitive_pi: number;
  is_public_data: number;
  share_attr: string | null;
  open_attr: string | null;
  industry_level: string | null;
  gb_level: "core" | "important" | "general" | null;
  gb_sub_level: string | null;
  judge_source: string | null;
  confidence: number | null;
  rationale: string | null;
  review_status: "pending" | "confirmed" | "flagged" | "overridden";
  locked_by_human: number;
  reviewer: string | null;
  reviewed_at: string | null;
  remarks: string | null;
};

export type ReviewQueryPayload = {
  total: number;
  limit: number;
  offset: number;
  items: ReviewFieldRow[];
  facets: {
    active_total: number;
    pending_count: number;
    reviewed_count: number;
    flagged_count: number;
    low_conf_count: number;
    sensitive_pi_count: number;
    unclassified_count: number;
  };
};

export type QASamplePayload = {
  total_active_fields: number;
  sample_size: number;
  confirmed_in_sample: number;
  sample_progress_pct: number;
  important_candidates_total: number;
  important_candidates_resolved: number;
  important_progress_pct: number;
  seed: number;
  items: ReviewFieldRow[];
};

export type ConsistencyPayload = {
  overall: "pass" | "warn" | "fail";
  checks: {
    key: string;
    title: string;
    status: "pass" | "warn" | "fail";
    count: number;
    samples: Record<string, unknown>[];
  }[];
  dict_db_diffs: Record<string, number>;
};

export type DiffChangeItem = {
  change_id: string;
  sheet: string;
  row: number;
  op_type: "modified" | "added" | "excluded";
  matched_by: "uid" | "composite_key" | "new_row";
  uid: string | null;
  display_key: string;
  before: Record<string, unknown>;
  after: Record<string, unknown>;
};

export type DiffPreviewPayload = {
  filename: string;
  file_sha256: string;
  summary: {
    modified: number;
    added: number;
    excluded: number;
    conflicts: number;
    fallback_composite_matches: number;
  };
  changes: DiffChangeItem[];
  conflicts: { sheet: string; row: number; display_key: string; error: string }[];
};

export type MergePreviewPayload = {
  filename: string;
  manifest: {
    system_name: string;
    actor: string;
    exported_at: string;
    rule_pack_id: string | null;
    rule_pack_version: string | null;
    counts: Record<string, number>;
  };
  system_exists: boolean;
  target_system_id: string;
  rule_pack_match: boolean;
  local_rule_pack_sha256: string;
  incoming_rule_pack_sha256: string;
  rule_pack_diff: Record<string, string[]>;
  summary: {
    tables_add: number;
    tables_update: number;
    fields_add: number;
    fields_update: number;
    candidates_add: number;
    conflicts: number;
  };
  conflicts: {
    entity: string;
    uid: string;
    display_key: string;
    local: Record<string, unknown>;
    incoming: Record<string, unknown>;
  }[];
};

export type MergeLogItem = {
  id: string;
  op_type: string;
  source_file: string | null;
  rule_pack_hash: string | null;
  added_count: number;
  updated_count: number;
  conflict_count: number;
  applied_at: string | null;
  operator: string | null;
};

export type ExportTemplateItem = {
  template_id: string;
  name: string;
  description: string;
  source: string;
};

export type ExportHistoryItem = {
  filename: string;
  size_bytes: number;
  modified_at: string;
};

async function rawFetch(
  path: string,
  options: { method?: string; body?: unknown; headerName?: string; headerJson?: Record<string, unknown> } = {},
) {
  const headers = new Headers();
  const isBlob = options.body instanceof File || options.body instanceof Blob;
  if (options.body !== undefined) {
    headers.set("Content-Type", isBlob ? "application/octet-stream" : "application/json");
  }
  if (options.headerName && options.headerJson) {
    headers.set(options.headerName, encodeURIComponent(JSON.stringify(options.headerJson)));
  }
  const resp = await fetch("/api" + path, {
    method: options.method || (options.body === undefined ? "GET" : "POST"),
    headers,
    cache: "no-store",
    mode: "same-origin",
    redirect: "error",
    body: isBlob ? (options.body as BodyInit) : options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  if (!resp.ok) {
    const payload = await resp.json().catch(() => null);
    throw new Error(payload?.detail || "本机服务请求失败");
  }
  return resp;
}

export async function deliveryApi<T>(
  path: string,
  options: { method?: string; body?: unknown; headerName?: string; headerJson?: Record<string, unknown> } = {},
): Promise<T> {
  const resp = await rawFetch(path, options);
  return resp.json();
}

export async function downloadEndpoint(path: string, fallbackFilename: string) {
  const resp = await rawFetch(path);
  const cd = resp.headers.get("Content-Disposition") || "";
  const mUtf8 = cd.match(/filename\*=UTF-8''([^;]+)/i);
  const filename = mUtf8 ? decodeURIComponent(mUtf8[1]) : fallbackFilename;
  const url = URL.createObjectURL(await resp.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}
