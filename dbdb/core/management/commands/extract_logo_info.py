"""
extract_logo_info — refresh the metadata of Logo objects.

Usage:
    python manage.py extract_logo_info [SYSTEM ...] [options]

For each Logo (optionally only those used by systems matching any SYSTEM keyword:
a numeric keyword matches System.id, anything else matches a substring of the
system name), the command:
  1. Recomputes the content hash, file size, dimensions, and three colors
  2. Asks a local vision-capable Ollama model (OLLAMA_LOGO_MODEL) for a
     description of the logo and its mascot (the main object pictured, such as
     an elephant or a feather)

Logos that already have a description are not described again unless --force.
"""
import logging
import os

from django.conf import settings
from django.core.management.base import CommandError
from django.db.models import Q

from dbdb.core.management.base import DbdbBaseCommand
from dbdb.core.models import Logo, System
from dbdb.core.utils import logos

LOG = logging.getLogger(__name__)


class Command(DbdbBaseCommand):
    help = 'Extract hash, size, dimensions, colors, and an Ollama description for logos'

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument('systems', metavar='SYSTEM', type=str, nargs='*',
                            help='Only logos used by these systems (id or name substring)')
        parser.add_argument('--skip-errors', action='store_true',
                            help='Ignore errors and keep processing')
        parser.add_argument('--skip-describe', action='store_true',
                            help='Only refresh hash/size/dimensions/colors; do not call Ollama')
        parser.add_argument('--force', action='store_true',
                            help='Describe logos again even if they already have a description')
        parser.add_argument('--model', default=None,
                            help=f'Ollama vision model (default: OLLAMA_LOGO_MODEL={settings.OLLAMA_LOGO_MODEL})')

    def handle(self, *args, **options):
        model = options['model'] or settings.OLLAMA_LOGO_MODEL

        qs = Logo.objects.all()
        if options['systems']:
            qs = qs.filter(systemversion_set__system__in=self._match_systems(options['systems']))
        qs = qs.distinct().order_by('id')

        for logo in qs:
            try:
                self._process(logo, model, options)
            except Exception:
                LOG.error("FAIL: Logo #%s -> %s", logo.pk, logo.image.name, exc_info=True)
                if not options['skip_errors']:
                    raise

    def _process(self, logo: Logo, model: str, options: dict) -> None:
        if not logo.image or not os.path.exists(logo.image.path):
            LOG.warning("MISSING: Logo #%s -> %s", logo.pk, logo.image.name)
            return

        old_hash = logo.hash
        logo.refresh_metadata(save=False)
        if logo.hash != old_hash and Logo.objects.filter(hash=logo.hash).exclude(pk=logo.pk).exists():
            # The file was replaced on disk with one identical to another Logo
            LOG.warning("DUPLICATE: Logo #%s (%s) now has the same contents as another Logo; skipping",
                        logo.pk, logo.image.name)
            return

        if not options['skip_describe'] and (options['force'] or not logo.description):
            result = logos.describe_logo(logo.image.path, model=model, name=self._display_name(logo))
            logo.description = result['description']
            logo.mascot = result['mascot']

        logo.save()
        self.stdout.write(
            f"{logo.image.name} -> {', '.join(logo.colors) or '-'} [{logo.width}x{logo.height}] "
            f"mascot={logo.mascot or '-'}"
        )

    @staticmethod
    def _match_systems(keywords: list[str]):
        """Systems matching any keyword; raise if a keyword matches nothing."""
        query = Q()
        unmatched = []
        for keyword in keywords:
            if keyword.isdigit():
                q = Q(id=int(keyword))
            else:
                q = Q(name__icontains=keyword)
            if not System.objects.filter(q).exists():
                unmatched.append(keyword)
            query |= q
        if unmatched:
            raise CommandError(f"No system found matching: {', '.join(unmatched)}")
        return System.objects.filter(query)

    @staticmethod
    def _display_name(logo: Logo) -> str:
        """Name of a system or organization using the logo, to give the model context."""
        sv = logo.systemversion_set.select_related('system').order_by('-is_current', '-id').first()
        if sv:
            return sv.system.name
        org = logo.organization_set.order_by('id').first()
        return org.name if org else ''
