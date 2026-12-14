<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import Icon from "./Icon.vue";
import type { ProjectState } from "./rules";
import { collectApi, type SystemItem } from "./collect";
import { GB_BADGE_LABELS, SOURCE_LABELS } from "./engine";
import {
  deliveryApi,
  downloadEndpoint,
  type ConsistencyPayload,
  type DiffPreviewPayload,
  type QASamplePayload,
  type ReviewFieldRow,
  type ReviewQueryPayload,
} from "./delivery";

const props = defineProps<{ project?: ProjectState; actor: string }>();
const emit = defineEmits<{ (e: "open-project"): void; (e: "notify", text: string): void }>();

type SubTab = "fields" | "tables" | "qa" | "excel";
const subTab = ref<SubTab>("fields");
const busy = ref(false);
const errorText = ref("");

const systems = ref<SystemItem[]>([]);
const queryData = ref<ReviewQueryPayload | null>(null);
const qaData = ref<QASamplePayload | null>(null);
const consistency = ref<ConsistencyPayload | null>(null);
const tablesList = ref<Record<string, any>[]>([]);

// Multi-dimensional filters
const fSystem = ref("");
const fCat = ref("");
const fGb = ref("");
const fReview = ref("");
const fSource = ref("");
const fDiff = ref("");
const fQuick = ref<"all" | "low_conf" | "sensitive_pi" | "unclassified">("all");
const fSearch = ref("");

// Virtual scroll state (10,000+ rows at 60fps!)
const ROW_HEIGHT = 48;
const VIEWPORT_HEIGHT = 460;
const OVERSCAN = 8;
const scrollTop = ref(0);
const items = computed(() => queryData.value?.items ?? []);
const totalHeight = computed(() => items.value.length * ROW_HEIGHT);
const startIndex = computed(() => Math.max(0, Math.floor(scrollTop.value / ROW_HEIGHT) - OVERSCAN));
const visibleCount = Math.ceil(VIEWPORT_HEIGHT / ROW_HEIGHT) + OVERSCAN * 2;
const endIndex = computed(() => Math.min(items.value.length, startIndex.value + visibleCount));
const visibleRows = computed(() => items.value.slice(startIndex.value, endIndex.value));
const offsetY = computed(() => startIndex.value * ROW_HEIGHT);

// Selection & batch edit
const selectedUids = ref<Set<string>>(new Set());
const batchDialog = ref<HTMLDialogElement>();
const batchCat = ref("");
const batchInd = ref("");
const batchGb = ref("");
const batchPi = ref<"" | "1" | "0">("");
const batchSens = ref<"" | "1" | "0">("");
const batchShare = ref("");
const batchReason = ref("");

// Table review modal
const tableDialog = ref<HTMLDialogElement>();
const editingTable = ref<Record<string, any> | null>(null);
const tOvInd = ref("");
const tOvGb = ref("");
const tOvReason = ref("");
const tIsDerived = ref(false);
const tDerivedType = ref("");
const tStorageMode = ref("");
const tAccessPolicy = ref("");
const tBackupPolicy = ref("");
const tDataOwner = ref("");

// Confirmation Excel round-trip state
const excelFile = ref<File>();
const diffPreview = ref<DiffPreviewPayload | null>(null);
const selectedChangeIds = ref<Set<string>>(new Set());

const pid = () => encodeURIComponent(props.project!.project_id);
const catOptions = computed(() => props.project?.pack?.taxonomy ?? []);
const levelOptions = computed(() => props.project?.pack?.grading_framework.industry_levels ?? []);
const selectedCount = computed(() => selectedUids.value.size);

const REVIEW_LABELS: Record<string, string> = {
  pending: "待复核",
  confirmed: "已确认",
  flagged: "存疑标记",
  overridden: "人工修订",
};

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

async function loadFields() {
  if (!props.project) return;
  const p = new URLSearchParams({ limit: "15000", excluded: "0" });
  if (fSystem.value) p.set("system_id", fSystem.value);
  if (fCat.value) p.set("cat_code", fCat.value);
  if (fGb.value) p.set("gb_level", fGb.value);
  if (fReview.value) p.set("review_status", fReview.value);
  if (fSource.value) p.set("judge_source", fSource.value);
  if (fDiff.value) p.set("dict_diff_status", fDiff.value);
  if (fSearch.value.trim()) p.set("search", fSearch.value.trim());
  if (fQuick.value === "low_conf") p.set("confidence_max", "0.7");
  if (fQuick.value === "sensitive_pi") p.set("is_sensitive_pi", "1");
  if (fQuick.value === "unclassified") p.set("unclassified_only", "true");

  queryData.value = await deliveryApi<ReviewQueryPayload>(`/projects/${pid()}/review/fields?${p}`);
  selectedUids.value = new Set();
  scrollTop.value = 0;
}

async function loadAll() {
  if (!props.project) {
    systems.value = [];
    queryData.value = null;
    return;
  }
  systems.value = await collectApi<SystemItem[]>(`/projects/${pid()}/systems`);
  await Promise.all([loadFields(), loadTables(), loadQA()]);
}

async function loadTables() {
  if (!props.project) return;
  const qs = fSystem.value ? `?system_id=${encodeURIComponent(fSystem.value)}&excluded=0` : "?excluded=0";
  tablesList.value = await collectApi<Record<string, any>[]>(`/projects/${pid()}/assets/tables${qs}`);
}

async function loadQA() {
  if (!props.project) return;
  const qs = fSystem.value ? `?system_id=${encodeURIComponent(fSystem.value)}` : "";
  const [qa, cons] = await Promise.all([
    deliveryApi<QASamplePayload>(`/projects/${pid()}/review/qa-sample${qs}`),
    deliveryApi<ConsistencyPayload>(`/projects/${pid()}/review/consistency${qs}`),
  ]);
  qaData.value = qa;
  consistency.value = cons;
}

function toggleSelect(uid: string) {
  const next = new Set(selectedUids.value);
  if (next.has(uid)) next.delete(uid);
  else next.add(uid);
  selectedUids.value = next;
}

function toggleSelectAllVisible() {
  if (selectedUids.value.size === items.value.length && items.value.length > 0) {
    selectedUids.value = new Set();
  } else {
    selectedUids.value = new Set(items.value.slice(0, 5000).map(r => r.field_uid));
  }
}

async function batchConfirm(uids?: string[]) {
  if (!props.project) return;
  const list = uids ?? Array.from(selectedUids.value);
  if (!list.length) return;
  const res = await deliveryApi<{ updated_count: number }>(`/projects/${pid()}/review/fields/batch`, {
    body: { field_uids: list, action: "confirm", actor: props.actor || "本机操作员", reason: "复核确认通过" },
  });
  emit("notify", `已批量确认并锁定 ${res.updated_count} 条字段`);
  await Promise.all([loadFields(), loadQA()]);
}

function openBatchEdit() {
  batchCat.value = batchInd.value = batchGb.value = batchPi.value = batchSens.value = batchShare.value = batchReason.value = "";
  batchDialog.value?.showModal();
}

async function submitBatchEdit() {
  if (!props.project || !selectedUids.value.size) return;
  const changes: Record<string, unknown> = {};
  if (batchCat.value) changes.cat_code = batchCat.value;
  if (batchInd.value) changes.industry_level = batchInd.value;
  if (batchGb.value) changes.gb_level = batchGb.value;
  if (batchPi.value !== "") changes.is_pi = batchPi.value === "1";
  if (batchSens.value !== "") changes.is_sensitive_pi = batchSens.value === "1";
  if (batchShare.value) changes.share_attr = batchShare.value;

  const res = await deliveryApi<{ updated_count: number; synced_candidates: number }>(
    `/projects/${pid()}/review/fields/batch`,
    {
      body: {
        field_uids: Array.from(selectedUids.value),
        action: "update",
        actor: props.actor || "本机操作员",
        reason: batchReason.value.trim() || "复核台批量修订",
        changes,
      },
    }
  );
  batchDialog.value?.close();
  emit("notify", `已修订并锁定 ${res.updated_count} 条字段${res.synced_candidates ? `（反向同步重要数据 ${res.synced_candidates} 项）` : ""}`);
  await Promise.all([loadFields(), loadTables(), loadQA()]);
}

function openTableEdit(t: Record<string, any>) {
  editingTable.value = t;
  tOvInd.value = t.override_industry_level || "";
  tOvGb.value = t.override_gb_level || "";
  tOvReason.value = t.override_reason || "";
  tIsDerived.value = t.is_derived === 1;
  tDerivedType.value = t.derived_type || "";
  const mgmt = t.mgmt_attrs_json || {};
  tStorageMode.value = mgmt.storage_mode || "";
  tAccessPolicy.value = mgmt.access_policy || "";
  tBackupPolicy.value = mgmt.backup_policy || "";
  tDataOwner.value = mgmt.data_owner || "";
  tableDialog.value?.showModal();
}

async function submitTableEdit() {
  if (!props.project || !editingTable.value) return;
  await deliveryApi(`/projects/${pid()}/review/tables/${encodeURIComponent(editingTable.value.table_uid)}`, {
    method: "PUT",
    body: {
      actor: props.actor || "本机操作员",
      reason: tOvReason.value.trim() || "表级复核更新",
      changes: {
        override_industry_level: tOvInd.value || null,
        override_gb_level: tOvGb.value || null,
        override_reason: tOvReason.value.trim() || null,
        is_derived: tIsDerived.value,
        derived_type: tIsDerived.value ? (tDerivedType.value || "fused") : null,
        mgmt_attrs_json: {
          storage_mode: tStorageMode.value.trim(),
          access_policy: tAccessPolicy.value.trim(),
          backup_policy: tBackupPolicy.value.trim(),
          data_owner: tDataOwner.value.trim(),
        },
      },
    },
  });
  tableDialog.value?.close();
  emit("notify", "表级覆写与管理属性已保存并锁定");
  await Promise.all([loadTables(), loadQA()]);
}

async function exportConfExcel() {
  if (!props.project) return;
  const qs = fSystem.value ? `?system_id=${encodeURIComponent(fSystem.value)}` : "";
  await downloadEndpoint(`/projects/${pid()}/review/confirmation-excel${qs}`, `业务确认版_${props.project.project_id}.xlsx`);
  emit("notify", "已导出固定两表「业务确认版 Excel」（含隐藏主键与下拉验证）");
}

async function onPickConfExcel(ev: Event) {
  const f = (ev.target as HTMLInputElement).files?.[0];
  if (!f || !props.project) return;
  excelFile.value = f;
  await run(async () => {
    const res = await deliveryApi<DiffPreviewPayload>(
      `/projects/${pid()}/review/confirmation-excel/preview?filename=${encodeURIComponent(f.name)}`,
      { body: f }
    );
    diffPreview.value = res;
    selectedChangeIds.value = new Set(res.changes.map(c => c.change_id));
  });
}

async function applyDiff() {
  if (!props.project || !excelFile.value || !diffPreview.value) return;
  const res = await deliveryApi<{ added_count: number; updated_count: number; conflict_count: number }>(
    `/projects/${pid()}/review/confirmation-excel/apply?filename=${encodeURIComponent(excelFile.value.name)}`,
    {
      body: excelFile.value,
      headerName: "X-Review-Options",
      headerJson: {
        actor: props.actor || "本机操作员",
        filename: excelFile.value.name,
        selected_change_ids: Array.from(selectedChangeIds.value),
      },
    }
  );
  diffPreview.value = null;
  excelFile.value = undefined;
  emit("notify", `回导完成：更新 ${res.updated_count} 项、补录新增 ${res.added_count} 项（拦截冲突 ${res.conflict_count} 项）`);
  await loadAll();
}

function toggleChangeId(id: string) {
  const next = new Set(selectedChangeIds.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  selectedChangeIds.value = next;
}

function onScroll(e: Event) {
  scrollTop.value = (e.target as HTMLElement).scrollTop;
}

watch([fSystem, fCat, fGb, fReview, fSource, fDiff, fQuick], () => {
  if (props.project) run(loadFields);
});
watch(fSystem, () => {
  if (props.project) run(async () => { await Promise.all([loadTables(), loadQA()]); });
});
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
        <Icon name="table" style="width:36px;height:36px;color:var(--teal)" />
        <h2>打开项目后进入字段与表级复核台</h2>
        <p class="quiet">支持万级字段虚拟滚动筛选、批量确认修订留痕、10% 随机抽检与业务确认版 Excel 差异回导。</p>
        <button class="primary" @click="emit('open-project')">打开或新建项目</button>
      </div>

      <template v-else>
        <div class="stage-head">
          <div class="heading-line">
            <div class="node-title">
              <h1>字段与表级复核台</h1>
              <span v-if="queryData" class="pill">当前筛选 {{ queryData.total.toLocaleString() }} 条</span>
            </div>
            <div class="inline tools">
              <button :disabled="busy" @click="run(exportConfExcel)"><Icon name="download" />导出业务确认版 Excel</button>
              <button :disabled="busy" @click="subTab = 'excel'"><Icon name="upload" />回导业务确认版</button>
            </div>
          </div>
          <div v-if="queryData" class="stage-meta">
            <span>有效字段 {{ queryData.facets.active_total.toLocaleString() }}</span>
            <span>已复核 {{ queryData.facets.reviewed_count.toLocaleString() }}</span>
            <span>待复核 {{ queryData.facets.pending_count.toLocaleString() }}</span>
            <span>低置信(&lt;0.7) {{ queryData.facets.low_conf_count }}</span>
            <span>敏感个信 {{ queryData.facets.sensitive_pi_count }}</span>
            <span>未分类 {{ queryData.facets.unclassified_count }}</span>
          </div>
        </div>

        <div class="panel" :inert="busy">
          <nav class="tabs" aria-label="复核视图">
            <button :class="{ selected: subTab === 'fields' }" @click="subTab = 'fields'">字段级复核队列</button>
            <button :class="{ selected: subTab === 'tables' }" @click="subTab = 'tables'">表级与衍生数据覆写</button>
            <button :class="{ selected: subTab === 'qa' }" @click="subTab = 'qa'">10% 抽检与质控自检</button>
            <button :class="{ selected: subTab === 'excel' }" @click="subTab = 'excel'">业务确认版回导 Diff</button>
          </nav>

          <!-- Tab 1: Virtual-Scroll Field Review Queue -->
          <div v-if="subTab === 'fields'" class="scroll-page stack" style="gap:12px">
            <div class="filter-bar">
              <select v-model="fSystem" class="fit"><option value="">全部系统</option><option v-for="s in systems" :key="s.id" :value="s.id">{{ s.name }}</option></select>
              <select v-model="fGb" class="fit"><option value="">全部国标级</option><option value="core">核心数据</option><option value="important">重要数据</option><option value="general">一般数据</option></select>
              <select v-model="fReview" class="fit"><option value="">全部复核状态</option><option value="pending">待复核</option><option value="confirmed">已确认</option><option value="overridden">人工修订</option><option value="flagged">存疑标记</option></select>
              <select v-model="fSource" class="fit"><option value="">全部来源</option><option value="rule">规则初筛</option><option value="sample">抽样特征</option><option value="llm">LLM语义</option><option value="manual">人工锁定</option><option value="excel_import">Excel回导</option></select>
              <select v-model="fDiff" class="fit"><option value="">全部对账状态</option><option value="mismatch">类型/注释差异</option><option value="db_only">仅实库</option><option value="matched">一致</option></select>
              <input v-model="fSearch" type="search" placeholder="搜索表名/字段/注释/编码…" style="width:200px" @keyup.enter="run(loadFields)" />
              <button @click="run(loadFields)">搜索</button>
            </div>

            <div class="row-between" style="flex-wrap:wrap;gap:8px">
              <div class="inline" style="flex-wrap:wrap">
                <button :class="{ primary: fQuick === 'all' }" @click="fQuick = 'all'">全部</button>
                <button :class="{ primary: fQuick === 'low_conf' }" @click="fQuick = 'low_conf'">低置信 (&lt;0.7)</button>
                <button :class="{ primary: fQuick === 'sensitive_pi' }" @click="fQuick = 'sensitive_pi'">敏感个人信息</button>
                <button :class="{ primary: fQuick === 'unclassified' }" @click="fQuick = 'unclassified'">未分类字段</button>
              </div>
              <div class="inline">
                <span class="quiet" v-if="selectedCount">已选 {{ selectedCount }} 项</span>
                <button :disabled="!selectedCount" @click="run(() => batchConfirm())"><Icon name="check" />批量确认</button>
                <button class="primary" :disabled="!selectedCount" @click="openBatchEdit"><Icon name="edit" />批量改分类与级别</button>
              </div>
            </div>

            <!-- Virtualized Table Container -->
            <div class="vtable-wrap">
              <div class="vtable-head">
                <span style="width:36px"><input type="checkbox" :checked="items.length > 0 && selectedCount === Math.min(items.length, 5000)" @change="toggleSelectAllVisible" /></span>
                <span style="width:170px">系统 / 表名</span>
                <span style="width:150px">字段名 / 注释</span>
                <span style="width:140px">分类编码</span>
                <span style="width:110px">行业 / 国标级</span>
                <span style="width:95px">个信 / 共享</span>
                <span style="width:105px">来源 / 置信度</span>
                <span style="flex:1">状态 / 依据</span>
              </div>
              <div class="vtable-body" :style="{ height: VIEWPORT_HEIGHT + 'px' }" @scroll="onScroll">
                <div v-if="!items.length" class="empty quiet">当前筛选条件下暂无字段记录。</div>
                <div v-else :style="{ height: totalHeight + 'px', position: 'relative' }">
                  <div :style="{ transform: `translateY(${offsetY}px)` }">
                    <div
                      v-for="row in visibleRows"
                      :key="row.field_uid"
                      class="vtable-row"
                      :class="{ selected: selectedUids.has(row.field_uid) }"
                      :style="{ height: ROW_HEIGHT + 'px' }"
                    >
                      <span style="width:36px"><input type="checkbox" :checked="selectedUids.has(row.field_uid)" @change="toggleSelect(row.field_uid)" /></span>
                      <span style="width:170px" class="vcell-clip" :title="`${row.system_name} / ${row.table_name}`">
                        <strong>{{ row.table_name }}</strong><small>{{ row.system_name }}</small>
                      </span>
                      <span style="width:150px" class="vcell-clip" :title="`${row.column_name} ${row.column_comment || ''}`">
                        <strong>{{ row.column_name }}</strong><small>{{ row.column_comment || row.data_type || "-" }}</small>
                      </span>
                      <span style="width:140px" class="vcell-clip">
                        <code>{{ row.cat_code || "待判" }}</code><small>{{ row.cat_l3 || row.cat_l2 || "" }}</small>
                      </span>
                      <span style="width:110px">
                        <span v-if="row.gb_level" class="gb-badge" :class="row.gb_level">{{ row.industry_level || GB_BADGE_LABELS[row.gb_level] }}</span>
                        <small v-else>-</small>
                      </span>
                      <span style="width:95px">
                        <small v-if="row.is_sensitive_pi" style="color:#9c251d;font-weight:600">敏感个信</small>
                        <small v-else-if="row.is_pi">个信</small>
                        <small v-else>-</small>
                      </span>
                      <span style="width:105px">
                        <small>{{ SOURCE_LABELS[row.judge_source || ""] || "-" }}</small>
                        <small v-if="row.confidence !== null">{{ (row.confidence * 100).toFixed(0) }}%</small>
                      </span>
                      <span style="flex:1" class="vcell-clip" :title="row.rationale || ''">
                        <span class="pill" :class="{ pending: row.review_status === 'pending' }">{{ REVIEW_LABELS[row.review_status] }}</span>
                        <small v-if="row.locked_by_human" style="margin-left:6px;color:var(--teal)">锁定</small>
                      </span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- Tab 2: Table & Derived Data Override -->
          <div v-else-if="subTab === 'tables'" class="scroll-page stack">
            <div class="table-scroll">
              <table class="asset-table">
                <thead>
                  <tr>
                    <th style="width:170px">表 / 资产名称</th>
                    <th style="width:110px">字段最高级</th>
                    <th style="width:120px">表级覆写</th>
                    <th style="width:110px">衍生类型</th>
                    <th>管理属性摘要（存储/权限/所有方）</th>
                    <th style="width:88px">操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="t in tablesList" :key="t.table_uid">
                    <td><strong>{{ t.table_name }}</strong><small>{{ t.table_comment || t.asset_desc || t.asset_kind }}</small></td>
                    <td>{{ t.auto_industry_level || "-" }}<small>{{ GB_BADGE_LABELS[t.auto_gb_level || ""] || "-" }}</small></td>
                    <td>
                      <span v-if="t.override_gb_level" class="gb-badge" :class="t.override_gb_level">{{ t.override_industry_level || GB_BADGE_LABELS[t.override_gb_level] }}</span>
                      <small v-else>未覆写</small>
                    </td>
                    <td>{{ t.is_derived ? (t.derived_type || "derived") : "原始数据" }}</td>
                    <td><small>{{ t.mgmt_attrs_json?.storage_mode || "-" }} / {{ t.mgmt_attrs_json?.access_policy || "-" }} / {{ t.mgmt_attrs_json?.data_owner || "-" }}</small></td>
                    <td><button class="link" @click="openTableEdit(t)">编辑覆写</button></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- Tab 3: 10% QA Sample & Consistency Self-Check -->
          <div v-else-if="subTab === 'qa'" class="scroll-page stack">
            <div class="grid two" v-if="qaData">
              <div class="inset stack" style="gap:8px">
                <div class="row-between"><strong>10% 随机抽检复核进度</strong><span>{{ qaData.confirmed_in_sample }} / {{ qaData.sample_size }}（{{ qaData.sample_progress_pct }}%）</span></div>
                <div class="progress-bar"><div class="progress-fill" :style="{ width: qaData.sample_progress_pct + '%' }"></div></div>
                <small class="quiet">基于全量有效字段（{{ qaData.total_active_fields }} 条）随机抽取 10% 形成独立复核队列。</small>
              </div>
              <div class="inset stack" style="gap:8px">
                <div class="row-between"><strong>重要数据候选 100% 复核进度</strong><span>{{ qaData.important_candidates_resolved }} / {{ qaData.important_candidates_total }}（{{ qaData.important_progress_pct }}%）</span></div>
                <div class="progress-bar"><div class="progress-fill" :style="{ width: qaData.important_progress_pct + '%' }"></div></div>
                <small class="quiet">全部重要/核心数据候选均需形成明确核定或排除结论后方可正式交付。</small>
              </div>
            </div>

            <div v-if="consistency" class="inset stack" style="gap:10px">
              <div class="row-between">
                <strong>一致性质控自检</strong>
                <button class="link" @click="run(loadQA)">重新自检</button>
              </div>
              <div class="grid three">
                <div v-for="chk in consistency.checks" :key="chk.key" class="driver-card" :class="{ missing: chk.status !== 'pass' }">
                  <div class="row-between">
                    <strong>{{ chk.title }}</strong>
                    <span class="pill" :class="{ pending: chk.status !== 'pass' }">{{ chk.count }} 项</span>
                  </div>
                  <small>{{ chk.status === "pass" ? "核查通过" : chk.status === "warn" ? "建议复核确认" : "存在违规/不一致，须修正" }}</small>
                </div>
              </div>
            </div>

            <div v-if="qaData?.items.length" class="table-scroll">
              <table class="asset-table">
                <thead>
                  <tr><th>系统 / 表</th><th>字段</th><th>分类 / 级别</th><th>复核状态</th><th>快捷操作</th></tr>
                </thead>
                <tbody>
                  <tr v-for="row in qaData.items.slice(0, 100)" :key="row.field_uid">
                    <td>{{ row.system_name }} / {{ row.table_name }}</td>
                    <td><strong>{{ row.column_name }}</strong><small>{{ row.column_comment || "-" }}</small></td>
                    <td><code>{{ row.cat_code || "待判" }}</code> · {{ row.industry_level || "-" }}</td>
                    <td><span class="pill" :class="{ pending: row.review_status === 'pending' }">{{ REVIEW_LABELS[row.review_status] }}</span></td>
                    <td><button v-if="row.review_status === 'pending'" class="link" @click="run(() => batchConfirm([row.field_uid]))">确认通过</button><small v-else>已完成</small></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- Tab 4: Confirmation Excel Roundtrip Diff -->
          <div v-else class="scroll-page stack">
            <div class="inset stack">
              <p class="quiet">业务确认闭环：先点击右上角「导出业务确认版 Excel」（含固定两表、隐藏主键与下拉验证）发业务处室修订，收回后在此上传预览 Diff 再勾选应用。即使客户删掉隐藏主键列，也会自动降级按（系统+库+表+字段名）匹配。</p>
              <div class="inline" style="flex-wrap:wrap">
                <button @click="run(exportConfExcel)"><Icon name="download" />导出业务确认版 Excel</button>
                <input type="file" accept=".xlsx" style="width:auto" @change="onPickConfExcel" />
              </div>
            </div>

            <template v-if="diffPreview">
              <div class="notice row-between" style="flex-wrap:wrap">
                <span>
                  文件：<strong>{{ diffPreview.filename }}</strong> · 修改 {{ diffPreview.summary.modified }}、补录新增 {{ diffPreview.summary.added }}、软排除 {{ diffPreview.summary.excluded }}、枚举冲突 {{ diffPreview.summary.conflicts }}
                  <template v-if="diffPreview.summary.fallback_composite_matches">（含 {{ diffPreview.summary.fallback_composite_matches }} 条降级复合键匹配）</template>
                </span>
                <button class="primary" :disabled="!selectedChangeIds.size || busy" @click="run(applyDiff)">
                  <Icon name="check" />应用已选变更 ({{ selectedChangeIds.size }})
                </button>
              </div>

              <div v-if="diffPreview.conflicts.length" class="review-banner">
                <strong>枚举校验冲突（已拦截，不入库）：{{ diffPreview.conflicts.length }} 条</strong>
                <ul class="review-details">
                  <li v-for="(c, i) in diffPreview.conflicts" :key="i">{{ c.sheet }} 第 {{ c.row }} 行（{{ c.display_key }}）：{{ c.error }}</li>
                </ul>
              </div>

              <div v-if="diffPreview.changes.length" class="table-scroll">
                <table class="asset-table">
                  <thead>
                    <tr><th style="width:42px">应用</th><th style="width:90px">变更类型</th><th style="width:190px">定位对象</th><th>变更前 → 变更后</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="ch in diffPreview.changes" :key="ch.change_id">
                      <td><input type="checkbox" :checked="selectedChangeIds.has(ch.change_id)" @change="toggleChangeId(ch.change_id)" /></td>
                      <td>
                        <span class="diff-badge" :class="ch.op_type === 'excluded' ? 'dict_only' : ch.op_type === 'added' ? 'db_only' : 'mismatch'">
                          {{ ch.op_type === "added" ? "补录新增" : ch.op_type === "excluded" ? "软排除" : "修改" }}
                        </span>
                        <small>{{ ch.matched_by === "composite_key" ? "降级匹配" : ch.matched_by === "new_row" ? "新行" : "UID" }}</small>
                      </td>
                      <td><strong>{{ ch.display_key }}</strong><small>{{ ch.sheet }} #{{ ch.row }}</small></td>
                      <td><small>前：{{ JSON.stringify(ch.before) }}</small><small style="color:var(--teal)">后：{{ JSON.stringify(ch.after) }}</small></td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div v-else class="empty quiet">未检测到与当前项目库存在差异的有效修改项。</div>
            </template>
          </div>
        </div>
      </template>
    </section>
  </main>

  <!-- Batch Edit Dialog -->
  <dialog class="modal" ref="batchDialog">
    <div class="row-between">
      <h2>批量修订 {{ selectedCount }} 条字段</h2>
      <button class="icon-only" aria-label="关闭" @click="batchDialog?.close()"><Icon name="close" /></button>
    </div>
    <form class="stack" @submit.prevent="run(submitBatchEdit)">
      <p class="quiet">留空的项保持原值不变；提交后自动置人工锁定并写入留痕。</p>
      <label>修改分类编码
        <select v-model="batchCat"><option value="">（不修改）</option><option v-for="c in catOptions" :key="c.code" :value="c.code">{{ c.code }} · {{ c.l1 }}/{{ c.l2 }}/{{ c.l3 || "" }}</option></select>
      </label>
      <div class="grid two">
        <label>行业级别<select v-model="batchInd"><option value="">（不修改）</option><option v-for="l in levelOptions" :key="l.code" :value="l.code">{{ l.code }} · {{ l.name }}</option></select></label>
        <label>国标级别<select v-model="batchGb"><option value="">（随行业级映射）</option><option value="general">一般数据</option><option value="important">重要数据</option><option value="core">核心数据</option></select></label>
      </div>
      <div class="grid three">
        <label>是否个信<select v-model="batchPi"><option value="">不变</option><option value="1">是</option><option value="0">否</option></select></label>
        <label>敏感个信<select v-model="batchSens"><option value="">不变</option><option value="1">是</option><option value="0">否</option></select></label>
        <label>共享属性<select v-model="batchShare"><option value="">不变</option><option value="无条件共享">无条件共享</option><option value="受限共享">受限共享</option><option value="不共享">不共享</option></select></label>
      </div>
      <label>修改理由<input v-model="batchReason" placeholder="例如：业务处室确认属敏感个人金融信息" /></label>
      <div class="modal-actions">
        <button type="button" @click="batchDialog?.close()">取消</button>
        <button type="submit" class="primary" :disabled="busy">应用并锁定</button>
      </div>
    </form>
  </dialog>

  <!-- Table Override Dialog -->
  <dialog class="modal" ref="tableDialog">
    <div class="row-between">
      <h2>表级覆写与衍生数据 · {{ editingTable?.table_name }}</h2>
      <button class="icon-only" aria-label="关闭" @click="tableDialog?.close()"><Icon name="close" /></button>
    </div>
    <form class="stack" @submit.prevent="run(submitTableEdit)">
      <div class="grid two">
        <label>表级覆写行业级别<select v-model="tOvInd"><option value="">（沿用字段最高级）</option><option v-for="l in levelOptions" :key="l.code" :value="l.code">{{ l.code }} · {{ l.name }}</option></select></label>
        <label>表级覆写国标级别<select v-model="tOvGb"><option value="">（自动）</option><option value="general">一般数据</option><option value="important">重要数据</option><option value="core">核心数据</option></select></label>
      </div>
      <label class="check"><input type="checkbox" v-model="tIsDerived" />标注为衍生数据（脱敏/标签/统计/融合）</label>
      <label v-if="tIsDerived">衍生数据类型
        <select v-model="tDerivedType">
          <option value="masked">脱敏/去标识化 (masked)</option>
          <option value="tagged">标签画像 (tagged)</option>
          <option value="stat">统计汇总 (stat)</option>
          <option value="fused">汇聚融合 (fused)</option>
        </select>
      </label>
      <div class="grid two">
        <label>存储方式<input v-model="tStorageMode" placeholder="如 关系库/对象存储" /></label>
        <label>访问权限<input v-model="tAccessPolicy" placeholder="如 RBAC 授权访问" /></label>
      </div>
      <div class="grid two">
        <label>备份策略<input v-model="tBackupPolicy" placeholder="如 每日全备+异地容灾" /></label>
        <label>数据所有方<input v-model="tDataOwner" placeholder="如 业务处室" /></label>
      </div>
      <label>覆写理由<input v-model="tOvReason" placeholder="说明升/降级或衍生判定依据" /></label>
      <div class="modal-actions">
        <button type="button" @click="tableDialog?.close()">取消</button>
        <button type="submit" class="primary" :disabled="busy">保存并锁定</button>
      </div>
    </form>
  </dialog>
</template>
