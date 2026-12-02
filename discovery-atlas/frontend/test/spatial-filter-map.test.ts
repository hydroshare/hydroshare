import { mount } from '@vue/test-utils'
import L from 'leaflet'
import { afterEach, describe, expect, it, vi } from 'vitest'
import SpatialFilterMap from '../src/components/search-results/cd.spatial-filter-map.vue'

vi.mock('vuetify/components/VBtn', () => ({
  VBtn: { template: '<button><slot /></button>' },
}))

describe('spatial filter drawing', () => {
  const wrappers: ReturnType<typeof mount>[] = []

  afterEach(() => {
    wrappers.forEach(wrapper => wrapper.unmount())
    wrappers.length = 0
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
    L.Browser.svg = true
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
    L.Browser.svg = true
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
})
