<template>
  <div class="artifacts-page">
    <aside class="artifacts-sidebar">
      <div class="sidebar-header">
        <h1 class="sidebar-title">Artifacts</h1>
        <span class="sidebar-count">{{ artifacts.length }}</span>
      </div>

      <div class="sidebar-controls">
        <input
          v-model="searchQuery"
          type="search"
          class="folio-input"
          placeholder="Search slug, title, summary…"
          @input="onSearchInput"
        />
        <div class="source-pills">
          <button
            v-for="opt in sourceOptions"
            :key="opt.value"
            type="button"
            class="pill"
            :class="{ active: sourceFilter === opt.value }"
            @click="setSourceFilter(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <div v-if="loadingList" class="sidebar-empty">Loading artifacts…</div>
      <div v-else-if="listError" class="sidebar-error">{{ listError }}</div>
      <div v-else-if="artifacts.length === 0" class="sidebar-empty">No artifacts found.</div>

      <ul v-else class="artifact-list">
        <li
          v-for="item in artifacts"
          :key="item.slug"
          class="artifact-item"
          :class="{ active: selectedSlug === item.slug }"
          @click="selectArtifact(item.slug)"
        >
          <div class="item-top">
            <span class="item-title">{{ item.title }}</span>
            <span class="item-ver">v{{ item.version }}</span>
          </div>
          <div class="item-slug">{{ item.slug }}</div>
          <div class="item-meta">
            <span class="badge">{{ item.source }}</span>
            <span class="badge muted">{{ shortType(item.content_type) }}</span>
            <span v-if="htmlBoards(item.available_files).length > 1" class="badge muted">
              {{ htmlBoards(item.available_files).length }} boards
            </span>
          </div>
        </li>
      </ul>
    </aside>

    <section class="artifacts-main">
      <div v-if="!selectedSlug" class="empty-stage">
        <p>Select an artifact from the list to preview it in an isolated sandbox.</p>
      </div>

      <div v-else-if="loadingDetail" class="empty-stage">Loading artifact…</div>
      <div v-else-if="detailError" class="empty-stage error-text">{{ detailError }}</div>

      <template v-else-if="detail">
        <header class="detail-header">
          <div class="detail-titles">
            <h2>{{ detail.title }}</h2>
            <p v-if="detail.summary" class="detail-summary">{{ detail.summary }}</p>
            <div class="detail-chips">
              <span class="badge">{{ detail.slug }}</span>
              <span class="badge">{{ detail.source }}</span>
              <span class="badge muted">{{ detail.content_type }}</span>
              <span v-for="ref in detail.issue_refs" :key="ref" class="badge issue">{{ ref }}</span>
              <span v-for="t in detail.tags" :key="t" class="badge tag">#{{ t }}</span>
              <span v-if="detail.metadata?.claude_id_old" class="badge muted">
                claude-old: {{ detail.metadata.claude_id_old }}
              </span>
              <span v-if="detail.metadata?.claude_id_new" class="badge muted">
                claude-new: {{ detail.metadata.claude_id_new }}
              </span>
            </div>
          </div>

          <div class="detail-actions">
            <label v-if="versions.length > 0" class="ver-select-label">
              <span>Version</span>
              <select v-model.number="selectedVersion" class="folio-select" @change="loadSelectedDetail">
                <option v-for="v in versions" :key="v.version" :value="v.version">
                  v{{ v.version }} ({{ formatDate(v.created_at) }})
                </option>
              </select>
            </label>

            <div class="mode-tabs">
              <button
                type="button"
                class="pill"
                :class="{ active: viewMode === 'preview' }"
                @click="viewMode = 'preview'"
              >
                Preview
              </button>
              <button
                type="button"
                class="pill"
                :class="{ active: viewMode === 'source' }"
                @click="viewMode = 'source'"
              >
                Source
              </button>
            </div>

            <label
              v-if="viewMode === 'preview' && isActiveHtml"
              class="interactive-toggle"
              title="Runs inline scripts inside an opaque null-origin sandbox (no cookies, no parent DOM, no network)."
            >
              <input v-model="interactiveMode" type="checkbox" />
              <span>Interactive (sandbox JS)</span>
            </label>
          </div>
        </header>

        <div v-if="detail.available_files.length > 0" class="board-tabs">
          <button
            v-for="fname in detail.available_files"
            :key="fname"
            type="button"
            class="board-tab"
            :class="{ active: selectedFile === fname }"
            @click="selectBoard(fname)"
          >
            {{ fname }}
          </button>
        </div>

        <div v-if="viewMode === 'preview'" class="preview-wrap">
          <iframe
            :key="iframeKey"
            class="artifact-iframe"
            :src="rawPreviewUrl"
            :sandbox="iframeSandbox"
            referrerpolicy="no-referrer"
            :title="detail.title"
          />
        </div>

        <pre v-else class="source-view"><code>{{ detail.content ?? '' }}</code></pre>
      </template>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

interface ArtifactSummary {
  id: string
  slug: string
  title: string
  content_type: string
  version: number
  content_hash: string
  summary: string | null
  tags: string[]
  source: string
  issue_refs: string[]
  metadata: Record<string, unknown>
  available_files: string[]
  preview_url: string
  raw_url: string
  created_at: string
  updated_at: string
}

interface ArtifactDetail extends ArtifactSummary {
  content?: string
  file?: string
  latest_version?: number
  versions_count?: number
}

interface ArtifactVersion {
  version: number
  title: string
  content_type: string
  content_hash: string
  summary: string | null
  change_note: string | null
  created_at: string
}

const route = useRoute()
const router = useRouter()

const sourceOptions = [
  { value: '', label: 'All' },
  { value: 'claude-code', label: 'Claude' },
  { value: 'agy', label: 'agy' },
  { value: 'manual', label: 'Manual' },
]

const artifacts = ref<ArtifactSummary[]>([])
const loadingList = ref(false)
const listError = ref<string | null>(null)
const searchQuery = ref('')
const sourceFilter = ref('')

const selectedSlug = ref<string | null>(null)
const selectedVersion = ref<number | null>(null)
const selectedFile = ref<string | null>(null)
const detail = ref<ArtifactDetail | null>(null)
const versions = ref<ArtifactVersion[]>([])
const loadingDetail = ref(false)
const detailError = ref<string | null>(null)

const viewMode = ref<'preview' | 'source'>('preview')
const interactiveMode = ref(false)

let searchTimer: number | undefined

function shortType(ct: string): string {
  if (ct === 'text/html') return 'html'
  if (ct === 'text/markdown') return 'md'
  if (ct === 'image/svg+xml') return 'svg'
  if (ct === 'application/vnd.ant.react') return 'react'
  if (ct === 'application/json') return 'json'
  return 'text'
}

function htmlBoards(files: string[]): string[] {
  return files.filter((f) => f.toLowerCase().endsWith('.html') || f.toLowerCase().endsWith('.htm'))
}

function formatDate(iso: string): string {
  try {
    return new Date(iso).toLocaleDateString('de-DE', {
      day: '2-digit',
      month: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
  } catch {
    return iso
  }
}

const isActiveHtml = computed(() => {
  if (!detail.value) return false
  if (selectedFile.value) {
    const low = selectedFile.value.toLowerCase()
    return low.endsWith('.html') || low.endsWith('.htm')
  }
  return detail.value.content_type === 'text/html'
})

// NEVER include allow-same-origin: iframe always runs in an opaque null origin.
const iframeSandbox = computed(() =>
  interactiveMode.value && isActiveHtml.value ? 'allow-scripts' : ''
)

const rawPreviewUrl = computed(() => {
  if (!detail.value) return 'about:blank'
  const params = new URLSearchParams()
  if (selectedVersion.value != null) params.set('version', String(selectedVersion.value))
  if (selectedFile.value) params.set('file', selectedFile.value)
  if (interactiveMode.value && isActiveHtml.value) params.set('interactive', '1')
  const qs = params.toString()
  return `/api/artifacts/${encodeURIComponent(detail.value.slug)}/raw${qs ? '?' + qs : ''}`
})

const iframeKey = computed(() => `${rawPreviewUrl.value}|${iframeSandbox.value}`)

async function loadList() {
  loadingList.value = true
  listError.value = null
  try {
    const params = new URLSearchParams()
    if (searchQuery.value.trim()) params.set('q', searchQuery.value.trim())
    if (sourceFilter.value) params.set('source', sourceFilter.value)
    params.set('limit', '100')
    const r = await fetch(`/api/artifacts?${params.toString()}`)
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    const data = await r.json()
    artifacts.value = data.artifacts ?? []
    if (!selectedSlug.value && artifacts.value.length > 0) {
      await selectArtifact(artifacts.value[0].slug, false)
    }
  } catch (err) {
    listError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingList.value = false
  }
}

async function loadVersions(slug: string) {
  try {
    const r = await fetch(`/api/artifacts/${encodeURIComponent(slug)}/versions`)
    if (!r.ok) return
    const data = await r.json()
    versions.value = data.versions ?? []
  } catch {
    versions.value = []
  }
}

async function loadSelectedDetail() {
  if (!selectedSlug.value) return
  loadingDetail.value = true
  detailError.value = null
  try {
    const params = new URLSearchParams()
    if (selectedVersion.value != null) params.set('version', String(selectedVersion.value))
    if (selectedFile.value) params.set('file', selectedFile.value)
    const qs = params.toString()
    const r = await fetch(
      `/api/artifacts/${encodeURIComponent(selectedSlug.value)}${qs ? '?' + qs : ''}`
    )
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    const data: ArtifactDetail = await r.json()
    detail.value = data
    if (selectedVersion.value == null) {
      selectedVersion.value = data.version
    }
    if (!selectedFile.value && data.available_files.length > 0) {
      const boards = htmlBoards(data.available_files)
      selectedFile.value = boards[0] ?? data.available_files[0]
    }
  } catch (err) {
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingDetail.value = false
  }
}

async function selectArtifact(slug: string, pushRoute = true) {
  selectedSlug.value = slug
  selectedVersion.value = null
  selectedFile.value = null
  interactiveMode.value = false
  if (pushRoute && route.params.slug !== slug) {
    router.replace({ name: 'artifact-detail', params: { slug } })
  }
  await Promise.all([loadVersions(slug), loadSelectedDetail()])
}

async function selectBoard(fname: string) {
  selectedFile.value = fname
  interactiveMode.value = false
  await loadSelectedDetail()
}

function setSourceFilter(val: string) {
  sourceFilter.value = val
  loadList()
}

function onSearchInput() {
  window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => {
    loadList()
  }, 220)
}

watch(
  () => route.params.slug,
  (slug) => {
    if (typeof slug === 'string' && slug && slug !== selectedSlug.value) {
      selectArtifact(slug, false)
    }
  }
)

onMounted(async () => {
  const paramSlug = typeof route.params.slug === 'string' ? route.params.slug : null
  if (paramSlug) {
    selectedSlug.value = paramSlug
  }
  await loadList()
  if (paramSlug) {
    await selectArtifact(paramSlug, false)
  }
})
</script>

<style scoped>
.artifacts-page {
  display: grid;
  grid-template-columns: 320px minmax(0, 1fr);
  height: calc(100vh - 64px);
  color: rgba(238, 224, 196, 0.94);
}
@media (max-width: 900px) {
  .artifacts-page {
    grid-template-columns: 1fr;
    height: auto;
  }
}
.artifacts-sidebar {
  border-right: 1px solid rgba(200, 169, 110, 0.18);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: rgba(14, 11, 6, 0.45);
}
.sidebar-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px 8px;
}
.sidebar-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  color: #e6cfa0;
}
.sidebar-count {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 10px;
  background: rgba(200, 169, 110, 0.15);
  color: #e6cfa0;
}
.sidebar-controls {
  padding: 8px 16px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-bottom: 1px solid rgba(200, 169, 110, 0.12);
}
.folio-input,
.folio-select {
  background: rgba(20, 17, 10, 0.85);
  border: 1px solid rgba(200, 169, 110, 0.25);
  border-radius: 6px;
  color: rgba(238, 224, 196, 0.94);
  padding: 6px 10px;
  font-size: 13px;
}
.source-pills,
.mode-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.pill {
  border: 1px solid rgba(200, 169, 110, 0.25);
  background: transparent;
  color: rgba(238, 224, 196, 0.82);
  border-radius: 6px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
}
.pill.active {
  background: rgba(200, 169, 110, 0.2);
  border-color: #c8a96e;
  color: #f6e7c5;
}
.artifact-list {
  list-style: none;
  margin: 0;
  padding: 8px;
  overflow-y: auto;
  flex: 1;
}
.artifact-item {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid transparent;
  cursor: pointer;
  margin-bottom: 6px;
}
.artifact-item:hover {
  background: rgba(200, 169, 110, 0.08);
}
.artifact-item.active {
  background: rgba(200, 169, 110, 0.14);
  border-color: rgba(200, 169, 110, 0.4);
}
.item-top {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  align-items: baseline;
}
.item-title {
  font-size: 14px;
  font-weight: 600;
}
.item-ver {
  font-size: 11px;
  color: #c8a96e;
}
.item-slug {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: rgba(238, 224, 196, 0.62);
  margin: 2px 0 6px;
}
.item-meta,
.detail-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.badge {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 4px;
  background: rgba(200, 169, 110, 0.16);
  color: #e6cfa0;
}
.badge.muted {
  background: rgba(255, 255, 255, 0.06);
  color: rgba(238, 224, 196, 0.72);
}
.badge.issue {
  background: rgba(4, 88, 99, 0.35);
  color: #9ee0e8;
}
.badge.tag {
  background: rgba(200, 169, 110, 0.09);
}
.artifacts-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
}
.detail-header {
  padding: 14px 18px;
  border-bottom: 1px solid rgba(200, 169, 110, 0.16);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
}
.detail-titles h2 {
  margin: 0 0 4px;
  font-size: 18px;
}
.detail-summary {
  margin: 0 0 8px;
  font-size: 13px;
  color: rgba(238, 224, 196, 0.76);
  max-width: 760px;
}
.detail-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.ver-select-label,
.interactive-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: rgba(238, 224, 196, 0.85);
}
.board-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px 18px;
  border-bottom: 1px solid rgba(200, 169, 110, 0.12);
  background: rgba(14, 11, 6, 0.35);
}
.board-tab {
  border: 1px solid rgba(200, 169, 110, 0.22);
  background: transparent;
  color: rgba(238, 224, 196, 0.8);
  border-radius: 5px;
  padding: 4px 10px;
  font-size: 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  cursor: pointer;
}
.board-tab.active {
  background: rgba(200, 169, 110, 0.2);
  border-color: #c8a96e;
  color: #f6e7c5;
}
.preview-wrap {
  flex: 1;
  min-height: 520px;
  background: #fff;
}
.artifact-iframe {
  width: 100%;
  height: 100%;
  border: 0;
  display: block;
}
.source-view {
  flex: 1;
  margin: 0;
  padding: 16px 18px;
  overflow: auto;
  background: rgba(10, 8, 5, 0.9);
  color: #e8dcc4;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}
.empty-stage,
.sidebar-empty,
.sidebar-error {
  padding: 24px;
  font-size: 14px;
  color: rgba(238, 224, 196, 0.68);
}
.sidebar-error,
.error-text {
  color: #f38b8b;
}
</style>
