<template>
  <div
    class="cd-search-results text-body-1"
    :class="{ 'is-small': $vuetify.display.mdAndDown }"
  >
    <div class="d-flex align-baseline flex-wrap">
      <div class="text-h5 font-weight-bold mr-2">Discover</div>
      <div class="text-medium-emphasis text-body-1 font-italic mr-auto">
        Public resources shared with the community
      </div>
      <a
        href="https://help.hydroshare.org/discovering-resources/discovering-data-and-models-from-hydroshare-users/"
        target="_blank"
        rel="noopener noreferrer"
        class="text-body-2 w-100 w-sm-auto mt-1 mt-sm-0"
      >Learn more about discovering data</a>
    </div>
    <v-divider class="mt-2 mb-6"></v-divider>
    <div class="d-md-block d-lg-flex">
      <cd-search-sidebar
        @update:model-value="pushSearchRoute"
        v-model="filter"
        :geoconnex-match="geoconnexMatch"
        @update:geoconnex-match="onGeoConnexMatchChange"
        class="mr-0 mr-md-8"
      />

      <v-divider v-if="$vuetify.display.mdAndDown" class="my-8"></v-divider>

      <div class="results-content-wrapper">
        <div class="results-content">
          <div class="d-flex flex-lg-row flex-column align-center gap-1 mb-6">
            <cd-search
              v-model="searchQuery"
              :target-field="EnumHistoryTypes.TERM"
              :auto-focus="true"
              class="w-100 w-lg-auto"
              @update:model-value="pushSearchRoute"
              @clear="
                searchQuery = '';
                pushSearchRoute();
              "
              :inputAttrs="{
                variant: 'outlined',
                prependInnerIcon: 'mdi-magnify',
                placeholder: $t(`home.search.inputPlaceholder`),
              }"
            />

            <v-select
              @update:model-value="
                sortTableBy[0] = $event;
                $nextTick(pushSearchRoute);
              "
              class="flex-grow-0 w-100 w-lg-auto"
              width="12rem"
              label="Sort results by"
              v-model="sortDropdownBy"
              :items="sortOptions"
              item-title="title"
              return-object
              variant="outlined"
              density="compact"
              hide-details
            ></v-select>
          </div>

          <div v-if="isSomeFilterActive" class="d-flex gap-1 mb-4 flex-wrap">
            <v-chip
              v-for="f of activeFilters"
              :class="{ 'feature-filter-chip': f.name === 'geospatialRelation' }"
              color="primary"
              closable
              label
              @click:close="
                f.clear();
                pushSearchRoute();
              "
            >
              <v-icon v-if="f.icon" class="mr-2" :icon="f.icon"></v-icon>
              <p>
                <span>{{ f.title }}: </span>
                <b v-if="f.type === enumFilterTypes.RANGE">{{
                  `${f.value[0]} to ${f.value[1]}`
                }}</b>
                <b
                  v-else-if="
                    f.type === enumFilterTypes.SELECT_MULTIPLE &&
                    Array.isArray(f.value)
                  "
                  >{{
                    f.value
                      .map(
                        (opt: string) =>
                          f.options?.find((fi) => fi.value === opt)?.label || featureLabel(opt),
                      )
                      .join(", ")
                  }}</b
                >
                <b v-else-if="Array.isArray(f.value)">{{
                  f.value.join(", ")
                }}</b>
                <b v-else>{{ f.value }}</b>
              </p>
            </v-chip>
          </div>

          <div class="results-container mb-12">
            <v-data-table-virtual
              :headers="headers.filter((header) => header.visible)"
              :items="results"
              fixed-header
              class="elevation-2 text-body-1"
              hover
              :show-expand="true"
              density="compact"
              :loading="isSearching"
              v-model:sort-by="sortTableBy"
              @update:sort-by="pushSearchRoute()"
              :cell-props="
                (item) => ({
                  class: { isSorted: item.column.key === sortTableBy[0]?.key },
                })
              "
            >
              <template #no-data>
                <div class="text-body-2 text-center py-4">
                  <v-empty-state
                    text="No results found."
                    icon="mdi-text-box-remove"
                  />
                </div>
              </template>
              <template #loading>
                <div class="text-subtitle-2 text-center">
                  Loading results...
                </div>
              </template>
              <template #item.icons="{ item }">
                <div class="d-flex align-center justify-start">
                  <v-img
                    class="mr-2"
                    v-if="contentTypeLogos[item.contentType]"
                    :src="contentTypeLogos[item.contentType]"
                    v-tooltip="contentTypeLabels[item.contentType]"
                    width="30"
                    max-width="30"
                  />

                  <template v-for="option of sharingStatusOptions">
                    <v-tooltip v-if="item.sharingStatus === option.label">
                      <template v-slot:activator="{ props }">
                        <v-img
                          :src="option.icon"
                          v-bind="props"
                          class="img-access-icon flex-grow-0"
                          width="25"
                          :alt="option.label"
                        />
                      </template>
                      <div>
                        <b>{{ option.label }}</b>
                      </div>
                      <p>{{ option.hint }}</p>
                    </v-tooltip>
                  </template>

                  <v-img
                    v-if="hasSpatialFeatures(item)"
                    class="img-access-icon flex-grow-0"
                    width="25"
                    :src="sharingStatusIcons.SPATIAL"
                    v-tooltip="'Contains Spatial Coverage'"
                    alt="Contains Spatial Coverage"
                  />
                </div>
              </template>
              <template #item.name="{ item }">
                <a
                  v-if="item.identifier"
                  class="text-decoration-none text-body-1"
                  :href="item.identifier"
                  target="_blank"
                  v-html="highlight(item, 'name')"
                ></a>
                <p v-else v-html="highlight(item, 'name')"></p>
              </template>
              <template #item.creatorName="{ item }">
                <div v-html="highlightCreators(item)"></div>
              </template>
              <template #item.dateCreated="{ item }">
                <span v-if="item.dateCreated">{{
                  formatDate(item.dateCreated)
                }}</span>
              </template>
              <template #item.lastModified="{ item }">
                <span v-if="item.lastModified">{{
                  formatDate(item.lastModified)
                }}</span>
              </template>
              <template #expanded-row="{ item }">
                <div class="d-table-row">
                  <td class="d-table-cell" colspan="6">
                    <v-card class="mx-4" flat>
                      <v-card-text>
                        <div class="d-flex gap-2">
                          <div class="flex-grow-1">
                            <!-- CREATORS -->
                            <div class="d-flex">
                              <b class="flex-shrink-0">Author(s)</b>:
                              <p
                                class="mb-2 ml-1"
                                v-html="
                                  highlight(
                                    item,
                                    'creator',
                                    ' | ',
                                    'creator.name',
                                  )
                                "
                              ></p>
                            </div>

                            <!-- CONTRIBUTORS -->
                            <template v-if="item.contributors?.length">
                              <div class="d-flex">
                                <b class="flex-shrink-0">Contributors</b>:
                                <p
                                  class="mb-2 ml-1"
                                  v-html="
                                    highlight(
                                      item,
                                      'contributors',
                                      ' | ',
                                      'contributor.name',
                                    )
                                  "
                                ></p>
                              </div>
                            </template>

                            <!-- KEYWORDS -->
                            <div class="mb-2">
                              <b>Keywords</b>:
                              <v-chip
                                v-for="keyword of item.keywords"
                                size="small"
                                style="margin: 0.25rem"
                                variant="outlined"
                                class="bg-grey-lighten-5"
                                border="thin"
                                >{{ keyword }}</v-chip
                              >
                            </div>

                            <!-- ABSTRACT -->
                            <b>Abstract</b>:
                            <v-banner
                              :text="item.description"
                              :lines="item._showMore ? undefined : 'three'"
                              stacked
                              class="pa-0 pb-4"
                              :border="0"
                              :ref="(el) => setBannerRef(el, item)"
                            >
                              <template v-slot:actions>
                                <v-btn
                                  v-if="item._isClamped || item._showMore"
                                  @click="item._showMore = !item._showMore"
                                  size="x-small"
                                  >{{
                                    item._showMore ? "Show less" : "Show more"
                                  }}</v-btn
                                >
                              </template>

                              <template #text
                                ><div
                                  v-html="highlight(item, 'description')"
                                  class="text-body-2"
                                ></div
                              ></template>
                            </v-banner>

                            <!-- DATE PUBLISHED -->
                            <p class="mb-2" v-if="item.datePublished">
                              <b>Date published</b>:
                              {{ formatDate(item.datePublished) }}
                            </p>

                            <!-- TEMPORAL COVERAGE -->
                            <p class="mb-2" v-if="item.temporalCoverage">
                              <b>Temporal Coverage</b>:
                              {{ formatDate(item.temporalCoverage.startDate) }}
                              -
                              {{ formatDate(item.temporalCoverage.endDate) }}
                            </p>

                            <!-- FUNDER BY -->
                            <p v-if="item.funding.length" class="mb-2">
                              <b>Funded by</b>: {{ item.funding.join(" | ") }}
                            </p>

                            <!-- NUMBER OF VIEWS -->
                            <p v-if="item.views">
                              <b>Views</b>: {{ item.views }}
                            </p>
                            <!-- <p class="mb-2">
                              <b>License</b>: {{ item.license }}
                            </p> -->
                          </div>

                          <div v-if="hasSpatialFeatures(item)">
                            <div class="mb-4">
                              <cd-spatial-coverage-map
                                :feature="item.spatialCoverage"
                              />
                            </div>
                          </div>
                        </div>
                      </v-card-text>
                    </v-card>
                    <v-divider></v-divider>
                  </td>
                </div>
              </template>
              <template
                #item.data-table-expand="{
                  internalItem,
                  isExpanded,
                  toggleExpand,
                }"
              >
                <v-btn
                  :icon="
                    isExpanded(internalItem)
                      ? 'mdi-chevron-up'
                      : 'mdi-chevron-down'
                  "
                  flat
                  class="bg-transparent"
                  @click="toggleExpand(internalItem)"
                ></v-btn>
              </template>
            </v-data-table-virtual>
            <v-progress-linear
              v-if="isFetchingMore"
              color="primary"
              indeterminate
            ></v-progress-linear>
          </div>

          <div
            v-if="results.length"
            v-intersect="{
              handler: onIntersect,
              options: { threshold: [0, 0.5, 1.0] },
            }"
          ></div>
          <div v-if="isFetchingMore" class="text-subtitle-2 text-center">
            <p>Loading more results...</p>
          </div>
          <div
            v-if="results.length && !hasMore"
            class="text-subtitle-2 text-center"
          >
            End of results.
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script lang="ts">
import { Component, Vue, toNative, Watch } from "vue-facing-decorator";
import {
  MIN_YEAR,
  MAX_YEAR,
  contentTypeLogos,
  sharingStatusIcons,
  contentTypeLabels,
  INITIAL_RANGE,
  sharingStatusOptions,
} from "@/constants";
import { sameRouteNavigationErrorHandler } from "@/constants";
import { formatDate } from "@/util";
import CdSpatialCoverageMap from "@/components/search-results/cd.spatial-coverage-map.vue";
import CdSearch from "@/components/search/cd.search.vue";
import SearchResults from "@/models/search-results.model";
import SearchHistory from "@/models/search-history.model";
import Search from "@/models/search.model";
import { Notifications } from "@cznethub/cznet-vue-core";
import {
  ISearchParams,
  IResult,
  EnumShortParams,
  EnumDictionary,
  EnumHistoryTypes,
  GeoConnexMatchMode,
} from "@/types";
import CdRangeInput from "./cd.range-input.vue";
import { useRoute, useRouter } from "vue-router";
import { EnumFilterTypes, Filter } from "./filter";
import { DataTableHeader } from "vuetify";
import { Reactive } from "vue";
import CdSearchSidebar from "./cd.search-sidebar.vue";
import { featureLabel, resolveFeatureLabels } from "./geoconnex";

interface SortOption {
  key: string;
  title?: string;
  order?: boolean | "asc" | "desc";
}

const sortOptions: SortOption[] = [
  { key: "relevance", title: "Relevance", order: "asc" },
  { key: "viewCount", title: "Most Viewed", order: "desc" },
  { key: "name", title: "Title", order: "asc" },
  { key: "creatorName", title: "First Author", order: "asc" },
  { key: "dateCreated", title: "Date Created", order: "asc" },
  { key: "lastModified", title: "Last Modified", order: "asc" },
  { key: "datePublished", title: "Date Published", order: "desc" },
];

@Component({
  name: "cd-search-results",
  components: { CdSearch, CdSpatialCoverageMap, CdRangeInput, CdSearchSidebar },
})
class CdSearchResults extends Vue {
  isIntersecting = false;
  searchQuery = "";
  geoconnexMatch: GeoConnexMatchMode = "spatial";
  pageNumber = 1;
  pageSize = 20;
  hasMore = true;
  isSearching = false;
  isFetchingMore = false;
  private searchVersion = 0;
  sortTableBy: SortOption[] = []; // Used by the table
  sortDropdownBy = sortOptions[0]; // Used by the dropdown

  filter: { [key: string]: Filter } = {
    availability: new Filter({
      name: "creativeWorkStatus",
      title: "Availability",
      icon: "mdi-lock-outline",
      urlLabel: EnumShortParams.AVAILABILITY,
      type: EnumFilterTypes.SELECT_MULTIPLE,
      options: sharingStatusOptions,
    }),
    contentType: new Filter({
      name: "contentType",
      title: "Content type",
      icon: "mdi-card-multiple-outline",
      urlLabel: EnumShortParams.CONTENT_TYPE,
      type: EnumFilterTypes.SELECT_MULTIPLE,
      // TODO
      options: [
        {
          value: "ToolResource",
          label: "App Connector",
          logo: "",
        },
        {
          value: "CollectionResource",
          label: "Collection",
          logo: "",
        },
        {
          value: "CSVLogicalFile",
          label: "CSV Data",
          logo: "",
        },
        {
          value: "FileSetLogicalFile",
          label: "File Set Generic Data",
          logo: "",
        },
        {
          value: "GeoFeatureLogicalFile",
          label: "Geographic Feature (ESRI Shapefiles)",
          logo: "",
        },
        {
          value: "GeoRasterLogicalFile",
          label: "Geographic Raster",
          logo: "",
        },
        {
          value: "ModelInstanceLogicalFile",
          label: "Model Instance",
          logo: "",
        },
        {
          value: "ModelProgramLogicalFile",
          label: "Model Program",
          logo: "",
        },
        {
          value: "NetCDFLogicalFile",
          label: "Multidimensional (NetCDF)",
          logo: "",
        },
        {
          value: "RefTimeseriesLogicalFile",
          label: "Reference to Time Series",
          logo: "",
        },
        {
          value: "CompositeResource",
          label: "Resource",
          logo: "",
        },
        {
          value: "GenericLogicalFile",
          label: "Single File Generic Data",
          logo: "",
        },
        {
          value: "TimeSeriesLogicalFile",
          label: "Time Series",
          logo: "",
        },
      ],
    }),
    dataCoverage: new Filter({
      name: "dataCoverage",
      title: "Temporal coverage",
      icon: "mdi-calendar-range",
      urlLabel: EnumShortParams.DATA_COVERAGE,
      type: EnumFilterTypes.RANGE,
      min: 1900,
      max: MAX_YEAR,
      getter: () => {
        return SearchResults.$state.dataCoverage;
      },
      setter: (range: [number, number]) => {
        SearchResults.commit((state) => {
          state.dataCoverage = range;
        });
      },
      clear: () => {
        SearchResults.commit((state) => {
          state.dataCoverage = [1900, MAX_YEAR];
        });
      },
    }),
    creationDate: new Filter({
      name: "dateCreated",
      title: "Date created",
      icon: "mdi-calendar-plus",
      urlLabel: EnumShortParams.CREATION_DATE,
      type: EnumFilterTypes.RANGE,
      min: MIN_YEAR,
      max: MAX_YEAR,
      getter: () => {
        return SearchResults.$state.creationDate;
      },
      setter: (range: [number, number]) => {
        SearchResults.commit((state) => {
          state.creationDate = range;
        });
      },
      clear: () => {
        SearchResults.commit((state) => {
          state.creationDate = INITIAL_RANGE;
        });
      },
    }),
    publicationYear: new Filter({
      name: "published",
      title: "Publication year",
      icon: "mdi-calendar-star-four-points",
      urlLabel: EnumShortParams.PUBLICATION_YEAR,
      type: EnumFilterTypes.RANGE,
      min: MIN_YEAR,
      max: MAX_YEAR,
      getter: () => {
        return SearchResults.$state.publicationYear;
      },
      setter: (range: [number, number]) => {
        SearchResults.commit((state) => {
          state.publicationYear = range;
        });
      },
      clear: () => {
        SearchResults.commit((state) => {
          state.publicationYear = INITIAL_RANGE;
        });
      },
    }),
    subject: new Filter({
      title: "Subject keywords",
      name: "keyword",
      historyType: EnumHistoryTypes.SUBJECT,
      urlLabel: EnumShortParams.SUBJECT,
      type: EnumFilterTypes.STRING,
      icon: "mdi-pen",
    }),
    creatorName: new Filter({
      name: "creatorName",
      title: "Author/contributor's name",
      historyType: EnumHistoryTypes.CREATOR,
      urlLabel: EnumShortParams.AUTHOR_NAME,
      type: EnumFilterTypes.STRING,
      icon: "mdi-account-outline",
    }),
    fundingFunderName: new Filter({
      name: "fundingFunderName",
      title: "Funder",
      historyType: EnumHistoryTypes.FUNDER,
      urlLabel: EnumShortParams.FUNDER,
      type: EnumFilterTypes.STRING,
      icon: "mdi-domain",
    }),
    spatialBounds: new Filter({
      name: "spatialBounds",
      title: "Spatial coverage",
      urlLabel: EnumShortParams.SPATIAL_BOUNDS,
      type: EnumFilterTypes.STRING,
      icon: "mdi-map-marker-radius",
    }),
    geospatialRelation: new Filter({
      name: "geospatialRelation",
      title: "GeoConnex feature",
      urlLabel: EnumShortParams.GEOSPATIAL_RELATION,
      type: EnumFilterTypes.SELECT_MULTIPLE,
      icon: "mdi-map-marker",
    }),
  };
  featureLabel = featureLabel;
  contentTypeLogos = contentTypeLogos;
  sharingStatusIcons = sharingStatusIcons;
  sharingStatusOptions = sharingStatusOptions;
  contentTypeLabels = contentTypeLabels;
  enumFilterTypes = EnumFilterTypes;

  headers: Reactive<DataTableHeader[]> = reactive([
    {
      title: "",
      key: "icons",
      visible: true,
      width: 60,
      minWidth: 60,
      sortable: false,
    },
    {
      title: "Title",
      key: "name",
      visible: true,
      minWidth: 200,
      sortRaw: () => 1,
    },
    {
      title: "First Author",
      key: "creatorName",
      visible: true,
      minWidth: 150,
      maxWidth: 300,
      width: "auto",
      sortRaw: () => 1,
    },
    {
      title: "Date Created",
      key: "dateCreated",
      visible: true,
      width: "auto",
      nowrap: true,
      sortRaw: () => 1,
    },
    {
      title: "Last Modified",
      key: "lastModified",
      visible: true,
      width: "auto",
      nowrap: true,
      sortRaw: () => 1,
    },
  ]);

  formatDate = formatDate;
  route = useRoute();
  router = useRouter();
  EnumHistoryTypes = EnumHistoryTypes;
  sortOptions = sortOptions;

  public get registeredFilters() {
    return Object.values(this.filter);
  }

  public get activeFilters() {
    return this.registeredFilters.filter((f) => f.isActive());
  }

  public get panels() {
    return SearchResults.$state.panels;
  }

  public set panels(range: number[]) {
    SearchResults.commit((state) => {
      state.panels = range;
    });
  }

  public get results(): IResult[] {
    return Search.$state.results;
  }

  public setBannerRef(el: any, item: IResult) {
    if (el && !item._showMore) {
      this.$nextTick(() => {
        const bannerEl = el.$el || el;
        const textEl = bannerEl.querySelector(".v-banner-text");
        if (textEl) {
          item._isClamped = textEl.scrollHeight > textEl.clientHeight;
        }
      });
    }
  }

  public get isSomeFilterActive() {
    return this.registeredFilters.some((f) => f.isActive());
  }

  /** Search query parameters */
  get queryParams(): ISearchParams {
    let params: ISearchParams = {
      term: this.searchQuery,
      pageSize: this.pageSize,
      pageNumber: this.pageNumber,
    };

    if (this.sortTableBy[0]) {
      params.sortBy = this.sortTableBy[0].key;
      params.order = this.sortTableBy[0].order as "asc" | "desc";
    }

    this.registeredFilters.forEach((f) => {
      params = { ...params, ...f.getQueryParams() };
    });

    if (params.geospatialRelation?.length) {
      params.geospatialMatch = this.geoconnexMatch;
    }

    return params;
  }

  /** Route query parameters with short keys. These are parameters needed to replicate a search.
   * Paremeter values are encoded using encodeURIComponent
  */
  public get routeParams(): EnumDictionary<EnumShortParams, any> {
    let params: { [key: string]: string } = {
      [EnumShortParams.QUERY]: this.searchQuery,
    };

    // If sorting by a table column, use that sort
    if (this.sortTableBy[0]) {
      params.sortBy = this.sortTableBy[0].key;
      params.order = this.sortTableBy[0].order as string;
    }

    this.registeredFilters.forEach((f) => {
      params = { ...params, ...f.getRouteParams() };
    });
    if (this.geoconnexMatch === "exact") {
      params[EnumShortParams.GEOSPATIAL_MATCH] = "exact";
    }
    return params as EnumDictionary<EnumShortParams, any>;
  }

  created() {
    this._loadRouteParams();
    if (typeof window !== "undefined") {
      resolveFeatureLabels(this.filter.geospatialRelation.value || []);
    }
    this.sendRouteParams();
    this._onSearch();
  }

  get featureRouteValue() {
    return this.$route.query[EnumShortParams.GEOSPATIAL_RELATION];
  }

  @Watch("featureRouteValue")
  onFeatureRouteChange() {
    const filter = this.filter.geospatialRelation;
    filter.clear();
    filter.loadFromRoute(this.$route.query);
    if (filter.value) {
      filter.value = [...new Set<string>(filter.value)];
      resolveFeatureLabels(filter.value);
    }
    this.sendRouteParams();
    this._onSearch();
  }

  sendRouteParams() {
    // Some properties of routeParams are proxy objects. We need to deconstruct them so that `postMessage` can copy them.
    const paramsCopy: {[key:string]: string} = { }

    Object.entries(this.routeParams).forEach(([key, value]) => {
      if (value != undefined) {
        if (typeof value === 'object') {
          paramsCopy[key] = JSON.parse(JSON.stringify(value))
        }
        else {
          paramsCopy[key] = value
        }
      }
    })

    // The iframe is served from the same host as its parent, so the parent's
    // origin is this window's origin. This works for both www and bare domains.
    window.parent.postMessage({ childParams: paramsCopy }, window.location.origin);
  }

  public onIntersect(_isIntersecting: boolean, entries: any[], _observer: any) {
    this.isIntersecting = entries[0]?.intersectionRatio >= 0.5;
    if (
      this.isIntersecting &&
      this.results.length &&
      this.hasMore &&
      !this.isSearching &&
      !this.isFetchingMore
    ) {
      this.fetchMore();
    }
  }

  logHistory() {
    if (this.queryParams.term) {
      SearchHistory.log(this.queryParams.term, EnumHistoryTypes.TERM);
    }

    this.registeredFilters.forEach((f) => {
      if (f.historyType && f.value?.trim()) {
        SearchHistory.log(f.value?.trim(), f.historyType);
      }
    });
  }

  /** Pushes the desired search to the router with the new query parameters */
  pushSearchRoute(value?: string) {
    if (value && this.route.name !== "search") {
      this.router
        .push({ name: "search", query: { q: value } })
        .catch(sameRouteNavigationErrorHandler);
    }

    try {
      this.logHistory();

      this.router
        .push({
          name: "search",
          query: this.routeParams,
        })
        .catch(sameRouteNavigationErrorHandler);
    } catch (e) {
      console.log(e);
      Search.commit((state) => {
        state.results = [];
      });
      Notifications.toast({
        message: `Failed to perform search`,
        type: "error",
      });
    }
  }

  async _onSearch() {
    const version = ++this.searchVersion;
    this.hasMore = true;
    this.isSearching = true;
    this.isFetchingMore = false;
    this.pageNumber = 1;

    const hasMore = !!(await Search.search(this.queryParams));
    if (version === this.searchVersion) {
      this.hasMore = hasMore;
      this.isSearching = false;
    }
  }

  /** Get the next page of results. */
  public async fetchMore() {
    const version = this.searchVersion;
    this.pageNumber++;
    this.isFetchingMore = true;
    try {
      const hasMore = await Search.fetchMore(this.queryParams);
      if (version === this.searchVersion) {
        this.hasMore = hasMore;
      }
    } catch (e) {
      if (version === this.searchVersion) {
        console.log(e);
      }
    }
    if (version === this.searchVersion) {
      this.isFetchingMore = false;
    }
  }

  public onFilterControlChange(filter: Filter) {
    filter.isEnabled = true;

    this.pushSearchRoute();
  }

  public onGeoConnexMatchChange(mode: GeoConnexMatchMode) {
    this.geoconnexMatch = mode;
    this.pushSearchRoute();
  }

  public highlightCreators(result: IResult) {
    if (!result.creator) {
      return "";
    }
    const div = document.createElement("DIV");
    // div.innerHTML = result.creator.join(", ");
    div.innerHTML = result.creator[0] || "";

    let content = div.textContent || div.innerText || "";

    if (result.highlights) {
      let hits = result.highlights
        .filter((highlight) => highlight.path === "creator.name")
        .map((hit) =>
          hit.texts.filter((t) => t.type === "hit").map((t) => t.value),
        )
        .flat();

      hits = [...new Set(hits)];
      hits.map((hit) => {
        content = content.replaceAll(hit, `<mark>${hit}</mark>`);
      });
    }
    return content;
  }

  /** Applies highlights to a string or string[] field and returns the new content as HTML */
  public highlight(
    result: IResult,
    path: keyof IResult,
    separator?: string,
    arrayItemPath?: string,
  ) {
    const div = document.createElement("DIV");
    const field = result[path];

    div.innerHTML = Array.isArray(field)
      ? field.join(separator || ", ")
      : field;
    let content = div.textContent || div.innerText || "";

    if (result.highlights) {
      let hits = result.highlights
        .filter(
          (highlight) =>
            highlight.path === path || highlight.path === arrayItemPath,
        )
        .map((hit) =>
          hit.texts.filter((t) => t.type === "hit").map((t) => t.value),
        )
        .flat();

      hits = [...new Set(hits)];
      hits.map((hit) => {
        content = content.replaceAll(hit, `<mark>${hit}</mark>`);
      });
    }

    return content;
  }

  /** Load route query parameters into component values. */
  private _loadRouteParams() {
    this.searchQuery = this.$route.query[EnumShortParams.QUERY] as string;
    this.geoconnexMatch = this.$route.query[EnumShortParams.GEOSPATIAL_MATCH] === "exact" ? "exact" : "spatial";
    this.registeredFilters.forEach((f) => f.loadFromRoute(this.$route.query));
    if (this.filter.geospatialRelation.value) {
      this.filter.geospatialRelation.value = [...new Set<string>(this.filter.geospatialRelation.value)];
    }

    if (
      this.$route.query.sortBy &&
      this.sortOptions.some((option) => option.key === this.$route.query.sortBy)
    ) {
      this.sortTableBy = [
        {
          key: this.$route.query.sortBy as string,
          order: this.$route.query.order === "desc" ? "desc" : "asc",
        },
      ];

      this.sortDropdownBy =
        this.sortOptions.find(
          (option) => option.key === this.sortTableBy[0].key,
        ) || this.sortOptions[0];
    } else {
      this.sortTableBy = [this.sortOptions[0]];
      this.sortDropdownBy = this.sortOptions[0];
    }
  }

  public hasSpatialFeatures(result: IResult): boolean {
    return !!result.spatialCoverage;
  }
}
export default toNative(CdSearchResults);
</script>

<style lang="scss" scoped>
:deep(.v-table tr.v-data-table__tr:nth-of-type(even) td) {
  background: #f7f7f7;
  &.isSorted {
    background: #eee !important;
  }
}

:deep(.v-table) {
  .v-data-table__th--sorted,
  .v-data-table__td.isSorted {
    background: #f7f7f7 !important;
  }
}

:deep(.v-table tr.v-data-table__tr td) {
  padding-top: 1rem;
  padding-bottom: 1rem;
}

.cd-search-results.is-small {
  .sidebar {
    width: 100%;
  }
}

.results-content-wrapper {
  flex: 1 1 auto;
}

.results-container {
  * {
    word-break: break-word;
  }

  a {
    text-decoration: none;
    &:hover {
      text-decoration: underline !important;
    }
  }
}

:deep(.v-select--chips .v-select__selections .v-chip--select:first-child) {
  margin-top: 1rem;
}

.sidebar {
  width: 20rem;
}
</style>
