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

  it('does not append a previous page after a new search starts', async () => {
    let resolvePage!: (results: unknown[]) => void
    const page = new Promise<unknown[]>((resolve) => {
      resolvePage = resolve
    })
    vi.spyOn(Search, '$state', 'get').mockReturnValue({ results: [{ _paginationToken: 'next' }] })
    const commit = vi.spyOn(Search, 'commit').mockImplementation(() => {})
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, headers: new Headers(), json: () => page })
      .mockResolvedValueOnce({ ok: true, headers: new Headers(), json: async () => [] }))
    const params = { term: '', pageSize: 20, pageNumber: 1 }

    const more = Search.fetchMore({ ...params })
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce())
    await Search.search(params)
    resolvePage([])
    await more

    expect(commit).toHaveBeenCalledOnce()
  })

  it('warns when feature geometry is unavailable while keeping association results', async () => {
    vi.mocked(Notifications.toast).mockClear()
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      headers: new Headers({ 'X-GeoConnex-Geometry-Unavailable': '1' }),
      json: async () => [],
    })
    vi.stubGlobal('fetch', fetchMock)
    vi.spyOn(Search, 'commit').mockImplementation(() => {})

    await Search.search({
      term: '',
      pageSize: 20,
      pageNumber: 1,
      geospatialRelation: ['urn:example:feature'],
      geospatialMatch: 'spatial',
    })

    expect(fetchMock.mock.calls[0][0]).toContain('geospatialMatch=spatial')
    expect(Notifications.toast).toHaveBeenCalledWith(expect.objectContaining({
      type: 'warning',
      message: expect.stringContaining('explicit associations only'),
    }))
  })
})
