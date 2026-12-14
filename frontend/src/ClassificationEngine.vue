<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import Icon from "./Icon.vue";
import type { ProjectState } from "./rules";
import { collectApi, type SystemItem } from "./collect";
import {
  CONCLUSION_LABELS,
  engineApi,
  GB_BADGE_LABELS,
  SOURCE_LABELS,
  type CandidateItem,
  type ClassifiedField,
  type ClassifiedTable,
  type EnginePreview,
  type EngineResultsPayload,
  type EngineRunSnapshot,
  type LLMMode,
  type ProbeResult,
  type RunScope,
} from "./engine";

const props = defineProps<{ project?: ProjectState; actor: string }>();
const emit = defineEmits<{ (e: "open-project"): void; (e: "notify", text: string): void }>();

type SubTab = "results" | "candidates" | "preview";
const subTab = ref<SubTab>("results");
const busy = ref(false);
const errorText = ref("");

const systems = ref<SystemItem[]>([]);
const mode = ref<LLMMode>("local_ollama");
const endpoint = ref("http://127.0.0.1:11434/v1");
const model = ref("qwen2.5:7b");
const apiKeyInput = ref("");
const keyConfigured = ref(false);
const scope = ref<RunScope>("project");
const selectedSystemId = ref("");
const onlyUnclassified = ref(false);
const remoteConfirmed = ref(false);

const probe = ref<ProbeResult | null>(null);
const preview = ref<EnginePreview | null>(null);
const activeRun = ref<EngineRunSnapshot | null>(null);
const results = ref<EngineResultsPayload | null>(null);
const selectedTableUid = ref("");
const tableFields = ref<ClassifiedField[]>([]);

// Candidate resolve dialog
const resolveDialog = ref<HTMLDialogElement>();
const resolvingCand = ref<CandidateItem | null>(null);
const resolveConclusion = ref<"confirmed_important" | "confirmed_core" | "excluded">("confirmed_important");
const resolveReason = ref("");

// Manual override dialog
const overrideDialog = ref<HTMLDialogElement>();
const overrideTarget = ref<{ entity: "assets_tables" | "assets_fields"; uid: string; label: string } | null>(null);
const overrideGb = ref<"general" | "important" | "core">("important");
const overrideReason = ref("");

let eventSource: EventSource | null = null;

const isRunning = computed(() => activeRun.value?.status === "running" || activeRun.value?.status === "queued");
const hasRulePack = computed(() => !!props.project?.pack);
const selectedTable = computed(() => results.value?.tables.find(t => t.table_uid === selectedTableUid.value));
const canRun = computed(() => {
  if (!props.project || !hasRulePack.value || isRunning.value) return false;
  if (scope.value === "system" && !selectedSystemId.value) return false;
  if (mode.value === "remote_api" && (!remoteConfirmed.value || !preview.value?.checksum)) return false;
  return true;
});

const pid = () => encodeURIComponent(props.project!.project_id);

function closeStream() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
}

async function runAction(action: () => Promise<void>) {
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

function buildConfig() {
  return {
    scope: scope.value,
    system_id: scope.value === "project" ? null : selectedSystemId.value || null,
    only_unclassified: onlyUnclassified.value || scope.value === "unclassified",
    actor: props.actor || "本机操作员",
    llm: {
      mode: mode.value,
      endpoint: mode.value === "rules_only" ? null : endpoint.value.trim() || null,
      model: mode.value === "rules_only" ? null : model.value.trim() || null,
      remote_confirmed: mode.value === "remote_api" ? remoteConfirmed.value : false,
      preview_checksum: preview.value?.checksum || null,
    },
  };
}

async function loadMeta() {
  const cred = await engineApi<{ configured: boolean }>("/engine/credential");
  keyConfigured.value = cred.configured;
  if (!props.project) {
    systems.value = [];
    results.value = null;
    tableFields.value = [];
    return;
  }
  systems.value = await collectApi<SystemItem[]>(`/projects/${pid()}/systems`);
  if (!systems.value.some(s => s.id === selectedSystemId.value)) {
    selectedSystemId.value = systems.value[0]?.id || "";
  }
  await loadResults();
}

async function loadResults() {
  if (!props.project) return;
  const qs = scope.value === "system" && selectedSystemId.value ? `?system_id=${encodeURIComponent(selectedSystemId.value)}` : "";
  results.value = await engineApi<EngineResultsPayload>(`/projects/${pid()}/engine/results${qs}`);
  if (!results.value.tables.some(t => t.table_uid === selectedTableUid.value)) {
    selectedTableUid.value = results.value.tables[0]?.table_uid || "";
  }
  if (selectedTableUid.value) {
    tableFields.value = await collectApi<ClassifiedField[]>(
      `/projects/${pid()}/assets/tables/${encodeURIComponent(selectedTableUid.value)}/fields`
    );
  } else {
    tableFields.value = [];
  }
}

async function selectTable(uid: string) {
  selectedTableUid.value = uid;
  if (!props.project || !uid) {
    tableFields.value = [];
    return;
  }
  tableFields.value = await collectApi<ClassifiedField[]>(
    `/projects/${pid()}/assets/tables/${encodeURIComponent(uid)}/fields`
  );
}

async function probeModel() {
  probe.value = await engineApi<ProbeResult>("/engine/probe", {
    llm: {
      mode: mode.value,
      endpoint: mode.value === "rules_only" ? null : endpoint.value.trim() || null,
      model: mode.value === "rules_only" ? null : model.value.trim() || null,
    },
  });
}

async function saveCredential() {
  const res = await engineApi<{ configured: boolean }>("/engine/credential", {
    api_key: apiKeyInput.value.trim() || null,
  });
  keyConfigured.value = res.configured;
  apiKeyInput.value = "";
  emit("notify", res.configured ? "远程 API Key 已载入进程内存（绝不落盘）" : "已清除内存 API Key");
}

async function loadPreview() {
  if (!props.project) return;
  remoteConfirmed.value = false;
  preview.value = await engineApi<EnginePreview>(`/projects/${pid()}/engine/preview`, buildConfig());
  subTab.value = "preview";
  emit("notify", `已生成脱敏元数据预览（共 ${preview.value.batch_count} 批 / ${preview.value.pending_items} 项待模型判定）`);
}

async function startRun() {
  if (!props.project || !canRun.value) return;
  closeStream();
  const snap = await engineApi<EngineRunSnapshot>(`/projects/${pid()}/engine/run`, buildConfig());
  activeRun.value = snap;

  const url = `/api/projects/${pid()}/engine/runs/${encodeURIComponent(snap.run_id)}/events`;
  const es = new EventSource(url);
  eventSource = es;
  es.addEventListener("progress", (ev) => {
    try {
      const data = JSON.parse((ev as MessageEvent).data);
      if (activeRun.value) activeRun.value = { ...activeRun.value, progress: data };
    } catch { /* ignore */ }
  });
  const finish = async (ev: Event) => {
    try {
      activeRun.value = JSON.parse((ev as MessageEvent).data);
    } catch { /* ignore */ }
    closeStream();
    await loadResults();
    if (activeRun.value?.status === "completed") {
      emit("notify", "三级混合语义研判已完成");
    } else if (activeRun.value?.status === "cancelled") {
      emit("notify", "研判已暂停，已完成表已落盘，可随时断点续跑");
    } else if (activeRun.value?.error) {
      errorText.value = activeRun.value.error;
    }
  };
  es.addEventListener("done", finish);
  es.addEventListener("error", async () => {
    closeStream();
    if (props.project && activeRun.value) {
      try {
        activeRun.value = await engineApi<EngineRunSnapshot>(
          `/projects/${pid()}/engine/runs/${encodeURIComponent(activeRun.value.run_id)}`
        );
      } catch { /* ignore */ }
      await loadResults();
    }
  });
}

async function cancelRun() {
  if (!props.project || !activeRun.value) return;
  activeRun.value = await engineApi<EngineRunSnapshot>(
    `/projects/${pid()}/engine/runs/${encodeURIComponent(activeRun.value.run_id)}/cancel`,
    {}
  );
}

function openResolve(cand: CandidateItem, conclusion: "confirmed_important" | "confirmed_core" | "excluded") {
  resolvingCand.value = cand;
  resolveConclusion.value = conclusion;
  resolveReason.value = cand.conclusion_reason || "";
  resolveDialog.value?.showModal();
}

async function submitResolve() {
  if (!props.project || !resolvingCand.value || !resolveReason.value.trim()) return;
  await engineApi(`/projects/${pid()}/candidates/${encodeURIComponent(resolvingCand.value.id)}/resolve`, {
    conclusion: resolveConclusion.value,
    reason: resolveReason.value.trim(),
    actor: props.actor || "本机操作员",
  });
  resolveDialog.value?.close();
  await loadResults();
  emit("notify", "已更新重要数据研判结论并完成双向同步留痕");
}

function openManualOverride(entity: "assets_tables" | "assets_fields", uid: string, label: string, currentGb: string | null) {
  overrideTarget.value = { entity, uid, label };
  overrideGb.value = (currentGb === "core" || currentGb === "important" || currentGb === "general") ? currentGb : "important";
  overrideReason.value = "";
  overrideDialog.value?.showModal();
}

async function submitManualOverride() {
  if (!props.project || !overrideTarget.value || !overrideReason.value.trim()) return;
  await engineApi(`/projects/${pid()}/assets/manual-level`, {
    entity: overrideTarget.value.entity,
    uid: overrideTarget.value.uid,
    gb_level: overrideGb.value,
    reason: overrideReason.value.trim(),
    actor: props.actor || "本机操作员",
  });
  overrideDialog.value?.close();
  await loadResults();
  emit("notify", "人工定级已锁定，如为重要/核心数据已同步台账");
}

watch(mode, (m) => {
  probe.value = null;
  preview.value = null;
  remoteConfirmed.value = false;
  if (m === "local_ollama") {
    endpoint.value = "http://127.0.0.1:11434/v1";
    model.value = "qwen2.5:7b";
  } else if (m === "remote_api") {
    endpoint.value = "";
    model.value = "";
  }
});
watch([scope, selectedSystemId, onlyUnclassified], () => {
  preview.value = null;
  remoteConfirmed.value = false;
  if (props.project) runAction(loadResults);
});
watch(() => props.project?.project_id, () => runAction(loadMeta));

onMounted(() => {
  runAction(async () => {
    await Promise.all([loadMeta(), probeModel()]);
  });
});
onBeforeUnmount(() => closeStream());
</script>

<template>
  <main class="workspace" :aria-busy="busy">
    <aside class="library" :inert="busy && !isRunning">
      <div class="rail-title"><h2>研判引擎</h2></div>
      <div class="shelf stack" style="gap:14px;padding:10px 4px">
        <label>推理模式
          <select v-model="mode">
            <option value="local_ollama">本机离线模型（Ollama）</option>
            <option value="rules_only">纯规则降级（不调模型）</option>
            <option value="remote_api">私有 / 云端 API（外发元数据）</option>
          </select>
        </label>

        <template v-if="mode !== 'rules_only'">
          <label>OpenAI 兼容地址<input v-model="endpoint" :placeholder="mode === 'local_ollama' ? 'http://127.0.0.1:11434/v1' : 'https://api.example.com/v1'" /></label>
          <label>模型名称<input v-model="model" :placeholder="mode === 'local_ollama' ? 'qwen2.5:7b' : '例如 qwen2.5-14b-instruct'" /></label>
        </template>

        <div v-if="mode === 'remote_api'" class="inset stack" style="gap:8px;padding:10px">
          <div class="row-between">
            <small><strong>API Key（仅进程内存）</strong></small>
            <span class="pill" :class="{ pending: !keyConfigured }">{{ keyConfigured ? "已载入内存" : "未设置" }}</span>
          </div>
          <input v-model="apiKeyInput" type="password" autocomplete="off" placeholder="输入后点击存入内存" />
          <div class="inline">
            <button type="button" @click="runAction(saveCredential)">{{ apiKeyInput.trim() ? "存入内存" : "清除内存 Key" }}</button>
          </div>
        </div>

        <div class="inline">
          <button type="button" @click="runAction(probeModel)"><Icon name="shield" />连通性探测</button>
          <button v-if="probe && !probe.available && mode === 'local_ollama'" type="button" class="link" @click="mode = 'rules_only'">切纯规则</button>
        </div>
        <div v-if="probe" class="notice" :class="{ error: !probe.available && mode === 'remote_api' }">
          {{ probe.detail }}
        </div>

        <hr style="border:0;border-top:1px solid var(--line);margin:2px 0" />

        <label>运行范围
          <select v-model="scope">
            <option value="project">全项目有效资产</option>
            <option value="system">指定单个业务系统</option>
            <option value="unclassified">仅未分类资产（断点续跑）</option>
          </select>
        </label>
        <label v-if="scope !== 'project' && systems.length">业务系统
          <select v-model="selectedSystemId">
            <option v-if="scope === 'unclassified'" value="">全部系统</option>
            <option v-for="s in systems" :key="s.id" :value="s.id">{{ s.name }}</option>
          </select>
        </label>
        <label v-if="scope !== 'unclassified'" class="check">
          <input type="checkbox" v-model="onlyUnclassified" />
          跳过已分类字段（断点续跑）
        </label>

        <div class="stack" style="gap:8px">
          <button v-if="mode !== 'rules_only'" type="button" :disabled="!project || !hasRulePack || busy" @click="runAction(loadPreview)">
            <Icon name="search" />预览脱敏元数据样例
          </button>
          <button v-if="!isRunning" type="button" class="primary" :disabled="!canRun || busy" @click="runAction(startRun)">
            <Icon name="spark" />开始三级研判
          </button>
          <button v-else type="button" class="danger" @click="runAction(cancelRun)">
            <Icon name="close" />中断并保存断点
          </button>
        </div>
      </div>
    </aside>

    <section class="stage">
      <div class="inline notice error" v-if="errorText" role="alert">
        <Icon name="info" /><span>{{ errorText }}</span>
        <button class="link" @click="errorText = ''"><Icon name="close" /></button>
      </div>

      <div v-if="!project" class="panel empty" style="align-items:center;justify-content:center;gap:14px;padding:60px 24px">
        <Icon name="spark" style="width:36px;height:36px;color:var(--teal)" />
        <h2>先打开项目并发布规则包，再启动三级混合研判</h2>
        <p class="quiet">流水线严格执行：Stage 1 规则/抽样初筛 → Stage 2 脱敏表上下文 LLM 语义 → Stage 3 底线、表级就高汇总与重要数据联动。</p>
        <button class="primary" @click="emit('open-project')">打开或新建项目</button>
      </div>

      <template v-else>
        <div class="stage-head">
          <div class="heading-line">
            <div class="node-title">
              <h1>三级混合语义研判</h1>
              <span class="pill" :class="{ pending: !hasRulePack }">{{ hasRulePack ? `规则：${project.pack?.meta.name}` : "尚未发布项目规则" }}</span>
              <span class="pill">{{ mode === "local_ollama" ? "本机离线模型" : mode === "rules_only" ? "纯规则降级" : "外发元数据模式" }}</span>
            </div>
            <div class="inline tools">
              <button @click="runAction(loadResults)"><Icon name="back" />刷新结果</button>
            </div>
          </div>
          <div v-if="results" class="stage-meta">
            <span>已判字段 {{ results.summary.classified_fields }} / {{ results.summary.total_fields }}</span>
            <span>规则 {{ results.summary.by_rule }} · 抽样 {{ results.summary.by_sample }} · LLM {{ results.summary.by_llm }} · 人工 {{ results.summary.by_manual }}</span>
            <span>个信 {{ results.summary.pi_fields }}（敏感 {{ results.summary.sensitive_pi_fields }}）</span>
            <span>核心 {{ results.summary.gb_core }} · 重要 {{ results.summary.gb_important }} · 一般 {{ results.summary.gb_general }}</span>
            <span>人工锁定 {{ results.summary.locked_fields }}</span>
          </div>
        </div>

        <div v-if="activeRun && (isRunning || activeRun.result)" class="notice stack" style="gap:6px;margin-bottom:12px">
          <div class="row-between">
            <strong>
              {{ isRunning ? `${activeRun.progress.stage_label || "研判中"} — ${activeRun.progress.message || ""}` : activeRun.status === "completed" ? "最近一次研判已完成" : activeRun.status === "cancelled" ? "研判已中断（已完成表已落盘，可续跑）" : "研判失败" }}
            </strong>
            <small v-if="activeRun.result">
              耗时 {{ activeRun.result.duration_ms }}ms · Stage1 {{ activeRun.result.stage1.fields_matched }} 字段 · Stage2 {{ activeRun.result.stage2.fields_classified }} 字段（{{ activeRun.result.stage2.batches_completed }}/{{ activeRun.result.stage2.batches_total }} 批）· 保护锁定 {{ activeRun.result.stage3.locked_preserved }} 项
            </small>
          </div>
          <div v-if="isRunning && activeRun.progress.total" class="progress-bar">
            <div class="progress-fill" :style="{ width: Math.min(100, Math.round(((activeRun.progress.current || 0) / activeRun.progress.total) * 100)) + '%' }"></div>
          </div>
        </div>

        <div v-if="activeRun?.result?.locked_diffs?.length" class="review-banner">
          <strong>人工锁定差异提醒（{{ activeRun.result.locked_diffs.length }} 项已保护未覆写）</strong>
          <ul class="review-details">
            <li v-for="(d, i) in activeRun.result.locked_diffs.slice(0, 8)" :key="i">
              {{ d.name }}：{{ d.note }}（建议 {{ d.suggested_cat_code || d.suggested_industry_level || d.suggested_gb_level }}）
            </li>
          </ul>
        </div>

        <div class="panel" :inert="busy && !isRunning">
          <nav class="tabs" aria-label="研判结果视图">
            <button :class="{ selected: subTab === 'results' }" @click="subTab = 'results'">表与字段研判结果</button>
            <button :class="{ selected: subTab === 'candidates' }" @click="subTab = 'candidates'">
              重要数据候选 ({{ results?.candidates.length || 0 }})
            </button>
            <button :class="{ selected: subTab === 'preview' }" @click="subTab = 'preview'">脱敏请求预览（隐私闸门）</button>
          </nav>

          <!-- Tab 1: Table & Field Results -->
          <div v-if="subTab === 'results'" class="scroll-page stack">
            <div v-if="!results?.tables.length" class="empty quiet">当前范围暂无有效资产表，请先在「资产发现」导入数据。</div>
            <div v-else class="assets-split">
              <div class="table-rail">
                <button
                  v-for="tbl in results.tables"
                  :key="tbl.table_uid"
                  class="table-card"
                  :class="{ chosen: tbl.table_uid === selectedTableUid }"
                  @click="runAction(() => selectTable(tbl.table_uid))"
                >
                  <div class="row-between">
                    <strong>{{ tbl.table_name }}</strong>
                    <span
                      v-if="tbl.override_gb_level || tbl.auto_gb_level"
                      class="gb-badge"
                      :class="tbl.override_gb_level || tbl.auto_gb_level || ''"
                    >
                      {{ GB_BADGE_LABELS[(tbl.override_gb_level || tbl.auto_gb_level) || ""] }}
                      <template v-if="tbl.override_gb_level">·覆写</template>
                    </span>
                  </div>
                  <small>{{ tbl.system_name }} · {{ tbl.table_comment || tbl.asset_desc || tbl.asset_kind }}</small>
                  <div class="row-between" style="margin-top:3px">
                    <small>{{ tbl.cat_code || "未定类" }}<template v-if="tbl.involved_cat_codes.length > 1"> +{{ tbl.involved_cat_codes.length - 1 }}类</template></small>
                    <small v-if="tbl.locked_by_human === 1" style="color:var(--teal)">已锁定</small>
                    <small v-else>{{ tbl.classified_count }}/{{ tbl.field_count }} 字段</small>
                  </div>
                </button>
              </div>

              <div class="field-detail">
                <template v-if="selectedTable">
                  <div class="editor-head row-between">
                    <div>
                      <h2>{{ selectedTable.table_name }}
                        <span v-if="selectedTable.locked_by_human === 1" class="pill">人工锁定</span>
                      </h2>
                      <p class="quiet">
                        主分类：<code>{{ selectedTable.cat_code || "未分类" }}</code> ·
                        自动汇聚：{{ selectedTable.auto_industry_level || "-" }} / {{ GB_BADGE_LABELS[selectedTable.auto_gb_level || ""] || "-" }}
                        <template v-if="selectedTable.override_gb_level">
                          ｜ <strong>表级覆写：{{ GB_BADGE_LABELS[selectedTable.override_gb_level] }}</strong>（{{ selectedTable.override_reason }}）
                        </template>
                      </p>
                    </div>
                    <button class="subtle" @click="openManualOverride('assets_tables', selectedTable.table_uid, selectedTable.table_name, selectedTable.override_gb_level || selectedTable.auto_gb_level)">
                      <Icon name="lock" />表级人工覆写
                    </button>
                  </div>

                  <div v-if="!tableFields.length" class="inset stack" style="gap:6px">
                    <strong>无字段资产研判结论</strong>
                    <p>分类：{{ selectedTable.cat_code || "未定类" }}（{{ [selectedTable.cat_l1, selectedTable.cat_l2, selectedTable.cat_l3].filter(Boolean).join(" / ") || "-" }}）</p>
                    <p>依据：{{ selectedTable.rationale || "待人工复核" }}</p>
                  </div>

                  <div v-else class="table-scroll">
                    <table class="asset-table">
                      <thead>
                        <tr>
                          <th style="width:140px">字段名</th>
                          <th style="width:130px">分类编码</th>
                          <th style="width:110px">行业 / 国标级</th>
                          <th style="width:110px">来源与置信度</th>
                          <th>判定依据</th>
                          <th style="width:82px">操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr v-for="fld in tableFields" :key="fld.field_uid" :class="{ mutedrow: fld.excluded === 1 }">
                          <td>
                            <strong>{{ fld.column_name }}</strong>
                            <small>{{ fld.column_comment || fld.data_type || "-" }}</small>
                            <small v-if="fld.locked_by_human === 1" style="color:var(--teal)">人工锁定</small>
                          </td>
                          <td>
                            <code>{{ fld.cat_code || "待判" }}</code>
                            <small>{{ [fld.cat_l1, fld.cat_l2, fld.cat_l3].filter(Boolean).join(" / ") }}</small>
                          </td>
                          <td>
                            <div>{{ fld.industry_level || "-" }}</div>
                            <span v-if="fld.gb_level" class="gb-badge" :class="fld.gb_level">
                              {{ GB_BADGE_LABELS[fld.gb_level] }}{{ fld.gb_sub_level ? `·${fld.gb_sub_level}级` : "" }}
                            </span>
                          </td>
                          <td>
                            <div>{{ SOURCE_LABELS[fld.judge_source || ""] || "待判" }}</div>
                            <small v-if="fld.confidence !== null">置信度 {{ (fld.confidence * 100).toFixed(0) }}%</small>
                          </td>
                          <td><small style="margin:0;color:var(--ink)">{{ fld.rationale || "-" }}</small></td>
                          <td>
                            <button class="link" @click="openManualOverride('assets_fields', fld.field_uid, `${selectedTable.table_name}.${fld.column_name}`, fld.gb_level)">定级锁定</button>
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </template>
              </div>
            </div>
          </div>

          <!-- Tab 2: Important Data Candidates -->
          <div v-else-if="subTab === 'candidates'" class="scroll-page stack">
            <div v-if="!results?.candidates.length" class="empty quiet">当前暂未触发规模阈值、附录 G 或行业重要数据候选条目。</div>
            <div v-for="cand in results?.candidates || []" :key="cand.id" class="inset stack" style="gap:8px">
              <div class="row-between" style="flex-wrap:wrap">
                <div class="inline">
                  <strong>{{ cand.data_name || "未命名候选" }}</strong>
                  <span class="pill">{{ cand.system_name }}</span>
                  <span class="pill">{{ cand.scope_type === "field_group" ? "字段级（联动字段与表）" : "表/汇聚级（仅改表级覆写，不污染单字段）" }}</span>
                  <span class="gb-badge" :class="cand.conclusion === 'confirmed_core' ? 'core' : cand.conclusion === 'confirmed_important' ? 'important' : 'general'">
                    {{ CONCLUSION_LABELS[cand.conclusion] }}
                  </span>
                </div>
                <div class="inline">
                  <button @click="openResolve(cand, 'confirmed_important')">确认重要数据</button>
                  <button @click="openResolve(cand, 'confirmed_core')">确认核心数据</button>
                  <button class="subtle danger" @click="openResolve(cand, 'excluded')">排除</button>
                </div>
              </div>
              <div class="chips">
                <span v-for="cl in cand.matched_clauses" :key="cl">{{ cl }}</span>
              </div>
              <p v-if="cand.scale_desc" class="quiet" style="margin:0">规模说明：{{ cand.scale_desc }}</p>
              <p v-if="cand.impact_analysis" class="quiet" style="margin:0">触发依据：{{ cand.impact_analysis }}</p>
              <p v-if="cand.conclusion_reason" style="margin:0;font-size:13px">复核结论（{{ cand.reviewer }}）：{{ cand.conclusion_reason }}</p>
            </div>
          </div>

          <!-- Tab 3: Sanitized Request Preview -->
          <div v-else class="scroll-page stack">
            <div v-if="!preview" class="empty quiet">点击左侧「预览脱敏元数据样例」，核对即将通过 PayloadSanitizer 物理隐私闸门发往模型的真实数据结构。</div>
            <template v-else>
              <div class="notice stack" style="gap:6px">
                <strong>隐私闸门白名单确认（{{ preview.mode }} · {{ preview.endpoint || "纯规则" }} · {{ preview.model || "-" }}）</strong>
                <span>待研判 {{ preview.batch_count }} 批 / {{ preview.pending_items }} 项；以下仅含脱敏库表/字段元数据与特征标签，不含任何原始业务样本行。</span>
                <label v-if="mode === 'remote_api'" class="check" style="color:#885523;margin-top:4px">
                  <input type="checkbox" v-model="remoteConfirmed" />
                  我已核对下方脱敏元数据样例（确认不含业务样本值），同意发送至远程/私有化模型服务
                </label>
              </div>
              <pre class="sql-pre">{{ JSON.stringify(preview.example, null, 2) }}</pre>
            </template>
          </div>
        </div>
      </template>
    </section>
  </main>

  <dialog class="modal" ref="resolveDialog">
    <div class="row-between">
      <h2>重要数据候选研判</h2>
      <button class="icon-only" aria-label="关闭" @click="resolveDialog?.close()"><Icon name="close" /></button>
    </div>
    <form class="stack" @submit.prevent="runAction(submitResolve)">
      <p class="notice">
        {{ resolvingCand?.scope_type === "field_group"
          ? "字段级确认将同步回写关联字段的国标级别并向上重算表级最高级别。"
          : "表/汇聚级确认仅回写表级 override_gb_level（并锁定），绝不污染下属普通单字段的级别。" }}
      </p>
      <label>研判结论
        <select v-model="resolveConclusion">
          <option value="confirmed_important">确认为重要数据</option>
          <option value="confirmed_core">确认为核心数据</option>
          <option value="excluded">排除（不构成重要/核心数据）</option>
        </select>
      </label>
      <label>研判理由（写入留痕）<textarea v-model="resolveReason" rows="3" required placeholder="请简述规模、影响对象与标准依据"></textarea></label>
      <div class="modal-actions">
        <button type="button" @click="resolveDialog?.close()">取消</button>
        <button type="submit" class="primary" :disabled="!resolveReason.trim() || busy">确认并同步</button>
      </div>
    </form>
  </dialog>

  <dialog class="modal" ref="overrideDialog">
    <div class="row-between">
      <h2>人工定级与锁定 · {{ overrideTarget?.label }}</h2>
      <button class="icon-only" aria-label="关闭" @click="overrideDialog?.close()"><Icon name="close" /></button>
    </div>
    <form class="stack" @submit.prevent="runAction(submitManualOverride)">
      <p class="quiet">保存后将置 locked_by_human=1（后续重跑引擎不可覆盖）；若定级为重要/核心数据，将自动反向同步至重要数据台账。</p>
      <label>国标级别
        <select v-model="overrideGb">
          <option value="general">一般数据</option>
          <option value="important">重要数据</option>
          <option value="core">核心数据</option>
        </select>
      </label>
      <label>定级理由<textarea v-model="overrideReason" rows="3" required placeholder="请说明定级或覆写依据"></textarea></label>
      <div class="modal-actions">
        <button type="button" @click="overrideDialog?.close()">取消</button>
        <button type="submit" class="primary" :disabled="!overrideReason.trim() || busy">锁定保存</button>
      </div>
    </form>
  </dialog>
</template>
