"""Tests for the shared Logo model, logo utilities, and extract_logo_info."""
import os
import shutil
import tempfile
import urllib.parse
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from dbdb.core.models import Attribute, AttributeOption, Logo, Organization, System, SystemVersion
from dbdb.core.utils import logos
from dbdb.core.utils.searchtext import generate_searchtext
from dbdb.core.views import ogimage

RED, GREEN, BLUE = (220, 20, 30), (20, 180, 40), (30, 60, 220)


def _category(slug):
    """A logo mascot category (seeded by migration 0102 / the core_attributes fixture)."""
    if not slug:
        return None
    return AttributeOption.objects.get(attribute__slug=logos.MASCOT_ATTRIBUTE_SLUG, slug=slug)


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


_ILLUSTRATOR_SVG = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd" [
	<!ENTITY ns_extend "http://ns.adobe.com/Extensibility/1.0/">
	<!ENTITY ns_ai "http://ns.adobe.com/AdobeIllustrator/10.0/">
]>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:x="&ns_extend;" xmlns:i="&ns_ai;" width="120px" height="40px">
<rect width="120" height="40" fill="#dc141e"/>
</svg>
"""


class SvgEntityTestCase(_MediaRootMixin, TestCase):
    """SVGs with DOCTYPE entities (e.g. Adobe Illustrator exports) render without unsafe mode."""

    def _write(self, content, name='ghostface.svg'):
        path = os.path.join(self.media, name)
        with open(path, 'w') as fh:
            fh.write(content)
        return path

    def test_illustrator_svg_renders(self):
        path = self._write(_ILLUSTRATOR_SVG)
        self.assertEqual(logos.extract_dimensions(path), (120, 40))
        self.assertEqual(logos.color_to_hex(logos.extract_colors(path)[0]), '#dc141e')
        svg = logos.read_svg(path)
        self.assertNotIn(b'<!DOCTYPE', svg)
        self.assertIn(b'xmlns:i="http://ns.adobe.com/AdobeIllustrator/10.0/"', svg)

    def test_svg_without_doctype_is_unchanged(self):
        content = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'
        self.assertEqual(logos.read_svg(self._write(content)), content.encode())

    def test_external_and_nested_entities_are_not_expanded(self):
        external = self._write(
            '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY secret SYSTEM "file:///etc/passwd">]>'
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><text>&secret;</text></svg>',
            'external.svg')
        self.assertIn(b'&secret;', logos.read_svg(external))
        with self.assertRaises(Exception):
            logos.load_image(external)
        nested = self._write(
            '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "ha"><!ENTITY b "&a;&a;">]>'
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><text>&b;</text></svg>',
            'nested.svg')
        self.assertIn(b'&b;', logos.read_svg(nested))


class SvgCleanupTestCase(_MediaRootMixin, TestCase):
    """read_svg()/svg_to_png() clean up broken markup and never render in unsafe mode."""

    def _write(self, content, name='method_man.svg'):
        path = os.path.join(self.media, name)
        with open(path, 'w') as fh:
            fh.write(content)
        return path

    def test_null_attributes_and_empty_use_are_removed(self):
        path = self._write(
            '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><defs><circle id="b" r="5"/></defs>'
            '<use transform="translate(5,5)" fill="#fff"/>'
            '<rect width="40" height="20" fill="#1e3cdc" stroke-opacity="null"/></svg>')
        svg = logos.read_svg(path)
        self.assertNotIn(b'"null"', svg)
        self.assertNotIn(b'<use', svg)
        # Without the cleanup, cairosvg recurses forever on the href-less <use/>
        self.assertEqual(logos.color_to_hex(logos.extract_colors(path)[0]), '#1e3cdc')

    def test_internal_references_are_kept(self):
        # A gradient that inherits its stops via href="#A" must still render in safe mode
        path = self._write(
            '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><defs>'
            '<linearGradient id="A"><stop offset="0" stop-color="#dc141e"/><stop offset="1" stop-color="#dc141e"/>'
            '</linearGradient><linearGradient href="#A" id="B"/></defs>'
            '<rect width="40" height="20" fill="url(#B)"/></svg>')
        self.assertEqual(logos.color_to_hex(logos.extract_colors(path)[0]), '#dc141e')

    def test_unsafe_mode_is_refused(self):
        path = self._write('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>')
        with self.assertRaises(ValueError):
            logos.svg_to_png(path, unsafe=True)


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
        self.assertEqual(result, {'description': 'A blue elephant head.', 'mascot': 'elephant',
                                  'mascot_category': ''})
        message = chat.call_args.kwargs['messages'][0]
        self.assertIn('GhostfaceDB', message['content'])
        self.assertEqual(len(message['images']), 1)
        self.assertEqual(chat.call_args.kwargs['format']['required'], ['description', 'mascot', 'mascot_category'])

    def test_non_animal_mascot(self):
        result, chat = self._describe('{"description": "A blue feather.", "mascot": "Feather."}')
        self.assertEqual(result['mascot'], 'feather')
        self.assertIn('feather', chat.call_args.kwargs['messages'][0]['content'])

    def test_text_only_logo_is_wordmark(self):
        # The model may answer 'text' and pick another category; both are normalized to wordmark
        result, chat = self._describe(
            '{"description": "Black text TAJO.", "mascot": "Text", "mascot_category": "letter"}')
        self.assertEqual((result['mascot'], result['mascot_category']), ('wordmark', 'wordmark'))
        self.assertIn('set \'mascot\' to "wordmark"', chat.call_args.kwargs['messages'][0]['content'])
        self.assertIn('- wordmark: The logo is only text', chat.call_args.kwargs['messages'][0]['content'])

    def test_no_mascot(self):
        result, _ = self._describe('<think>hmm</think>{"description": "Blue wordmark.", "mascot": "none"}')
        self.assertEqual(result, {'description': 'Blue wordmark.', 'mascot': '', 'mascot_category': ''})

    def test_invalid_json_raises(self):
        with self.assertRaises(ValueError):
            self._describe('not json')

    def test_parses_category(self):
        result, chat = self._describe(
            '{"description": "A goshawk.", "mascot": "goshawk", "mascot_category": "Bird"}')
        self.assertEqual((result['mascot'], result['mascot_category']), ('goshawk', 'bird'))
        enum = chat.call_args.kwargs['format']['properties']['mascot_category']['enum']
        self.assertEqual(len(enum), 22)  # 21 seeded categories plus '' for no mascot
        self.assertIn('other-animal', enum)
        # The option descriptions are the examples given to the model
        self.assertIn('- bird: Any kind of bird', chat.call_args.kwargs['messages'][0]['content'])

    def test_categories_come_from_database(self):
        mascot = Attribute.objects.get(slug=logos.MASCOT_ATTRIBUTE_SLUG)
        AttributeOption.objects.create(attribute=mascot, slug='cartoon', name='Cartoon',
                                       description='A cartoon character.')
        _category('bird').delete()
        result, chat = self._describe('{"description": "x", "mascot": "goshawk", "mascot_category": "bird"}')
        enum = chat.call_args.kwargs['format']['properties']['mascot_category']['enum']
        self.assertIn('cartoon', enum)
        self.assertNotIn('bird', enum)
        self.assertIn('- cartoon: A cartoon character.', chat.call_args.kwargs['messages'][0]['content'])
        self.assertEqual(result['mascot_category'], '')  # 'bird' is no longer a category

    def test_cylinder_becomes_database(self):
        result, chat = self._describe(
            '{"description": "A cylinder.", "mascot": "Cylinder", "mascot_category": "shape"}')
        self.assertEqual(result['mascot'], 'database')
        self.assertIn('set \'mascot\' to "database"', chat.call_args.kwargs['messages'][0]['content'])

    def test_unknown_or_orphan_category_is_blank(self):
        result, _ = self._describe('{"description": "x", "mascot": "goshawk", "mascot_category": "raptors"}')
        self.assertEqual(result['mascot_category'], '')
        result, _ = self._describe('{"description": "x", "mascot": "", "mascot_category": "bird"}')
        self.assertEqual(result['mascot_category'], '')


class CategorizeMascotTestCase(TestCase):
    """Text-only backfill of mascot_category from a stored mascot and description."""

    def _categorize(self, content, mascot='crane', description='A crane bird in flight.'):
        resp = SimpleNamespace(message=SimpleNamespace(content=content))
        with patch('dbdb.core.utils.logos.chat', return_value=resp) as chat:
            return logos.categorize_mascot(mascot, description, model='qwen'), chat

    def test_uses_mascot_and_description_without_image(self):
        category, chat = self._categorize('{"mascot_category": "bird"}')
        self.assertEqual(category, 'bird')
        message = chat.call_args.kwargs['messages'][0]
        self.assertNotIn('images', message)
        self.assertIn('"crane"', message['content'])
        self.assertIn('A crane bird in flight.', message['content'])

    def test_wordmark_skips_model(self):
        category, chat = self._categorize('{"mascot_category": "bird"}', mascot='wordmark')
        self.assertEqual(category, 'wordmark')
        chat.assert_not_called()

    def test_no_mascot_skips_model(self):
        category, chat = self._categorize('{"mascot_category": "bird"}', mascot='none')
        self.assertEqual(category, '')
        chat.assert_not_called()


class DisplayMascotTestCase(TestCase):

    def test_display_mascot(self):
        self.assertEqual(logos.display_mascot('goshawk', 'bird', 'Bird'), 'goshawk')
        self.assertEqual(logos.display_mascot('bird', 'bird', 'Bird'), '')
        self.assertEqual(logos.display_mascot('wordmark', 'wordmark', 'Wordmark'), '')
        self.assertEqual(logos.display_mascot('S', 'letter', 'Letter'), '')
        self.assertEqual(logos.display_mascot('feather'), 'feather')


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
        description = description or {'description': 'A red bird.', 'mascot': 'bird', 'mascot_category': 'bird'}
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
        self.assertEqual(self.logo.mascot_category, _category('bird'))

    def _categorize(self, *args):
        with patch('dbdb.core.management.commands.extract_logo_info.logos.categorize_mascot',
                   return_value='database') as categorize, \
             patch('dbdb.core.management.commands.extract_logo_info.logos.describe_logo') as describe:
            call_command('extract_logo_info', '--categorize-only', *args, stdout=StringIO())
        describe.assert_not_called()
        self.logo.refresh_from_db()
        return categorize

    def test_categorize_only_backfills_and_renames_cylinder(self):
        Logo.objects.filter(pk=self.logo.pk).update(description='A blue cylinder.', mascot='cylinder')
        categorize = self._categorize()
        self.assertEqual(categorize.call_args.args, ('database', 'A blue cylinder.'))
        self.assertEqual((self.logo.mascot, self.logo.mascot_category), ('database', _category('database')))

    def test_categorize_only_skips_categorized_and_mascotless_without_force(self):
        Logo.objects.filter(pk=self.logo.pk).update(mascot='seal', mascot_category=_category('mammal'))
        self._logo(_png_bytes([(GREEN, 30)]), 'wordmark.png')  # no mascot: never categorized
        self._categorize().assert_not_called()
        self.assertEqual(self._categorize('--force').call_count, 1)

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


    def test_letter_mascot_not_shown(self):
        logo, _ = self._logo(_png_bytes([(RED, 30)]))
        Logo.objects.filter(pk=logo.pk).update(mascot='S', mascot_category=_category('letter'))
        system = System.objects.create(name='Cappadonna DB', slug='cappadonna-db')
        admin = get_user_model().objects.get(username='admin')
        SystemVersion.objects.create(system=system, logo=logo, approved=True, is_current=True, creator=admin)
        response = self.client.get(reverse('system_logos', args=['cappadonna-db']))
        self.assertContains(response, 'href="/browse?mascot=letter"')
        self.assertNotContains(response, 'S <span class="text-body-secondary mx-1">')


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


class BrowseMascotFilterTestCase(_MediaRootMixin, TestCase):
    """BrowseView filters by Logo.mascot_category, with '!' negation and '*' existence."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        super().setUp()
        admin = get_user_model().objects.get(username='admin')
        self.slugs = {}
        for name, color, mascot, category in (('RZA DB', RED, 'goshawk', 'bird'),
                                              ('GZA DB', GREEN, 'hummingbird', 'bird'),
                                              ('U-God DB', BLUE, 'database', 'database'),
                                              ('Masta Killa DB', (0, 0, 0), 'wordmark', 'wordmark'),
                                              ('Cappadonna DB', (0, 200, 200), 'S', 'letter'),
                                              ('Inspectah Deck DB', (200, 200, 0), '', '')):
            logo, _ = self._logo(_png_bytes([(color, 30)]), f'{name}.png')
            Logo.objects.filter(pk=logo.pk).update(mascot=mascot, mascot_category=_category(category))
            system = System.objects.create(name=name, slug=name.lower().replace(' ', '-'))
            SystemVersion.objects.create(system=system, logo=logo, is_current=True, approved=True, creator=admin)
            self.slugs[name] = system.slug

    def _browse(self, query):
        response = self.client.get(reverse('browse') + '?' + query)
        self.assertEqual(response.status_code, 200)
        return {r['slug'] for r in response.context['results']}, response.context['title']

    def test_category_matches_every_kind(self):
        slugs, title = self._browse('mascot=bird')
        self.assertEqual(slugs, {self.slugs['RZA DB'], self.slugs['GZA DB']})
        self.assertIn('Bird Logo Mascot', title)

    def test_negation(self):
        slugs, title = self._browse('mascot=!bird')
        self.assertTrue({self.slugs['U-God DB'], self.slugs['Inspectah Deck DB'], 'sqlite'} <= slugs)
        self.assertFalse({self.slugs['RZA DB'], self.slugs['GZA DB']} & slugs)
        self.assertIn('without a Bird Logo Mascot', title)

    def test_multiple_categories_and_existence(self):
        slugs, _ = self._browse('mascot=bird&mascot=database&search_op=or')
        self.assertEqual(slugs, {self.slugs['RZA DB'], self.slugs['GZA DB'], self.slugs['U-God DB']})
        slugs, _ = self._browse('mascot=*')
        self.assertEqual(slugs, {self.slugs['RZA DB'], self.slugs['GZA DB'], self.slugs['U-God DB'],
                                 self.slugs['Masta Killa DB'], self.slugs['Cappadonna DB']})

    def test_wordmark_in_mascot_column(self):
        response, cells = self._mascot_cells('mascot=wordmark')
        self.assertEqual(set(cells), {self.slugs['Masta Killa DB']})
        self.assertEqual(cells[self.slugs['Masta Killa DB']]['category'], 'Wordmark')
        self.assertContains(response, '<i class="fa-solid fa-signature"></i>Wordmark', html=False)

    def test_letter_mascot_hidden_in_mascot_column(self):
        _, cells = self._mascot_cells('mascot=letter')
        self.assertEqual(cells[self.slugs['Cappadonna DB']]['name'], '')
        self.assertEqual(cells[self.slugs['Cappadonna DB']]['category'], 'Letter')

    def test_filter_panel_lists_categories(self):
        response = self.client.get(reverse('browse'))
        self.assertContains(response, 'Logo Mascot')
        self.assertContains(response, 'Other Animal')
        # The fixture's options line up with the ones the migration seeded (no duplicates)
        self.assertEqual(len(response.context['filtergroups'][
            [g.id for g in response.context['filtergroups']].index('mascot')].choices), 21)

    def _mascot_cells(self, query):
        response = self.client.get(reverse('browse') + '?' + query)
        self.assertEqual(response.status_code, 200)
        cells = {}
        for r in response.context['results']:
            col = [c for c in r['col_values'] if c['type'] == 'mascot']
            self.assertEqual(len(col), 1, r['slug'])
            cells[r['slug']] = col[0]['data']
        return response, cells

    def test_mascot_column(self):
        response, cells = self._mascot_cells('cols=logo-mascot')
        self.assertEqual(cells[self.slugs['RZA DB']], {
            'name': 'goshawk', 'category': 'Bird', 'slug': 'bird',
            'icon': 'fa-solid fa-crow', 'sort': 'Bird goshawk'})
        # A mascot that only repeats its category is shown once, as the category
        self.assertEqual(cells[self.slugs['U-God DB']]['name'], '')
        self.assertIsNone(cells[self.slugs['Inspectah Deck DB']])
        self.assertContains(response, 'title="Goshawk: browse databases with a Bird logo mascot"')
        self.assertNotContains(response, '<div>Goshawk</div>', html=False)
        self.assertContains(response, '?mascot=bird"')
        self.assertContains(response, '<i class="fa-solid fa-crow"></i>Bird', html=False)

    def test_mascot_filter_shows_column(self):
        _, cells = self._mascot_cells('mascot=bird')
        self.assertEqual(cells[self.slugs['GZA DB']]['name'], 'hummingbird')

    def test_og_image_has_category_icon(self):
        response = self.client.get(reverse('browse') + '?mascot=bird')
        og_url = response.context['meta'].image
        self.assertIn('mascot=bird', og_url)
        self.assertIn('Bird', urllib.parse.parse_qs(urllib.parse.urlsplit(og_url).query)['title'][0])
        # No icon for a negated or multi-category browse
        for query in ('mascot=!bird', 'mascot=bird&mascot=fish'):
            response = self.client.get(reverse('browse') + '?' + query)
            self.assertNotIn('mascot=', response.context['meta'].image)

    def test_og_image_renders_icon(self):
        path = reverse('og_image_search')
        plain = self.client.get(path, {'title': 'Birds', 'n': 2})
        with patch('dbdb.core.views.ogimage._render_fa_icon', wraps=ogimage._render_fa_icon) as render:
            iconic = self.client.get(path, {'title': 'Birds', 'n': 2, 'mascot': 'bird'})
        self.assertEqual((plain.status_code, iconic.status_code), (200, 200))
        self.assertEqual(iconic['Content-Type'], 'image/png')
        render.assert_called_once()
        self.assertEqual(render.call_args.args[0], 'fa-solid fa-crow')


class LogoAdminCategoryActionTestCase(_MediaRootMixin, TestCase):
    """The Logo admin changelist can set or clear the Logo Category in bulk."""

    fixtures = ['adminuser.json']

    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.get(username='admin'))
        self.url = reverse('admin:core_logo_changelist')
        self.rza, _ = self._logo(_png_bytes([(RED, 30)]), 'rza.png')
        self.gza, _ = self._logo(_png_bytes([(GREEN, 30)]), 'gza.png')
        self.odb, _ = self._logo(_png_bytes([(BLUE, 30)]), 'odb.png')

    def _run(self, action, *logos_):
        return self.client.post(self.url, {'action': action,
                                           '_selected_action': [l.pk for l in logos_]})

    def test_dropdown_lists_every_category(self):
        response = self.client.get(self.url)
        for option in AttributeOption.objects.filter(attribute__slug=logos.MASCOT_ATTRIBUTE_SLUG):
            self.assertContains(response, f'value="set_mascot_category_{option.slug}"')
            self.assertContains(response, f'Set Logo Category → {option.name}')
        self.assertContains(response, 'value="clear_mascot_category"')

    def test_set_category_on_selected_logos(self):
        response = self._run('set_mascot_category_bird', self.rza, self.gza)
        self.assertEqual(response.status_code, 302)
        for logo in (self.rza, self.gza):
            logo.refresh_from_db()
            self.assertEqual(logo.mascot_category, _category('bird'))
        self.odb.refresh_from_db()
        self.assertIsNone(self.odb.mascot_category)

    def test_new_category_gets_an_action(self):
        attribute = Attribute.objects.get(slug=logos.MASCOT_ATTRIBUTE_SLUG)
        AttributeOption.objects.create(attribute=attribute, slug='killer-bee', name='Killer Bee')
        self._run('set_mascot_category_killer-bee', self.odb)
        self.odb.refresh_from_db()
        self.assertEqual(self.odb.mascot_category.slug, 'killer-bee')

    def test_clear_category(self):
        Logo.objects.update(mascot_category=_category('wordmark'))
        self._run('clear_mascot_category', self.rza)
        self.rza.refresh_from_db()
        self.gza.refresh_from_db()
        self.assertIsNone(self.rza.mascot_category)
        self.assertEqual(self.gza.mascot_category, _category('wordmark'))


class SystemViewLogoMascotTestCase(_MediaRootMixin, TestCase):
    """The system page factbox shows the logo mascot and its category."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        super().setUp()
        self.logo, _ = self._logo(_png_bytes([(RED, 30)]), 'sqlite.png')
        sv = SystemVersion.objects.get(system__slug='sqlite', is_current=True)
        sv.logo = self.logo
        sv.save()
        self.url = reverse('system', args=['sqlite'])

    def _set(self, mascot, category):
        Logo.objects.filter(pk=self.logo.pk).update(mascot=mascot, mascot_category=_category(category))
        return self.client.get(self.url)

    def test_mascot_with_category_link(self):
        response = self._set('database cylinder', 'object')
        self.assertContains(response, '<dt>Logo Mascot</dt>')
        self.assertContains(response, 'Database Cylinder <span class="text-body-secondary mx-1">&middot;</span>')
        self.assertContains(response, 'href="/browse?mascot=object"')
        self.assertContains(response, _category('object').icon)
        self.assertContains(response, 'With a Object Logo Mascot')

    def test_wordmark_not_repeated(self):
        response = self._set('wordmark', 'wordmark')
        self.assertContains(response, 'href="/browse?mascot=wordmark"')
        self.assertContains(response, 'fa-signature')
        self.assertNotContains(response, 'Wordmark <span class="text-body-secondary mx-1">')

    def test_letter_mascot_not_shown(self):
        response = self._set('S', 'letter')
        self.assertContains(response, 'href="/browse?mascot=letter"')
        self.assertNotContains(response, 'S <span class="text-body-secondary mx-1">')

    def test_hidden_without_category(self):
        response = self._set('feather', '')
        self.assertNotContains(response, '<dt>Logo Mascot</dt>')


class SearchTextLogoTestCase(_MediaRootMixin, TestCase):
    """generate_searchtext includes the logo's mascot, category and description."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        super().setUp()
        self.version = SystemVersion.objects.get(system__slug='sqlite', is_current=True)

    def test_includes_logo_info(self):
        logo, _ = self._logo(_png_bytes([(RED, 30)]), 'sqlite.png')
        Logo.objects.filter(pk=logo.pk).update(
            mascot='killer bee', mascot_category=_category('insect'),
            description='A yellow killer bee hovering over the Shaolin temple.')
        SystemVersion.objects.filter(pk=self.version.pk).update(logo=logo)
        text = generate_searchtext(SystemVersion.objects.get(pk=self.version.pk))
        self.assertIn('killer bee', text)
        self.assertIn(_category('insect').name, text)
        self.assertIn('hovering over the Shaolin temple', text)

    def test_without_logo(self):
        SystemVersion.objects.filter(pk=self.version.pk).update(logo=None)
        text = generate_searchtext(SystemVersion.objects.get(pk=self.version.pk))
        self.assertIn('SQLite', text)


class LogoAdminUploadTestCase(_MediaRootMixin, TestCase):
    """Adding or replacing a Logo's image in the admin stores the file and its metadata."""

    fixtures = ['adminuser.json']

    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.get(username='admin'))

    def _upload(self, url, data, name, **extra):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(url, {'image': SimpleUploadedFile(name, data, content_type='image/png'),
                                      'description': '', 'mascot': '', **extra})

    def test_add_stores_file_and_metadata(self):
        data = _png_bytes([(RED, 30), (GREEN, 30)])
        # As from the "+" next to a Logo field (the request in the original error)
        response = self._upload(reverse('admin:core_logo_add') + '?_to_field=id&_popup=1', data, 'haveli.png',
                                _popup='1', _to_field='id')
        self.assertEqual(response.status_code, 200)  # the popup's closing page
        logo = Logo.objects.get()
        self.assertEqual(logo.image.name, 'logos/haveli.png')
        self.assertTrue(os.path.exists(logo.image.path))
        self.assertEqual(logo.hash, logos.file_hash(ContentFile(data)))
        self.assertEqual((logo.width, logo.height, logo.filesize), (60, 60, len(data)))
        self.assertIsNotNone(logo.color1)

    def test_change_replaces_file_and_metadata(self):
        logo, _ = self._logo(_png_bytes([(RED, 30)]), 'rza.png')
        data = _png_bytes([(BLUE, 30)], size=(40, 20))
        response = self._upload(reverse('admin:core_logo_change', args=[logo.pk]), data, 'gza.png')
        self.assertEqual(response.status_code, 302)
        logo.refresh_from_db()
        self.assertEqual(logo.image.name, 'logos/gza.png')
        self.assertEqual(logo.hash, logos.file_hash(ContentFile(data)))
        self.assertEqual((logo.width, logo.height), (40, 20))

    def test_duplicate_contents_rejected(self):
        data = _png_bytes([(RED, 30)])
        existing, _ = self._logo(data, 'rza.png')
        response = self._upload(reverse('admin:core_logo_add'), data, 'copy.png')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'An identical logo already exists')
        self.assertContains(response, reverse('admin:core_logo_change', args=[existing.pk]))
        self.assertEqual(Logo.objects.count(), 1)
