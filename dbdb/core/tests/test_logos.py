"""Tests for the shared Logo model, logo utilities, and extract_logo_info."""
import os
import shutil
import tempfile
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from dbdb.core.models import Logo, Organization, System, SystemVersion
from dbdb.core.utils import logos

RED, GREEN, BLUE = (220, 20, 30), (20, 180, 40), (30, 60, 220)


def _png_bytes(blocks, size=(60, 60)):
    """A PNG on white with solid color rows: blocks = [(color, height), ...]."""
    img = Image.new('RGB', size, (255, 255, 255))
    y = 0
    for color, height in blocks:
        img.paste(color, (0, y, size[0], y + height))
        y += height
    buf = BytesIO()
    img.save(buf, 'PNG')
    return buf.getvalue()


class _MediaRootMixin:
    """Run each test with an isolated MEDIA_ROOT."""

    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)

    def _logo(self, data, name='wutang.png'):
        return Logo.objects.get_or_create_from_file(ContentFile(data, name=name))


class LogoUtilsTestCase(_MediaRootMixin, TestCase):

    def _write(self, data, name='logo.png'):
        path = os.path.join(self.media, name)
        with open(path, 'wb') as fh:
            fh.write(data)
        return path

    def test_extract_colors_returns_three_distinct_colors(self):
        path = self._write(_png_bytes([(RED, 30), (GREEN, 20), (BLUE, 10)]))
        self.assertEqual(logos.extract_colors(path), [RED, GREEN, BLUE])

    def test_first_color_matches_extract_color(self):
        path = self._write(_png_bytes([(BLUE, 30), (RED, 20)]))
        self.assertEqual(logos.extract_colors(path)[0], logos.extract_color(path))

    def test_similar_shades_are_not_separate_colors(self):
        path = self._write(_png_bytes([(RED, 30), ((210, 25, 35), 20)]))
        self.assertEqual(logos.extract_colors(path), [RED])

    def test_file_hash_is_content_based(self):
        data = _png_bytes([(RED, 10)])
        self.assertEqual(logos.file_hash(BytesIO(data)), logos.file_hash(ContentFile(data, name='x.png')))
        self.assertNotEqual(logos.file_hash(BytesIO(data)), logos.file_hash(BytesIO(_png_bytes([(BLUE, 10)]))))


class DescribeLogoTestCase(_MediaRootMixin, TestCase):

    def _describe(self, content):
        path = os.path.join(self.media, 'logo.png')
        with open(path, 'wb') as fh:
            fh.write(_png_bytes([(BLUE, 30)]))
        resp = SimpleNamespace(message=SimpleNamespace(content=content))
        with patch('dbdb.core.utils.logos.chat', return_value=resp) as chat:
            result = logos.describe_logo(path, model='llava', name='GhostfaceDB')
        return result, chat

    def test_parses_mascot(self):
        result, chat = self._describe('{"description": "A blue elephant head.", "mascot": " Elephant "}')
        self.assertEqual(result, {'description': 'A blue elephant head.', 'mascot': 'elephant'})
        message = chat.call_args.kwargs['messages'][0]
        self.assertIn('GhostfaceDB', message['content'])
        self.assertEqual(len(message['images']), 1)
        self.assertEqual(chat.call_args.kwargs['format'], logos.LOGO_DESCRIPTION_SCHEMA)

    def test_non_animal_mascot(self):
        result, chat = self._describe('{"description": "A blue feather.", "mascot": "Feather."}')
        self.assertEqual(result['mascot'], 'feather')
        self.assertIn('feather', chat.call_args.kwargs['messages'][0]['content'])

    def test_no_mascot(self):
        result, _ = self._describe('<think>hmm</think>{"description": "Blue wordmark.", "mascot": "none"}')
        self.assertEqual(result, {'description': 'Blue wordmark.', 'mascot': ''})

    def test_invalid_json_raises(self):
        with self.assertRaises(ValueError):
            self._describe('not json')


class LogoModelTestCase(_MediaRootMixin, TestCase):

    def test_identical_contents_share_one_logo(self):
        data = _png_bytes([(RED, 30), (GREEN, 20)])
        first, created1 = self._logo(data, 'rza.png')
        second, created2 = self._logo(data, 'gza.png')
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Logo.objects.count(), 1)

    def test_different_contents_create_new_logo(self):
        self._logo(_png_bytes([(RED, 30)]))
        self._logo(_png_bytes([(BLUE, 30)]))
        self.assertEqual(Logo.objects.count(), 2)

    def test_metadata_extracted_on_create(self):
        data = _png_bytes([(RED, 30), (GREEN, 20), (BLUE, 10)])
        logo, _ = self._logo(data)
        self.assertEqual(logo.hash, logos.file_hash(BytesIO(data)))
        self.assertEqual(logo.filesize, len(data))
        self.assertEqual((logo.width, logo.height), (60, 60))
        self.assertEqual(logo.colors, [logos.color_to_hex(c) for c in (RED, GREEN, BLUE)])
        self.assertEqual(logo.ext, 'PNG')


class LogoDeletionTestCase(_MediaRootMixin, TestCase):

    fixtures = ['adminuser.json']

    def _system(self, name, logo):
        system = System.objects.create(name=name, slug=name.lower())
        SystemVersion.objects.create(system=system, logo=logo, is_current=True, approved=True,
                                     creator=get_user_model().objects.get(username='admin'))
        return system

    def test_shared_logo_kept_until_last_user_deleted(self):
        logo, _ = self._logo(_png_bytes([(RED, 30)]))
        path = logo.image.path
        raekwon = self._system('RaekwonDB', logo)
        masta = self._system('MastaKillaDB', logo)

        raekwon.delete()
        self.assertTrue(Logo.objects.filter(pk=logo.pk).exists())
        self.assertTrue(os.path.exists(path))

        masta.delete()
        self.assertFalse(Logo.objects.filter(pk=logo.pk).exists())
        self.assertFalse(os.path.exists(path))

    def test_logo_used_by_organization_is_kept(self):
        logo, _ = self._logo(_png_bytes([(GREEN, 30)]))
        Organization.objects.create(name='Shaolin Holdings', slug='shaolin-holdings', logo=logo)
        self._system('InspectahDB', logo).delete()
        self.assertTrue(Logo.objects.filter(pk=logo.pk).exists())


class ExtractLogoInfoCommandTestCase(_MediaRootMixin, TestCase):

    fixtures = ['adminuser.json']

    def setUp(self):
        super().setUp()
        self.logo, _ = self._logo(_png_bytes([(RED, 30), (BLUE, 20)]))
        # Simulate a logo migrated from LogoMixin: only color1 known
        Logo.objects.filter(pk=self.logo.pk).update(color2=None, color3=None)
        system = System.objects.create(name='CappadonnaDB', slug='cappadonnadb')
        SystemVersion.objects.create(system=system, logo=self.logo, is_current=True, approved=True,
                                     creator=get_user_model().objects.get(username='admin'))

    def _run(self, *args, description=None):
        description = description or {'description': 'A red bird.', 'mascot': 'bird'}
        with patch('dbdb.core.management.commands.extract_logo_info.logos.describe_logo',
                   return_value=description) as describe:
            call_command('extract_logo_info', *args, stdout=StringIO())
        self.logo.refresh_from_db()
        return describe

    def test_fills_colors_and_description(self):
        describe = self._run('cappadonna')
        describe.assert_called_once()
        self.assertEqual(describe.call_args.kwargs['name'], 'CappadonnaDB')
        self.assertEqual(self.logo.colors, [logos.color_to_hex(RED), logos.color_to_hex(BLUE)])
        self.assertEqual((self.logo.description, self.logo.mascot), ('A red bird.', 'bird'))

    def test_skip_describe(self):
        describe = self._run('--skip-describe')
        describe.assert_not_called()
        self.assertEqual(self.logo.description, '')

    def test_existing_description_kept_without_force(self):
        Logo.objects.filter(pk=self.logo.pk).update(description='Kept.', mascot='seal')
        describe = self._run()
        describe.assert_not_called()
        self.assertEqual((self.logo.description, self.logo.mascot), ('Kept.', 'seal'))

        self._run('--force')
        self.assertEqual((self.logo.description, self.logo.mascot), ('A red bird.', 'bird'))

    def test_multiple_systems(self):
        other, _ = self._logo(_png_bytes([(GREEN, 30)]), 'streetlife.png')
        system = System.objects.create(name='StreetlifeDB', slug='streetlifedb')
        SystemVersion.objects.create(system=system, logo=other, is_current=True, approved=True,
                                     creator=get_user_model().objects.get(username='admin'))
        unrelated, _ = self._logo(_png_bytes([(BLUE, 30)]), 'unrelated.png')

        describe = self._run('cappadonna', str(system.id))
        self.assertEqual(describe.call_count, 2)
        self.assertEqual({c.kwargs['name'] for c in describe.call_args_list}, {'CappadonnaDB', 'StreetlifeDB'})
        unrelated.refresh_from_db()
        self.assertEqual(unrelated.description, '')

    def test_unmatched_system_raises_before_processing(self):
        with self.assertRaisesMessage(CommandError, 'No system found matching: nonexistent'):
            self._run('cappadonna', 'nonexistent')
        self.logo.refresh_from_db()
        self.assertEqual(self.logo.description, '')


class SystemLogosViewTestCase(_MediaRootMixin, TestCase):

    fixtures = ['adminuser.json']

    def test_shows_hash_and_colors_once_per_logo(self):
        logo, _ = self._logo(_png_bytes([(RED, 30), (GREEN, 20), (BLUE, 10)]))
        system = System.objects.create(name='U-GodDB', slug='u-goddb')
        admin = get_user_model().objects.get(username='admin')
        # Two revisions sharing the same Logo produce a single row
        SystemVersion.objects.create(system=system, logo=logo, approved=True, creator=admin)
        SystemVersion.objects.create(system=system, logo=logo, approved=True, is_current=True, creator=admin)

        response = self.client.get(reverse('system_logos', args=['u-goddb']))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['versions']), 1)
        self.assertContains(response, logo.hash[:12])
        self.assertContains(response, f'title="SHA-256: {logo.hash}"')
        for color in logo.colors:
            self.assertContains(response, color)


class LogoPagesRenderTestCase(_MediaRootMixin, TestCase):
    """Pages that display logos render the shared Logo's image."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        super().setUp()
        self.logo, _ = self._logo(_png_bytes([(RED, 30)]), 'sqlite.png')
        sv = SystemVersion.objects.get(system__slug='sqlite', is_current=True)
        sv.logo = self.logo
        sv.save()
        self.org = Organization.objects.create(name='Wu-Tang Financial', slug='wu-tang-financial', logo=self.logo)
        sv.developer_orgs.add(self.org)

    def _get(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response

    def test_pages_render_logo(self):
        for url in (reverse('system', args=['sqlite']), reverse('browse'),
                    reverse('organization', args=['wu-tang-financial']),
                    reverse('system_logos', args=['sqlite'])):
            response = self._get(url)
            self.assertContains(response, 'logos/sqlite', msg_prefix=url)

    def test_other_pages_render(self):
        self._get(reverse('home'))
        self._get(reverse('recent'))


class SystemEditLogoUploadTestCase(_MediaRootMixin, TestCase):
    """The system edit form turns an uploaded file into a deduplicated Logo."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.get(username='admin'))
        self.system = System.objects.get(slug='sqlite')

    def _post(self, **extra):
        data = {'name': self.system.name, 'slug': self.system.slug, 'comment': ''}
        for prefix in ('acquisitions', 'developer_orgs', 'coding_agents'):
            data.update({f'{prefix}-TOTAL_FORMS': '0', f'{prefix}-INITIAL_FORMS': '0',
                         f'{prefix}-MIN_NUM_FORMS': '0', f'{prefix}-MAX_NUM_FORMS': '1000'})
        data.update(extra)
        response = self.client.post(reverse('system_edit', args=[self.system.slug]), data=data)
        self.assertEqual(response.status_code, 302, "Edit form was not accepted")
        return SystemVersion.objects.get(system=self.system, is_current=True)

    def test_upload_reuses_logo_with_identical_contents(self):
        data = _png_bytes([(GREEN, 30)])
        existing, _ = self._logo(data, 'masta_killa.png')
        current = self._post(logo=ContentFile(data, name='sqlite.png'))
        self.assertEqual(current.logo_id, existing.pk)
        self.assertEqual(Logo.objects.count(), 1)

    def test_upload_new_logo_then_keep_and_clear(self):
        current = self._post(logo=ContentFile(_png_bytes([(RED, 30)]), name='sqlite.png'))
        logo = current.logo
        self.assertIsNotNone(logo)

        # Editing without uploading keeps the same Logo on the new revision
        self.assertEqual(self._post().logo_id, logo.pk)

        # Clearing removes it from the new revision, while older revisions keep it
        self.assertIsNone(self._post(**{'logo-clear': 'on'}).logo_id)
        self.assertTrue(Logo.objects.filter(pk=logo.pk).exists())
