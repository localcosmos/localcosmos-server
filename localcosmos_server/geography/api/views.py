from django.contrib.gis.geos import Point
from django.contrib.gis.db.models.functions import Area

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from djangorestframework_camel_case.render import CamelCaseJSONRenderer

from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes

from localcosmos_server.api.permissions import AppMustExist
from localcosmos_server.geography.models import GeographyPolygon

from .serializers import GeometryPointSerializer, GeographyPolygonSerializer


@extend_schema(
    parameters=[
        OpenApiParameter(name='latitude', required=True, type=OpenApiTypes.FLOAT),
        OpenApiParameter(name='longitude', required=True, type=OpenApiTypes.FLOAT),
    ],
    responses={200: GeographyPolygonSerializer(many=True)},
    operation_id='getGeometriesForPoint',
)
class GetGeometriesForPoint(APIView):

    permission_classes = (AppMustExist,)
    serializer_class = GeometryPointSerializer
    renderer_classes = (CamelCaseJSONRenderer,)

    def get(self, request, *args, **kwargs):
        serializer = self.serializer_class(data=request.query_params)

        if serializer.is_valid():
            latitude = serializer.validated_data['latitude']
            longitude = serializer.validated_data['longitude']

            point = Point(longitude, latitude, srid=4326)
            point.transform(3857)

            polygons = GeographyPolygon.objects.filter(
                app__uuid=self.kwargs['app_uuid'],
                geometry__contains=point,
            ).select_related('category').annotate(area=Area('geometry')).order_by('area', 'category__name', 'name', 'pk')

            output_serializer = GeographyPolygonSerializer(polygons, many=True)
            return Response(output_serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
