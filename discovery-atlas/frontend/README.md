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

Discover filters resources by their explicitly stored geospatial relation URIs. The
`GET /hsapi/discovery-atlas/search` endpoint accepts repeated URL-encoded
`geospatialRelation` parameters and matches any supplied URI exactly. Invalid
absolute URIs return HTTP 400. GeoConnex lookup is limited to the first 1,000
features in a collection; map bounds can narrow the lookup without changing the
resource spatial filter.

Deploy the updated `hs_discover/search_indexes/fuzzy_search.json` Atlas Search
index definition before enabling the filter. Relations enter the discovery index
when resource metadata is regenerated and indexed; existing records are not
backfilled by this change.
