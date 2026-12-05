<template>
  <v-app class="folio-app">
    <AppBar />
    <!-- Says so when the backend does not answer; see stores/connection.ts. -->
    <ConnectionBanner />
    <v-main>
      <router-view v-slot="{ Component }">
        <transition name="folio-fade" mode="out-in">
          <!-- The key changes when the backend is back after an outage (or
               the user asks to load again): the view remounts and fetches. -->
          <component :is="Component" :key="connection.generation" />
        </transition>
      </router-view>
    </v-main>
    <!-- ChatPanel is heavy (687 lines, voice/TTS deps) and only used
         when the chat toggle is active. Render it on-demand so the
         initial route paint isn't blocked on its parse + mount. -->
    <ChatPanel v-if="chatStore.isOpen || chatStore.everOpened" />
    <!-- First-visit onboarding (3 codex-voiced cards) — mounts itself,
         self-decides whether to show via localStorage. Lazy because
         99% of mounts are returning users where this never renders. -->
    <FirstVisitOnboarding />
    <!-- Cmd-K / Ctrl-K command palette. Self-mounts on the global key
         binding; the component is small (~9 KB gz) but ships motion-v
         with it, so async-load means returning users who never press
         the shortcut don't pay for it. -->
    <CommandPalette />
  </v-app>
</template>

<script setup lang="ts">
import { defineAsyncComponent } from 'vue'
import AppBar from '@/components/AppBar.vue'
import ConnectionBanner from '@/components/ConnectionBanner.vue'
import { useChatStore } from '@/stores/chat'
import { useConnectionStore } from '@/stores/connection'

const chatStore = useChatStore()
const connection = useConnectionStore()
const ChatPanel = defineAsyncComponent(() => import('@/components/ChatPanel.vue'))
const FirstVisitOnboarding = defineAsyncComponent(() => import('@/components/FirstVisitOnboarding.vue'))
const CommandPalette = defineAsyncComponent(() => import('@/components/CommandPalette.vue'))
</script>

<style>
/* GLOBAL: parchment-dark page with subtle vellum grain. Applied at the
   v-app level so every view inherits the texture without each view
   having to reproduce it. */
/* Page-wide safety: nothing should ever push the page wider than the
   viewport. box-sizing keeps padding inside the declared widths. */
html, body, #app {
  max-width: 100vw;
  overflow-x: hidden;
}
*, *::before, *::after { box-sizing: border-box; }

.folio-app {
  background:
    radial-gradient(1200px 800px at 20% 10%, rgba(var(--cp-gold-rgb), 0.04), transparent 60%),
    radial-gradient(900px 700px at 90% 90%, rgba(var(--cp-gold-rgb), 0.03), transparent 60%),
    linear-gradient(180deg, var(--cp-paper-deep) 0%, var(--cp-paper) 100%) !important;
  color: rgba(var(--cp-ink-rgb), 0.94);
  font-family: var(--cp-font-body);
  max-width: 100vw;
  overflow-x: hidden;
}

/* Vuetify v-main background override */
.v-application {
  background: transparent !important;
}
.v-main { background: transparent !important; }

/* Page transition — opacity-only fade with codex motion tokens.
   Asymmetric in/out: enter uses decel ease, leave uses accel — matches
   how a real reader turns a page (the new page settles, the old page
   exits briskly). Falls back to 200ms if tokens haven't loaded. */
.folio-fade-enter-active {
  transition: opacity var(--cp-dur-route, 180ms) var(--cp-ease-decel, cubic-bezier(0, 0, 0.2, 1));
}
.folio-fade-leave-active {
  transition: opacity var(--cp-dur-out, 150ms) var(--cp-ease-accel, cubic-bezier(0.4, 0, 1, 1));
}
.folio-fade-enter-from, .folio-fade-leave-to {
  opacity: 0;
}

/* Global scrollbar — gold thread on parchment */
::-webkit-scrollbar { width: 10px; height: 10px; }
::-webkit-scrollbar-track { background: rgba(var(--cp-paper-deep-rgb), 0.3); }
::-webkit-scrollbar-thumb {
  background: rgba(var(--cp-gold-rgb), 0.2);
  border: 2px solid transparent;
  background-clip: padding-box;
}
::-webkit-scrollbar-thumb:hover {
  background: rgba(var(--cp-gold-rgb), 0.4);
  background-clip: padding-box;
  border: 2px solid transparent;
}

/* Selection — gold ink */
::selection {
  background: rgba(var(--cp-gold-rgb), 0.3);
  color: rgba(var(--cp-ink-rgb), 0.98);
}

/* Form controls — global tints */
input, textarea, select {
  font-family: var(--cp-font-body);
}
</style>
