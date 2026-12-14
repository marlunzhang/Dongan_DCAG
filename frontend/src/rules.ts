export type Source = "editor" | "excel" | "draft";
export type Tab = "tree" | "levels" | "clues" | "escalation" | "controls";
export type Meta = {
  pack_id: string; name: string; version: string; base_standards: string[];
  encoding_pattern: string; notes: string | null; source_packs: string[];
};
export type Summary = Meta & { source: "builtin" | "custom"; categories: number; levels: number };
export type Category = {
  code: string; l1: string; l2: string | null; l3: string | null; l4: string | null;
  default_industry_level: string; description: string; basis: string;
  default_flags: {
    is_pi: boolean; is_sensitive_pi: boolean; is_public_data: boolean;
    share_attr: string | null; open_attr: string | null;
  };
};
export type Clue = {
  cat_code: string; field_name_keywords: string[]; field_name_regex: string[];
  exclude_keywords: string[]; semantic_guide: string;
  sample_value_regex: { tag: string; pattern: string; threshold: number; checksum: string | null }[];
};
export type Level = { code: string; name: string; rank: number; impact: string; access: string };
export type Mapping = { gb_level: string; gb_sub_level: number | null; review_options: string[]; basis: string };
export type PublicTier = {
  tier: string; criteria: string; conditions: string; share_attr: string; open_attrs: string[]; basis: string;
};
export type Pack = {
  meta: Meta; taxonomy: Category[]; detection_clues: Clue[];
  grading_framework: {
    industry_levels: Level[]; gb_mapping: Record<string, Mapping>;
    floor_rules: { condition: string; min_level: string; basis: string }[];
    general_templates: { divisions: number; basis: string }[];
    public_attributes: PublicTier[];
  };
  escalation_and_important_rules: {
    scale_triggers: { condition: string; minimum: number; unit: string; description: string; basis: string }[];
    derived_rules: Record<string, string>;
    important_data_clues: {
      clause: string; source: string; description: string; keywords: string[];
      cat_codes: string[]; level_codes: string[]; basis: string;
    }[];
  };
  protection_controls: { level: string; stage: string; summary: string; basis: string }[];
};
export type Project = { project_id: string; name: string };
export type ProjectState = Project & { revision: string | null; pack: Pack | null };
export type Draft = {
  pack: Pack; issues: string[]; evidence: string[]; model_applied: boolean;
  gaps: Record<string, string[]>;
  preview: null | { mode: string; endpoint: string; model: string; example: unknown; batch_count: number; checksum: string };
};
export const GB = "gb_43697_general";
export const ZJ = "zj_public_db33t2351";
export const pathKeys = ["l1", "l2", "l3", "l4"] as const;
export const gbLabels: Record<string, string> = { general: "一般数据", important: "重要数据", core: "核心数据" };
export const list = (text: string) => text.split(/\r?\n/).map(t => t.trim()).filter(Boolean);
export const validCode = (code: string) => /^[\p{L}\p{N}][\p{L}\p{N}_.-]{0,63}$/u.test(code);
export const prefixOf = (pattern: string) => pattern.match(/^(.+?)-\{/)?.[1] ?? "";

// Prepare the whole set first so a collision can never leave a half-renamed tree.
export function renameCodes(pack: Pack, names: Map<string, string>) {
  const updated = (code: string) => names.get(code) ?? code;
  const codes = pack.taxonomy.map(node => updated(node.code));
  if (!codes.every(validCode)) throw new Error("编码限 1 至 64 位，以文字或数字开头，可含下划线、点和连字符");
  if (new Set(codes).size !== codes.length) throw new Error("编码与其他分类重复，请调整后重试");
  for (const node of pack.taxonomy) node.code = updated(node.code);
  for (const clue of pack.detection_clues) clue.cat_code = updated(clue.cat_code);
  for (const rule of pack.escalation_and_important_rules.important_data_clues) {
    rule.cat_codes = rule.cat_codes.map(updated);
  }
}

async function request(path: string, body?: unknown, confirmation?: string) {
  const headers = new Headers();
  const raw = body instanceof File;
  if (body !== undefined) headers.set("Content-Type", raw ? "application/octet-stream" : "application/json");
  if (confirmation) headers.set("X-Confirm-Preview", confirmation);
  const response = await fetch("/api" + path, {
    method: body === undefined ? "GET" : "POST", headers, cache: "no-store",
    mode: "same-origin", redirect: "error", body: raw ? body : JSON.stringify(body),
  });
  if (!response.ok) {
    const result = await response.json().catch(() => null);
    throw new Error(result?.detail || "本机服务暂时不可用，请稍后重试");
  }
  return response;
}

export async function api<T>(path: string, body?: unknown, confirmation?: string): Promise<T> {
  const response = await request(path, body, confirmation);
  return response.json();
}

export async function download(pack: Pack) {
  const response = await request("/rules/excel/export", pack);
  const url = URL.createObjectURL(await response.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = pack.meta.pack_id + ".xlsx";
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}
