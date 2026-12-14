<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import Icon from "./Icon.vue";
import Health from "./Health.vue";
import TreeEditor from "./TreeEditor.vue";
import RuleTables from "./RuleTables.vue";
import ProjectHome from "./ProjectHome.vue";
import AssetsDiscovery from "./AssetsDiscovery.vue";
import ClassificationEngine from "./ClassificationEngine.vue";
import ReviewWorkbench from "./ReviewWorkbench.vue";
import ImportantDesk from "./ImportantDesk.vue";
import DeliveryCenter from "./DeliveryCenter.vue";
import {
  api, download, GB, ZJ, prefixOf, renameCodes, validCode,
  type Draft, type Meta, type Pack, type Project, type ProjectState, type Source, type Summary, type Tab,
} from "./rules";

type Modal = "publish" | "project" | "compose" | "team" | "document" | "replace" | "metadata";
const icons: Record<string, string> = {
  [GB]: "book", telecom_ydt3813: "tower", transport_jtt1522: "road",
  finance_jrt0197: "bank", healthcare_gbt39725: "health", [ZJ]: "city",
};
const tabs = [["tree", "分类树"], ["levels", "分级与映射"], ["clues", "识别线索"],
  ["escalation", "升级与重要数据"], ["controls", "保护措施"]] as const;
const titles: Record<Modal, string> = {
  publish: "发布项目规则", project: "打开或新建项目", compose: "组合标准",
  team: "另存为团队规则包", document: "从文档草拟规则", replace: "替换当前草稿？", metadata: "规则包信息",
};
type Page = "home" | "rules" | "assets" | "engine" | "review" | "important" | "delivery" | "health";
const tab = ref<Tab>("tree");
const page = ref<Page>("rules");
const busy = ref(false);
const message = ref("");
const failure = ref("");
const dialog = ref<HTMLDialogElement>();
const modal = ref<Modal>("project");
const packs = ref<Summary[]>([]);
const projects = ref<Project[]>([]);
const project = ref<ProjectState>();
const activeId = ref(GB);
const pack = ref<Pack>();
const editingMeta = ref<Meta>();
const oldPrefix = computed(() => prefixOf(pack.value?.meta.encoding_pattern ?? ""));
const newPrefix = ref("");
const affected = computed(() => pack.value?.taxonomy.filter(node =>
  oldPrefix.value && node.code.startsWith(oldPrefix.value + "-")
) ?? []);
const prefixChanged = computed(() => oldPrefix.value && newPrefix.value.trim() !== oldPrefix.value);
const original = ref("");
const edited = computed(() => !!pack.value && JSON.stringify(pack.value) !== original.value);
const source = ref<Source>("editor");
const hasReview = ref(false);
const version = ref(0);
const validated = ref("");
const valid = computed(() => !!pack.value && validated.value === JSON.stringify(pack.value));
const freshImport = ref(false);
const canLoseWork = computed(() => edited.value || freshImport.value);
const editorStatus = computed(() => {
  if (edited.value) return "有未发布修改";
  if (source.value === "draft") return "文档草案";
  if (source.value === "excel") return "Excel 待审校";
  if (!activeId.value && project.value?.revision) return "已发布";
  return freshImport.value ? "组合草稿" : "底板副本";
});
const primary = ref(GB);
const useZJ = ref(false);
const useGB = ref(false);
const divisions = ref(4);
const teamName = ref("");
const teamId = ref("");
const actor = ref("本机操作员");
const reason = ref("");
const newName = ref("");
const newId = ref("");
const customer = ref("");
const projectChoice = ref("");
const approved = ref(false);
const excelInput = ref<HTMLInputElement>();
const file = ref<File>();
const material = ref("sensitive");
const mode = ref("rules_only");
const preview = ref<Draft["preview"]>(null);
const issues = ref<string[]>([]);
const evidence = ref<string[]>([]);
const sourceName = ref("");
const reviewByIndex = ref<string[]>([]);
const reviewLevels = ref<string[]>([]);
const team = computed(() => packs.value.filter(p => p.source === "custom"));
const currentTarget = computed(() => projects.value.find(p => p.project_id === projectChoice.value));
const savingNew = computed(() => !projectChoice.value);
let afterConfirm: (() => void) | undefined;
let timer: number | undefined;

function note(text: string) {
  message.value = text;
  clearTimeout(timer);
  timer = window.setTimeout(() => (message.value = ""), 3800);
}
function resetPreview() { preview.value = null; }
function show(kind: Modal) {
  failure.value = "";
  modal.value = kind;
  approved.value = false;
  if (kind === "metadata" && pack.value) {
    editingMeta.value = { ...pack.value.meta };
    newPrefix.value = oldPrefix.value;
  }
  if (kind === "publish" || kind === "project") {
    projectChoice.value = project.value?.project_id || (kind === "project" ? projects.value[0]?.project_id : "") || "";
    newName.value = newId.value = customer.value = reason.value = "";
  }
  if (kind === "compose") {
    primary.value = activeId.value || GB;
    useZJ.value = useGB.value = false;
    divisions.value = 4;
  }
  if (kind === "team") {
    teamName.value = (pack.value?.meta.name ?? "") + " · 团队版";
    teamId.value = "";
  }
  if (kind === "document") {
    file.value = undefined;
    material.value = "sensitive";
    mode.value = "rules_only";
    resetPreview();
  }
  if (!dialog.value?.open) dialog.value?.showModal();
}
function close() {
  failure.value = "";
  dialog.value?.close();
  const input = dialog.value?.querySelector<HTMLInputElement>('input[type="file"]');
  if (input) input.value = "";
  preview.value = null;
  file.value = undefined;
}
function askReplace(action: () => void) {
  if (!canLoseWork.value) return action();
  afterConfirm = action;
  show("replace");
}
function replace() {
  close();
  const run = afterConfirm;
  afterConfirm = undefined;
  run?.();
}
function error(text: string) { failure.value = text; }
function saveMeta() {
  const meta = editingMeta.value;
  if (!pack.value || !meta) return;
  const prefix = newPrefix.value.trim();
  if (!meta.name.trim() || !meta.version.trim()) return error("请填写名称和版本");
  if (prefixChanged.value) {
    if (!validCode(prefix + "-1000")) return error("前缀需以文字或数字开头，最长 59 位，可含下划线、点和连字符");
    try {
      renameCodes(pack.value, new Map(affected.value.map(({ code }) =>
        [code, prefix + code.slice(oldPrefix.value.length)]
      )));
    } catch (e) {
      return error((e as Error).message);
    }
    meta.encoding_pattern = prefix + meta.encoding_pattern.slice(oldPrefix.value.length);
  }
  pack.value.meta = { ...meta, name: meta.name.trim(), version: meta.version.trim(), notes: meta.notes?.trim() || null };
  close();
}
async function run(action: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  failure.value = "";
  try {
    await action();
  } catch (e) {
    error(e instanceof Error ? e.message : "本机请求失败");
  } finally {
    busy.value = false;
  }
}
function openPack(data: Pack, id: string, kind: Source = "editor", review = false) {
  pack.value = data;
  source.value = kind;
  original.value = validated.value = JSON.stringify(data);
  activeId.value = id;
  freshImport.value = review;
  issues.value = [];
  evidence.value = [];
  reviewByIndex.value = [];
  reviewLevels.value = [];
  sourceName.value = "";
  hasReview.value = false;
  tab.value = "tree";
  version.value++;
  if (page.value === "health") page.value = "rules";
}
async function choosePack(id: string) {
  const data = await api<Pack>("/rules/packs/" + encodeURIComponent(id));
  openPack(data, id);
}
async function init() {
  packs.value = await api<Summary[]>("/rules/packs");
  projects.value = await api<Project[]>("/projects");
  await choosePack(GB);
}
function selectPack(id: string) {
  askReplace(() => run(() => choosePack(id)));
}
async function combine() {
  const overlays = [];
  if (useZJ.value && primary.value !== ZJ) overlays.push(ZJ);
  if (useGB.value && primary.value !== GB) overlays.push(GB);
  const data = await api<Pack>("/rules/compose", {
    primary: primary.value, overlays, divisions: primary.value === GB ? divisions.value : null,
  });
  openPack(data, primary.value, "editor", true);
  close();
  note("已生成项目草稿，主底板未改动");
}
const projectPath = (id: string) => "/projects/" + encodeURIComponent(id) + "/rules";
async function getTarget(): Promise<ProjectState> {
  if (savingNew.value) {
    const state = await api<ProjectState>("/projects", {
      project_id: newId.value.trim() || "project-" + crypto.randomUUID().slice(0, 12),
      name: newName.value.trim(), customer_name: customer.value.trim() || null, owner: actor.value,
    });
    projects.value.push({ name: state.name, project_id: state.project_id });
    projectChoice.value = state.project_id;
    return state;
  }
  return api<ProjectState>(projectPath(projectChoice.value));
}
async function openProject() {
  const state = await getTarget();
  project.value = state;
  if (state.pack) openPack(state.pack, "");
  else {
    await choosePack(GB);
    note("新项目尚无生效规则，可选用任意底板");
  }
  close();
}
async function verify() {
  const data = await api<{ pack: Pack }>("/rules/review", pack.value);
  pack.value = data.pack;
  validated.value = JSON.stringify(data.pack);
  note("五个区块校验通过");
}
async function publish() {
  if (!pack.value || !approved.value) return;
  const data = await api<{ pack: Pack }>("/rules/review", pack.value);
  // An existing target must have been opened first, retaining the observed revision.
  const state = savingNew.value ? await getTarget() : project.value;
  if (!state || state.project_id !== projectChoice.value) throw new Error("请先打开目标项目并核对当前规则");
  project.value = state;
  const active = await api<ProjectState>(projectPath(state.project_id) + "/publish", {
    actor: actor.value, revision: state.revision, pack: data.pack, confirmed: true,
    reason: reason.value.trim() || null, source: source.value,
  });
  project.value = active;
  openPack(active.pack!, "");
  close();
  note("规则已发布到“" + active.name + "”");
}
async function saveTeam() {
  if (!project.value) return;
  const saved = await api<Pack>(projectPath(project.value.project_id) + "/team", {
    actor: actor.value, revision: project.value.revision, pack_id: teamId.value, name: teamName.value,
  });
  packs.value = await api<Summary[]>("/rules/packs");
  close();
  note("已另存“" + saved.meta.name + "”");
}
async function importExcel() {
  const sheet = excelInput.value?.files?.[0];
  if (!sheet) return;
  excelInput.value!.value = "";
  const imported = await api<Pack>("/rules/excel/import", sheet);
  openPack(imported, "", "excel", true);
  sourceName.value = sheet.name;
  note("已校验五张工作表，发布后才会生效");
}
const getFile = (event: Event) => (event.target as HTMLInputElement).files?.[0];
async function draft() {
  if (!file.value) return;
  const fmt = file.value.name.split(".").pop()?.toLowerCase();
  if (!fmt || !["pdf", "md", "docx"].includes(fmt)) throw new Error("请选择 Markdown、DOCX 或文字版 PDF");
  const path = "/rules/drafts?" + new URLSearchParams({ fmt, material: material.value, mode: mode.value });
  const result = await api<Draft>(path, file.value, preview.value?.checksum);
  if (result.preview) {
    preview.value = result.preview;
    return;
  }
  openPack(result.pack, "", "draft", true);
  sourceName.value = file.value.name;
  issues.value = result.issues;
  evidence.value = result.evidence;
  // Keep original omissions visible through manual renames and revalidation.
  const fields: Record<string, string> = {
    code: "编码", default_industry_level: "默认级别",
    field_name_keywords: "关键词", semantic_guide: "语义指南",
  };
  const missing = Object.entries(fields).map(([key, label]) => ({
    label, codes: new Set(result.gaps[key]),
  }));
  reviewByIndex.value = result.pack.taxonomy.map(node =>
    missing.filter(item => item.codes.has(node.code)).map(item => item.label).join("、")
  );
  reviewLevels.value = result.gaps.gb_mapping ?? [];
  hasReview.value = true;
  close();
}
function beforeLeave(e: BeforeUnloadEvent) {
  if (canLoseWork.value) e.preventDefault();
}
onMounted(() => {
  window.addEventListener("beforeunload", beforeLeave);
  run(init);
});
onBeforeUnmount(() => window.removeEventListener("beforeunload", beforeLeave));
</script>

<template>
  <header class="top">
    <div class="top-inner">
      <div class="identity"><img src="./mark.svg" alt="" width="32" height="32" />数据分类分级工作台</div>
      <nav aria-label="主导航">
        <button :class="{ selected: page === 'home' }" @click="page = 'home'">项目概览</button>
        <button :class="{ selected: page === 'rules' }" @click="page = 'rules'">规则定制</button>
        <button :class="{ selected: page === 'assets' }" @click="page = 'assets'">资产发现</button>
        <button :class="{ selected: page === 'engine' }" @click="page = 'engine'">智能研判</button>
        <button :class="{ selected: page === 'review' }" @click="page = 'review'">复核校对</button>
        <button :class="{ selected: page === 'important' }" @click="page = 'important'">重要数据</button>
        <button :class="{ selected: page === 'delivery' }" @click="page = 'delivery'">合并交付</button>
      </nav>
      <button class="local-dot link" title="查看本机服务运行概况" @click="page = page === 'health' ? 'rules' : 'health'">仅本机访问</button>
      <button class="project" :disabled="busy" @click="askReplace(() => show('project'))">
        <Icon name="folder" /><span>{{ project?.name || "打开项目" }}</span><Icon name="down" />
      </button>
    </div>
  </header>
  <Health v-if="page === 'health'" />
  <ProjectHome v-else-if="page === 'home'" :project="project" @open-project="show('project')" @navigate="page = $event" @notify="note" />
  <AssetsDiscovery v-else-if="page === 'assets'" :project="project" :actor="actor" @open-project="show('project')" @notify="note" />
  <ClassificationEngine v-else-if="page === 'engine'" :project="project" :actor="actor" @open-project="show('project')" @notify="note" />
  <ReviewWorkbench v-else-if="page === 'review'" :project="project" :actor="actor" @open-project="show('project')" @notify="note" />
  <ImportantDesk v-else-if="page === 'important'" :project="project" :actor="actor" @open-project="show('project')" @notify="note" />
  <DeliveryCenter v-else-if="page === 'delivery'" :project="project" :actor="actor" @open-project="show('project')" @notify="note" />
  <main class="workspace" :hidden="page !== 'rules'" :aria-busy="busy">
    <aside class="library" :inert="busy">
      <div class="rail-title"><h2>规则库</h2><button class="link" @click="askReplace(() => show('compose'))"><Icon name="layers" />组合标准</button></div>
      <div class="shelf">
        <div class="section-title"><span>内置底板</span><small>{{ packs.length - team.length }}</small></div>
        <div class="pack-list">
          <button v-for="item in packs.filter(p => p.source === 'builtin')" :key="item.pack_id"
                  class="pack-card" :class="{ chosen: item.pack_id === activeId }"
                  @click="selectPack(item.pack_id)">
            <span class="symbol"><Icon :name="icons[item.pack_id] || 'book'" /></span>
            <span class="pack-label">{{ item.name }}<small>{{ item.base_standards[0] }}</small></span>
            <Icon v-if="activeId === item.pack_id" name="check" />
          </button>
        </div>
        <div class="section-title"><span>团队规则包</span><small>{{ team.length }}</small></div>
        <div class="pack-list">
          <button class="pack-card" v-for="item in team" :key="item.pack_id" :class="{chosen: activeId === item.pack_id}" @click="selectPack(item.pack_id)">
            <span class="symbol"><Icon name="folder" /></span><span class="pack-label">{{ item.name }}<small>v{{ item.version }}</small></span>
          </button>
          <p v-if="!team.length" class="rail-empty">项目定稿后可另存到团队库。</p>
        </div>
        <template v-if="project?.revision">
          <div class="section-title">当前项目</div>
          <button class="pack-card" @click="askReplace(() => { projectChoice = project!.project_id; run(openProject) })">
            <span class="symbol"><Icon name="back" /></span><span class="pack-label">打开生效版本<small>{{ project.name }}</small></span>
          </button>
          <button class="link team-add" :disabled="edited || !!activeId || freshImport" @click="show('team')"><Icon name="copy" />另存为团队规则包</button>
        </template>
      </div>
      <div class="rail-tools">
        <button class="side-action" @click="askReplace(() => show('document'))"><Icon name="spark" />从文档草拟<Icon name="next" /></button>
        <button class="side-action" @click="askReplace(() => excelInput?.click())"><Icon name="upload" />导入规则 Excel<Icon name="next" /></button>
        <input hidden type="file" accept=".xlsx" ref="excelInput" aria-label="选择规则工作簿" @change="run(importExcel)" />
      </div>
    </aside>

    <section class="stage">
      <div class="inline notice error" v-if="failure && !dialog?.open" role="alert">
        <Icon name="info" /><span>{{ failure }}</span>
        <button class="link" v-if="!pack" @click="run(init)">重试</button>
        <button class="link" aria-label="关闭错误提示" @click="failure = ''"><Icon name="close" /></button>
      </div>
      <template v-if="pack">
        <div class="stage-head">
          <div class="heading-line">
            <div class="node-title">
              <h1>{{ pack.meta.name }}</h1><span class="pill" :class="{ pending: canLoseWork }">{{ editorStatus }}</span>
              <button class="link" aria-label="编辑规则包信息" title="编辑规则包信息" @click="show('metadata')"><Icon name="edit" /></button>
            </div>
            <div class="inline tools">
              <button :disabled="busy" @click="run(() => download(pack!))"><Icon name="download" />导出 Excel</button>
              <button :disabled="busy" @click="run(verify)"><Icon name="valid" />校验</button>
              <button class="primary" :disabled="busy" @click="show('publish')"><Icon name="send" />发布到项目</button>
            </div>
          </div>
          <div class="stage-meta">
            <span>v{{ pack.meta.version }}</span>
            <span>{{ pack.taxonomy.length }} 个末级分类</span>
            <span>{{ pack.grading_framework.industry_levels.length }} 个级别</span>
            <span>{{ pack.escalation_and_important_rules.important_data_clues.length }} 条重要数据线索</span>
            <span class="stamp" v-if="valid"><Icon name="valid" />校验通过</span><span v-else>待校验</span>
          </div>
          <div class="standards" :title="pack.meta.notes || ''">
            <Icon name="book" /><span>{{ pack.meta.base_standards.join("　/　") }}</span>
            <button v-if="pack.meta.notes" class="link" @click="show('metadata')">口径说明</button>
          </div>
        </div>
        <section class="review-banner" v-if="sourceName">
          <div class="row-between">
            <span>{{ sourceName }} · {{ source === "draft" ? "草案须人工核对" : "Excel 已读入草稿" }}</span>
            <button class="link" v-if="issues.length || evidence.length" @click="hasReview = !hasReview">
              {{ hasReview ? "收起" : "展开" }}审校提示 ({{ issues.length }}) <Icon name="down" />
            </button>
          </div>
          <div v-if="hasReview" class="review-details">
            <p>{{ evidence.join("　/　") }}</p>
            <ul><li v-for="(issue,i) in issues" :key="i">{{ issue }}</li></ul>
          </div>
        </section>
        <div class="panel" :inert="busy">
          <nav class="tabs" aria-label="规则区块">
            <button v-for="[key,title] in tabs" :key="key" :class="{ selected: tab === key }" @click="tab = key">{{ title }}</button>
          </nav>
          <TreeEditor :visible="tab === 'tree' || tab === 'clues'" :key="version"
            :review="reviewByIndex" @removed="reviewByIndex.splice($event, 1)"
            :pack="pack" :clues="tab === 'clues'" @error="error" @toggle="tab = tab === 'tree' ? 'clues' : 'tree'" />
          <RuleTables v-if="tab !== 'tree' && tab !== 'clues'" :key="version + tab" :pack="pack" :tab="tab" :review="reviewLevels" />
        </div>
      </template>
      <div v-else-if="busy" class="empty">正在加载本机规则库…</div>
    </section>
  </main>
  <div class="toast" v-if="message" role="status"><Icon name="valid" />{{ message }}</div>
  <dialog class="modal" ref="dialog" @cancel="busy ? $event.preventDefault() : close()">
    <div class="row-between">
      <h2>{{ titles[modal] }}</h2>
      <button class="icon-only" aria-label="关闭" @click="close" :disabled="busy"><Icon name="close" /></button>
    </div>
    <form class="stack" :inert="busy" @submit.prevent>
      <template v-if="modal === 'replace'">
        <p>当前草稿尚未发布。替换后将丢失本次编辑，可取消后先导出 Excel。</p>
      </template>
      <template v-else-if="modal === 'project' || modal === 'publish'">
        <label v-if="modal === 'project' ? projects.length : project">目标项目
          <select v-model="projectChoice">
            <option value="">新建项目</option>
            <option v-for="p in projects.filter(p => modal === 'project' || p.project_id === project?.project_id)" :key="p.project_id" :value="p.project_id">{{ p.name }} · {{ p.project_id }}</option>
          </select>
        </label>
        <template v-if="savingNew">
          <label>新项目名称<input v-model="newName" placeholder="例如 · 交通数据目录梳理" required /></label>
          <div class="grid two">
            <label>客户名称<input v-model="customer" placeholder="可选，供团队版脱敏" /></label>
            <label>项目编号<input v-model="newId" placeholder="留空自动生成" /></label>
          </div>
        </template>
        <template v-if="modal === 'publish'">
          <p class="notice">将 {{ pack?.meta.name }} 的 {{ pack?.taxonomy.length }} 个分类发布到{{ currentTarget?.name || newName || "新项目" }}。{{ currentTarget && project?.revision ? "会替换原规则并记录变更。" : "内置与团队底板保持原样。" }}</p>
          <label>审校人<input v-model="actor" required /></label>
          <label>变更说明<input v-model="reason" placeholder="选填，记录调整依据" /></label>
          <label class="check"><input type="checkbox" v-model="approved" />我已核对分类、映射和措施，确认发布到此项目</label>
        </template>
      </template>
      <template v-else-if="modal === 'team'">
        <p class="quiet">另存当前项目的生效规则，剥离已登记的项目、客户、负责人和系统名称。请先检查自定义词库里是否仍有其他客户标识。</p>
        <label>团队规则包名称<input v-model="teamName" /></label>
        <label>唯一编号<input v-model="teamId" placeholder="小写字母开头，可含数字、下划线和连字符" /></label>
      </template>
      <template v-else-if="modal === 'compose'">
        <label>主底板<select v-model="primary">
          <option v-for="item in packs" :value="item.pack_id" :key="item.pack_id">{{ item.name }}</option>
        </select></label>
        <label v-if="primary === GB">国标一般数据细分
          <select v-model.number="divisions"><option v-for="n in [2,3,4]" :key="n" :value="n">{{ n }} 级 · 附录 H.{{ 5-n }}</option></select>
        </label>
        <label v-if="primary !== ZJ" class="check"><input type="checkbox" v-model="useZJ" />叠加浙江公共数据共享与开放属性</label>
        <label v-if="primary !== GB" class="check"><input type="checkbox" v-model="useGB" />用国标通用底板补充未覆盖分类</label>
        <p class="quiet">保留主底板的行业分级。辅助标准提供的条件和分类可在发布前继续修改。</p>
      </template>
      <template v-else-if="modal === 'metadata' && editingMeta">
        <label>规则包名称<input v-model="editingMeta.name" /></label>
        <div class="grid two">
          <label>版本<input v-model="editingMeta.version" /></label>
          <label v-if="oldPrefix">分类编码前缀<input v-model="newPrefix" /></label>
          <label v-else>编码格式<input v-model="editingMeta.encoding_pattern" /></label>
        </div>
        <p v-if="prefixChanged" class="notice">将同步替换 {{ affected.length }} 个以 {{ oldPrefix }}- 开头的分类编码、识别线索及重要数据引用。其他编码保持原样。</p>
        <label>口径说明<textarea rows="4" v-model="editingMeta.notes"></textarea></label>
        <p class="quiet">{{ editingMeta.base_standards.join("　/　") }}</p>
      </template>
      <template v-else-if="modal === 'document'">
        <p class="quiet">仅支持文字版 PDF、DOCX 和 Markdown，最大 12 MiB。优先读取分类、分级及措施表，缺项会列入审校提示。</p>
        <label>规则文档<input type="file" accept=".md,.docx,.pdf" @change="file = getFile($event); resetPreview()" /></label>
        <label>材料类型
          <select v-model="material" @change="mode = 'rules_only'; resetPreview()">
            <option value="sensitive">敏感或未经脱敏 · 仅本机</option>
            <option value="public">公开标准</option><option value="deidentified">已脱敏的制度</option>
          </select>
        </label>
        <label>处理方式
          <select v-model="mode" @change="resetPreview">
            <option value="rules_only">纯规则 · 不调用模型</option>
            <option value="local_ollama">本机 Ollama 辅助</option>
            <option v-if="material !== 'sensitive'" value="remote_api">已配置的远程模型 · 会外发</option>
          </select>
        </label>
        <template v-if="preview">
          <p class="notice">确认后将发送 {{ preview.batch_count }} 批章节文本与规则摘要至 {{ preview.endpoint }}（{{ preview.model }}）。{{ material === 'sensitive' ? '请确认本机处于断网环境。' : '请确认材料适合发送到该服务。' }}</p>
          <details open><summary>首批请求内容</summary><pre>{{ JSON.stringify(preview.example, null, 2) }}</pre></details>
        </template>
      </template>
      <p class="notice error" role="alert" v-if="failure">{{ failure }}</p>
      <div class="modal-actions">
        <button type="button" @click="close" :disabled="busy">取消</button>
        <button type="button" class="primary" v-if="modal === 'metadata'" @click="saveMeta">应用到草稿</button>
        <button type="button" class="primary" v-if="modal === 'replace'" @click="replace">放弃并替换</button>
        <button type="button" class="primary" v-if="modal === 'project'" :disabled="busy || (savingNew && !newName.trim())" @click="run(openProject)">{{ savingNew ? "创建项目" : "打开项目" }}</button>
        <button type="button" class="primary" v-if="modal === 'publish'" :disabled="busy || !approved || !actor.trim() || (savingNew && !newName.trim())" @click="run(publish)">确认发布</button>
        <button type="button" class="primary" v-if="modal === 'team'" :disabled="busy || !teamId || !teamName.trim()" @click="run(saveTeam)">存入团队库</button>
        <button type="button" class="primary" v-if="modal === 'compose'" :disabled="busy" @click="run(combine)">生成草稿</button>
        <button type="button" class="primary" v-if="modal === 'document'" :disabled="busy || !file" @click="run(draft)">{{ busy ? "处理中…" : preview ? "确认发送并草拟" : mode === "rules_only" ? "生成草案" : "预览模型请求" }}</button>
      </div>
    </form>
  </dialog>
</template>
