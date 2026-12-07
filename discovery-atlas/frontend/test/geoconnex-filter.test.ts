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
vi.mock('vuetify/components/VSelect', () => ({
  VSelect: {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option value="spatial">Spatial</option><option value="exact">Exact</option></select>',
  },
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
    lookup.collectionsError = ''
    lookup.featuresError = ''
    lookup.truncated = false
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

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
        features: [{
          id: '01',
          properties: { uri: 'https://geoconnex.us/ref/hu02/01', name: 'New England' },
          geometry: { type: 'Point', coordinates: [-111, 40] },
        }],
        numberMatched: 1001,
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    await loadFeatures('-112,40,-110,41')

    expect(fetchMock.mock.calls[0][0]).toContain('bbox=-112%2C40%2C-110%2C41')
    expect(fetchMock.mock.calls[0][0]).not.toContain('skipGeometry')
    expect(lookup.truncated).toBe(true)
    expect(lookup.features[0].value).toBe('https://geoconnex.us/ref/hu02/01')
    expect(lookup.features[0].geometry).toEqual({ type: 'Point', coordinates: [-111, 40] })
    expect(featureLabel('https://geoconnex.us/ref/hu02/01')).toBe('New England [hu02/01]')
  })

  it('cancels stale map lookups and never searches without bounds', async () => {
    const fetchMock = vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(new Error('aborted')))
    }))
    vi.stubGlobal('fetch', fetchMock)
    const first = loadFeatures('-112,40,-110,41')
    await loadFeatures(null)
    await first
    expect(fetchMock).toHaveBeenCalledOnce()
    expect(fetchMock.mock.calls[0][1].signal?.aborted).toBe(true)
    expect(lookup.featuresError).toContain('Map bounds')
    expect(lookup.features).toEqual([])
  })

  it('keeps current features and the truncation warning while a new viewport loads', async () => {
    vi.useFakeTimers()
    let finishRefresh!: (data: { features: [], numberMatched: number }) => void
    const refresh = new Promise<{ features: [], numberMatched: number }>((resolve) => {
      finishRefresh = resolve
    })
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          features: [
            { id: '1', properties: { uri: 'urn:example:visible' }, geometry: { type: 'Point', coordinates: [0, 0] } },
            { id: '2', properties: { uri: 'urn:example:no-geometry' }, geometry: null },
          ],
          numberMatched: 1001,
        }),
      })
      .mockResolvedValueOnce({ ok: true, json: () => refresh }))
    const wrapper = mount(GeoconnexFilter, {
      props: { selected: [], viewportBounds: '-112,40,-110,41', matchMode: 'spatial' },
    })
    await vi.advanceTimersByTimeAsync(300)
    expect(lookup.features).toHaveLength(2)
    expect(lookup.truncated).toBe(true)

    await wrapper.setProps({ viewportBounds: '-111,40,-109,41' })
    await vi.advanceTimersByTimeAsync(300)
    expect(lookup.features).toHaveLength(2)
    expect(lookup.truncated).toBe(true)
    expect(wrapper.text()).toContain('Only the first 1,000 features')

    finishRefresh({ features: [], numberMatched: 0 })
    await vi.advanceTimersByTimeAsync(0)
    expect(lookup.features).toEqual([])
    expect(lookup.truncated).toBe(false)

    wrapper.unmount()
  })

  it('clears previous collection features when changing collections', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        features: [{ id: '1', properties: { uri: 'urn:example:feature' } }],
        numberMatched: 1001,
      }),
    }))
    const wrapper = mount(GeoconnexFilter, {
      props: { selected: [], viewportBounds: '-112,40,-110,41', matchMode: 'spatial' },
    })
    await vi.advanceTimersByTimeAsync(300)
    expect(lookup.features).toHaveLength(1)

    lookup.collection = 'gages'
    await wrapper.vm.$nextTick()
    expect(lookup.features).toEqual([])
    expect(lookup.truncated).toBe(false)
    wrapper.unmount()
  })

  it('reports lookup failures and retains manual URI selection', async () => {
    lookup.features = [{ value: 'urn:example:old', title: 'Old', geometry: null }]
    lookup.truncated = true
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')))
    vi.spyOn(console, 'error').mockImplementation(() => {})
    await loadFeatures('-112,40,-110,41')
    expect(lookup.featuresError).toContain('Could not load')
    expect(lookup.features).toEqual([])
    expect(lookup.truncated).toBe(false)

    const wrapper = mount(GeoconnexFilter, {
      props: { selected: ['urn:example:existing'], viewportBounds: null, matchMode: 'spatial' },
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
      props: { selected: [longUri, 'urn:example:other'], viewportBounds: null, matchMode: 'spatial' },
    })

    await wrapper.findAll('.feature-filter-chip .v-chip__close')[0].trigger('click')

    expect(wrapper.emitted('update:selected')).toEqual([[['urn:example:other']]])
    wrapper.unmount()
  })

  it('allows selecting exact association matching', async () => {
    const wrapper = mount(GeoconnexFilter, {
      props: { selected: [], viewportBounds: null, matchMode: 'spatial' },
    })
    await wrapper.get('select').setValue('exact')
    expect(wrapper.emitted('update:matchMode')).toEqual([['exact']])
    wrapper.unmount()
  })
})
