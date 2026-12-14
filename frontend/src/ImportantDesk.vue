<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import Icon from "./Icon.vue";
import type { ProjectState } from "./rules";
import { CONCLUSION_LABELS, engineApi, type CandidateItem } from "./engine";
import { deliveryApi } from "./delivery";

const props = defineProps<{ project?: ProjectState; actor: string }>();
const emit = defineEmits<{ (e: "open-project"): void; (e: "notify", text: string): void }>();

type CandidatePayload = {
  total: number;
  resolved: number;
  progress_pct: number;
  items: CandidateItem[];
  reference_clues: { clause: string; source: string; description: string; basis: string }[];
};

const busy = ref(false);
const errorText = ref("");
const data = ref<CandidatePayload | null>(null);
const filterStatus = ref("");
const selectedId = ref("");
const showAppendixG = ref(false);

const editScale = ref("");
const editPrecision = ref("");
const editDepth = ref("");
const editImpact = ref("");
const resolveConclusion = ref<"confirmed_important" | "confirmed_core" | "excluded">("confirmed_important");
const resolveReason = ref("");

const pid = () => encodeURIComponent(props.project!.project_id);
const activeCand = computed(() => data.value?.items.find(c => c.id === selectedId.value) ?? null);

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

async function load() {
  if (!props.project) {
    data.value = null;
    return;
  }
  const qs = filterStatus.value ? `?conclusion=${encodeURIComponent(filterStatus.value)}` : "";
  data.value = await deliveryApi<CandidatePayload>(`/projects/${pid()}/review/candidates${qs}`);
  if (!data.value.items.some(c => c.id === selectedId.value)) {
    selectedId.value = data.value.items[0]?.id || "";
  }
  syncForm();
}

function syncForm() {
  const c = activeCand.value;
  if (!c) return;
  editScale.value = c.scale_desc || "";
  editPrecision.value = (c as any).precision_desc || "";
  editDepth.value = (c as any).depth_desc || "";
  editImpact.value = c.impact_analysis || "";
  resolveConclusion.value =
    c.conclusion === "confirmed_core" ? "confirmed_core" :
    c.conclusion === "excluded" ? "excluded" : "confirmed_important";
  resolveReason.value = c.conclusion_reason || "";
}

async function saveAndResolve() {
  if (!props.project || !activeCand.value || !resolveReason.value.trim()) return;
  await deliveryApi(`/projects/${pid()}/candidates/${encodeURIComponent(activeCand.value.id)}`, {
    method: "PUT",
    body: {
      scale_desc: editScale.value.trim() || null,
      precision_desc: editPrecision.value.trim() || null,
      depth_desc: editDepth.value.trim() || null,
      impact_analysis: editImpact.value.trim() || null,
    },
  });
  await engineApi(`/projects/${pid()}/candidates/${encodeURIComponent(activeCand.value.id)}/resolve`, {
    conclusion: resolveConclusion.value,
    reason: resolveReason.value.trim(),
    actor: props.actor || "本机操作员",
  });
  emit("notify", "重要数据专项研判结论已生效并同步资产主表");
  await load();
}

watch(selectedId, syncForm);
watch(filterStatus, () => run(load));
watch(() => props.project?.project_id, () => run(load));
onMounted(() => run(load));
</script>

<template>
  <main class="workspace full-stage" :aria-busy="busy">
    <section class="stage" style="grid-column:1/-1">
      <div class="inline notice error" v-if="errorText" role="alert">
        <Icon name="info" /><span>{{ errorText }}</span>
        <button class="link" @click="errorText = ''"><Icon name="close" /></button>
      </div>

      <div v-if="!project" class="panel empty" style="align-items:center;justify-content:center;gap:14px;padding:60px 24px">
        <Icon name="shield" style="width:36px;height:36px;color:var(--teal)" />
        <h2>打开项目后开展重要数据专项研判</h2>
        <button class="primary" @click="emit('open-project')">打开或新建项目</button>
      </div>

      <template v-else>
        <div class="stage-head">
          <div class="heading-line">
            <div class="node-title">
              <h1>重要数据专项研判台</h1>
              <span v-if="data" class="pill" :class="{ pending: data.resolved < data.total }">
                已核定 {{ data.resolved }} / {{ data.total }}（{{ data.progress_pct }}%）
              </span>
            </div>
            <div class="inline tools">
              <select v-model="filterStatus" class="fit">
                <option value="">全部状态</option>
                <option value="pending">待人工核定</option>
                <option value="confirmed_important">已确认重要数据</option>
                <option value="confirmed_core">已确认核心数据</option>
                <option value="excluded">已排除</option>
              </select>
              <button @click="showAppendixG = !showAppendixG"><Icon name="book" />{{ showAppendixG ? "隐藏" : "对照" }}附录 G 线索</button>
            </div>
          </div>
          <div v-if="data" class="progress-bar" style="margin-top:8px">
            <div class="progress-fill" :style="{ width: data.progress_pct + '%' }"></div>
          </div>
        </div>

        <div v-if="showAppendixG && data?.reference_clues.length" class="review-banner" style="max-height:24vh">
          <strong>当前规则包内置重要数据识别依据（含 GB/T 43697 附录 G 共 {{ data.reference_clues.length }} 条）</strong>
          <ul class="review-details">
            <li v-for="cl in data.reference_clues" :key="cl.clause"><code>{{ cl.clause }}</code> {{ cl.description }}（{{ cl.basis }}）</li>
          </ul>
        </div>

        <div class="panel scroll-page" :inert="busy">
          <div v-if="!data?.items.length" class="empty quiet">当前暂无重要数据候选条目（运行三级研判或在复核台人工定级重要/核心数据后将自动汇总至此）。</div>
          <div v-else class="assets-split">
            <div class="table-rail">
              <button
                v-for="c in data.items"
                :key="c.id"
                class="table-card"
                :class="{ chosen: c.id === selectedId }"
                @click="selectedId = c.id"
              >
                <div class="row-between">
                  <strong>{{ c.data_name || "未命名候选" }}</strong>
                  <span class="gb-badge" :class="c.conclusion === 'confirmed_core' ? 'core' : c.conclusion === 'confirmed_important' ? 'important' : 'general'">
                    {{ CONCLUSION_LABELS[c.conclusion] }}
                  </span>
                </div>
                <small>{{ c.system_name }} · {{ c.scope_type === "field_group" ? "字段级" : "表/汇聚级" }}</small>
                <small>{{ c.matched_clauses.slice(0, 2).join("；") }}</small>
              </button>
            </div>

            <div class="field-detail stack" v-if="activeCand">
              <div class="editor-head row-between">
                <div>
                  <h2>{{ activeCand.data_name }}</h2>
                  <p class="quiet">
                    所属系统：{{ activeCand.system_name }} ·
                    {{ activeCand.scope_type === "field_group"
                      ? "字段级联动：确认后回写关联字段并向上重算表级"
                      : "表/汇聚级联动：确认后仅覆写表级 override_gb_level，不污染普通单字段" }}
                  </p>
                </div>
                <span class="gb-badge" :class="activeCand.conclusion === 'confirmed_core' ? 'core' : activeCand.conclusion === 'confirmed_important' ? 'important' : 'general'">
                  {{ CONCLUSION_LABELS[activeCand.conclusion] }}
                </span>
              </div>

              <div class="chips"><span v-for="cl in activeCand.matched_clauses" :key="cl">{{ cl }}</span></div>

              <div class="grid three">
                <label>数据规模说明<input v-model="editScale" placeholder="如 涉及150万自然人" /></label>
                <label>数据精度说明<input v-model="editPrecision" placeholder="如 精确至米级/分钟级" /></label>
                <label>覆盖深度说明<input v-model="editDepth" placeholder="如 覆盖全省连续3年记录" /></label>
              </div>
              <label>影响对象与危害分析<textarea v-model="editImpact" rows="3" placeholder="对照 GB/T 43697 附录 G 分析对国家安全、经济运行、社会稳定、公共利益的影响"></textarea></label>

              <div class="inset stack">
                <div class="grid two">
                  <label>定性研判结论
                    <select v-model="resolveConclusion">
                      <option value="confirmed_important">确认为重要数据</option>
                      <option value="confirmed_core">确认为核心数据</option>
                      <option value="excluded">排除（不构成重要/核心数据）</option>
                    </select>
                  </label>
                  <label>定性依据与复核理由（必填）<input v-model="resolveReason" placeholder="填写审核意见与标准依据条款" /></label>
                </div>
                <div class="inline">
                  <button class="primary" :disabled="!resolveReason.trim() || busy" @click="run(saveAndResolve)">
                    <Icon name="check" />保存定性结论并双向同步
                  </button>
                  <small v-if="activeCand.reviewer" class="quiet">上次复核：{{ activeCand.reviewer }} · {{ (activeCand.reviewed_at || "").slice(0, 16) }}</small>
                </div>
              </div>
            </div>
          </div>
        </div>
      </template>
    </section>
  </main>
</template>
