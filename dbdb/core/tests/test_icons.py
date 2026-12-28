import json
import os
import shutil
import tempfile
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from dbdb.core.utils.icons import IconError, build_icons, parse_icon
from dbdb.core.views import ogimage

SVG_NS = 'xmlns="http://www.w3.org/2000/svg"'
SQUARE = f'<svg {SVG_NS} viewBox="0 0 24 24"><path d="M2 2h20v20H2z"/></svg>'


class ParseIconTestCase(SimpleTestCase):

    def test_keeps_only_viewbox_and_path(self):
        svg = (
            f'<svg {SVG_NS} xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
            'viewBox="0 0 24 24" width="48" onload="alert(1)">'
            '<title>Raekwon</title><style>path{fill:red}</style>'
            '<script>alert(1)</script><inkscape:grid/>'
            '<g><path fill="#ff0000" style="stroke-width:2" onclick="x()" d="M2 2 L22 2 L12 20 Z"/></g>'
            '<path fill="none" d="M0 0h24v24H0z"/>'
            '</svg>'
        )
        icon = parse_icon('raekwon', svg.encode())
        self.assertEqual(icon.view_box, (0, 0, 24, 24))
        self.assertEqual(icon.path, 'M2 2 L22 2 L12 20 Z')
        out = icon.to_svg()
        for bad in ('script', 'alert', 'style', 'onclick', 'onload', 'ff0000', 'Raekwon'):
            self.assertNotIn(bad, out)

    def test_multiple_paths_are_combined(self):
        svg = f'<svg {SVG_NS} viewBox="0 0 10 10"><path d="M0 0h5v5H0z"/><path d="M5 5h5v5H5z"/></svg>'
        self.assertEqual(parse_icon('ghostface', svg.encode()).path, 'M0 0h5v5H0z M5 5h5v5H5z')

    def test_evenodd_fill_rule_is_kept(self):
        svg = f'<svg {SVG_NS} viewBox="0 0 10 10"><path fill-rule="evenodd" d="M0 0h10v10H0z M2 2h6v6H2z"/></svg>'
        icon = parse_icon('masta-killa', svg.encode())
        self.assertEqual(icon.fill_rule, 'evenodd')
        self.assertIn('fill-rule="evenodd"', icon.to_svg())
        self.assertEqual(icon.to_fa_entry()['svg']['custom']['fillRule'], 'evenodd')

    def test_transforms_are_applied(self):
        # Inkscape wraps layers in translate(); nested transforms compose with
        # the inner one applied first: (1,1) -> scale 2 -> (2,2) -> +(10,0)
        svg = (f'<svg {SVG_NS} viewBox="0 0 20 20"><g transform="translate(10,0)">'
               '<path transform="scale(2)" d="M1 1 L2 1 L2 2 Z"/></g></svg>')
        icon = parse_icon('gza', svg.encode())
        self.assertNotIn('transform', icon.to_svg())
        self.assertEqual(icon.path, 'M 12,2 L 14,2 L 14,4 Z')

    def test_transformed_coordinates_are_rounded(self):
        svg = (f'<svg {SVG_NS} viewBox="0 0 10 10"><g transform="translate(-0.123456,0.5)">'
               '<path d="M1 1 h-1.5 v2 z"/></g></svg>')
        self.assertEqual(parse_icon('cappadonna', svg.encode()).path, 'M 0.877,1.5 l -1.5,0 l 0,2 z')

    def test_basic_shapes_become_paths(self):
        svg = (f'<svg {SVG_NS} viewBox="0 0 20 20">'
               '<rect x="1" y="2" width="3" height="4"/>'
               '<circle cx="10" cy="10" r="2"/>'
               '<polygon points="0,0 1,0 1,1"/></svg>')
        path = parse_icon('inspectah-deck', svg.encode()).path
        self.assertTrue(path.startswith('M 1,2 L 4,2 L 4,6 L 1,6 Z M 12,10 A 2,2 0 0,1 10,12'), path)
        self.assertTrue(path.endswith('M 0,0 L 1,0 L 1,1 Z'), path)
        self.assertNotIn('E-', path)  # float noise from arcs is rounded away

    def test_fill_is_inherited(self):
        # The root fill="none" hides unfilled children; children with their own fill count
        svg = (f'<svg {SVG_NS} viewBox="0 0 10 10" fill="none">'
               '<path d="M0 0h1v1z"/><g style="fill:#334155"><path d="M5 5h1v1z"/></g></svg>')
        self.assertEqual(parse_icon('streetlife', svg.encode()).path, 'M5 5h1v1z')

    def test_fully_transparent_shapes_are_skipped(self):
        svg = (f'<svg {SVG_NS} viewBox="0 0 10 10"><path opacity="0" d="M0 0h9v9z"/>'
               '<path fill-opacity="1" d="M1 1h1v1z"/></svg>')
        self.assertEqual(parse_icon('ghostface', svg.encode()).path, 'M1 1h1v1z')

    def test_style_fill_overrides_attribute(self):
        svg = (f'<svg {SVG_NS} viewBox="0 0 10 10"><rect width="1" height="1" fill="#151524" style="fill:#000"/>'
               '<rect x="2" width="1" height="1" fill="#000"/></svg>')
        self.assertEqual(parse_icon('killah-priest', svg.encode()).path.count('Z'), 2)

    def test_viewbox_keeps_full_precision(self):
        svg = f'<svg {SVG_NS} viewBox="0 0 211.98046 230.22266"><path d="M0 0h1v1z"/></svg>'
        self.assertIn('viewBox="0 0 211.98046 230.22266"', parse_icon('rza', svg.encode()).to_svg())

    def test_viewbox_from_width_height(self):
        svg = f'<svg {SVG_NS} width="32px" height="16"><path d="M0 0h1v1z"/></svg>'
        self.assertEqual(parse_icon('rza', svg.encode()).view_box, (0, 0, 32, 16))

    def test_rejections(self):
        cases = {
            'text': (f'<svg {SVG_NS} viewBox="0 0 1 1"><text>Wu</text></svg>', 'Object to Path'),
            'stroke': (f'<svg {SVG_NS} viewBox="0 0 1 1"><path fill="none" stroke="#000" d="M0 0L1 1"/></svg>',
                       'Stroke to Path'),
            'bad-transform': (f'<svg {SVG_NS} viewBox="0 0 1 1"><g transform="wobble(2)"><path d="M0 0h1v1z"/></g></svg>',
                              'transform'),
            'nested-svg': (f'<svg {SVG_NS} viewBox="0 0 1 1"><svg><path d="M0 0h1v1z"/></svg></svg>',
                           'unsupported element'),
            'mixed': (f'<svg {SVG_NS} viewBox="0 0 1 1"><path d="M0 0h1v1z"/>'
                      '<path fill-rule="evenodd" d="M0 0h1v1z"/></svg>', 'fill-rule'),
            'empty': (f'<svg {SVG_NS} viewBox="0 0 1 1"><g/></svg>', 'no filled'),
            'no-viewbox': (f'<svg {SVG_NS}><path d="M0 0h1v1z"/></svg>', 'viewBox'),
            'bad-path': (f'<svg {SVG_NS} viewBox="0 0 1 1"><path d="M0 0&quot;);}}x{{"/></svg>',
                         'unexpected characters'),
            'multi-color': (f'<svg {SVG_NS} viewBox="0 0 1 1"><path fill="#FEFEFE" d="M0 0h1v1z"/>'
                            '<path fill="#171717" d="M0 0h1v1z"/></svg>', 'several fill colors'),
            'translucent': (f'<svg {SVG_NS} viewBox="0 0 1 1"><path d="M0 0h1v1z"/>'
                            '<path style="opacity:0.2" d="M0 0h1v1z"/></svg>', 'partly transparent'),
            'translucent-group': (f'<svg {SVG_NS} viewBox="0 0 1 1"><g fill-opacity="50%">'
                                  '<path d="M0 0h1v1z"/></g></svg>', 'partly transparent'),
            'line': (f'<svg {SVG_NS} viewBox="0 0 1 1"><line x2="1" y2="1"/></svg>', 'Stroke to Path'),
            'percent-rect': (f'<svg {SVG_NS} viewBox="0 0 1 1"><rect width="50%" height="1"/></svg>',
                             'plain numbers'),
            'not-svg': ('<html/>', 'not <svg>'),
            'entities': ('<!DOCTYPE svg [<!ENTITY x "y">]><svg/>', 'not a valid SVG'),
        }
        for label, (svg, message) in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(IconError, message):
                    parse_icon('u-god', svg.encode())

    def test_style_class_name_is_reserved(self):
        with self.assertRaisesRegex(IconError, 'reserved'):
            parse_icon('dbdbio', SQUARE.encode())

    def test_invalid_names(self):
        for name in ('Inspectah', 'cappa_donna', '-rza', 'a b', ''):
            with self.subTest(name):
                with self.assertRaisesRegex(IconError, 'invalid icon name'):
                    parse_icon(name, SQUARE.encode())


class BuildIconsTestCase(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src = os.path.join(self.tmp, 'src')
        os.makedirs(self.src)
        self.css = os.path.join(self.tmp, 'css', 'icons.css')
        self.json = os.path.join(self.tmp, 'fonts', 'custom-icons.json')
        self.override = override_settings(
            CUSTOM_ICONS_SRC_DIR=self.src, CUSTOM_ICONS_CSS=self.css, CUSTOM_ICONS_JSON=self.json)
        self.override.enable()
        self.addCleanup(self.override.disable)

    def _write(self, name, svg=SQUARE):
        with open(os.path.join(self.src, name), 'w') as f:
            f.write(svg)

    def test_build_writes_css_and_json(self):
        self._write('wu-tang.svg')
        self._write('notes.txt', 'ignored')
        result = build_icons()
        self.assertEqual([i.name for i in result.icons], ['wu-tang'])

        with open(self.css) as f:
            css = f.read()
        self.assertIn(':where(.fa-dbdbio) {', css)
        self.assertNotIn(':where(.fa-wu-tang', css)  # icon classes only set their shape
        self.assertIn('background-color: currentColor', css)
        self.assertIn('width: var(--fa-width, 1.25em)', css)  # same box as Font Awesome 7
        self.assertIn('.fa-wu-tang { --dbdb-icon: url("data:image/svg+xml,', css)
        self.assertNotIn('<', css)
        self.assertNotIn('"<', css)

        with open(self.json) as f:
            data = json.load(f)
        entry = data['wu-tang']['svg']['custom']
        self.assertEqual(entry['viewBox'], [0, 0, 24, 24])
        self.assertEqual(entry['path'], 'M2 2h20v20H2z')

    def test_rebuild_is_stable_and_check_detects_changes(self):
        self._write('wu-tang.svg')
        self.assertEqual(len(build_icons().changed), 2)
        self.assertEqual(build_icons().changed, [])
        self.assertEqual(build_icons(check=True).changed, [])

        self._write('method-man.svg')
        with open(self.css) as f:
            before = f.read()
        self.assertEqual(sorted(build_icons(check=True).changed), sorted([self.css, self.json]))
        with open(self.css) as f:
            self.assertEqual(f.read(), before, '--check must not write')

    def test_font_awesome_clash_is_refused(self):
        self._write('github.svg')
        with self.assertRaisesRegex(IconError, r'github\.svg \(fa-github\)'):
            build_icons()
        self.assertFalse(os.path.exists(self.css))

    def test_all_bad_files_reported(self):
        self._write('BadName.svg')
        self._write('ol-dirty.svg', f'<svg {SVG_NS} viewBox="0 0 1 1"><image/></svg>')
        with self.assertRaises(IconError) as cm:
            build_icons()
        self.assertIn('BadName.svg', str(cm.exception))
        self.assertIn('ol-dirty.svg', str(cm.exception))

    def test_command(self):
        self._write('wu-tang.svg')
        with self.assertRaisesRegex(CommandError, 'out of date'):
            call_command('build_icons', '--check', stdout=StringIO())
        out = StringIO()
        call_command('build_icons', stdout=out)
        self.assertIn('fa-dbdbio fa-wu-tang', out.getvalue())
        out = StringIO()
        call_command('build_icons', '--check', stdout=out)
        self.assertIn('up to date', out.getvalue())

        self._write('github.svg')
        with self.assertRaisesRegex(CommandError, 'Cannot build'):
            call_command('build_icons', stdout=StringIO())

    def test_og_renderer_uses_custom_icons(self):
        self._write('wu-tang.svg')
        build_icons()
        old_cache = ogimage._FA_ICONS_CACHE
        ogimage._FA_ICONS_CACHE = None
        self.addCleanup(setattr, ogimage, '_FA_ICONS_CACHE', old_cache)

        img = ogimage._render_fa_icon('fa-dbdbio fa-wu-tang', 32)
        self.assertIsNotNone(img)
        self.assertEqual(img.size, (32, 32))
        # The square covers the middle of the image, so it is opaque there
        self.assertGreater(img.getpixel((16, 16))[3], 0)
        # Font Awesome icons still render
        self.assertIsNotNone(ogimage._render_fa_icon('fa-solid fa-robot', 32))


class GeneratedIconFilesTestCase(SimpleTestCase):

    def test_committed_files_are_current(self):
        stale = build_icons(check=True).changed
        self.assertEqual(stale, [], 'Run: uv run python manage.py build_icons')
        self.assertTrue(os.path.isdir(settings.CUSTOM_ICONS_SRC_DIR))
