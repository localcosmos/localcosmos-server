import os
import json

from django.core.management.base import BaseCommand, CommandError
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon
from django_tenants.utils import schema_context

from localcosmos_server.models import App
from localcosmos_server.geography.models import PolygonCategory, GeographyPolygon


class Command(BaseCommand):
    help = 'Import geographies from Symfony legacy database (stub).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--schema',
            required=True,
            help='Target PostgreSQL tenant schema name.',
        )
        parser.add_argument(
            '--app-name',
            default='BeachExplorer',
            help='Local Cosmos app name or uid that receives imported geographies. '
                 'Default: BeachExplorer',
        )
        parser.add_argument(
            '--category-name',
            default='Raster BeachExplorer',
            help='Existing polygon category name used for all imported geographies. '
                 'Default: Raster BeachExplorer',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=None,
            help='Maximum number of legacy geography rows to process.',
        )
        parser.add_argument(
            '--commit',
            action='store_true',
            help='Reserved for the future import implementation.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Run without writing changes. This is the default stub behavior.',
        )
        parser.add_argument(
            '--skip-offshore-district',
            action='store_true',
            help='Skip polygons where legacy district is "offshore".',
        )
        parser.add_argument(
            '--skip-without-name-and-district',
            action='store_true',
            help='Skip polygons where both legacy name and district are empty.',
        )
        parser.add_argument(
            '--legacy-host',
            default=os.environ.get('LEGACY_DB_HOST'),
            help='Legacy PostgreSQL host/service name (for Docker Compose, usually the service name).',
        )
        parser.add_argument(
            '--legacy-port',
            type=int,
            default=int(os.environ.get('LEGACY_DB_PORT', '5432')),
            help='Legacy PostgreSQL port. Default: 5432',
        )
        parser.add_argument(
            '--legacy-name',
            default=os.environ.get('LEGACY_DB_NAME'),
            help='Legacy PostgreSQL database name.',
        )
        parser.add_argument(
            '--legacy-user',
            default=os.environ.get('LEGACY_DB_USER'),
            help='Legacy PostgreSQL user.',
        )
        parser.add_argument(
            '--legacy-password',
            default=os.environ.get('LEGACY_DB_PASSWORD'),
            help='Legacy PostgreSQL password.',
        )
        parser.add_argument(
            '--legacy-sslmode',
            default=os.environ.get('LEGACY_DB_SSLMODE'),
            help='Optional PostgreSQL sslmode for legacy DB connection.',
        )

    def handle(self, *args, **options):
        if options['commit'] and options['dry_run']:
            raise CommandError('Use either --commit or --dry-run, not both.')

        commit = options['commit'] and not options['dry_run']
        schema = options['schema']

        legacy_db_config = self._get_legacy_db_config(options)

        self.stdout.write(
            f"Using legacy DB source {legacy_db_config['host']}:{legacy_db_config['port']}/{legacy_db_config['dbname']}"
        )
        self.stdout.write(f'Target schema: {schema}')
        self.stdout.write(
            f"Starting import_beachexplorer_geographies in {'COMMIT' if commit else 'DRY-RUN'} mode."
        )

        geographies = self._fetch_symfony_geographies(
            legacy_db_config=legacy_db_config,
            limit=options['limit'],
        )

        self.stdout.write(f'Legacy geography rows found: {len(geographies)}')

        with schema_context(schema):
            app = self._get_target_app(options['app_name'])
            polygon_category = self._get_target_category(app, options['category_name'])
            self.stdout.write(f'Target app: {app.name} (uid={app.uid})')
            self.stdout.write(f'Target category: {polygon_category.name} (id={polygon_category.id})')
            stats = self._import_geographies(
                geographies=geographies,
                app=app,
                polygon_category=polygon_category,
                commit=commit,
                skip_offshore_district=options['skip_offshore_district'],
                skip_without_name_and_district=options['skip_without_name_and_district'],
            )

        self.stdout.write('')
        self.stdout.write('Import summary:')
        for key, value in stats.items():
            self.stdout.write(f'  {key}: {value}')

        if not commit:
            self.stdout.write(
                self.style.WARNING('Dry-run only. Re-run with --commit to persist changes.')
            )

    def _get_legacy_db_config(self, options):
        config = {
            'host': options.get('legacy_host'),
            'port': options.get('legacy_port'),
            'dbname': options.get('legacy_name'),
            'user': options.get('legacy_user'),
            'password': options.get('legacy_password'),
            'sslmode': options.get('legacy_sslmode'),
        }

        missing = [key for key in ['host', 'port', 'dbname', 'user', 'password'] if not config.get(key)]
        if missing:
            missing_str = ', '.join(missing)
            raise CommandError(
                'Missing legacy DB connection settings: '
                f'{missing_str}. Provide --legacy-* arguments or LEGACY_DB_* env vars.'
            )

        return config

    def _connect_legacy_db(self, legacy_db_config):
        try:
            import psycopg2
        except ImportError as exc:
            raise CommandError(
                'psycopg2 is not installed in this environment.'
            ) from exc

        connect_kwargs = {
            'host': legacy_db_config['host'],
            'port': legacy_db_config['port'],
            'dbname': legacy_db_config['dbname'],
            'user': legacy_db_config['user'],
            'password': legacy_db_config['password'],
            'connect_timeout': 10,
        }

        if legacy_db_config.get('sslmode'):
            connect_kwargs['sslmode'] = legacy_db_config['sslmode']

        return psycopg2.connect(**connect_kwargs)

    def _fetch_symfony_geographies(self, legacy_db_config, limit=None):
        sql = (
            'SELECT '
            'id, '
            'name, '
            'district, '
            'ST_AsText(polygon::geometry) AS geometry_wkt '
            'FROM be_polygon '
            'WHERE polygon IS NOT NULL '
            'AND deletedat IS NULL '
            'ORDER BY id ASC'
        )

        params = []
        if limit is not None:
            sql += ' LIMIT %s'
            params.append(limit)

        try:
            with self._connect_legacy_db(legacy_db_config) as legacy_connection:
                with legacy_connection.cursor() as cursor:
                    cursor.execute(sql, params)
                    columns = [col[0] for col in cursor.description]
                    return [dict(zip(columns, row)) for row in cursor.fetchall()]
        except Exception as exc:
            raise CommandError(
                'Could not read be_polygon from legacy DB: '
                f"{exc}. If running in Docker Compose, use the legacy DB service name as --legacy-host."
            ) from exc

    def _get_target_app(self, app_name):
        for lookup in [
            {'name': app_name},
            {'name__iexact': app_name},
            {'uid': app_name},
        ]:
            app = App.objects.filter(**lookup).first()
            if app:
                return app
        raise CommandError(f'No App found with name/uid "{app_name}".')

    def _get_target_category(self, app, category_name):
        for lookup in [
            {'name': category_name},
            {'name__iexact': category_name},
        ]:
            category = PolygonCategory.objects.filter(app=app, **lookup).first()
            if category:
                return category
        raise CommandError(
            f'No PolygonCategory found with name "{category_name}" for app "{app.name}" (uid={app.uid}). '
            'Create it first before running this command.'
        )

    def _import_geographies(
        self,
        geographies,
        app,
        polygon_category,
        commit=False,
        skip_offshore_district=False,
        skip_without_name_and_district=False,
    ):

        stats = {
            'processed': 0,
            'created': 0,
            'skipped_existing': 0,
            'skipped_invalid': 0,
            'skipped_missing_name': 0,
            'skipped_missing_geometry': 0,
            'skipped_missing_name_and_geometry': 0,
            'skipped_invalid_geometry': 0,
            'skipped_unsupported_geometry_type': 0,
            'normalized_polygon_to_multipolygon': 0,
            'generated_name_from_coordinates': 0,
            'swapped_legacy_xy_coordinates': 0,
            'skipped_by_option_offshore_district': 0,
            'skipped_by_option_without_name_and_district': 0,
            'district_offshore': 0,
            'district_distinct_count': 0,
            'errors': 0,
        }
        distinct_districts = set()

        for row in geographies:
            stats['processed'] += 1

            legacy_id = row.get('id')
            district = (row.get('district') or '').strip()
            name = (row.get('name') or '').strip()
            geometry_wkt = row.get('geometry_wkt')

            if district.lower() == 'offshore':
                stats['district_offshore'] += 1
            if district:
                distinct_districts.add(district.lower())

            if skip_offshore_district and district.lower() == 'offshore':
                stats['skipped_by_option_offshore_district'] += 1
                self.stdout.write(
                    self.style.WARNING(
                        f'Skipping be_polygon id={legacy_id}: district is offshore (--skip-offshore-district).'
                    )
                )
                continue

            if skip_without_name_and_district and not name and not district:
                stats['skipped_by_option_without_name_and_district'] += 1
                self.stdout.write(
                    self.style.WARNING(
                        f'Skipping be_polygon id={legacy_id}: missing both name and district (--skip-without-name-and-district).'
                    )
                )
                continue

            if not geometry_wkt:
                stats['skipped_invalid'] += 1
                if not name:
                    stats['skipped_missing_name_and_geometry'] += 1
                else:
                    stats['skipped_missing_geometry'] += 1
                self.stdout.write(
                    self.style.WARNING(
                        f'Skipping be_polygon id={legacy_id}: missing geometry.'
                    )
                )
                continue

            try:
                geometry = GEOSGeometry(geometry_wkt, srid=4326)
                geometry = self._swap_geometry_xy(geometry)
                stats['swapped_legacy_xy_coordinates'] += 1
                geometry.transform(3857)
                geometry = self._validate_and_normalize_geometry(
                    geometry=geometry,
                    legacy_id=legacy_id,
                    stats=stats,
                )
                if geometry is None:
                    continue

                used_derived_name = False
                if not name:
                    name = self._build_coordinate_fallback_name(geometry)
                    if name:
                        stats['generated_name_from_coordinates'] += 1
                        used_derived_name = True
                    else:
                        stats['skipped_invalid'] += 1
                        stats['skipped_missing_name'] += 1
                        self.stdout.write(
                            self.style.WARNING(
                                f'Skipping be_polygon id={legacy_id}: missing name and could not derive coordinate fallback.'
                            )
                        )
                        continue

                existing = GeographyPolygon.objects.filter(
                    app=app,
                    category=polygon_category,
                    name=name,
                    geometry=geometry,
                ).first()

                if existing:
                    stats['skipped_existing'] += 1
                    if not commit:
                        derived_label = ' [derived-name]' if used_derived_name else ''
                        self.stdout.write(
                            f'SKIP existing be_polygon id={legacy_id}: "{name}"{derived_label}'
                        )
                    continue

                stats['created'] += 1

                if commit:
                    GeographyPolygon.objects.create(
                        app=app,
                        category=polygon_category,
                        name=name,
                        parent_area_name=district or None,
                        geometry=geometry,
                    )
                else:
                    derived_label = ' [derived-name]' if used_derived_name else ''
                    self.stdout.write(
                        self.style.SUCCESS(
                            f'WOULD CREATE be_polygon id={legacy_id}: "{name}"{derived_label}'
                        )
                    )

            except Exception as exc:
                stats['errors'] += 1
                self.stdout.write(
                    self.style.ERROR(
                        f'Failed be_polygon id={legacy_id}: {exc}'
                    )
                )

        stats['district_distinct_count'] = len(distinct_districts)
        return stats

    def _validate_and_normalize_geometry(self, geometry, legacy_id, stats):
        if not geometry.valid:
            stats['skipped_invalid'] += 1
            stats['skipped_invalid_geometry'] += 1
            self.stdout.write(
                self.style.WARNING(
                    f'Skipping be_polygon id={legacy_id}: invalid geometry.'
                )
            )
            return None

        if geometry.geom_type == 'Polygon':
            stats['normalized_polygon_to_multipolygon'] += 1
            return MultiPolygon(geometry, srid=3857)

        if geometry.geom_type != 'MultiPolygon':
            stats['skipped_invalid'] += 1
            stats['skipped_unsupported_geometry_type'] += 1
            self.stdout.write(
                self.style.WARNING(
                    f'Skipping be_polygon id={legacy_id}: unsupported geometry type {geometry.geom_type}.'
                )
            )
            return None

        return geometry

    def _build_coordinate_fallback_name(self, geometry):
        geometry_4326 = geometry.clone()
        if geometry_4326.srid != 4326:
            geometry_4326.transform(4326)

        centroid = geometry_4326.centroid
        lat = centroid.x
        lon = centroid.y

        lat_label = self._format_cardinal_coordinate(lat, is_latitude=True)
        lon_label = self._format_cardinal_coordinate(lon, is_latitude=False)
        return f'{lat_label} {lon_label}'

    def _swap_geometry_xy(self, geometry):
        geometry_json = json.loads(geometry.geojson)
        coordinates = geometry_json.get('coordinates')
        if coordinates is None:
            return geometry

        geometry_json['coordinates'] = self._swap_coordinate_pairs(coordinates)
        return GEOSGeometry(json.dumps(geometry_json), srid=geometry.srid)

    def _swap_coordinate_pairs(self, coordinates):
        if isinstance(coordinates, (list, tuple)):
            if (
                len(coordinates) >= 2
                and isinstance(coordinates[0], (int, float))
                and isinstance(coordinates[1], (int, float))
            ):
                swapped = [coordinates[1], coordinates[0]]
                if len(coordinates) > 2:
                    swapped.extend(coordinates[2:])
                return swapped
            return [self._swap_coordinate_pairs(value) for value in coordinates]
        return coordinates

    def _format_cardinal_coordinate(self, value, is_latitude):
        hemisphere = 'N' if is_latitude else 'E'
        if value < 0:
            hemisphere = 'S' if is_latitude else 'W'

        absolute_value = abs(value)
        degrees = int(absolute_value)
        minutes = int(round((absolute_value - degrees) * 60))

        if minutes == 60:
            degrees += 1
            minutes = 0

        if is_latitude:
            degree_width = 2
        else:
            degree_width = 2 if degrees < 100 else 3

        return f'{degrees:0{degree_width}d}{minutes:02d}{hemisphere}'