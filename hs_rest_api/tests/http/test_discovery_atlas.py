import json
from unittest.mock import MagicMock, patch

from unittest_parametrize import ParametrizedTestCase, parametrize, param

from datetime import datetime

from django.conf import settings
from django.contrib.gis.geos import Polygon
from django.test import SimpleTestCase, override_settings
from pydantic import ValidationError
from rest_framework import status
from rest_framework.test import APIRequestFactory

from hs_rest_api.discovery_atlas import SearchQuery, search as discovery_atlas_search
from hs_rest_api.geoconnex_geometry import resolve_feature_geometries
from hs_rest_api.spatial_relevance import SpatialRelevance


class TestSearchQuery(ParametrizedTestCase):

    @parametrize(
        "query_params,expected_error",
        [
            param(
                {"paginationToken": None, "dataCoverageStart": "10000"},
                "dataCoverageStart is not a valid year",
                id="invalid_data_coverage_start_year",
            ),
            param(
                {"paginationToken": None, "publishedStart": 2024, "publishedEnd": 2023},
                "publishedEnd must be greater or equal to publishedStart",
                id="invalid_published_date_range",
            ),
            param(
                {"paginationToken": None, "pageNumber": 0},
                "pageNumber must be greater than 0",
                id="invalid_page_number",
            ),
            param(
                {"paginationToken": None, "pageSize": 0},
                "pageSize must be greater than 0",
                id="invalid_page_size",
            ),
            param(
                {"paginationToken": None, "spatialBounds": "-112,41,-110,40"},
                "spatialBounds south/north must be within -90 to 90 and south must be less than north",
                id="invalid_spatial_bounds_order",
            ),
            param(
                {"paginationToken": None, "spatialBounds": "-181,40,-110,41"},
                "spatialBounds west/east must be within -180 to 180 and west must be less than east",
                id="invalid_spatial_bounds_longitude",
            ),
            param(
                {"paginationToken": None, "spatialBounds": "-112,40,-110"},
                "spatialBounds must contain west,south,east,north",
                id="invalid_spatial_bounds_count",
            ),
        ],
    )
    def test_invalid_query_params(self, query_params, expected_error):
        with self.assertRaises(ValidationError) as context:
            SearchQuery(**query_params)

        self.assertIn(expected_error, str(context.exception))

    def test_spatial_bounds_add_intersection_filter(self):
        search_query = SearchQuery(
            spatialBounds="-112,40,-110,41.5",
            paginationToken=None,
        )

        self.assertEqual(
            search_query._filters[-1],
            {
                "geoShape": {
                    "path": "_spatialSearchGeometry",
                    "relation": "intersects",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [-112, 40],
                            [-110, 40],
                            [-110, 41.5],
                            [-112, 41.5],
                            [-112, 40],
                        ]],
                    },
                },
            },
        )

    def test_geospatial_relations_match_exact_uris_with_or_semantics(self):
        uris = ["https://geoconnex.us/ref/gages/123", "urn:example:feature", "file:///data/feature"]
        query = SearchQuery(geospatialRelation=[*uris, uris[0]], paginationToken=None)

        self.assertIn({"in": {"path": "geospatialRelation", "value": uris}}, query._filters)
        self.assertTrue(query.has_filters)

    def test_feature_geometry_with_fallback_and_spatial_bounds(self):
        geometry = {"type": "Point", "coordinates": [-111, 40]}
        query = SearchQuery(
            geospatialRelation=["https://geoconnex.us/ref/gages/123"],
            featureGeometries=[geometry],
            unresolvedGeospatialRelations=["urn:example:unavailable"],
            spatialFeatureMatch=True,
            spatialBounds="-112,39,-110,41",
            paginationToken=None,
        )
        self.assertIn({
            "compound": {
                "should": [
                    {"geoShape": {"path": "_spatialSearchGeometry", "relation": "intersects", "geometry": geometry}},
                    {"in": {"path": "geospatialRelation", "value": ["urn:example:unavailable"]}},
                ],
                "minimumShouldMatch": 1,
            },
        }, query._filters)
        self.assertEqual(query._filters[-1]["geoShape"]["relation"], "intersects")

    def test_spatial_feature_search_does_not_match_resolved_associations(self):
        geometry = {"type": "Point", "coordinates": [-111, 40]}
        query = SearchQuery(
            geospatialRelation=["https://geoconnex.us/ref/gages/123"],
            featureGeometries=[geometry],
            spatialFeatureMatch=True,
            paginationToken=None,
        )
        self.assertEqual(query._filters[-1]["compound"]["should"], [
            {"geoShape": {"path": "_spatialSearchGeometry", "relation": "intersects", "geometry": geometry}},
        ])

    def test_stages_with_multiple_query_params(self):
        term = "floodplain"
        keyword = "water velocity"
        creator_name = "Bilbo Baggins"
        content_type = "Notebook"
        creative_work_status = "Published"
        data_coverage_start = 2020
        data_coverage_end = 2025
        funding_funder_name = "NSF"
        sort_by = "dateCreated"
        order = "desc"

        search_query = SearchQuery(
            term=term,
            keyword=keyword,
            creatorName=creator_name,
            contentType=[content_type],
            creativeWorkStatus=[creative_work_status],
            dataCoverageStart=data_coverage_start,
            dataCoverageEnd=data_coverage_end,
            fundingFunderName=funding_funder_name,
            sortBy=sort_by,
            order=order,
            paginationToken=None,
        )

        stages = search_query.stages

        self.assertEqual(len(stages), 3)

        expected_filter = [
            {"compound": {"mustNot": [{"equals": {"path": "dateCreated", "value": None}}]}},
            {
                "range": {
                    "path": "temporalCoverage.startDate",
                    "gte": datetime(data_coverage_start, 1, 1),
                }
            },
            {
                "range": {
                    "path": "temporalCoverage.endDate",
                    "lt": datetime(data_coverage_end + 1, 1, 1),
                }
            },
            {"term": {"path": "@type", "query": "ScientificDataset"}},
        ]
        expected_must = [
            {
                "compound": {
                    "should": [
                        {
                            "autocomplete": {
                                "query": term,
                                "path": "name",
                                "fuzzy": {"maxEdits": 1},
                                "score": {"boost": {"value": settings.SEARCH_BOOST_NAME}},
                            }
                        },
                        {
                            "autocomplete": {
                                "query": term,
                                "path": "description",
                                "fuzzy": {"maxEdits": 1},
                                "score": {"boost": {"value": settings.SEARCH_BOOST_DESCRIPTION}},
                            }
                        },
                        {
                            "autocomplete": {
                                "query": term,
                                "path": "keywords",
                                "fuzzy": {"maxEdits": 1},
                                "score": {"boost": {"value": settings.SEARCH_BOOST_KEYWORDS}},
                            }
                        },
                        {
                            "autocomplete": {
                                "query": term,
                                "path": "creator.name",
                                "fuzzy": {"maxEdits": 1},
                                "score": {"boost": {"value": settings.SEARCH_BOOST_CREATOR_NAME}},
                            }
                        },
                        {
                            "autocomplete": {
                                "query": term,
                                "path": "first_creator.name",
                                "fuzzy": {"maxEdits": 1},
                                "score": {"boost": {"value": settings.SEARCH_BOOST_FIRST_CREATOR_NAME}},
                            }
                        },
                        {
                            "autocomplete": {
                                "query": term,
                                "path": "contributor.name",
                                "fuzzy": {"maxEdits": 1},
                                "score": {"boost": {"value": settings.SEARCH_BOOST_CONTRIBUTOR_NAME}},
                            }
                        },
                    ]
                }
            },
            {
                "compound": {
                    "should": [
                        {"term": {"path": "additionalType", "query": content_type}},
                        {"term": {"path": "content_types", "query": content_type}},
                    ]
                }
            },
            {
                "text": {
                    "path": ["creator.name", "contributor.name"],
                    "query": creator_name,
                }
            },
            {"text": {"path": "keywords", "query": keyword}},
            {
                "text": {"path": "funding.funder.name", "query": funding_funder_name}
            },
            {
                "compound": {
                    "should": [
                        {"term": {"path": "creativeWorkStatus", "query": creative_work_status}},
                        {"term": {"path": "creativeWorkStatus.name", "query": creative_work_status}},
                    ]
                }
            },
        ]
        expected_should = [
            {
                "autocomplete": {
                    "query": creator_name,
                    "path": "creator.name",
                    "fuzzy": {"maxEdits": 1},
                    "score": {"boost": {"value": settings.SEARCH_BOOST_CREATOR_NAME_FILTER}},
                }
            },
            {
                "autocomplete": {
                    "query": creator_name,
                    "path": "first_creator.name",
                    "fuzzy": {"maxEdits": 1},
                    "score": {"boost": {"value": settings.SEARCH_BOOST_FIRST_CREATOR_NAME_FILTER}},
                }
            },
            {
                "autocomplete": {
                    "query": creator_name,
                    "path": "contributor.name",
                    "fuzzy": {"maxEdits": 1},
                    "score": {"boost": {"value": settings.SEARCH_BOOST_CONTRIBUTOR_NAME_FILTER}},
                }
            },
            {
                "autocomplete": {
                    "query": keyword,
                    "path": "keywords",
                    "fuzzy": {"maxEdits": 1},
                    "score": {"boost": {"value": settings.SEARCH_BOOST_KEYWORD_FILTER}},
                }
            },
            {
                "autocomplete": {
                    "query": funding_funder_name,
                    "path": "funding.funder.name",
                    "fuzzy": {"maxEdits": 1},
                    "score": {"boost": {"value": settings.SEARCH_BOOST_FUNDING_FUNDER_NAME_FILTER}},
                }
            },
            {
                "range": {
                    "path": "datePublished",
                    "gte": __import__("datetime").datetime.min,
                    "score": {"boost": {"value": settings.SEARCH_BOOST_DATE_PUBLISHED}},
                }
            },
        ]

        self.assertEqual(stages[0]["$search"]["compound"]["filter"], expected_filter)
        self.assertEqual(stages[0]["$search"]["compound"]["must"], expected_must)
        self.assertEqual(stages[0]["$search"]["compound"]["should"], expected_should)
        self.assertEqual(stages[0]["$search"]["sort"], {"dateCreated": -1})
        self.assertEqual(stages[1]["$set"]["paginationToken"], {"$meta": "searchSequenceToken"})
        self.assertEqual(
            stages[2],
            {"$match": {"score": {"$gt": settings.SEARCH_RELEVANCE_SCORE_THRESHOLD}}},
        )

    def test_stages_multi_word_term_adds_phrase_boosts(self):
        term = "water velocity"

        search_query = SearchQuery(
            term=term,
            paginationToken=None,
        )

        stages = search_query.stages
        search_stage = stages[0]["$search"]

        self.assertEqual(search_stage["compound"]["should"], [
            {
                "phrase": {
                    "query": term,
                    "path": "name",
                    "score": {"boost": {"value": settings.SEARCH_BOOST_PHRASE_NAME}},
                }
            },
            {
                "phrase": {
                    "query": term,
                    "path": "description",
                    "score": {"boost": {"value": settings.SEARCH_BOOST_PHRASE_DESCRIPTION}},
                }
            },
            {
                "phrase": {
                    "query": term,
                    "path": "keywords",
                    "score": {"boost": {"value": settings.SEARCH_BOOST_PHRASE_KEYWORDS}},
                }
            },
            {
                "range": {
                    "path": "datePublished",
                    "gte": datetime.min,
                    "score": {"boost": {"value": settings.SEARCH_BOOST_DATE_PUBLISHED}},
                }
            },
        ])

    def test_stages_short_term_does_not_add_fuzzy_clause(self):
        term = "soil"

        search_query = SearchQuery(
            term=term,
            paginationToken=None,
        )

        stages = search_query.stages
        search_stage = stages[0]["$search"]

        should_clauses = search_stage["compound"]["must"][0]["compound"]["should"]

        self.assertFalse(any("fuzzy" in clause["autocomplete"] for clause in should_clauses))

    @parametrize(
        "sort_by,order,expected_sort",
        [
            param(None, None, {"dateModified": -1}, id="default_sort"),
            param("name", "asc", {"name": 1}, id="name_asc"),
            param("dateCreated", "asc", {"dateCreated": 1}, id="date_created_asc"),
            param("lastModified", "desc", {"dateModified": -1}, id="last_modified_desc"),
            param("creatorName", "asc", {"first_creator.name": 1}, id="creator_name_asc"),
            param("viewCount", "desc", {"viewCount": -1}, id="view_count_desc"),
        ],
    )
    def test_stages_respects_sort_(self, sort_by, order, expected_sort):
        search_query = SearchQuery(
            sortBy=sort_by,
            order=order,
            paginationToken=None,
        )

        stages = search_query.stages

        self.assertEqual(stages[0]["$search"]["sort"], expected_sort)

    def test_stages_relevance_leaves_sort_unset(self):
        search_query = SearchQuery(
            sortBy="relevance",
            paginationToken=None,
        )

        stages = search_query.stages

        self.assertNotIn("sort", stages[0]["$search"])

    def test_stages_multiple_content_types(self):
        content_types = ["CSVLogicalFile", "CollectionResource"]

        search_query = SearchQuery(
            contentType=content_types,
            paginationToken=None,
        )

        stages = search_query.stages

        self.assertEqual(len(stages), 2)

        self.assertEqual(stages[0]["$search"]["compound"]["must"], [
            {
                "compound": {
                    "should": [
                        {"term": {"path": "additionalType", "query": content_types[0]}},
                        {"term": {"path": "content_types", "query": content_types[0]}},
                        {"term": {"path": "additionalType", "query": content_types[1]}},
                        {"term": {"path": "content_types", "query": content_types[1]}},
                    ]
                }
            },
        ])

    def test_stages_multiple_creative_work_statuses(self):
        creative_work_statuses = ["Published", "Public"]

        search_query = SearchQuery(
            creativeWorkStatus=creative_work_statuses,
            paginationToken=None,
        )

        stages = search_query.stages

        self.assertEqual(stages[0]["$search"]["compound"]["must"], [
            {
                "compound": {
                    "should": [
                        {
                            "compound": {
                                "should": [
                                    {"term": {"path": "creativeWorkStatus", "query": creative_work_statuses[0]}},
                                    {"term": {"path": "creativeWorkStatus.name", "query": creative_work_statuses[0]}},
                                ]
                            }
                        },
                        {
                            "compound": {
                                "should": [
                                    {"term": {"path": "creativeWorkStatus", "query": creative_work_statuses[1]}},
                                    {"term": {"path": "creativeWorkStatus.name", "query": creative_work_statuses[1]}},
                                ]
                            }
                        },
                    ]
                }
            },
        ])


class TestGeoConnexGeometry(SimpleTestCase):
    @patch("hs_rest_api.geoconnex_geometry.requests.get")
    def test_multipart_feature_keeps_one_scoring_area(self, mock_get):
        uri = "https://geoconnex.us/ref/gages/123"
        geometry = {"type": "MultiPoint", "coordinates": [[-111, 40], [-110, 41]]}
        response = MagicMock(status_code=200)
        response.iter_content.return_value = [json.dumps({
            "type": "Feature", "properties": {"uri": uri}, "geometry": geometry,
        }).encode()]
        mock_get.return_value.__enter__.return_value = response

        geometries, unavailable = resolve_feature_geometries([uri])

        self.assertEqual(geometries, [geometry])
        self.assertEqual(unavailable, [])
        query = SearchQuery(
            geospatialRelation=[uri], featureGeometries=geometries,
            spatialFeatureMatch=True, paginationToken=None,
        )
        self.assertEqual(
            [clause["geoShape"]["geometry"] for clause in query._filters[-1]["compound"]["should"]],
            [{"type": "Point", "coordinates": [-111, 40]}, {"type": "Point", "coordinates": [-110, 41]}],
        )

    @patch("hs_rest_api.geoconnex_geometry.requests.get")
    def test_resolves_real_geometry_and_preserves_partial_failure(self, mock_get):
        uri = "https://geoconnex.us/ref/hu02/01"
        geometry = {
            "type": "Polygon",
            "coordinates": [[[-112, 40], [-110, 40], [-110, 42], [-112, 40]]],
        }
        feature = {"type": "Feature", "properties": {"uri": uri}, "geometry": geometry}
        response = MagicMock(status_code=200)
        response.iter_content.return_value = [json.dumps(feature).encode()]
        mock_get.return_value.__enter__.return_value = response

        geometries, unavailable = resolve_feature_geometries([uri, "urn:example:feature"])

        self.assertEqual(geometries, [geometry])
        self.assertEqual(unavailable, ["urn:example:feature"])
        self.assertEqual(mock_get.call_count, 1)
        self.assertFalse(mock_get.call_args.kwargs["allow_redirects"])

    @patch("hs_rest_api.geoconnex_geometry.requests.get")
    def test_missing_or_mismatched_geometry_falls_back_to_association(self, mock_get):
        uri = "https://geoconnex.us/ref/gages/123"
        response = MagicMock(status_code=200)
        response.iter_content.return_value = [json.dumps({
            "type": "Feature", "properties": {"uri": "https://geoconnex.us/ref/gages/other"},
            "geometry": {"type": "Point", "coordinates": [-111, 40]},
        }).encode()]
        mock_get.return_value.__enter__.return_value = response
        geometries, unavailable = resolve_feature_geometries([uri])
        self.assertEqual(geometries, [])
        self.assertEqual(unavailable, [uri])

    @patch("hs_rest_api.geoconnex_geometry.requests.get")
    def test_unavailable_service_falls_back_without_following_redirect(self, mock_get):
        uri = "https://geoconnex.us/ref/gages/123"
        mock_get.return_value.__enter__.return_value = MagicMock(status_code=302)
        geometries, unavailable = resolve_feature_geometries([uri])
        self.assertEqual(geometries, [])
        self.assertEqual(unavailable, [uri])
        self.assertFalse(mock_get.call_args.kwargs["allow_redirects"])


@override_settings(SEARCH_BOOST_SPATIAL_OVERLAP=5, SEARCH_BOOST_SPATIAL_AREAS=2)
class TestSpatialRelevance(SimpleTestCase):
    @staticmethod
    def box(west, south, east, north):
        return json.loads(Polygon.from_bbox((west, south, east, north)).geojson)

    def test_intersection_over_union_penalizes_broad_and_tiny_coverages(self):
        scorer = SpatialRelevance([], (-112, 40, -110, 42))
        exact = scorer.measure(self.box(-112, 40, -110, 42))
        broad = scorer.measure(self.box(-114, 40, -108, 42))
        tiny = scorer.measure(self.box(-112, 40, -111.8, 42))
        touching = scorer.measure(self.box(-110, 40, -109, 42))

        self.assertAlmostEqual(exact["overlap"], 1)
        self.assertAlmostEqual(broad["overlap"], 1 / 3)
        self.assertAlmostEqual(tiny["overlap"], 0.1)
        self.assertEqual(touching["overlap"], 0)
        self.assertEqual(touching["matchedAreas"], 1)

    def test_distinct_areas_use_union_without_double_counting(self):
        first = self.box(-112, 40, -110, 42)
        overlapping = self.box(-111, 40, -109, 42)
        scorer = SpatialRelevance([first, first, overlapping], None)

        metrics = scorer.measure(self.box(-112, 40, -109, 42))

        self.assertEqual(metrics["totalAreas"], 2)
        self.assertEqual(metrics["matchedAreas"], 2)
        self.assertAlmostEqual(metrics["overlap"], 1)
        self.assertAlmostEqual(scorer.measure(first)["overlap"], 2 / 3)
        self.assertEqual(scorer.measure(self.box(-112, 40, -111.5, 42))["matchedAreas"], 1)

    def test_bounds_clip_feature_areas_without_changing_distinct_count(self):
        scorer = SpatialRelevance([
            self.box(-114, 40, -111, 42),
            self.box(-111, 40, -108, 42),
        ], (-112, 40, -110, 42))

        metrics = scorer.measure(self.box(-112, 40, -110, 42))

        self.assertEqual(metrics["matchedAreas"], 2)
        self.assertAlmostEqual(metrics["overlap"], 1)

    def test_points_lines_and_unavailable_geometry_have_no_artificial_area(self):
        scorer = SpatialRelevance([], (-112, 40, -110, 42))
        for geometry in (
            {"type": "Point", "coordinates": [-112, 41]},
            {"type": "LineString", "coordinates": [[-112, 41], [-111, 41]]},
        ):
            with self.subTest(geometry=geometry):
                metrics = scorer.measure(geometry)
                self.assertEqual(metrics["matchedAreas"], 1)
                self.assertEqual(metrics["overlap"], 0)
        self.assertEqual(scorer.measure(None)["matchedAreas"], 0)
        self.assertEqual(scorer.measure({"type": "Point", "coordinates": [-113, 41]})["matchedAreas"], 0)
        point_area = SpatialRelevance([{"type": "Point", "coordinates": [-111, 41]}], None)
        self.assertEqual(point_area.measure(self.box(-112, 40, -110, 42))["matchedAreas"], 1)

    def test_area_weights_latitude_instead_of_using_square_degrees(self):
        scorer = SpatialRelevance([], (0, 0, 2, 60))
        equatorial = scorer.measure(self.box(0, 0, 2, 30))
        polar = scorer.measure(self.box(0, 30, 2, 60))

        self.assertGreater(equatorial["overlap"], polar["overlap"])
        self.assertAlmostEqual(equatorial["overlap"] + polar["overlap"], 1)

    def test_holes_and_antimeridian_parts_do_not_count_as_covered_area(self):
        polygon = self.box(-112, 40, -108, 44)
        polygon["coordinates"].append(self.box(-111, 41, -109, 43)["coordinates"][0])
        scorer = SpatialRelevance([polygon], None)
        self.assertEqual(scorer.measure(self.box(-110.5, 41.5, -109.5, 42.5))["matchedAreas"], 0)
        split = {
            "type": "MultiPolygon",
            "coordinates": [
                self.box(170, 10, 180, 20)["coordinates"],
                self.box(-180, 10, -170, 20)["coordinates"],
            ],
        }
        split_scorer = SpatialRelevance([split], None)
        self.assertAlmostEqual(split_scorer.measure(split)["overlap"], 1)
        self.assertAlmostEqual(split_scorer.measure(self.box(170, 10, 180, 20))["overlap"], 0.5)

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    @patch("hs_rest_api.discovery_atlas.resolve_feature_geometries")
    def test_distinct_area_bonus_breaks_equal_overlap_ties(self, mock_resolve, mock_collection):
        mock_resolve.return_value = ([
            self.box(-112, 40, -110, 42), self.box(-108, 40, -106, 42),
        ], [])
        collection = mock_collection.return_value
        collection.aggregate.return_value = iter([
            {"_id": "one-area", "score": 1.0, "_spatialSearchGeometry": self.box(-112, 40, -110, 42)},
            {"_id": "both-areas", "score": 1.0, "_spatialSearchGeometry": self.box(-112, 40, -104, 42)},
        ])
        collection.find.return_value = [{"_id": "one-area"}, {"_id": "both-areas"}]

        response = discovery_atlas_search(APIRequestFactory().get("/discovery-atlas/search", {
            "sortBy": "relevance", "geospatialMatch": "spatial",
            "geospatialRelation": ["https://geoconnex.us/ref/hu02/01", "https://geoconnex.us/ref/hu02/02"],
        }))

        results = json.loads(response.content)
        self.assertEqual([row["_id"] for row in results], ["both-areas", "one-area"])
        self.assertAlmostEqual(results[0]["spatialRelevance"]["overlap"], 0.5)
        self.assertAlmostEqual(results[1]["spatialRelevance"]["overlap"], 0.5)
        self.assertAlmostEqual(results[0]["score"] - results[1]["score"], 1)

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_explicit_sort_keeps_atlas_order_and_cursor(self, mock_collection):
        collection = mock_collection.return_value
        collection.aggregate.return_value.to_list.return_value = []
        request = APIRequestFactory().get("/discovery-atlas/search", {
            "sortBy": "dateCreated", "order": "desc", "spatialBounds": "-112,40,-110,42",
            "paginationToken": "atlas-cursor",
        })

        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        stages = collection.aggregate.call_args.args[0]
        self.assertEqual(stages[0]["$search"]["sort"], {"dateCreated": -1})
        self.assertEqual(stages[0]["$search"]["searchAfter"], "atlas-cursor")
        self.assertIn({"$limit": 20}, stages)
        collection.find.assert_not_called()

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_invalid_resource_geometry_is_logged_and_preserves_base_score(self, mock_collection):
        collection = mock_collection.return_value
        collection.aggregate.return_value = iter([{
            "_id": "invalid", "score": 3.0,
            "_spatialSearchGeometry": {
                "type": "Polygon", "coordinates": [[[-112, 40], [-110, 42], [-112, 42], [-110, 40], [-112, 40]]],
            },
        }])
        collection.find.return_value = [{"_id": "invalid"}]

        with patch("hs_rest_api.spatial_relevance.logger.warning") as warning:
            response = discovery_atlas_search(APIRequestFactory().get("/discovery-atlas/search", {
                "sortBy": "relevance", "spatialBounds": "-112,40,-110,42",
            }))

        self.assertEqual(warning.call_args.args[1], "invalid")
        self.assertEqual(json.loads(response.content)[0]["score"], 3.0)

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_global_ranking_text_boost_and_query_bound_cursor(self, mock_collection):
        candidates = [
            {"_id": "broad", "score": 1.0, "_spatialSearchGeometry": self.box(-114, 40, -108, 42)},
            {"_id": "exact-b", "score": 1.0, "_spatialSearchGeometry": self.box(-112, 40, -110, 42)},
            {"_id": "exact-a", "score": 1.0, "_spatialSearchGeometry": self.box(-112, 40, -110, 42)},
            {"_id": "text", "score": 10.0, "_spatialSearchGeometry": self.box(-114, 40, -108, 42)},
            {"_id": "fallback", "score": 1.0},
        ]
        collection = mock_collection.return_value
        collection.aggregate.side_effect = lambda stages: iter([dict(row) for row in candidates])
        collection.find.side_effect = lambda query, projection: [
            {"_id": identifier, "name": identifier} for identifier in query["_id"]["$in"]
        ]
        params = {"sortBy": "relevance", "spatialBounds": "-112,40,-110,42", "pageSize": 2}

        def fetch(extra=None):
            return discovery_atlas_search(APIRequestFactory().get(
                "/discovery-atlas/search", {**params, **(extra or {})},
            ))

        first = json.loads(fetch().content)
        second = json.loads(fetch({"paginationToken": first[-1]["paginationToken"]}).content)
        third = json.loads(fetch({"paginationToken": second[-1]["paginationToken"]}).content)

        self.assertEqual([row["_id"] for row in first + second + third],
                         ["text", "exact-a", "exact-b", "broad", "fallback"])
        self.assertEqual(first[1]["score"], 8)
        self.assertEqual(first[1]["spatialRelevance"]["overlap"], 1)
        self.assertNotIn("_spatialSearchGeometry", first[1])
        self.assertEqual(first[1]["document"], [{"_id": "exact-a", "name": "exact-a"}])
        numbered_page = json.loads(fetch({"pageNumber": 2}).content)
        self.assertEqual([row["_id"] for row in numbered_page], ["exact-b", "broad"])
        self.assertEqual(fetch({"paginationToken": "invalid"}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(fetch({
            "paginationToken": first[-1]["paginationToken"], "spatialBounds": "-113,40,-110,42",
        }).status_code, status.HTTP_400_BAD_REQUEST)
        for call in collection.aggregate.call_args_list:
            stages = call.args[0]
            self.assertNotIn("searchAfter", stages[0]["$search"])
            self.assertFalse(any("$limit" in stage or "$skip" in stage for stage in stages))

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    @patch("hs_rest_api.discovery_atlas.resolve_feature_geometries")
    def test_feature_ranking_preserves_unavailable_association_warning(self, mock_resolve, mock_collection):
        mock_resolve.return_value = ([self.box(-112, 40, -110, 42)], ["urn:unavailable"])
        collection = mock_collection.return_value
        collection.aggregate.return_value = iter([
            {"_id": "fallback", "score": 1.0},
            {"_id": "spatial", "score": 1.0, "_spatialSearchGeometry": self.box(-112, 40, -110, 42)},
        ])
        collection.find.return_value = [{"_id": "fallback"}, {"_id": "spatial"}]

        response = discovery_atlas_search(APIRequestFactory().get("/discovery-atlas/search", {
            "sortBy": "relevance", "geospatialMatch": "spatial",
            "geospatialRelation": ["https://geoconnex.us/ref/hu02/01", "urn:unavailable"],
        }))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["X-GeoConnex-Geometry-Unavailable"], "1")
        self.assertEqual([row["_id"] for row in json.loads(response.content)], ["spatial", "fallback"])

        mock_resolve.return_value = ([], ["https://geoconnex.us/ref/hu02/01", "urn:unavailable"])
        next_response = discovery_atlas_search(APIRequestFactory().get("/discovery-atlas/search", {
            "sortBy": "relevance", "geospatialMatch": "spatial",
            "geospatialRelation": ["https://geoconnex.us/ref/hu02/01", "urn:unavailable"],
            "paginationToken": json.loads(response.content)[-1]["paginationToken"],
        }))
        self.assertEqual(next_response.status_code, status.HTTP_400_BAD_REQUEST)
        collection.aggregate.assert_called_once()

        collection.aggregate.return_value = iter([{"_id": "fallback", "score": 1.0}])
        unavailable_response = discovery_atlas_search(APIRequestFactory().get("/discovery-atlas/search", {
            "sortBy": "relevance", "geospatialMatch": "spatial",
            "geospatialRelation": ["https://geoconnex.us/ref/hu02/01", "urn:unavailable"],
        }))
        unavailable_result = json.loads(unavailable_response.content)[0]
        self.assertEqual(unavailable_result["score"], 1.0)
        self.assertEqual(unavailable_result["spatialRelevance"]["totalAreas"], 0)
        self.assertEqual(unavailable_response["X-GeoConnex-Geometry-Unavailable"], "2")


class TestSearchEndpointUnit(SimpleTestCase):

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    @patch("hs_rest_api.discovery_atlas.resolve_feature_geometries")
    def test_spatial_feature_search_and_warning(self, mock_resolve, mock_collection):
        mock_collection.return_value.aggregate.return_value.to_list.return_value = []
        geometry = {"type": "Point", "coordinates": [-111, 40]}
        uris = ["https://geoconnex.us/ref/gages/123", "urn:example:feature"]
        mock_resolve.return_value = ([geometry], [uris[1]])
        request = APIRequestFactory().get("/discovery-atlas/search", {
            "geospatialRelation": uris,
            "geospatialMatch": "spatial",
        })

        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["X-GeoConnex-Geometry-Unavailable"], "1")
        mock_resolve.assert_called_once_with(uris)
        filters = mock_collection.return_value.aggregate.call_args.args[0][0]["$search"]["compound"]["filter"]
        clause = next(item["compound"] for item in filters if item.get("compound", {}).get("minimumShouldMatch") == 1)
        self.assertEqual(clause["should"][0]["geoShape"]["geometry"], geometry)
        self.assertEqual(clause["should"][1]["in"]["value"], [uris[1]])

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_geospatial_relations_are_repeated_query_parameters(self, mock_collection):
        mock_collection.return_value.aggregate.return_value.to_list.return_value = []
        uris = ["https://geoconnex.us/ref/gages/123", "urn:example:feature"]
        request = APIRequestFactory().get("/discovery-atlas/search", {"geospatialRelation": uris})

        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        filters = mock_collection.return_value.aggregate.call_args.args[0][0]["$search"]["compound"]["filter"]
        self.assertIn({"in": {"path": "geospatialRelation", "value": uris}}, filters)

    def test_invalid_feature_coverage_option_is_rejected(self):
        request = APIRequestFactory().get("/discovery-atlas/search", {"geospatialMatch": "maybe"})
        response = discovery_atlas_search(request)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_invalid_geospatial_relation_rejects_whole_request(self, mock_collection):
        request = APIRequestFactory().get(
            "/discovery-atlas/search", {"geospatialRelation": ["urn:example:valid", "not a uri"]}
        )

        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("geospatialRelation must be an absolute URI", json.loads(response.content)["detail"])
        mock_collection.assert_not_called()

    def test_invalid_geospatial_relation_uri_forms(self):
        for uri in ("", "https://", "https:example.com", "https:///example.com",
                    "https://:80/path", "https://example.com:bad", "urn:bad%zz"):
            with self.subTest(uri=uri), self.assertRaises(ValidationError):
                SearchQuery(geospatialRelation=[uri], paginationToken=None)

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_search_endpoint(self, mock_get_discovery_collection):
        content_type = "CSVLogicalFile"
        pagination_token = "abc123"
        discovery_results = [{"resource_id": "res-1", "title": "Soil Resource"}]
        request_factory = APIRequestFactory()

        mock_collection = mock_get_discovery_collection.return_value
        mock_cursor = mock_collection.aggregate.return_value
        mock_cursor.to_list.return_value = discovery_results

        request = request_factory.get(
            f"/discovery-atlas/search?contentType={content_type}&paginationToken={pagination_token}"
        )
        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(json.loads(response.content.decode()), discovery_results)

        aggregate_call_args = mock_collection.aggregate.call_args.args
        self.assertEqual(len(aggregate_call_args), 1)

        stages = aggregate_call_args[0]
        self.assertEqual(len(stages), 4)

        self.assertIn("$search", stages[0])
        self.assertEqual(stages[0]["$search"]["index"], "fuzzy_search")
        self.assertEqual(stages[0]["$search"]["searchAfter"], pagination_token)
        self.assertIn("compound", stages[0]["$search"])
        self.assertIn("$set", stages[1])
        self.assertEqual(
            stages[1]["$set"],
            {
                "score": {"$meta": "searchScore"},
                "highlights": {"$meta": "searchHighlights"},
                "paginationToken": {"$meta": "searchSequenceToken"},
            },
        )
        self.assertEqual(stages[2], {"$limit": 20})
        self.assertEqual(
            stages[3],
            {
                "$lookup": {
                    "from": "discovery",
                    "localField": "_id",
                    "foreignField": "_id",
                    "pipeline": [{"$project": {"_spatialSearchGeometry": 0}}],
                    "as": "document",
                }
            },
        )

        mock_collection.aggregate.assert_called_once()
        mock_cursor.to_list.assert_called_once_with(None)

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_search_endpoint_validation_error_returns_400(self, mock_get_discovery_collection):
        request_factory = APIRequestFactory()
        request = request_factory.get("/discovery-atlas/search", {"dateCreatedStart": 10000}, format="json")

        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("dateCreatedStart is not a valid year", json.loads(response.content.decode())["detail"])
        mock_get_discovery_collection.assert_not_called()

    @patch("hs_rest_api.discovery_atlas.MongoDBClient.get_discovery_collection")
    def test_search_endpoint_passes_spatial_bounds_to_search(self, mock_get_discovery_collection):
        mock_get_discovery_collection.return_value.aggregate.return_value.to_list.return_value = []
        request_factory = APIRequestFactory()
        request = request_factory.get(
            "/discovery-atlas/search",
            {"spatialBounds": "-112,40,-110,41.5"},
        )

        response = discovery_atlas_search(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        search_filter = mock_get_discovery_collection.return_value.aggregate.call_args.args[0][0][
            "$search"
        ]["compound"]["filter"]
        self.assertEqual(search_filter[-1]["geoShape"]["relation"], "intersects")
