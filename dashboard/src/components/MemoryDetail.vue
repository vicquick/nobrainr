<template>
  <v-card variant="flat" class="fill-height detail-card d-flex flex-column">
    <!-- Header -->
    <div class="d-flex align-center pa-4 pb-0" style="border-bottom: 1px solid rgba(255,255,255,0.06);">
      <div class="flex-grow-1 min-w-0 mr-2">
        <div class="text-h6 font-weight-bold" style="line-height: 1.3; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">
          {{ editing ? 'Edit Memory' : (memory.summary || 'Memory Detail') }}
        </div>
        <div class="text-caption text-medium-emphasis mt-1">
          {{ memory.source_type || 'unknown' }} &middot; {{ memory.source_machine || 'unknown' }}
        </div>
      </div>
      <v-btn
        :icon="editing ? 'mdi-close' : 'mdi-pencil-outline'"
        variant="text"
        size="small"
        @click="editing = !editing"
      />
      <v-btn icon="mdi-delete-outline" variant="text" size="small" color="error" @click="showDeleteDialog = true" />
    </div>

    <!-- Tabs -->
    <v-tabs
      v-model="activeTab"
      density="compact"
      height="36"
      style="border-bottom: 1px solid rgba(255,255,255,0.06); flex-shrink: 0;"
      @update:model-value="onTabChange"
    >
      <v-tab value="details" class="text-caption text-none px-4">Details</v-tab>
      <v-tab value="origin" class="text-caption text-none px-4">
        <v-icon size="13" class="mr-1">mdi-source-branch</v-icon>
        Origin
      </v-tab>
      <v-tab value="history" class="text-caption text-none px-4">
        <v-icon size="13" class="mr-1">mdi-history</v-icon>
        History
      </v-tab>
    </v-tabs>

    <!-- Tab panels -->
    <div class="flex-grow-1" style="overflow-y: auto; min-height: 0;">
      <!-- ── DETAILS TAB ─────────────────────────────────────────── -->
      <div v-show="activeTab === 'details'" class="pa-4">
        <!-- Edit Mode -->
        <template v-if="editing">
          <div class="d-flex flex-column ga-3">
            <v-text-field v-model="editForm.summary" label="Summary" />
            <v-textarea v-model="editForm.content" label="Content" rows="6" />
            <v-text-field v-model="editForm.category" label="Category" />
            <v-text-field v-model="editForm.tagsStr" label="Tags (comma-separated)" />
            <v-btn color="primary" variant="flat" @click="handleSave" :loading="saving" class="align-self-start">
              Save Changes
            </v-btn>
          </div>
        </template>

        <!-- View Mode -->
        <template v-else>
          <div class="d-flex ga-4 mb-5">
            <div class="stat-block">
              <div class="text-caption text-medium-emphasis mb-1">Importance</div>
              <div class="d-flex align-center ga-2">
                <v-progress-linear :model-value="memory.importance * 100" color="warning" height="6" rounded style="width: 80px;" />
                <span class="text-caption font-weight-medium">{{ (memory.importance * 100).toFixed(0) }}%</span>
              </div>
            </div>
            <div class="stat-block">
              <div class="text-caption text-medium-emphasis mb-1">Stability</div>
              <div class="d-flex align-center ga-2">
                <v-progress-linear :model-value="memory.stability * 100" color="success" height="6" rounded style="width: 80px;" />
                <span class="text-caption font-weight-medium">{{ (memory.stability * 100).toFixed(0) }}%</span>
              </div>
            </div>
            <div v-if="memory.quality_score != null" class="stat-block">
              <div class="text-caption text-medium-emphasis mb-1">Quality</div>
              <div class="d-flex align-center ga-2">
                <v-progress-linear :model-value="(memory.quality_score ?? 0) * 100" :color="qualityColor" height="6" rounded style="width: 80px;" />
                <span class="text-caption font-weight-medium">{{ ((memory.quality_score ?? 0) * 100).toFixed(0) }}%</span>
              </div>
            </div>
            <div class="stat-block">
              <div class="text-caption text-medium-emphasis mb-1">Accessed</div>
              <div class="text-body-2 font-weight-medium">{{ memory.access_count }}&times;</div>
            </div>
          </div>

          <div v-if="memory.quality_specificity != null" class="d-flex ga-3 mb-5" style="opacity: 0.7;">
            <div class="text-caption"><span class="text-medium-emphasis">Specificity</span> {{ memory.quality_specificity }}/5</div>
            <div class="text-caption"><span class="text-medium-emphasis">Actionability</span> {{ memory.quality_actionability }}/5</div>
            <div class="text-caption"><span class="text-medium-emphasis">Self-contained</span> {{ memory.quality_self_containment }}/5</div>
          </div>

          <div v-if="memory.category" class="mb-4">
            <span class="cp-cat-lozenge">{{ memory.category }}</span>
          </div>

          <div class="mb-5">
            <div class="cp-detail-eyebrow">Content</div>
            <!-- v-html is safe here: useMarkdown.ts pipes the content
                 through marked → DOMPurify with a strict allowlist.
                 linkifyEntities then wraps known entity canonical names
                 in <a class="cp-entity-link"> elements — onProseClick
                 delegates clicks to the router. -->
            <div class="cp-prose" v-html="renderedContent" @click="onProseClick" />
          </div>

          <div v-if="memory.tags.length" class="mb-5">
            <div class="cp-detail-eyebrow">Tags</div>
            <div class="d-flex ga-1 flex-wrap">
              <span v-for="tag in memory.tags" :key="tag" class="cp-tag-pill">{{ tag }}</span>
            </div>
          </div>

          <div v-if="facts && facts.length" class="mb-5">
            <div class="text-caption text-medium-emphasis mb-2 text-uppercase" style="letter-spacing: 0.5px;">
              Facts <span class="text-caption" style="opacity: 0.5;">({{ facts.length }})</span>
            </div>
            <div class="d-flex flex-column ga-1">
              <div v-for="fact in facts" :key="fact.id" class="fact-item pa-2 rounded">
                <v-icon icon="mdi-lightning-bolt" size="14" color="amber" class="mr-1" style="vertical-align: text-top;" />
                <span class="text-body-2">{{ fact.content }}</span>
              </div>
            </div>
          </div>

          <div v-if="entities && entities.length" class="mb-5">
            <div class="text-caption text-medium-emphasis mb-2 text-uppercase" style="letter-spacing: 0.5px;">Entities</div>
            <div class="d-flex ga-1 flex-wrap">
              <EntityBadge v-for="e in entities" :key="e.id" :type="e.entity_type" :label="e.canonical_name" />
            </div>
          </div>

          <div style="border-top: 1px solid rgba(255,255,255,0.06);" class="pt-3">
            <div class="d-flex ga-4 text-caption text-medium-emphasis">
              <span>Created {{ formatDate(memory.created_at) }}</span>
              <span>Updated {{ formatDate(memory.updated_at) }}</span>
            </div>
          </div>
        </template>
      </div>

      <!-- ── ORIGIN TAB ─────────────────────────────────────────── -->
      <MemoryOriginPane
        v-show="activeTab === 'origin'"
        :memory-id="memory.id"
        :active="activeTab === 'origin'"
        :entities="entities"
        @entity-click="(id) => router.push({ path: '/graph', query: { focus: id } })"
      />

      <!-- ── HISTORY TAB ─────────────────────────────────────────── -->
      <MemoryHistoryPane
        v-show="activeTab === 'history'"
        :memory-id="memory.id"
        :active="activeTab === 'history'"
        @restored="emit('restored')"
      />
    </div>

    <!-- Delete Dialog -->
    <v-dialog v-model="showDeleteDialog" max-width="380">
      <v-card rounded="xl" class="cp-delete-card">
        <v-card-text class="pa-5">
          <p class="cp-delete-eyebrow">Marginalia · erasure</p>
          <p class="cp-delete-title">— Strike this entry from the codex? —</p>
          <p class="cp-delete-tagline">
            <em>The line is rewritten with a tombstone hash so the same content
            cannot be re-ingested by the dedup classifier. The deletion is
            durable; recovery means re-importing the source.</em>
          </p>
        </v-card-text>
        <v-card-actions class="pa-4 pt-0">
          <v-spacer />
          <v-btn variant="text" @click="showDeleteDialog = false">Keep</v-btn>
          <v-btn color="error" variant="flat" @click="handleDelete">Strike</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-card>
</template>

<script setup lang="ts">
import { ref, reactive, watch, computed } from 'vue'
import { useRouter } from 'vue-router'
import type { Memory, Entity, Fact } from '@/types'
import EntityBadge from './EntityBadge.vue'
import MemoryOriginPane from './MemoryOriginPane.vue'
import MemoryHistoryPane from './MemoryHistoryPane.vue'
import { renderMemoryMarkdown } from '@/composables/useMarkdown'
import { linkifyEntities } from '@/composables/useEntityLinks'

const props = defineProps<{
  memory: Memory
  entities?: Entity[]
  facts?: Fact[]
}>()

const emit = defineEmits<{
  update: [body: Partial<Memory>]
  delete: []
  restored: []
}>()

const activeTab = ref('details')
const editing = ref(false)
const saving = ref(false)
const showDeleteDialog = ref(false)

const router = useRouter()

const renderedContent = computed(() =>
  linkifyEntities(renderMemoryMarkdown(props.memory.content), props.entities),
)

function onProseClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  if (!target) return
  const link = target.closest('a.cp-entity-link') as HTMLAnchorElement | null
  if (!link) return
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return
  const id = link.getAttribute('data-entity-id')
  if (!id) return
  event.preventDefault()
  router.push({ path: '/graph', query: { focus: id } })
}

const qualityColor = computed(() => {
  const q = props.memory.quality_score ?? 0
  if (q >= 0.8) return 'amber-darken-1'
  if (q >= 0.6) return 'light-green'
  if (q >= 0.4) return 'grey'
  return 'grey-darken-1'
})

const editForm = reactive({ content: '', summary: '', category: '', tagsStr: '' })

watch(() => props.memory, (m) => {
  editForm.content = m.content
  editForm.summary = m.summary || ''
  editForm.category = m.category || ''
  editForm.tagsStr = m.tags.join(', ')
  editing.value = false
  activeTab.value = 'details'
}, { immediate: true })

function formatDate(iso: string) {
  return new Date(iso).toLocaleString()
}

function onTabChange(_tab: string) {
  // Child panes watch `:active` and lazy-load on first visit.
}

async function handleSave() {
  saving.value = true
  try {
    emit('update', {
      content: editForm.content,
      summary: editForm.summary || null,
      category: editForm.category || null,
      tags: editForm.tagsStr.split(',').map(t => t.trim()).filter(Boolean),
    })
    editing.value = false
  } finally {
    saving.value = false
  }
}

function handleDelete() {
  showDeleteDialog.value = false
  emit('delete')
}
</script>

<style scoped>
/* All MemoryDetail surfaces dressed in commonplace book aesthetic — gold
   on parchment, Georgia serif throughout, rules instead of cards. */
.detail-card {
  background: transparent !important;
  font-family: var(--cp-font-body);
  color: rgba(var(--cp-ink-rgb), 0.94);
}
.detail-card :deep(.v-card-title),
.detail-card :deep(.v-tab) {
  font-family: var(--cp-font-body);
  letter-spacing: 0.04em;
}
.detail-card :deep(.v-tab--selected) { color: var(--cp-gold) !important; }
.detail-card :deep(.v-card) { background: transparent !important; }

/* ── Details tab ── */
.content-block {
  background: rgba(var(--cp-gold-rgb), 0.04);
  border: 1px solid rgba(var(--cp-gold-rgb), 0.18);
  border-left: 2px solid var(--cp-gold);
  padding: 18px 22px;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--cp-font-body);
  font-size: 16px;
  line-height: 1.75;
  max-height: 540px;
  overflow-y: auto;
  color: rgba(var(--cp-ink-rgb), 0.94);
}

/* .cp-prose moved to global tokens.css (also used by ThreadDetailView).
   See "Codex prose" section there for the rule body. */
.stat-block {
  min-width: 100px;
  font-family: var(--cp-font-body);
}
.stat-block :deep(.text-caption),
.stat-block :deep(.text-medium-emphasis) {
  font-style: italic;
  color: rgba(var(--cp-ink-rgb), 0.55) !important;
  letter-spacing: 0.05em;
}
.fact-item {
  background: rgba(var(--cp-gold-rgb), 0.04);
  border: 1px solid rgba(var(--cp-gold-rgb), 0.18);
  border-left: 2px solid rgba(var(--cp-gold-rgb), 0.55);
  font-family: var(--cp-font-body);
  font-size: 15px;
  line-height: 1.6;
  padding: 10px 14px;
}

/* ── Origin tab ── */
.origin-header {
  padding: 12px 16px;
  background: rgba(var(--cp-gold-rgb), 0.05);
  border: 1px solid rgba(var(--cp-gold-rgb), 0.18);
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 13.5px;
  color: rgba(var(--cp-ink-rgb), 0.7);
}
.origin-prefix {
  background: rgba(var(--cp-gold-rgb), 0.06);
  border: 1px solid rgba(var(--cp-gold-rgb), 0.25);
  font-family: var(--cp-font-body);
  font-style: italic;
}

/* Conversation thread */
.conversation-thread {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.msg-bubble {
  padding: 10px 14px;
  border: 1px solid transparent;
  font-family: var(--cp-font-body);
}

.role-user {
  background: rgba(var(--cp-gold-rgb), 0.05);
  border-color: rgba(var(--cp-gold-rgb), 0.18);
  border-left: 2px solid rgba(var(--cp-gold-rgb), 0.55);
}

.role-assistant {
  background: rgba(var(--cp-gold-rgb), 0.02);
  border-color: rgba(var(--cp-gold-rgb), 0.1);
}

.window-highlight.msg-bubble {
  border-color: var(--cp-gold) !important;
  background: rgba(var(--cp-gold-rgb), 0.1) !important;
  border-left: 2px solid var(--cp-gold) !important;
}

.msg-role-label {
  display: flex;
  align-items: center;
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 10px;
  letter-spacing: 0.18em;
  text-transform: uppercase;
  color: rgba(var(--cp-ink-rgb), 0.55);
  margin-bottom: 4px;
}

.window-highlight .msg-role-label {
  color: var(--cp-gold);
}

.msg-content {
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--cp-font-body);
  font-size: 15px;
  line-height: 1.7;
  color: rgba(var(--cp-ink-rgb), 0.92);
  margin: 0;
}

.tool-msg-details {
  border: 1px dotted rgba(var(--cp-gold-rgb), 0.18);
  padding: 6px 10px;
  background: rgba(var(--cp-gold-rgb), 0.02);
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 12.5px;
  color: rgba(var(--cp-ink-rgb), 0.55);
}

.tool-content {
  max-height: 220px;
  overflow-y: auto;
  font-family: var(--cp-font-body);
  font-size: 13.5px;
  color: rgba(var(--cp-ink-rgb), 0.65);
  font-style: italic;
}

.window-highlight.tool-msg-details {
  border-color: rgba(var(--cp-gold-rgb), 0.45);
  background: rgba(var(--cp-gold-rgb), 0.05);
}

/* Chunk reading pane */
.chunk-reading-pane {
  display: flex;
  flex-direction: column;
  gap: 0;
}

.chunk-block {
  padding: 14px 18px;
  border-left: 2px solid rgba(var(--cp-gold-rgb), 0.18);
  margin-bottom: 0;
  transition: all 200ms;
}

.chunk-current {
  border-left-color: var(--cp-gold) !important;
  background: rgba(var(--cp-gold-rgb), 0.05);
}

.chunk-index-label {
  display: flex;
  align-items: center;
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 12.5px;
  letter-spacing: 0.15em;
  text-transform: uppercase;
  color: rgba(var(--cp-ink-rgb), 0.45);
  margin-bottom: 6px;
}

.chunk-current .chunk-index-label {
  color: var(--cp-gold);
}

.chunk-content {
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--cp-font-body);
  font-size: 16px;
  line-height: 1.75;
  color: rgba(var(--cp-ink-rgb), 0.85);
  margin: 0;
}

.chunk-current .chunk-content {
  color: rgba(var(--cp-ink-rgb), 0.96);
}

/* ── Codex polish utilities (replacing Vuetify chip defaults) ─────
   Each previously v-chip element gets a hand-drawn marginalia
   alternative so the read pane voice matches the rest of the
   dashboard. */

/* Section header replacing `text-caption text-medium-emphasis text-uppercase`
   sequences — italic small caps + 0.18em letter spacing, gold-soft. */
.cp-detail-eyebrow {
  font-style: italic;
  font-size: 12.5px;
  letter-spacing: 0.18em;
  text-transform: uppercase;
  color: var(--cp-gold-soft);
  margin: 0 0 8px;
}

/* Category lozenge — replaces v-chip color="primary" tonal */
.cp-cat-lozenge {
  display: inline-block;
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 12.5px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--cp-gold);
  background: var(--cp-gold-trace);
  border: 1px solid var(--cp-gold-faint);
  padding: 3px 10px;
  border-radius: 2px;
}

/* Tag pill — replaces v-chip variant="outlined" */
.cp-tag-pill {
  display: inline-flex;
  align-items: center;
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 12.5px;
  letter-spacing: 0.04em;
  color: var(--cp-ink-mute);
  background: transparent;
  border: 1px solid var(--cp-rule);
  padding: 2px 8px;
  border-radius: 2px;
  transition:
    color var(--cp-dur-hover) var(--cp-ease),
    border-color var(--cp-dur-hover) var(--cp-ease);
}
.cp-tag-pill:hover { color: var(--cp-ink); border-color: var(--cp-gold-soft); }

/* "this memory" / "distilled from here" marker — replaces v-chip
   color="amber-darken-2" tonal. Reads as a marginal annotation. */
.cp-this-memory-mark {
  display: inline-block;
  font-family: var(--cp-font-body);
  font-style: italic;
  font-size: 11px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--cp-gold-bright);
  background: rgba(var(--cp-gold-rgb), 0.10);
  border: 1px solid var(--cp-gold-faint);
  padding: 1px 7px;
  border-radius: 2px;
}

/* Origin metadata k:v pill — replaces v-chip x-small outlined */
.cp-meta-pill {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  font-family: var(--cp-font-body);
  font-size: 11.5px;
  letter-spacing: 0.04em;
  color: var(--cp-ink-mute);
  background: transparent;
  border: 1px solid var(--cp-rule);
  padding: 1px 8px;
  border-radius: 2px;
}
.cp-meta-pill em {
  font-style: italic;
  color: var(--cp-gold-soft);
}

/* Delete confirmation dialog — codex voice replaces "Delete Memory?".
   The v-dialog wrapper is left intact (Vuetify owns positioning +
   focus trap there); only the card chrome is rewritten. */
.cp-delete-card {
  background:
    radial-gradient(700px 400px at 50% 0%, rgba(196, 106, 106, 0.05), transparent 70%),
    linear-gradient(180deg, var(--cp-paper) 0%, var(--cp-paper-deep) 100%) !important;
  border: 1px solid var(--cp-rule) !important;
  font-family: var(--cp-font-body);
}
.cp-delete-eyebrow {
  margin: 0 0 8px;
  font-style: italic;
  font-size: 11.5px;
  letter-spacing: 0.18em;
  text-transform: uppercase;
  color: var(--cp-gold-soft);
}
.cp-delete-title {
  margin: 0 0 8px;
  font-size: 19px;
  color: var(--cp-ink);
  font-variant: small-caps;
}
.cp-delete-tagline {
  margin: 0;
  font-size: 14.5px;
  color: var(--cp-ink-mute);
  line-height: 1.55;
  font-style: italic;
}

/* ── Scribal history ledger ──────────────────────────────────────
   The folio chronicle. Each entry is a row with a Roman-numeral
   version stamp, a glyph for the change type, the actor, and a
   relative timestamp. Click expands the row inline to reveal that
   folio's full content + restore action. */
.cp-history-eyebrow {
  margin: 0 0 14px;
  font-style: italic;
  font-size: 11.5px;
  letter-spacing: 0.18em;
  text-transform: uppercase;
  color: var(--cp-gold);
  display: flex;
  align-items: center;
  gap: 8px;
}
.cp-history-eyebrow em {
  text-transform: none;
  letter-spacing: 0.04em;
  color: var(--cp-ink-mute);
  font-style: italic;
}
.cp-history-glyph { color: var(--cp-gold); font-style: normal; }
.cp-history-ornament {
  display: block;
  font-size: 26px;
  color: var(--cp-gold-soft);
  margin: 8px 0 12px;
}
.cp-history-empty-headline {
  font-family: var(--cp-font-body);
  font-style: italic;
  color: var(--cp-ink-mute);
  margin: 0 0 6px;
  font-size: 15px;
}
.cp-history-empty-hint {
  margin: 0 auto;
  max-width: 48ch;
  font-style: italic;
  font-size: 13.5px;
  color: var(--cp-ink-faint);
  line-height: 1.55;
}

.cp-history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  font-family: var(--cp-font-body);
}
.cp-history-folio {
  border-bottom: 1px dotted var(--cp-gold-faint);
}
.cp-history-folio:last-child { border-bottom: 0; }

.cp-history-row {
  width: 100%;
  display: grid;
  grid-template-columns: 48px 24px 1fr auto;
  gap: 12px;
  align-items: baseline;
  padding: 10px 6px;
  background: transparent;
  border: 0;
  border-left: 2px solid transparent;
  text-align: left;
  cursor: pointer;
  font-family: inherit;
  color: var(--cp-ink);
  transition:
    background var(--cp-dur-hover) var(--cp-ease),
    border-left-color var(--cp-dur-hover) var(--cp-ease),
    transform var(--cp-dur-hover) var(--cp-ease);
}
.cp-history-row:hover,
.cp-history-row:focus-visible {
  background: var(--cp-gold-trace);
  border-left-color: var(--cp-gold-soft);
  transform: translateX(2px);
}
.cp-history-row:focus-visible { outline: none; }
.cp-history-folio-open .cp-history-row {
  background: var(--cp-gold-trace);
  border-left-color: var(--cp-gold);
}

.cp-history-numeral {
  font-style: italic;
  font-size: 16px;
  color: var(--cp-gold-soft);
  font-variant-numeric: tabular-nums;
  text-align: right;
  letter-spacing: 0.04em;
}
.cp-history-folio-open .cp-history-numeral { color: var(--cp-gold); }

.cp-history-glyph-cell {
  font-size: 16px;
  color: var(--cp-gold);
  text-align: center;
  line-height: 1;
}

.cp-history-meta {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 13.5px;
  color: var(--cp-ink-mute);
  font-style: italic;
  flex-wrap: wrap;
}
.cp-history-actor {
  color: var(--cp-ink);
  font-style: normal;
  font-variant-numeric: tabular-nums;
}
.cp-history-when { color: var(--cp-ink-mute); }
.cp-history-sim { color: var(--cp-gold-soft); font-variant-numeric: tabular-nums; }
.cp-history-sep { color: var(--cp-gold-faint); }

.cp-history-flags {
  display: inline-flex;
  gap: 6px;
  font-size: 14px;
  color: var(--cp-gold);
  font-style: normal;
}
.cp-history-flags em { font-style: normal; }

.cp-history-detail {
  padding: 6px 6px 18px 60px;
  animation: cp-history-detail-in 220ms var(--cp-ease-decel) both;
}
@keyframes cp-history-detail-in {
  from { opacity: 0; transform: translateY(-2px); }
  to   { opacity: 1; transform: translateY(0); }
}
.cp-history-reason {
  margin: 0 0 12px;
  font-style: italic;
  font-size: 13.5px;
  color: var(--cp-ink-mute);
  line-height: 1.55;
}
.cp-history-snapshot { margin-bottom: 12px; }
.cp-history-content {
  margin: 0;
  padding: 14px 16px;
  background: rgba(var(--cp-paper-deep-rgb), 0.35);
  border: 1px solid var(--cp-rule);
  border-left: 2px solid var(--cp-gold-soft);
  border-radius: 2px;
  font-family: var(--cp-font-body);
  font-size: 14.5px;
  line-height: 1.65;
  color: var(--cp-ink);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 320px;
  overflow-y: auto;
}

.cp-history-attrs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 12px 0;
}

.cp-history-actions {
  display: flex;
  align-items: center;
  margin-top: 8px;
}
.cp-history-action-hint {
  font-style: italic;
  color: var(--cp-gold-soft);
  font-size: 13px;
}
.cp-history-restore-btn {
  background: transparent;
  border: 1px solid var(--cp-gold);
  border-radius: 2px;
  padding: 6px 14px;
  font-family: inherit;
  font-size: 13.5px;
  color: var(--cp-gold);
  cursor: pointer;
  letter-spacing: 0.02em;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  transition:
    background var(--cp-dur-hover) var(--cp-ease),
    color var(--cp-dur-hover) var(--cp-ease),
    transform var(--cp-dur-hover) var(--cp-ease);
}
.cp-history-restore-btn:hover,
.cp-history-restore-btn:focus-visible {
  background: var(--cp-gold);
  color: var(--cp-paper);
  transform: translateY(-1px);
}
.cp-history-restore-btn:focus-visible { outline: none; }

@media (prefers-reduced-motion: reduce) {
  .cp-history-row { transition: none; }
  .cp-history-row:hover { transform: none; }
  .cp-history-detail { animation: none; }
  .cp-history-restore-btn { transition: none; }
  .cp-history-restore-btn:hover { transform: none; }
}
</style>
