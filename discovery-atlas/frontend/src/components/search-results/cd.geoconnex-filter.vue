<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  featureLabel,
  isAbsoluteUri,
  loadCollections,
  loadFeatures,
  lookup,
} from './geoconnex'

const props = defineProps<{ selected: string[], viewportBounds: string | null }>()
const emit = defineEmits<{ 'update:selected': [uris: string[]] }>()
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

watch(() => props.viewportBounds, (bounds) => {
  if (lookup.useMapBounds && bounds && lookup.collection)
    loadFeatures(bounds)
})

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
      Find resources associated with any selected feature.
    </p>
    <v-autocomplete
      v-model="lookup.collection"
      :items="collections"
      :loading="lookup.loadingCollections"
      label="GeoConnex collection"
      variant="outlined"
      density="compact"
      clearable
      @update:model-value="loadFeatures(viewportBounds)"
    />
    <p v-if="lookup.collectionsError" role="alert" class="text-error text-caption">
      {{ lookup.collectionsError }}
      <button type="button" class="text-primary" @click="loadCollections">
        Retry
      </button>
    </p>
    <v-checkbox
      v-model="lookup.useMapBounds"
      label="Limit lookup to current map bounds"
      density="compact"
      hide-details
      @update:model-value="loadFeatures(viewportBounds)"
    />
    <p v-if="lookup.useMapBounds && !viewportBounds" class="text-caption">
      Open the spatial coverage map to use its current bounds.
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
