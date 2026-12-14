<script setup lang="ts">
defineProps<{ name: string }>();
const paths: Record<string, string> = {
  book: "M5 4c3-1 5-.5 7 1 2-1.5 5-2 9-1v15c-4-1-7 0-9 1-3-1.6-6-2-10-1V4h3m7 1v15",
  tower: "M9 20l3-10 3 10M10 17h4M8 13a6 6 0 010-8m8 0a6 6 0 010 8M5 16A10 10 0 015 2m14 0a10 10 0 010 14M13 9a1 1 0 11-2 0 1 1 0 012 0Z",
  road: "M6 4h12a2 2 0 012 2v10a2 2 0 01-2 2H6a2 2 0 01-2-2V6a2 2 0 012-2ZM4 12h16M7 8h10M7 18v3m10-3v3M8 15h1m6 0h1",
  bank: "M3 9l9-6 9 6H3Zm2 3v5m5-5v5m4-5v5m5-5v5M3 20h18",
  health: "M8 6V3h8v3m3 0a2 2 0 012 2v10a2 2 0 01-2 2H5a2 2 0 01-2-2V8a2 2 0 012-2h14Zm-7 4v6m-3-3h6",
  city: "M3 21h18M5 21V4l9-2v19m0-13 5 2v11M8 7h2m-2 4h2m-2 4h2",
  folder: "M3 7V5a1 1 0 011-1h5l2 2h8a2 2 0 012 2v2M3 7v11a1 1 0 001 1h14a2 2 0 002-1.5l2-7.5H6l-2 8",
  file: "M14 3H5v18h14V8ZM14 3v5h5M9 12h6m-6 4h4",
  layers: "M2 7l10-5 10 5-10 5L2 7Zm0 5 10 5 10-5M2 17l10 5 10-5",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4",
  upload: "M12 15V3m-5 5 5-5 5 5M4 16v4h16v-4",
  sheet: "M14 3H5v18h14V8ZM14 3v5h5M8 11l5 6m0-6-5 6m7-5h1m-1 4h1",
  spark: "M6 20 17 9l-3-3L3 17l3 3Zm4-10 3 3M6 3v5M3.5 5.5h5M19 13v6m-3-3h6M20 2v4m-2-2h4",
  search: "M17 10a7 7 0 11-14 0 7 7 0 0114 0Zm-2 5 6 6",
  next: "m9 6 6 6-6 6",
  down: "m6 9 6 6 6-6",
  plus: "M12 4v16M4 12h16",
  close: "M6 6l12 12M6 18 18 6",
  check: "m5 12 4 4 10-10",
  valid: "M21 12a9 9 0 11-18 0 9 9 0 0118 0Zm-13 0 3 3 5-6",
  edit: "M14 5l5 5m2-2a2 2 0 000-3l-2-2a2 2 0 00-3 0L4 15l-1 6 6-1Z",
  trash: "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15m-8 5v5m4-5v5",
  copy: "M9 9h12v12H9zM5 15H3V3h12v2",
  tree: "M3 3h6v6H3zm12 5h6v5h-6zm0 9h6v5h-6zM6 9v10h9m-9-8h8",
  lock: "M6 10h12a2 2 0 012 2v8H4v-8a2 2 0 012-2ZM8 10V7a4 4 0 018 0v3m-4 4v2",
  back: "M4 4v6h6M4 10a8 8 0 118 10",
  send: "M4 20V5a2 2 0 012-2h10l4 4v13H4Zm4-17v6h7V3M8 20v-7h8v7",
  info: "M21 12a9 9 0 11-18 0 9 9 0 0118 0Zm-9-1v5m0-9v.5",
  database: "M4 6c0 1.66 3.58 3 8 3s8-1.34 8-3-3.58-3-8-3-8 1.34-8 3Zm0 0v12c0 1.66 3.58 3 8 3s8-1.34 8-3V6M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3",
  terminal: "M4 6h16a1 1 0 011 1v10a1 1 0 01-1 1H4a1 1 0 01-1-1V7a1 1 0 011-1Zm3 4 3 2.5L7 15m5 0h5",
  table: "M3 5h18v14H3V5Zm0 5h18M9 10v9M15 10v9",
  shield: "M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6l8-3Z",
  alert: "M12 4L3 20h18L12 4Zm0 6v4m0 3v.5",
};
</script>

<template>
  <svg viewBox="0 0 24 24" aria-hidden="true" class="icon"><path :d="paths[name]" /></svg>
</template>
