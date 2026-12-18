from django.urls import path
from rest_framework.urlpatterns import format_suffix_patterns

from . import views

urlpatterns = [
    path('<uuid:app_uuid>/geography/geometries/', views.GetGeometriesForPoint.as_view(),
        name='api_get_geometries_for_point'),
]

urlpatterns = format_suffix_patterns(urlpatterns, allowed=['json'])
