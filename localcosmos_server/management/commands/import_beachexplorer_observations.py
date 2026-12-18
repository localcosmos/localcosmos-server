# Migration scope (draft):
# import observatoins one-by-one
# - legacy_observatoin.user_id matches LocalcosmosUser.legacy_user_info['symfony']['id']
# - The observation form that is used is: "Fundmeldung"
# - his observatoin form has the following Fields:
#   - "Art"
#   - "Datum"
#   - "Ort"
#   - "Anzahl"
#   - "Zustand"
#   - "Morphotype"
#   - "Zurückgelegte Distanz" - this will not be imported, as it seems have to been deprecated in the legacy system
#   - "Fotos"
#   - "Kommentar"
#
# The observation Form is submited by the App and stored as a document (json) in the database
# The legacy observation data will be mapped to the new observation form and stored in the database as a new observation document.
# The BeachExplorer has to be built once, and the observatoin form then has to be copied over

import os
import json
import re
from urllib.parse import urljoin
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError

from collections import defaultdict
from datetime import datetime, time, timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.core.files.base import ContentFile

from localcosmos_server.models import LocalcosmosUser, App
from localcosmos_server.datasets.models import Dataset, DatasetImages, ObservationForm

from localcosmos_server.achievements.models import UserPoints


from app_kit.models import MetaApp
# app kit is required for the backbone taxonomy lookup and object classes mapping
from app_kit.taxonomy.models import TaxonomyModelRouter

taxonomy_models = TaxonomyModelRouter('taxonomy.sources.custom')
# callable with .objects
custom_tree_model = taxonomy_models.TaxonTreeModel

from app_kit.features.object_classes.models import ObjectClasses, ObjectClass, ObjectClassTaxon 

 
from .beachexplorer_mapping import (
    AWARDED_FOR_MAPPING,
    MORPHOTYPE_NAMES,
    OBJECT_CLASS_NAMES,
    OBJECT_CLASS_UNKNOWN,
    TAXA_MAP,
)



TARGET_OBSERVATION_FORM_NAME = 'Fundmeldung'
CATEGORY_OBJECT_CLASS = 'object_class'
CATEGORY_MORPHOTYPE = 'morphotype'


def _extract_parenthetical_suffix(value):
    match = re.search(r'\(([^()]*)\)\s*$', value or '')
    if not match:
        return None
    return match.group(1).strip().casefold()


def _extract_last_token(value):
    value = (value or '').strip()
    if not value:
        return None
    token = value.split()[-1].strip().strip('(),')
    if not token:
        return None
    return token.casefold()


def _build_legacy_morphotype_aliases():
    aliases = {name.casefold(): name for name in MORPHOTYPE_NAMES.keys()}

    for legacy_name, taxa_map_entry in TAXA_MAP.items():
        morphotype = taxa_map_entry.get('morphotype')
        if not morphotype:
            continue

        candidates = [
            _extract_parenthetical_suffix(legacy_name),
            _extract_last_token(legacy_name),
            (legacy_name or '').strip().casefold(),
        ]

        for candidate in candidates:
            if not candidate:
                continue
            aliases.setdefault(candidate, morphotype)

    return aliases


LEGACY_MORPHOTYPE_ALIASES = _build_legacy_morphotype_aliases()
LEGACY_MORPHOTYPES = tuple(
    sorted(LEGACY_MORPHOTYPE_ALIASES.keys(), key=len, reverse=True)
)

class Command(BaseCommand):
    help = 'Import BeachExplorer observations and user points from Symfony legacy database.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=None,
            help=(
                'Maximum number of legacy observation rows to process. '
                'When set, rows with linked legacy images are prioritized.'
            ),
        )
        parser.add_argument(
            '--only-legacy-user-id',
            type=int,
            default=None,
            help='Only import observations that belong to this legacy pd_user.id.',
        )
        parser.add_argument(
            '--commit',
            action='store_true',
            help='Persist imported datasets and user points.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Run without writing changes. This is the default behavior unless --commit is provided.',
        )
        parser.add_argument(
            '--check-taxa',
            action='store_true',
            help=(
                'Check taxonomic validity only. For every distinct sciencename in the legacy DB, '
                'verify that a taxon (and, where applicable, object class) can be resolved. '
                'Does not import anything.'
            ),
        )
        parser.add_argument(
            '--check-observation-form',
            action='store_true',
            help=(
                'Test whether the selected legacy observations can be covered by the target '
                'observation form. Does not import anything.'
            ),
        )
        parser.add_argument(
            '--check-observation-users',
            action='store_true',
            help=(
                'Check whether legacy observation users are mapped via '
                'legacy_user_info.symfony.id and report username/email fallback matches. '
                'Does not import anything.'
            ),
        )
        parser.add_argument(
            '--app-name',
            default='BeachExplorer',
            help='Local Cosmos app name that receives imported observations. Default: BeachExplorer',
        )
        parser.add_argument(
            '--observation-form-name',
            default=TARGET_OBSERVATION_FORM_NAME,
            help=f'Observation form name in ObservationForm.definition.name. Default: {TARGET_OBSERVATION_FORM_NAME}',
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
        parser.add_argument(
            '--legacy-image-root',
            default=os.environ.get('LEGACY_IMAGE_ROOT'),
            help='Local filesystem root containing legacy image files.',
        )
        parser.add_argument(
            '--legacy-image-base-url',
            default=os.environ.get('LEGACY_IMAGE_BASE_URL'),
            help='Base URL from which legacy image paths can be downloaded.',
        )
        parser.add_argument(
            '--swap-point-coordinates',
            action='store_true',
            help=(
                'Compatibility flag. Legacy BeachExplorer point coordinates are swapped '
                'from [lat, lon] to [lon, lat] by default.'
            ),
        )
        parser.add_argument(
            '--count-image-sizes',
            action='store_true',
            help=(
                'Only inspect legacy observation image files and accumulate their sizes. '
                'Does not run the importer or make database changes.'
            ),
        )
        parser.add_argument(
            '--import-missing-images',
            action='store_true',
            help=(
                'Import missing dataset images for already imported legacy observations. '
                'Requires --commit and an image source (--legacy-image-root or --legacy-image-base-url).'
            ),
        )

    def handle(self, *args, **options):
        if options['commit'] and options['dry_run']:
            raise CommandError('Use either --commit or --dry-run, not both.')
        if options['limit'] is not None and options['limit'] < 0:
            raise CommandError('--limit must be zero or a positive integer.')
        check_modes = [
            name for name, enabled in (
                ('--check-taxa', options['check_taxa']),
                ('--check-observation-form', options['check_observation_form']),
                ('--check-observation-users', options['check_observation_users']),
                ('--count-image-sizes', options['count_image_sizes']),
                ('--import-missing-images', options['import_missing_images']),
            )
            if enabled
        ]
        if len(check_modes) > 1:
            raise CommandError(
                'Use only one check mode: ' + ', '.join(check_modes)
            )
        if options['count_image_sizes']:
            conflicting = [
                name for name, enabled in (
                    ('--commit', options['commit']),
                    ('--dry-run', options['dry_run']),
                    ('--check-taxa', options['check_taxa']),
                )
                if enabled
            ]
            if conflicting:
                raise CommandError(
                    '--count-image-sizes cannot be combined with ' + ', '.join(conflicting) + '.'
                )
        if options['check_observation_users']:
            conflicting = [
                name for name, enabled in (
                    ('--commit', options['commit']),
                    ('--dry-run', options['dry_run']),
                )
                if enabled
            ]
            if conflicting:
                raise CommandError(
                    '--check-observation-users cannot be combined with ' + ', '.join(conflicting) + '.'
                )

        commit = options['commit'] and not options['dry_run']
        # The legacy database stores its Point X/Y in reversed order. Normalize it
        # by default; the existing flag is kept for backward-compatible commands.
        self._swap_point_coordinates = True
        if options['import_missing_images'] and not commit:
            raise CommandError('--import-missing-images requires --commit.')
        if options['import_missing_images'] and not (
            options.get('legacy_image_root') or options.get('legacy_image_base_url')
        ):
            raise CommandError(
                '--import-missing-images requires --legacy-image-root or --legacy-image-base-url.'
            )
        self._species_lookup_stub_warned = False

        legacy_db_config = self._get_legacy_db_config(options)
        if options['count_image_sizes']:
            self._run_count_image_sizes(
                legacy_db_config=legacy_db_config,
                limit=options['limit'],
                only_legacy_user_id=options['only_legacy_user_id'],
                image_root=options.get('legacy_image_root'),
                image_base_url=options.get('legacy_image_base_url'),
            )
            return
        if options['check_observation_users']:
            self._run_check_observation_users(
                legacy_db_config=legacy_db_config,
                limit=options['limit'],
                only_legacy_user_id=options['only_legacy_user_id'],
            )
            return

        app = self._get_target_app(options['app_name'])
        self._legacy_image_root = options.get('legacy_image_root')
        self._legacy_image_base_url = options.get('legacy_image_base_url')

        if options['import_missing_images']:
            observation_form = self._get_observation_form(
                options['observation_form_name'],
                app=app,
                persist=commit,
            )
            observation_field_map = self._build_observation_form_field_map(observation_form)
            self._run_import_missing_images(
                legacy_db_config=legacy_db_config,
                app=app,
                observation_field_map=observation_field_map,
                limit=options['limit'],
                only_legacy_user_id=options['only_legacy_user_id'],
                image_root=options.get('legacy_image_root'),
                image_base_url=options.get('legacy_image_base_url'),
            )
            return

        meta_app = MetaApp.objects.filter(app=app).first()
        if not meta_app:
            raise CommandError(
                f'Could not find MetaApp for App "{app.name}" (uid={app.uid}). '
                'Ensure the app is installed and has a MetaApp.'
            )
            
        object_classes = meta_app.get_generic_content_links(ObjectClasses).first()
        if not object_classes:
            raise CommandError(
                f'Could not find ObjectClasses for MetaApp "{meta_app.name}". '
                'Ensure the app is installed and has ObjectClasses.'
            )
        object_classes_feature = object_classes.generic_content

        if options['check_taxa']:
            self.stdout.write(f'Target app: {app.name} (uid={app.uid})')
            self._run_check_taxa(
                legacy_db_config=legacy_db_config,
                object_classes_feature=object_classes_feature,
                limit=options['limit'],
                only_legacy_user_id=options['only_legacy_user_id'],
            )
            return

        observation_form = self._get_observation_form(
            options['observation_form_name'],
            app=app,
            persist=commit,
        )
        observation_field_map = self._build_observation_form_field_map(observation_form)
        if options['check_observation_form']:
            self.stdout.write(f'Target app: {app.name} (uid={app.uid})')
            self.stdout.write(
                f"Observation form: {observation_form.definition.get('name')} "
                f"(uuid={observation_form.uuid}, version={observation_form.version})"
            )
            source_path = getattr(observation_form, 'app_file_source', None)
            if source_path:
                self.stdout.write(f'Observation form loaded from app file: {source_path}')
            self._run_check_observation_form(
                legacy_db_config=legacy_db_config,
                app=app,
                observation_form=observation_form,
                observation_field_map=observation_field_map,
                object_classes_feature=object_classes_feature,
                limit=options['limit'],
                only_legacy_user_id=options['only_legacy_user_id'],
                image_root=options.get('legacy_image_root'),
                image_base_url=options.get('legacy_image_base_url'),
            )
            return

        self.stdout.write(
            f"Using legacy DB source {legacy_db_config['host']}:{legacy_db_config['port']}/{legacy_db_config['dbname']}"
        )
        self.stdout.write(
            f"Starting import_beachexplorer_observations in {'COMMIT' if commit else 'DRY-RUN'} mode."
        )
        self.stdout.write(f'Target app: {app.name} (uid={app.uid})')
        self.stdout.write(
            f"Observation form: {observation_form.definition.get('name')} "
            f"(uuid={observation_form.uuid}, version={observation_form.version})"
        )
        source_path = getattr(observation_form, 'app_file_source', None)
        if source_path:
            self.stdout.write(f'Observation form loaded from app file: {source_path}')

        observations = self._fetch_symfony_observations(
            legacy_db_config=legacy_db_config,
            limit=options['limit'],
            only_legacy_user_id=options['only_legacy_user_id'],
        )

        legacy_determination_ids = [row['determination_id'] for row in observations]
        points_by_determination = self._fetch_symfony_determination_points(
            legacy_db_config=legacy_db_config,
            determination_ids=legacy_determination_ids,
        )
        images_by_determination = self._fetch_symfony_determination_images(
            legacy_db_config=legacy_db_config,
            determination_ids=legacy_determination_ids,
            image_root=options.get('legacy_image_root'),
            image_base_url=options.get('legacy_image_base_url'),
        )

        self.stdout.write(
            f'Legacy observation rows found: {len(observations)} '
            f'(legacy points rows: {sum(len(rows) for rows in points_by_determination.values())})'
        )

        stats = {
            'processed': 0,
            'datasets_created': 0,
            'datasets_existing': 0,
            'points_created': 0,
            'observations_with_legacy_images': 0,
            'observations_with_images': 0,
            'datasets_with_legacy_images': 0,
            'datasets_with_images': 0,
            'images_created': 0,
            'images_existing': 0,
            'missing_user_mappings': 0,
            'skipped_missing_observation': 0,
            'errors': 0,
        }
        unmatched_species = defaultdict(lambda: {
            'count': 0,
            'legacy_species_ids': set(),
            'determination_ids': [],
        })
        morphotype_stats = {
            'with_morphotype': 0,
            'resolved': 0,
            'unresolved': defaultdict(lambda: {'count': 0, 'determination_ids': []}),
        }

        for legacy_observation in observations:
            stats['processed'] += 1
            legacy_determination_id = legacy_observation['determination_id']
            legacy_images = images_by_determination.get(legacy_determination_id, [])
            if self._has_legacy_image_links(legacy_images):
                stats['observations_with_legacy_images'] += 1
            found_legacy_images = [
                legacy_image
                for legacy_image in legacy_images
                if legacy_image.get('found')
            ]
            if found_legacy_images:
                stats['observations_with_images'] += 1

            try:
                local_user = self._find_local_user_from_legacy_user_id(
                    legacy_observation.get('legacy_user_id')
                )

                if local_user is None:
                    stats['missing_user_mappings'] += 1
                    legacy_user_info = self._format_legacy_user_reference(legacy_observation)
                    missing_user_reason = self._missing_user_reason_message(legacy_observation)
                    self.stdout.write(
                        self.style.WARNING(
                            f'Proceeding without mapped user for be_determination id={legacy_determination_id}: '
                            f'{legacy_user_info}; {missing_user_reason}. '
                            'Importing dataset anonymously with fallback client_id.'
                        )
                    )

                legacy_species_payload = {
                    'legacy_species_id': legacy_observation.get('legacy_species_id'),
                    'sciencename': legacy_observation.get('species_sciencename'),
                }

                taxon_payload = self.lookup_species_in_backbone_taxonomy(
                    legacy_species_payload=legacy_species_payload,
                    object_classes=object_classes_feature,
                )

                if not taxon_payload:
                    species_name = (legacy_observation.get('species_sciencename') or '').strip() or 'UNKNOWN'
                    unresolved = unmatched_species[species_name]
                    unresolved['count'] += 1
                    legacy_species_id = legacy_observation.get('legacy_species_id')
                    if legacy_species_id is not None:
                        unresolved['legacy_species_ids'].add(legacy_species_id)
                    unresolved['determination_ids'].append(legacy_determination_id)

                dataset_data = self._build_dataset_data(
                    legacy_observation=legacy_observation,
                    observation_form=observation_form,
                    observation_field_map=observation_field_map,
                    taxon_payload=taxon_payload,
                    object_classes_feature=object_classes_feature,
                    morphotype_stats=morphotype_stats,
                )
                dataset_legacy_data = self._build_dataset_legacy_data(
                    legacy_observation=legacy_observation,
                    taxon_payload=taxon_payload,
                )

                if not dataset_data:
                    stats['skipped_missing_observation'] += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f'Skipping be_determination id={legacy_determination_id}: no importable payload.'
                        )
                    )
                    continue

                dataset, created = self._create_or_get_dataset(
                    app=app,
                    observation_form=observation_form,
                    user=local_user,
                    dataset_data=dataset_data,
                    dataset_legacy_data=dataset_legacy_data,
                    legacy_observation=legacy_observation,
                    commit=commit,
                )

                if created:
                    stats['datasets_created'] += 1
                else:
                    stats['datasets_existing'] += 1

                if self._has_legacy_image_links(legacy_images):
                    stats['datasets_with_legacy_images'] += 1
                if found_legacy_images:
                    stats['datasets_with_images'] += 1

                if dataset is None:
                    continue

                if commit and images_by_determination is not None:
                    image_field_uuid = self._find_observation_field_uuid(
                        observation_field_map,
                        labels=['Fotos', 'Foto', 'Photos', 'Photo', 'Images', 'Image', 'Bilder'],
                    )
                    if found_legacy_images and image_field_uuid:
                        existing_image_count = DatasetImages.objects.filter(
                            dataset=dataset,
                            field_uuid=image_field_uuid,
                        ).count()
                        for index, legacy_image in enumerate(found_legacy_images):
                            if index < existing_image_count:
                                stats['images_existing'] += 1
                                continue
                            imported = self._import_legacy_image(
                                dataset=dataset,
                                field_uuid=image_field_uuid,
                                legacy_image=legacy_image,
                            )
                            if imported:
                                stats['images_created'] += 1

                created_points = self._create_user_points_for_observation(
                    app=app,
                    dataset=dataset,
                    fallback_user=local_user,
                    determination_points=points_by_determination.get(legacy_determination_id, []),
                    commit=commit,
                )
                stats['points_created'] += created_points

            except Exception as exc:
                stats['errors'] += 1
                self.stdout.write(
                    self.style.ERROR(
                        f'Failed be_determination id={legacy_determination_id}: {exc}'
                    )
                )

        self.stdout.write('')
        self.stdout.write('Import summary:')
        for key, value in stats.items():
            self.stdout.write(f'  {key}: {value}')

        if unmatched_species:
            self.stdout.write('')
            self.stdout.write(
                self.style.WARNING(
                    f'Species not found in backbone taxonomy: {len(unmatched_species)} unique names'
                )
            )
            for species_name in sorted(unmatched_species.keys()):
                unresolved = unmatched_species[species_name]
                legacy_species_ids = sorted(unresolved['legacy_species_ids'])
                determination_ids = unresolved['determination_ids']
                preview_ids = ', '.join(str(pk) for pk in determination_ids[:10])
                if len(determination_ids) > 10:
                    preview_ids += ', ...'

                self.stdout.write(
                    '  - '
                    f'{species_name}: {unresolved["count"]}x, '
                    f'legacy_species_ids={legacy_species_ids or [None]}, '
                    f'determination_ids=[{preview_ids}]'
                )

        self.stdout.write('')
        total_morphotype = morphotype_stats['with_morphotype']
        resolved_morphotype = morphotype_stats['resolved']
        unresolved_morphotype_names = morphotype_stats['unresolved']
        self.stdout.write(
            f'Morphotype coverage: {resolved_morphotype}/{total_morphotype} resolved'
            + ('' if not unresolved_morphotype_names else f', {len(unresolved_morphotype_names)} unique name(s) not found in ObjectClass')
        )
        if unresolved_morphotype_names:
            for sci_name in sorted(unresolved_morphotype_names.keys()):
                entry = unresolved_morphotype_names[sci_name]
                preview_ids = ', '.join(str(pk) for pk in entry['determination_ids'][:10])
                if len(entry['determination_ids']) > 10:
                    preview_ids += ', ...'
                self.stdout.write(
                    self.style.WARNING(
                        f'  - morphotype "{sci_name}": {entry["count"]}x not resolved '
                        f'(determination_ids=[{preview_ids}])'
                    )
                )

        if not commit:
            self.stdout.write(
                self.style.WARNING('Dry-run only. Re-run with --commit to persist changes.')
            )

    def _get_target_app(self, app_name):
        app = App.objects.filter(name=app_name).first()
        if app:
            return app

        app = App.objects.filter(name__iexact=app_name).first()
        if app:
            return app

        app = App.objects.filter(uid=app_name).first()
        if app:
            return app

        raise CommandError(
            f'Could not find App with name/uid "{app_name}".'
        )

    def _format_bytes(self, byte_count):
        units = ('B', 'KB', 'MB', 'GB', 'TB')
        value = float(byte_count)
        for unit in units:
            if value < 1024 or unit == units[-1]:
                if unit == 'B':
                    return f'{int(value)} {unit}'
                return f'{value:.2f} {unit}'
            value /= 1024

    def _format_legacy_user_reference(self, legacy_observation):
        legacy_user_id = legacy_observation.get('legacy_user_id')
        legacy_username = (legacy_observation.get('legacy_username') or '').strip()
        legacy_full_name = ' '.join(
            part.strip()
            for part in (
                legacy_observation.get('legacy_firstname') or '',
                legacy_observation.get('legacy_lastname') or '',
            )
            if part and str(part).strip()
        )

        details = []
        if legacy_username:
            details.append(f'username={legacy_username}')
        if legacy_full_name:
            details.append(f'name={legacy_full_name}')
        detail_text = ', '.join(details) if details else 'no legacy username/name'
        return f'legacy_user_id={legacy_user_id}; {detail_text}'

    def _missing_user_reason_message(self, legacy_observation):
        legacy_user_id = legacy_observation.get('legacy_user_id')
        if legacy_user_id is None:
            return 'legacy observation has no user_id'
        return 'no LocalcosmosUser mapped via legacy_user_info.symfony.id'

    def _build_legacy_client_id(self, legacy_observation):
        legacy_user_id = legacy_observation.get('legacy_user_id')
        if legacy_user_id is not None:
            return f'legacy-symfony-user-{legacy_user_id}'

        legacy_deletedby = (legacy_observation.get('legacy_deletedby') or '').strip()
        if legacy_deletedby:
            safe_deletedby = re.sub(r'[^a-z0-9._-]+', '-', legacy_deletedby.casefold()).strip('-')
            if safe_deletedby:
                return f'legacy-deleted-user-{safe_deletedby}'

        return f'legacy-determination-{legacy_observation.get("determination_id")}'

    def _run_count_image_sizes(
        self,
        legacy_db_config,
        limit=None,
        only_legacy_user_id=None,
        image_root=None,
        image_base_url=None,
    ):
        self._count_image_sizes_progress = {
            'checked': 0,
            'found': 0,
            'not_found': 0,
            'known_bytes': 0,
        }
        observations = self._fetch_symfony_observations(
            legacy_db_config=legacy_db_config,
            limit=limit,
            only_legacy_user_id=only_legacy_user_id,
        )
        determination_ids = [row['determination_id'] for row in observations]
        images_by_determination = self._fetch_symfony_determination_images(
            legacy_db_config=legacy_db_config,
            determination_ids=determination_ids,
            image_root=image_root,
            image_base_url=image_base_url,
        )

        image_count = 0
        found_count = 0
        not_found_count = 0
        known_bytes = 0
        unknown_sizes = 0
        for legacy_images in images_by_determination.values():
            for legacy_image in legacy_images:
                image_count += 1
                if legacy_image.get('found'):
                    found_count += 1
                else:
                    not_found_count += 1
                size = legacy_image.get('size')
                if not legacy_image.get('found'):
                    continue
                if size is None:
                    unknown_sizes += 1
                else:
                    known_bytes += int(size)

        self.stdout.write(
            f'Legacy observation rows inspected: {len(observations)}'
        )
        observations_with_images = sum(
            1
            for legacy_images in images_by_determination.values()
            if any(legacy_image.get('found') for legacy_image in legacy_images)
        )
        self.stdout.write(f'Observations with images: {observations_with_images}')
        self.stdout.write(f'Image records: {image_count}')
        self.stdout.write(f'Images found: {found_count}')
        self.stdout.write(f'Images not found: {not_found_count}')
        self.stdout.write(f'Known size of found images: {known_bytes} bytes ({self._format_bytes(known_bytes)})')
        self.stdout.write(f'Found images with unknown size: {unknown_sizes}')
        self._count_image_sizes_progress = None

    def _run_check_observation_users(
        self,
        legacy_db_config,
        limit=None,
        only_legacy_user_id=None,
    ):
        observations = self._fetch_symfony_observations(
            legacy_db_config=legacy_db_config,
            limit=limit,
            only_legacy_user_id=only_legacy_user_id,
        )

        legacy_user_ids = {
            row.get('legacy_user_id')
            for row in observations
            if row.get('legacy_user_id') is not None
        }
        legacy_users_by_id = self._fetch_symfony_users_by_ids(
            legacy_db_config=legacy_db_config,
            legacy_user_ids=legacy_user_ids,
        )
        report = self._build_observation_user_mapping_report(
            observations=observations,
            legacy_users_by_id=legacy_users_by_id,
        )

        self.stdout.write(f'Legacy observation rows inspected: {len(observations)}')
        self.stdout.write(f'Unique legacy user ids in observations: {len(report["legacy_user_ids"])}')
        self.stdout.write(f'Mapped by legacy_user_info.symfony.id: {len(report["mapped_legacy_user_ids"])}')
        self.stdout.write(f'Missing symfony.id mapping: {len(report["missing_legacy_user_ids"])}')
        self.stdout.write(f'Missing but matched by username/email: {report["fallback_matches"]}')
        self.stdout.write(f'Missing without username/email match: {report["missing_without_match"]}')

        if not report['missing_details']:
            return

        self.stdout.write('')
        self.stdout.write(self.style.WARNING('Missing user mapping details:'))
        for detail in report['missing_details']:
            determination_ids = detail['determination_ids']
            preview = ', '.join(str(pk) for pk in determination_ids[:20])
            if len(determination_ids) > 20:
                preview += ', ...'
            self.stdout.write(
                '  - '
                f"legacy_user_id={detail['legacy_user_id']}, "
                f"legacy_username={detail['legacy_username'] or 'NULL'}, "
                f"legacy_email={detail['legacy_email'] or 'NULL'}, "
                f"fallback_match={detail['fallback_match']}, "
                f"matched_local_user_pk={detail['matched_local_user_pk']}, "
                f"determination_ids=[{preview}]"
            )

    def _build_observation_user_mapping_report(self, observations, legacy_users_by_id):
        mapped_legacy_user_ids = set()
        missing_legacy_user_ids = set()
        determination_ids_by_legacy_user = defaultdict(list)
        mapping_status_by_legacy_user = {}

        for row in observations:
            legacy_user_id = row.get('legacy_user_id')
            if legacy_user_id is None:
                continue
            determination_ids_by_legacy_user[legacy_user_id].append(row['determination_id'])
            is_mapped = mapping_status_by_legacy_user.get(legacy_user_id)
            if is_mapped is None:
                is_mapped = self._find_local_user_from_legacy_user_id(legacy_user_id) is not None
                mapping_status_by_legacy_user[legacy_user_id] = is_mapped
            if is_mapped:
                mapped_legacy_user_ids.add(legacy_user_id)
            else:
                missing_legacy_user_ids.add(legacy_user_id)

        missing_details = []
        fallback_matches = 0
        missing_without_match = 0

        for legacy_user_id in sorted(missing_legacy_user_ids):
            legacy_user = legacy_users_by_id.get(legacy_user_id) or {}
            legacy_username = (legacy_user.get('username') or '').strip()
            legacy_email = (legacy_user.get('email') or '').strip()

            matched_local_user = None
            if legacy_username:
                matched_local_user = LocalcosmosUser.objects.filter(username=legacy_username).first()
            if matched_local_user is None and legacy_email:
                matched_local_user = LocalcosmosUser.objects.filter(email=legacy_email).first()

            fallback_match = matched_local_user is not None
            if fallback_match:
                fallback_matches += 1
            else:
                missing_without_match += 1

            missing_details.append({
                'legacy_user_id': legacy_user_id,
                'legacy_username': legacy_username or None,
                'legacy_email': legacy_email or None,
                'fallback_match': fallback_match,
                'matched_local_user_pk': matched_local_user.pk if matched_local_user else None,
                'determination_ids': determination_ids_by_legacy_user.get(legacy_user_id, []),
            })

        return {
            'legacy_user_ids': set(determination_ids_by_legacy_user.keys()),
            'mapped_legacy_user_ids': mapped_legacy_user_ids,
            'missing_legacy_user_ids': missing_legacy_user_ids,
            'fallback_matches': fallback_matches,
            'missing_without_match': missing_without_match,
            'missing_details': missing_details,
        }

    def _run_import_missing_images(
        self,
        legacy_db_config,
        app,
        observation_field_map,
        limit=None,
        only_legacy_user_id=None,
        image_root=None,
        image_base_url=None,
    ):
        observations = self._fetch_symfony_observations(
            legacy_db_config=legacy_db_config,
            limit=limit,
            only_legacy_user_id=only_legacy_user_id,
        )
        determination_ids = [row['determination_id'] for row in observations]
        images_by_determination = self._fetch_symfony_determination_images(
            legacy_db_config=legacy_db_config,
            determination_ids=determination_ids,
            image_root=image_root,
            image_base_url=image_base_url,
        )
        image_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            labels=['Fotos', 'Foto', 'Photos', 'Photo', 'Images', 'Image', 'Bilder'],
        )
        if not image_field_uuid:
            raise CommandError('Could not find image field in observation form.')

        stats = {
            'processed': 0,
            'datasets_found': 0,
            'datasets_missing': 0,
            'observations_with_found_images': 0,
            'images_created': 0,
            'images_existing': 0,
            'images_not_found': 0,
            'images_failed': 0,
        }
        not_found_images = []

        for legacy_observation in observations:
            stats['processed'] += 1
            determination_id = legacy_observation['determination_id']
            legacy_images = images_by_determination.get(determination_id, [])
            found_legacy_images = [
                legacy_image for legacy_image in legacy_images if legacy_image.get('found')
            ]
            not_found_legacy_images = [
                legacy_image for legacy_image in legacy_images if not legacy_image.get('found')
            ]
            if found_legacy_images:
                stats['observations_with_found_images'] += 1
            stats['images_not_found'] += len(not_found_legacy_images)
            for legacy_image in not_found_legacy_images:
                not_found_images.append({
                    'determination_id': determination_id,
                    'image_id': legacy_image.get('image_id'),
                    'path': legacy_image.get('path'),
                    'filename': legacy_image.get('filename'),
                })

            dataset = self._find_dataset_by_legacy_determination_id(
                app=app,
                determination_id=determination_id,
            )
            if dataset is None:
                stats['datasets_missing'] += 1
                continue
            stats['datasets_found'] += 1

            if not found_legacy_images:
                continue

            existing_image_count = DatasetImages.objects.filter(
                dataset=dataset,
                field_uuid=image_field_uuid,
            ).count()

            for index, legacy_image in enumerate(found_legacy_images):
                if index < existing_image_count:
                    stats['images_existing'] += 1
                    continue
                imported = self._import_legacy_image(
                    dataset=dataset,
                    field_uuid=image_field_uuid,
                    legacy_image=legacy_image,
                )
                if imported:
                    stats['images_created'] += 1
                else:
                    stats['images_failed'] += 1

        self.stdout.write('Missing-image import summary:')
        for key, value in stats.items():
            self.stdout.write(f'  {key}: {value}')
        if not_found_images:
            self.stdout.write('')
            self.stdout.write(self.style.WARNING('Legacy images not found:'))
            for image in not_found_images:
                locator = image.get('path') or image.get('filename') or f"image_id={image.get('image_id')}"
                self.stdout.write(
                    f"  - determination_id={image['determination_id']}, "
                    f"image_id={image.get('image_id')}, "
                    f"source={locator}"
                )

    def _get_observation_form(self, form_name, app=None, persist=False):
        if app is not None:
            form_definition, source_path = self._find_observation_form_in_app_files(
                app=app,
                form_name=form_name,
            )
            if form_definition is not None:
                if persist:
                    observation_form, created = ObservationForm.objects.get_or_create(
                        uuid=form_definition['uuid'],
                        version=form_definition['version'],
                        defaults={'definition': form_definition},
                    )
                    if not created and observation_form.definition != form_definition:
                        raise CommandError(
                            f'Observation form {form_definition["uuid"]} version '
                            f'{form_definition["version"]} already exists in the database with '
                            'different content.'
                        )
                else:
                    observation_form = ObservationForm(
                        uuid=form_definition['uuid'],
                        version=form_definition['version'],
                        definition=form_definition,
                    )
                observation_form.app_file_source = source_path
                return observation_form

        exact = ObservationForm.objects.filter(definition__name=form_name).order_by('-version', '-pk').first()
        if exact:
            return exact

        wanted = (form_name or '').strip().casefold()
        for observation_form in ObservationForm.objects.order_by('-version', '-pk'):
            name = (observation_form.definition or {}).get('name')
            if isinstance(name, str) and name.strip().casefold() == wanted:
                return observation_form

        raise CommandError(
            f'Could not find ObservationForm with definition.name "{form_name}" in the '
            f'database or app files{f" for app \"{app.name}\"" if app else ""}.'
        )

    def _find_observation_form_in_app_files(self, app, form_name):
        wanted = (form_name or '').strip().casefold()
        candidates = []
        searched_roots = set()

        for app_state in ('review',):
            try:
                root = app.get_installed_app_path(app_state)
                if not root or not os.path.isdir(root) or os.path.realpath(root) in searched_roots:
                    continue
                searched_roots.add(os.path.realpath(root))
                features = app.get_features(app_state=app_state)
                generic_form_entries = ((features.get('GenericForm') or {}).get('list') or [])
            except FileNotFoundError:
                continue
            except (OSError, TypeError, ValueError) as exc:
                raise CommandError(
                    f'Could not inspect {app_state} app files for observation forms: {exc}'
                ) from exc

            for entry in generic_form_entries:
                relative_path = entry.get('path') if isinstance(entry, dict) else None
                if not relative_path:
                    continue
                form_path = os.path.realpath(
                    os.path.join(root, str(relative_path).lstrip('/'))
                )
                if os.path.commonpath((os.path.realpath(root), form_path)) != os.path.realpath(root):
                    raise CommandError(
                        f'Invalid observation form path outside app root: {relative_path}'
                    )
                if not os.path.isfile(form_path):
                    continue

                try:
                    with open(form_path, 'r', encoding='utf-8') as form_file:
                        definition = json.load(form_file)
                except (OSError, json.JSONDecodeError) as exc:
                    raise CommandError(
                        f'Could not read observation form from "{form_path}": {exc}'
                    ) from exc

                name = (definition or {}).get('name')
                if isinstance(name, str) and name.strip().casefold() == wanted:
                    if not definition.get('uuid') or definition.get('version') is None:
                        raise CommandError(
                            f'Observation form "{form_path}" is missing uuid or version.'
                        )
                    candidates.append((definition, form_path))

        if not candidates:
            return None, None

        try:
            definition, source_path = max(
                candidates,
                key=lambda candidate: (
                    int(candidate[0]['version']),
                    candidate[1],
                ),
            )
        except (TypeError, ValueError) as exc:
            raise CommandError(
                f'Observation form "{form_name}" has an invalid version in app files.'
            ) from exc
        return definition, source_path

    def _build_observation_form_field_map(self, observation_form):
        field_map = {
            'by_role': {},
            'by_label': {},
        }

        for field in observation_form.definition.get('fields', []):
            role = field.get('role')
            if role and role not in field_map['by_role']:
                field_map['by_role'][role] = field.get('uuid')

            label = ((field.get('definition') or {}).get('label') or '').strip().casefold()
            if label:
                field_map['by_label'][label] = field.get('uuid')

        return field_map

    def _find_observation_field_uuid(self, observation_field_map, role=None, labels=None):
        if role:
            role_uuid = observation_field_map['by_role'].get(role)
            if role_uuid:
                return role_uuid

        if labels:
            for label in labels:
                lookup = (label or '').strip().casefold()
                uuid = observation_field_map['by_label'].get(lookup)
                if uuid:
                    return uuid

        return None

    def _observation_form_field_allows_choice(
        self,
        observation_form,
        field_uuid,
        value,
    ):
        if observation_form is None or not field_uuid:
            return True

        field = next(
            (
                form_field
                for form_field in (observation_form.definition or {}).get('fields', [])
                if form_field.get('uuid') == field_uuid
            ),
            None,
        )
        if field is None:
            return True

        definition = field.get('definition') or {}
        choice_set = definition.get('choiceSet')
        if choice_set is not None:
            return value in ((choice_set.get('classes') or {}))

        choices = definition.get('choices')
        if choices is not None:
            return value in [choice[0] for choice in choices if len(choice) >= 1]

        return True

    def _build_dataset_data(self, legacy_observation, observation_form, observation_field_map, taxon_payload=None, object_classes_feature=None, morphotype_stats=None):
        data = {}

        taxon_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            role='taxonomicReference',
            labels=['Art', 'Taxon', 'Species'],
        )

        if taxon_field_uuid and taxon_payload:
            data[taxon_field_uuid] = taxon_payload

        temporal_payload = self._build_temporal_payload(legacy_observation.get('observation_date'))
        temporal_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            role='temporalReference',
            labels=['Datum', 'Zeitpunkt'],
        )
        if temporal_field_uuid and temporal_payload:
            data[temporal_field_uuid] = temporal_payload

        point_feature = self._build_point_feature(legacy_observation.get('point_geojson'))
        geographic_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            role='geographicReference',
            labels=['Ort', 'Punkt'],
        )
        if geographic_field_uuid and point_feature:
            data[geographic_field_uuid] = point_feature

        amount_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            labels=['Anzahl', 'Menge'],
        )
        if amount_field_uuid and legacy_observation.get('amount') is not None:
            data[amount_field_uuid] = int(legacy_observation['amount'])

        legacy_sciencename = (legacy_observation.get('species_sciencename') or '').strip()
        taxa_map_entry = TAXA_MAP.get(legacy_sciencename) or {}
        morphotype_scientific_name = taxa_map_entry.get('morphotype') or self._extract_morphotype(legacy_sciencename)

        morphotype_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            role='morphotype',
            labels=['Morphotype', 'Morphotyp'],
        )
        if not morphotype_field_uuid and observation_form is not None:
            morphotype_field_uuid = (observation_form.definition or {}).get('morphotypeField')
        if morphotype_field_uuid and morphotype_scientific_name is not None:
            if morphotype_stats is not None:
                morphotype_stats['with_morphotype'] += 1
            morphotype_obj = self._resolve_morphotype_instance(morphotype_scientific_name, object_classes_feature)
            if (
                morphotype_obj is not None
                and self._observation_form_field_allows_choice(
                    observation_form,
                    morphotype_field_uuid,
                    morphotype_obj.scientific_name,
                )
            ):
                data[morphotype_field_uuid] = morphotype_obj.scientific_name
                if morphotype_stats is not None:
                    morphotype_stats['resolved'] += 1
            elif morphotype_stats is not None:
                entry = morphotype_stats['unresolved'][morphotype_scientific_name]
                entry['count'] += 1
                determination_id = legacy_observation.get('determination_id')
                if determination_id is not None:
                    entry['determination_ids'].append(determination_id)

        object_class_scientific_name = taxa_map_entry.get('object_class')
        object_class_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            role='objectClass',
            labels=['Teil', 'Objektklasse', 'Object Class'],
        )
        if not object_class_field_uuid and observation_form is not None:
            object_class_field_uuid = (observation_form.definition or {}).get('objectClassField')
        if object_class_field_uuid and object_class_scientific_name is not None:
            object_class_obj = self._resolve_object_class_instance(
                object_class_scientific_name,
                object_classes_feature,
            )
            if (
                object_class_obj is not None
                and self._observation_form_field_allows_choice(
                    observation_form,
                    object_class_field_uuid,
                    object_class_obj.scientific_name,
                )
            ):
                data[object_class_field_uuid] = object_class_obj.scientific_name

        condition_value = self._legacy_condition_value(legacy_sciencename, morphotype_scientific_name)
        condition_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            labels=['Zustand'],
        )
        if condition_field_uuid and condition_value is not None:
            data[condition_field_uuid] = condition_value

        distance_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            labels=['Streckenlänge in Metern', 'Zurückgelegte Distanz', 'Strecke', 'Distanz'],
        )
        distance_value = self._legacy_distance_value(legacy_observation.get('distance'))
        if distance_field_uuid and distance_value is not None:
            data[distance_field_uuid] = distance_value

        comment_field_uuid = self._find_observation_field_uuid(
            observation_field_map,
            labels=['Kommentar'],
        )
        legacy_comment = self._build_legacy_comment(legacy_observation, taxon_payload)
        if comment_field_uuid and legacy_comment:
            data[comment_field_uuid] = legacy_comment

        allowed_field_uuids = {
            field.get('uuid')
            for field in ((observation_form.definition or {}).get('fields', []) if observation_form else [])
            if field.get('uuid')
        }
        if not allowed_field_uuids:
            return data
        return {
            field_uuid: value
            for field_uuid, value in data.items()
            if field_uuid in allowed_field_uuids
        }

    def _build_dataset_legacy_data(self, legacy_observation, taxon_payload):
        return {
            'source': 'beachexplorer',
            'provider': 'symfony',
            'determinationId': legacy_observation.get('determination_id'),
            'legacyUserId': legacy_observation.get('legacy_user_id'),
            'speciesId': legacy_observation.get('legacy_species_id'),
            'speciesSciencename': legacy_observation.get('species_sciencename'),
            'speciesMatched': bool(taxon_payload),
            'status': legacy_observation.get('legacy_status'),
            'type': legacy_observation.get('legacy_type'),
            'oldspeciesids': legacy_observation.get('oldspeciesids'),
            'address': legacy_observation.get('address'),
            'distance': legacy_observation.get('distance'),
            'comments': legacy_observation.get('legacy_comments'),
        }

    def _build_legacy_comment(self, legacy_observation, taxon_payload):
        legacy_comments = (legacy_observation.get('legacy_comments') or '').strip()
        if legacy_comments:
            return legacy_comments

        return None

    def _legacy_distance_value(self, distance):
        distance_values = {
            0: '0-10',
            1: '10-100',
            2: '100-1000',
            3: '1000+',
        }
        if distance is None:
            return None
        try:
            return distance_values[int(distance)]
        except (TypeError, ValueError):
            return None

    def _resolve_morphotype_instance(self, scientific_name, object_classes_feature=None):
        if not scientific_name:
            return None
        qs = ObjectClass.objects.filter(
            scientific_name=scientific_name,
            category=CATEGORY_MORPHOTYPE,
        )
        if object_classes_feature is not None:
            qs = qs.filter(object_classes=object_classes_feature)
        return qs.first()

    def _resolve_object_class_instance(self, scientific_name, object_classes_feature=None):
        if not scientific_name:
            return None
        qs = ObjectClass.objects.filter(
            scientific_name=scientific_name,
            category=CATEGORY_OBJECT_CLASS,
        )
        if object_classes_feature is not None:
            qs = qs.filter(object_classes=object_classes_feature)
        return qs.first()

    def _extract_morphotype(self, scientific_name):
        if not scientific_name:
            return None

        name = scientific_name.strip()
        mapped = TAXA_MAP.get(name) or {}
        if name in TAXA_MAP:
            return mapped.get('morphotype')

        lowered = name.casefold()

        parenthetical = _extract_parenthetical_suffix(name)
        if parenthetical and parenthetical in LEGACY_MORPHOTYPE_ALIASES:
            return LEGACY_MORPHOTYPE_ALIASES[parenthetical]

        last_token = _extract_last_token(name)
        if last_token and last_token in LEGACY_MORPHOTYPE_ALIASES:
            return LEGACY_MORPHOTYPE_ALIASES[last_token]

        if lowered in LEGACY_MORPHOTYPE_ALIASES:
            return LEGACY_MORPHOTYPE_ALIASES[lowered]

        for morphotype in sorted(LEGACY_MORPHOTYPES, key=len, reverse=True):
            if lowered.endswith(f'({morphotype})') or lowered.endswith(morphotype):
                return LEGACY_MORPHOTYPE_ALIASES[morphotype]

        return None

    def _legacy_condition_value(self, scientific_name, morphotype):
        mapped_taxon = TAXA_MAP.get(scientific_name) or {}
        mapped_state = mapped_taxon.get('state')
        if mapped_state is not None:
            return mapped_state

        if not morphotype:
            return None

        mapped = TAXA_MAP.get(morphotype) or {}
        return mapped.get('state') or mapped.get('Zustand')

    def _build_temporal_payload(self, legacy_date):
        if not legacy_date:
            return None

        dt = datetime.combine(legacy_date, time.min).replace(tzinfo=dt_timezone.utc)
        timestamp = int(dt.timestamp() * 1000)

        return {
            'cron': {
                'type': 'timestamp',
                'format': 'unixtime',
                'timestamp': timestamp,
                'timezoneOffset': 0,
            },
            'type': 'Temporal',
        }

    def _build_point_feature(self, point_geojson):
        if not point_geojson:
            return None

        geometry = point_geojson
        if isinstance(point_geojson, str):
            try:
                geometry = json.loads(point_geojson)
            except json.JSONDecodeError:
                return None

        if not isinstance(geometry, dict):
            return None

        coordinates = geometry.get('coordinates')
        swap_point_coordinates = getattr(self, '_swap_point_coordinates', True)
        if (
            swap_point_coordinates
            and isinstance(coordinates, list)
            and len(coordinates) >= 2
        ):
            coordinates = [coordinates[1], coordinates[0]]

        return {
            'type': 'Feature',
            'geometry': {
                'type': geometry.get('type'),
                'coordinates': coordinates,
                'crs': {
                    'type': 'name',
                    'properties': {
                        'name': 'EPSG:4326',
                    },
                },
            },
            'properties': {
                'accuracy': 1,
            },
        }

    def _find_local_user_from_legacy_user_id(self, legacy_user_id):
        if legacy_user_id is None:
            return None

        user = LocalcosmosUser.objects.filter(
            legacy_user_info__provider='symfony',
            legacy_user_info__symfony__id=legacy_user_id,
        ).first()
        if user:
            return user

        return LocalcosmosUser.objects.filter(
            legacy_user_info__provider='symfony',
            legacy_user_info__symfony__id=str(legacy_user_id),
        ).first()

    def _find_dataset_by_legacy_determination_id(self, app, determination_id):
        dataset = Dataset.objects.filter(
            app_uuid=app.uuid,
            legacy_data__source='beachexplorer',
            legacy_data__provider='symfony',
            legacy_data__determinationId=determination_id,
        ).first()
        if dataset:
            return dataset

        return Dataset.objects.filter(
            app_uuid=app.uuid,
            data__legacyImport__determinationId=determination_id,
        ).first()

    def _create_or_get_dataset(
        self,
        app,
        observation_form,
        user,
        dataset_data,
        dataset_legacy_data,
        legacy_observation,
        commit=False,
    ):
        legacy_determination_id = legacy_observation['determination_id']
        existing = self._find_dataset_by_legacy_determination_id(
            app=app,
            determination_id=legacy_determination_id,
        )

        if existing:
            if commit:
                existing.data = dataset_data
                existing.legacy_data = dataset_legacy_data
                existing.observation_form = observation_form
                if existing.user is None and user is not None:
                    existing.user = user
                existing.save()
            return existing, False

        if not commit:
            return None, True

        with transaction.atomic():
            dataset = Dataset(
                app_uuid=app.uuid,
                observation_form=observation_form,
                data=dataset_data,
                legacy_data=dataset_legacy_data,
                created_at=datetime.now(tz=dt_timezone.utc),
                client_id=self._build_legacy_client_id(legacy_observation),
                platform='legacy-import',
                user=None,
            )
            dataset.save()

            # Avoid triggering dataset-created points from Dataset.save() for migration data.
            if user is not None:
                Dataset.objects.filter(pk=dataset.pk).update(user=user)
                dataset.user = user

            return dataset, True

    def _create_user_points_for_observation(self, app, dataset, fallback_user, determination_points, commit=False):
        created_points = 0

        for legacy_point in determination_points:
            user = self._find_local_user_from_legacy_user_id(legacy_point.get('legacy_user_id'))
            if user is None:
                user = fallback_user

            if user is None:
                continue

            points = legacy_point.get('points')
            if points is None:
                continue

            description = legacy_point.get('description')
            awarded_for = AWARDED_FOR_MAPPING.get(description, description)

            already_exists = UserPoints.objects.filter(
                app=app,
                user=user,
                content_type__isnull=False,
                object_id=dataset.pk,
                points=points,
                awarded_for=awarded_for,
            ).exists()

            if already_exists:
                continue

            created_points += 1

            if commit:
                UserPoints.objects.award_user_points(
                    app=app,
                    user=user,
                    points=points,
                    awarded_for=awarded_for,
                    content_object=dataset,
                )

        return created_points

    def lookup_species_in_backbone_taxonomy(self, legacy_species_payload, object_classes=None):
        sciencename = (legacy_species_payload.get('sciencename') or '').strip()
        if not sciencename:
            return None

        # 1. Check TAXA_MAP first
        taxa_map_entry = TAXA_MAP.get(sciencename)

        if taxa_map_entry is not None:
            lookup_name = taxa_map_entry.get('new_taxon')
            if not lookup_name:
                self.stdout.write(
                    self.style.WARNING(
                        f'TAXA_MAP entry for "{sciencename}" has no new_taxon set, skipping.'
                    )
                )
                return None

            taxon = custom_tree_model.objects.filter(taxon_latname=lookup_name).first()
            if not taxon:
                self.stdout.write(
                    self.style.WARNING(
                        f'TAXA_MAP maps "{sciencename}" -> "{lookup_name}" '
                        'but that taxon was not found in taxonomy.sources.custom.'
                    )
                )
                return None

            # If the map specifies an object_class, verify it exists
            mapped_object_class = taxa_map_entry.get('object_class')
            if mapped_object_class is not None:
                oc_qs = ObjectClass.objects.filter(
                    scientific_name=mapped_object_class,
                    category=CATEGORY_OBJECT_CLASS,
                )
                if object_classes is not None:
                    oc_qs = oc_qs.filter(object_classes=object_classes)
                if not oc_qs.exists():
                    scope = f' in ObjectClasses "{object_classes}"' if object_classes else ''
                    self.stdout.write(
                        self.style.WARNING(
                            f'TAXA_MAP entry for "{sciencename}" references object_class '
                            f'"{mapped_object_class}" which was not found{scope}.'
                        )
                    )
                    return None

            return {
                'taxonSource': 'taxonomy.sources.custom',
                'taxonNuid': taxon.taxon_nuid,
                'taxonLatname': taxon.taxon_latname,
                'taxonAuthor': taxon.taxon_author,
                'nameUuid': str(taxon.name_uuid),
            }

        # 2. Not in TAXA_MAP — look up directly in taxonomy.sources.custom
        taxon = custom_tree_model.objects.filter(taxon_latname=sciencename).first()
        if taxon:
            return {
                'taxonSource': 'taxonomy.sources.custom',
                'taxonNuid': taxon.taxon_nuid,
                'taxonLatname': taxon.taxon_latname,
                'taxonAuthor': taxon.taxon_author,
                'nameUuid': str(taxon.name_uuid),
            }

        return None

    # --check-observation-form helpers

    def _run_check_observation_form(
        self,
        legacy_db_config,
        app,
        observation_form,
        observation_field_map,
        object_classes_feature,
        limit=None,
        only_legacy_user_id=None,
        image_root=None,
        image_base_url=None,
    ):
        observations = self._fetch_symfony_observations(
            legacy_db_config=legacy_db_config,
            limit=limit,
            only_legacy_user_id=only_legacy_user_id,
        )
        determination_ids = [row['determination_id'] for row in observations]
        images_by_determination = self._fetch_symfony_determination_images(
            legacy_db_config=legacy_db_config,
            determination_ids=determination_ids,
            image_root=image_root,
            image_base_url=image_base_url,
        )

        target_fields = {
            'Art': self._find_observation_field_uuid(
                observation_field_map, role='taxonomicReference', labels=['Art', 'Taxon', 'Species']
            ),
            'Ort': self._find_observation_field_uuid(
                observation_field_map, role='geographicReference', labels=['Ort', 'Punkt']
            ),
            'Datum': self._find_observation_field_uuid(
                observation_field_map, role='temporalReference', labels=['Datum', 'Zeitpunkt']
            ),
            'Anzahl': self._find_observation_field_uuid(
                observation_field_map, labels=['Anzahl', 'Menge']
            ),
            'Zustand': self._find_observation_field_uuid(
                observation_field_map, labels=['Zustand']
            ),
            'Morphotyp': self._find_observation_field_uuid(
                observation_field_map, role='morphotype', labels=['Morphotyp', 'Morphotype']
            ),
            'Teil': self._find_observation_field_uuid(
                observation_field_map, role='objectClass', labels=['Teil', 'Objektklasse', 'Object Class']
            ),
            'Fotos': self._find_observation_field_uuid(
                observation_field_map,
                labels=['Fotos', 'Foto', 'Photos', 'Photo', 'Images', 'Image', 'Bilder'],
            ),
            'Streckenlänge': self._find_observation_field_uuid(
                observation_field_map,
                labels=['Streckenlänge in Metern', 'Zurückgelegte Distanz', 'Strecke', 'Distanz'],
            ),
            'Kommentar': self._find_observation_field_uuid(
                observation_field_map, labels=['Kommentar']
            ),
        }

        missing_form_fields = [
            label for label, field_uuid in target_fields.items()
            if field_uuid is None
        ]

        fully_covered = 0
        not_fully_covered_ids = []
        coverage_failures = []
        missing_required_fields = defaultdict(set)
        coverage = defaultdict(lambda: {'available': 0, 'covered': 0})

        required_fields = {
            field.get('uuid'): ((field.get('definition') or {}).get('label') or field.get('uuid'))
            for field in observation_form.definition.get('fields', [])
            if (field.get('definition') or {}).get('required')
        }

        for legacy_observation in observations:
            determination_id = legacy_observation['determination_id']
            legacy_species_payload = {
                'legacy_species_id': legacy_observation.get('legacy_species_id'),
                'sciencename': legacy_observation.get('species_sciencename'),
            }
            taxon_payload = self.lookup_species_in_backbone_taxonomy(
                legacy_species_payload=legacy_species_payload,
                object_classes=object_classes_feature,
            )
            dataset_data = self._build_dataset_data(
                legacy_observation=legacy_observation,
                observation_form=observation_form,
                observation_field_map=observation_field_map,
                taxon_payload=taxon_payload,
                object_classes_feature=object_classes_feature,
            )

            observation_missing_required = False
            failed_fields = []
            for field_uuid, label in required_fields.items():
                if field_uuid not in dataset_data:
                    missing_required_fields[label].add(determination_id)
                    observation_missing_required = True
                    failed_fields.append(f'{label} (required, no mapped value)')

            available_covered = {
                'Art': (
                    bool(legacy_observation.get('species_sciencename')),
                    bool(dataset_data.get(target_fields['Art'])) if target_fields['Art'] else False,
                ),
                'Ort': (
                    bool(legacy_observation.get('point_geojson')),
                    bool(dataset_data.get(target_fields['Ort'])) if target_fields['Ort'] else False,
                ),
                'Datum': (
                    bool(legacy_observation.get('observation_date')),
                    bool(dataset_data.get(target_fields['Datum'])) if target_fields['Datum'] else False,
                ),
                'Anzahl': (
                    legacy_observation.get('amount') is not None,
                    bool(dataset_data.get(target_fields['Anzahl'])) if target_fields['Anzahl'] else False,
                ),
                'Zustand': (
                    self._legacy_condition_value(
                        legacy_observation.get('species_sciencename') or '',
                        self._extract_morphotype(legacy_observation.get('species_sciencename') or ''),
                    ) is not None,
                    bool(dataset_data.get(target_fields['Zustand'])) if target_fields['Zustand'] else False,
                ),
                'Morphotyp': (
                    self._extract_morphotype(legacy_observation.get('species_sciencename') or '') is not None,
                    bool(dataset_data.get(target_fields['Morphotyp'])) if target_fields['Morphotyp'] else False,
                ),
                'Teil': (
                    (TAXA_MAP.get(legacy_observation.get('species_sciencename') or '') or {}).get('object_class') is not None,
                    bool(dataset_data.get(target_fields['Teil'])) if target_fields['Teil'] else False,
                ),
                'Fotos': (
                    any(
                        image.get('found')
                        for image in images_by_determination.get(determination_id, [])
                    ),
                    bool(target_fields['Fotos']) and any(
                        image.get('found')
                        for image in images_by_determination.get(determination_id, [])
                    ),
                ),
                'Streckenlänge': (
                    self._legacy_distance_value(legacy_observation.get('distance')) is not None,
                    bool(dataset_data.get(target_fields['Streckenlänge'])) if target_fields['Streckenlänge'] else False,
                ),
                'Kommentar': (
                    bool((legacy_observation.get('legacy_comments') or '').strip()),
                    bool(target_fields['Kommentar']) and bool(dataset_data.get(target_fields['Kommentar'])),
                ),
            }

            observation_covered = not observation_missing_required
            for label, (available, covered) in available_covered.items():
                if available:
                    coverage[label]['available'] += 1
                    if covered:
                        coverage[label]['covered'] += 1
                    else:
                        observation_covered = False
                        failed_fields.append(f'{label} (legacy data available, no mapped value)')

            if observation_covered:
                fully_covered += 1
            else:
                not_fully_covered_ids.append(determination_id)
                coverage_failures.append({
                    'determination_id': determination_id,
                    'failed_fields': failed_fields,
                    'species': legacy_observation.get('species_sciencename'),
                    'morphotype': self._extract_morphotype(
                        legacy_observation.get('species_sciencename') or ''
                    ),
                    'distance': legacy_observation.get('distance'),
                    'comment': legacy_observation.get('legacy_comments'),
                    'image_count': len(images_by_determination.get(determination_id, [])),
                })

        self.stdout.write('')
        self.stdout.write('Observation form coverage:')
        self.stdout.write(f'  Legacy observations checked: {len(observations)}')
        self.stdout.write(f'  Fully covered: {fully_covered}')
        self.stdout.write(f'  Not fully covered: {len(not_fully_covered_ids)}')
        if not_fully_covered_ids:
            preview = ', '.join(str(pk) for pk in not_fully_covered_ids[:20])
            if len(not_fully_covered_ids) > 20:
                preview += ', ...'
            self.stdout.write(f'  Uncovered determination_ids: [{preview}]')

        if coverage_failures:
            self.stdout.write('')
            self.stdout.write(self.style.WARNING('Detailed coverage failures:'))
            for failure in coverage_failures:
                details = [
                    f'fields={", ".join(failure["failed_fields"])}',
                    f'species={failure["species"] or "NULL"}',
                ]
                if failure['morphotype'] is not None:
                    details.append(f'morphotype={failure["morphotype"]}')
                if failure['distance'] is not None:
                    details.append(f'distance={failure["distance"]}')
                if failure['comment']:
                    details.append(f'comment={json.dumps(failure["comment"], ensure_ascii=False)}')
                if failure['image_count']:
                    details.append(f'images={failure["image_count"]}')
                self.stdout.write(
                    f'  - determination_id={failure["determination_id"]}: '
                    + '; '.join(details)
                )

        if missing_form_fields:
            self.stdout.write(
                self.style.WARNING(
                    '  Form fields missing: ' + ', '.join(missing_form_fields)
                )
            )

        for label in ('Art', 'Ort', 'Datum', 'Anzahl', 'Zustand', 'Morphotyp', 'Teil', 'Fotos', 'Streckenlänge', 'Kommentar'):
            entry = coverage[label]
            if entry['available']:
                self.stdout.write(
                    f'  {label}: {entry["covered"]}/{entry["available"]} observations with available data covered'
                )

        if missing_required_fields:
            self.stdout.write('')
            self.stdout.write(self.style.WARNING('Required form fields missing data:'))
            for label, ids in sorted(missing_required_fields.items()):
                preview = ', '.join(str(pk) for pk in sorted(ids)[:20])
                if len(ids) > 20:
                    preview += ', ...'
                self.stdout.write(f'  - {label}: determination_ids=[{preview}]')

    # --check-taxa helpers

    def _run_check_taxa(self, legacy_db_config, object_classes_feature, limit=None, only_legacy_user_id=None):
        sciencenames = self._fetch_unique_sciencenames(
            legacy_db_config=legacy_db_config,
            limit=limit,
            only_legacy_user_id=only_legacy_user_id,
        )

        self.stdout.write(f'Checking {len(sciencenames)} unique sciencenames...')
        self.stdout.write('')

        ok = []
        failed = []

        for sciencename in sciencenames:
            result = self._check_single_taxon(sciencename, object_classes_feature)
            if result['status'] == 'OK':
                ok.append(result)
            else:
                failed.append(result)

        for result in ok:
            self.stdout.write(
                self.style.SUCCESS(f"  OK    {result['sciencename']:<55} {result['detail']}")
            )

        if failed:
            self.stdout.write('')
            self.stdout.write('status;sciencename;new_taxon;detail')
            for result in failed:
                self.stdout.write(
                    self.style.ERROR(f"FAIL;{result['sciencename']};{result.get('new_taxon', '')};{result['detail']}")
                )

        all_results = ok + failed
        oc_ok    = sum(1 for r in all_results if r.get('object_class_status') == 'ok')
        oc_fail  = sum(1 for r in all_results if r.get('object_class_status') == 'fail')
        oc_unset = sum(1 for r in all_results if r.get('object_class_status') == 'not_set')
        mt_ok    = sum(1 for r in all_results if r.get('morphotype_status') == 'ok')
        mt_fail  = sum(1 for r in all_results if r.get('morphotype_status') == 'fail')
        mt_unset = sum(1 for r in all_results if r.get('morphotype_status') == 'not_set')

        self.stdout.write('')
        self.stdout.write(
            f'Summary: {len(ok)} OK, {len(failed)} failed '
            f'out of {len(sciencenames)} unique sciencenames.'
        )
        self.stdout.write(
            f'  Object class: {oc_ok} OK, {oc_fail} failed, {oc_unset} not set'
        )
        self.stdout.write(
            f'  Morphotype:   {mt_ok} OK, {mt_fail} failed, {mt_unset} not set'
        )

    def _check_single_taxon(self, sciencename, object_classes_feature=None):
        sciencename = (sciencename or '').strip()
        if not sciencename:
            return {
                'status': 'FAIL',
                'sciencename': '(empty)',
                'new_taxon': '',
                'detail': 'empty sciencename',
                'object_class_status': 'not_set',
                'morphotype_status': 'not_set',
            }

        taxa_map_entry = TAXA_MAP.get(sciencename)

        if taxa_map_entry is not None:
            lookup_name = taxa_map_entry.get('new_taxon')
            if not lookup_name:
                return {
                    'status': 'FAIL',
                    'sciencename': sciencename,
                    'new_taxon': '',
                    'detail': 'TAXA_MAP entry has no new_taxon set',
                    'object_class_status': 'not_set',
                    'morphotype_status': 'not_set',
                }

            taxon = custom_tree_model.objects.filter(taxon_latname=lookup_name).first()
            if not taxon:
                return {
                    'status': 'FAIL',
                    'sciencename': sciencename,
                    'new_taxon': lookup_name,
                    'detail': f'TAXA_MAP -> "{lookup_name}": taxon not found in taxonomy.sources.custom',
                    'object_class_status': 'not_set',
                    'morphotype_status': 'not_set',
                }

            mapped_object_class = taxa_map_entry.get('object_class')
            mapped_morphotype = taxa_map_entry.get('morphotype')

            issues = []
            object_class_status = 'not_set'
            morphotype_status = 'not_set'

            # --- object_class check ---
            if mapped_object_class == OBJECT_CLASS_UNKNOWN:
                object_class_status = 'fail'
                issues.append(
                    f'TAXA_MAP -> "{lookup_name}": '
                    'object_class is OBJECT_CLASS_UNKNOWN (placeholder) — needs to be set'
                )
            elif mapped_object_class is not None:
                if mapped_object_class not in OBJECT_CLASS_NAMES:
                    object_class_status = 'fail'
                    issues.append(
                        f'TAXA_MAP -> "{lookup_name}": '
                        f'object_class "{mapped_object_class}" not in OBJECT_CLASS_NAMES'
                    )
                else:
                    mapped_object_class_de = taxa_map_entry.get('object_class_de')
                    if mapped_object_class_de is not None:
                        expected_de = OBJECT_CLASS_NAMES[mapped_object_class]['name']
                        if mapped_object_class_de != expected_de:
                            object_class_status = 'fail'
                            issues.append(
                                f'TAXA_MAP -> "{lookup_name}": '
                                f'object_class_de "{mapped_object_class_de}" does not match '
                                f'OBJECT_CLASS_NAMES["{mapped_object_class}"] = "{expected_de}"'
                            )

                    if object_class_status != 'fail':
                        oc_qs = ObjectClass.objects.filter(
                            scientific_name=mapped_object_class,
                            category=CATEGORY_OBJECT_CLASS,
                        )
                        if object_classes_feature is not None:
                            oc_qs = oc_qs.filter(object_classes=object_classes_feature)
                        if oc_qs.exists():
                            object_class_status = 'ok'
                        else:
                            object_class_status = 'fail'
                            scope = f' in "{object_classes_feature}"' if object_classes_feature else ''
                            issues.append(
                                f'TAXA_MAP -> "{lookup_name}": '
                                f'object_class "{mapped_object_class}" not found{scope}'
                            )

            # --- morphotype check ---
            if mapped_morphotype is not None:
                if mapped_morphotype not in MORPHOTYPE_NAMES:
                    morphotype_status = 'fail'
                    issues.append(
                        f'TAXA_MAP -> "{lookup_name}": '
                        f'morphotype "{mapped_morphotype}" not in MORPHOTYPE_NAMES'
                    )
                else:
                    morphotype_qs = ObjectClass.objects.filter(
                        scientific_name=mapped_morphotype,
                        category=CATEGORY_MORPHOTYPE,
                    )
                    if object_classes_feature is not None:
                        morphotype_qs = morphotype_qs.filter(object_classes=object_classes_feature)
                    if morphotype_qs.exists():
                        morphotype_status = 'ok'
                    else:
                        morphotype_status = 'fail'
                        scope = f' in "{object_classes_feature}"' if object_classes_feature else ''
                        issues.append(
                            f'TAXA_MAP -> "{lookup_name}": '
                            f'morphotype "{mapped_morphotype}" not found{scope}'
                        )

            if issues:
                return {
                    'status': 'FAIL',
                    'sciencename': sciencename,
                    'new_taxon': lookup_name,
                    'detail': '; '.join(issues),
                    'object_class_status': object_class_status,
                    'object_class_name': mapped_object_class,
                    'morphotype_status': morphotype_status,
                    'morphotype_name': mapped_morphotype,
                }

            detail_parts = [f'TAXA_MAP -> "{lookup_name}"']
            if mapped_object_class:
                detail_parts.append(f'object_class: {mapped_object_class} OK')
            if mapped_morphotype:
                detail_parts.append(f'morphotype: {mapped_morphotype} OK')

            return {
                'status': 'OK',
                'sciencename': sciencename,
                'new_taxon': lookup_name,
                'detail': ' | '.join(detail_parts),
                'object_class_status': object_class_status,
                'object_class_name': mapped_object_class,
                'morphotype_status': morphotype_status,
                'morphotype_name': mapped_morphotype,
            }

        # Not in TAXA_MAP — direct lookup in taxonomy.sources.custom
        taxon = custom_tree_model.objects.filter(taxon_latname=sciencename).first()
        if taxon:
            morphotype_name = self._extract_morphotype(sciencename)
            morphotype_status = 'not_set'
            if morphotype_name:
                morphotype_qs = ObjectClass.objects.filter(
                    scientific_name=morphotype_name,
                    category=CATEGORY_MORPHOTYPE,
                )
                if object_classes_feature is not None:
                    morphotype_qs = morphotype_qs.filter(object_classes=object_classes_feature)
                morphotype_status = 'ok' if morphotype_qs.exists() else 'fail'

            detail = 'direct lookup in taxonomy.sources.custom'
            if morphotype_status == 'ok':
                detail += f' | morphotype: {morphotype_name} OK'
            elif morphotype_status == 'fail':
                detail += f' | morphotype: {morphotype_name} NOT FOUND in ObjectClass'

            return {
                'status': 'FAIL' if morphotype_status == 'fail' else 'OK',
                'sciencename': sciencename,
                'new_taxon': sciencename,
                'detail': detail,
                'object_class_status': 'not_set',
                'morphotype_status': morphotype_status,
                'morphotype_name': morphotype_name,
            }

        return {
            'status': 'FAIL',
            'sciencename': sciencename,
            'new_taxon': '',
            'detail': 'not in TAXA_MAP and not found in taxonomy.sources.custom',
            'object_class_status': 'not_set',
            'morphotype_status': 'not_set',
        }

    def _fetch_unique_sciencenames(self, legacy_db_config, limit=None, only_legacy_user_id=None):
        where_clauses = ['d.deletedat IS NULL', 's.sciencename IS NOT NULL']
        params = []

        if only_legacy_user_id is not None:
            where_clauses.append('d.user_id = %s')
            params.append(only_legacy_user_id)

        where_sql = ' AND '.join(where_clauses)

        sql = (
            'SELECT DISTINCT s.sciencename '
            'FROM be_determination d '
            'LEFT JOIN be_species s ON s.id = d.species_id '
            f'WHERE {where_sql} '
            'ORDER BY s.sciencename ASC'
        )

        if limit is not None:
            sql += ' LIMIT %s'
            params.append(limit)

        try:
            with self._connect_legacy_db(legacy_db_config) as legacy_connection:
                with legacy_connection.cursor() as cursor:
                    cursor.execute(sql, params)
                    return [row[0] for row in cursor.fetchall()]
        except Exception as exc:
            raise CommandError(
                f'Could not read distinct sciencenames from legacy DB: {exc}.'
            ) from exc

    def _fetch_symfony_users_by_ids(self, legacy_db_config, legacy_user_ids):
        if not legacy_user_ids:
            return {}

        placeholders = ', '.join(['%s'] * len(legacy_user_ids))
        sql = (
            'SELECT id, username, email '
            'FROM pd_user '
            f'WHERE id IN ({placeholders})'
        )

        try:
            with self._connect_legacy_db(legacy_db_config) as legacy_connection:
                with legacy_connection.cursor() as cursor:
                    sorted_ids = sorted(legacy_user_ids)
                    cursor.execute(sql, sorted_ids)
                    columns = [col[0] for col in cursor.description]
                    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
                    return {row['id']: row for row in rows if row.get('id') is not None}
        except Exception as exc:
            raise CommandError(
                'Could not read pd_user from legacy DB while checking observation users: '
                f'{exc}.'
            ) from exc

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


    def _fetch_symfony_observations(self, legacy_db_config, limit=None, only_legacy_user_id=None):
        where_clauses = ['d.deletedat IS NULL']
        params = []

        if only_legacy_user_id is not None:
            where_clauses.append('d.user_id = %s')
            params.append(only_legacy_user_id)

        where_sql = ' AND '.join(where_clauses)

        image_priority_ordering = (
            'CASE WHEN EXISTS ('
            'SELECT 1 '
            'FROM be_determination_image di '
            'JOIN pd_file pf ON pf.id = di.image_id '
            'WHERE di.determination_id = d.id '
            'AND pf.deletedat IS NULL'
            ') THEN 0 ELSE 1 END, '
            'd.id ASC'
        )

        sql = (
            'SELECT '
            'd.id AS determination_id, '
            'd.user_id AS legacy_user_id, '
            'd.deletedby AS legacy_deletedby, '
            'u.username AS legacy_username, '
            'u.firstname AS legacy_firstname, '
            'u.lastname AS legacy_lastname, '
            'd.species_id AS legacy_species_id, '
            'd.amount, '
            'd.date AS observation_date, '
            'd.status AS legacy_status, '
            'd.type AS legacy_type, '
            'd.oldspeciesids, '
            'd.address, '
            'd.distance, '
            "(SELECT STRING_AGG(dc.content, E'\\n' ORDER BY dc.createdat ASC, dc.id ASC) "
            'FROM be_determination_comment dc '
            'WHERE dc.determination_id = d.id AND dc.deletedat IS NULL) AS legacy_comments, '
            'ST_AsGeoJSON(d.point::geometry) AS point_geojson, '
            's.sciencename AS species_sciencename '
            'FROM be_determination d '
            'LEFT JOIN be_species s ON s.id = d.species_id '
            'LEFT JOIN pd_user u ON u.id = d.user_id '
            f'WHERE {where_sql} '
        )

        if limit is not None:
            sql += f' ORDER BY {image_priority_ordering}'
            sql += ' LIMIT %s'
            params.append(limit)
        else:
            sql += ' ORDER BY d.id ASC'

        try:
            with self._connect_legacy_db(legacy_db_config) as legacy_connection:
                with legacy_connection.cursor() as cursor:
                    cursor.execute(sql, params)
                    columns = [col[0] for col in cursor.description]
                    return [dict(zip(columns, row)) for row in cursor.fetchall()]
        except Exception as exc:
            raise CommandError(
                'Could not read be_determination/be_species from legacy DB: '
                f"{exc}. If running in Docker Compose, use the legacy DB service name as --legacy-host."
            ) from exc

    def _fetch_symfony_determination_points(self, legacy_db_config, determination_ids):
        if not determination_ids:
            return defaultdict(list)

        placeholders = ', '.join(['%s'] * len(determination_ids))
        sql = (
            'SELECT '
            'id AS legacy_point_id, '
            'determination_id, '
            'user_id AS legacy_user_id, '
            'points, '
            'description '
            'FROM be_determination_point '
            f'WHERE determination_id IN ({placeholders}) '
            'ORDER BY id ASC'
        )

        grouped = defaultdict(list)

        try:
            with self._connect_legacy_db(legacy_db_config) as legacy_connection:
                with legacy_connection.cursor() as cursor:
                    cursor.execute(sql, determination_ids)
                    columns = [col[0] for col in cursor.description]
                    for row in cursor.fetchall():
                        payload = dict(zip(columns, row))
                        grouped[payload['determination_id']].append(payload)
        except Exception as exc:
            raise CommandError(
                'Could not read be_determination_point from legacy DB: '
                f"{exc}."
            ) from exc

        return grouped

    def _fetch_symfony_determination_images(
        self,
        legacy_db_config,
        determination_ids,
        image_root=None,
        image_base_url=None,
    ):
        if not determination_ids:
            return defaultdict(list)

        grouped = defaultdict(list)

        try:
            with self._connect_legacy_db(legacy_db_config) as legacy_connection:
                placeholders = ', '.join(['%s'] * len(determination_ids))
                with legacy_connection.cursor() as cursor:
                    cursor.execute(
                        (
                            'SELECT di.determination_id, di.image_id, '
                            'pf.filename, pf.filesize '
                            'FROM be_determination_image di '
                            'JOIN pd_file pf ON pf.id = di.image_id '
                            f'WHERE di.determination_id IN ({placeholders}) '
                            'AND pf.deletedat IS NULL '
                            'ORDER BY di.determination_id, di.image_id'
                        ),
                        determination_ids,
                    )
                    columns = [col[0] for col in cursor.description]
                    for row in cursor.fetchall():
                        payload = dict(zip(columns, row))
                        determination_id = payload['determination_id']
                        path = payload.get('filename')
                        size = self._parse_legacy_file_size(payload.get('filesize'))
                        found = bool(path)

                        if path:
                            resolved_size, resolved_found = self._resolve_legacy_image_size(
                                path=str(path),
                                image_root=image_root,
                                image_base_url=image_base_url,
                                fallback_size=size,
                            )
                            if resolved_size is not None:
                                size = resolved_size
                            found = resolved_found
                        image_record = {
                            'data': None,
                            'path': path,
                            'filename': os.path.basename(str(path)) if path else None,
                            'size': int(size) if size is not None else None,
                            'found': found,
                            'image_id': payload.get('image_id'),
                        }
                        grouped[determination_id].append(image_record)
                        self._report_image_progress(image_record)

                with legacy_connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT table_name
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND column_name = 'determination_id'
                        GROUP BY table_name
                        ORDER BY table_name
                        """
                    )
                    candidate_tables = [row[0] for row in cursor.fetchall()]

                image_tables = [
                    table_name for table_name in candidate_tables
                    if any(part in table_name.lower() for part in (
                        'image', 'photo', 'picture', 'media', 'attachment', 'upload',
                        'file', 'foto',
                    ))
                ]
                if not image_tables:
                    image_tables = candidate_tables

                placeholders = ', '.join(['%s'] * len(determination_ids))

                for table_name in image_tables:
                    with legacy_connection.cursor() as cursor:
                        cursor.execute(
                            """
                            SELECT column_name
                            FROM information_schema.columns
                            WHERE table_schema = 'public'
                              AND table_name = %s
                            ORDER BY ordinal_position
                            """,
                            [table_name],
                        )
                        columns = [row[0] for row in cursor.fetchall()]

                        binary_column = next(
                            (
                                column for column in columns
                                if column.lower() in (
                                    'data', 'binarydata', 'binary_data', 'bytes',
                                    'content', 'image', 'image_data', 'photo',
                                )
                            ),
                            None,
                        )
                        size_column = next(
                            (
                                column for column in columns
                                if column.lower() in (
                                    'filesize', 'file_size', 'size', 'bytesize',
                                    'byte_size', 'length',
                                )
                            ),
                            None,
                        )
                        path_column = next(
                            (
                                column for column in columns
                                if column.lower() in (
                                    'path', 'filepath', 'file_path', 'filename',
                                    'file_name', 'name', 'url', 'image_url',
                                    'imagepath', 'image_path',
                                )
                            ),
                            None,
                        )

                        if not (binary_column or path_column or size_column):
                            continue

                        quoted_table = '"' + table_name.replace('"', '""') + '"'
                        cursor.execute(
                            f'SELECT * FROM {quoted_table} '
                            f'WHERE determination_id IN ({placeholders})',
                            determination_ids,
                        )
                        result_columns = [col[0] for col in cursor.description]

                        for row in cursor.fetchall():
                            payload = dict(zip(result_columns, row))
                            determination_id = payload.get('determination_id')

                            data = payload.get(binary_column) if binary_column else None
                            size = payload.get(size_column) if size_column else None
                            path = payload.get(path_column) if path_column else None
                            found = False

                            if size is None and isinstance(data, (bytes, bytearray, memoryview)):
                                size = len(data)
                            elif size is None and isinstance(data, str):
                                size = len(data.encode('utf-8'))

                            if isinstance(data, (bytes, bytearray, memoryview)):
                                found = len(data) > 0
                            elif isinstance(data, str):
                                found = bool(data)

                            if path:
                                size, found = self._resolve_legacy_image_size(
                                    path=str(path),
                                    image_root=image_root,
                                    image_base_url=image_base_url,
                                    fallback_size=size,
                                )

                            grouped[determination_id].append({
                                'data': data,
                                'path': path,
                                'filename': os.path.basename(str(path)) if path else None,
                                'size': int(size) if size is not None else None,
                                'found': found,
                            })
        except Exception as exc:
            raise CommandError(
                'Could not inspect legacy image records: '
                f"{exc}. Use --legacy-image-root or --legacy-image-base-url "
                'for path-based image storage.'
            ) from exc

        return grouped

    def _parse_legacy_file_size(self, value):
        if value is None:
            return None

        text = str(value).strip().replace(',', '')
        if not text:
            return None

        match = re.match(r'^([0-9]+(?:\.[0-9]+)?)(?:\s*([KMGT]?B|[KMGT])?)$', text, re.I)
        if not match:
            try:
                return int(text)
            except (TypeError, ValueError):
                return None

        number = float(match.group(1))
        unit = (match.group(2) or 'B').upper()
        multipliers = {
            'B': 1,
            'K': 1024,
            'KB': 1024,
            'M': 1024 ** 2,
            'MB': 1024 ** 2,
            'G': 1024 ** 3,
            'GB': 1024 ** 3,
            'T': 1024 ** 4,
            'TB': 1024 ** 4,
        }
        return int(number * multipliers.get(unit, 1))

    def _has_legacy_image_links(self, legacy_images):
        return bool(legacy_images)

    def _report_image_progress(self, image_record):
        progress = getattr(self, '_count_image_sizes_progress', None)
        if progress is None:
            return

        progress['checked'] += 1
        if image_record.get('found'):
            progress['found'] += 1
            size = image_record.get('size')
            if size is not None:
                progress['known_bytes'] += int(size)
        else:
            progress['not_found'] += 1

        if progress['checked'] % 10 == 0:
            self.stdout.write(
                f"Checked {progress['checked']} images: "
                f"{progress['found']} found, {progress['not_found']} not found, "
                f"known size {progress['known_bytes']} bytes "
                f"({self._format_bytes(progress['known_bytes'])})"
            )

    def _resolve_legacy_image_size(
        self,
        path,
        image_root=None,
        image_base_url=None,
        fallback_size=None,
    ):
        if image_root:
            local_path = os.path.join(image_root, path.lstrip('/'))
            if os.path.isfile(local_path):
                return os.path.getsize(local_path), True

        if image_base_url:
            url = urljoin(image_base_url.rstrip('/') + '/', path.lstrip('/'))
            try:
                request = Request(url, method='HEAD')
                with urlopen(request, timeout=15) as response:
                    content_length = response.headers.get('Content-Length')
                    if content_length is not None:
                        return int(content_length), True
                    return None, True
            except HTTPError as exc:
                if exc.code in (405, 501):
                    # HEAD is intentionally the only network operation in image evaluation.
                    return fallback_size, False
                return None, False
            except (URLError, ValueError, OSError):
                return None, False

        return None, False

    def _import_legacy_image(self, dataset, field_uuid, legacy_image):
        data = legacy_image.get('data')
        filename = legacy_image.get('filename') or 'legacy-image.jpg'

        if isinstance(data, memoryview):
            data = data.tobytes()
        if isinstance(data, bytearray):
            data = bytes(data)
        if isinstance(data, str):
            data = data.encode('utf-8')

        if not isinstance(data, bytes):
            path = legacy_image.get('path')
            if not path:
                return False

            local_path = getattr(self, '_legacy_image_root', None)
            if local_path:
                candidate = os.path.join(local_path, str(path).lstrip('/'))
                if os.path.isfile(candidate):
                    with open(candidate, 'rb') as image_file:
                        data = image_file.read()

        if not isinstance(data, bytes):
            image_base_url = getattr(self, '_legacy_image_base_url', None)
            path = legacy_image.get('path')
            if image_base_url and path:
                url = urljoin(image_base_url.rstrip('/') + '/', str(path).lstrip('/'))
                try:
                    with urlopen(url, timeout=30) as response:
                        data = response.read()
                        filename = filename or os.path.basename(url)
                except (URLError, HTTPError, OSError):
                    return False

        if not isinstance(data, bytes) or not data:
            return False

        dataset_image = DatasetImages(
            dataset=dataset,
            field_uuid=field_uuid,
        )
        dataset_image.image.save(filename, ContentFile(data), save=True)
        return True
