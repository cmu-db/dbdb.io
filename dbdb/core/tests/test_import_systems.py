import csv
import os
import re
import shutil
import tempfile
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from dbdb.core.models import Feature, System, SystemFeature, SystemSearchText, SystemVersion


class ImportSystemsTestCase(TestCase):

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json']

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _write_csv(self, rows: list[list[str]]) -> str:
        path = os.path.join(self.tmpdir.name, 'systems.csv')
        with open(path, 'w', newline='') as fh:
            csv.writer(fh).writerows(rows)
        return path

    def _run(self, rows, *args) -> tuple[str, str]:
        out, err = StringIO(), StringIO()
        call_command('import_systems', self._write_csv(rows), '--creator', 'admin', *args,
                     stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def _features(self, slug: str) -> dict[str, set[str]]:
        sv = SystemVersion.objects.get(system__slug=slug, is_current=True)
        return {
            sf.feature.slug: {o.slug for o in sf.options.all()}
            for sf in SystemFeature.objects.filter(version=sv)
        }

    def test_feature_columns_create_system_features(self):
        _, err = self._run([
            ['name', 'query-interface', 'storage-model'],
            ['WuTangDB', 'SQL, graphql', 'Hybrid'],
        ])
        self.assertEqual(err, '')
        self.assertEqual(self._features('wutangdb'), {
            'query-interface': {'sql', 'graphql'},
            'storage-model': {'hybrid'},
        })

    def test_feature_column_empty_value_creates_nothing(self):
        self._run([
            ['name', 'query-interface'],
            ['ShaolinDB', ''],
        ])
        self.assertEqual(self._features('shaolindb'), {})

    def test_feature_unmatched_option_is_reported(self):
        _, err = self._run([
            ['name', 'query-interface'],
            ['MethodDB', 'SQL, Protect Ya Neck'],
        ])
        self.assertIn("no FeatureOption match for 'Protect Ya Neck'", err)
        self.assertEqual(self._features('methoddb'), {'query-interface': {'sql'}})

    def test_single_valued_feature_keeps_first_option(self):
        Feature.objects.filter(slug='storage-model').update(multivalued=False)
        _, err = self._run([
            ['name', 'storage-model'],
            ['RaekwonDB', 'Hybrid, Custom'],
        ])
        self.assertIn("'storage-model' is not multivalued", err)
        self.assertEqual(self._features('raekwondb'), {'storage-model': {'hybrid'}})

    def test_feature_column_is_not_unknown(self):
        _, err = self._run([
            ['name', 'query-interface', 'bogus-column'],
            ['GhostfaceDB', 'SQL', 'x'],
        ])
        self.assertNotIn("'query-interface'", err)
        self.assertIn("Unknown header field 'bogus-column'", err)

    def test_url_columns(self):
        _, err = self._run([
            ['name', 'system_url', 'blog_url', 'docs_url'],
            ['WuTangDB', 'https://wutang.example.com', 'https://wutang.example.com/blog', 'https://docs.wutang.example.com'],
        ])
        self.assertNotIn('Unknown header field', err)
        sv = SystemVersion.objects.get(system__slug='wutangdb', is_current=True)
        self.assertEqual(sv.system_url.url, 'https://wutang.example.com')
        self.assertEqual(sv.blog_url.url, 'https://wutang.example.com/blog')
        self.assertEqual(sv.docs_url.url, 'https://docs.wutang.example.com')

    def test_country_column(self):
        _, err = self._run([
            ['name', 'countries'],
            ['WuTangDB', 'gb'],
            ['ShaolinDB', 'Germany'],
            ['MethodDB', 'fra'],
            ['RaekwonDB', 'Staten Island'],
            ['GhostfaceDB', 'UK'],
        ])
        self.assertIn("[RaekwonDB] 'countries': unknown country 'Staten Island'", err)
        # 'UK' is not an ISO 3166-1 code
        self.assertIn("[GhostfaceDB] 'countries': unknown country 'UK'", err)
        codes = {sv.system.slug: [c.code for c in sv.countries]
                 for sv in SystemVersion.objects.filter(is_current=True)}
        self.assertEqual(codes, {'wutangdb': ['GB'], 'shaolindb': ['DE'], 'methoddb': ['FR'], 'raekwondb': [], 'ghostfacedb': []})

    def test_dry_run_creates_nothing(self):
        out, _ = self._run([
            ['name', 'query-interface'],
            ['InspectahDB', 'SQL'],
        ], '--dry-run')
        self.assertFalse(System.objects.filter(slug='inspectahdb').exists())
        self.assertIn('SQL', out)

    def test_former_names_saved_and_searchable(self):
        out, _ = self._run([
            ['name', 'former_names', 'description'],
            ['GhostfaceDB', 'Ironman DB, Supreme Clientele', 'Fishscale'],
        ])
        sv = SystemVersion.objects.get(system__slug='ghostfacedb', is_current=True)
        self.assertEqual(sv.former_names, ['Ironman DB', 'Supreme Clientele'])
        search_text = SystemSearchText.objects.get(system=sv.system)
        self.assertEqual(search_text.name, 'GhostfaceDB')
        self.assertIn('ironman', search_text.search_text.lower())
        self.assertIn('Ironman DB, Supreme Clientele', out)

    def test_former_names_in_dry_run_table(self):
        out, _ = self._run([
            ['name', 'former_names'],
            ['RaekwonDB', 'Chef DB'],
        ], '--dry-run')
        row = next(line for line in out.splitlines() if 'RaekwonDB' in line)
        self.assertIn('Chef DB', row)
        self.assertFalse(System.objects.filter(slug='raekwondb').exists())

    def test_table_column_order(self):
        out, _ = self._run([
            ['name', 'description', 'query-interface'],
            ['MaskedDB', 'Liquid Swords', 'SQL'],
        ], '--dry-run')
        header = next(line for line in out.splitlines() if line.startswith('| Status'))
        columns = [c.strip() for c in header.strip('|').split('|')]
        self.assertEqual(columns, ['Status', 'Name', 'Logo', 'Slug', 'description', 'query-interface'])


class ImportSystemsCollectLogosTestCase(TestCase):

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json']

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir)
        self.logos_dir = os.path.join(self.tmpdir, 'logos')
        os.makedirs(self.logos_dir)
        for filename in ('wutangdb.svg', 'shaolindb.png', 'methoddb.svg', 'unrelated.svg'):
            with open(os.path.join(self.logos_dir, filename), 'w') as fh:
                fh.write(filename)
        # MethodDB already exists, so its row is skipped and its logo is not collected
        System.objects.create(name='MethodDB', slug='methoddb')
        self.csv_path = os.path.join(self.tmpdir, 'systems.csv')
        with open(self.csv_path, 'w', newline='') as fh:
            csv.writer(fh).writerows([['name'], ['WuTangDB'], ['ShaolinDB'], ['MethodDB'], ['RaekwonDB']])

    def _run(self, *args) -> str:
        out = StringIO()
        call_command('import_systems', self.csv_path, '--creator', 'admin', *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_copies_logos_of_importable_rows(self):
        dest = os.path.join(self.tmpdir, 'bundle')
        out = self._run('--dry-run', '--logos-dir', self.logos_dir, '--collect-logos', dest)
        self.assertEqual(sorted(os.listdir(dest)), ['shaolindb.png', 'wutangdb.svg'])
        self.assertIn(f'Copied 2 logo(s) to {dest}', out)
        self.assertFalse(System.objects.filter(slug='wutangdb').exists())

    def test_default_creates_temp_dir(self):
        out = self._run('--dry-run', '--logos-dir', self.logos_dir, '--collect-logos')
        dest = re.search(r'Copied 2 logo\(s\) to (\S+)', out).group(1)
        self.addCleanup(shutil.rmtree, dest)
        self.assertNotEqual(dest, self.logos_dir)
        self.assertEqual(sorted(os.listdir(dest)), ['shaolindb.png', 'wutangdb.svg'])

    def test_collected_dir_works_as_logos_dir(self):
        dest = os.path.join(self.tmpdir, 'bundle')
        self._run('--dry-run', '--logos-dir', self.logos_dir, '--collect-logos', dest)
        # The real import saves logos, so keep them out of the project's media/
        with override_settings(MEDIA_ROOT=os.path.join(self.tmpdir, 'media')):
            self._run('--logos-dir', dest)
        sv = SystemVersion.objects.get(system__slug='wutangdb', is_current=True)
        self.assertTrue(sv.logo)

    def test_requires_dry_run(self):
        with self.assertRaises(CommandError):
            self._run('--logos-dir', self.logos_dir, '--collect-logos')

    def test_requires_logos_dir(self):
        with self.assertRaises(CommandError):
            self._run('--dry-run', '--collect-logos')

    def test_rejects_non_empty_dir(self):
        with self.assertRaises(CommandError):
            self._run('--dry-run', '--logos-dir', self.logos_dir, '--collect-logos', self.logos_dir)
