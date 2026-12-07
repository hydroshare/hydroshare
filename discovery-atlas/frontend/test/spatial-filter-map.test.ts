import { mount } from '@vue/test-utils'
import L from 'leaflet'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import App from '../src/App.vue'
import SpatialFilterMap from '../src/components/search-results/cd.spatial-filter-map.vue'
import { lookup } from '../src/components/search-results/geoconnex'

vi.mock('@cznethub/cznet-vue-core', () => ({
  CzNotifications: { template: '<div />' },
}))
vi.mock('vuetify/components/VBtn', () => ({
  VBtn: { template: '<button><slot /></button>' },
}))
vi.mock('vuetify/components/VGrid', () => ({
  VContainer: { template: '<div><slot /></div>' },
}))

describe('spatial filter drawing', () => {
  const wrappers: ReturnType<typeof mount>[] = []

  afterEach(() => {
    wrappers.forEach(wrapper => wrapper.unmount())
    wrappers.length = 0
    lookup.mapView = null
    lookup.mapExpanded = false
    vi.restoreAllMocks()
  })

  it('reports the viewport separately from the resource spatial filter', async () => {
    const createMap = vi.spyOn(L, 'map')
    const wrapper = mount(SpatialFilterMap, {
      global: { stubs: { 'v-btn': { template: '<button><slot /></button>' } } },
    })
    wrappers.push(wrapper)
    await wrapper.vm.$nextTick()
    const map = createMap.mock.results[0].value
    vi.spyOn(map, 'getBounds').mockReturnValue(L.latLngBounds([40, -112], [41, -110]))

    map.fire('moveend')

    expect(wrapper.emitted('update:viewport')?.at(-1)).toEqual(['-112,40,-110,41'])
    expect(wrapper.emitted('update:bounds')).toBeUndefined()
  })

  it('applies bounds after completing a rectangle, not while dragging', async () => {
    Object.defineProperty(L.Browser, 'svg', { value: true, configurable: true, writable: true })
    const createMap = vi.spyOn(L, 'map')
    const wrapper = mount(SpatialFilterMap, {
      global: { stubs: { 'v-btn': { template: '<button><slot /></button>' } } },
    })
    wrappers.push(wrapper)
    await wrapper.vm.$nextTick()
    await wrapper.get('button').trigger('click')

    const map = createMap.mock.results[0].value
    map.fire('mousedown', {
      latlng: L.latLng(40, -112),
      originalEvent: new MouseEvent('mousedown'),
    })
    map.fire('mousemove', { latlng: L.latLng(41, -110) })
    expect(wrapper.emitted('update:bounds')).toBeUndefined()
    map.fire('mouseup', { latlng: L.latLng(41, -110) })

    expect(wrapper.emitted('update:bounds')).toEqual([['-112,40,-110,41']])
  })

  it('cancels a partial rectangle and permits drawing a replacement', async () => {
    Object.defineProperty(L.Browser, 'svg', { value: true, configurable: true, writable: true })
    const createMap = vi.spyOn(L, 'map')
    const wrapper = mount(SpatialFilterMap, {
      global: { stubs: { 'v-btn': { template: '<button><slot /></button>' } } },
    })
    wrappers.push(wrapper)
    await wrapper.vm.$nextTick()
    await wrapper.get('button').trigger('click')

    const map = createMap.mock.results[0].value
    map.fire('mousedown', {
      latlng: L.latLng(40, -112),
      originalEvent: new MouseEvent('mousedown'),
    })
    map.fire('mousemove', { latlng: L.latLng(41, -110) })
    await wrapper.vm.$nextTick()
    await wrapper.get('button').trigger('click')
    map.fire('mouseup', { latlng: L.latLng(41, -110) })
    expect(wrapper.emitted('update:bounds')).toBeUndefined()
    expect(map.dragging.enabled()).toBe(true)

    await wrapper.get('button').trigger('click')
    map.fire('mousedown', {
      latlng: L.latLng(42, -113),
      originalEvent: new MouseEvent('mousedown'),
    })
    map.fire('mousemove', { latlng: L.latLng(43, -111) })
    map.fire('mouseup', { latlng: L.latLng(43, -111) })

    expect(wrapper.emitted('update:bounds')).toEqual([['-113,42,-111,43']])
  })

  it('shows and selects feature geometry without changing the rectangle', async () => {
    Object.defineProperty(L.Browser, 'svg', { value: true, configurable: true, writable: true })
    const createGeoJson = vi.spyOn(L, 'geoJSON')
    const wrapper = mount(SpatialFilterMap, {
      props: {
        features: [{
          value: 'urn:example:feature',
          title: 'Example',
          geometry: { type: 'Point', coordinates: [-111, 40] },
        }],
        selected: [],
      },
    })
    wrappers.push(wrapper)
    await wrapper.vm.$nextTick()

    expect(createGeoJson).toHaveBeenCalledOnce()
    createGeoJson.mock.results[0].value.fire('click')
    expect(wrapper.emitted('toggleFeature')).toEqual([['urn:example:feature']])
    expect(wrapper.emitted('update:bounds')).toBeUndefined()
    const marker = createGeoJson.mock.results[0].value.getLayers()[0] as L.CircleMarker
    await wrapper.setProps({ selected: ['urn:example:feature'] })
    expect(createGeoJson).toHaveBeenCalledOnce()
    expect(marker.options.color).toBe('#e65100')
  })

  it('reserves the expanded-map warning space when feature geometry changes', async () => {
    lookup.mapExpanded = true
    const wrapper = mount(SpatialFilterMap, { props: { features: [] } })
    wrappers.push(wrapper)
    await wrapper.vm.$nextTick()

    const warning = document.querySelector('.spatial-map-expanded [role="status"]')
    expect(warning?.getAttribute('aria-hidden')).toBe('true')

    await wrapper.setProps({
      features: [{ value: 'urn:example:missing', title: 'Missing', geometry: null }],
    })
    expect(document.querySelector('.spatial-map-expanded [role="status"]')).toBe(warning)
    expect(warning?.getAttribute('aria-hidden')).toBe('false')
  })

  describe('feature selection navigation', () => {
    it('keeps the search component mounted when only selected features change', async () => {
      const onMount = vi.fn()
      const SearchPage = defineComponent({
        mounted: onMount,
        template: '<div class="search-page" />',
      })
      const router = createRouter({
        history: createMemoryHistory(),
        routes: [{
          path: '/discover',
          name: 'search',
          components: { content: SearchPage },
        }],
      })
      await router.push('/discover?a=Published')
      await router.isReady()
      const wrapper = mount(App, {
        global: { plugins: [router], stubs: { 'v-container': { template: '<div><slot /></div>' }, 'cz-notifications': true } },
      })

      await router.push({ path: '/discover', query: { a: ['Published'], sortBy: 'relevance', order: 'asc', gr: 'urn:example:feature' } })
      await wrapper.vm.$nextTick()
      expect(onMount).toHaveBeenCalledOnce()
      await router.push('/discover?a=Published&sortBy=relevance&order=asc&gr=urn%3Aexample%3Afeature&sj=water')
      await wrapper.vm.$nextTick()
      expect(onMount).toHaveBeenCalledTimes(2)
      wrapper.unmount()
    })
  })

  it('retains the viewport across remounts and expands the same map', async () => {
    const createMap = vi.spyOn(L, 'map')
    const first = mount(SpatialFilterMap)
    await first.vm.$nextTick()
    createMap.mock.results[0].value.setView([40, -111], 7, { animate: false })
    await first.findAll('button').find(button => button.text() === 'Expand map')!.trigger('click')
    expect(document.querySelector('.spatial-map-expanded .spatial-filter-map')).not.toBeNull()
    first.unmount()

    const second = mount(SpatialFilterMap)
    wrappers.push(second)
    await second.vm.$nextTick()
    const map = createMap.mock.results[1].value
    expect(map.getCenter().lat).toBeCloseTo(40, 1)
    expect(map.getCenter().lng).toBeCloseTo(-111, 1)
    expect(map.getZoom()).toBe(7)
    expect(document.querySelector('.spatial-map-expanded .spatial-filter-map')).not.toBeNull()
  })
})
