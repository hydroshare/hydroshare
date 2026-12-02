import { Notifications } from '@cznethub/cznet-vue-core'
import { afterEach, describe, expect, it, vi } from 'vitest'
import Search from '../src/models/search.model'

vi.mock('@cznethub/cznet-vue-core', () => ({
  Notifications: { toast: vi.fn() },
}))

describe('search errors', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('clears stale results and reports a failed filter request', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }))
    const clearResults = vi.spyOn(Search, 'clearResults').mockImplementation(() => {})
    vi.spyOn(console, 'error').mockImplementation(() => {})

    const result = await Search.search({
      term: '',
      pageSize: 20,
      pageNumber: 1,
      geospatialRelation: ['urn:example:feature'],
    })

    expect(result).toBe(false)
    expect(clearResults).toHaveBeenCalledOnce()
    expect(Notifications.toast).toHaveBeenCalledOnce()
  })

  it('does not report an aborted search as an error', async () => {
    vi.mocked(Notifications.toast).mockClear()
    vi.stubGlobal('fetch', vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(options.signal?.reason))
    })))
    const clearResults = vi.spyOn(Search, 'clearResults').mockImplementation(() => {})
    const search = Search.search({ term: '', pageSize: 20, pageNumber: 1 })

    Search.abortController.abort('replaced')

    expect(await search).toBe(false)
    expect(clearResults).not.toHaveBeenCalled()
    expect(Notifications.toast).not.toHaveBeenCalled()
  })
})
