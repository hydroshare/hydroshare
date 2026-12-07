<script setup lang="ts">
import type { GeoConnexMatchMode } from '@/types'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  cancelFeatureLookup,
  featureLabel,
  isAbsoluteUri,
  loadCollections,
  loadFeatures,
  lookup,
} from './geoconnex'

const props = defineProps<{ selected: string[], viewportBounds: string | null, matchMode: GeoConnexMatchMode }>()
const emit = defineEmits<{
  'update:selected': [uris: string[]]
  'update:matchMode': [mode: GeoConnexMatchMode]
}>()
const manualUri = ref('')
const manualError = ref('')
const collections = computed(() => lookup.collections.map(collection => ({
  value: collection.id,
  title: collection.title || collection.id,
})))

onMounted(() => {
  if (!lookup.collections.length && !lookup.loadingCollections)
    loadCollections()
})

onBeforeUnmount(() => cancelFeatureLookup())

watch(
  () => [props.viewportBounds, lookup.collection] as const,
  ([bounds, collection], previous, onCleanup) => {
    cancelFeatureLookup(!bounds || !collection || previous?.[1] !== collection)
    const timer = setTimeout(loadFeatures, 300, bounds)
    onCleanup(() => {
      clearTimeout(timer)
      cancelFeatureLookup(false)
    })
  },
  { immediate: true },
)

function addUri(uri: string | null) {
  if (uri === null)
    return
  if (!isAbsoluteUri(uri)) {
    manualError.value = 'Enter a valid absolute URI.'
    return
  }
  manualError.value = ''
  manualUri.value = ''
  if (!props.selected.includes(uri))
    emit('update:selected', [...props.selected, uri])
}

function removeUri(uri: string) {
  emit('update:selected', props.selected.filter(selected => selected !== uri))
}
</script>

<template>
  <div>
    <p class="text-caption mb-3">
      Find resources by their relationship to any selected feature.
    </p>
    <v-select
      :model-value="matchMode"
      :items="[
        { title: 'Spatial coverage intersects feature', value: 'spatial' },
        { title: 'Exact feature association', value: 'exact' },
      ]"
      label="Feature match"
      variant="outlined"
      density="compact"
      @update:model-value="emit('update:matchMode', $event)"
    />
    <v-autocomplete
      v-model="lookup.collection"
      :items="collections"
      :loading="lookup.loadingCollections"
      label="GeoConnex collection"
      variant="outlined"
      density="compact"
      clearable
    />
    <p v-if="lookup.collectionsError" role="alert" class="text-error text-caption">
      {{ lookup.collectionsError }}
      <button type="button" class="text-primary" @click="loadCollections">
        Retry
      </button>
    </p>
    <p class="text-caption">
      Features shown are limited to the current map area. Click a feature on the map or select it below.
    </p>
    <v-autocomplete
      :model-value="null"
      :items="lookup.features"
      :loading="lookup.loadingFeatures"
      :disabled="!lookup.collection || lookup.loadingFeatures"
      label="Select a feature"
      variant="outlined"
      density="compact"
      class="mt-3"
      @update:model-value="addUri"
    />
    <p v-if="lookup.truncated" role="status" class="text-warning text-caption mb-2">
      Only the first 1,000 features are shown. Narrow the map bounds or enter a URI.
    </p>
    <p v-if="lookup.featuresError" role="alert" class="text-error text-caption mb-2">
      {{ lookup.featuresError }}
      <button type="button" class="text-primary" @click="loadFeatures(viewportBounds)">
        Retry
      </button>
    </p>
    <v-text-field
      v-model="manualUri"
      :error-messages="manualError"
      label="Feature URI"
      variant="outlined"
      density="compact"
      @keyup.enter="addUri(manualUri)"
    />
    <v-btn size="small" variant="outlined" @click="addUri(manualUri)">
      Add URI
    </v-btn>
    <div v-if="selected.length" class="d-flex flex-column ga-1 mt-3">
      <v-chip
        v-for="uri in selected"
        :key="uri"
        class="feature-filter-chip"
        closable
        :title="uri"
        @click:close="removeUri(uri)"
      >
        {{ featureLabel(uri) }}
      </v-chip>
    </div>
  </div>
</template>
