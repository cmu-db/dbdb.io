from django.conf import settings
from django.core.management.base import CommandError

from dbdb.core.management.base import DbdbBaseCommand
from dbdb.core.utils.icons import IconError, build_icons


class Command(DbdbBaseCommand):
    help = ('Build the custom icon CSS and JSON from the monochrome SVGs in '
            'static/core/icons/src/ (<name>.svg becomes <i class="fa-dbdbio fa-<name>">)')

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument('--check', action='store_true',
                            help='Write nothing; exit with an error if the generated files are stale')

    def handle(self, *args, **options):
        check = options['check']
        try:
            result = build_icons(check=check)
        except IconError as exc:
            raise CommandError(f'Cannot build custom icons:\n{exc}') from None

        names = ', '.join(i.html_class for i in result.icons) or '(none)'
        if check:
            if result.changed:
                raise CommandError(
                    'Custom icon files are out of date: ' + ', '.join(result.changed)
                    + '\nRun: uv run python manage.py build_icons')
            self.stdout.write(f'Custom icon files are up to date ({len(result.icons)} icons).')
            return

        if result.changed:
            for path in result.changed:
                self.stdout.write(f'Wrote {path}')
        else:
            self.stdout.write('Custom icon files already up to date.')
        self.stdout.write(f'{len(result.icons)} custom icons: {names}')
        self.stdout.write(f'Source directory: {settings.CUSTOM_ICONS_SRC_DIR}')
