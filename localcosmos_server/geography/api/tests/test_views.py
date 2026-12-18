from django.contrib.gis.geos import MultiPolygon, Polygon
from django.urls import reverse

from rest_framework import status
from rest_framework.test import APITestCase

from localcosmos_server.geography.models import GeographyPolygon, PolygonCategory
from localcosmos_server.tests.common import test_settings
from localcosmos_server.tests.mixins import WithApp, WithUser


class CreatedUsersMixin:

    def setUp(self):
        super().setUp()
        self.superuser = self.create_superuser()


class TestGetGeometriesForPoint(WithApp, WithUser, CreatedUsersMixin, APITestCase):

    def get_geometry_3857(self, min_lon, min_lat, width=0.1, height=0.1):
        polygon = Polygon(
            (
                (min_lon, min_lat),
                (min_lon, min_lat + height),
                (min_lon + width, min_lat + height),
                (min_lon + width, min_lat),
                (min_lon, min_lat),
            ),
            srid=4326,
        )
        multipolygon = MultiPolygon(polygon, srid=4326)
        multipolygon.transform(3857)
        return multipolygon

    @test_settings
    def test_get_returns_matching_geometries(self):
        category = PolygonCategory.objects.create(app=self.app, name='Protected areas')
        matching_polygon = GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Area A',
            code='A-1',
            parent_area_name='Region A',
            geometry=self.get_geometry_3857(10.0, 50.0),
        )

        GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Area B',
            code='B-1',
            geometry=self.get_geometry_3857(12.0, 52.0),
        )

        url = reverse('api_get_geometries_for_point', kwargs={'app_uuid': self.app.uuid})
        response = self.client.get(url, {'latitude': 50.05, 'longitude': 10.05}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], matching_polygon.id)
        self.assertEqual(response.data[0]['category']['name'], category.name)
        self.assertEqual(response.data[0]['parent_area_name'], 'Region A')
        self.assertEqual(response.data[0]['geometry']['type'], 'MultiPolygon')

    @test_settings
    def test_get_returns_empty_list_if_no_geometries_match(self):
        category = PolygonCategory.objects.create(app=self.app, name='Protected areas')
        GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Area A',
            geometry=self.get_geometry_3857(10.0, 50.0),
        )

        url = reverse('api_get_geometries_for_point', kwargs={'app_uuid': self.app.uuid})
        response = self.client.get(url, {'latitude': 48.0, 'longitude': 8.0}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    @test_settings
    def test_get_filters_by_app(self):
        category = PolygonCategory.objects.create(app=self.app, name='Protected areas')
        GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Area A',
            geometry=self.get_geometry_3857(10.0, 50.0),
        )

        other_category = PolygonCategory.objects.create(app=self.ao_app, name='Other app areas')
        GeographyPolygon.objects.create(
            app=self.ao_app,
            category=other_category,
            name='Area B',
            geometry=self.get_geometry_3857(10.0, 50.0),
        )

        url = reverse('api_get_geometries_for_point', kwargs={'app_uuid': self.app.uuid})
        response = self.client.get(url, {'latitude': 50.05, 'longitude': 10.05}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], 'Area A')

    @test_settings
    def test_get_requires_valid_coordinates(self):
        url = reverse('api_get_geometries_for_point', kwargs={'app_uuid': self.app.uuid})
        response = self.client.get(url, {'latitude': 120, 'longitude': 10.0}, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('latitude', response.data)

    @test_settings
    def test_get_orders_by_area_small_to_large(self):
        category = PolygonCategory.objects.create(app=self.app, name='Protected areas')
        smaller = GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Smaller',
            geometry=self.get_geometry_3857(10.0, 50.0, width=0.2, height=0.2),
        )
        larger = GeographyPolygon.objects.create(
            app=self.app,
            category=category,
            name='Larger',
            geometry=self.get_geometry_3857(9.9, 49.9, width=0.6, height=0.6),
        )

        url = reverse('api_get_geometries_for_point', kwargs={'app_uuid': self.app.uuid})
        response = self.client.get(url, {'latitude': 50.05, 'longitude': 10.05}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item['id'] for item in response.data], [smaller.id, larger.id])
