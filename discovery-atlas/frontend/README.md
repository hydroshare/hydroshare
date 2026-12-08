# cznet-discovery

## Project setup
```
npm install
```

### Compiles and hot-reloads for development
```
npm run serve
```

### Compiles and minifies for production
```
npm run build
```

### Lints and fixes files
```
npm run lint
```

### Customize configuration
See [Configuration Reference](https://cli.vuejs.org/config/).

### GeoConnex feature filtering

Discover can filter by exact geospatial relation URIs or by resource spatial coverage
intersecting a selected GeoConnex feature. Spatial matching is the default in Discover;
if a feature's geometry is unavailable, Discover warns and matches its explicit
association instead. The
`GET /hsapi/discovery-atlas/search` endpoint accepts repeated URL-encoded
`geospatialRelation` parameters and defaults to exact URI matching; pass
`geospatialMatch=spatial` for spatial matching. Invalid
absolute URIs return HTTP 400. The combined spatial panel shows GeoConnex features
in the current map area, refreshing after the map moves. Previous features remain
visible while the updated area loads. Select features on the map or from the list,
and expand the map over the results for more room. Lookup is
limited to the first 1,000 features; zoom in to narrow truncated results. A drawn
rectangle remains an independent resource filter and combines with features using AND.

When sorting by Relevance, spatial overlap quality and the fraction of distinct
selected areas matched boost the existing text relevance score. Overlap uses
intersection-over-union, so very broad coverage does not automatically rank first.
Points and lines receive intersection credit without an area-based bonus. Explicit
date, name, and other sort orders are unchanged.

Deploy the updated `hs_discover/search_indexes/fuzzy_search.json` Atlas Search
index definition before enabling the filter. Relations enter the discovery index
when resource metadata is regenerated and indexed; existing records are not
backfilled by this change.
