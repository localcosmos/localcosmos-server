from django.test import TestCase
from django.contrib.auth import get_user_model

from localcosmos_server.tests.mixins import (WithObservationForm, WithApp, WithUser)

from io import StringIO
import json
import os
import tempfile
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError

from django.core.management import call_command
from django.core.management.base import CommandError

from localcosmos_server.datasets.models import ObservationForm, Dataset

from localcosmos_server.models import App

from localcosmos_server.management.commands.create_test_datasets import DATASET_COUNT
from localcosmos_server.management.commands.import_symfony_users import Command as ImportSymfonyUsersCommand
from localcosmos_server.management.commands.import_beachexplorer_observations import (
    Command as ImportBeachExplorerObservationsCommand,
)


class TestImportBeachExplorerObservationHelpers(TestCase):

    def setUp(self):
        self.cmd = ImportBeachExplorerObservationsCommand()
        self.cmd.stdout = StringIO()
        self.cmd._swap_point_coordinates = True

    def test_object_class_and_morphotype_data_use_scientific_names(self):
        field_map = {
            'by_role': {
                'morphotype': 'morphotype-field',
                'objectClass': 'object-class-field',
            },
            'by_label': {},
        }
        legacy_observation = {
            'species_sciencename': 'Legacy species',
            'observation_date': None,
            'point_geojson': None,
        }

        morphotype = MagicMock(scientific_name='pila marina')
        object_class = MagicMock(scientific_name='fragmentum')

        with patch(
            'localcosmos_server.management.commands.import_beachexplorer_observations.TAXA_MAP',
            {
                'Legacy species': {
                    'morphotype': 'pila marina',
                    'object_class': 'fragmentum',
                },
            },
        ), patch.object(
            self.cmd,
            '_resolve_morphotype_instance',
            return_value=morphotype,
        ), patch.object(
            self.cmd,
            '_resolve_object_class_instance',
            return_value=object_class,
        ):
            data = self.cmd._build_dataset_data(
                legacy_observation=legacy_observation,
                observation_form=None,
                observation_field_map=field_map,
            )

        self.assertEqual(data['morphotype-field'], 'pila marina')
        self.assertEqual(data['object-class-field'], 'fragmentum')

    def test_build_dataset_data_uses_form_level_morphotype_and_object_class_fields(self):
        field_map = {
            'by_role': {},
            'by_label': {},
        }
        legacy_observation = {
            'species_sciencename': 'Legacy species',
            'observation_date': None,
            'point_geojson': None,
        }
        observation_form = MagicMock()
        observation_form.definition = {
            'morphotypeField': 'morphotype-field',
            'objectClassField': 'object-class-field',
            'fields': [
                {'uuid': 'morphotype-field'},
                {'uuid': 'object-class-field'},
            ],
        }

        morphotype = MagicMock(scientific_name='pila marina')
        object_class = MagicMock(scientific_name='fragmentum')

        with patch(
            'localcosmos_server.management.commands.import_beachexplorer_observations.TAXA_MAP',
            {
                'Legacy species': {
                    'morphotype': 'pila marina',
                    'object_class': 'fragmentum',
                },
            },
        ), patch.object(
            self.cmd,
            '_resolve_morphotype_instance',
            return_value=morphotype,
        ), patch.object(
            self.cmd,
            '_resolve_object_class_instance',
            return_value=object_class,
        ):
            data = self.cmd._build_dataset_data(
                legacy_observation=legacy_observation,
                observation_form=observation_form,
                observation_field_map=field_map,
            )

        self.assertEqual(data['morphotype-field'], 'pila marina')
        self.assertEqual(data['object-class-field'], 'fragmentum')

    def test_build_dataset_data_rejects_values_missing_from_embedded_choice_sets(self):
        field_map = {
            'by_role': {
                'morphotype': 'morphotype-field',
                'objectClass': 'object-class-field',
            },
            'by_label': {},
        }
        legacy_observation = {
            'species_sciencename': 'Legacy species',
            'observation_date': None,
            'point_geojson': None,
        }
        observation_form = MagicMock()
        observation_form.definition = {
            'fields': [
                {
                    'uuid': 'morphotype-field',
                    'definition': {
                        'choiceSet': {
                            'universalClasses': [],
                            'classes': {},
                            'taxonMap': {},
                        },
                    },
                },
                {
                    'uuid': 'object-class-field',
                    'definition': {
                        'choices': [
                            ['', '-------'],
                            ['different object class', 'Different object class'],
                        ],
                    },
                },
            ],
        }

        with patch(
            'localcosmos_server.management.commands.import_beachexplorer_observations.TAXA_MAP',
            {
                'Legacy species': {
                    'morphotype': 'pila marina',
                    'object_class': 'fragmentum',
                },
            },
        ), patch.object(
            self.cmd,
            '_resolve_morphotype_instance',
            return_value=MagicMock(scientific_name='pila marina'),
        ), patch.object(
            self.cmd,
            '_resolve_object_class_instance',
            return_value=MagicMock(scientific_name='fragmentum'),
        ):
            data = self.cmd._build_dataset_data(
                legacy_observation=legacy_observation,
                observation_form=observation_form,
                observation_field_map=field_map,
            )

        self.assertNotIn('morphotype-field', data)
        self.assertNotIn('object-class-field', data)

    def test_format_bytes(self):
        self.assertEqual(self.cmd._format_bytes(512), '512 B')
        self.assertEqual(self.cmd._format_bytes(1536), '1.50 KB')
        self.assertEqual(self.cmd._format_bytes(1048576), '1.00 MB')

    def test_format_legacy_user_reference(self):
        reference = self.cmd._format_legacy_user_reference({
            'legacy_user_id': 14,
            'legacy_username': 'admin',
            'legacy_firstname': 'Sys',
            'legacy_lastname': 'Admin',
        })
        self.assertEqual(
            reference,
            'legacy_user_id=14; username=admin, name=Sys Admin',
        )

    def test_build_legacy_client_id_prefers_legacy_user_id(self):
        client_id = self.cmd._build_legacy_client_id({
            'determination_id': 386,
            'legacy_user_id': 14,
            'legacy_deletedby': 'admin',
        })
        self.assertEqual(client_id, 'legacy-symfony-user-14')

    def test_build_legacy_client_id_uses_determination_when_no_user(self):
        client_id = self.cmd._build_legacy_client_id({
            'determination_id': 386,
            'legacy_user_id': None,
            'legacy_deletedby': None,
        })
        self.assertEqual(client_id, 'legacy-determination-386')

    def test_import_missing_images_requires_commit(self):
        with self.assertRaises(CommandError):
            self.cmd.handle(
                commit=False,
                dry_run=False,
                limit=None,
                only_legacy_user_id=None,
                check_taxa=False,
                check_observation_form=False,
                check_observation_users=False,
                count_image_sizes=False,
                import_missing_images=True,
                app_name='BeachExplorer',
                observation_form_name='Fundmeldung',
                legacy_host='localhost',
                legacy_port=5432,
                legacy_name='legacy',
                legacy_user='postgres',
                legacy_password='postgres',
                legacy_sslmode=None,
                legacy_image_root=None,
                legacy_image_base_url='https://balticexplorer.org/legacy-images/',
            )

    def test_import_missing_images_requires_image_source(self):
        with self.assertRaises(CommandError):
            self.cmd.handle(
                commit=True,
                dry_run=False,
                limit=None,
                only_legacy_user_id=None,
                check_taxa=False,
                check_observation_form=False,
                check_observation_users=False,
                count_image_sizes=False,
                import_missing_images=True,
                app_name='BeachExplorer',
                observation_form_name='Fundmeldung',
                legacy_host='localhost',
                legacy_port=5432,
                legacy_name='legacy',
                legacy_user='postgres',
                legacy_password='postgres',
                legacy_sslmode=None,
                legacy_image_root=None,
                legacy_image_base_url=None,
            )

    def test_legacy_distance_values_match_observation_form_choices(self):
        self.assertEqual(self.cmd._legacy_distance_value(0), '0-10')
        self.assertEqual(self.cmd._legacy_distance_value(1), '10-100')
        self.assertEqual(self.cmd._legacy_distance_value(2), '100-1000')
        self.assertEqual(self.cmd._legacy_distance_value(3), '1000+')
        self.assertIsNone(self.cmd._legacy_distance_value(None))

    def test_build_legacy_comment_uses_legacy_comments(self):
        comment = self.cmd._build_legacy_comment(
            {
                'determination_id': 123,
                'legacy_comments': 'First comment\nSecond comment',
            },
            taxon_payload={'scientific_name': 'Test species'},
        )
        self.assertEqual(comment, 'First comment\nSecond comment')

    def test_build_legacy_comment_returns_none_without_legacy_comments(self):
        comment = self.cmd._build_legacy_comment(
            {
                'determination_id': 123,
                'legacy_comments': None,
                'species_sciencename': 'Test species',
            },
            taxon_payload=None,
        )
        self.assertIsNone(comment)

    def test_build_dataset_data_strips_non_form_keys(self):
        observation_form = MagicMock()
        observation_form.definition = {
            'fields': [
                {'uuid': 'taxon-field'},
                {'uuid': 'date-field'},
            ]
        }
        field_map = {
            'by_role': {
                'taxonomicReference': 'taxon-field',
                'temporalReference': 'date-field',
            },
            'by_label': {},
        }
        legacy_observation = {
            'species_sciencename': 'Legacy species',
            'observation_date': None,
            'point_geojson': None,
        }

        data = self.cmd._build_dataset_data(
            legacy_observation=legacy_observation,
            observation_form=observation_form,
            observation_field_map=field_map,
            taxon_payload={
                'taxonSource': 'taxonomy.sources.custom',
                'taxonNuid': '001',
                'taxonLatname': 'Legacy species',
                'nameUuid': 'uuid',
            },
        )

        self.assertIn('taxon-field', data)
        self.assertNotIn('legacyImport', data)

    def test_build_dataset_legacy_data(self):
        legacy_observation = {
            'determination_id': 123,
            'legacy_user_id': 5,
            'legacy_species_id': 7,
            'species_sciencename': 'Legacy species',
            'legacy_status': 1,
            'legacy_type': 2,
            'oldspeciesids': '1,2',
            'address': 'Beach',
            'distance': 10,
            'legacy_comments': 'comment',
        }
        legacy_data = self.cmd._build_dataset_legacy_data(
            legacy_observation=legacy_observation,
            taxon_payload={'taxonLatname': 'Legacy species'},
        )
        self.assertEqual(legacy_data['determinationId'], 123)
        self.assertEqual(legacy_data['legacyUserId'], 5)
        self.assertTrue(legacy_data['speciesMatched'])

    def test_build_point_feature_normalizes_legacy_coordinate_order_by_default(self):
        point_feature = self.cmd._build_point_feature({
            'type': 'Point',
            'coordinates': [54.9, 8.2],
        })
        self.assertEqual(point_feature['geometry']['coordinates'], [8.2, 54.9])

    def test_build_point_feature_swaps_coordinates_when_enabled(self):
        self.cmd._swap_point_coordinates = True
        point_feature = self.cmd._build_point_feature({
            'type': 'Point',
            'coordinates': [54.9, 8.2],
        })
        self.assertEqual(point_feature['geometry']['coordinates'], [8.2, 54.9])

    def test_seaball_mapping_does_not_create_morphotype(self):
        self.assertIsNone(self.cmd._extract_morphotype('Obelia (seaball)'))
        self.assertIsNone(self.cmd._extract_morphotype('Elymus pycnanthus (seaball)'))

    def test_finds_observation_form_in_app_files(self):
        with tempfile.TemporaryDirectory() as app_root:
            form_path = os.path.join(app_root, 'fundmeldung.json')
            form_definition = {
                'uuid': 'abc6dd8a-dc1c-4382-9218-f8ab739d82cc',
                'version': 1,
                'name': 'Fundmeldung',
                'fields': [],
            }
            with open(form_path, 'w', encoding='utf-8') as form_file:
                json.dump(form_definition, form_file)

            app = MagicMock()
            app.get_installed_app_path.return_value = app_root
            app.get_features.return_value = {
                'GenericForm': {'list': [{'path': '/fundmeldung.json'}]},
            }

            definition, source_path = self.cmd._find_observation_form_in_app_files(
                app,
                'Fundmeldung',
            )

        self.assertEqual(definition, form_definition)
        self.assertTrue(source_path.endswith('fundmeldung.json'))
        app.get_installed_app_path.assert_called_once_with('review')
        app.get_features.assert_called_once_with(app_state='review')

    def test_get_observation_form_prefers_app_file_over_database(self):
        database_definition = {
            'uuid': 'abc6dd8a-dc1c-4382-9218-f8ab739d82cc',
            'version': 1,
            'name': 'Fundmeldung',
        }
        ObservationForm.objects.create(
            uuid=database_definition['uuid'],
            version=database_definition['version'],
            definition=database_definition,
        )
        app_definition = {
            **database_definition,
            'version': 2,
        }
        app = MagicMock(name='BeachExplorer')

        with patch.object(
            self.cmd,
            '_find_observation_form_in_app_files',
            return_value=(app_definition, '/app/fundmeldung.json'),
        ):
            observation_form = self.cmd._get_observation_form(
                'Fundmeldung',
                app=app,
            )

        self.assertEqual(observation_form.version, 2)
        self.assertEqual(observation_form.definition, app_definition)
        self.assertEqual(observation_form.app_file_source, '/app/fundmeldung.json')

    def test_report_image_progress_every_ten_images(self):
        self.cmd._count_image_sizes_progress = {
            'checked': 0,
            'found': 0,
            'not_found': 0,
            'known_bytes': 0,
        }

        for index in range(10):
            self.cmd._report_image_progress({
                'found': index < 7,
                'size': 1024 if index < 7 else None,
            })

        output = self.cmd.stdout.getvalue()
        self.assertIn(
            'Checked 10 images: 7 found, 3 not found, known size 7168 bytes',
            output,
        )

    def test_run_count_image_sizes_reports_found_and_missing(self):
        observations = [{'determination_id': 1}, {'determination_id': 2}]
        images = {
            1: [{'found': True, 'size': 1024}],
            2: [{'found': False, 'size': None}],
        }

        with patch.object(
            self.cmd,
            '_fetch_symfony_observations',
            return_value=observations,
        ), patch.object(
            self.cmd,
            '_fetch_symfony_determination_images',
            return_value=images,
        ):
            self.cmd._run_count_image_sizes(
                legacy_db_config={'host': 'legacy'},
                image_root='/tmp',
            )

        output = self.cmd.stdout.getvalue()
        self.assertIn('Image records: 2', output)
        self.assertIn('Images found: 1', output)
        self.assertIn('Images not found: 1', output)
        self.assertIn('Observations with images: 1', output)
        self.assertIn('Known size of found images:', output)

    def test_has_legacy_image_links(self):
        self.assertTrue(self.cmd._has_legacy_image_links([{'found': False}]))
        self.assertFalse(self.cmd._has_legacy_image_links([]))

    def test_build_observation_user_mapping_report(self):
        user_model = get_user_model()

        mapped = user_model.objects.create_user(
            username='mapped-user',
            email='mapped@example.com',
            password='test',
        )
        mapped.legacy_user_info = {
            'provider': 'symfony',
            'symfony': {'id': 1},
        }
        mapped.save(update_fields=['legacy_user_info'])

        fallback = user_model.objects.create_user(
            username='fallback-user',
            email='fallback@example.com',
            password='test',
        )

        observations = [
            {'determination_id': 10, 'legacy_user_id': 1},
            {'determination_id': 11, 'legacy_user_id': 2},
            {'determination_id': 12, 'legacy_user_id': 2},
            {'determination_id': 13, 'legacy_user_id': 3},
        ]
        legacy_users_by_id = {
            2: {'id': 2, 'username': 'fallback-user', 'email': 'fallback@example.com'},
            3: {'id': 3, 'username': 'missing-user', 'email': 'missing@example.com'},
        }

        report = self.cmd._build_observation_user_mapping_report(
            observations=observations,
            legacy_users_by_id=legacy_users_by_id,
        )

        self.assertEqual(report['legacy_user_ids'], {1, 2, 3})
        self.assertEqual(report['mapped_legacy_user_ids'], {1})
        self.assertEqual(report['missing_legacy_user_ids'], {2, 3})
        self.assertEqual(report['fallback_matches'], 1)
        self.assertEqual(report['missing_without_match'], 1)

        details_by_id = {entry['legacy_user_id']: entry for entry in report['missing_details']}
        self.assertTrue(details_by_id[2]['fallback_match'])
        self.assertEqual(details_by_id[2]['matched_local_user_pk'], fallback.pk)
        self.assertEqual(details_by_id[2]['determination_ids'], [11, 12])
        self.assertFalse(details_by_id[3]['fallback_match'])
        self.assertIsNone(details_by_id[3]['matched_local_user_pk'])

    def test_fetch_symfony_observations_prioritizes_image_rows_when_limit_is_set(self):
        cursor = MagicMock()
        cursor.description = [('determination_id',)]
        cursor.fetchall.return_value = []

        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.cursor.return_value.__enter__.return_value = cursor

        with patch.object(self.cmd, '_connect_legacy_db', return_value=connection):
            self.cmd._fetch_symfony_observations(
                legacy_db_config={'host': 'legacy'},
                limit=50,
            )

        sql, params = cursor.execute.call_args[0]
        self.assertIn('ORDER BY CASE WHEN EXISTS (', sql)
        self.assertIn('FROM be_determination_image di', sql)
        self.assertIn('JOIN pd_file pf ON pf.id = di.image_id', sql)
        self.assertIn('LIMIT %s', sql)
        self.assertEqual(params[-1], 50)

    def test_fetch_symfony_observations_keeps_default_order_without_limit(self):
        cursor = MagicMock()
        cursor.description = [('determination_id',)]
        cursor.fetchall.return_value = []

        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.cursor.return_value.__enter__.return_value = cursor

        with patch.object(self.cmd, '_connect_legacy_db', return_value=connection):
            self.cmd._fetch_symfony_observations(
                legacy_db_config={'host': 'legacy'},
                limit=None,
            )

        sql = cursor.execute.call_args[0][0]
        self.assertIn('ORDER BY d.id ASC', sql)
        self.assertNotIn('FROM be_determination_image di', sql)

class TestCreateTestData(WithObservationForm, WithApp, WithUser, TestCase):

    def call_command(self, *args, **kwargs):
        out = StringIO()
        call_command(
            "create_test_datasets",
            *args,
            stdout=out,
            stderr=StringIO(),
            **kwargs,
        )
        return out.getvalue()

    def test_command(self):

        of_qry = ObservationForm.objects.all()
        ds_qry = Dataset.objects.all()

        self.assertFalse(of_qry.exists())
        self.assertFalse(ds_qry.exists())

        out = self.call_command()

        self.assertTrue(of_qry.exists())
        self.assertTrue(ds_qry.exists())

        app_count = App.objects.all().count()
        of_count = of_qry.count()

        self.assertEqual(ds_qry.count(), app_count * of_count * DATASET_COUNT)

        for ds in ds_qry:
            self.assertTrue(ds.taxon_latname is not None)
            #print(ds.taxon_latname)


# ---------------------------------------------------------------------------
# Helpers shared by ImportSymfonyUsers tests
# ---------------------------------------------------------------------------

LEGACY_DB_CONFIG = {
    'host': 'legacy-db',
    'port': 5432,
    'dbname': 'legacydb',
    'user': 'legacyuser',
    'password': 'legacypass',
    'sslmode': None,
}

def _make_pd_user_row(symfony_id=1, username='symfonyuser', email='symfony@example.com'):
    return {
        'id': symfony_id,
        'username': username,
        'email': email,
        'firstname': 'Sym',
        'lastname': 'Fony',
        'salt': 'salted',
        'password': 'hashed',
        'createdat': None,
        'birthday': None,
    }


class TestImportSymfonyUsersConflictAnnotation(WithUser, TestCase):
    """
    Tests for _annotate_conflict_on_existing_user and the conflict branch in handle().
    Legacy DB calls are patched out so no real Postgres connection is needed.
    """

    def setUp(self):
        super().setUp()
        self.user_model = get_user_model()
        self.existing_user = self.create_user()
        self.cmd = ImportSymfonyUsersCommand()
        self.cmd.stdout = MagicMock()
        self.cmd.style = MagicMock(
            WARNING=lambda s: s,
            SUCCESS=lambda s: s,
            ERROR=lambda s: s,
        )

    def test_profile_picture_http_failure_includes_status_and_url(self):
        row = _make_pd_user_row()
        row['profilepicture'] = 'profile.jpeg'
        source_url = 'https://example.com/legacy/profile.jpeg'
        user = MagicMock()
        user.image.return_value = None

        with patch.object(
            self.cmd,
            '_read_legacy_profile_picture',
            side_effect=HTTPError(source_url, 404, 'Not Found', {}, None),
        ):
            status, failure = self.cmd._import_profile_picture(user, row, {})

        self.assertEqual(status, 'failed')
        self.assertEqual(failure[0], 'HTTP 404')
        self.assertIn(source_url, failure[1])

    def test_profile_picture_source_uses_configured_directory(self):
        filename = 'profile.jpeg'
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers.get_content_type.return_value = 'image/jpeg'
        response.read.return_value = b'image'

        with patch(
            'localcosmos_server.management.commands.import_symfony_users.urlopen',
            return_value=response,
        ) as urlopen_mock:
            self.cmd._read_legacy_profile_picture(
                filename,
                {
                    'legacy_image_base_url': (
                        'https://balticexplorer.org/legacy-uploads/profilepictures/'
                    ),
                },
            )

        self.assertEqual(
            urlopen_mock.call_args.args[0],
            'https://balticexplorer.org/legacy-uploads/profilepictures/profile.jpeg',
        )

    def test_profile_picture_source_requires_base_url(self):
        with self.assertRaises(CommandError):
            self.cmd._read_legacy_profile_picture('profile.jpeg', {})

    def test_profile_picture_failures_are_summarized_and_limited(self):
        stats = {
            'profile_pictures_created': 0,
            'profile_pictures_skipped': 0,
            'profile_pictures_failed': 0,
            'profile_picture_failure_reasons': {},
            'profile_picture_errors_logged': 0,
        }
        options = {'profile_picture_error_limit': 1}
        result = ('failed', ('HTTP 404', 'HTTP 404 while reading profile.jpeg'))

        self.cmd._record_profile_picture_result(
            stats, {'id': 1}, result, options
        )
        self.cmd._record_profile_picture_result(
            stats, {'id': 2}, result, options
        )

        self.assertEqual(stats['profile_pictures_failed'], 2)
        self.assertEqual(stats['profile_picture_failure_reasons'], {'HTTP 404': 2})
        self.assertEqual(stats['profile_picture_errors_logged'], 1)
        self.assertEqual(self.cmd.stdout.write.call_count, 1)

    # ------------------------------------------------------------------
    # _annotate_conflict_on_existing_user unit tests
    # ------------------------------------------------------------------

    def test_annotate_sets_symfony_id_when_absent(self):
        row = _make_pd_user_row(symfony_id=42)
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user,
            row=row,
            match_reason='email',
            run_id='run-001',
        )
        self.existing_user.refresh_from_db()
        info = self.existing_user.legacy_user_info
        self.assertEqual(info['symfony']['id'], 42)

    def test_annotate_adds_conflict_entry(self):
        row = _make_pd_user_row(symfony_id=42)
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user,
            row=row,
            match_reason='email',
            run_id='run-001',
        )
        self.existing_user.refresh_from_db()
        conflicts = self.existing_user.legacy_user_info['symfony_import_conflicts']
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]['symfony_id'], 42)
        self.assertEqual(conflicts[0]['match_reason'], 'email')
        self.assertEqual(conflicts[0]['import_run_id'], 'run-001')

    def test_annotate_accumulates_on_repeated_calls(self):
        row1 = _make_pd_user_row(symfony_id=10, username='u1', email='u1@example.com')
        row2 = _make_pd_user_row(symfony_id=11, username='u2', email='u2@example.com')
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user, row=row1, match_reason='email', run_id='r1'
        )
        self.existing_user.refresh_from_db()
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user, row=row2, match_reason='username', run_id='r2'
        )
        self.existing_user.refresh_from_db()
        conflicts = self.existing_user.legacy_user_info['symfony_import_conflicts']
        self.assertEqual(len(conflicts), 2)
        self.assertEqual(conflicts[0]['symfony_id'], 10)
        self.assertEqual(conflicts[1]['symfony_id'], 11)

    def test_annotate_preserves_existing_symfony_id_when_different(self):
        # Existing user was already imported as Symfony ID 99
        self.existing_user.legacy_user_info = {'symfony': {'id': 99}}
        self.existing_user.save()

        row = _make_pd_user_row(symfony_id=42)
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user,
            row=row,
            match_reason='email',
            run_id='run-002',
        )
        self.existing_user.refresh_from_db()
        info = self.existing_user.legacy_user_info
        # Primary ID unchanged
        self.assertEqual(info['symfony']['id'], 99)
        # Conflict still recorded in the list
        self.assertEqual(info['symfony_import_conflicts'][0]['symfony_id'], 42)

    def test_annotate_does_not_duplicate_symfony_id_when_same(self):
        # Same Symfony ID annotated twice (idempotency for the id field)
        row = _make_pd_user_row(symfony_id=42)
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user, row=row, match_reason='email', run_id='r1'
        )
        self.existing_user.refresh_from_db()
        self.cmd._annotate_conflict_on_existing_user(
            existing_user=self.existing_user, row=row, match_reason='email', run_id='r2'
        )
        self.existing_user.refresh_from_db()
        # symfony.id should still be 42 (set on first call, not cleared on second)
        self.assertEqual(self.existing_user.legacy_user_info['symfony']['id'], 42)

    # ------------------------------------------------------------------
    # handle() integration: conflict branch
    # ------------------------------------------------------------------

    def _run_handle(self, rows, commit=True, update_existing=False, run_id='test-run'):
        with patch.object(
            ImportSymfonyUsersCommand, '_fetch_symfony_users', return_value=rows
        ), patch.object(
            ImportSymfonyUsersCommand, '_get_legacy_db_config', return_value=LEGACY_DB_CONFIG
        ):
            out = StringIO()
            kwargs = {
                'commit': commit,
                'dry_run': False,
                'update_existing': update_existing,
                'run_id': run_id,
                'limit': None,
                'only_user_id': None,
                'list_not_migrated': False,
                'list_not_imported_by_run': None,
                'list_missing_in_target': False,
                'legacy_host': LEGACY_DB_CONFIG['host'],
                'legacy_port': LEGACY_DB_CONFIG['port'],
                'legacy_name': LEGACY_DB_CONFIG['dbname'],
                'legacy_user': LEGACY_DB_CONFIG['user'],
                'legacy_password': LEGACY_DB_CONFIG['password'],
                'legacy_sslmode': None,
                'legacy_image_base_url': (
                    'https://balticexplorer.org/legacy-uploads/profilepictures/'
                ),
            }
            call_command('import_symfony_users', stdout=out, stderr=StringIO(), **kwargs)
            return out.getvalue()

    def test_conflict_commit_annotates_existing_user(self):
        """Commit mode: existing user by email gets symfony.id and conflict entry."""
        row = _make_pd_user_row(
            symfony_id=77,
            username='brandnewname',
            email=self.test_email,  # same email as self.existing_user
        )
        output = self._run_handle([row], commit=True)

        self.existing_user.refresh_from_db()
        info = self.existing_user.legacy_user_info
        self.assertIsNotNone(info)
        self.assertEqual(info['symfony']['id'], 77)
        self.assertEqual(len(info['symfony_import_conflicts']), 1)
        self.assertEqual(info['symfony_import_conflicts'][0]['match_reason'], 'email')
        self.assertIn('Already existed: 1', output)
        self.assertIn('Imported: 0', output)

    def test_conflict_dryrun_does_not_annotate_existing_user(self):
        """Dry-run mode: existing user must not be modified."""
        original_info = self.existing_user.legacy_user_info  # None initially

        row = _make_pd_user_row(
            symfony_id=77,
            username='brandnewname',
            email=self.test_email,
        )
        with patch.object(
            ImportSymfonyUsersCommand, '_fetch_symfony_users', return_value=[row]
        ), patch.object(
            ImportSymfonyUsersCommand, '_get_legacy_db_config', return_value=LEGACY_DB_CONFIG
        ):
            out = StringIO()
            kwargs = {
                'commit': False,
                'dry_run': False,
                'update_existing': False,
                'run_id': 'dry-run',
                'limit': None,
                'only_user_id': None,
                'list_not_migrated': False,
                'list_not_imported_by_run': None,
                'list_missing_in_target': False,
                'legacy_host': LEGACY_DB_CONFIG['host'],
                'legacy_port': LEGACY_DB_CONFIG['port'],
                'legacy_name': LEGACY_DB_CONFIG['dbname'],
                'legacy_user': LEGACY_DB_CONFIG['user'],
                'legacy_password': LEGACY_DB_CONFIG['password'],
                'legacy_sslmode': None,
                'legacy_image_base_url': (
                    'https://balticexplorer.org/legacy-uploads/profilepictures/'
                ),
            }
            call_command('import_symfony_users', stdout=out, stderr=StringIO(), **kwargs)
            output = out.getvalue()

        self.existing_user.refresh_from_db()
        self.assertEqual(self.existing_user.legacy_user_info, original_info)
        self.assertIn('Import summary:', output)
        self.assertIn('Would import: 0', output)
        self.assertIn('Already existed: 1', output)
        self.assertIn('Would not import: 1', output)

    def test_conflict_by_username_records_match_reason(self):
        """When conflict is on username, match_reason should be 'username'."""
        row = _make_pd_user_row(
            symfony_id=88,
            username=self.test_username,  # same username as self.existing_user
            email='different@example.com',
        )
        self._run_handle([row], commit=True)

        self.existing_user.refresh_from_db()
        info = self.existing_user.legacy_user_info
        self.assertEqual(info['symfony_import_conflicts'][0]['match_reason'], 'username')

    def test_dataset_lookup_works_after_conflict_annotation(self):
        """
        After annotation, the existing user is findable by symfony id using
        the same query a dataset importer would use.
        """
        row = _make_pd_user_row(symfony_id=55, email=self.test_email)
        self._run_handle([row], commit=True)

        found = self.user_model.objects.filter(
            legacy_user_info__symfony__id=55
        ).first()
        self.assertIsNotNone(found)
        self.assertEqual(found.pk, self.existing_user.pk)

