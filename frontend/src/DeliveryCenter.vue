<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import Icon from "./Icon.vue";
import type { ProjectState } from "./rules";
import { collectApi, type SystemItem } from "./collect";
import {
  deliveryApi,
  downloadEndpoint,
  type ConsistencyPayload,
  type ExportHistoryItem,
  type ExportTemplateItem,
  type MergeLogItem,
  type MergePreviewPayload,
} from "./delivery";

const props = defineProps<{ project?: ProjectState; actor: string }>();
const emit = defineEmits<{ (e: "open-project"): void; (e: "notify", text: string): void }>();

type SubTab = "exports" | "merge" | "qa";
const subTab = ref<SubTab>("exports");
const busy = ref(false);
const errorText = ref("");

const systems = ref<SystemItem[]>([]);
const templates = ref<ExportTemplateItem[]>([]);
const history = ref<ExportHistoryItem[]>([]);
const mergeLogs = ref<MergeLogItem[]>([]);
const consistency = ref<ConsistencyPayload | null>(null);

// Export options
const expSystemId = ref("");
const expTemplateId = ref("general_gov_23");
const includePending = ref(false);
const reportPreview = ref("");

// Merge state
const exportSysId = ref("");
const packFile = ref<File>();
const mergePreview = ref<MergePreviewPayload | null>(null);
const ruleStrategy = ref<"exact" | "remap" | "keep_pending">("exact");
const conflictChoices = ref<Record<string, "keep_local" | "take_incoming">>({});

const pid = () => encodeURIComponent(props.project!.project_id);

async function run(action: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  errorText.value = "";
  try {
    await action();
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : "操作失败";
  } finally {
    busy.value = false;
  }
}

async function loadAll() {
  if (!props.project) {
    systems.value = [];
    return;
  }
  const [sys, tpls, hist, logs, cons] = await Promise.all([
    collectApi<SystemItem[]>(`/projects/${pid()}/systems`),
    deliveryApi<ExportTemplateItem[]>(`/projects/${pid()}/exports/templates`),
    deliveryApi<ExportHistoryItem[]>(`/projects/${pid()}/exports/history`),
    deliveryApi<MergeLogItem[]>(`/projects/${pid()}/merge/logs`),
    deliveryApi<ConsistencyPayload>(`/projects/${pid()}/review/consistency`),
  ]);
  systems.value = sys;
  templates.value = tpls;
  history.value = hist;
  mergeLogs.value = logs;
  consistency.value = cons;
  if (!exportSysId.value && sys.length) exportSysId.value = sys[0].id;
}

function scopeQuery(extra: Record<string, string> = {}) {
  const q = new URLSearchParams(extra);
  if (expSystemId.value) q.set("system_id", expSystemId.value);
  return q.toString() ? `?${q}` : "";
}

async function doExport(kind: "inventory" | "catalog" | "protection_xlsx" | "protection_md" | "report_docx" | "report_md") {
  if (!props.project) return;
  if (kind === "inventory") {
    await downloadEndpoint(`/projects/${pid()}/exports/inventory${scopeQuery({ template_id: expTemplateId.value })}`, "数据分类分级清单.xlsx");
  } else if (kind === "catalog") {
    await downloadEndpoint(`/projects/${pid()}/exports/important-catalog${scopeQuery({ include_pending: String(includePending.value) })}`, "重要数据和核心数据目录.xlsx");
  } else if (kind === "protection_xlsx") {
    await downloadEndpoint(`/projects/${pid()}/exports/protection-list${scopeQuery({ fmt: "xlsx" })}`, "分级保护措施建议清单.xlsx");
  } else if (kind === "protection_md") {
    await downloadEndpoint(`/projects/${pid()}/exports/protection-list${scopeQuery({ fmt: "md" })}`, "分级保护措施建议清单.md");
  } else if (kind === "report_docx") {
    await downloadEndpoint(`/projects/${pid()}/exports/report${scopeQuery({ fmt: "docx" })}`, "数据分类分级报告初稿.docx");
  } else {
    await downloadEndpoint(`/projects/${pid()}/exports/report${scopeQuery({ fmt: "md" })}`, "数据分类分级报告初稿.md");
  }
  emit("notify", "交付物已生成下载并归档至项目 exports/ 目录");
  history.value = await deliveryApi<ExportHistoryItem[]>(`/projects/${pid()}/exports/history`);
}

async function loadReportPreview() {
  if (!props.project) return;
  const res = await deliveryApi<{ markdown: string }>(`/projects/${pid()}/exports/report-preview${scopeQuery()}`);
  reportPreview.value = res.markdown;
}

async function exportDcpack() {
  if (!props.project || !exportSysId.value) return;
  const qs = `?actor=${encodeURIComponent(props.actor || "本机操作员")}`;
  await downloadEndpoint(`/projects/${pid()}/merge/export/${encodeURIComponent(exportSysId.value)}${qs}`, "system.dcpack.zip");
  emit("notify", "已导出单系统离线包 .dcpack.zip（含规则包 SHA-256 与留痕）");
}

async function onPickDcpack(ev: Event) {
  const f = (ev.target as HTMLInputElement).files?.[0];
  if (!f || !props.project) return;
  packFile.value = f;
  await run(async () => {
    const res = await deliveryApi<MergePreviewPayload>(
      `/projects/${pid()}/merge/preview?filename=${encodeURIComponent(f.name)}`,
      { body: f }
    );
    mergePreview.value = res;
    ruleStrategy.value = res.rule_pack_match ? "exact" : "remap";
    const defaults: Record<string, "keep_local" | "take_incoming"> = {};
    for (const c of res.conflicts) defaults[c.uid] = "keep_local";
    conflictChoices.value = defaults;
  });
}

async function applyMerge() {
  if (!props.project || !packFile.value || !mergePreview.value) return;
  const res = await deliveryApi<{ system_name: string; added_count: number; updated_count: number; conflict_count: number }>(
    `/projects/${pid()}/merge/apply?filename=${encodeURIComponent(packFile.value.name)}`,
    {
      body: packFile.value,
      headerName: "X-Merge-Options",
      headerJson: {
        actor: props.actor || "本机操作员",
        filename: packFile.value.name,
        rule_strategy: ruleStrategy.value,
        conflict_resolutions: conflictChoices.value,
      },
    }
  );
  mergePreview.value = null;
  packFile.value = undefined;
  emit("notify", `系统「${res.system_name}」合并完成：新增 ${res.added_count}、更新 ${res.updated_count}、冲突处理 ${res.conflict_count}`);
  await loadAll();
}

watch(() => props.project?.project_id, () => run(loadAll));
onMounted(() => run(loadAll));
</script>

<template>
  <main class="workspace full-stage" :aria-busy="busy">
    <section class="stage" style="grid-column:1/-1">
      <div class="inline notice error" v-if="errorText" role="alert">
        <Icon name="info" /><span>{{ errorText }}</span>
        <button class="link" @click="errorText = ''"><Icon name="close" /></button>
      </div>

      <div v-if="!project" class="panel empty" style="align-items:center;justify-content:center;gap:14px;padding:60px 24px">
        <Icon name="send" style="width:36px;height:36px;color:var(--teal)" />
        <h2>打开项目后进入多系统合并与交付中心</h2>
        <button class="primary" @click="emit('open-project')">打开或新建项目</button>
      </div>

      <template v-else>
        <div class="stage-head">
          <div class="heading-line">
            <div class="node-title">
              <h1>合并与交付中心</h1>
              <span v-if="consistency" class="pill" :class="{ pending: consistency.overall !== 'pass' }">
                质控自检：{{ consistency.overall === "pass" ? "全部通过" : consistency.overall === "warn" ? "有提示项" : "存在待整改项" }}
              </span>
            </div>
            <div class="inline tools">
              <select v-model="expSystemId" class="fit">
                <option value="">交付范围：全项目汇总</option>
                <option v-for="s in systems" :key="s.id" :value="s.id">单系统：{{ s.name }}</option>
              </select>
            </div>
          </div>
        </div>

        <div class="panel" :inert="busy">
          <nav class="tabs" aria-label="交付中心功能">
            <button :class="{ selected: subTab === 'exports' }" @click="subTab = 'exports'">4 类标准交付物</button>
            <button :class="{ selected: subTab === 'merge' }" @click="subTab = 'merge'">多系统离线包合并 (.dcpack.zip)</button>
            <button :class="{ selected: subTab === 'qa' }" @click="subTab = 'qa'">交付前质控自检</button>
          </nav>

          <!-- Tab 1: 4 Core Deliverables -->
          <div v-if="subTab === 'exports'" class="scroll-page stack">
            <div v-if="!project.pack" class="review-banner">当前项目尚未发布规则包，请先在「规则定制」发布规则后再导出交付物。</div>
            <div v-else class="grid two">
              <div class="inset stack" style="gap:10px">
                <h3>1. 《数据分类分级清单》（Excel · 三 Sheet 单向渲染）</h3>
                <p class="quiet">自动输出「汇总统计」「表/数据集级清单」「字段级明细清单」三张表，支持电信 18 列、通用政务 23 列及项目自定义 YAML/XLSX 模板。</p>
                <label>选择清单模板
                  <select v-model="expTemplateId">
                    <option v-for="t in templates" :key="t.template_id" :value="t.template_id">{{ t.name }} ({{ t.source === "project" ? "自定义" : "内置" }})</option>
                  </select>
                </label>
                <div class="inline"><button class="primary" :disabled="busy" @click="run(() => doExport('inventory'))"><Icon name="download" />导出分类分级清单 (.xlsx)</button></div>
              </div>

              <div class="inset stack" style="gap:10px">
                <h3>2. 《重要数据和核心数据目录》（Excel）</h3>
                <p class="quiet">直接与重要数据专项研判台和清单双向真源一致，含触发条款、规模/精度/深度说明、影响分析与复核留痕。</p>
                <label class="check"><input type="checkbox" v-model="includePending" />同时包含“待人工核定”的候选条目（默认仅导出已确认项）</label>
                <div class="inline"><button class="primary" :disabled="busy" @click="run(() => doExport('catalog'))"><Icon name="download" />导出重要数据目录 (.xlsx)</button></div>
              </div>

              <div class="inset stack" style="gap:10px">
                <h3>3. 《分级保护措施建议清单》（Excel / Markdown）</h3>
                <p class="quiet">按项目实际命中的数据级别自动提取规则包全生命周期管控要求，附命中系统、表与字段数量，直接用于整改对齐。</p>
                <div class="inline">
                  <button class="primary" :disabled="busy" @click="run(() => doExport('protection_xlsx'))"><Icon name="download" />导出 Excel</button>
                  <button :disabled="busy" @click="run(() => doExport('protection_md'))"><Icon name="download" />导出 Markdown</button>
                </div>
              </div>

              <div class="inset stack" style="gap:10px">
                <h3>4. 《数据分类分级报告（初稿）》（Word / Markdown）</h3>
                <p class="quiet">按 10 章标准提纲自动填入全口径统计与分布表，访谈段标 `[待人工补充：...]`；Word 套用可替换样式母版 `report_master.docx`。</p>
                <div class="inline" style="flex-wrap:wrap">
                  <button class="primary" :disabled="busy" @click="run(() => doExport('report_docx'))"><Icon name="download" />导出 Word (.docx)</button>
                  <button :disabled="busy" @click="run(() => doExport('report_md'))"><Icon name="download" />导出 Markdown</button>
                  <button class="link" :disabled="busy" @click="run(loadReportPreview)">在线预览初稿</button>
                </div>
              </div>
            </div>

            <div v-if="reportPreview" class="stack">
              <div class="row-between"><strong>报告初稿 Markdown 预览</strong><button class="link" @click="reportPreview = ''">收起预览</button></div>
              <pre class="sql-pre" style="white-space:pre-wrap">{{ reportPreview }}</pre>
            </div>

            <div v-if="history.length" class="stack">
              <strong>近期归档导出记录（项目 exports/ 目录）</strong>
              <div class="table-scroll">
                <table class="asset-table">
                  <thead><tr><th>文件名</th><th style="width:120px">大小</th><th style="width:200px">生成时间</th></tr></thead>
                  <tbody>
                    <tr v-for="h in history.slice(0, 15)" :key="h.filename">
                      <td><code>{{ h.filename }}</code></td>
                      <td>{{ (h.size_bytes / 1024).toFixed(1) }} KB</td>
                      <td>{{ h.modified_at.slice(0, 19).replace("T", " ") }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>

          <!-- Tab 2: Multi-System Offline .dcpack.zip Merge -->
          <div v-else-if="subTab === 'merge'" class="scroll-page stack">
            <div class="grid two">
              <div class="inset stack">
                <h3>导出单系统离线包（交汇总人合并）</h3>
                <p class="quiet">打包该系统的表/字段/重要数据候选、规则包 SHA-256 哈希与操作留痕。</p>
                <div class="inline">
                  <select v-model="exportSysId" class="fit"><option v-for="s in systems" :key="s.id" :value="s.id">{{ s.name }}</option></select>
                  <button class="primary" :disabled="!exportSysId || busy" @click="run(exportDcpack)"><Icon name="download" />导出 .dcpack.zip</button>
                </div>
              </div>
              <div class="inset stack">
                <h3>导入其他工程师的系统包（汇总合并）</h3>
                <p class="quiet">自动比对规则包 SHA-256，发现人工锁定或结论冲突时显式展示选择，绝不静默覆盖。</p>
                <input type="file" accept=".zip" @change="onPickDcpack" />
              </div>
            </div>

            <template v-if="mergePreview">
              <div class="notice stack" style="gap:8px">
                <div class="row-between">
                  <strong>待合并系统包：{{ mergePreview.manifest.system_name }}（{{ mergePreview.filename }}）</strong>
                  <span class="pill" :class="{ pending: !mergePreview.rule_pack_match }">
                    {{ mergePreview.rule_pack_match ? "规则包 SHA-256 完全一致" : "规则包版本存在差异" }}
                  </span>
                </div>
                <small>
                  表新增 {{ mergePreview.summary.tables_add }} / 更新 {{ mergePreview.summary.tables_update }} ·
                  字段新增 {{ mergePreview.summary.fields_add }} / 更新 {{ mergePreview.summary.fields_update }} ·
                  候选新增 {{ mergePreview.summary.candidates_add }} · 冲突 {{ mergePreview.summary.conflicts }} 项
                </small>
                <label v-if="!mergePreview.rule_pack_match">跨规则版本合并策略
                  <select v-model="ruleStrategy" class="fit">
                    <option value="remap">以主项目规则重映射（失效编码清零待复核）</option>
                    <option value="keep_pending">保留原判定并全部标记待复核</option>
                  </select>
                </label>
                <div class="inline">
                  <button class="primary" :disabled="busy" @click="run(applyMerge)"><Icon name="check" />确认执行合并</button>
                </div>
              </div>

              <div v-if="mergePreview.conflicts.length" class="table-scroll">
                <table class="asset-table">
                  <thead><tr><th>冲突对象</th><th>本机当前状态</th><th>导入包状态</th><th style="width:160px">冲突裁决</th></tr></thead>
                  <tbody>
                    <tr v-for="cf in mergePreview.conflicts" :key="cf.uid">
                      <td><strong>{{ cf.display_key }}</strong><small>{{ cf.entity }}</small></td>
                      <td><small>{{ JSON.stringify(cf.local) }}</small></td>
                      <td><small>{{ JSON.stringify(cf.incoming) }}</small></td>
                      <td>
                        <select v-model="conflictChoices[cf.uid]">
                          <option value="keep_local">保留本机记录</option>
                          <option value="take_incoming">采用导入包覆盖</option>
                        </select>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>

            <div v-if="mergeLogs.length" class="stack">
              <strong>回导与合并审计日志</strong>
              <div class="table-scroll">
                <table class="asset-table">
                  <thead><tr><th>类型</th><th>来源文件</th><th>新增</th><th>更新</th><th>冲突</th><th>操作人 / 时间</th></tr></thead>
                  <tbody>
                    <tr v-for="lg in mergeLogs" :key="lg.id">
                      <td><span class="pill">{{ lg.op_type === "dcpack_merge" ? "系统包合并" : "确认版回导" }}</span></td>
                      <td>{{ lg.source_file || "-" }}</td>
                      <td>{{ lg.added_count }}</td>
                      <td>{{ lg.updated_count }}</td>
                      <td>{{ lg.conflict_count }}</td>
                      <td>{{ lg.operator || "-" }} · {{ (lg.applied_at || "").slice(0, 16).replace("T", " ") }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>

          <!-- Tab 3: Pre-delivery QA Self-check -->
          <div v-else class="scroll-page stack">
            <div class="row-between">
              <strong>交付前全口径质控自检</strong>
              <button @click="run(loadAll)">重新检查</button>
            </div>
            <div v-if="consistency" class="grid two">
              <div v-for="chk in consistency.checks" :key="chk.key" class="driver-card" :class="{ missing: chk.status !== 'pass' }">
                <div class="row-between">
                  <strong>{{ chk.title }}</strong>
                  <span class="pill" :class="{ pending: chk.status !== 'pass' }">
                    {{ chk.status === "pass" ? "通过" : `${chk.count} 项` }}
                  </span>
                </div>
                <small v-if="chk.samples.length">示例：{{ chk.samples.slice(0, 3).map((s: any) => s.label || s.data_name).join("、") }}</small>
                <small v-else>无异常发现。</small>
              </div>
            </div>
          </div>
        </div>
      </template>
    </section>
  </main>
</template>
