import hashlib
import heapq
import json
import logging
import math
from functools import reduce
from operator import or_

from django.conf import settings
from django.contrib.gis.gdal import CoordTransform, GDALException, SpatialReference
from django.contrib.gis.geos import GEOSException, GEOSGeometry, Polygon
from django.core import signing


logger = logging.getLogger(__name__)
_CURSOR_SALT = 'discovery-spatial-relevance-v1'


class SpatialPaginationError(ValueError):
    pass


class SpatialRelevance:
    def __init__(self, feature_geometries, bounds):
        areas = [GEOSGeometry(json.dumps(geometry)) for geometry in feature_geometries]
        if bounds:
            rectangle = Polygon.from_bbox(bounds)
            areas = [area.intersection(rectangle) for area in areas] if areas else [rectangle]

        self.areas = []
        for area in areas:
            if not area.empty and not any(area.equals(other) for other in self.areas):
                self.areas.append(area)
        # Explicit CRS definitions also work where GDAL has no EPSG database.
        self.transform = CoordTransform(
            SpatialReference('+proj=longlat +datum=WGS84 +no_defs'),
            SpatialReference('+proj=cea +lat_ts=30 +lon_0=0 +datum=WGS84 +units=m +no_defs'),
        )
        self.union = reduce(or_, (self._project(area) for area in self.areas)) if self.areas else None
        self.union_area = self.union.area if self.union is not None else 0

    def _project(self, geometry):
        return geometry.transform(self.transform, clone=True)

    def measure(self, geometry):
        metrics = {'overlap': 0.0, 'matchedAreas': 0, 'totalAreas': len(self.areas)}
        if geometry is None or self.union is None:
            return metrics
        resource = GEOSGeometry(json.dumps(geometry))
        if resource.empty or not resource.valid:
            raise ValueError('empty or invalid resource search geometry')
        metrics['matchedAreas'] = sum(resource.intersects(area) for area in self.areas)
        if not metrics['matchedAreas']:
            return metrics
        projected = self._project(resource)
        intersection = projected.intersection(self.union).area
        union = projected.area + self.union_area - intersection
        if union > 0:
            metrics['overlap'] = max(0.0, min(1.0, intersection / union))
        return metrics


def spatial_relevance_page(collection, query):
    """Rank every match before pagination, retaining only the requested top page(s)."""
    overlap_weight = settings.SEARCH_BOOST_SPATIAL_OVERLAP
    areas_weight = settings.SEARCH_BOOST_SPATIAL_AREAS
    signature = hashlib.sha256(json.dumps({
        'query': query.model_dump(mode='json', exclude={'paginationToken', 'pageNumber', 'pageSize'}),
        'weights': [overlap_weight, areas_weight],
    }, sort_keys=True).encode()).hexdigest()
    after = None
    if query.paginationToken:
        try:
            cursor = signing.loads(query.paginationToken, salt=_CURSOR_SALT)
        except signing.BadSignature as error:
            raise SpatialPaginationError('Invalid spatial relevance pagination token; restart the search') from error
        if (not isinstance(cursor, list) or len(cursor) != 3 or cursor[0] != signature
                or not isinstance(cursor[1], (int, float)) or not math.isfinite(cursor[1])
                or not isinstance(cursor[2], str)):
            raise SpatialPaginationError('Invalid spatial relevance pagination token; restart the search')
        after = (-cursor[1], cursor[2])

    scorer = SpatialRelevance(query.featureGeometries if query.spatialFeatureMatch else [], query.spatialBounds)
    stages = query.model_copy(update={'paginationToken': None}).stages
    stages[0]['$search']['returnStoredSource'] = False
    stages.append({'$project': {'score': 1, 'highlights': 1, '_spatialSearchGeometry': 1}})

    def ranked_candidates():
        for result in collection.aggregate(stages):
            try:
                metrics = scorer.measure(result.pop('_spatialSearchGeometry', None))
            except (GEOSException, GDALException, ValueError, TypeError, KeyError) as error:
                logger.warning('Cannot score spatial coverage for %s: %s', result['_id'], error)
                metrics = {'overlap': 0.0, 'matchedAreas': 0, 'totalAreas': len(scorer.areas)}
            area_fraction = metrics['matchedAreas'] / metrics['totalAreas'] if metrics['totalAreas'] else 0
            result['score'] += overlap_weight * metrics['overlap'] + areas_weight * area_fraction
            result['spatialRelevance'] = metrics
            if after is None or rank_key(result) > after:
                yield result

    def rank_key(result):
        return -result['score'], str(result['_id'])

    offset = 0 if after is not None else (query.pageNumber - 1) * query.pageSize
    page = heapq.nsmallest(offset + query.pageSize, ranked_candidates(), key=rank_key)[offset:]
    if not page:
        return []
    documents = {
        str(document['_id']): document
        for document in collection.find(
            {'_id': {'$in': [result['_id'] for result in page]}}, {'_spatialSearchGeometry': 0},
        )
    }
    for result in page:
        document = documents.get(str(result['_id']))
        if document is None:
            logger.warning('Spatial search result %s was removed before retrieval', result['_id'])
        result['document'] = [document] if document is not None else []
        result['paginationToken'] = signing.dumps(
            [signature, result['score'], str(result['_id'])], salt=_CURSOR_SALT,
        )
    return [result for result in page if result['document']]
