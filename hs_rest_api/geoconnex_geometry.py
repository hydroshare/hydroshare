import json
import logging
import re

import requests
from bson import BSON
from django.contrib.gis.geos import GEOSException, GEOSGeometry


logger = logging.getLogger(__name__)
_FEATURE_URI = re.compile(r'^https://geoconnex\.us/ref/([A-Za-z0-9_.~-]+)/([A-Za-z0-9_.~-]+)$')
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_QUERY_GEOMETRY_BYTES = 8 * 1024 * 1024
_MAX_FEATURES = 20


def search_geometries(geometry):
    kind = geometry['type']
    if kind in ('Point', 'LineString', 'Polygon', 'MultiPolygon'):
        return [{'type': kind, 'coordinates': geometry['coordinates']}]
    if kind in ('MultiPoint', 'MultiLineString'):
        part_type = 'Point' if kind == 'MultiPoint' else 'LineString'
        return [{'type': part_type, 'coordinates': part} for part in geometry['coordinates']]
    if kind == 'GeometryCollection':
        return [part for child in geometry['geometries'] for part in search_geometries(child)]
    raise ValueError('unsupported geometry type')


def _resolve_geometry(uri):
    match = _FEATURE_URI.fullmatch(uri)
    if not match or any(segment in ('.', '..') for segment in match.groups()):
        raise ValueError('not a GeoConnex reference feature URI')

    collection, feature_id = match.groups()
    url = 'https://reference.geoconnex.us/collections/{}/items/{}'.format(collection, feature_id)
    with requests.get(url, params={'f': 'json'}, timeout=(3.05, 10), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f'GeoConnex returned HTTP {response.status_code}')
        content = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            content.extend(chunk)
            if len(content) > _MAX_RESPONSE_BYTES:
                raise ValueError('GeoConnex feature response is too large')

    feature = json.loads(content)
    if (not isinstance(feature, dict) or feature.get('type') != 'Feature'
            or not isinstance(feature.get('properties'), dict) or feature['properties'].get('uri') != uri
            or not isinstance(feature.get('geometry'), dict)):
        raise ValueError('GeoConnex returned an invalid feature')
    geometry = feature['geometry']
    if 'crs' in geometry:
        raise ValueError('non-default coordinate reference system')
    geos = GEOSGeometry(json.dumps(geometry))
    if geos.empty or not geos.valid:
        raise ValueError('empty or invalid geometry')
    west, south, east, north = geos.extent
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise ValueError('geometry coordinates are out of range')
    geometries = search_geometries(geometry)
    if not geometries:
        raise ValueError('empty geometry')
    return geometry


def resolve_feature_geometries(uris):
    geometries = []
    unavailable = []
    for index, uri in enumerate(uris):
        if index >= _MAX_FEATURES:
            unavailable.append(uri)
            continue
        try:
            resolved = _resolve_geometry(uri)
            parts = [part for feature in geometries + [resolved] for part in search_geometries(feature)]
            if len(BSON.encode({'geometries': parts})) > _MAX_QUERY_GEOMETRY_BYTES:
                raise ValueError('feature geometries exceed the search query size limit')
            geometries.append(resolved)
        except (requests.RequestException, ValueError, KeyError, TypeError, GEOSException) as error:
            logger.warning('GeoConnex geometry unavailable for %s: %s', uri, error)
            unavailable.append(uri)
    return geometries, unavailable
