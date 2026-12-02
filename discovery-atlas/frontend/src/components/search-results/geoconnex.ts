import { reactive } from 'vue'

const baseUrl = 'https://reference.geoconnex.us/collections'
const limit = 1000
const absoluteUri = /^[A-Z][A-Z0-9+.-]*:(?:[\w\-.~:/?#[\]@!$&'()*+,;=]|%[0-9A-F]{2})*$/i
const httpScheme = /^https?:/i
const httpAuthority = /^https?:\/\/[^/?#]+/i
const nameField = /name/i
const geoconnexUri = /^https:\/\/geoconnex\.us\/ref\/([^/?#]+)\/([^/?#]+)$/

interface Collection {
  id: string
  title?: string
}

interface Feature {
  id: string | number
  properties: Record<string, unknown>
}

interface FeatureOption {
  value: string
  title: string
}

export const lookup = reactive({
  collections: [] as Collection[],
  collection: null as string | null,
  features: [] as FeatureOption[],
  useMapBounds: false,
  loadingCollections: false,
  loadingFeatures: false,
  collectionsError: '',
  featuresError: '',
  truncated: false,
})

const labels = reactive(new Map<string, string>())
let featureRequest = 0

export function isAbsoluteUri(value: string): boolean {
  return absoluteUri.exec(value)?.[0] === value
    && (!httpScheme.test(value) || httpAuthority.test(value))
    && URL.canParse(value)
}

export function featureLabel(uri: string): string {
  return labels.get(uri) || uri
}

function optionForFeature(feature: Feature, collection: string): FeatureOption | null {
  const uri = feature.properties?.uri
  if (typeof uri !== 'string' || !isAbsoluteUri(uri))
    return null
  const name = Object.entries(feature.properties).find(
    ([key, value]) => nameField.test(key) && typeof value === 'string' && value,
  )?.[1]
  const title = name ? `${name} [${collection}/${feature.id}]` : uri
  labels.set(uri, title)
  return { value: uri, title }
}

async function fetchJson(url: string) {
  const response = await fetch(url)
  if (!response.ok)
    throw new Error(`GeoConnex request failed (${response.status})`)
  return response.json()
}

export async function loadCollections() {
  lookup.loadingCollections = true
  lookup.collectionsError = ''
  try {
    const data = await fetchJson(`${baseUrl}?f=json&skipGeometry=true`)
    if (!Array.isArray(data.collections))
      throw new Error('GeoConnex returned an invalid collection list')
    lookup.collections = data.collections
  }
  catch (error) {
    console.error('Could not load GeoConnex collections', error)
    lookup.collectionsError = 'Could not load GeoConnex collections. Enter a URI or retry.'
  }
  finally {
    lookup.loadingCollections = false
  }
}

export async function loadFeatures(bounds: string | null) {
  const request = ++featureRequest
  const collection = lookup.collection
  lookup.features = []
  lookup.featuresError = ''
  lookup.truncated = false
  if (!collection) {
    lookup.loadingFeatures = false
    return
  }
  if (lookup.useMapBounds && !bounds) {
    lookup.loadingFeatures = false
    lookup.featuresError = 'Open the spatial coverage map to use its current bounds.'
    return
  }
  lookup.loadingFeatures = true
  try {
    const params = new URLSearchParams({ f: 'json', limit: String(limit), skipGeometry: 'true' })
    if (lookup.useMapBounds && bounds)
      params.set('bbox', bounds)
    const data = await fetchJson(`${baseUrl}/${encodeURIComponent(collection)}/items?${params}`)
    if (!Array.isArray(data.features))
      throw new Error('GeoConnex returned an invalid feature list')
    if (request !== featureRequest)
      return
    lookup.features = data.features
      .map((feature: Feature) => optionForFeature(feature, collection))
      .filter((feature: FeatureOption | null): feature is FeatureOption => feature !== null)
    lookup.truncated = typeof data.numberMatched === 'number'
      ? data.numberMatched > data.features.length
      : data.features.length >= limit
  }
  catch (error) {
    if (request !== featureRequest)
      return
    console.error('Could not load GeoConnex features', error)
    lookup.featuresError = 'Could not load GeoConnex features. Enter a URI or retry.'
  }
  finally {
    if (request === featureRequest)
      lookup.loadingFeatures = false
  }
}

export function resolveFeatureLabels(uris: string[]) {
  for (const uri of uris) {
    const match = geoconnexUri.exec(uri)
    if (!match || labels.has(uri))
      continue
    const [, collection, id] = match
    fetchJson(`${baseUrl}/${encodeURIComponent(collection)}/items/${encodeURIComponent(id)}?f=json&skipGeometry=true`)
      .then((feature: Feature) => {
        if (feature.properties?.uri === uri)
          optionForFeature(feature, collection)
      })
      .catch(error => console.warn('Could not resolve GeoConnex feature label', error))
  }
}
