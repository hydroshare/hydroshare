<script lang="ts">
import type { Feature as GeoJSONFeature } from 'geojson'
import type { FeatureOption } from './geoconnex'
import L from 'leaflet'
import { Component, Prop, toNative, Vue, Watch } from 'vue-facing-decorator'
import { lookup } from './geoconnex'

@Component({
  name: 'cd-spatial-filter-map',
  emits: ['update:bounds', 'update:viewport', 'toggleFeature'],
})
class CdSpatialFilterMap extends Vue {
  @Prop({ default: null }) bounds!: string | null
  @Prop({ default: () => [] }) features!: FeatureOption[]
  @Prop({ default: () => [] }) selected!: string[]
  protected map?: L.Map
  protected selectionLayer?: L.FeatureGroup
  protected featureLayer?: L.FeatureGroup
  protected featureLayers = new Map<string, L.GeoJSON>()
  protected startPoint?: L.LatLng
  protected previewRectangle?: L.Rectangle
  isDrawing = false
  unavailableFeatures = 0

  get expanded() {
    return lookup.mapExpanded
  }

  mounted() {
    this.$nextTick(() => this.initializeMap())
  }

  updated() {
    this.map?.invalidateSize({ pan: false })
  }

  beforeUnmount() {
    this.map?.remove()
  }

  @Watch('bounds')
  onBoundsChanged() {
    this.drawSelectedBounds()
  }

  @Watch('features')
  onFeaturesChanged() {
    this.drawFeatures()
  }

  @Watch('selected')
  onSelectionChanged() {
    for (const [uri, layer] of this.featureLayers) {
      const selected = this.selected.includes(uri)
      layer.setStyle(this.featureStyle(selected))
      this.setMarkerRadius(layer, selected ? 8 : 6)
    }
  }

  protected initializeMap() {
    const worldBounds = L.latLngBounds([-90, -180], [90, 180])
    const mapContainer = this.$refs.mapContainer
    if (!(mapContainer instanceof HTMLElement))
      throw new Error('Spatial filter map container was not found')

    this.selectionLayer = L.featureGroup()
    this.featureLayer = L.featureGroup()
    this.map = L.map(mapContainer, {
      center: lookup.mapView?.center || [30, 0],
      zoom: lookup.mapView?.zoom ?? 1,
      scrollWheelZoom: true,
      maxBounds: worldBounds,
      maxBoundsViscosity: 1,
    })

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution:
        'Map data &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors',
      maxZoom: 18,
    }).addTo(this.map)

    this.selectionLayer.addTo(this.map)
    this.featureLayer.addTo(this.map)
    this.map.on('mousedown', this.onMapMouseDown, this)
    this.map.on('moveend', this.emitViewport, this)
    this.drawSelectedBounds(!lookup.mapView)
    this.drawFeatures()
    this.emitViewport()
  }

  toggleExpanded() {
    lookup.mapExpanded = !lookup.mapExpanded
    this.$nextTick(() => {
      this.map?.invalidateSize({ pan: false })
      this.emitViewport()
    })
  }

  protected emitViewport() {
    if (!this.map)
      return
    const bounds = this.map.getBounds()
    const west = Math.max(-180, bounds.getWest())
    const south = Math.max(-90, bounds.getSouth())
    const east = Math.min(180, bounds.getEast())
    const north = Math.min(90, bounds.getNorth())
    const center = this.map.getCenter()
    lookup.mapView = { center: [center.lat, center.lng], zoom: this.map.getZoom() }
    if (west < east && south < north)
      this.$emit('update:viewport', `${west},${south},${east},${north}`)
  }

  protected drawFeatures() {
    if (!this.featureLayer)
      return

    this.featureLayer.clearLayers()
    this.featureLayers.clear()
    let unavailable = 0
    for (const feature of this.features) {
      if (!feature.geometry) {
        unavailable++
        continue
      }
      const selected = this.selected.includes(feature.value)
      const style = this.featureStyle(selected)
      try {
        const geoFeature: GeoJSONFeature = {
          type: 'Feature',
          geometry: feature.geometry,
          properties: {},
        }
        const layer = L.geoJSON(geoFeature, {
          style,
          pointToLayer: (_feature, latlng) => L.circleMarker(latlng, { ...style, radius: selected ? 8 : 6 }),
        })
        const tooltip = document.createElement('span')
        tooltip.textContent = feature.title
        layer.bindTooltip(tooltip)
        layer.on('click', () => {
          if (!this.isDrawing)
            this.$emit('toggleFeature', feature.value)
        })
        this.featureLayer.addLayer(layer)
        this.featureLayers.set(feature.value, layer)
      }
      catch (error) {
        console.error('Could not display GeoConnex feature geometry', error)
        unavailable++
      }
    }
    this.unavailableFeatures = unavailable
  }

  protected featureStyle(selected: boolean): L.PathOptions {
    return {
      color: selected ? '#e65100' : '#00897b',
      weight: selected ? 4 : 2,
      fillOpacity: selected ? 0.3 : 0.12,
    }
  }

  protected setMarkerRadius(layer: L.Layer, radius: number) {
    if (layer instanceof L.CircleMarker)
      layer.setRadius(radius)
    else if (layer instanceof L.LayerGroup)
      layer.eachLayer(child => this.setMarkerRadius(child, radius))
  }

  beginDrawing() {
    this.isDrawing = true
    this.map?.dragging.disable()
    this.map?.getContainer().classList.add('drawing-rectangle')
  }

  cancelDrawing() {
    this.map?.off('mousemove', this.onMapMouseMove, this)
    this.map?.off('mouseup', this.onMapMouseUp, this)
    this.isDrawing = false
    this.startPoint = undefined
    this.previewRectangle = undefined
    this.selectionLayer?.clearLayers()
    this.map?.dragging.enable()
    this.map?.getContainer().classList.remove('drawing-rectangle')
    this.drawSelectedBounds()
  }

  clearBounds() {
    this.selectionLayer?.clearLayers()
    this.$emit('update:bounds', null)
  }

  protected onMapMouseDown(event: L.LeafletMouseEvent) {
    if (!this.isDrawing)
      return

    event.originalEvent.preventDefault()
    this.startPoint = event.latlng
    this.map?.dragging.disable()
    this.map?.on('mousemove', this.onMapMouseMove, this)
    this.map?.once('mouseup', this.onMapMouseUp, this)
  }

  protected onMapMouseMove(event: L.LeafletMouseEvent) {
    if (!this.startPoint || !this.selectionLayer)
      return

    const rectangleBounds = L.latLngBounds(this.startPoint, event.latlng)
    if (!this.previewRectangle) {
      this.previewRectangle = L.rectangle(rectangleBounds, {
        color: '#1976d2',
        weight: 2,
        fillOpacity: 0.15,
      })
      this.selectionLayer.addLayer(this.previewRectangle)
    }
    else {
      this.previewRectangle.setBounds(rectangleBounds)
    }
  }

  protected onMapMouseUp(event: L.LeafletMouseEvent) {
    if (!this.startPoint)
      return

    const rectangleBounds = L.latLngBounds(this.startPoint, event.latlng)
    const west = rectangleBounds.getWest()
    const south = rectangleBounds.getSouth()
    const east = rectangleBounds.getEast()
    const north = rectangleBounds.getNorth()

    this.map?.off('mousemove', this.onMapMouseMove, this)
    this.map?.dragging.enable()
    this.isDrawing = false
    this.startPoint = undefined
    this.previewRectangle = undefined
    this.map?.getContainer().classList.remove('drawing-rectangle')

    if (west < east && south < north) {
      this.$emit('update:bounds', `${west},${south},${east},${north}`)
    }
    else {
      this.drawSelectedBounds()
    }
  }

  protected drawSelectedBounds(fit = false) {
    if (!this.map || !this.selectionLayer || this.isDrawing)
      return

    this.selectionLayer.clearLayers()
    if (!this.bounds)
      return

    const values = this.bounds.split(',').map(Number)
    if (values.length !== 4 || values.some(value => !Number.isFinite(value))) {
      return
    }

    const [west, south, east, north] = values
    if (
      west < -180 || east > 180 || west >= east
      || south < -90 || north > 90 || south >= north
    ) {
      return
    }

    this.selectionLayer.addLayer(
      L.rectangle(
        [
          [south, west],
          [north, east],
        ],
        {
          color: '#1976d2',
          weight: 2,
          fillOpacity: 0.15,
        },
      ),
    )
    if (fit)
      this.map.fitBounds(this.selectionLayer.getBounds(), { maxZoom: 8, animate: false })
  }
}

export default toNative(CdSpatialFilterMap)
</script>

<template>
  <div>
    <Teleport to="body" :disabled="!expanded">
      <div class="spatial-map-wrapper" :class="{ 'spatial-map-expanded': expanded }">
        <div ref="mapContainer" class="spatial-filter-map" />
        <div class="d-flex flex-wrap ga-2 mt-2">
          <v-btn
            v-if="!isDrawing"
            size="small"
            color="primary"
            variant="outlined"
            @click="beginDrawing"
          >
            Draw rectangle
          </v-btn>
          <v-btn
            v-if="isDrawing"
            size="small"
            variant="outlined"
            @click="cancelDrawing"
          >
            Cancel
          </v-btn>
          <v-btn
            v-if="bounds && !isDrawing"
            size="small"
            variant="text"
            @click="clearBounds"
          >
            Clear area
          </v-btn>
          <v-btn size="small" variant="outlined" @click="toggleExpanded">
            {{ expanded ? 'Collapse map' : 'Expand map' }}
          </v-btn>
        </div>
        <p
          v-if="expanded || unavailableFeatures"
          role="status"
          class="text-warning text-caption mt-2"
          :class="{ 'feature-warning-hidden': !unavailableFeatures }"
          :aria-hidden="!unavailableFeatures"
        >
          Some features have no displayable geometry; select them from the list instead.
        </p>
        <p class="text-caption mt-2 mb-0">
          Draw a rectangle to find resources whose spatial coverage overlaps it.
        </p>
      </div>
    </Teleport>
  </div>
</template>

<style lang="scss" scoped>
.spatial-map-expanded {
  position: fixed;
  z-index: 2100;
  top: 1rem;
  left: clamp(21rem, 28vw, 27rem);
  width: calc((100% - clamp(21rem, 28vw, 27rem) - 1rem) * 2 / 3);
  height: calc((100% - 2rem) * 2 / 3);
  display: flex;
  flex-direction: column;
  padding: 1rem;
  background: white;
  box-shadow: 0 2px 12px #0005;
}

.spatial-map-expanded .spatial-filter-map {
  flex: 1;
  min-width: 0;
  min-height: 0;
}

.feature-warning-hidden {
  visibility: hidden;
}

@media (max-width: 900px) {
  .spatial-map-expanded {
    left: 1rem;
    width: calc((100% - 2rem) * 2 / 3);
  }
}

.spatial-filter-map {
  height: 15rem;
  min-width: 16rem;
}

.spatial-filter-map.drawing-rectangle {
  cursor: crosshair;
}

.spatial-filter-map.drawing-rectangle :deep(.leaflet-interactive) {
  pointer-events: none;
}
</style>
