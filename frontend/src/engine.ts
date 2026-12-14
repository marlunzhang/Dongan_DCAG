export type LLMMode = "local_ollama" | "remote_api" | "rules_only";
export type RunScope = "project" | "system" | "unclassified";

export type ProbeResult = {
  mode: LLMMode;
  available: boolean;
  endpoint: string;
  model: string;
  models: string[];
  model_present: boolean;
  detail: string;
};

export type EnginePreview = {
  mode: LLMMode;
  endpoint: string;
  model: string;
  batch_count: number;
  pending_items: number;
  system_prompt: string;
  example: Record<string, unknown>;
  checksum: string;
};

export type EngineRunSnapshot = {
  run_id: string;
  project_id: string;
  status: "queued" | "running" | "completed" | "cancelled" | "failed";
  started_at: string;
  finished_at: string | null;
  progress: {
    stage?: string;
    stage_label?: string;
    current?: number;
    total?: number;
    message?: string;
  };
  result: null | {
    status: string;
    scope: string;
    mode: string;
    stage1: { fields_matched: number; fieldless_matched: number };
    stage2: {
      batches_total: number;
      batches_completed: number;
      batches_failed: number;
      retries: number;
      fields_classified: number;
      fieldless_classified: number;
      unmatched: number;
    };
    stage3: {
      fields_evaluated: number;
      floor_upgrades: number;
      tables_aggregated: number;
      candidates_created: number;
      candidates_updated: number;
      locked_preserved: number;
    };
    locked_diffs: Record<string, unknown>[];
    warnings: string[];
    duration_ms: number;
  };
  error: string | null;
};

export type ClassifiedTable = {
  table_uid: string;
  system_id: string;
  system_name: string;
  asset_kind: string;
  schema_name: string | null;
  table_name: string;
  table_comment: string | null;
  asset_desc: string | null;
  row_count_est: number | null;
  cat_code: string | null;
  cat_l1: string | null;
  cat_l2: string | null;
  cat_l3: string | null;
  involved_cat_codes: string[];
  is_pi: number;
  is_sensitive_pi: number;
  auto_industry_level: string | null;
  auto_gb_level: "core" | "important" | "general" | null;
  override_industry_level: string | null;
  override_gb_level: "core" | "important" | "general" | null;
  override_reason: string | null;
  locked_by_human: number;
  judge_source: string | null;
  confidence: number | null;
  rationale: string | null;
  field_count: number;
  classified_count: number;
};

export type ClassifiedField = {
  field_uid: string;
  table_uid: string;
  column_name: string;
  column_comment: string | null;
  data_type: string | null;
  sample_pattern_tags: string[];
  cat_code: string | null;
  cat_l1: string | null;
  cat_l2: string | null;
  cat_l3: string | null;
  is_pi: number;
  is_sensitive_pi: number;
  industry_level: string | null;
  gb_level: "core" | "important" | "general" | null;
  gb_sub_level: string | null;
  judge_source: string | null;
  confidence: number | null;
  rationale: string | null;
  review_status: string;
  locked_by_human: number;
  excluded: number;
};

export type CandidateItem = {
  id: string;
  system_id: string;
  system_name: string;
  scope_type: "table" | "field_group" | "system_dataset";
  ref_uids: string[];
  data_name: string | null;
  trigger_source: string | null;
  matched_clauses: string[];
  scale_desc: string | null;
  impact_analysis: string | null;
  suggested_level: "important" | "core" | null;
  conclusion: "pending" | "confirmed_important" | "confirmed_core" | "excluded";
  conclusion_reason: string | null;
  reviewer: string | null;
  reviewed_at: string | null;
};

export type EngineResultsPayload = {
  summary: {
    total_fields: number;
    classified_fields: number;
    by_rule: number;
    by_sample: number;
    by_llm: number;
    by_manual: number;
    locked_fields: number;
    pi_fields: number;
    sensitive_pi_fields: number;
    gb_core: number;
    gb_important: number;
    gb_general: number;
  };
  tables: ClassifiedTable[];
  candidates: CandidateItem[];
};

export const GB_BADGE_LABELS: Record<string, string> = {
  core: "核心数据",
  important: "重要数据",
  general: "一般数据",
};

export const SOURCE_LABELS: Record<string, string> = {
  rule: "规则初筛",
  sample: "抽样特征",
  llm: "LLM语义",
  manual: "人工锁定",
  excel_import: "Excel回导",
};

export const CONCLUSION_LABELS: Record<string, string> = {
  pending: "待人工核定",
  confirmed_important: "已确认为重要数据",
  confirmed_core: "已确认为核心数据",
  excluded: "已排除",
};

export async function engineApi<T>(path: string, body?: unknown): Promise<T> {
  const headers = new Headers();
  if (body !== undefined) headers.set("Content-Type", "application/json");
  const resp = await fetch("/api" + path, {
    method: body === undefined ? "GET" : "POST",
    headers,
    cache: "no-store",
    mode: "same-origin",
    redirect: "error",
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const payload = await resp.json().catch(() => null);
    throw new Error(payload?.detail || "引擎请求失败，请检查项目规则与配置");
  }
  return resp.json();
}
