<script lang="ts">
import L from 'leaflet'
import { Component, Prop, toNative, Vue, Watch } from 'vue-facing-decorator'

@Component({
  name: 'cd-spatial-filter-map',
  emits: ['update:bounds', 'update:viewport'],
})
class CdSpatialFilterMap extends Vue {
  @Prop({ default: null }) bounds!: string | null
  protected map?: L.Map
  protected selectionLayer?: L.FeatureGroup
  protected startPoint?: L.LatLng
  protected previewRectangle?: L.Rectangle
  isDrawing = false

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

  protected initializeMap() {
    const worldBounds = L.latLngBounds([-90, -180], [90, 180])
    const mapContainer = this.$el.querySelector('.spatial-filter-map')
    if (!(mapContainer instanceof HTMLElement))
      throw new Error('Spatial filter map container was not found')

    this.selectionLayer = L.featureGroup()
    this.map = L.map(mapContainer, {
      center: [30, 0],
      zoom: 1,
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
    this.map.on('mousedown', this.onMapMouseDown, this)
    this.map.on('moveend', this.emitViewport, this)
    this.drawSelectedBounds()
    this.emitViewport()
  }

  protected emitViewport() {
    if (!this.map)
      return
    const bounds = this.map.getBounds()
    const west = Math.max(-180, bounds.getWest())
    const south = Math.max(-90, bounds.getSouth())
    const east = Math.min(180, bounds.getEast())
    const north = Math.min(90, bounds.getNorth())
    if (west < east && south < north)
      this.$emit('update:viewport', `${west},${south},${east},${north}`)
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

  protected drawSelectedBounds() {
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
    this.map.fitBounds(this.selectionLayer.getBounds(), { maxZoom: 8, animate: false })
  }
}

export default toNative(CdSpatialFilterMap)
</script>

<template>
  <div>
    <div class="spatial-filter-map" />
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
    </div>
    <p class="text-caption mt-2 mb-0">
      Draw a rectangle to find resources whose spatial coverage overlaps it.
    </p>
  </div>
</template>

<style lang="scss" scoped>
.spatial-filter-map {
  height: 15rem;
  min-width: 16rem;
}

.spatial-filter-map.drawing-rectangle {
  cursor: crosshair;
}
</style>
