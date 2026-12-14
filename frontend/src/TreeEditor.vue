<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import Icon from "./Icon.vue";
import { list, pathKeys, prefixOf, renameCodes, type Category, type Clue, type Pack } from "./rules";

const props = defineProps<{ pack: Pack; clues: boolean; visible: boolean; review: string[] }>();
const emit = defineEmits<{ toggle: []; error: [string]; removed: [number] }>();
const search = ref("");
const selected = ref(0);
const current = computed(() => props.pack.taxonomy[selected.value]);
const hint = computed(() => props.pack.detection_clues.find(c => c.cat_code === current.value.code)!);
const framework = computed(() => props.pack.grading_framework);
const hidden = ref(new Set<string>());
const editor = ref<HTMLElement>();
const activeRow = ref<HTMLElement>();
const deleteDialog = ref<HTMLDialogElement>();
const path = (item: Category) => pathKeys.map(k => item[k]).filter((v): v is string => !!v);
const result = computed(() => {
  const filter = search.value.toLowerCase().trim();
  const rows = props.pack.taxonomy.map((node, index) => ({ node, index, names: path(node) }));
  return rows.filter(r => [r.node.code, ...r.names].join(" ").toLowerCase().includes(filter));
});
type Item = { key: string; label: string; depth: number; index?: number; count: number };
const tree = computed(() => {
  const output: Item[] = [];
  function group(items: typeof result.value, depth: number, prefix: string) {
    const children = new Map<string, typeof result.value>();
    for (const item of items) {
      if (item.names.length <= depth + 1) {
        output.push({ key: "leaf" + item.index, index: item.index, label: item.names[depth] || "未命名分类", depth, count: 0 });
      } else {
        const title = item.names[depth];
        if (!children.has(title)) children.set(title, []);
        children.get(title)!.push(item);
      }
    }
    for (const [label, items] of children) {
      const key = prefix + "/" + label;
      output.push({ key, label, depth, count: items.length });
      if (search.value || !hidden.value.has(key)) group(items, depth + 1, key);
    }
  }
  group(result.value, 0, "");
  return output;
});

function choose(item: Item) {
  if (item.index === undefined) {
    if (hidden.value.has(item.key)) hidden.value.delete(item.key);
    else hidden.value.add(item.key);
  } else {
    selected.value = item.index;
    editor.value?.scrollTo(0, 0);
  }
}

function setPath(key: typeof pathKeys[number], event: Event) {
  const value = (event.target as HTMLInputElement).value;
  if (key === "l1") current.value.l1 = value;
  else current.value[key] = value || null;
}

function rename(event: Event) {
  const field = event.target as HTMLInputElement;
  const next = field.value.trim();
  const old = current.value.code;
  try {
    renameCodes(props.pack, new Map([[old, next]]));
    field.value = next;
  } catch (error) {
    field.value = old;
    emit("error", (error as Error).message);
  }
}

function add(copy: boolean) {
  const source = current.value;
  let n = props.pack.taxonomy.length + 1;
  const base = prefixOf(props.pack.meta.encoding_pattern) || "CAT";
  while (props.pack.taxonomy.some(t => t.code === base + "-" + n)) n++;
  const code = base + "-" + n;
  const node: Category = JSON.parse(JSON.stringify(source));
  const detail: Clue = JSON.parse(JSON.stringify(hint.value));
  detail.cat_code = node.code = code;
  const leaf = pathKeys[path(source).length - 1] ?? "l1";
  node[leaf] = copy ? node[leaf] + "副本" + n : "新增分类" + n;
  if (!copy) {
    node.description = "";
    node.basis = "项目自定";
    node.default_flags = { is_pi: false, is_sensitive_pi: false, is_public_data: false, share_attr: null, open_attr: null };
    detail.field_name_keywords = [];
    detail.exclude_keywords = [];
    detail.field_name_regex = [];
    detail.sample_value_regex = [];
    detail.semantic_guide = "";
  }
  props.pack.taxonomy.push(node);
  props.pack.detection_clues.push(detail);
  selected.value = props.pack.taxonomy.length - 1;
  search.value = "";
  hidden.value.clear();
  if (props.clues) emit("toggle");
  nextTick(() => {
    editor.value?.querySelector<HTMLInputElement>(".node-name")?.select();
    activeRow.value?.querySelector(".chosen")?.scrollIntoView({ block: "nearest" });
  });
}

function requestDelete() {
  if (props.pack.taxonomy.length < 2) return emit("error", "至少保留一个末级分类");
  const linked = props.pack.escalation_and_important_rules.important_data_clues
    .filter(t => t.cat_codes.includes(current.value.code));
  if (linked.length) return emit("error", "请先解除重要数据线索引用 · " + linked.map(t => t.clause).join("、"));
  deleteDialog.value?.showModal();
}

function remove() {
  const index = props.pack.detection_clues.indexOf(hint.value);
  props.pack.detection_clues.splice(index, 1);
  emit("removed", selected.value);
  props.pack.taxonomy.splice(selected.value, 1);
  selected.value = Math.max(selected.value - 1, 0);
  deleteDialog.value?.close();
}

function flagChange() {
  const flags = current.value.default_flags;
  if (flags.is_sensitive_pi) flags.is_pi = true;
  if (!flags.is_public_data) flags.share_attr = flags.open_attr = null;
}

function setTier(event: Event) {
  const tier = framework.value.public_attributes.find(t => t.tier === (event.target as HTMLSelectElement).value);
  if (tier) {
    current.value.default_flags.share_attr = tier.share_attr;
    current.value.default_flags.open_attr = tier.open_attrs[0];
  }
}
const textLines = (event: Event) => list((event.target as HTMLTextAreaElement).value);
</script>

<template>
  <div class="tree-layout" :hidden="!visible">
    <section class="navigator" aria-label="分类导航">
      <div class="find">
        <label class="search-field"><Icon name="search" /><input aria-label="搜索分类或编码" v-model="search" type="search" placeholder="搜索分类或编码" /></label>
        <button class="icon-only" aria-label="新增分类" title="新增分类" @click="add(false)"><Icon name="plus" /></button>
      </div>
      <div class="tree-scroll" ref="activeRow">
        <button v-for="item in tree" :key="item.key" class="branch"
                :class="['depth-' + item.depth, { chosen: selected === item.index, leaf: item.index !== undefined }]"
                :aria-current="item.index === selected ? 'true' : undefined"
                :aria-expanded="item.index === undefined ? !!search || !hidden.has(item.key) : undefined"
                @click="choose(item)">
          <template v-if="item.index === undefined">
            <Icon :name="search || !hidden.has(item.key) ? 'down' : 'next'" />
            <Icon name="folder" />
          </template>
          <Icon v-else name="file" />
          <span :title="item.label">{{ item.label }}</span>
          <small v-if="item.count">{{ item.count }}</small>
        </button>
        <p v-if="!tree.length" class="quiet empty">没有匹配的分类</p>
      </div>
      <button class="subtle add-row" @click="add(false)"><Icon name="plus" />新增分类</button>
    </section>

    <section class="inspector" ref="editor" aria-label="编辑所选分类">
      <div class="row-between editor-head">
        <div class="node-title"><h2>{{ path(current).at(-1) || "未命名分类" }}</h2><code>{{ current.code }}</code></div>
        <div class="inline">
          <button class="subtle" @click="add(true)"><Icon name="copy" />复制</button>
          <button class="subtle danger" @click="requestDelete"><Icon name="trash" />删除</button>
        </div>
      </div>
      <p class="review-banner" v-if="review[selected]">原文中未能确认{{ review[selected] }}。请对照分类依据核实建议值。</p>
      <div v-if="!clues" class="stack">
        <p v-if="!current.description.trim() || !hint.semantic_guide.trim()" class="notice">
          请填写分类说明，并在“识别线索”中补充关键词或正则、语义指南。
        </p>
        <div class="grid two">
          <label>分类编码<input :value="current.code" @change="rename" /></label>
          <label>默认级别
            <select v-model="current.default_industry_level">
              <option v-for="level in framework.industry_levels" :key="level.code" :value="level.code">{{ level.name }} · {{ level.code }}</option>
            </select>
          </label>
        </div>
        <div class="grid four">
          <label v-for="(key,i) in pathKeys" :key="key">{{ "一二三四"[i] }}级分类
            <input :value="current[key] || ''" :placeholder="i ? '选填' : '必填'"
                   :class="{ 'node-name': path(current).length === i + 1 }"
                   @input="setPath(key, $event)" />
          </label>
        </div>
        <label>分类说明<textarea v-model="current.description" rows="2" placeholder="说明适用的业务场景及数据内容"></textarea></label>
        <div>
          <h3>默认标识</h3>
          <div class="checks">
            <label><input type="checkbox" v-model="current.default_flags.is_pi" :disabled="current.default_flags.is_sensitive_pi" />个人信息</label>
            <label><input type="checkbox" v-model="current.default_flags.is_sensitive_pi" @change="flagChange" />敏感个人信息</label>
            <label><input type="checkbox" v-model="current.default_flags.is_public_data" @change="flagChange" />公共数据</label>
          </div>
        </div>
        <div v-if="current.default_flags.is_public_data" class="grid two">
          <label v-if="framework.public_attributes.length" class="full">按公共数据级别填入建议属性
            <select :value="''" @change="setTier">
              <option value="">选择适用条件</option>
              <option v-for="tier in framework.public_attributes" :key="tier.tier" :value="tier.tier">{{ tier.tier }} · {{ tier.conditions }}</option>
            </select>
          </label>
          <label>共享属性<select v-model="current.default_flags.share_attr"><option :value="null">未指定</option>
            <option>无条件共享</option><option>受限共享</option><option>不共享</option>
          </select></label>
          <label>开放属性<select v-model="current.default_flags.open_attr"><option :value="null">未指定</option>
            <option>无条件开放</option><option>受限开放</option><option>禁止开放</option>
          </select></label>
        </div>
        <div class="keyword-preview">
          <div class="row-between"><h3>识别关键词</h3><button class="link" @click="emit('toggle')">编辑线索<Icon name="next" /></button></div>
          <div class="chips">
            <span v-for="(word,i) in hint.field_name_keywords" :key="i">{{ word }}</span>
            <small v-if="!hint.field_name_keywords.length" class="quiet">请在“识别线索”中填写关键词和语义指南</small>
          </div>
        </div>
        <label>分类依据<input v-model="current.basis" /></label>
      </div>
      <div v-else class="stack">
        <p class="quiet">每行填写一项。识别规则只定义匹配方式，请勿填写真实数据。</p>
        <div class="grid two">
          <label>字段名关键词<textarea rows="5" :value="hint.field_name_keywords.join('\n')" @change="hint.field_name_keywords = textLines($event)"></textarea></label>
          <label>排除词<textarea rows="5" :value="hint.exclude_keywords.join('\n')" @change="hint.exclude_keywords = textLines($event)"></textarea></label>
        </div>
        <label>字段名正则<textarea rows="2" :value="hint.field_name_regex.join('\n')" @change="hint.field_name_regex = textLines($event)"></textarea></label>
        <label>语义指南与反例<textarea rows="3" v-model="hint.semantic_guide"></textarea></label>
        <div class="row-between">
          <h3>内存特征</h3>
          <button class="link" @click="hint.sample_value_regex.push({tag: '', pattern: '', checksum: null, threshold: 0.9})"><Icon name="plus" />添加特征</button>
        </div>
        <div class="stack inset" v-for="(matcher,i) in hint.sample_value_regex" :key="i">
          <div class="grid three">
            <label>标签<input v-model="matcher.tag" /></label>
            <label>命中率下限<input type="number" min="0.01" max="1" step="0.01" v-model.number="matcher.threshold" /></label>
            <label>校验算法<select v-model="matcher.checksum"><option :value="null">无</option>
              <option value="cn_id_card">身份证</option><option value="luhn">Luhn</option><option value="uscc">统一社会信用代码</option>
            </select></label>
          </div>
          <label>取值正则<input v-model="matcher.pattern" /></label>
          <button class="link danger" @click="hint.sample_value_regex.splice(i, 1)">移除特征</button>
        </div>
      </div>
    </section>
  </div>
  <dialog ref="deleteDialog" class="modal">
    <h2>删除“{{ path(current).at(-1) }}”及对应线索？</h2>
    <p class="quiet">删除只影响当前草稿，项目已发布版本保持不变。</p>
    <div class="modal-actions"><button @click="deleteDialog?.close()">取消</button><button class="red" @click="remove">确认删除</button></div>
  </dialog>
</template>
