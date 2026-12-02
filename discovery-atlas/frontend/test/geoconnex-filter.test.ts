import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import GeoconnexFilter from '../src/components/search-results/cd.geoconnex-filter.vue'
import {
  featureLabel,
  isAbsoluteUri,
  loadFeatures,
  lookup,
} from '../src/components/search-results/geoconnex'

vi.mock('vuetify/components/VAutocomplete', () => ({
  VAutocomplete: { template: '<div />' },
}))
vi.mock('vuetify/components/VCheckbox', () => ({
  VCheckbox: { template: '<div />' },
}))
vi.mock('vuetify/components/VTextField', () => ({
  VTextField: {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
}))
vi.mock('vuetify/components/VBtn', () => ({
  VBtn: { template: '<button><slot /></button>' },
}))
vi.mock('vuetify/components/VChip', () => ({
  VChip: {
    emits: ['click:close'],
    template: '<span class="v-chip"><slot /><button class="v-chip__close" @click="$emit(\'click:close\')">Close</button></span>',
  },
}))

describe('geoConnex filter', () => {
  beforeEach(() => {
    lookup.collection = 'hu02'
    lookup.collections = [{ id: 'hu02', title: 'HU02' }]
    lookup.features = []
    lookup.useMapBounds = false
    lookup.collectionsError = ''
    lookup.featuresError = ''
    lookup.truncated = false
  })

  afterEach(() => vi.unstubAllGlobals())

  it('validates absolute URIs without normalizing their identity', () => {
    expect(isAbsoluteUri('urn:example:feature')).toBe(true)
    expect(isAbsoluteUri('https://geoconnex.us/ref/gages/123')).toBe(true)
    expect(isAbsoluteUri('not a uri')).toBe(false)
    expect(isAbsoluteUri('https://example.com/bad%zz')).toBe(false)
    expect(isAbsoluteUri('https://')).toBe(false)
    expect(isAbsoluteUri('https:example.com')).toBe(false)
    expect(isAbsoluteUri('https:///example.com')).toBe(false)
    expect(isAbsoluteUri('urn:example:feature\n')).toBe(false)
  })

  it('uses map bounds for feature lookup and signals truncated results', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        features: [{ id: '01', properties: { uri: 'https://geoconnex.us/ref/hu02/01', name: 'New England' } }],
        numberMatched: 1001,
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    lookup.useMapBounds = true

    await loadFeatures('-112,40,-110,41')

    expect(fetchMock.mock.calls[0][0]).toContain('bbox=-112%2C40%2C-110%2C41')
    expect(lookup.truncated).toBe(true)
    expect(lookup.features[0].value).toBe('https://geoconnex.us/ref/hu02/01')
    expect(featureLabel('https://geoconnex.us/ref/hu02/01')).toBe('New England [hu02/01]')
  })

  it('reports lookup failures and retains manual URI selection', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')))
    vi.spyOn(console, 'error').mockImplementation(() => {})
    await loadFeatures(null)
    expect(lookup.featuresError).toContain('Could not load')

    const wrapper = mount(GeoconnexFilter, {
      props: { selected: ['urn:example:existing'], viewportBounds: null },
    })
    await wrapper.get('input').setValue('urn:example:new')
    const addButton = wrapper.findAll('button').find(button => button.text() === 'Add URI')
    expect(addButton).toBeDefined()
    await addButton!.trigger('click')
    expect(wrapper.emitted('update:selected')).toEqual([[['urn:example:existing', 'urn:example:new']]])
    wrapper.unmount()
    vi.restoreAllMocks()
  })

  it('removes a long selected feature without removing other selections', async () => {
    const longUri = `urn:example:${'long-feature-name-'.repeat(20)}`
    const wrapper = mount(GeoconnexFilter, {
      props: { selected: [longUri, 'urn:example:other'], viewportBounds: null },
    })

    await wrapper.findAll('.feature-filter-chip .v-chip__close')[0].trigger('click')

    expect(wrapper.emitted('update:selected')).toEqual([[['urn:example:other']]])
    wrapper.unmount()
  })
})
