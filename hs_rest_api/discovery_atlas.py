
from datetime import datetime
import math
import re
from typing import Optional
from urllib.parse import urlsplit

from django.conf import settings
from django.http import JsonResponse
from drf_yasg.utils import swagger_auto_schema
from drf_yasg import openapi
from pydantic import (
    BaseModel,
    ValidationInfo,
    field_validator,
    model_validator,
    ValidationError as PydanticValidationError,
)
from rest_framework.decorators import api_view
from rest_framework import status as http_status

from hs_core.hydroshare_atlas_discovery_collection import MongoDBClient
from hs_rest_api.geoconnex_geometry import resolve_feature_geometries, search_geometries
from hs_rest_api.spatial_relevance import SpatialPaginationError, spatial_relevance_page


_ABSOLUTE_URI = re.compile(
    r"^[A-Za-z][A-Za-z0-9+.-]*:(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})*$"
)


class SearchQuery(BaseModel):
    term: Optional[str] = None
    sortBy: Optional[str] = None
    order: Optional[str] = None
    contentType: Optional[list[str]] = []
    providerName: Optional[str] = None
    creatorName: Optional[str] = None
    keyword: Optional[str] = None
    dataCoverageStart: Optional[int] = None
    dataCoverageEnd: Optional[int] = None
    publishedStart: Optional[int] = None
    publishedEnd: Optional[int] = None
    dateCreatedStart: Optional[int] = None
    dateCreatedEnd: Optional[int] = None
    dateModifiedStart: Optional[int] = None
    dateModifiedEnd: Optional[int] = None
    hasPartName: Optional[str] = None
    isPartOfName: Optional[str] = None
    associatedMediaName: Optional[str] = None
    fundingGrantName: Optional[str] = None
    fundingFunderName: Optional[str] = None
    creativeWorkStatus: Optional[list[str]] = []
    geospatialRelation: list[str] = []
    featureGeometries: list[dict] = []
    unresolvedGeospatialRelations: list[str] = []
    spatialFeatureMatch: bool = False
    spatialBounds: Optional[tuple[float, float, float, float]] = None
    pageNumber: int = 1
    pageSize: int = 20
    paginationToken: Optional[str]

    @field_validator('*')
    def empty_str_to_none(cls, v, info: ValidationInfo):
        if info.field_name == 'term' and v:
            return v.strip()

        # Don't convert empty strings to None for list fields like contentType/creativeWorkStatus
        if info.field_name in ['contentType', 'creativeWorkStatus']:
            return v

        if isinstance(v, str) and v.strip() == '':
            return None
        return v

    @field_validator('contentType', 'creativeWorkStatus')
    def validate_list_type_fields(cls, v):
        """Ensure contentType/creativeWorkStatus is always a list and filter out empty strings"""
        if v is None:
            return []
        if isinstance(v, str):
            # Handle single string values
            return [v.strip()] if v.strip() else []
        if isinstance(v, list):
            # Filter out empty strings from list
            return [item.strip() for item in v if isinstance(item, str) and item.strip()]
        return []

    @field_validator('geospatialRelation')
    def validate_geospatial_relations(cls, values):
        for value in values:
            if not _ABSOLUTE_URI.fullmatch(value):
                raise ValueError('geospatialRelation must be an absolute URI')
            try:
                parsed = urlsplit(value)
                if parsed.netloc:
                    parsed.port
            except ValueError as error:
                raise ValueError('geospatialRelation must be an absolute URI') from error
            if parsed.scheme.lower() in ('http', 'https') and not parsed.hostname:
                raise ValueError('geospatialRelation must be an absolute URI')
        return list(dict.fromkeys(values))

    @field_validator('dataCoverageStart', 'dataCoverageEnd', 'publishedStart', 'publishedEnd', 'dateCreatedStart',
                     'dateCreatedEnd', 'dateModifiedStart', 'dateModifiedEnd')
    def validate_year(cls, v, info: ValidationInfo):
        if v is None:
            return v
        try:
            datetime(v, 1, 1)
        except ValueError:
            raise ValueError(f'{info.field_name} is not a valid year')

        return v

    @field_validator('spatialBounds', mode='before')
    def parse_spatial_bounds(cls, v):
        if v is None or v == '':
            return None
        if isinstance(v, str):
            values = v.split(',')
        elif isinstance(v, (list, tuple)):
            values = v
        else:
            raise ValueError('spatialBounds must contain west,south,east,north')
        if len(values) != 4:
            raise ValueError('spatialBounds must contain west,south,east,north')
        try:
            bounds = tuple(float(value) for value in values)
        except (TypeError, ValueError) as error:
            raise ValueError('spatialBounds must contain west,south,east,north') from error
        if not all(math.isfinite(value) for value in bounds):
            raise ValueError('spatialBounds coordinates must be finite numbers')
        return bounds

    @model_validator(mode='after')
    def validate_date_range(self):
        if self.dataCoverageStart and self.dataCoverageEnd and self.dataCoverageEnd < self.dataCoverageStart:
            raise ValueError('dataCoverageEnd must be greater or equal to dataCoverageStart')
        if self.publishedStart and self.publishedEnd and self.publishedEnd < self.publishedStart:
            raise ValueError('publishedEnd must be greater or equal to publishedStart')
        if self.dateCreatedStart and self.dateCreatedEnd and self.dateCreatedEnd < self.dateCreatedStart:
            raise ValueError('dateCreatedEnd must be greater or equal to dateCreatedStart')
        if self.dateModifiedStart and self.dateModifiedEnd and self.dateModifiedEnd < self.dateModifiedStart:
            raise ValueError('dateModifiedEnd must be greater or equal to dateModifiedStart')
        if self.spatialBounds:
            west, south, east, north = self.spatialBounds
            if not -180 <= west < east <= 180:
                raise ValueError('spatialBounds west/east must be within -180 to 180 and west must be less than east')
            if not -90 <= south < north <= 90:
                raise ValueError('spatialBounds south/north must be within -90 to 90 and south must be less than north')
        return self

    @field_validator('pageNumber', 'pageSize')
    def validate_page(cls, v, info: ValidationInfo):
        if v <= 0:
            raise ValueError(f'{info.field_name} must be greater than 0')
        return v

    @property
    def _filters(self):
        filters = []

        # filter out aggregation type documents - aggregation types do not have a value for dateCreated
        filters.append({'compound': {'mustNot': [{'equals': {'path': 'dateCreated', 'value': None}}]}})

        # Build all date range filters
        date_filters = []

        # Combine each date range into single filter objects
        for start_field, end_field, path in [
            (self.publishedStart, self.publishedEnd, 'datePublished'),
            (self.dateCreatedStart, self.dateCreatedEnd, 'dateCreated'),
            (self.dateModifiedStart, self.dateModifiedEnd, 'dateModified'),
        ]:
            if start_field or end_field:
                range_filter = {'path': path}
                if start_field:
                    range_filter['gte'] = datetime(start_field, 1, 1)
                if end_field:
                    range_filter['lt'] = datetime(end_field + 1, 1, 1)
                date_filters.append({'range': range_filter})

        if self.dataCoverageStart:
            date_filters.append(
                {'range': {'path': 'temporalCoverage.startDate', 'gte': datetime(self.dataCoverageStart, 1, 1)}}
            )
        if self.dataCoverageEnd:
            date_filters.append(
                {'range': {'path': 'temporalCoverage.endDate', 'lt': datetime(self.dataCoverageEnd + 1, 1, 1)}}
            )

        filters.extend(date_filters)
        filters.append({'term': {'path': '@type', 'query': "ScientificDataset"}})

        if self.geospatialRelation:
            if self.spatialFeatureMatch:
                matches = [
                    {'geoShape': {
                        'path': '_spatialSearchGeometry',
                        'relation': 'intersects',
                        'geometry': geometry,
                    }} for feature in self.featureGeometries for geometry in search_geometries(feature)
                ]
                if self.unresolvedGeospatialRelations:
                    matches.append({'in': {
                        'path': 'geospatialRelation',
                        'value': self.unresolvedGeospatialRelations,
                    }})
                filters.append({'compound': {'should': [
                    *matches,
                ], 'minimumShouldMatch': 1}})
            else:
                filters.append({'in': {'path': 'geospatialRelation', 'value': self.geospatialRelation}})

        if self.spatialBounds:
            west, south, east, north = self.spatialBounds
            filters.append({
                'geoShape': {
                    'path': '_spatialSearchGeometry',
                    'relation': 'intersects',
                    'geometry': {
                        'type': 'Polygon',
                        'coordinates': [[
                            [west, south],
                            [east, south],
                            [east, north],
                            [west, north],
                            [west, south],
                        ]],
                    },
                },
            })

        return filters

    @property
    def _should(self):
        search_paths = ['name', 'description', 'keywords']
        should = [{'autocomplete': self._autocomplete_query(self.term, key)} for key in search_paths]
        return should

    def _search_term_char_count(self):
        return len(self.term.strip()) if self.term else 0

    def _search_term_fuzzy_min_chars(self):
        return getattr(settings, 'SEARCH_FUZZY_MIN_TERM_LENGTH', 10)

    def _use_fuzzy_for_search_term(self):
        return self._search_term_char_count() >= self._search_term_fuzzy_min_chars()

    def _autocomplete_query(self, query, path, score=None):
        autocomplete = {'query': query, 'path': path}

        if query and query == self.term and self._use_fuzzy_for_search_term():
            autocomplete['fuzzy'] = {'maxEdits': 1}

        if score is not None:
            autocomplete['score'] = {'boost': {'value': score}}

        return autocomplete

    @property
    def _must(self):
        must = []

        # The term is searched for in name, description, keywords and creator name
        # TODO: should the term be searched for in all fields?
        if self.term:
            must.append({
                'compound': {
                    'should': [
                        # https://www.mongodb.com/docs/atlas/atlas-search/score/modify-score/#std-label-scoring-boost
                        {'autocomplete': self._autocomplete_query(
                            self.term,
                            'name',
                            settings.SEARCH_BOOST_NAME
                        )},
                        {'autocomplete': self._autocomplete_query(
                            self.term,
                            'description',
                            settings.SEARCH_BOOST_DESCRIPTION
                        )},
                        {'autocomplete': self._autocomplete_query(
                            self.term,
                            'keywords',
                            settings.SEARCH_BOOST_KEYWORDS
                        )},
                        {'autocomplete': self._autocomplete_query(
                            self.term,
                            'creator.name',
                            settings.SEARCH_BOOST_CREATOR_NAME
                        )},
                        {'autocomplete': self._autocomplete_query(
                            self.term,
                            'first_creator.name',
                            settings.SEARCH_BOOST_FIRST_CREATOR_NAME
                        )},
                        {'autocomplete': self._autocomplete_query(
                            self.term,
                            'contributor.name',
                            settings.SEARCH_BOOST_CONTRIBUTOR_NAME
                        )},
                    ]
                }
            })

        if self.contentType and len(self.contentType) > 0:
            # Use exact term matching for each content type to ensure precise filtering
            # Check both 'additionalType' (single value) and 'content_types' (array) fields.
            if len(self.contentType) == 1:
                # Single content type - match either path exactly. Use compound should for OR.
                must.append({
                    'compound': {
                        'should': [
                            {'term': {'path': 'additionalType', 'query': self.contentType[0]}},
                            {'term': {'path': 'content_types', 'query': self.contentType[0]}}
                        ]
                    }
                })
            else:
                # Multiple content types - match any of the specified types appearing in either path.
                # Create a single compound 'should' that includes term matches for each
                # requested content type against both 'additionalType' and 'content_types'.
                content_type_conditions = []
                for content_type in self.contentType:
                    content_type_conditions.append({'term': {'path': 'additionalType', 'query': content_type}})
                    content_type_conditions.append({'term': {'path': 'content_types', 'query': content_type}})
                must.append({'compound': {'should': content_type_conditions}})
        if self.creatorName:
            must.append({'text': {'path': ['creator.name', 'contributor.name'], 'query': self.creatorName}})
        if self.keyword:
            must.append({'text': {'path': 'keywords', 'query': self.keyword}})
        if self.providerName:
            must.append({'text': {'path': 'provider.name', 'query': self.providerName}})
        if self.hasPartName:
            must.append({'text': {'path': 'hasPart.name', 'query': self.hasPartName}})
        if self.isPartOfName:
            must.append({'text': {'path': 'isPartOf.name', 'query': self.isPartOfName}})
        if self.associatedMediaName:
            must.append({'text': {'path': 'associatedMedia.name', 'query': self.associatedMediaName}})
        if self.fundingGrantName:
            must.append({'text': {'path': 'funding.name', 'query': self.fundingGrantName}})
        if self.fundingFunderName:
            must.append({'text': {'path': 'funding.funder.name', 'query': self.fundingFunderName}})
        if self.creativeWorkStatus and len(self.creativeWorkStatus) > 0:
            # Use exact term matching for each creative work status to ensure precise filtering
            if len(self.creativeWorkStatus) == 1:
                # Single creative work status - use term for exact match on both possible paths
                must.append({
                    'compound': {
                        'should': [
                            {'term': {'path': 'creativeWorkStatus', 'query': self.creativeWorkStatus[0]}},
                            {'term': {'path': 'creativeWorkStatus.name', 'query': self.creativeWorkStatus[0]}}
                        ]
                    }
                })
            else:
                # Multiple creative work statuses - use compound OR with exact term matches
                status_conditions = []
                for status in self.creativeWorkStatus:
                    status_conditions.append({
                        'compound': {
                            'should': [
                                {'term': {'path': 'creativeWorkStatus', 'query': status}},
                                {'term': {'path': 'creativeWorkStatus.name', 'query': status}}
                            ]
                        }
                    })
                must.append({'compound': {'should': status_conditions}})
        return must

    @property
    def stages(self):
        highlightPaths = ['name', 'description', 'keywords', 'creator.name', 'contributor.name']
        stages = []
        compound = {'filter': self._filters, 'must': self._must, 'should': []}

        # Boost the score for documents with exact phrase matches on the term in name, description, and keywords
        if self.term and len(self.term.split()) > 1:
            compound['should'].extend([
                {
                    'phrase': {
                        'query': self.term,
                        'path': 'name',
                        'score': {'boost': {'value': settings.SEARCH_BOOST_PHRASE_NAME}}
                    }
                },
                {
                    'phrase': {
                        'query': self.term,
                        'path': 'description',
                        'score': {'boost': {'value': settings.SEARCH_BOOST_PHRASE_DESCRIPTION}}
                    }
                },
                {
                    'phrase': {
                        'query': self.term,
                        'path': 'keywords',
                        'score': {'boost': {'value': settings.SEARCH_BOOST_PHRASE_KEYWORDS}}
                    }
                },
            ])

        # Dedicated input filters boost the score further if matched.
        if self.creatorName:
            # Matching `creator.name` has a slightly higher score than matching `contributor.name`
            compound['should'].append({'autocomplete':
                                       {'query': self.creatorName, 'path': 'creator.name',
                                        'fuzzy': {'maxEdits': 1},
                                           'score': {"boost": {"value":
                                                               settings.SEARCH_BOOST_CREATOR_NAME_FILTER}}}})
            compound['should'].append({'autocomplete':
                                       {'query': self.creatorName, 'path': 'first_creator.name',
                                        'fuzzy': {'maxEdits': 1},
                                           'score': {"boost": {"value":
                                                               settings.SEARCH_BOOST_FIRST_CREATOR_NAME_FILTER}}}})
            compound['should'].append({'autocomplete':
                                       {'query': self.creatorName, 'path': 'contributor.name',
                                        'fuzzy': {'maxEdits': 1},
                                           'score': {"boost": {"value":
                                                               settings.SEARCH_BOOST_CONTRIBUTOR_NAME_FILTER}}}})

        if self.keyword:
            compound['should'].append({'autocomplete':
                                       {'query': self.keyword, 'path': 'keywords',
                                        'fuzzy': {'maxEdits': 1},
                                           'score': {"boost": {"value":
                                                               settings.SEARCH_BOOST_KEYWORD_FILTER}}}})

        if self.fundingFunderName:
            compound['should'].append({'autocomplete':
                                       {'query': self.fundingFunderName, 'path': 'funding.funder.name',
                                        'fuzzy': {'maxEdits': 1},
                                           'score': {"boost": {"value":
                                                               settings.SEARCH_BOOST_FUNDING_FUNDER_NAME_FILTER}}}})

        compound['should'].append({'range': {'path': 'datePublished', 'gte': datetime.min,
                                             'score': {'boost': {'value': settings.SEARCH_BOOST_DATE_PUBLISHED}}}})

        search_stage = {
            '$search': {
                'index': 'fuzzy_search',
                'compound': compound,
                'highlight': {'path': highlightPaths},
                "concurrent": True,
                "returnStoredSource": True
            }
        }

        if self.paginationToken:
            search_stage["$search"]['searchAfter'] = self.paginationToken

        order = 1 if self.order == "asc" else -1

        # These sorts can occur inside the $search stage

        # MongoDB Atlas uses score order by default
        # so don't set a sort on the query when specified sort is relevance
        if self.sortBy == "relevance":
            pass
        elif self.sortBy == "name":
            search_stage["$search"]['sort'] = {"name": order}
        elif self.sortBy == "dateCreated":
            search_stage["$search"]['sort'] = {"dateCreated": order}
        elif self.sortBy == "lastModified":
            search_stage["$search"]['sort'] = {"dateModified": order}
        elif self.sortBy == "creatorName":
            search_stage["$search"]['sort'] = {"first_creator.name": order}
        elif self.sortBy == "viewCount":
            search_stage["$search"]['sort'] = {"viewCount": order}
        # If no sort is provided, default to sort by dateModified descending.
        elif self.sortBy is None:
            search_stage["$search"]['sort'] = {"dateModified": -1}

        stages.append(search_stage)

        set_stage = {'$set': {
            'score': {'$meta': 'searchScore'},
            'highlights': {'$meta': 'searchHighlights'}
        }}

        set_stage['$set']['paginationToken'] = {"$meta" : "searchSequenceToken"}

        stages.append(set_stage)

        if self.term or self.creatorName or self.keyword:
            # get only results which meet minimum relevance score threshold
            stages.append({'$match': {'score': {'$gt': settings.SEARCH_RELEVANCE_SCORE_THRESHOLD}}})

        return stages

    @property
    def has_filters(self):
        return any([
            self.contentType,
            self.providerName,
            self.creatorName,
            self.keyword,
            self.dataCoverageStart,
            self.dataCoverageEnd,
            self.publishedStart,
            self.publishedEnd,
            self.dateCreatedStart,
            self.dateCreatedEnd,
            self.dateModifiedStart,
            self.dateModifiedEnd,
            self.hasPartName,
            self.isPartOfName,
            self.associatedMediaName,
            self.fundingGrantName,
            self.fundingFunderName,
            self.creativeWorkStatus,
            self.geospatialRelation,
            self.spatialBounds,
        ])

    @property
    def uses_spatial_relevance(self):
        return self.sortBy == 'relevance' and bool(
            self.spatialBounds or (self.spatialFeatureMatch and self.geospatialRelation)
        )


# Convert ObjectId to string recursively
def convert_objectid(obj):
    if isinstance(obj, list):
        return [convert_objectid(item) for item in obj]
    elif isinstance(obj, dict):
        return {k: convert_objectid(v) for k, v in obj.items()}
    elif str(type(obj)) == "<class 'bson.objectid.ObjectId'>":
        return str(obj)
    else:
        return obj


@swagger_auto_schema(
    method="get",
    operation_description="Search HydroShare with Discovery Atlas",
    responses={200: "Returns the list of resources with jsonld metadata"},
    manual_parameters=[
        openapi.Parameter('term', openapi.IN_QUERY, description="Search term", type=openapi.TYPE_STRING),
        openapi.Parameter('sortBy', openapi.IN_QUERY, description="Field to sort by", type=openapi.TYPE_STRING,
                          enum=["relevance", "viewCount", "name", "dateCreated", "lastModified", "creatorName"]),
        openapi.Parameter('order', openapi.IN_QUERY, description="Sort order", type=openapi.TYPE_STRING,
                          enum=["asc", "desc"]),
        openapi.Parameter('contentType', openapi.IN_QUERY, description="Content type filter", type=openapi.TYPE_ARRAY,
                          items=openapi.Items(type=openapi.TYPE_STRING)),
        openapi.Parameter('providerName', openapi.IN_QUERY, description="Provider name filter",
                          type=openapi.TYPE_STRING),
        openapi.Parameter('creatorName', openapi.IN_QUERY, description="Creator name filter", type=openapi.TYPE_STRING),
        openapi.Parameter('keyword', openapi.IN_QUERY, description="Keyword filter", type=openapi.TYPE_STRING),
        openapi.Parameter('dataCoverageStart', openapi.IN_QUERY, description="Data coverage start year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('dataCoverageEnd', openapi.IN_QUERY, description="Data coverage end year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('publishedStart', openapi.IN_QUERY, description="Published start year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('publishedEnd', openapi.IN_QUERY, description="Published end year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('dateCreatedStart', openapi.IN_QUERY, description="Date created start year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('dateCreatedEnd', openapi.IN_QUERY, description="Date created end year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('dateModifiedStart', openapi.IN_QUERY, description="Date modified start year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('dateModifiedEnd', openapi.IN_QUERY, description="Date modified end year filter",
                          type=openapi.TYPE_INTEGER),
        openapi.Parameter('hasPartName', openapi.IN_QUERY, description="hasPart name filter", type=openapi.TYPE_STRING),
        openapi.Parameter('isPartOfName', openapi.IN_QUERY, description="isPartOf name filter",
                          type=openapi.TYPE_STRING),
        openapi.Parameter('associatedMediaName', openapi.IN_QUERY, description="associatedMedia name filter",
                          type=openapi.TYPE_STRING),
        openapi.Parameter('fundingGrantName', openapi.IN_QUERY, description="Funding grant name filter",
                          type=openapi.TYPE_STRING),
        openapi.Parameter('fundingFunderName', openapi.IN_QUERY, description="Funding funder name filter",
                          type=openapi.TYPE_STRING),
        openapi.Parameter('creativeWorkStatus', openapi.IN_QUERY, description="Creative work status filter",
                          type=openapi.TYPE_ARRAY, items=openapi.Items(type=openapi.TYPE_STRING)),
        openapi.Parameter('geospatialRelation', openapi.IN_QUERY,
                          description="Repeat to match any explicitly associated geospatial feature URI",
                          type=openapi.TYPE_ARRAY, items=openapi.Items(type=openapi.TYPE_STRING),
                          collection_format='multi'),
        openapi.Parameter('geospatialMatch', openapi.IN_QUERY,
                          description="Match exact associations or intersecting feature geometry",
                          type=openapi.TYPE_STRING, enum=['exact', 'spatial']),
        openapi.Parameter('spatialBounds', openapi.IN_QUERY,
                          description="Spatial rectangle bounds as west,south,east,north",
                          type=openapi.TYPE_STRING),
        openapi.Parameter('pageNumber', openapi.IN_QUERY, description="Page number", type=openapi.TYPE_INTEGER),
        openapi.Parameter('pageSize', openapi.IN_QUERY, description="Page size", type=openapi.TYPE_INTEGER),
        openapi.Parameter('paginationToken', openapi.IN_QUERY, description="Pagination token from previous response",
                          type=openapi.TYPE_STRING),
    ]
)
@api_view(["GET"])
def search(request):
    try:
        search_query = SearchQuery(
            term=request.GET.get('term', None),
            sortBy=request.GET.get('sortBy', None),
            order=request.GET.get('order', None),
            contentType=request.GET.getlist('contentType'),
            providerName=request.GET.get('providerName', None),
            creatorName=request.GET.get('creatorName', None),
            keyword=request.GET.get('keyword', None),
            dataCoverageStart=request.GET.get('dataCoverageStart', None),
            dataCoverageEnd=request.GET.get('dataCoverageEnd', None),
            publishedStart=request.GET.get('publishedStart', None),
            publishedEnd=request.GET.get('publishedEnd', None),
            dateCreatedStart=request.GET.get('dateCreatedStart', None),
            dateCreatedEnd=request.GET.get('dateCreatedEnd', None),
            dateModifiedStart=request.GET.get('dateModifiedStart', None),
            dateModifiedEnd=request.GET.get('dateModifiedEnd', None),
            hasPartName=request.GET.get('hasPartName', None),
            isPartOfName=request.GET.get('isPartOfName', None),
            associatedMediaName=request.GET.get('associatedMediaName', None),
            fundingGrantName=request.GET.get('fundingGrantName', None),
            fundingFunderName=request.GET.get('fundingFunderName', None),
            creativeWorkStatus=request.GET.getlist('creativeWorkStatus'),
            geospatialRelation=request.GET.getlist('geospatialRelation'),
            spatialBounds=request.GET.get('spatialBounds', None),
            pageNumber=int(request.GET.get('pageNumber', 1)),
            pageSize=int(request.GET.get('pageSize', 20)),
            paginationToken=request.GET.get('paginationToken', None)
        )
    except (PydanticValidationError, ValueError) as ex:
        return JsonResponse({'detail': str(ex)}, status=http_status.HTTP_400_BAD_REQUEST)
    match_mode = request.GET.get('geospatialMatch', 'exact')
    if match_mode not in ('exact', 'spatial'):
        return JsonResponse({'detail': 'geospatialMatch must be exact or spatial'},
                            status=http_status.HTTP_400_BAD_REQUEST)
    unavailable = []
    if match_mode == 'spatial' and search_query.geospatialRelation:
        search_query.spatialFeatureMatch = True
        search_query.featureGeometries, unavailable = resolve_feature_geometries(search_query.geospatialRelation)
        search_query.unresolvedGeospatialRelations = unavailable
    if search_query.uses_spatial_relevance:
        try:
            result = spatial_relevance_page(MongoDBClient.get_discovery_collection(), search_query)
        except SpatialPaginationError as error:
            return JsonResponse({'detail': str(error)}, status=http_status.HTTP_400_BAD_REQUEST)
        response = JsonResponse(convert_objectid(result), safe=False)
        if unavailable:
            response['X-GeoConnex-Geometry-Unavailable'] = str(len(unavailable))
        return response
    stages = search_query.stages
    if not search_query.paginationToken:
        stages.append({"$skip": (search_query.pageNumber - 1) * search_query.pageSize})
    stages.append({"$limit": search_query.pageSize})
    stages.append({
        "$lookup": {
            "from": "discovery",
            "localField": "_id",
            "foreignField": "_id",
            "pipeline": [{"$project": {"_spatialSearchGeometry": 0}}],
            "as": "document",
        }
    })
    result = MongoDBClient.get_discovery_collection().aggregate(stages).to_list(None)

    result = convert_objectid(result)
    response = JsonResponse(result, safe=False)
    if unavailable:
        response['X-GeoConnex-Geometry-Unavailable'] = str(len(unavailable))
    return response


@swagger_auto_schema(
    method="get",
    operation_description="Typeahead endpoint for HydroShare with Discovery Atlas",
    responses={200: "Returns the list of keyword matches"},
    manual_parameters=[
        openapi.Parameter('term', openapi.IN_QUERY, description="Search term", type=openapi.TYPE_STRING),
        openapi.Parameter('field', openapi.IN_QUERY, description="Field to search", type=openapi.TYPE_STRING)
    ]
)
@api_view(["GET"])
def typeahead(request):
    term = request.GET.get('term', '').strip()
    field = request.GET.get('field', 'term').strip()
    search_paths = ['name', 'description', 'keywords', "creator.name"]

    if field == "creator":
        search_paths = ["creator.name", "contributor.name"]
    elif field == "subject":
        search_paths = ["keywords"]
    elif field == "funder":
        search_paths = ["funding.funder.name"]

    should = [{'autocomplete': {'query': term, 'path': key, 'fuzzy': {'maxEdits': 1}}} for key in search_paths]

    stages = [
        {
            '$search': {
                'index': 'fuzzy_search',
                'compound': {'should': should},
                'highlight': {'path': search_paths},
                "concurrent": True,
                "returnStoredSource": True
            }
        },
        {
            '$project': {
                'name': 1,
                'description': 1,
                'keywords': 1,
                'creator': 1,
                'contributor': 1,
                'funding': 1,
                'highlights': {'$meta': 'searchHighlights'},
                '_id': 0,
            }
        },
    ]
    stages.append({"$limit": 20})
    stages.append({
        "$lookup": {
            "from": "discovery", "localField": "_id", "foreignField": "_id", "as": "document"
        }
    })
    result = MongoDBClient.get_discovery_collection().aggregate(stages).to_list(None)
    result = convert_objectid(result)
    return JsonResponse(result, safe=False)
