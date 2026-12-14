<script setup lang="ts">
import { computed, ref } from "vue";
import { gbLabels, list, type Mapping, type Pack, type Tab } from "./rules";

const props = defineProps<{ pack: Pack; tab: Tab; review: string[] }>();
const conditions: Record<string, string> = {
  is_pi: "个人信息", is_sensitive_pi: "敏感个人信息", no_share: "不共享", no_open: "禁止开放",
  restricted_open: "受限开放", restricted_share: "受限共享", staff_pi: "员工个人信息",
  deidentified_pi: "去标识化个人信息", personal_tag: "个人标签", protected_public: "依法保护的公共数据",
  is_public_data: "公共数据", specific_group: "特定人群", all: "全部数据",
};
const derived: Record<string, string> = { masked: "脱敏数据", tagged: "标签数据", stat: "统计数据", fused: "融合数据" };
const grading = computed(() => props.pack.grading_framework);
const escalation = computed(() => props.pack.escalation_and_important_rules);
const controlLevel = ref(grading.value.industry_levels[0].code);
const triggerTab = ref("全部");
const controls = computed(() => props.pack.protection_controls.filter(c => c.level === controlLevel.value));
const hints = computed(() => escalation.value.important_data_clues.filter(
  c => triggerTab.value === "全部" || triggerTab.value === c.source,
));
function mapChange(map: Mapping, event: Event) {
  const v = (event.target as HTMLSelectElement).value;
  map.review_options = v === "review" ? ["important", "core"] : [];
  map.gb_level = v === "review" ? "important" : v;
  if (v !== "general") map.gb_sub_level = null;
}
function split(event: Event) {
  return list((event.target as HTMLInputElement).value.replaceAll("、", "\n"));
}
</script>

<template>
  <div class="scroll-page stack" v-if="tab === 'levels'">
    <h2>行业级别与国标映射</h2>
    <p class="quiet">级别由低到高排列。多选待核先按重要数据处理，是否属于核心数据由人工核定。</p>
    <div class="table-scroll">
      <table>
        <thead><tr><th>行业级别</th><th>危害说明</th><th>访问边界</th><th>国标映射</th><th>细分级</th></tr></thead>
        <tbody>
          <tr v-for="level in grading.industry_levels" :key="level.code">
            <td><strong>{{ level.name }}</strong><code>{{ level.code }}</code></td>
            <td><textarea :aria-label="level.name + '危害说明'" v-model="level.impact" rows="3"></textarea></td>
            <td><textarea :aria-label="level.name + '访问边界'" v-model="level.access" rows="3"></textarea></td>
            <td>
              <select :aria-label="level.name + '国标映射'" :value="grading.gb_mapping[level.code].review_options.length ? 'review' : grading.gb_mapping[level.code].gb_level"
                      @change="mapChange(grading.gb_mapping[level.code], $event)">
                <option v-for="(name, id) in gbLabels" :key="id" :value="id">{{ name }}</option>
                <option value="review">重要 / 核心待核</option>
              </select>
              <small class="quiet">{{ grading.gb_mapping[level.code].basis }}</small>
              <small v-if="review.includes(level.code)" class="pill pending">原表缺少映射，须审校</small>
            </td>
            <td>
              <input v-if="grading.gb_mapping[level.code].gb_level === 'general'" type="number" min="1"
                  :aria-label="level.name + '一般细分级'" :value="grading.gb_mapping[level.code].gb_sub_level"
                  @input="grading.gb_mapping[level.code].gb_sub_level = Number(($event.target as HTMLInputElement).value) || null" />
              <span v-else>—</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <h2>最低级别</h2>
    <div class="grid three">
      <label v-for="floor in grading.floor_rules" :key="floor.condition">{{ conditions[floor.condition] }}
        <select v-model="floor.min_level"><option v-for="level in grading.industry_levels" :key="level.code" :value="level.code">{{ level.name }}</option></select>
        <small class="quiet">{{ floor.basis }}</small>
      </label>
    </div>
    <template v-if="grading.public_attributes.length">
      <h2>公共数据共享与开放条件</h2>
      <section v-for="tier in grading.public_attributes" class="stack inset" :key="tier.tier">
        <h3>{{ tier.tier }} · {{ tier.criteria }}</h3>
        <p>{{ tier.share_attr }} · {{ tier.open_attrs.join(" / ") }}</p>
        <label>适用条件<input v-model="tier.conditions" /></label>
        <small class="quiet">{{ tier.basis }}</small>
      </section>
    </template>
  </div>

  <div v-else-if="tab === 'escalation'" class="scroll-page stack">
    <h2>规模预警</h2>
    <p class="quiet">表级默认取字段最高级。行数仅供预警，人数门槛需按实际人数复核。命中线索后由人工核定。</p>
    <div v-for="(scale, idx) in escalation.scale_triggers" :key="idx" class="trigger-row inset">
      <label>{{ conditions[scale.condition] }} · {{ scale.unit === "rows" ? "行数" : "人数" }}下限
        <input type="number" min="1" v-model.number="scale.minimum" />
      </label>
      <label>触发说明<input v-model="scale.description" /><small class="quiet">{{ scale.basis }}</small></label>
    </div>
    <h2>衍生数据</h2>
    <div class="grid two">
      <label v-for="(_, type) in escalation.derived_rules" :key="type">{{ derived[type] }}
        <textarea rows="2" v-model="escalation.derived_rules[type]"></textarea>
      </label>
    </div>
    <div class="row-between">
      <h2>重要数据识别线索</h2>
      <select v-model="triggerTab" class="fit" aria-label="线索范围">
        <option>全部</option><option value="appendix_g">国标附录 G</option><option value="industry_rule">行业补充</option>
      </select>
    </div>
    <p class="quiet">先核查 GB/T 43697 第 6.5 条 b 项的条件，再结合附录 G 和行业要求判断。多项用顿号分隔。</p>
    <p v-if="!hints.length" class="quiet">当前底板没有行业补充线索。</p>
    <details v-for="hint in hints" :key="hint.clause">
      <summary><code>{{ hint.clause }}</code>{{ hint.description }}</summary>
      <div class="stack">
        <label>触发说明<input v-model="hint.description" /></label>
        <label>关键词<input :value="hint.keywords.join('、')" @change="hint.keywords = split($event)" /></label>
        <div class="grid two">
          <label>关联分类编码<input :value="hint.cat_codes.join('、')" @change="hint.cat_codes = split($event)" /></label>
          <label>关联级别代码<input :value="hint.level_codes.join('、')" @change="hint.level_codes = split($event)" /></label>
        </div>
        <label>依据<input v-model="hint.basis" /></label>
      </div>
    </details>
  </div>

  <div v-else-if="tab === 'controls'" class="scroll-page stack">
    <div class="row-between">
      <h2>分级保护措施</h2>
      <select class="fit" v-model="controlLevel" aria-label="筛选保护级别">
        <option v-for="level in grading.industry_levels" :key="level.code" :value="level.code">{{ level.name }} · {{ level.code }}</option>
      </select>
    </div>
    <div class="table-scroll">
      <table class="measures">
        <thead><tr><th>环节</th><th>措施摘要</th><th>依据及适用说明</th></tr></thead>
        <tbody>
          <tr v-for="ctl in controls" :key="ctl.level + ctl.stage">
            <td>{{ ctl.stage }}</td>
            <td><textarea :aria-label="ctl.stage + '措施'" v-model="ctl.summary" rows="3"></textarea></td>
            <td><textarea :aria-label="ctl.stage + '依据'" v-model="ctl.basis" rows="3"></textarea></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
