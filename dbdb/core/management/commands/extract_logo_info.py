"""
extract_logo_info — refresh the metadata of Logo objects.

Usage:
    python manage.py extract_logo_info [SYSTEM ...] [options]

For each Logo (optionally only those used by systems matching any SYSTEM keyword:
a numeric keyword matches System.id, anything else matches a substring of the
system name), the command:
  1. Recomputes the content hash, file size, dimensions, and three colors
  2. Asks a local vision-capable Ollama model (OLLAMA_LOGO_MODEL) for a
     description of the logo, its mascot (the main object pictured, such as
     an elephant or a feather, or 'wordmark' when the logo is only text), and
     its logo category: one of the options of the 'logo-mascot' Attribute
     (e.g. 'bird', 'wordmark'), configurable in the admin

With --categorize-only, no image is processed: each logo that already has a
mascot but no category (or every one, with --force) gets its category from a
text-only Ollama call (OLLAMA_MODEL) using the stored mascot and description.
This is the fast way to backfill mascot_category after the first run.

Logos that already have a description are not described again unless --force.
"""
import logging
import os

from django.conf import settings
from django.core.management.base import CommandError
from django.db.models import Q

from dbdb.core.management.base import DbdbBaseCommand
from dbdb.core.models import AttributeOption, Logo, System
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
        parser.add_argument('--categorize-only', action='store_true',
                            help='Only fill mascot_category from the stored mascot and description '
                                 '(text-only model call; no image processing)')
        parser.add_argument('--model', default=None,
                            help=f'Ollama model (default: OLLAMA_LOGO_MODEL={settings.OLLAMA_LOGO_MODEL}, '
                                 f'or OLLAMA_MODEL={settings.OLLAMA_MODEL} with --categorize-only)')

    def handle(self, *args, **options):
        if options['categorize_only'] and options['skip_describe']:
            raise CommandError("--categorize-only and --skip-describe cannot be used together")
        if options['categorize_only']:
            model = options['model'] or settings.OLLAMA_MODEL
            process = self._categorize
        else:
            model = options['model'] or settings.OLLAMA_LOGO_MODEL
            process = self._process

        self.category_options = {
            opt.slug: opt
            for opt in AttributeOption.objects.filter(attribute__slug=logos.MASCOT_ATTRIBUTE_SLUG)
        }
        self.categories = logos.load_mascot_categories()
        if not self.categories and not options['skip_describe']:
            LOG.warning("No mascot categories configured (options of the '%s' attribute); "
                        "mascot_category will not be set", logos.MASCOT_ATTRIBUTE_SLUG)

        qs = Logo.objects.all()
        if options['systems']:
            qs = qs.filter(systemversion_set__system__in=self._match_systems(options['systems']))
        if options['categorize_only']:
            qs = qs.exclude(mascot='')
            if not options['force']:
                qs = qs.filter(mascot_category__isnull=True)
        qs = qs.distinct().order_by('id')

        for logo in qs:
            try:
                process(logo, model, options)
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
            result = logos.describe_logo(logo.image.path, model=model, name=self._display_name(logo),
                                         categories=self.categories)
            logo.description = result['description']
            logo.mascot = result['mascot']
            logo.mascot_category = self.category_options.get(result['mascot_category'])

        logo.save()
        self.stdout.write(
            f"{logo.image.name} -> {', '.join(logo.colors) or '-'} [{logo.width}x{logo.height}] "
            f"mascot={logo.mascot or '-'} category={self._category_slug(logo)}"
        )

    def _categorize(self, logo: Logo, model: str, options: dict) -> None:
        # Apply aliases (e.g. 'cylinder' -> 'database') to mascots stored before they existed
        logo.mascot = logos.normalize_mascot(logo.mascot)
        slug = logos.categorize_mascot(logo.mascot, logo.description, model=model,
                                       categories=self.categories)
        logo.mascot_category = self.category_options.get(slug)
        logo.save(update_fields=['mascot', 'mascot_category', 'modified'])
        self.stdout.write(f"{logo.image.name} -> mascot={logo.mascot or '-'} "
                          f"category={self._category_slug(logo)}")

    @staticmethod
    def _category_slug(logo: Logo) -> str:
        return logo.mascot_category.slug if logo.mascot_category else '-'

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
