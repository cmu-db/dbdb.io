"""Tests for migration 0101_logo (LogoMixin columns → shared Logo model)."""
import hashlib
import os
import shutil
import tempfile

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

BEFORE = [('core', '0100_fix_uk_country_code')]
AFTER = [('core', '0101_logo')]


class LogoMigrationTestCase(TransactionTestCase):

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)

        self._migrate(BEFORE)
        # Whatever happens, leave the schema at the latest migration for other tests
        self.addCleanup(self._migrate_to_latest)
        self.apps = self._apps(BEFORE)
        User = self.apps.get_model('auth', 'User')
        self.user = User.objects.create(username='rza')

    # -- helpers --

    def _executor(self):
        return MigrationExecutor(connection)

    def _migrate(self, targets):
        executor = self._executor()
        executor.migrate(targets)

    def _migrate_to_latest(self):
        if 'core_logo' not in connection.introspection.table_names():
            # Still before 0101: drop test logo references (some point at missing
            # files on purpose) so the forward migration can run
            with connection.cursor() as cursor:
                cursor.execute("UPDATE core_systemversion SET logo = ''")
                cursor.execute("UPDATE core_organization SET logo = ''")
        executor = self._executor()
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _apps(self, targets):
        return self._executor().loader.project_state(targets).apps

    def _write(self, name, data):
        path = os.path.join(self.media, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as fh:
            fh.write(data)
        return hashlib.sha256(data).hexdigest()

    def _version(self, slug, logo, color=None, width=None, height=None):
        System = self.apps.get_model('core', 'System')
        SystemVersion = self.apps.get_model('core', 'SystemVersion')
        system = System.objects.create(name=slug, slug=slug)
        return SystemVersion.objects.create(system=system, creator=self.user, logo=logo,
                                            logo_color=color, logo_width=width, logo_height=height)

    def _columns(self, table):
        with connection.cursor() as cursor:
            return {c.name for c in connection.introspection.get_table_description(cursor, table)}

    # -- tests --

    def test_duplicates_collapse_into_one_logo(self):
        digest = self._write('logos/ghostface.png', b'wu-tang forever')
        self._write('logos/ghostface_copy.png', b'wu-tang forever')
        other = self._write('logos/method.png', b'tical')

        sv1 = self._version('ghostfacedb', 'logos/ghostface.png', width=10, height=5)
        sv2 = self._version('ghostfacecopydb', 'logos/ghostface_copy.png', color='#ff0000')
        sv3 = self._version('methoddb', 'logos/method.png', color='#00ff00')
        sv4 = self._version('nologodb', '')
        Organization = self.apps.get_model('core', 'Organization')
        org = Organization.objects.create(name='Shaolin', slug='shaolin', logo='logos/ghostface.png')

        self._migrate(AFTER)
        apps = self._apps(AFTER)
        Logo = apps.get_model('core', 'Logo')
        SystemVersion = apps.get_model('core', 'SystemVersion')

        self.assertEqual(Logo.objects.count(), 2)
        shared = Logo.objects.get(hash=digest)
        self.assertEqual(shared.image.name, 'logos/ghostface.png')
        self.assertEqual(shared.filesize, len(b'wu-tang forever'))
        # First non-null value of each field across the duplicate rows
        self.assertEqual((shared.width, shared.height, shared.color1), (10, 5, '#ff0000'))
        self.assertIsNone(shared.color2)

        self.assertEqual(SystemVersion.objects.get(pk=sv1.pk).logo_id, shared.pk)
        self.assertEqual(SystemVersion.objects.get(pk=sv2.pk).logo_id, shared.pk)
        self.assertEqual(SystemVersion.objects.get(pk=sv3.pk).logo.hash, other)
        self.assertIsNone(SystemVersion.objects.get(pk=sv4.pk).logo_id)
        self.assertEqual(apps.get_model('core', 'Organization').objects.get(pk=org.pk).logo_id, shared.pk)

        self.assertNotIn('logo_color', self._columns('core_systemversion'))
        self.assertIn('logo_id', self._columns('core_systemversion'))

    def test_missing_file_aborts_without_changes(self):
        self._write('logos/rza.png', b'bobby digital')
        self._version('rzadb', 'logos/rza.png', color='#123456')
        self._version('gzadb', 'logos/gza_missing.png')

        with self.assertRaisesRegex(RuntimeError, 'logos/gza_missing.png'):
            self._migrate(AFTER)

        # The whole migration rolled back: old columns intact, no Logo table, not recorded
        columns = self._columns('core_systemversion')
        self.assertIn('logo_color', columns)
        self.assertNotIn('logo_ref_id', columns)
        self.assertNotIn('core_logo', connection.introspection.table_names())
        applied = self._executor().loader.applied_migrations
        self.assertNotIn(AFTER[0], applied)

        SystemVersion = self._apps(BEFORE).get_model('core', 'SystemVersion')
        self.assertEqual(SystemVersion.objects.get(system__slug='rzadb').logo_color, '#123456')

    def test_reverse_restores_old_values(self):
        self._write('logos/inspectah.png', b'deck')
        sv = self._version('inspectahdb', 'logos/inspectah.png', color='#abcdef', width=4, height=2)

        self._migrate(AFTER)
        self._migrate(BEFORE)

        SystemVersion = self._apps(BEFORE).get_model('core', 'SystemVersion')
        sv = SystemVersion.objects.get(pk=sv.pk)
        self.assertEqual((sv.logo.name, sv.logo_color, sv.logo_width, sv.logo_height),
                         ('logos/inspectah.png', '#abcdef', 4, 2))
