<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import Icon from "./Icon.vue";
import type { ProjectState } from "./rules";
import { collectApi, type SystemItem } from "./collect";

const props = defineProps<{ project?: ProjectState }>();
const emit = defineEmits<{
  (e: "open-project"): void;
  (e: "navigate", page: "rules" | "assets" | "engine" | "review" | "important" | "delivery"): void;
  (e: "notify", text: string): void;
}>();

const busy = ref(false);
const errorText = ref("");
const systems = ref<SystemItem[]>([]);
const editingSys = ref<SystemItem | null>(null);
const mgmtDialog = ref<HTMLDialogElement>();
const mgmtForm = ref<Record<string, string>>({});

const MGMT_FIELDS: [string, string][] = [
  ["storage_mode", "数据存储方式"],
  ["data_source_desc", "数据来源"],
  ["quality_req", "数据质量要求"],
  ["access_policy", "数据访问权限"],
  ["security_measures", "默认安全措施（留空按命中级别自动预填）"],
  ["backup_policy", "数据备份策略"],
  ["data_owner", "数据所有方"],
  ["data_user", "数据使用方"],
  ["data_manager", "数据管理方"],
];

const pid = () => encodeURIComponent(props.project!.project_id);

async function loadSystems() {
  if (!props.project) {
    systems.value = [];
    return;
  }
  busy.value = true;
  errorText.value = "";
  try {
    systems.value = await collectApi<SystemItem[]>(`/projects/${pid()}/systems`);
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : "加载业务系统失败";
  } finally {
    busy.value = false;
  }
}

function openMgmt(sys: SystemItem) {
  editingSys.value = sys;
  const cur = ((sys as any).default_mgmt_attrs_json || {}) as Record<string, string>;
  const form: Record<string, string> = {};
  for (const [k] of MGMT_FIELDS) form[k] = cur[k] || "";
  mgmtForm.value = form;
  mgmtDialog.value?.showModal();
}

async function saveMgmt() {
  if (!props.project || !editingSys.value) return;
  const s = editingSys.value;
  const cleaned: Record<string, string> = {};
  for (const [k] of MGMT_FIELDS) {
    if (mgmtForm.value[k]?.trim()) cleaned[k] = mgmtForm.value[k].trim();
  }
  await collectApi(`/projects/${pid()}/systems/${encodeURIComponent(s.id)}`, {
    method: "PUT",
    body: {
      name: s.name,
      business_line: s.business_line,
      mlps_level: s.mlps_level,
      deploy_mode: s.deploy_mode,
      network_zone: s.network_zone,
      vendor: s.vendor,
      owner_dept: s.owner_dept,
      owner_person: s.owner_person,
      notes: s.notes,
      default_mgmt_attrs_json: cleaned,
    },
  });
  mgmtDialog.value?.close();
  emit("notify", `已保存「${s.name}」默认管理属性（导出电信等口径清单时自动继承）`);
  await loadSystems();
}

watch(() => props.project?.project_id, loadSystems);
onMounted(loadSystems);
</script>

<template>
  <main class="workspace full-stage" :aria-busy="busy">
    <section class="stage" style="grid-column:1/-1">
      <div class="inline notice error" v-if="errorText" role="alert">
        <Icon name="info" /><span>{{ errorText }}</span>
      </div>

      <div class="stage-head">
        <div class="heading-line">
          <div class="node-title">
            <h1>{{ project ? project.name : "数据分类分级现场交付工作台" }}</h1>
            <span class="pill">{{ project ? `项目编号：${project.project_id}` : "单机便携 · 127.0.0.1" }}</span>
          </div>
          <button class="primary" @click="emit('open-project')"><Icon name="folder" />{{ project ? "切换或新建项目" : "打开或新建项目" }}</button>
        </div>
      </div>

      <div class="panel scroll-page stack">
        <div class="grid three">
          <button class="step-card" @click="emit('navigate', 'rules')">
            <strong>1. 规则定制中心</strong>
            <small>{{ project?.pack ? `已启用：${project.pack.meta.name} (${project.pack.taxonomy.length} 类)` : "6 套内置行业底板 / Excel 双向裁剪 / 文档草拟" }}</small>
          </button>
          <button class="step-card" @click="emit('navigate', 'assets')">
            <strong>2. 资产发现中心</strong>
            <small>DDL / 字典列映射 / 只读 SQL 脚本 / 直连与内存抽样 / 字典实库对账</small>
          </button>
          <button class="step-card" @click="emit('navigate', 'engine')">
            <strong>3. 三级混合研判</strong>
            <small>本地规则初筛 → 脱敏表上下文 LLM → 底线与表级就高汇总</small>
          </button>
          <button class="step-card" @click="emit('navigate', 'review')">
            <strong>4. 字段与表级复核台</strong>
            <small>万级虚拟滚动筛选 / 批量确认留痕 / 10% 抽检 / 业务确认版 Excel 回导</small>
          </button>
          <button class="step-card" @click="emit('navigate', 'important')">
            <strong>5. 重要数据专项研判</strong>
            <small>对照 GB/T 43697 附录 G 逐项定性 / 表级汇聚与字段级双向真源联动</small>
          </button>
          <button class="step-card" @click="emit('navigate', 'delivery')">
            <strong>6. 合并与交付中心</strong>
            <small>.dcpack.zip 多系统合并 / 质控自检 / 4 类标准清单、目录与 Word 报告</small>
          </button>
        </div>

        <template v-if="project">
          <div class="row-between">
            <strong>纳入业务系统与默认管理属性（供电信 18 列等清单继承复用）</strong>
            <button class="link" @click="emit('navigate', 'assets')">前往资产发现新增系统</button>
          </div>
          <div v-if="!systems.length" class="empty quiet">当前项目尚未登记业务系统，请前往「资产发现」新建系统并导入资产。</div>
          <div v-else class="table-scroll">
            <table class="asset-table">
              <thead><tr><th>系统名称</th><th>业务条线</th><th>等保定级</th><th>有效表 / 字段</th><th>默认管理属性</th><th style="width:120px">操作</th></tr></thead>
              <tbody>
                <tr v-for="s in systems" :key="s.id">
                  <td><strong>{{ s.name }}</strong><small>{{ s.owner_dept || "-" }} {{ s.owner_person || "" }}</small></td>
                  <td>{{ s.business_line || "-" }}</td>
                  <td>{{ s.mlps_level || "-" }}</td>
                  <td>{{ s.active_table_count }} 表 / {{ s.active_field_count }} 字段</td>
                  <td><small>已配置 {{ Object.keys((s as any).default_mgmt_attrs_json || {}).length }} 项</small></td>
                  <td><button class="link" @click="openMgmt(s)">维护管理属性</button></td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
      </div>
    </section>
  </main>

  <dialog class="modal" ref="mgmtDialog">
    <div class="row-between">
      <h2>系统默认管理属性 · {{ editingSys?.name }}</h2>
      <button class="icon-only" aria-label="关闭" @click="mgmtDialog?.close()"><Icon name="close" /></button>
    </div>
    <form class="stack" @submit.prevent="saveMgmt">
      <p class="quiet">表级未单独覆写时将自动继承以下属性（用于电信 18 列等清单导出）。</p>
      <div class="grid two">
        <label v-for="[key, label] in MGMT_FIELDS" :key="key">
          {{ label }}
          <input v-model="mgmtForm[key]" />
        </label>
      </div>
      <div class="modal-actions">
        <button type="button" @click="mgmtDialog?.close()">取消</button>
        <button type="submit" class="primary">保存属性</button>
      </div>
    </form>
  </dialog>
</template>
