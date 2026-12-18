from rest_framework import serializers

import json

from localcosmos_server.geography.models import GeographyPolygon, PolygonCategory


class GeometryPointSerializer(serializers.Serializer):
    latitude = serializers.FloatField(min_value=-90, max_value=90)
    longitude = serializers.FloatField(min_value=-180, max_value=180)


class PolygonCategorySerializer(serializers.ModelSerializer):

    class Meta:
        model = PolygonCategory
        fields = ['id', 'name']


class GeographyPolygonSerializer(serializers.ModelSerializer):

    category = PolygonCategorySerializer(read_only=True)
    geometry = serializers.SerializerMethodField()

    class Meta:
        model = GeographyPolygon
        fields = ['id', 'name', 'code', 'parent_area_name', 'category', 'geometry']

    def get_geometry(self, obj):
        geometry = obj.geometry.clone()
        if geometry.srid and geometry.srid != 4326:
            geometry.transform(4326)
        return json.loads(geometry.geojson)
