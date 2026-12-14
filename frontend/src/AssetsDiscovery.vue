<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import Icon from "./Icon.vue";
import type { ProjectState } from "./rules";
import {
  collectApi,
  DEFAULT_PORTS,
  DICT_MAPPING_LABELS,
  DIFF_LABELS,
  downloadTextFile,
  downloadUnstructuredTemplate,
  KIND_LABELS,
  type AssetFieldItem,
  type AssetTableItem,
  type CollectResponse,
  type DataSourceItem,
  type DbDialect,
  type DbEngine,
  type DdlDialect,
  type DriverInfo,
  type ParseIssueItem,
  type SqlBundle,
  type SystemItem,
  type TabularInspect,
} from "./collect";

const props = defineProps<{ project?: ProjectState; actor: string }>();
const emit = defineEmits<{ (e: "open-project"): void; (e: "notify", text: string): void }>();

type SubTab = "assets" | "offline" | "scan" | "sql";
type OfflineChannel = "ddl" | "dict" | "readonly_csv" | "unstructured";

const subTab = ref<SubTab>("assets");
const offlineChannel = ref<OfflineChannel>("ddl");
const busy = ref(false);
const errorText = ref("");
const drivers = ref<DriverInfo[]>([]);
const systems = ref<SystemItem[]>([]);
const activeSystemId = ref("");
const sources = ref<DataSourceItem[]>([]);
const tables = ref<AssetTableItem[]>([]);
const selectedTableUid = ref("");
const fields = ref<AssetFieldItem[]>([]);
const diffMode = ref(false);
const diffFilter = ref<"all" | "matched" | "mismatch" | "db_only" | "dict_only">("all");
const diffItems = ref<AssetFieldItem[]>([]);
const diffCounts = ref<Record<string, number>>({});
const tableSearch = ref("");
const tableFilter = ref<"all" | "mismatch" | "dict_only" | "db_only" | "unstructured" | "excluded">("all");

// New System modal
const sysDialog = ref<HTMLDialogElement>();
const newSysName = ref("");
const newSysLine = ref("");
const newSysMlps = ref("");
const newSysDept = ref("");
const newSysPerson = ref("");

// DDL import state
const ddlDialect = ref<DdlDialect>("auto");
const ddlOrigin = ref<"dict" | "db">("dict");
const ddlFile = ref<File>();
const lastIssues = ref<ParseIssueItem[]>([]);
const lastSummary = ref<CollectResponse["reconcile"] | null>(null);

// Dictionary Excel/CSV wizard state
const dictFile = ref<File>();
const dictFmt = ref<"xlsx" | "csv">("xlsx");
const dictOrigin = ref<"dict" | "db">("dict");
const dictInspect = ref<TabularInspect | null>(null);
const dictSheet = ref("");
const dictMapping = ref<Record<string, string | null>>({});
const dictFillDown = ref(true);

// Readonly CSV import state
const csvDbType = ref<DbEngine>("mysql");
const readonlyCsvFile = ref<File>();

// Unstructured import state
const unstructFile = ref<File>();

// Direct scan state
const scanDbType = ref<DbEngine>("mysql");
const scanHost = ref("127.0.0.1");
const scanPort = ref<number>(3306);
const scanDatabase = ref("");
const scanUser = ref("");
const scanPassword = ref("");
const scanSchemas = ref("");
const scanCompatMode = ref<"pg" | "oracle">("pg");
const scanOracleThick = ref(false);
const samplingEnabled = ref(false);
const samplingConfirmed = ref(false);
const sampleRows = ref(50);
const sampleTimeout = ref(5);
const driverFallback = ref<CollectResponse | null>(null);

// SQL Script library state
const sqlDialect = ref<DbDialect>("mysql");
const sqlSchemas = ref("");
const sqlBundle = ref<SqlBundle | null>(null);

const activeSystem = computed(() => systems.value.find(s => s.id === activeSystemId.value));
const selectedTable = computed(() => tables.value.find(t => t.table_uid === selectedTableUid.value));
const canScan = computed(() =>
  !!activeSystemId.value &&
  !!scanHost.value.trim() &&
  !!scanDatabase.value.trim() &&
  !!scanUser.value.trim() &&
  (!samplingEnabled.value || samplingConfirmed.value)
);

const sqlDialectOptions: [DbDialect, string][] = [
  ["mysql", "MySQL / MariaDB"],
  ["postgres", "PostgreSQL"],
  ["oracle", "Oracle (11g / 12c+)"],
  ["sqlserver", "SQL Server"],
  ["dm", "达梦 DM8"],
  ["kingbase_pg", "人大金仓 KingbaseES（PG 兼容模式）"],
  ["kingbase_oracle", "人大金仓 KingbaseES（Oracle 兼容模式）"],
];

const pid = () => encodeURIComponent(props.project!.project_id);
const sid = () => encodeURIComponent(activeSystemId.value);

async function run(action: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  errorText.value = "";
  try {
    await action();
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : "操作失败，请检查参数";
  } finally {
    busy.value = false;
  }
}

async function loadDrivers() {
  drivers.value = await collectApi<DriverInfo[]>("/collect/drivers");
}

async function loadSqlScript() {
  const schemas = sqlSchemas.value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
  sqlBundle.value = await collectApi<SqlBundle>("/collect/sql-script", {
    body: { dialect: sqlDialect.value, schemas },
  });
}

async function loadSystems() {
  if (!props.project) {
    systems.value = [];
    activeSystemId.value = "";
    return;
  }
  systems.value = await collectApi<SystemItem[]>(`/projects/${pid()}/systems`);
  if (!systems.value.some(s => s.id === activeSystemId.value)) {
    activeSystemId.value = systems.value[0]?.id || "";
  }
  if (activeSystemId.value) {
    await loadSystemData();
  } else {
    sources.value = [];
    tables.value = [];
    fields.value = [];
    diffItems.value = [];
  }
}

async function loadSystemData() {
  if (!props.project || !activeSystemId.value) return;
  const params = new URLSearchParams({ system_id: activeSystemId.value });
  if (tableSearch.value.trim()) params.set("search", tableSearch.value.trim());
  if (tableFilter.value === "excluded") params.set("excluded", "1");
  else if (tableFilter.value === "mismatch" || tableFilter.value === "dict_only" || tableFilter.value === "db_only") {
    params.set("diff_status", tableFilter.value);
  }

  const [srcList, tblList, diffRes] = await Promise.all([
    collectApi<DataSourceItem[]>(`/projects/${pid()}/sources?system_id=${sid()}`),
    collectApi<AssetTableItem[]>(`/projects/${pid()}/assets/tables?${params}`),
    collectApi<{ counts: Record<string, number>; items: AssetFieldItem[] }>(
      `/projects/${pid()}/assets/diffs?system_id=${sid()}&status=${diffFilter.value}`
    ),
  ]);
  sources.value = srcList;
  tables.value = tableFilter.value === "unstructured"
    ? tblList.filter(t => ["file", "api", "derived"].includes(t.asset_kind))
    : tblList;
  diffCounts.value = diffRes.counts;
  diffItems.value = diffRes.items;
  if (!tables.value.some(t => t.table_uid === selectedTableUid.value)) {
    selectedTableUid.value = tables.value[0]?.table_uid || "";
  }
  if (selectedTableUid.value) {
    fields.value = await collectApi<AssetFieldItem[]>(
      `/projects/${pid()}/assets/tables/${encodeURIComponent(selectedTableUid.value)}/fields`
    );
  } else {
    fields.value = [];
  }
}

async function selectTable(uid: string) {
  selectedTableUid.value = uid;
  if (!props.project || !uid) {
    fields.value = [];
    return;
  }
  fields.value = await collectApi<AssetFieldItem[]>(
    `/projects/${pid()}/assets/tables/${encodeURIComponent(uid)}/fields`
  );
}

function openCreateSystem() {
  newSysName.value = newSysLine.value = newSysMlps.value = newSysDept.value = newSysPerson.value = "";
  sysDialog.value?.showModal();
}

async function createSystem() {
  if (!props.project || !newSysName.value.trim()) return;
  const created = await collectApi<SystemItem>(`/projects/${pid()}/systems`, {
    body: {
      name: newSysName.value.trim(),
      business_line: newSysLine.value.trim() || null,
      mlps_level: newSysMlps.value.trim() || null,
      owner_dept: newSysDept.value.trim() || null,
      owner_person: newSysPerson.value.trim() || null,
    },
  });
  sysDialog.value?.close();
  systems.value.push(created);
  activeSystemId.value = created.id;
  await loadSystemData();
  emit("notify", `已创建业务系统“${created.name}”`);
}

function afterImport(res: CollectResponse, label: string) {
  lastIssues.value = res.result?.issues || [];
  lastSummary.value = res.reconcile || null;
  const r = res.reconcile;
  if (r) {
    const suffix = r.reconciled
      ? `（已完成字典/实库对账，差异 ${r.field_diffs.mismatch || 0}、仅字典软排除 ${r.soft_excluded_fields}）`
      : `（累计 ${r.tables_total} 表 / ${r.fields_total} 字段）`;
    emit("notify", `${label}成功${suffix}`);
  }
}

async function submitDdl() {
  if (!props.project || !activeSystemId.value || !ddlFile.value) return;
  const q = new URLSearchParams({
    dialect: ddlDialect.value,
    origin: ddlOrigin.value,
    filename: ddlFile.value.name,
    actor: props.actor || "本机操作员",
  });
  const res = await collectApi<CollectResponse>(
    `/projects/${pid()}/systems/${sid()}/collect/ddl?${q}`,
    { body: ddlFile.value }
  );
  afterImport(res, "DDL 导入");
  await loadSystems();
}

async function onPickDictFile(event: Event) {
  const picked = (event.target as HTMLInputElement).files?.[0];
  if (!picked || !props.project || !activeSystemId.value) return;
  const ext = picked.name.split(".").pop()?.toLowerCase();
  if (ext !== "xlsx" && ext !== "csv") {
    errorText.value = "数据字典仅支持 .xlsx 或 .csv 文件";
    return;
  }
  dictFile.value = picked;
  dictFmt.value = ext;
  await run(() => inspectDict(undefined));
}

async function inspectDict(sheet?: string) {
  if (!props.project || !activeSystemId.value || !dictFile.value) return;
  const q = new URLSearchParams({ fmt: dictFmt.value, mode: "dict" });
  if (sheet) q.set("sheet", sheet);
  const info = await collectApi<TabularInspect>(
    `/projects/${pid()}/systems/${sid()}/collect/tabular/inspect?${q}`,
    { body: dictFile.value }
  );
  dictInspect.value = info;
  dictSheet.value = info.active_sheet;
  dictMapping.value = { ...info.effective_mapping };
}

async function submitDict() {
  if (!props.project || !activeSystemId.value || !dictFile.value || !dictInspect.value) return;
  const q = new URLSearchParams({
    fmt: dictFmt.value,
    origin: dictOrigin.value,
    filename: dictFile.value.name,
    actor: props.actor || "本机操作员",
  });
  const res = await collectApi<CollectResponse>(
    `/projects/${pid()}/systems/${sid()}/collect/dict?${q}`,
    {
      body: dictFile.value,
      collectOptions: {
        mapping: dictMapping.value,
        sheet: dictSheet.value,
        header_row: dictInspect.value.header_row,
        fill_down_table: dictFillDown.value,
      },
    }
  );
  afterImport(res, "数据字典导入");
  await loadSystems();
}

async function submitReadonlyCsv() {
  if (!props.project || !activeSystemId.value || !readonlyCsvFile.value) return;
  const q = new URLSearchParams({
    db_type: csvDbType.value,
    filename: readonlyCsvFile.value.name,
    actor: props.actor || "本机操作员",
  });
  const res = await collectApi<CollectResponse>(
    `/projects/${pid()}/systems/${sid()}/collect/readonly-csv?${q}`,
    { body: readonlyCsvFile.value }
  );
  afterImport(res, "只读 SQL CSV 回导");
  await loadSystems();
}

async function submitUnstructured() {
  if (!props.project || !activeSystemId.value || !unstructFile.value) return;
  const ext = unstructFile.value.name.split(".").pop()?.toLowerCase();
  if (ext !== "xlsx" && ext !== "csv") {
    errorText.value = "请选择 .xlsx 或 .csv 格式的非结构化/接口清单";
    return;
  }
  const q = new URLSearchParams({
    fmt: ext,
    filename: unstructFile.value.name,
    actor: props.actor || "本机操作员",
  });
  const res = await collectApi<CollectResponse>(
    `/projects/${pid()}/systems/${sid()}/collect/unstructured?${q}`,
    { body: unstructFile.value }
  );
  afterImport(res, "非结构化/接口纳管");
  await loadSystems();
}

async function submitDirectScan() {
  if (!props.project || !activeSystemId.value || !canScan.value) return;
  driverFallback.value = null;
  const schemas = scanSchemas.value.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
  const res = await collectApi<CollectResponse>(
    `/projects/${pid()}/systems/${sid()}/collect/scan`,
    {
      body: {
        db_type: scanDbType.value,
        host: scanHost.value.trim(),
        port: scanPort.value,
        database: scanDatabase.value.trim(),
        username: scanUser.value.trim(),
        password: scanPassword.value,
        schemas,
        compat_mode: scanCompatMode.value,
        oracle_thick: scanOracleThick.value,
        sampling_enabled: samplingEnabled.value,
        sampling_confirmed: samplingConfirmed.value,
        sample_rows: sampleRows.value,
        sample_timeout: sampleTimeout.value,
        actor: props.actor || "本机操作员",
      },
    }
  );
  // Immediately wipe password from component state after request finishes
  scanPassword.value = "";
  if (res.status === "driver_missing") {
    driverFallback.value = res;
    emit("notify", "未检测到外置驱动，已自动生成只读导出 SQL 降级方案");
    return;
  }
  afterImport(res, "只读库扫描");
  await loadSystems();
  subTab.value = "assets";
}

async function toggleExclude(entity: "assets_tables" | "assets_fields", uid: string, excluded: boolean) {
  if (!props.project) return;
  await collectApi(`/projects/${pid()}/assets/exclude`, {
    body: {
      entity,
      uid,
      excluded,
      reason: excluded ? "人工软排除（资产发现复核）" : "人工取消软排除",
      actor: props.actor || "本机操作员",
    },
  });
  await loadSystems();
  emit("notify", excluded ? "已标记软排除并写入留痕" : "已恢复纳入清单并写入留痕");
}

async function copySql(sql: string) {
  await navigator.clipboard.writeText(sql);
  emit("notify", "只读 SQL 脚本已复制到剪贴板");
}

watch(scanDbType, (engine) => {
  scanPort.value = DEFAULT_PORTS[engine];
  driverFallback.value = null;
});
watch(samplingEnabled, (enabled) => {
  if (!enabled) samplingConfirmed.value = false;
});
watch(sqlDialect, () => run(loadSqlScript));
watch(() => props.project?.project_id, () => run(loadSystems));
watch([activeSystemId, tableFilter, diffFilter], () => run(loadSystemData));

onMounted(() => {
  run(async () => {
    await Promise.all([loadDrivers(), loadSqlScript(), loadSystems()]);
  });
});
</script>

<template>
  <main class="workspace assets-workspace" :aria-busy="busy">
    <aside class="library" :inert="busy">
      <div class="rail-title">
        <h2>业务系统</h2>
        <button v-if="project" class="link" @click="openCreateSystem"><Icon name="plus" />新建</button>
      </div>
      <div v-if="!project" class="rail-empty">请先在右上角打开或新建项目。</div>
      <div v-else class="shelf">
        <div class="section-title"><span>系统清单</span><small>{{ systems.length }}</small></div>
        <div class="pack-list">
          <button
            v-for="sys in systems"
            :key="sys.id"
            class="pack-card"
            :class="{ chosen: sys.id === activeSystemId }"
            @click="activeSystemId = sys.id"
          >
            <span class="symbol"><Icon name="database" /></span>
            <span class="pack-label">
              {{ sys.name }}
              <small>{{ sys.active_table_count }} 表 · {{ sys.active_field_count }} 字段</small>
            </span>
            <span v-if="sys.diff_counts.mismatch + sys.diff_counts.dict_only > 0" class="pill pending">差异</span>
          </button>
          <p v-if="!systems.length" class="rail-empty">尚未添加业务系统，点击上方“新建”开始导入资产。</p>
        </div>

        <template v-if="sources.length">
          <div class="section-title"><span>近期采集记录</span><small>{{ sources.length }}</small></div>
          <div class="source-list">
            <div v-for="src in sources.slice(0, 8)" :key="src.id" class="source-chip">
              <div class="row-between">
                <strong>{{ src.source_type }}</strong>
                <span class="pill" :class="{ pending: src.sampling_enabled === 1 }">
                  {{ src.sampling_enabled === 1 ? "已抽样" : "仅元数据" }}
                </span>
              </div>
              <small>{{ src.display_target || "离线导入" }}</small>
            </div>
          </div>
        </template>
      </div>
      <div class="rail-tools">
        <button class="side-action" @click="subTab = 'sql'"><Icon name="terminal" />只读 SQL 脚本库<Icon name="next" /></button>
        <button class="side-action" @click="run(() => downloadUnstructuredTemplate())"><Icon name="download" />非结构化模板<Icon name="next" /></button>
      </div>
    </aside>

    <section class="stage">
      <div class="inline notice error" v-if="errorText" role="alert">
        <Icon name="info" /><span>{{ errorText }}</span>
        <button class="link" @click="errorText = ''"><Icon name="close" /></button>
      </div>

      <div v-if="!project" class="panel empty" style="align-items:center;justify-content:center;gap:14px;padding:60px 24px">
        <Icon name="folder" style="width:36px;height:36px;color:var(--teal)" />
        <h2>先打开或新建项目，再开展资产发现与对账</h2>
        <p class="quiet">所有离线导入、只读扫描与字典实库对账结果都隔离保存在当前项目的 project.db 与 journal.jsonl 中。</p>
        <button class="primary" @click="emit('open-project')">打开或新建项目</button>
      </div>

      <template v-else>
        <div class="stage-head">
          <div class="heading-line">
            <div class="node-title">
              <h1>{{ activeSystem?.name || "资产发现中心" }}</h1>
              <span v-if="activeSystem?.mlps_level" class="pill">{{ activeSystem.mlps_level }}</span>
              <span v-if="activeSystem?.business_line" class="pill">{{ activeSystem.business_line }}</span>
            </div>
            <div class="inline tools">
              <button @click="openCreateSystem"><Icon name="plus" />新建系统</button>
              <button v-if="activeSystem" class="primary" @click="subTab = 'offline'"><Icon name="upload" />导入资产</button>
            </div>
          </div>
          <div v-if="activeSystem" class="stage-meta">
            <span>有效表/资产 {{ activeSystem.active_table_count }} / {{ activeSystem.table_count }}</span>
            <span>有效字段 {{ activeSystem.active_field_count }} / {{ activeSystem.field_count }}</span>
            <span>对账一致 {{ activeSystem.diff_counts.matched }}</span>
            <span>类型/注释差异 {{ activeSystem.diff_counts.mismatch }}</span>
            <span>仅实库 {{ activeSystem.diff_counts.db_only }}</span>
            <span>仅字典软排除 {{ activeSystem.diff_counts.dict_only }}</span>
          </div>
        </div>

        <div class="panel" :inert="busy">
          <nav class="tabs" aria-label="资产发现功能">
            <button :class="{ selected: subTab === 'assets' }" @click="subTab = 'assets'">资产与对账</button>
            <button :class="{ selected: subTab === 'offline' }" @click="subTab = 'offline'">离线导入</button>
            <button :class="{ selected: subTab === 'scan' }" @click="subTab = 'scan'">直连只读扫描</button>
            <button :class="{ selected: subTab === 'sql' }" @click="subTab = 'sql'">只读 SQL 脚本库</button>
          </nav>

          <!-- Tab 1: Assets & Diff View -->
          <div v-if="subTab === 'assets'" class="scroll-page stack">
            <div v-if="!activeSystem" class="empty quiet">请先新建一个业务系统。</div>
            <template v-else>
              <div class="row-between" style="flex-wrap:wrap;gap:12px">
                <div class="inline" style="flex-wrap:wrap">
                  <button :class="{ primary: !diffMode }" @click="diffMode = false"><Icon name="table" />按表浏览</button>
                  <button :class="{ primary: diffMode }" @click="diffMode = true"><Icon name="layers" />字段对账差异表</button>
                </div>
                <div v-if="!diffMode" class="inline" style="flex-wrap:wrap">
                  <input v-model="tableSearch" type="search" placeholder="搜索表名或注释…" style="width:200px" @keyup.enter="run(loadSystemData)" />
                  <select v-model="tableFilter" class="fit">
                    <option value="all">全部状态</option>
                    <option value="mismatch">对账有差异 (mismatch)</option>
                    <option value="dict_only">仅字典软排除 (dict_only)</option>
                    <option value="db_only">仅实库新增 (db_only)</option>
                    <option value="unstructured">非结构化文件 / 接口</option>
                    <option value="excluded">已软排除资产</option>
                  </select>
                </div>
                <div v-else class="inline">
                  <select v-model="diffFilter" class="fit">
                    <option value="all">全部已对账字段</option>
                    <option value="mismatch">仅看差异 ({{ diffCounts.mismatch || 0 }})</option>
                    <option value="dict_only">仅看字典多余 ({{ diffCounts.dict_only || 0 }})</option>
                    <option value="db_only">仅看实库新增 ({{ diffCounts.db_only || 0 }})</option>
                    <option value="matched">仅看一致 ({{ diffCounts.matched || 0 }})</option>
                  </select>
                </div>
              </div>

              <!-- By-table view -->
              <div v-if="!diffMode" class="assets-split">
                <div class="table-rail">
                  <div v-if="!tables.length" class="empty quiet">暂无匹配的资产表，请前往“离线导入”或“直连只读扫描”。</div>
                  <button
                    v-for="tbl in tables"
                    :key="tbl.table_uid"
                    class="table-card"
                    :class="{ chosen: tbl.table_uid === selectedTableUid, excluded: tbl.excluded === 1 }"
                    @click="run(() => selectTable(tbl.table_uid))"
                  >
                    <div class="row-between">
                      <strong>{{ tbl.schema_name ? `${tbl.schema_name}.` : "" }}{{ tbl.table_name }}</strong>
                      <span v-if="tbl.dict_diff_status" class="diff-badge" :class="tbl.dict_diff_status">
                        {{ DIFF_LABELS[tbl.dict_diff_status] }}
                      </span>
                    </div>
                    <small>{{ tbl.table_comment || tbl.asset_desc || KIND_LABELS[tbl.asset_kind] }}</small>
                    <div class="row-between" style="margin-top:4px">
                      <small>{{ KIND_LABELS[tbl.asset_kind] }} · {{ tbl.field_count }} 字段</small>
                      <small v-if="tbl.excluded === 1" style="color:#aa4741">已软排除</small>
                      <small v-else-if="tbl.row_count_est !== null">约 {{ tbl.row_count_est.toLocaleString() }} 行</small>
                    </div>
                  </button>
                </div>

                <div class="field-detail">
                  <template v-if="selectedTable">
                    <div class="editor-head row-between">
                      <div>
                        <h2>{{ selectedTable.schema_name ? `${selectedTable.schema_name}.` : "" }}{{ selectedTable.table_name }}</h2>
                        <p class="quiet">{{ selectedTable.table_comment || selectedTable.asset_desc || "无注释" }}
                          <span v-if="selectedTable.storage_location"> · {{ selectedTable.storage_location }}</span>
                        </p>
                      </div>
                      <button
                        v-if="selectedTable.excluded === 0"
                        class="subtle danger"
                        @click="run(() => toggleExclude('assets_tables', selectedTable!.table_uid, true))"
                      >软排除该资产</button>
                      <button
                        v-else
                        class="link"
                        @click="run(() => toggleExclude('assets_tables', selectedTable!.table_uid, false))"
                      >取消软排除（恢复纳入）</button>
                    </div>

                    <div v-if="!fields.length" class="inset quiet">
                      {{ ["file", "api", "derived"].includes(selectedTable.asset_kind)
                        ? "非结构化文件/接口为无字段一等资产，后续将在研判流水线中基于名称与业务描述独立定级。"
                        : "该表暂无字段明细。" }}
                    </div>

                    <div v-else class="table-scroll">
                      <table class="asset-table">
                        <thead>
                          <tr>
                            <th style="width:160px">字段名</th>
                            <th style="width:150px">生效类型（字典 / 实库）</th>
                            <th>生效注释（字典 / 实库）</th>
                            <th style="width:150px">内存抽样特征</th>
                            <th style="width:95px">对账状态</th>
                            <th style="width:88px">操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          <tr v-for="fld in fields" :key="fld.field_uid" :class="{ mutedrow: fld.excluded === 1 }">
                            <td>
                              <strong>{{ fld.column_name }}</strong>
                              <small v-if="fld.is_pk">PK</small>
                              <small v-if="fld.excluded === 1" style="color:#aa4741">已排除</small>
                            </td>
                            <td>
                              {{ fld.data_type || "-" }}
                              <small v-if="fld.dict_data_type && fld.db_data_type && fld.dict_data_type !== fld.db_data_type">
                                字典: {{ fld.dict_data_type }} / 实库: {{ fld.db_data_type }}
                              </small>
                            </td>
                            <td>
                              {{ fld.column_comment || "-" }}
                              <small v-if="fld.dict_comment && fld.db_comment && fld.dict_comment !== fld.db_comment">
                                字典: {{ fld.dict_comment }} ｜ 实库: {{ fld.db_comment }}
                              </small>
                            </td>
                            <td>
                              <div class="chips" v-if="fld.sample_pattern_tags.length">
                                <span v-for="tag in fld.sample_pattern_tags" :key="tag">{{ tag }}</span>
                              </div>
                              <small v-else>-</small>
                            </td>
                            <td>
                              <span v-if="fld.dict_diff_status" class="diff-badge" :class="fld.dict_diff_status">
                                {{ DIFF_LABELS[fld.dict_diff_status] }}
                              </span>
                              <small v-else>未对账</small>
                            </td>
                            <td>
                              <button
                                v-if="fld.excluded === 0"
                                class="link danger"
                                @click="run(() => toggleExclude('assets_fields', fld.field_uid, true))"
                              >软排除</button>
                              <button
                                v-else
                                class="link"
                                @click="run(() => toggleExclude('assets_fields', fld.field_uid, false))"
                              >恢复</button>
                            </td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  </template>
                  <div v-else class="empty quiet">在左侧选择一张表或资产查看详情。</div>
                </div>
              </div>

              <!-- Flat Diff View -->
              <div v-else class="table-scroll">
                <div v-if="!diffItems.length" class="empty quiet">当前系统尚未产生字典与实库对账差异（先导入字典再扫描或回导实库 CSV 即可自动对账）。</div>
                <table v-else class="asset-table">
                  <thead>
                    <tr>
                      <th style="width:170px">库表</th>
                      <th style="width:130px">字段</th>
                      <th style="width:90px">状态</th>
                      <th style="width:150px">字典类型 / 实库类型</th>
                      <th>字典注释 / 实库注释 → 生效注释</th>
                      <th style="width:90px">排除状态</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="item in diffItems" :key="item.field_uid" :class="{ mutedrow: item.excluded === 1 }">
                      <td>{{ item.schema_name ? `${item.schema_name}.` : "" }}{{ item.table_name }}</td>
                      <td><strong>{{ item.column_name }}</strong></td>
                      <td><span class="diff-badge" :class="item.dict_diff_status || ''">{{ DIFF_LABELS[item.dict_diff_status || ""] }}</span></td>
                      <td>
                        {{ item.dict_data_type || "-" }} / {{ item.db_data_type || "-" }}
                        <small>生效：{{ item.data_type || "-" }}</small>
                      </td>
                      <td>
                        字典：{{ item.dict_comment || "(空)" }} ｜ 实库：{{ item.db_comment || "(空)" }}
                        <small>生效：{{ item.column_comment || "(空)" }}</small>
                      </td>
                      <td>
                        <button
                          v-if="item.excluded === 1"
                          class="link"
                          @click="run(() => toggleExclude('assets_fields', item.field_uid, false))"
                        >取消排除</button>
                        <button
                          v-else
                          class="link danger"
                          @click="run(() => toggleExclude('assets_fields', item.field_uid, true))"
                        >软排除</button>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
          </div>

          <!-- Tab 2: Offline Import -->
          <div v-else-if="subTab === 'offline'" class="scroll-page stack">
            <div v-if="!activeSystem" class="empty quiet">请先在左侧新建或选择一个业务系统。</div>
            <template v-else>
              <div class="inline" style="flex-wrap:wrap">
                <button :class="{ primary: offlineChannel === 'ddl' }" @click="offlineChannel = 'ddl'">DDL SQL 导入</button>
                <button :class="{ primary: offlineChannel === 'dict' }" @click="offlineChannel = 'dict'">数据字典 Excel / CSV</button>
                <button :class="{ primary: offlineChannel === 'readonly_csv' }" @click="offlineChannel = 'readonly_csv'">只读 SQL 导出 CSV</button>
                <button :class="{ primary: offlineChannel === 'unstructured' }" @click="offlineChannel = 'unstructured'">非结构化文件 / 接口</button>
              </div>

              <!-- DDL -->
              <div v-if="offlineChannel === 'ddl'" class="inset stack">
                <p class="quiet">支持 MySQL、PostgreSQL、Oracle、SQL Server、达梦 DM8、人大金仓建表语句。无法解析的异常语句将自动隔离至异常队列，不阻塞其余表导入。</p>
                <div class="grid three">
                  <label>SQL 方言
                    <select v-model="ddlDialect">
                      <option value="auto">自动识别方言</option>
                      <option value="mysql">MySQL / MariaDB</option>
                      <option value="postgres">PostgreSQL</option>
                      <option value="oracle">Oracle</option>
                      <option value="sqlserver">SQL Server</option>
                      <option value="dm">达梦 DM8</option>
                      <option value="kingbase">人大金仓</option>
                    </select>
                  </label>
                  <label>对账口径归属
                    <select v-model="ddlOrigin">
                      <option value="dict">作为数据字典 / 设计态导入</option>
                      <option value="db">作为实库导出结构导入（触发对账）</option>
                    </select>
                  </label>
                  <label>选择 DDL SQL 文件
                    <input type="file" accept=".sql,.ddl,.txt" @change="ddlFile = ($event.target as HTMLInputElement).files?.[0]" />
                  </label>
                </div>
                <div class="inline">
                  <button class="primary" :disabled="!ddlFile || busy" @click="run(submitDdl)"><Icon name="upload" />解析并导入 DDL</button>
                </div>
              </div>

              <!-- Dictionary Excel / CSV Wizard -->
              <div v-else-if="offlineChannel === 'dict'" class="inset stack">
                <p class="quiet">支持任意列头顺序的 Excel (.xlsx) 或 CSV 数据字典；确认导入后将自动记忆本次列映射，同项目后续导入免重复配置。</p>
                <div class="grid two">
                  <label>选择数据字典文件（.xlsx / .csv）
                    <input type="file" accept=".xlsx,.csv" @change="onPickDictFile" />
                  </label>
                  <label>对账口径归属
                    <select v-model="dictOrigin">
                      <option value="dict">作为数据字典导入</option>
                      <option value="db">作为实库清单导入（触发对账）</option>
                    </select>
                  </label>
                </div>

                <template v-if="dictInspect">
                  <div class="row-between" style="flex-wrap:wrap">
                    <div class="inline">
                      <span class="pill">检测到 {{ dictInspect.total_rows }} 行 · 表头第 {{ dictInspect.header_row }} 行</span>
                      <span v-if="dictInspect.remembered_mapping" class="pill">已自动复用项目记忆映射</span>
                    </div>
                    <label v-if="dictInspect.sheets.length > 1" class="inline">工作表
                      <select v-model="dictSheet" class="fit" @change="run(() => inspectDict(dictSheet))">
                        <option v-for="s in dictInspect.sheets" :key="s" :value="s">{{ s }}</option>
                      </select>
                    </label>
                  </div>

                  <div class="grid three">
                    <label v-for="[key, label] in DICT_MAPPING_LABELS" :key="key">
                      {{ label }}
                      <select v-model="dictMapping[key]">
                        <option :value="null">（不映射）</option>
                        <option v-for="h in dictInspect.headers" :key="h" :value="h">{{ h }}</option>
                      </select>
                    </label>
                  </div>

                  <label class="check">
                    <input type="checkbox" v-model="dictFillDown" />
                    空表名行自动沿用上一行表名（适配合并单元格格式的数据字典）
                  </label>

                  <details>
                    <summary>前 5 行列头预览（仅用于核对列映射）</summary>
                    <div class="table-scroll" style="padding:12px">
                      <table class="asset-table">
                        <thead><tr><th v-for="h in dictInspect.headers" :key="h">{{ h }}</th></tr></thead>
                        <tbody>
                          <tr v-for="(r, idx) in dictInspect.preview_rows" :key="idx">
                            <td v-for="(cell, ci) in r" :key="ci">{{ cell }}</td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  </details>

                  <div class="inline">
                    <button class="primary" :disabled="!dictMapping.table_name || !dictMapping.column_name || busy" @click="run(submitDict)">
                      <Icon name="check" />确认映射并导入字典
                    </button>
                  </div>
                </template>
              </div>

              <!-- Readonly SQL CSV -->
              <div v-else-if="offlineChannel === 'readonly_csv'" class="inset stack">
                <p class="quiet">导入客户运维执行工作台「只读 SQL 脚本库」后导出的 CSV/TSV 文件。系统将以实库权威口径入库，并与已导入的数据字典自动完成字段级对账。</p>
                <div class="grid two">
                  <label>来源数据库类型
                    <select v-model="csvDbType">
                      <option value="mysql">MySQL / MariaDB</option>
                      <option value="postgres">PostgreSQL</option>
                      <option value="oracle">Oracle</option>
                      <option value="sqlserver">SQL Server</option>
                      <option value="dm">达梦 DM8</option>
                      <option value="kingbase">人大金仓 KingbaseES</option>
                    </select>
                  </label>
                  <label>选择运维导出的 CSV / TSV 文件
                    <input type="file" accept=".csv,.tsv,.txt" @change="readonlyCsvFile = ($event.target as HTMLInputElement).files?.[0]" />
                  </label>
                </div>
                <div class="inline">
                  <button class="primary" :disabled="!readonlyCsvFile || busy" @click="run(submitReadonlyCsv)"><Icon name="upload" />回导实库元数据并对账</button>
                  <button @click="subTab = 'sql'">查看/下载只读导出 SQL</button>
                </div>
              </div>

              <!-- Unstructured & API -->
              <div v-else class="inset stack">
                <p class="quiet">将文件目录、非结构化文档集、数据接口（API）及衍生数据集通过标准表格纳入资产台账，不参与关系库 dict_only 排除。</p>
                <div class="inline" style="flex-wrap:wrap">
                  <button @click="run(() => downloadUnstructuredTemplate())"><Icon name="download" />下载标准导入模板 (.xlsx)</button>
                  <input type="file" accept=".xlsx,.csv" style="width:auto" @change="unstructFile = ($event.target as HTMLInputElement).files?.[0]" />
                  <button class="primary" :disabled="!unstructFile || busy" @click="run(submitUnstructured)"><Icon name="upload" />导入非结构化/接口清单</button>
                </div>
              </div>

              <!-- Last Import Summary & Quarantined Issues -->
              <div v-if="lastSummary" class="notice">
                本次入库：新增表 {{ lastSummary.tables_created }}、更新表 {{ lastSummary.tables_updated }}，新增字段 {{ lastSummary.fields_created }}、更新字段 {{ lastSummary.fields_updated }}。
                <template v-if="lastSummary.reconciled">
                  对账结果：一致 {{ lastSummary.field_diffs.matched || 0 }}、差异 {{ lastSummary.field_diffs.mismatch || 0 }}、仅实库 {{ lastSummary.field_diffs.db_only || 0 }}、仅字典自动软排除 {{ lastSummary.field_diffs.dict_only || 0 }}。
                </template>
              </div>
              <div v-if="lastIssues.length" class="review-banner">
                <strong>异常解析隔离队列（{{ lastIssues.length }} 条，未阻塞正常表入库）</strong>
                <ul class="review-details">
                  <li v-for="iss in lastIssues" :key="iss.index">
                    第 {{ iss.line_start || "-" }} 行：{{ iss.error }} — <code>{{ iss.statement_preview }}</code>
                  </li>
                </ul>
              </div>
            </template>
          </div>

          <!-- Tab 3: Direct Read-only Scan -->
          <div v-else-if="subTab === 'scan'" class="scroll-page stack">
            <div class="driver-grid">
              <div v-for="drv in drivers" :key="drv.db_type" class="driver-card" :class="{ missing: !drv.available }">
                <div class="row-between">
                  <strong>{{ drv.label }}</strong>
                  <span class="pill" :class="{ pending: !drv.available }">
                    {{ drv.available ? "已就绪" : "外置缺失" }}
                  </span>
                </div>
                <small>{{ drv.driver_name }} · {{ drv.detail }}</small>
              </div>
            </div>

            <div v-if="!activeSystem" class="empty quiet">请先在左侧新建或选择一个业务系统。</div>
            <div v-else class="inset stack">
              <div class="grid three">
                <label>数据库类型
                  <select v-model="scanDbType">
                    <option value="mysql">MySQL / MariaDB（内置）</option>
                    <option value="postgres">PostgreSQL（内置）</option>
                    <option value="oracle">Oracle（12c+ 内置 Thin）</option>
                    <option value="sqlserver">SQL Server（内置）</option>
                    <option value="dm">达梦 DM8（外置 drivers/dm）</option>
                    <option value="kingbase">人大金仓（外置 drivers/kingbase）</option>
                  </select>
                </label>
                <label>主机地址<input v-model="scanHost" placeholder="例如 10.10.1.20" /></label>
                <label>端口<input v-model.number="scanPort" type="number" min="1" max="65535" /></label>
              </div>
              <div class="grid three">
                <label>数据库名 / 服务名<input v-model="scanDatabase" placeholder="如 app_db 或 ORCL" /></label>
                <label>只读账号<input v-model="scanUser" placeholder="建议使用只读元数据账号" /></label>
                <label>密码（仅本次内存使用，绝不落盘）<input v-model="scanPassword" type="password" autocomplete="off" /></label>
              </div>
              <div class="grid two">
                <label>限定 Schema（可选，多个以逗号分隔，留空扫全部业务 Schema）
                  <input v-model="scanSchemas" placeholder="例如 app_db, hr_schema" />
                </label>
                <label v-if="scanDbType === 'kingbase'">人大金仓兼容模式
                  <select v-model="scanCompatMode">
                    <option value="pg">PostgreSQL 兼容模式</option>
                    <option value="oracle">Oracle 兼容模式</option>
                  </select>
                </label>
                <label v-else-if="scanDbType === 'oracle'" class="check" style="align-self:end">
                  <input type="checkbox" v-model="scanOracleThick" />
                  启用 Oracle 11g Thick 模式（需外置 Instant Client）
                </label>
              </div>

              <div class="sampling-box stack">
                <label class="check">
                  <input type="checkbox" v-model="samplingEnabled" />
                  <strong>启用内存小样本特征抽样（默认关闭）</strong>
                </label>
                <template v-if="samplingEnabled">
                  <div class="grid two">
                    <label>每表抽样行数（默认 50，硬上限 500）
                      <input v-model.number="sampleRows" type="number" min="1" max="500" />
                    </label>
                    <label>单表查询超时秒数（默认 5 秒，自动跳过 BLOB/CLOB 大字段）
                      <input v-model.number="sampleTimeout" type="number" min="1" max="30" step="0.5" />
                    </label>
                  </div>
                  <label class="check" style="color:#885523">
                    <input type="checkbox" v-model="samplingConfirmed" />
                    我已确认安全红线：抽样仅在内存执行本地正则/校验算法提取特征标签（如 cn_id_card:0.96），单表完成即时销毁，零落盘、零日志、不发送给任何模型。
                  </label>
                </template>
              </div>

              <div class="inline">
                <button class="primary" :disabled="!canScan || busy" @click="run(submitDirectScan)">
                  <Icon name="shield" />{{ busy ? "正在只读扫描…" : "开始只读扫描" }}
                </button>
              </div>
            </div>

            <!-- Graceful Driver Fallback Panel -->
            <div v-if="driverFallback" class="review-banner stack">
              <div class="row-between">
                <strong>{{ driverFallback.detail }}</strong>
                <div class="inline">
                  <button class="link" @click="copySql(driverFallback.fallback_sql || '')"><Icon name="copy" />复制 SQL</button>
                  <button class="link" @click="downloadTextFile(driverFallback.fallback_filename || 'readonly.sql', driverFallback.fallback_sql || '')"><Icon name="download" />下载 SQL</button>
                </div>
              </div>
              <p>{{ driverFallback.install_hint }}</p>
              <p>{{ driverFallback.instructions }}</p>
              <pre class="sql-pre">{{ driverFallback.fallback_sql }}</pre>
            </div>
          </div>

          <!-- Tab 4: Read-only SQL Script Library -->
          <div v-else class="scroll-page stack">
            <div class="inset stack">
              <p class="quiet">面向客户不开放直连权限或使用信创库运维代跑场景：一键生成严格只读系统视图导出 SQL（仅查目录视图与近似行数，无 COUNT(*)、无任何写语句），客户运维跑出 CSV 后可在「离线导入 → 只读 SQL 导出 CSV」回导对账。</p>
              <div class="grid two">
                <label>目标数据库方言
                  <select v-model="sqlDialect">
                    <option v-for="[code, label] in sqlDialectOptions" :key="code" :value="code">{{ label }}</option>
                  </select>
                </label>
                <label>限定 Schema（可选，逗号分隔）
                  <input v-model="sqlSchemas" placeholder="留空自动排除系统内置库" @change="run(loadSqlScript)" />
                </label>
              </div>
              <div class="inline">
                <button @click="run(loadSqlScript)">重新生成 SQL</button>
                <button v-if="sqlBundle" @click="copySql(sqlBundle.sql)"><Icon name="copy" />复制 SQL</button>
                <button v-if="sqlBundle" class="primary" @click="downloadTextFile(sqlBundle.filename, sqlBundle.sql)">
                  <Icon name="download" />下载 {{ sqlBundle.filename }}
                </button>
              </div>
            </div>
            <template v-if="sqlBundle">
              <div class="notice">{{ sqlBundle.instructions }}</div>
              <pre class="sql-pre">{{ sqlBundle.sql }}</pre>
            </template>
          </div>
        </div>
      </template>
    </section>
  </main>

  <dialog class="modal" ref="sysDialog">
    <div class="row-between">
      <h2>新建业务系统</h2>
      <button class="icon-only" aria-label="关闭" @click="sysDialog?.close()"><Icon name="close" /></button>
    </div>
    <form class="stack" @submit.prevent="run(createSystem)">
      <label>系统名称<input v-model="newSysName" placeholder="例如：核心客户关系管理系统" required /></label>
      <div class="grid two">
        <label>业务条线<input v-model="newSysLine" placeholder="例如：零售金融 / 客运服务" /></label>
        <label>等保定级<input v-model="newSysMlps" placeholder="例如：三级" /></label>
      </div>
      <div class="grid two">
        <label>责任部门<input v-model="newSysDept" placeholder="例如：信息科技部" /></label>
        <label>责任人<input v-model="newSysPerson" placeholder="可选" /></label>
      </div>
      <div class="modal-actions">
        <button type="button" @click="sysDialog?.close()">取消</button>
        <button type="submit" class="primary" :disabled="!newSysName.trim() || busy">创建系统</button>
      </div>
    </form>
  </dialog>
</template>
