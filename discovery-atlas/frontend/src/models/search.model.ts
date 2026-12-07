import { Model } from "@vuex-orm/core";
import { ENDPOINTS } from "@/constants";
import { getQueryString } from "@/util";
import { IResult, ISearchParams, ITypeaheadParams } from "@/types";
import { Notifications } from "@cznethub/cznet-vue-core";

export interface ISearchState {
  results: IResult[];
  contentTypes: string[];
}

export default class Search extends Model {
  static entity = "search";

  static abortController = new AbortController();

  static fields() {
    return {};
  }

  static get $state(): any {
    return this.store().state.entities[this.entity];
  }

  static state(): ISearchState {
    return {
      results: [],
      contentTypes: [],
    };
  }

  /** Performs a search and stores the result in state.results.
   * @returns a boolean indicating if the query has more pages that can be fetched with `fetchMore` method
   */
  public static async search(params: ISearchParams) {
    this.abortController.abort("[Search]: Searching...");
    const controller = new AbortController();
    this.abortController = controller;
    try {
      const response: Response = await fetch(
        `${ENDPOINTS.search}?${getQueryString(params)}`,
        { signal: controller.signal },
      );

      if (!response.ok) {
        throw new Error("Network response was not OK");
      }

      const incoming = await response.json();
      if (controller.signal.aborted) {
        return false;
      }
      this.warnUnavailableGeometry(response);
      this.commit((state) => {
        if (Array.isArray(incoming)) {
          state.results = incoming.map(this._parseResult);
        }
      });

      // If the number of items in this page equals the page size, then there could be more items in the next page.
      return incoming.length === params.pageSize;
    } catch (e) {
      if (controller.signal.aborted) {
        return false;
      }
      console.error("Search failed", e);
      this.clearResults();
      Notifications.toast({
        message: "Search failed. Check your filters and try again.",
        type: "error",
      });
      return false;
    }
  }

  /**
   * Clear all results
   */
  public static clearResults() {
    this.commit((state) => {
      state.results = [] as IResult[];
    });
  }

  /** Fetches the next page indicated by params. Appends the incoming items to `state.results`
   * @returns a boolean indicating if the query has more pages that can be fetched
   */
  public static async fetchMore(params: ISearchParams): Promise<boolean> {
    params.paginationToken =
      this.$state.results[this.$state.results.length - 1]._paginationToken;
    const controller = this.abortController;
    const response: Response = await fetch(
      `${ENDPOINTS.search}?${getQueryString(params)}`,
      { signal: controller.signal },
    );

    if (!response.ok) {
      throw new Error("Network response was not OK");
    }

    const incoming = await response.json();
    if (controller.signal.aborted) {
      return false;
    }
    this.warnUnavailableGeometry(response);

    this.commit((state) => {
      state.results = [
        ...state.results,
        ...incoming.map(this._parseResult),
      ] as IResult[];
    });

    return incoming.length === params.pageSize;
  }

  /** Performs a typeahead search and returns the results */
  public static async typeahead(params: ITypeaheadParams): Promise<any[]> {
    const response: Response = await fetch(
      `${ENDPOINTS.typeahead}?${getQueryString(params)}`,
    );
    if (!response.ok) {
      throw new Error("Network response was not OK");
    }
    const data = await response.json();
    return data;
  }

  private static warnUnavailableGeometry(response: Response) {
    if (response.headers.get("X-GeoConnex-Geometry-Unavailable")) {
      Notifications.toast({
        message: "Some feature geometries could not be used. Those features match explicit associations only.",
        type: "warning",
      });
    }
  }

  /** Transform raw result data from API into `IResult` shaped objects */
  private static _parseResult(rawResult: any): IResult {
    return {
      creator: rawResult.document[0].creator.map((c: any) => c.name) || [],
      contributors: rawResult.document[0].contributor.map((c: any) => c.name) || [],
      dateCreated: rawResult.document[0].dateCreated || "",
      datePublished: rawResult.document[0].datePublished || "",
      lastModified: rawResult.document[0].dateModified || "",
      description: rawResult.document[0].description || "",
      funding:
        rawResult.document[0].funding?.map(
          (f: any) => f.funder.name || f.name,
        ) || [],
      highlights: rawResult.highlights || [],
      id: rawResult["_id"],
      keywords: Search._getKeywords(rawResult.document[0].keywords),
      license: rawResult.document[0].license?.name || "",
      name: rawResult.document[0].name || "",
      score: rawResult.document[0].score || 0,
      spatialCoverage: rawResult.document[0].spatialCoverage?.geo || null,
      url: rawResult.document[0].url || "",
      identifier: rawResult.document[0].identifier[0] || "",
      contentType: rawResult.document[0].additionalType || "",
      sharingStatus: rawResult.document[0].creativeWorkStatus?.name || "",
      temporalCoverage: rawResult.document[0].temporalCoverage || undefined,
      views: rawResult.document[0].viewCount,
      _paginationToken: rawResult.paginationToken,
    };
  }

  private static _getKeywords(rawKeywords: any): string[] {
    return (
      rawKeywords.map((k) => {
        if (typeof k === "string") {
          return k;
        }
        if (typeof k === "object") {
          return k.name;
        }
      }) || []
    );
  }
}
