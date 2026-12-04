<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'

import { errorDetail, statusOf } from '@/api/client'
import { api } from '@/api/management'
import ApiDoc from '@/components/ApiDoc.vue'
import TopBar from '@/components/TopBar.vue'
import { useApiTestContext } from '@/composables/apiTestContext'
import type { BenchHistoryRecord, BenchJob, LlmModel, ModelsLlm } from '@/types/api'
import type { ApiParam, ApiRequestSpec, ApiResponseSpec, TestField } from '@/types/ui'
import { deviceBadge, fmtClock, fmtInt, memoryText } from '@/utils/format'

type Tab = 'models' | 'api'

const { t } = useI18n()
const { error: contextError, load: loadContext, kindContext } = useApiTestContext()

// Every sample body must name a model the matching tester can actually pick. That picker is
// narrowed by api_models.generate and otherwise derived from the declared pool, so the
// examples read the same /api-test/models payload instead of naming a model by hand.
const exampleModel = computed(
  () => kindContext('chat')?.default_model ?? kindContext('generate')?.default_model ?? '<model>',
)

const data = ref<ModelsLlm>({ models: [], aliases: [], num_ctx_overrides: {} })
const lastUpdated = ref('')
const loadError = ref('')
const keyword = ref('')
const refreshing = ref(false)
// This projection probes every upstream, so it can take seconds when one of them is down;
// the tables must not read "no models" while the first response is still in flight.
const loaded = ref(false)
const tab = ref<Tab>('models')

const models = computed<LlmModel[]>(() => {
  const needle = keyword.value.trim().toLowerCase()
  if (!needle) return data.value.models
  return data.value.models.filter(
    (m) =>
      m.model.toLowerCase().includes(needle) ||
      m.display.toLowerCase().includes(needle) ||
      (m.target ?? '').toLowerCase().includes(needle) ||
      m.upstream.toLowerCase().includes(needle),
  )
})

/** A derived model is measured through the instance it actually runs on. */
function realModel(m: LlmModel): string {
  return m.target ?? m.model
}

function rowTitle(m: LlmModel): string | undefined {
  if (m.derived) return t('common.derivedFrom', { target: m.target ?? '' })
  return m.alias ? t('common.realModel', { model: m.model }) : undefined
}

/** `think: false` in the alias params is what the speed test should measure. */
function benchThink(m: LlmModel): string | undefined {
  const think = m.params?.think
  if (typeof think !== 'boolean') return undefined
  return think ? 'true' : 'false'
}

/** Pinned parameters rendered as `key=value` pairs, the way config.yaml reads. */
function paramsText(params: Record<string, unknown> | null | undefined): string {
  if (!params) return ''
  const entries = Object.entries(params)
  if (!entries.length) return ''
  return entries.map(([key, value]) => `${key}=${typeof value === 'string' ? value : JSON.stringify(value)}`).join(', ')
}

/** A hosted provider has no resident-model API: the probe answering is the only state. */
function stateText(m: LlmModel): string {
  if (m.type === 'opencode') return m.running ? t('common.online') : t('common.offline')
  return m.running ? t('common.running') : t('common.notLoaded')
}

function sourceText(source: string | null | undefined): string {
  if (source === 'server') return t('modelsLlm.source.server')
  if (source === 'client-cloud') return t('modelsLlm.source.cloud')
  if (source === 'client*') return t('modelsLlm.source.clientFallback')
  if (source === 'client') return t('modelsLlm.source.client')
  return source || '—'
}

function sourceClass(source: string | null | undefined): string {
  if (source === 'server') return 'ok'
  if (source === 'client-cloud') return 'ok'
  if (source === 'client*') return 'err'
  return 'idle'
}

/** Short label describing what the three cards mean for this measurement mode. */
function metricNote(result: { config: { kind?: string; is_cloud?: boolean } }): string {
  if (result.config.kind === 'embed') return t('modelsLlm.benchModal.noteEmbed')
  if (result.config.kind === 'rerank') return t('modelsLlm.benchModal.noteRerank')
  if (result.config.kind === 'decision') return t('modelsLlm.benchModal.noteDecision')
  if (result.config.is_cloud) return t('modelsLlm.benchModal.noteCloud')
  return ''
}

function isNonTokenMode(result: { config: { kind?: string } }): boolean {
  return result.config.kind === 'embed' || result.config.kind === 'rerank' || result.config.kind === 'decision'
}

// --------------------------------------------------------------------------- //
// Speed-test modal: kicks off an async bench job and polls until it finishes.
// --------------------------------------------------------------------------- //
const bench = ref<{
  open: boolean
  upstream: string
  model: string
  think?: string
  job: BenchJob | null
  error: string
}>({ open: false, upstream: '', model: '', job: null, error: '' })
let benchTimer: ReturnType<typeof setInterval> | null = null

function clearBenchTimer() {
  if (benchTimer !== null) {
    clearInterval(benchTimer)
    benchTimer = null
  }
}

async function pollBench() {
  if (!bench.value.job) return
  try {
    const res = await api.benchStatus(bench.value.job.job_id)
    bench.value.job = res.data
    if (res.data.status === 'done' || res.data.status === 'failed') {
      clearBenchTimer()
      if (res.data.status === 'done') {
        // A finished run does two things the page must reflect without a manual refresh:
        // it appends a history row, and it leaves the model resident on the upstream
        // (so the device/state badge changes). Drop the cached hover records for this
        // pair, re-read them if the popover is showing right now, and reload the whole
        // model projection so the running/VRAM columns update too.
        const key = `${bench.value.upstream}/${bench.value.model}`
        delete tip.value.cache[key]
        if (
          tip.value.show &&
          tip.value.upstream === bench.value.upstream &&
          tip.value.model === bench.value.model
        ) {
          void refreshTipRecords(bench.value.upstream, bench.value.model, key)
        }
        void load()
      }
    }
  } catch (error) {
    clearBenchTimer()
    bench.value.error = errorDetail(error)
  }
}

async function runBench(upstream: string, model: string, think?: string) {
  clearBenchTimer()
  bench.value = { open: true, upstream, model, think, job: null, error: '' }
  try {
    const res = await api.benchStart({ upstream, model, think })
    bench.value.job = {
      job_id: res.data.job_id,
      upstream,
      model,
      status: 'pending',
      progress: { completed: 0, total: 0, warmup: false },
      result: null,
      error: null,
      created_at: '',
      finished_at: null,
    }
    await pollBench()
    benchTimer = setInterval(pollBench, 1000)
  } catch (error) {
    if (statusOf(error) === 401) return
    bench.value.error = errorDetail(error)
  }
}

function startBench(m: LlmModel) {
  return runBench(m.upstream, realModel(m), benchThink(m))
}

function rerunBench() {
  return runBench(bench.value.upstream, bench.value.model, bench.value.think)
}

function closeBench() {
  clearBenchTimer()
  bench.value.open = false
}

// --------------------------------------------------------------------------- //
// Unload: free VRAM/RAM by asking Ollama to release a resident model. Only native
// ollama upstreams support it; a success reloads the projection so the badge flips.
// --------------------------------------------------------------------------- //
const unloading = ref<string>('') // `${upstream}/${model}` currently unloading

async function unloadModel(m: LlmModel) {
  const key = `${m.upstream}/${realModel(m)}`
  if (unloading.value) return
  unloading.value = key
  try {
    await api.modelUnload(m.upstream, realModel(m))
    await load()
  } catch (error) {
    if (statusOf(error) !== 401) unloadError.value = errorDetail(error)
  } finally {
    unloading.value = ''
  }
}

const unloadError = ref('')

// --------------------------------------------------------------------------- //
// Hover popover: fetch the latest 3 speed records for a (upstream, model) and float
// them next to the row. Lazily loaded, debounced, and cached per (upstream, model).
// --------------------------------------------------------------------------- //
const tip = ref<{
  show: boolean
  x: number
  y: number
  upstream: string
  model: string
  records: BenchHistoryRecord[]
  loading: boolean
  error: string
  cache: Record<string, BenchHistoryRecord[]>
}>({
  show: false,
  x: 0,
  y: 0,
  upstream: '',
  model: '',
  records: [],
  loading: false,
  error: '',
  cache: {},
})
let tipDebounce: ReturnType<typeof setTimeout> | null = null

function onRowEnter(m: LlmModel, ev: MouseEvent) {
  if (tipDebounce !== null) clearTimeout(tipDebounce)
  tipDebounce = setTimeout(() => showTip(m, ev), 250)
}

function showTip(m: LlmModel, ev: MouseEvent) {
  const model = realModel(m)
  const key = `${m.upstream}/${model}`
  tip.value.upstream = m.upstream
  tip.value.model = model
  tip.value.x = ev.clientX + 14
  tip.value.y = ev.clientY + 14
  tip.value.show = true
  const cached = tip.value.cache[key]
  if (cached) {
    tip.value.records = cached
    return
  }
  return refreshTipRecords(m.upstream, model, key)
}

/** Fetch speed history straight from the API (ignoring the cache) and paint it if the
 *  popover still shows this pair. Used by showTip on a cache miss and by pollBench after
 *  a run completes to invalidate the just-refreshed row. */
async function refreshTipRecords(upstream: string, model: string, key: string) {
  tip.value.loading = true
  tip.value.error = ''
  tip.value.records = []
  try {
    const res = await api.benchHistory(upstream, model)
    const recs = res.data.records || []
    tip.value.cache[key] = recs
    if (tip.value.upstream === upstream && tip.value.model === model) {
      tip.value.records = recs
      tip.value.loading = false
    }
  } catch (error) {
    if (tip.value.upstream === upstream && tip.value.model === model) {
      tip.value.loading = false
      tip.value.error = statusOf(error) === 401 ? '' : errorDetail(error)
    }
  }
}

function onRowLeave() {
  if (tipDebounce !== null) clearTimeout(tipDebounce)
  tip.value.show = false
}

onBeforeUnmount(() => {
  clearBenchTimer()
  if (tipDebounce !== null) clearTimeout(tipDebounce)
})

const authHeaders: string[][] = [
  ['Authorization', 'Bearer <API_KEY>'],
  ['Content-Type', 'application/json'],
]

const generateParams = computed<ApiParam[]>(() => [
  { name: 'model', type: 'string', required: true, desc: t('modelsLlm.generateParams.model') },
  { name: 'prompt', type: 'string', required: true, desc: t('modelsLlm.generateParams.prompt') },
  { name: 'system', type: 'string', required: false, desc: t('modelsLlm.generateParams.system') },
  { name: 'template', type: 'string', required: false, desc: t('modelsLlm.generateParams.template') },
  { name: 'raw', type: 'boolean', required: false, desc: t('modelsLlm.generateParams.raw') },
  { name: 'context', type: 'integer[]', required: false, desc: t('modelsLlm.generateParams.context') },
  { name: 'images', type: 'string[]', required: false, desc: t('modelsLlm.generateParams.images') },
  { name: 'format', type: '"json" | object', required: false, desc: t('modelsLlm.generateParams.format') },
  { name: 'stream', type: 'boolean', required: false, desc: t('modelsLlm.generateParams.stream') },
  { name: 'think', type: 'boolean', required: false, desc: t('modelsLlm.generateParams.think') },
  { name: 'keep_alive', type: 'string | number', required: false, desc: t('modelsLlm.generateParams.keepAlive') },
  { name: 'logprobs', type: 'boolean', required: false, desc: t('modelsLlm.generateParams.logprobs') },
  { name: 'top_logprobs', type: 'integer', required: false, desc: t('modelsLlm.generateParams.topLogprobs') },
  { name: 'options', type: 'object', required: false, desc: t('modelsLlm.generateParams.options') },
])

const generateRequest = computed<ApiRequestSpec>(() => ({
  method: 'POST',
  path: '/api/generate',
  headers: authHeaders,
  body: {
    model: exampleModel.value,
    prompt: '写一首关于编程的诗：',
    raw: true,
    stream: false,
    keep_alive: '3m',
    options: { temperature: 0, num_predict: 256 },
  },
}))

const generateResponse = computed<ApiResponseSpec>(() => ({
  status: '200',
  contentType: 'application/x-ndjson',
  note: t('modelsLlm.responses.generateNote'),
  body:
    `{"model":"${exampleModel.value}","response":"代码","done":false}\n` +
    `{"model":"${exampleModel.value}","response":"如诗行","done":true,"done_reason":"stop",` +
    '"prompt_eval_count":12,"eval_count":50}',
}))

const chatParams = computed<ApiParam[]>(() => [
  { name: 'model', type: 'string', required: true, desc: t('modelsLlm.chatParams.model') },
  { name: 'messages', type: 'array', required: true, desc: t('modelsLlm.chatParams.messages') },
  { name: 'temperature', type: 'number', required: false, desc: t('modelsLlm.chatParams.temperature') },
  { name: 'max_tokens', type: 'integer', required: false, desc: t('modelsLlm.chatParams.maxTokens') },
  { name: 'stream', type: 'boolean', required: false, desc: t('modelsLlm.chatParams.stream') },
  { name: 'reasoning_effort', type: 'string', required: false, desc: t('modelsLlm.chatParams.reasoningEffort') },
  { name: 'tools', type: 'array', required: false, desc: t('modelsLlm.chatParams.tools') },
])

const chatRequest = computed<ApiRequestSpec>(() => ({
  method: 'POST',
  path: '/v1/chat/completions',
  headers: authHeaders,
  body: {
    model: exampleModel.value,
    messages: [
      { role: 'system', content: '你是一个有帮助的助手' },
      { role: 'user', content: '什么是机器学习？' },
    ],
    temperature: 0.7,
    max_tokens: 500,
    stream: false,
  },
}))

const chatResponse = computed<ApiResponseSpec>(() => ({
  status: '200',
  contentType: 'application/json',
  note: t('modelsLlm.responses.chatNote'),
  body: {
    id: 'chatcmpl-abc123',
    object: 'chat.completion',
    created: 1694000000,
    model: exampleModel.value,
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: '机器学习是人工智能的一个分支...' },
        finish_reason: 'stop',
      },
    ],
    usage: { prompt_tokens: 25, completion_tokens: 100, total_tokens: 125 },
  },
}))

const messagesParams = computed<ApiParam[]>(() => [
  { name: 'model', type: 'string', required: false, desc: t('modelsLlm.messagesParams.model') },
  { name: 'system', type: 'string | array', required: false, desc: t('modelsLlm.messagesParams.system') },
  { name: 'messages', type: 'array', required: true, desc: t('modelsLlm.messagesParams.messages') },
  { name: 'max_tokens', type: 'integer', required: true, desc: t('modelsLlm.messagesParams.maxTokens') },
  { name: 'temperature', type: 'number', required: false, desc: t('modelsLlm.messagesParams.temperature') },
  { name: 'top_p', type: 'number', required: false, desc: t('modelsLlm.messagesParams.topP') },
  { name: 'top_k', type: 'integer', required: false, desc: t('modelsLlm.messagesParams.topK') },
  { name: 'stop_sequences', type: 'string[]', required: false, desc: t('modelsLlm.messagesParams.stopSequences') },
  { name: 'stream', type: 'boolean', required: false, desc: t('modelsLlm.messagesParams.stream') },
])

const messagesRequest = computed<ApiRequestSpec>(() => ({
  method: 'POST',
  path: '/v1/messages',
  headers: authHeaders,
  body: {
    model: exampleModel.value,
    max_tokens: 256,
    system: '你是一个有帮助的助手',
    messages: [{ role: 'user', content: '什么是机器学习？' }],
    stream: false,
  },
}))

const messagesResponse = computed<ApiResponseSpec>(() => ({
  status: '200',
  contentType: 'application/json',
  note: t('modelsLlm.responses.messagesNote'),
  body: {
    id: 'msg_abc123',
    type: 'message',
    role: 'assistant',
    model: exampleModel.value,
    content: [{ type: 'text', text: '机器学习是人工智能的一个分支...' }],
    stop_reason: 'end_turn',
    stop_sequence: null,
    usage: { input_tokens: 25, output_tokens: 100 },
  },
}))

// The tester mirrors the parameter table above, minus `model` (the selector owns it).
const messagesFields = computed<TestField[]>(() => [
  {
    key: 'messages',
    label: t('modelsLlm.messagesParams.messages'),
    type: 'json',
    required: true,
    def: '[{"role":"user","content":"Hello"}]',
    wide: true,
  },
  { key: 'system', label: t('modelsLlm.messagesParams.system'), type: 'textarea', wide: true },
  { key: 'max_tokens', label: t('modelsLlm.messagesParams.maxTokens'), type: 'number', def: '256' },
  { key: 'temperature', label: t('modelsLlm.messagesParams.temperature'), type: 'number' },
  { key: 'top_p', label: t('modelsLlm.messagesParams.topP'), type: 'number' },
  { key: 'top_k', label: t('modelsLlm.messagesParams.topK'), type: 'number' },
  { key: 'stop_sequences', label: t('modelsLlm.messagesParams.stopSequences'), type: 'lines', hint: t('common.onePerLine') },
  { key: 'stream', label: t('modelsLlm.messagesParams.stream'), type: 'bool', def: 'false', hint: t('modelsLlm.tester.streamHint') },
])

// The tester forms mirror the parameter tables above, minus `model` (the selector owns it).
// `def` is the value the window starts with; a boolean that has one is a checkbox and is always
// sent explicitly, while an input left empty is kept out of the body.
const generateFields = computed<TestField[]>(() => [
  { key: 'prompt', label: t('modelsLlm.generateParams.prompt'), type: 'textarea', required: true, def: 'Hello', wide: true },
  { key: 'system', label: t('modelsLlm.generateParams.system'), type: 'textarea', wide: true },
  { key: 'template', label: t('modelsLlm.generateParams.template'), type: 'text' },
  { key: 'raw', label: t('modelsLlm.generateParams.raw'), type: 'bool', def: 'false' },
  { key: 'images', label: t('modelsLlm.generateParams.images'), type: 'lines', hint: t('common.onePerLine') },
  { key: 'format', label: t('modelsLlm.generateParams.format'), type: 'select', options: ['', 'json'] },
  // The endpoint streams when `stream` is omitted, but a test window that streams by default
  // hides the whole answer behind chunk assembly; it starts off so the first Run is one JSON.
  { key: 'stream', label: t('modelsLlm.generateParams.stream'), type: 'bool', def: 'false', hint: t('modelsLlm.tester.streamHint') },
  // Thinking is on by default for a thinking model; the window starts with it off, like the
  // benchmark and the shipped `-nothink` aliases.
  { key: 'think', label: t('modelsLlm.generateParams.think'), type: 'bool', def: 'false' },
  { key: 'keep_alive', label: t('modelsLlm.generateParams.keepAlive'), type: 'text', def: '5m' },
  { key: 'logprobs', label: t('modelsLlm.generateParams.logprobs'), type: 'bool', def: 'false' },
  { key: 'top_logprobs', label: t('modelsLlm.generateParams.topLogprobs'), type: 'number' },
  { key: 'options.temperature', label: t('modelsLlm.tester.temperature'), type: 'number' },
  { key: 'options.top_p', label: t('modelsLlm.tester.topP'), type: 'number' },
  { key: 'options.num_ctx', label: t('modelsLlm.tester.numCtx'), type: 'number' },
  { key: 'options.num_predict', label: t('modelsLlm.tester.numPredict'), type: 'number' },
])

const chatFields = computed<TestField[]>(() => [
  {
    key: 'messages',
    label: t('modelsLlm.chatParams.messages'),
    type: 'json',
    required: true,
    def: '[{"role":"user","content":"Hello"}]',
    wide: true,
  },
  { key: 'temperature', label: t('modelsLlm.chatParams.temperature'), type: 'number' },
  { key: 'max_tokens', label: t('modelsLlm.chatParams.maxTokens'), type: 'number' },
  { key: 'stream', label: t('modelsLlm.chatParams.stream'), type: 'bool', def: 'false', hint: t('modelsLlm.tester.streamHint') },
  { key: 'reasoning_effort', label: t('modelsLlm.chatParams.reasoningEffort'), type: 'select', options: ['', 'none', 'low', 'medium', 'high'] },
  { key: 'tools', label: t('modelsLlm.chatParams.tools'), type: 'json', wide: true },
])

async function load() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const response = await api.modelsLlm()
    data.value = response.data
    loaded.value = true
    lastUpdated.value = fmtClock(new Date().toISOString())
    loadError.value = ''
  } catch (error) {
    if (statusOf(error) !== 401) loadError.value = errorDetail(error)
  } finally {
    refreshing.value = false
  }
}

onMounted(() => {
  void load()
  void loadContext()
})
</script>

<template>
  <TopBar
    :title="t('nav.modelsLlm')"
    :sub="t('modelsLlm.sub')"
    refreshable
    :loading="refreshing"
    :last-updated="lastUpdated"
    @refresh="load"
  />

  <div v-if="loadError" class="warn-strip">⚠ {{ loadError }}</div>
  <div v-if="contextError" class="warn-strip">⚠ {{ contextError }}</div>
  <div v-if="unloadError" class="warn-strip" @click="unloadError = ''">⚠ {{ unloadError }} ✕</div>

  <div class="tabs" role="tablist">
    <button
      class="tab"
      :class="{ on: tab === 'models' }"
      role="tab"
      :aria-selected="tab === 'models'"
      @click="tab = 'models'"
    >
      {{ t('modelsLlm.tabs.models') }}
      <span class="count">{{ loaded ? data.models.length : '—' }}</span>
    </button>
    <button
      class="tab"
      :class="{ on: tab === 'api' }"
      role="tab"
      :aria-selected="tab === 'api'"
      @click="tab = 'api'"
    >
      {{ t('modelsLlm.tabs.api') }}
      <span class="count">3</span>
    </button>
  </div>

  <template v-if="tab === 'models'">
    <div class="filters">
      <div class="field">
        <label for="kw">{{ t('modelsLlm.filter.label') }}</label>
        <input id="kw" v-model="keyword" class="inp" :placeholder="t('modelsLlm.filter.placeholder')" />
      </div>
      <div class="field" style="margin-left: auto; align-items: flex-end">
        <label>&nbsp;</label>
        <span class="chip">{{
          loaded ? t('modelsLlm.count', { shown: models.length, total: data.models.length }) : t('common.loading')
        }}</span>
      </div>
    </div>

    <div>
      <div class="view-title">
        {{ t('modelsLlm.mapping.title') }} <span class="tag">config.yaml · upstreams[].models</span>
        <span class="tag s2">{{ t('modelsLlm.mapping.hint') }}</span>
      </div>
      <div class="card tight">
        <table class="tbl-models">
          <colgroup>
            <col />
            <col class="c-upstream" />
            <col class="c-type" />
            <col class="c-ctx" />
            <col class="c-device" />
            <col class="c-mem" />
            <col class="c-state" />
            <col class="c-op" />
          </colgroup>
          <thead>
            <tr>
              <th>{{ t('modelsLlm.columns.model') }}</th>
              <th>{{ t('modelsLlm.columns.upstream') }}</th>
              <th>{{ t('modelsLlm.columns.type') }}</th>
              <th>num_ctx</th>
              <th>{{ t('modelsLlm.columns.device') }}</th>
              <th>{{ t('modelsLlm.columns.memory') }}</th>
              <th>{{ t('modelsLlm.columns.state') }}</th>
              <th>{{ t('modelsLlm.columns.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="m in models"
              :key="`${m.upstream}/${m.model}`"
              @mouseenter="onRowEnter(m, $event)"
              @mouseleave="onRowLeave"
            >
              <td class="mono" :title="rowTitle(m)">
                {{ m.display }}
                <span v-if="m.wildcard" class="chip s2" :title="t('common.wildcardTip')">wildcard</span>
                <span v-if="m.alias" class="chip s2" :title="t('common.aliasTip')">alias</span>
                <span v-if="m.derived" class="chip s2" :title="t('common.derivedTip')">derived</span>
              </td>
              <td>{{ m.upstream }}</td>
              <td><span class="chip">{{ m.type }}</span></td>
              <td class="mono">{{ fmtInt(m.num_ctx) }}</td>
              <td><span class="badge" :class="deviceBadge(m.device, m.device_ratio).cls">{{ deviceBadge(m.device, m.device_ratio).text }}</span></td>
              <td class="mono">{{ memoryText(m.vram_gib, m.size_gib) }}</td>
              <td>
                <span class="badge" :class="m.running ? 'ok' : 'idle'">● {{ stateText(m) }}</span>
              </td>
              <td>
                <div class="row-actions">
                  <button class="bench-btn" :disabled="bench.open" @click="startBench(m)">{{ t('modelsLlm.bench') }}</button>
                  <button
                    v-if="m.type === 'ollama' && m.running"
                    class="unload-btn"
                    :disabled="!!unloading || bench.open"
                    :title="t('modelsLlm.unloadTip')"
                    @click="unloadModel(m)"
                  >
                    {{ unloading === `${m.upstream}/${realModel(m)}` ? '…' : t('modelsLlm.unload') }}
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!models.length">
              <td colspan="8" class="empty">{{ loaded ? t('modelsLlm.emptyModels') : t('common.loading') }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div>
      <div class="view-title">
        {{ t('modelsLlm.aliases.title') }}
        <span class="tag">config.yaml · aliases + upstreams[].model_aliases</span>
      </div>
      <div class="card tight">
        <table class="alias-table">
          <colgroup>
            <col class="c-name" />
            <col class="c-kind" />
            <col class="c-target" />
            <col class="c-upstream" />
            <col class="c-params" />
          </colgroup>
          <thead>
            <tr>
              <th>{{ t('modelsLlm.aliases.alias') }}</th>
              <th>{{ t('modelsLlm.aliases.kind') }}</th>
              <th>{{ t('modelsLlm.aliases.target') }}</th>
              <th>{{ t('modelsLlm.aliases.upstream') }}</th>
              <th>{{ t('modelsLlm.aliases.params') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="a in data.aliases" :key="a.alias">
              <td class="mono" :title="a.description || undefined">{{ a.alias }}</td>
              <td>
                <span class="chip s2">{{
                  a.kind === 'rename' ? t('modelsLlm.aliases.kindRename') : t('modelsLlm.aliases.kindDerived')
                }}</span>
              </td>
              <td class="mono" :title="a.description || undefined">{{ a.target }}</td>
              <td>{{ a.upstream || '—' }}</td>
              <td class="mono">{{ paramsText(a.params) || '—' }}</td>
            </tr>
            <tr v-if="!data.aliases.length">
              <td colspan="5" class="empty">{{ loaded ? t('modelsLlm.aliases.empty') : t('common.loading') }}</td>
            </tr>
          </tbody>
        </table>
        <div class="api-note">{{ t('modelsLlm.aliases.note') }}</div>
      </div>
    </div>

    <div>
      <div class="view-title">{{ t('modelsLlm.overrides.title') }} <span class="tag">num_ctx_overrides</span></div>
      <div class="card tight">
        <table>
          <thead>
            <tr>
              <th>{{ t('modelsLlm.overrides.model') }}</th>
              <th>num_ctx</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(value, model) in data.num_ctx_overrides" :key="model">
              <td class="mono">{{ model }}</td>
              <td class="mono">{{ fmtInt(value) }}</td>
            </tr>
            <tr v-if="!Object.keys(data.num_ctx_overrides).length">
              <td colspan="2" class="empty">{{ loaded ? t('modelsLlm.overrides.empty') : t('common.loading') }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </template>

  <template v-else>
    <div class="api-lead">
      <i18n-t keypath="modelsLlm.apiLead.body" scope="global">
        <template #model><code>model</code></template>
        <template #overrides><code>num_ctx_overrides</code></template>
        <template #strong
          ><b
            ><i18n-t keypath="modelsLlm.apiLead.streamNote" scope="global"
              ><template #stream><code>stream</code></template></i18n-t
            ></b
          ></template
        >
        <template #method><span class="mono">POST</span></template>
        <template #code><b>405</b></template>
      </i18n-t>
    </div>

    <ApiDoc
      :title="t('modelsLlm.docs.generateTitle')"
      tag="/api/generate"
      :params="generateParams"
      :request="generateRequest"
      :response="generateResponse"
      :note="t('modelsLlm.docs.generateNote')"
      :tester="{ kind: 'generate', fields: generateFields }"
    />

    <ApiDoc
      :title="t('modelsLlm.docs.chatTitle')"
      tag="/v1/chat/completions"
      :params="chatParams"
      :request="chatRequest"
      :response="chatResponse"
      :note="t('modelsLlm.docs.chatNote')"
      :tester="{ kind: 'chat', fields: chatFields }"
    />

    <ApiDoc
      :title="t('modelsLlm.docs.messagesTitle')"
      tag="/v1/messages"
      :params="messagesParams"
      :request="messagesRequest"
      :response="messagesResponse"
      :note="t('modelsLlm.docs.messagesNote')"
      :tester="{ kind: 'messages', fields: messagesFields }"
    />
  </template>

  <div class="foot">{{ t('common.footReadOnly', { page: t('nav.modelsLlm') }) }}</div>

  <!-- Speed-test modal -->
  <div v-if="bench.open" class="modal-overlay" @click.self="closeBench">
    <div class="modal" role="dialog" aria-modal="true">
      <div class="modal-head">
        <div>
          <div class="modal-title">{{ t('modelsLlm.benchModal.title') }}</div>
          <div class="modal-sub mono">{{ bench.model }} · {{ bench.upstream }}</div>
        </div>
        <button class="icon-btn" :aria-label="t('modelsLlm.benchModal.close')" @click="closeBench">✕</button>
      </div>

      <div class="modal-body">
        <div v-if="bench.error" class="bench-error">⚠ {{ bench.error }}</div>

        <template v-else-if="!bench.job || bench.job.status === 'pending' || bench.job.status === 'running'">
          <div class="bench-progress">
            <span class="spinner"></span>
            <div>
              <div class="bp-line">{{ t('modelsLlm.benchModal.running') }}</div>
              <div class="bp-sub" v-if="bench.job && bench.job.progress.total">
                {{ t('modelsLlm.benchModal.progress', { done: bench.job.progress.completed, total: bench.job.progress.total }) }}
                <span v-if="bench.job.progress.warmup">{{ t('modelsLlm.benchModal.warmupNote') }}</span>
              </div>
              <div class="bp-sub" v-else>{{ t('modelsLlm.benchModal.connecting') }}</div>
            </div>
          </div>
        </template>

        <template v-else-if="bench.job.status === 'failed'">
          <div class="bench-error">
            ⚠ {{ t('modelsLlm.benchModal.failed', { error: bench.job.error || t('modelsLlm.benchModal.unknownError') }) }}
          </div>
          <button class="bench-btn wide" @click="rerunBench()">{{ t('modelsLlm.benchModal.rerun') }}</button>
        </template>

        <template v-else-if="bench.job.result">
          <div class="badge" :class="sourceClass(bench.job.result.timing_source)">
            {{ sourceText(bench.job.result.timing_source) }}
          </div>

          <div v-if="metricNote(bench.job.result)" class="bench-note">
            {{ metricNote(bench.job.result) }}
          </div>

          <div class="stat-grid">
            <div class="stat-card">
              <div class="stat-label">{{ t('modelsLlm.benchModal.decode') }}</div>
              <div class="stat-value">{{ fmtInt(Math.round(bench.job.result.steady.decode.mean)) }}</div>
              <div class="stat-unit">tok/s</div>
              <div class="stat-meta">
                {{
                  t('modelsLlm.benchModal.statMeta', {
                    std: fmtInt(Math.round(bench.job.result.steady.decode.std_dev)),
                    min: fmtInt(Math.round(bench.job.result.steady.decode.min)),
                    max: fmtInt(Math.round(bench.job.result.steady.decode.max)),
                  })
                }}
              </div>
            </div>
            <div class="stat-card">
              <div class="stat-label">{{ t('modelsLlm.benchModal.prefill') }}</div>
              <div class="stat-value">{{ fmtInt(Math.round(bench.job.result.steady.prefill.mean)) }}</div>
              <div class="stat-unit">tok/s</div>
              <div class="stat-meta">
                {{
                  t('modelsLlm.benchModal.statMeta', {
                    std: fmtInt(Math.round(bench.job.result.steady.prefill.std_dev)),
                    min: fmtInt(Math.round(bench.job.result.steady.prefill.min)),
                    max: fmtInt(Math.round(bench.job.result.steady.prefill.max)),
                  })
                }}
              </div>
            </div>
            <div class="stat-card">
              <template v-if="isNonTokenMode(bench.job.result) || bench.job.result.config.is_cloud">
                <div class="stat-label">{{ t('modelsLlm.benchModal.latency') }}</div>
                <div class="stat-value">{{ fmtInt(Math.round(bench.job.result.steady.latency?.mean_ms || 0)) }}</div>
                <div class="stat-unit">ms</div>
                <div class="stat-meta">
                  {{
                    t('modelsLlm.benchModal.statMeta', {
                      std: fmtInt(Math.round(bench.job.result.steady.latency?.std_dev || 0)),
                      min: fmtInt(Math.round(bench.job.result.steady.latency?.min || 0)),
                      max: fmtInt(Math.round(bench.job.result.steady.latency?.max || 0)),
                    })
                  }}
                </div>
              </template>
              <template v-else>
                <div class="stat-label">{{ t('modelsLlm.benchModal.ttft') }}</div>
                <div class="stat-value">{{ fmtInt(Math.round(bench.job.result.steady.ttft.mean_ms)) }}</div>
                <div class="stat-unit">ms</div>
                <div class="stat-meta">
                  {{
                    t('modelsLlm.benchModal.statMeta', {
                      std: fmtInt(Math.round(bench.job.result.steady.ttft.std_dev)),
                      min: fmtInt(Math.round(bench.job.result.steady.ttft.min)),
                      max: fmtInt(Math.round(bench.job.result.steady.ttft.max)),
                    })
                  }}
                </div>
              </template>
            </div>
          </div>

          <div class="view-title" style="margin-top: 14px">
            {{ t('modelsLlm.benchModal.roundsTitle') }} <span class="tag">{{ t('modelsLlm.benchModal.roundsTag') }}</span>
          </div>
          <div class="card tight">
            <table>
              <thead>
                <tr>
                  <th>{{ t('modelsLlm.benchModal.round') }}</th>
                  <th>{{ t('modelsLlm.benchModal.kind') }}</th>
                  <th>{{ t('modelsLlm.benchModal.decodeRate') }}</th>
                  <th>{{ t('modelsLlm.benchModal.prefillRate') }}</th>
                  <th>{{ t('modelsLlm.benchModal.ttftMs') }}</th>
                  <th>{{ t('modelsLlm.benchModal.genTokens') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in bench.job.result.rounds" :key="r.round">
                  <td class="mono">{{ r.round }}</td>
                  <td>
                    <span class="chip" :class="{ s2: r.warmup }">{{
                      r.warmup ? t('modelsLlm.benchModal.warmup') : t('modelsLlm.benchModal.measured')
                    }}</span>
                  </td>
                  <td class="mono">{{ fmtInt(Math.round(r.decode_tok_s)) }}</td>
                  <td class="mono">{{ fmtInt(Math.round(r.prefill_tok_s)) }}</td>
                  <td class="mono">{{ r.ttft_s === null ? '—' : fmtInt(Math.round(r.ttft_s * 1000)) }}</td>
                  <td class="mono">{{ fmtInt(r.gen_tokens) }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="modal-actions">
            <button class="bench-btn wide" @click="rerunBench()">{{ t('modelsLlm.benchModal.again') }}</button>
          </div>
        </template>
      </div>
    </div>
  </div>

  <!-- Hover speed-history popover -->
  <div
    v-if="tip.show"
    class="tip"
    :style="{ left: tip.x + 'px', top: tip.y + 'px' }"
  >
    <div class="tip-head mono">{{ tip.model }} · {{ tip.upstream }}</div>
    <div v-if="tip.loading" class="tip-row tip-mute">{{ t('modelsLlm.benchModal.historyLoading') }}</div>
    <div v-else-if="tip.error" class="tip-row tip-err">{{ tip.error }}</div>
    <div v-else-if="!tip.records.length" class="tip-row tip-mute">{{ t('modelsLlm.benchModal.historyEmpty') }}</div>
    <template v-else>
      <div v-for="rec in tip.records" :key="rec.id" class="tip-rec">
        <div class="tip-row tip-time">{{ fmtClock(rec.created_at) }} · <span class="badge" :class="sourceClass(rec.timing_source)">{{ sourceText(rec.timing_source) }}</span></div>
        <div class="tip-row">
          <span>Decode</span><b>{{ fmtInt(Math.round(rec.decode_tok_s || 0)) }} tok/s</b>
        </div>
        <div class="tip-row">
          <span>Prefill</span><b>{{ fmtInt(Math.round(rec.prefill_tok_s || 0)) }} tok/s</b>
        </div>
        <div class="tip-row" v-if="rec.kind === 'embed' || rec.kind === 'rerank' || rec.kind === 'decision' || rec.is_cloud">
          <span>{{ t('modelsLlm.benchModal.latency') }}</span><b>{{ fmtInt(Math.round(rec.latency_ms || 0)) }} ms</b>
        </div>
        <div class="tip-row" v-else>
          <span>TTFT</span><b>{{ rec.ttft_ms === null ? '—' : fmtInt(Math.round(rec.ttft_ms)) }} ms</b>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.inp {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border-strong);
  border-radius: 7px;
  padding: 6px 9px;
  font-size: 12px;
  font-family: inherit;
  min-width: 240px;
}

.chip.s2 {
  margin-left: 6px;
}

/* Column sizing: the "运行态" badge and the memory figure were fighting over the
   leftover width, which squeezed the state column into two lines. Give every tight
   column an explicit hint and let the model name absorb the remaining space.
   `table-layout: fixed` makes the browser honour those hints — under the default
   auto layout a long "16.1 GiB / 16.1 GiB" simply overflowed its cell and ran under
   the state badge. Cells clip instead, so nothing can overlap. */
.tbl-models {
  table-layout: fixed;
}
.tbl-models .c-upstream {
  width: 96px;
}
.tbl-models .c-type {
  width: 88px;
}
.tbl-models .c-ctx {
  width: 78px;
}
.tbl-models .c-device {
  width: 104px;
}
.tbl-models .c-mem {
  width: 152px;
}
.tbl-models .c-state {
  width: 96px;
}
.tbl-models .c-op {
  width: 124px;
}

.row-actions {
  display: flex;
  gap: 5px;
  align-items: center;
}

.unload-btn {
  background: transparent;
  color: var(--text-dim);
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  padding: 3px 8px;
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  transition: color 0.15s ease, border-color 0.15s ease;
}

.unload-btn:hover:not(:disabled) {
  color: var(--red);
  border-color: var(--red);
}

.unload-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.tbl-models th,
.tbl-models td {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tbl-models td:first-child {
  white-space: normal;
}

.bench-btn {
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  padding: 3px 10px;
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  transition: background 0.15s ease;
}

.bench-btn:hover:not(:disabled) {
  background: var(--accent);
  color: #fff;
}

.bench-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.bench-btn.wide {
  margin-top: 12px;
  padding: 7px 16px;
}

/* ---- modal ---- */
.modal-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.55);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 100;
}

.modal {
  width: min(680px, 92vw);
  max-height: 86vh;
  overflow-y: auto;
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  box-shadow: 0 24px 60px rgba(0, 0, 0, 0.45);
}

.modal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px;
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  background: var(--surface);
  z-index: 1;
}

.modal-title {
  font-size: 15px;
  font-weight: 600;
}

.modal-sub {
  font-size: 12px;
  color: var(--text-dim);
  margin-top: 2px;
}

.modal-body {
  padding: 16px;
}

.bench-progress {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 18px 4px;
}

.bp-line {
  font-size: 14px;
  font-weight: 600;
}

.bp-sub {
  font-size: 12px;
  color: var(--text-dim);
  margin-top: 4px;
}

.bench-error {
  background: rgba(248, 81, 73, 0.12);
  border: 1px solid rgba(248, 81, 73, 0.4);
  color: var(--red);
  border-radius: 8px;
  padding: 10px 12px;
  font-size: 13px;
}

.bench-note {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-left: 3px solid var(--accent);
  border-radius: 6px;
  padding: 8px 12px;
  margin-top: 12px;
  font-size: 12px;
  color: var(--text-dim);
  line-height: 1.6;
}

.stat-grid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 12px;
  margin-top: 12px;
}

.stat-card {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  text-align: center;
}

.stat-label {
  font-size: 12px;
  color: var(--text-dim);
}

.stat-value {
  font-size: 26px;
  font-weight: 700;
  color: var(--text);
  margin-top: 4px;
  font-variant-numeric: tabular-nums;
}

.stat-unit {
  font-size: 11px;
  color: var(--text-mute);
}

.stat-meta {
  font-size: 11px;
  color: var(--text-dim);
  margin-top: 6px;
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
}

/* ---- spinner (reuses the topbar spinner look) ---- */
.spinner {
  width: 18px;
  height: 18px;
  border: 2px solid var(--border-strong);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: bench-spin 0.8s linear infinite;
  display: inline-block;
  flex: none;
}

@keyframes bench-spin {
  to {
    transform: rotate(360deg);
  }
}

/* ---- hover tip ---- */
.tip {
  position: fixed;
  z-index: 120;
  width: 220px;
  background: var(--surface-2);
  border: 1px solid var(--border-strong);
  border-radius: 10px;
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.4);
  padding: 10px;
  pointer-events: none;
}

.tip-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--text);
  margin-bottom: 6px;
}

.tip-rec {
  padding: 6px 0;
  border-top: 1px solid var(--border);
}

.tip-rec:first-of-type {
  border-top: none;
}

.tip-row {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-dim);
  line-height: 1.7;
}

.tip-row b {
  color: var(--text);
  font-variant-numeric: tabular-nums;
}

.tip-time {
  color: var(--text-mute);
  margin-bottom: 2px;
}

.tip-mute {
  color: var(--text-mute);
}

.tip-err {
  color: var(--red);
}

.alias-table {
  table-layout: fixed;
}
.alias-table .c-name,
.alias-table .c-target {
  width: 24%;
}
.alias-table .c-kind {
  width: 120px;
}
.alias-table th:nth-child(2),
.alias-table td:nth-child(2) {
  text-align: center;
}
.alias-table td:nth-child(2) .chip.s2 {
  margin-left: 0;
}
.alias-table .c-upstream {
  width: 14%;
}
.alias-table .c-params {
  width: 26%;
}
.alias-table th,
.alias-table td {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
