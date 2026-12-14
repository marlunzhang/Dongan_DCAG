<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

const address = window.location.host;
const checking = ref(true);
const checkedAt = ref("");
const version = ref("");
const latency = ref(0);
const status = computed(() =>
  checking.value ? "正在检查本机服务" : version.value ? "本机服务正常" : "无法连接本机服务"
);

async function checkHealth() {
  checking.value = true;
  version.value = "";
  const start = performance.now();
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch("/api/health", {
      cache: "no-store",
      mode: "same-origin",
      redirect: "error",
      signal: controller.signal,
    });
    if (!response.ok) return;
    const data = await response.json();
    if (
      data?.status === "ok" &&
      data.service === "data-classification-workbench" &&
      typeof data.version === "string" && data.version
    ) {
      version.value = data.version;
      latency.value = Math.round(performance.now() - start);
    }
  } catch {
    // An empty version keeps the retry action available if the local service stops.
  } finally {
    window.clearTimeout(timeout);
    checkedAt.value = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    checking.value = false;
  }
}

onMounted(checkHealth);
</script>

<template>
  <main class="wrap">
    <div class="heading">
      <h1>运行概况</h1>
      <div class="actions">
        <span v-if="checkedAt">上次检查 <time>{{ checkedAt }}</time></span>
        <button type="button" :disabled="checking" @click="checkHealth">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M20 5v6h-6M4 19v-6h6" />
            <path d="M20 11a8.2 8.2 0 0 0-15-3m-1 5a8.2 8.2 0 0 0 15 3" />
          </svg>
          {{ checking ? "检查中" : "重新检查" }}
        </button>
      </div>
    </div>

    <section class="health" :class="{ failed: !checking && !version }" aria-labelledby="state">
      <div class="details">
        <div class="endpoint"><i></i>健康检查 <code>GET /api/health</code></div>
        <h2 id="state" role="status">{{ status }}</h2>
        <p v-if="!checking && !version">请确认服务已启动。重启后，请使用终端显示的新地址。</p>
        <dl>
          <div><dt>服务地址</dt><dd>{{ address }}</dd></div>
          <div><dt>服务版本</dt><dd>{{ version || "—" }}</dd></div>
          <div><dt>响应时间</dt><dd>{{ version ? latency + " ms" : "—" }}</dd></div>
        </dl>
      </div>
      <svg class="layers" viewBox="0 0 440 250" fill="none" aria-hidden="true">
        <defs>
          <linearGradient id="plate" x1="0" y1="0" x2="1" y2="1">
            <stop stop-color="#96f1cb" stop-opacity=".9" />
            <stop offset="1" stop-color="#43aa91" stop-opacity=".3" />
          </linearGradient>
          <path id="tile" d="M-102 5q-9-5 0-10l92-48q10-5 20 0l92 48q9 5 0 10L10 53q-10 5-20 0z" />
        </defs>
        <g stroke="currentColor" stroke-linejoin="round">
          <path d="M-30 57h85l86 46m-170 99H47l101-54M299 107l79-42h95m-176 85 91 48h83" opacity=".4" />
          <g fill="currentColor" stroke="none">
            <circle cx="55" cy="57" r="3.5" /><circle cx="47" cy="202" r="3.5" />
            <circle cx="378" cy="65" r="3.5" /><circle cx="388" cy="198" r="3.5" />
          </g>
          <g transform="translate(220 126)" stroke-width="1.5">
            <use href="#tile" y="41" fill="#103f38" />
            <use href="#tile" y="21" fill="#227466" />
            <use href="#tile" y="1" fill="#328b78" />
            <use href="#tile" y="-24" fill="url(#plate)" stroke="#d5ffed" />
            <path v-if="version" d="m-26-26 22 12 33-21" stroke="#ebfff6" stroke-linecap="round" stroke-width="7" />
          </g>
        </g>
      </svg>
    </section>

    <section class="storage" aria-labelledby="storage-title">
      <h2 id="storage-title">本机存储方式</h2>
      <div class="cards">
        <article>
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <ellipse cx="12" cy="6" rx="8" ry="3.5" />
            <path d="M4 6v12c0 4.6 16 4.6 16 0V6M4 12c0 4.6 16 4.6 16 0" />
          </svg>
          <h3>项目数据库</h3>
          <p>每个项目使用独立的 SQLite 数据库，WAL 模式支持并发读写。</p>
          <code>project.db</code>
        </article>
        <article>
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9zM14 3v6h6M8 12h8m-8 4h5" />
          </svg>
          <h3>变更日志</h3>
          <p>每条记录占一行。写入新记录时保留已有内容，便于追溯变更。</p>
          <code>journal.jsonl</code>
        </article>
        <article>
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <rect x="4" y="10" width="16" height="11" rx="2.5" />
            <path d="M7 10V7a5 5 0 0 1 10 0v3m-5 5v2" />
          </svg>
          <h3>访问凭证</h3>
          <p>密码和 API 密钥仅存放在当前进程的内存中，关闭服务后清除。</p>
          <span>仅内存</span>
        </article>
      </div>
    </section>
    <footer>健康检查只访问本机服务，不读取项目文件。<span>本机运行</span></footer>
  </main>
</template>
