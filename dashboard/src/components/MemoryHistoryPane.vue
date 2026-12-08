<template>
  <div class="history-pane pa-4">
    <div v-if="loading" class="d-flex align-center justify-center pa-8">
      <v-progress-circular indeterminate size="20" color="primary" />
      <span class="ml-3 text-body-2 text-medium-emphasis">Reading the scribal record…</span>
    </div>

    <div v-else-if="error" class="text-center pa-6">
      <span class="cp-history-ornament" aria-hidden="true">❦</span>
      <p class="cp-history-empty-headline">— the chronicle could not be read —</p>
      <p class="cp-history-empty-hint">{{ error }}</p>
    </div>

    <template v-else-if="history.length === 0">
      <div class="text-center pa-6">
        <span class="cp-history-ornament" aria-hidden="true">❦</span>
        <p class="cp-history-empty-headline">— no scribal record exists yet —</p>
        <p class="cp-history-empty-hint">
          <em>
            This entry has not been amended since it entered the codex.
            Once any change is recorded — manual edits, dedup merges,
            consolidation, or autonomous summarisation — its full lineage
            will appear here, restorable in one stroke.
          </em>
        </p>
      </div>
    </template>

    <template v-else>
      <p class="cp-history-eyebrow">
        <span class="cp-history-glyph" aria-hidden="true">❦</span>
        Scribal record · <em>{{ history.length }} {{ history.length === 1 ? 'folio' : 'folios' }}</em>
      </p>

      <ol class="cp-history-list">
        <li
          v-for="v in history"
          :key="v.id"
          class="cp-history-folio"
          :class="{ 'cp-history-folio-open': expandedVersion === v.version }"
        >
          <button
            type="button"
            class="cp-history-row"
            :aria-expanded="expandedVersion === v.version"
            @click="toggleVersion(v.version)"
          >
            <span class="cp-history-numeral">{{ formatVersionNumeral(v.version) }}</span>
            <span class="cp-history-glyph-cell" :title="changeTypeLabel(v.change_type)">{{ changeTypeGlyph(v.change_type) }}</span>
            <span class="cp-history-meta">
              <span class="cp-history-actor">{{ formatChangedBy(v.changed_by) }}</span>
              <span class="cp-history-sep">·</span>
              <span class="cp-history-when">{{ formatRelative(v.created_at) }}</span>
              <span v-if="v.similarity_score != null" class="cp-history-sim">
                <span class="cp-history-sep">·</span>
                sim {{ (v.similarity_score * 100).toFixed(0) }}%
              </span>
            </span>
            <span class="cp-history-flags">
              <em v-if="v.content_changed" title="Content changed">¶</em>
              <em v-if="v.tags_changed" title="Tags changed">#</em>
              <em v-if="v.category_changed" title="Category changed">§</em>
            </span>
          </button>

          <div v-if="expandedVersion === v.version" class="cp-history-detail">
            <p v-if="v.change_reason" class="cp-history-reason">
              <em>{{ v.change_reason }}</em>
            </p>

            <div class="cp-history-snapshot">
              <p class="cp-detail-eyebrow">Content at this folio</p>
              <pre class="cp-history-content">{{ v.content }}</pre>
            </div>

            <div v-if="v.tags?.length || v.category" class="cp-history-attrs">
              <span v-if="v.category" class="cp-cat-lozenge">{{ v.category }}</span>
              <span v-for="tag in (v.tags || [])" :key="tag" class="cp-tag-pill">{{ tag }}</span>
            </div>

            <div class="cp-history-actions">
              <span v-if="v.version === currentVersion" class="cp-history-action-hint">
                <em>— current state —</em>
              </span>
              <button
                v-else
                type="button"
                class="cp-history-restore-btn"
                @click="askRestore(v.version)"
              >
                <span aria-hidden="true">↺</span>
                Restore this folio
              </button>
            </div>
          </div>
        </li>
      </ol>
    </template>

    <v-dialog v-model="showRestoreDialog" max-width="420">
      <v-card rounded="xl" class="cp-delete-card">
        <v-card-text class="pa-5">
          <p class="cp-delete-eyebrow">Marginalia · restoration</p>
          <p class="cp-delete-title">
            — Restore folio {{ restoreTargetVersion != null ? formatVersionNumeral(restoreTargetVersion) : '' }}? —
          </p>
          <p class="cp-delete-tagline">
            <em>
              The current text is preserved as a new entry in the chronicle —
              nothing is lost. The selected folio is then re-stamped as the
              living version. Embeddings are recomputed.
            </em>
          </p>
        </v-card-text>
        <v-card-actions class="pa-4 pt-0">
          <v-spacer />
          <v-btn variant="text" :disabled="restoring" @click="showRestoreDialog = false">Keep current</v-btn>
          <v-btn color="primary" variant="flat" :loading="restoring" @click="confirmRestore">Restore</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '@/api/transport'
import { formatRelative, toRoman } from '@/utils/format'

interface MemoryVersion {
  id: string
  version: number
  content: string
  summary: string | null
  tags: string[]
  category: string | null
  change_type: string
  change_reason: string | null
  changed_by: string
  similarity_score: number | null
  content_changed: boolean
  tags_changed: boolean
  category_changed: boolean
  created_at: string | null
}

const props = withDefaults(
  defineProps<{
    memoryId: string
    active?: boolean
  }>(),
  { active: true }
)

const emit = defineEmits<{
  restored: []
}>()

const history = ref<MemoryVersion[]>([])
const loading = ref(false)
const error = ref('')
const expandedVersion = ref<number | null>(null)
const showRestoreDialog = ref(false)
const restoreTargetVersion = ref<number | null>(null)
const restoring = ref(false)
let loadedForId: string | null = null

const currentVersion = computed(() =>
  history.value.length ? Math.max(...history.value.map((v) => v.version)) : null
)

function formatVersionNumeral(n: number): string {
  return n === 0 ? 'O' : toRoman(n)
}

function changeTypeGlyph(t: string): string {
  const map: Record<string, string> = {
    created: '✦',
    manual_update: '✎',
    manual_delete: '✗',
    dedup_update: '⫷',
    dedup_supersede: '⫸',
    consolidation: '⊕',
    auto_summarize: '✧',
    restore: '↺',
  }
  return map[t] || '·'
}

function changeTypeLabel(t: string): string {
  const map: Record<string, string> = {
    created: 'Created',
    manual_update: 'Manual edit',
    manual_delete: 'Deletion snapshot',
    dedup_update: 'Dedup merge — new info absorbed',
    dedup_supersede: 'Dedup supersede — outdated entry replaced',
    consolidation: 'Scheduler consolidation merge',
    auto_summarize: 'Auto-summary added',
    restore: 'Restored from earlier folio',
  }
  return map[t] || t
}

function formatChangedBy(b: string): string {
  return b.startsWith('scheduler:') ? `scheduler · ${b.slice('scheduler:'.length)}` : b
}

function toggleVersion(version: number) {
  expandedVersion.value = expandedVersion.value === version ? null : version
}

function askRestore(version: number) {
  restoreTargetVersion.value = version
  showRestoreDialog.value = true
}

async function load() {
  if (!props.memoryId || loadedForId === props.memoryId || loading.value) return
  const targetId = props.memoryId
  loading.value = true
  error.value = ''
  try {
    const data = await api.getJson<MemoryVersion[]>(`/api/memories/${encodeURIComponent(targetId)}/history`)
    if (props.memoryId !== targetId) return
    history.value = data
    loadedForId = targetId
  } catch (e: unknown) {
    if (props.memoryId === targetId) {
      error.value = e instanceof Error ? e.message : 'Failed to load history'
    }
  } finally {
    loading.value = false
  }
}

async function confirmRestore() {
  if (restoreTargetVersion.value == null || !props.memoryId) return
  restoring.value = true
  try {
    await api.postJson(`/api/memories/${encodeURIComponent(props.memoryId)}/restore`, {
      version: restoreTargetVersion.value,
    })
    showRestoreDialog.value = false
    expandedVersion.value = null
    history.value = []
    loadedForId = null
    emit('restored')
  } catch (e: unknown) {
    error.value = e instanceof Error ? e.message : 'Restore failed'
  } finally {
    restoring.value = false
  }
}

watch(
  () => props.memoryId,
  () => {
    history.value = []
    error.value = ''
    expandedVersion.value = null
    loadedForId = null
    if (props.active) void load()
  }
)

watch(
  () => props.active,
  (isActive) => {
    if (isActive) void load()
  },
  { immediate: true }
)
</script>

<style scoped>
.cp-history-ornament {
  display: block;
  font-size: 22px;
  color: var(--cp-gold);
  opacity: 0.45;
  margin-bottom: 6px;
}

.cp-history-empty-headline {
  font-family: var(--cp-font-display);
  font-size: 16px;
  color: var(--cp-ink);
  margin: 0 0 8px;
}

.cp-history-empty-hint {
  font-size: 12.5px;
  color: var(--cp-ink-mute);
  max-width: 44ch;
  margin: 0 auto;
}

.cp-history-eyebrow {
  font-size: 11.5px;
  color: var(--cp-ink-mute);
  margin: 0 0 12px;
  display: flex;
  align-items: center;
  gap: 6px;
}

.cp-history-glyph {
  color: var(--cp-gold);
}

.cp-history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.cp-history-folio {
  border: 1px solid var(--cp-rule);
  border-radius: 8px;
  background: rgba(var(--cp-paper-raised-rgb), 0.5);
  overflow: hidden;
}

.cp-history-folio-open {
  border-color: rgba(var(--cp-gold-rgb), 0.5);
}

.cp-history-row {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  background: transparent;
  border: 0;
  color: var(--cp-ink);
  cursor: pointer;
  text-align: left;
  font-size: 12.5px;
}

.cp-history-numeral {
  min-width: 28px;
  font-family: var(--cp-font-display);
  color: var(--cp-gold);
  font-weight: 600;
}

.cp-history-glyph-cell {
  width: 18px;
  text-align: center;
  color: var(--cp-ink-mute);
}

.cp-history-meta {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.cp-history-actor {
  font-weight: 500;
}

.cp-history-sep,
.cp-history-when,
.cp-history-sim {
  color: var(--cp-ink-mute);
  font-size: 11.5px;
}

.cp-history-flags {
  display: inline-flex;
  gap: 5px;
  color: var(--cp-gold);
  font-style: normal;
}

.cp-history-detail {
  padding: 0 12px 12px;
  border-top: 1px solid var(--cp-rule);
}

.cp-history-reason {
  margin: 10px 0 8px;
  font-size: 12.5px;
  color: var(--cp-ink-mute);
}

.cp-detail-eyebrow {
  margin: 10px 0 4px;
  font-size: 10.5px;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--cp-ink-mute);
}

.cp-history-content {
  margin: 0;
  padding: 10px;
  border-radius: 6px;
  background: rgba(var(--cp-paper-deep-rgb), 0.7);
  border: 1px solid var(--cp-rule);
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--cp-font-body);
  font-size: 12.5px;
  line-height: 1.5;
  max-height: 260px;
  overflow: auto;
}

.cp-history-attrs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}

.cp-cat-lozenge,
.cp-tag-pill {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  border: 1px solid var(--cp-rule);
  background: rgba(var(--cp-paper-raised-rgb), 0.7);
}

.cp-history-actions {
  margin-top: 10px;
  display: flex;
  justify-content: flex-end;
}

.cp-history-action-hint {
  font-size: 11.5px;
  color: var(--cp-ink-mute);
}

.cp-history-restore-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
  border-radius: 6px;
  border: 1px solid var(--cp-gold);
  background: var(--cp-gold-faint);
  color: var(--cp-ink);
  font-size: 12px;
  cursor: pointer;
}
</style>
