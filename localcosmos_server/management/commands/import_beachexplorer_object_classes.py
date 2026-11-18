"""
Import BeachExplorer object classes and morphotypes into the LocalCosmos app kit.

Reads object-class definitions from OBJECT_CLASS_NAMES and morphotype
definitions from MORPHOTYPE_NAMES in beachexplorer_mapping.py, then creates
the corresponding ObjectClass entries for the target app's ObjectClasses
feature.

For each created/found entry, taxa listed in the 'taxa' field are resolved
against taxonomy.sources.custom and attached as ObjectClassTaxon entries.

The command is safe to re-run: existing ObjectClass and ObjectClassTaxon
entries are left unchanged.
"""
from django.core.management.base import BaseCommand, CommandError

from localcosmos_server.models import App
from localcosmos_server.taxonomy.lazy import LazyAppTaxon

from app_kit.models import MetaApp
from app_kit.features.object_classes.models import ObjectClasses, ObjectClass, ObjectClassTaxon
from app_kit.taxonomy.models import TaxonomyModelRouter

taxonomy_models = TaxonomyModelRouter('taxonomy.sources.custom')

from .beachexplorer_mapping import MORPHOTYPE_NAMES, OBJECT_CLASS_NAMES, TAXA_MAP

TAXON_SOURCE = 'taxonomy.sources.custom'

CATEGORY_OBJECT_CLASS = 'object_class'
CATEGORY_MORPHOTYPE = 'morphotype'

# flat lookup: old observation name -> canonical taxon latname
_TAXA_MAP_CANONICAL = {k: v['new_taxon'] for k, v in TAXA_MAP.items() if v.get('new_taxon')}


class Command(BaseCommand):
    help = (
        'Import BeachExplorer object classes and morphotypes (with taxa links) '
        'into the ObjectClasses feature of the target LocalCosmos app.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--app-name',
            default='BeachExplorer',
            help='LocalCosmos app name (or uid) that owns the ObjectClasses feature. '
                 'Default: BeachExplorer',
        )
        parser.add_argument(
            '--commit',
            action='store_true',
            help='Persist new ObjectClass and ObjectClassTaxon entries.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be created without writing anything (default behaviour).',
        )

    def handle(self, *args, **options):
        if options['commit'] and options['dry_run']:
            raise CommandError('Use either --commit or --dry-run, not both.')

        commit = options['commit'] and not options['dry_run']

        app = self._get_target_app(options['app_name'])
        meta_app = MetaApp.objects.filter(app=app).first()
        if not meta_app:
            raise CommandError(
                f'No MetaApp found for app "{app.name}" (uid={app.uid}). '
                'Ensure the app is installed and has a MetaApp.'
            )

        oc_link = meta_app.get_generic_content_links(ObjectClasses).first()
        if not oc_link:
            raise CommandError(
                f'No ObjectClasses feature found for MetaApp "{meta_app.name}". '
                'Add an ObjectClasses feature to the app first.'
            )
        object_classes_feature = oc_link.generic_content

        import_groups = [
            (CATEGORY_OBJECT_CLASS, 'Object classes', OBJECT_CLASS_NAMES),
            (CATEGORY_MORPHOTYPE, 'Morphotypes', MORPHOTYPE_NAMES),
        ]

        self.stdout.write(f'Target app            : {app.name} (uid={app.uid})')
        self.stdout.write(f'ObjectClasses feature : {object_classes_feature} (pk={object_classes_feature.pk})')
        for _, title, definitions in import_groups:
            self.stdout.write(f'{title:<22}: {len(definitions)}')
        self.stdout.write(f'Mode                  : {"COMMIT" if commit else "DRY-RUN"}')
        self.stdout.write('')

        stats = {
            CATEGORY_OBJECT_CLASS: {
                'oc_created': 0, 'oc_existing': 0,
                'taxon_created': 0, 'taxon_existing': 0, 'taxon_missing': 0,
            },
            CATEGORY_MORPHOTYPE: {
                'oc_created': 0, 'oc_existing': 0,
                'taxon_created': 0, 'taxon_existing': 0, 'taxon_missing': 0,
            },
        }

        for category, title, definitions in import_groups:
            self.stdout.write(f'[{title} | category="{category}"]')
            self._import_definitions(
                object_classes_feature=object_classes_feature,
                definitions=definitions,
                category=category,
                commit=commit,
                stats=stats[category],
            )
            self.stdout.write('')

        total_stats = {
            key: stats[CATEGORY_OBJECT_CLASS][key] + stats[CATEGORY_MORPHOTYPE][key]
            for key in stats[CATEGORY_OBJECT_CLASS]
        }

        self.stdout.write('Done.')
        self.stdout.write(
            f'  object_class: created={stats[CATEGORY_OBJECT_CLASS]["oc_created"]}, '
            f'existing={stats[CATEGORY_OBJECT_CLASS]["oc_existing"]}  |  '
            f'taxa links created={stats[CATEGORY_OBJECT_CLASS]["taxon_created"]}, '
            f'existing={stats[CATEGORY_OBJECT_CLASS]["taxon_existing"]}, '
            f'missing={stats[CATEGORY_OBJECT_CLASS]["taxon_missing"]}'
        )
        self.stdout.write(
            f'  morphotype  : created={stats[CATEGORY_MORPHOTYPE]["oc_created"]}, '
            f'existing={stats[CATEGORY_MORPHOTYPE]["oc_existing"]}  |  '
            f'taxa links created={stats[CATEGORY_MORPHOTYPE]["taxon_created"]}, '
            f'existing={stats[CATEGORY_MORPHOTYPE]["taxon_existing"]}, '
            f'missing={stats[CATEGORY_MORPHOTYPE]["taxon_missing"]}'
        )
        self.stdout.write(
            f'  total       : created={total_stats["oc_created"]}, '
            f'existing={total_stats["oc_existing"]}  |  '
            f'taxa links created={total_stats["taxon_created"]}, '
            f'existing={total_stats["taxon_existing"]}, '
            f'missing={total_stats["taxon_missing"]}'
        )

        if not commit:
            self.stdout.write(
                self.style.WARNING('Dry-run only — re-run with --commit to persist.')
            )

    def _import_definitions(self, object_classes_feature, definitions, category, commit, stats):
        for scientific_name, defn in sorted(definitions.items()):
            german_name = defn['name']
            assigned_taxa = defn.get('taxa', [])

            obj_class = ObjectClass.objects.filter(
                object_classes=object_classes_feature,
                scientific_name=scientific_name,
                category=category,
            ).first()

            if obj_class:
                stats['oc_existing'] += 1
                self.stdout.write(
                    f'  SKIP  {scientific_name:<35}  '
                    f'(ObjectClass category="{category}" already exists)'
                )
            else:
                stats['oc_created'] += 1
                self.stdout.write(
                    self.style.SUCCESS(
                        f'  {"CREATE" if commit else "WOULD CREATE"}  '
                        f'{scientific_name:<35}  name="{german_name}"  category="{category}"'
                    )
                )
                if commit:
                    obj_class = ObjectClass.objects.create(
                        object_classes=object_classes_feature,
                        name=german_name,
                        scientific_name=scientific_name,
                        category=category,
                    )

            for taxon_latname in assigned_taxa:
                db_taxon = taxonomy_models.TaxonTreeModel.objects.filter(
                    taxon_latname=taxon_latname,
                ).first()

                resolved_name = taxon_latname
                if db_taxon is None:
                    canonical = _TAXA_MAP_CANONICAL.get(taxon_latname)
                    if canonical and canonical != taxon_latname:
                        resolved_name = canonical
                        db_taxon = taxonomy_models.TaxonTreeModel.objects.filter(
                            taxon_latname=canonical,
                        ).first()

                if db_taxon is None:
                    stats['taxon_missing'] += 1
                    if resolved_name != taxon_latname:
                        msg = (f'    MISSING  "{taxon_latname}"'
                               f' -> TAXA_MAP canonical "{resolved_name}" also not found')
                    else:
                        msg = (f'    MISSING  "{taxon_latname}"'
                               f'  (not in TAXA_MAP, not in {TAXON_SOURCE})')
                    self.stdout.write(self.style.WARNING(msg))
                    continue

                lazy_taxon = LazyAppTaxon(instance=db_taxon)

                if obj_class and ObjectClassTaxon.objects.filter(
                    object_class=obj_class,
                    name_uuid=lazy_taxon.name_uuid,
                ).exists():
                    stats['taxon_existing'] += 1
                    continue

                stats['taxon_created'] += 1
                if resolved_name != taxon_latname:
                    label = f'"{taxon_latname}" -> TAXA_MAP "{resolved_name}"'
                else:
                    label = f'"{taxon_latname}"'
                self.stdout.write(
                    self.style.SUCCESS(
                        f'    {"LINK" if commit else "WOULD LINK"}  {label}'
                    )
                )
                if commit and obj_class:
                    entry = ObjectClassTaxon(object_class=obj_class)
                    entry.set_taxon(lazy_taxon)
                    entry.save()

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
