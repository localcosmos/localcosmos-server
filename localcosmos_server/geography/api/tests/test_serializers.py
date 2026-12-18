from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import TestCase

from localcosmos_server.geography.api.serializers import GeometryPointSerializer, GeographyPolygonSerializer
from localcosmos_server.geography.models import GeographyPolygon, PolygonCategory
from localcosmos_server.tests.common import test_settings
from localcosmos_server.tests.mixins import WithApp


class TestGeometryPointSerializer(TestCase):

    @test_settings
    def test_deserialize(self):
        serializer = GeometryPointSerializer(data={'latitude': 50.1, 'longitude': 10.2})
        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.errors, {})
        self.assertEqual(serializer.validated_data['latitude'], 50.1)
        self.assertEqual(serializer.validated_data['longitude'], 10.2)

    @test_settings
    def test_deserialize_invalid_latitude(self):
        serializer = GeometryPointSerializer(data={'latitude': 120.0, 'longitude': 10.2})
        self.assertFalse(serializer.is_valid())
        self.assertIn('latitude', serializer.errors)


class TestGeographyPolygonSerializer(WithApp, TestCase):

    def get_geometry_3857(self):
        polygon = Polygon(
            (
                (10.0, 50.0),
                (10.0, 50.1),
                (10.1, 50.1),
                (10.1, 50.0),
                (10.0, 50.0),
            ),
            srid=4326,
        )
        multipolygon = MultiPolygon(polygon, srid=4326)
        multipolygon.transform(3857)
        return multipolygon

    @test_settings
    def test_serialize(self):
        category = PolygonCategory.objects.create(app=self.app, name='Protected areas')
        geography_polygon = GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Area A',
            code='A-1',
            parent_area_name='Region A',
            geometry=self.get_geometry_3857(),
        )

        serializer = GeographyPolygonSerializer(geography_polygon)

        self.assertEqual(serializer.data['id'], geography_polygon.id)
        self.assertEqual(serializer.data['category']['name'], 'Protected areas')
        self.assertEqual(serializer.data['geometry']['type'], 'MultiPolygon')

        first_point = serializer.data['geometry']['coordinates'][0][0][0]
        self.assertAlmostEqual(first_point[0], 10.0, places=2)
        self.assertAlmostEqual(first_point[1], 50.0, places=2)
