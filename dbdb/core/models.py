# django imports
import os
import re
import tldextract
from urllib.parse import unquote
from colorfield.fields import ColorField
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Max
import logging
from django.db.models.signals import post_delete, pre_delete, pre_save

LOG = logging.getLogger(__name__)
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django_countries.fields import CountryField

# third-party imports
from easy_thumbnails.fields import ThumbnailerField

from dbdb.core.common.searchvector import SearchVector
from dbdb.core.utils import logos as logo_utils


# ==============================================
# Logo
# ==============================================
class LogoManager(models.Manager):

    def get_or_create_from_file(self, fileobj, name: str | None = None) -> tuple['Logo', bool]:
        """Return the Logo whose file contents match *fileobj*, creating it if needed.

        Logos are unique by the SHA-256 hash of their contents, so uploading the
        same image twice (under any file name) returns the existing Logo.
        Returns (logo, created).
        """
        digest = logo_utils.file_hash(fileobj)
        existing = self.filter(hash=digest).first()
        if existing is not None:
            return existing, False

        name = os.path.basename(name or getattr(fileobj, 'name', '') or f'{digest[:12]}.png')
        logo = self.model(hash=digest)
        logo.image.save(name, fileobj, save=False)
        logo.refresh_metadata(save=False)
        try:
            with transaction.atomic():
                logo.save()
        except IntegrityError:
            # Another request created the same logo concurrently
            logo.image.delete(save=False)
            return self.get(hash=digest), False
        return logo, True


class Logo(models.Model):
    """A logo image shared by any number of SystemVersions and Organizations."""
    image = ThumbnailerField(upload_to='logos/')
    hash = models.CharField(max_length=64, unique=True,
                            help_text="SHA-256 hash of the file contents")
    filesize = models.PositiveIntegerField(blank=True, null=True, help_text="File size in bytes")
    width = models.IntegerField(blank=True, null=True)
    height = models.IntegerField(blank=True, null=True)
    color1 = ColorField(format="hex", blank=True, null=True, help_text="The most prominent color of the logo")
    color2 = ColorField(format="hex", blank=True, null=True, help_text="The second most prominent color")
    color3 = ColorField(format="hex", blank=True, null=True, help_text="The third most prominent color")
    description = models.TextField(blank=True, help_text="Description of the logo's appearance")
    mascot = models.CharField(max_length=50, blank=True, db_index=True,
                              help_text="Main object pictured in the logo (e.g. 'elephant', 'feather'), "
                                        "blank if the logo is only text or generic shapes")
    mascot_category = models.ForeignKey(
        'AttributeOption', models.SET_NULL,
        null=True, blank=True,
        limit_choices_to={'attribute__slug': logo_utils.MASCOT_ATTRIBUTE_SLUG},
        related_name='logo_mascots',
        verbose_name='Logo Category',
        help_text="The logo's iconography: the category of its mascot (e.g. 'Bird' for 'goshawk' "
                  "or 'hummingbird'), or 'Wordmark' if the logo is only text")
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    objects = LogoManager()

    class Meta:
        ordering = ('image',)

    def __str__(self):
        return self.image.name or f'Logo #{self.pk}'

    @property
    def ext(self) -> str:
        if not self.image:
            return ''
        return os.path.splitext(self.image.name)[1].lstrip('.').upper()

    @property
    def colors(self) -> list[str]:
        """The non-empty extracted colors, most prominent first."""
        return [c for c in (self.color1, self.color2, self.color3) if c]

    @property
    def display_mascot(self) -> str:
        """The mascot to show next to its category ('' if hidden for that category)."""
        cat = self.mascot_category
        return logo_utils.display_mascot(self.mascot, cat.slug if cat else '', cat.name if cat else '')

    def refresh_metadata(self, save: bool = True) -> None:
        """Recompute hash, file size, dimensions, and colors from the image file."""
        # Read through storage, not the FieldFile, so its file object is left untouched
        with self.image.storage.open(self.image.name, 'rb') as fh:
            self.hash = logo_utils.file_hash(fh)
        self.filesize = self.image.size
        path = self.image.path
        try:
            self.width, self.height = logo_utils.extract_dimensions(path)
        except Exception:
            LOG.warning("Could not determine dimensions of logo %r", self.image.name, exc_info=True)
        try:
            colors = [logo_utils.color_to_hex(c) for c in logo_utils.extract_colors(path, count=3)]
        except Exception:
            LOG.warning("Could not extract colors of logo %r", self.image.name, exc_info=True)
        else:
            colors += [None] * (3 - len(colors))
            self.color1, self.color2, self.color3 = colors
        if save:
            self.save()


@receiver(post_delete, sender=Logo)
def logo_post_delete(sender, instance, **kwargs):
    """Remove the image file once its Logo row is gone."""
    if instance.image:
        try:
            instance.image.delete(save=False)
        except Exception:
            LOG.warning("Could not delete logo file %r", instance.image.name)


def delete_orphaned_logos(logo_ids) -> int:
    """Delete the Logos in *logo_ids* that no SystemVersion or Organization references."""
    orphans = Logo.objects.filter(
        pk__in=list(logo_ids), systemversion_set__isnull=True, organization_set__isnull=True,
    )
    count = 0
    for logo in orphans:
        logo.delete()
        count += 1
    return count


# ==============================================
# LogoMixin
# ==============================================
class LogoMixin(models.Model):
    logo = models.ForeignKey(Logo, blank=True, null=True, on_delete=models.SET_NULL,
                             related_name='%(class)s_set')

    class Meta:
        abstract = True

    @property
    def logo_ext(self):
        return self.logo.ext if self.logo else ''

# ==============================================
# CitationUrl
# ==============================================
class CitationUrl(models.Model):
    class Status(models.IntegerChoices):
        UNKNOWN = 0, "Unknown"
        VALID = 1, "Valid"
        DEAD = 2, "Dead"
        SPAM = 3, "Spam"
        IGNORE = 4, "Ignore"

    url = models.URLField(max_length=500, unique=True)
    created = models.DateTimeField(auto_now_add=True)
    status = models.IntegerField(choices=Status, blank=False, null=False, default=Status.UNKNOWN)
    last_checked = models.DateTimeField(default=None, blank=True, null=True)
    last_modified = models.DateTimeField(default=None, blank=True, null=True)
    last_title = models.CharField(max_length=250, default=None, blank=True, null=True)
    last_contenttype = models.CharField(max_length=100, default=None, blank=True, null=True)
    last_contentsize = models.PositiveIntegerField(default=None, blank=True, null=True)
    last_etag = models.CharField(max_length=100, default=None, blank=True, null=True)
    last_cachecontrol = models.JSONField(default=dict, blank=True, null=True)
    last_statuscode = models.PositiveIntegerField(default=None, blank=True, null=True, db_comment="HTTP Status Code")

    @property
    def display_url(self):
        return unquote(self.url)

    def get_domain(self, include_suffix:bool = True):
        if self.url.startswith('http'):
            extracted = tldextract.extract(self.url)
            domain = extracted.domain
            if include_suffix:
                domain += f".{extracted.suffix}"
            return domain
        return None

    class Meta:
        verbose_name = "Citation URL"

    def __str__(self):
        return f"#{self.id} ('{self.url}')"

    pass

# ==============================================
# Feature
# ==============================================
class Feature(models.Model):

    class Category(models.IntegerChoices):
        STORAGE_DATA             = 1, 'Storage & Data'
        QUERY_PROCESSING         = 2, 'Query Processing'
        TRANSACTIONS_CONCURRENCY = 3, 'Transactions & Concurrency'
        SYSTEM_RELIABILITY       = 4, 'System & Reliability'

    slug = models.SlugField(db_index=True, unique=True)
    label = models.CharField(max_length=100, unique=True)
    multivalued = models.BooleanField(default=True)
    description = models.TextField(blank=True, help_text='This field supports Markdown Syntax')
    category = models.IntegerField(choices=Category, blank=True, null=True)
    citations = models.ManyToManyField('CitationUrl', blank=True, related_name='features')
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('label',)

    def __str__(self):
        return self.label

    def get_sanitized_label(self):
        return self.slug.lower().replace("-", "_")

    pass

# ==============================================
# FeatureOption
# ==============================================
class FeatureOption(models.Model):

    feature = models.ForeignKey('Feature', models.CASCADE, related_name='options')
    slug = models.SlugField(db_index=True, unique=False)
    value = models.CharField(max_length=100)
    description = models.TextField(blank=True, default='', help_text='This field supports Markdown Syntax')
    citations = models.ManyToManyField('CitationUrl', blank=True, related_name='feature_options')

    class Meta:
        unique_together = ('feature','slug')

    def __str__(self):
        return self.value

    pass

# ==============================================
# Attribute
# ==============================================
class Attribute(models.Model):
    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, help_text='This field supports Markdown Syntax')
    icon = models.CharField(max_length=64, blank=True)
    citations = models.ManyToManyField('CitationUrl', blank=True, related_name='attributes')
    sv_field = models.CharField(
        max_length=64, blank=True,
        verbose_name='SystemVersion field',
        help_text="Name of the SystemVersion M2M field (e.g. 'tags'). "
                  "Used to build browse filters automatically.")
    search_text = models.CharField(
        max_length=200, blank=True,
        help_text="Browse search description format string. Use {names} for the joined option names "
                  "(e.g. ' Tagged with {names}').")
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return self.name

    pass

# ==============================================
# AttributeOption
# ==============================================
class AttributeOption(models.Model):
    attribute = models.ForeignKey('Attribute', models.CASCADE, related_name='options')
    slug = models.SlugField()
    name = models.CharField(max_length=100)
    url = models.URLField(blank=True, max_length=512)
    description = models.TextField(blank=True, help_text='This field supports Markdown Syntax')
    icon = models.CharField(max_length=64, blank=True)
    citations = models.ManyToManyField('CitationUrl', blank=True, related_name='attribute_options')
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('name',)
        unique_together = ('attribute', 'slug')

    def __str__(self):
        return self.name

    pass


# ==============================================
# CitationUrlContent
# ==============================================
class CitationUrlContent(models.Model):
    citation = models.OneToOneField('CitationUrl', on_delete=models.CASCADE,
                                    related_name='content')
    raw  = models.TextField(blank=True, default='',
                            db_comment='Original HTML or PDF-extracted text from the crawled URL')
    text = models.TextField(blank=True, default='',
                            db_comment='Stripped, cleaned plain text for LLM context')
    created = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Citation URL Content"

    def __str__(self):
        return f"Content for citation #{self.citation_id}"

    pass


# ==============================================
# DocPage
# ==============================================
class DocPage(models.Model):
    slug        = models.SlugField(unique=True)
    title       = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='', help_text='This field supports Markdown Syntax')
    citations   = models.ManyToManyField('CitationUrl', blank=True, related_name='doc_pages')
    sort_order  = models.PositiveIntegerField(default=0)
    parent      = models.ForeignKey(
                      'self', null=True, blank=True,
                      related_name='children', on_delete=models.SET_NULL)
    created  = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'title']

    def __str__(self):
        return self.title

    pass


# ==============================================
# SystemSuggestion
# ==============================================
class SystemSuggestion(models.Model):

    name = models.CharField(max_length=100)
    system_url = models.URLField(max_length=500)
    sourcerepo_url = models.URLField(blank=True, max_length=500)
    logo_url = models.URLField(blank=True, max_length=500)
    email = models.EmailField(max_length=100, blank=True)
    is_my_system = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    system = models.ForeignKey(
        'System', models.SET_NULL,
        null=True, blank=True,
        related_name='suggestions')
    completed = models.BooleanField(default=False)

    class Meta:
        ordering = ('-created',)

    def save(self, *args, **kwargs):
        # Completing a suggestion approves it; an existing timestamp is kept
        if self.completed and self.approved_at is None:
            self.approved_at = timezone.now()
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'approved_at'}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

    pass

# ==============================================
# Organization
# ==============================================

class OrgType(models.IntegerChoices):
    COMPANY      = 1, 'Company'
    UNIVERSITY   = 2, 'University'
    INDIVIDUAL   = 3, 'Individual'
    RESEARCH_LAB = 4, 'Research Lab'
    NONPROFT     = 5, 'Non-profit'
    GOVERNMENT   = 6, 'Government'

    @property
    def icon(self):
        return {
            1: 'fa-solid fa-building',
            2: 'fa-solid fa-graduation-cap',
            3: 'fa-solid fa-person',
            4: 'fa-solid fa-flask',
            5: 'fa-solid fa-building-ngo',
            6: 'fa-solid fa-landmark-dome',
        }.get(self.value, '')




class Organization(LogoMixin, models.Model):

    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=200, unique=True)
    url = models.ForeignKey(
        'CitationUrl', models.SET_NULL,
        blank=True, null=True,
        related_name='org_urls',
        help_text="URL of the organization's main website")
    wikipedia_url = models.ForeignKey(
        'CitationUrl', models.SET_NULL,
        blank=True, null=True,
        related_name='org_wikipedia_urls',
        help_text="URL of the organization's Wikipedia page")
    linkedin_url = models.ForeignKey(
        'CitationUrl', models.SET_NULL,
        blank=True, null=True,
        related_name='org_linkedin_urls',
        help_text="URL of the organization's LinkedIn page")

    crunchbase_url = models.ForeignKey(
        'CitationUrl', models.SET_NULL,
        blank=True, null=True,
        related_name='org_crunchbase_urls',
        help_text="URL of the organization's Crunchbase page")

    org_type = models.IntegerField(
        choices=OrgType.choices, null=True, blank=True,
        verbose_name='Organization Type')

    stock_exchange = models.ForeignKey(
        'AttributeOption', models.SET_NULL,
        null=True, blank=True,
        limit_choices_to={'attribute__slug': 'stock-exchange'},
        related_name='org_stock_exchanges',
        verbose_name='Stock Exchange')

    stock_symbol = models.CharField(
        max_length=20, blank=True,
        help_text='Ticker symbol (e.g. ORCL, MSFT)')

    stock_delisted = models.BooleanField(
        null=True, blank=True,
        help_text='True if the stock is no longer publicly traded')

    countries = CountryField(
        blank=True, multiple=True,
        verbose_name='Countries',
        help_text='Countries where this organization is headquartered')

    former_names = ArrayField(
        models.CharField(max_length=200),
        default=list, blank=True,
        help_text="Previous names this organization was known by")

    description = models.TextField(
        blank=True,
        help_text="This field supports Markdown Syntax")
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return self.name

    @property
    def org_type_obj(self):
        return OrgType(self.org_type) if self.org_type is not None else None

    @property
    def linkedin_handle(self):
        if not self.linkedin_url_id:
            return None
        m = re.search(r'linkedin\.com(.*)', self.linkedin_url.url)
        if not m:
            return None
        return m.group(1).rstrip('/')

    def get_absolute_url(self):
        return reverse('organization', args=[self.slug])

    def get_card_image(self):
        return f"org/{self.slug}.png"

    def get_card_name(self):
        return self.name

    def card_url(self):
        return settings.OG_CARD_URL + self.get_card_image()

# ==============================================
# System
# ==============================================
class System(models.Model):

    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=64, blank=False)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    view_count = models.PositiveIntegerField(default=0)
    ver = models.PositiveIntegerField('Version No.', default=1)
    spotlight_enabled = models.BooleanField(default=False)
    spotlight_eligible = models.BooleanField(default=False)

    class Meta:
        ordering = ('slug',)

    def __hash__(self):
        return hash((self.id, self.name, self.created, self.ver))

    def __str__(self):
        return self.name

    def current(self):
        if self.id is None:
            return SystemVersion(system=self)

        return self.versions.get(is_current=True)

    def pending_version(self):
        return self.versions.filter(approved=False).order_by('-created').first()

    def get_absolute_url(self):
        return reverse('system', args=[self.slug])

    pass

# ==============================================
# Acquisition
# ==============================================
class Acquisition(models.Model):
    version = models.ForeignKey(
        'SystemVersion', models.CASCADE,
        related_name='acquisitions')
    organization = models.ForeignKey(
        'Organization', models.PROTECT,
        related_name='acquisitions',
        help_text="The organization that acquired this system")
    year = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Year the acquisition was completed")
    citation = models.ForeignKey(
        'CitationUrl', models.SET_NULL,
        blank=True, null=True,
        related_name='acquisitions',
        help_text="Source documenting this acquisition")

    class Meta:
        ordering = ('year', 'organization__name')
        unique_together = ('version', 'organization')

    def __str__(self):
        year_str = f" ({self.year})" if self.year else ""
        return f"{self.version.system} acquired by {self.organization}{year_str}"

    pass

# ==============================================
# SystemACL
# ==============================================
class SystemACL(models.Model):
    system = models.ForeignKey('System', models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('system', 'user')
        verbose_name = "Permission"

    def __str__(self):
        return "(%s, %s)" % (self.system.name, self.user.username)

    pass

# ==============================================
# SystemFeature
# ==============================================
class SystemFeature(models.Model):

    version = models.ForeignKey('SystemVersion', models.CASCADE, related_name='features')
    feature = models.ForeignKey('Feature', models.CASCADE, related_name='system_features')

    citations = models.ManyToManyField('CitationUrl', related_name='system_features')
    options = models.ManyToManyField('FeatureOption', related_name='system_features')

    description = models.TextField(blank=True, help_text='This field supports Markdown Syntax')
    system = models.ForeignKey('System', models.CASCADE, blank=True, null=True, default=None,
                               help_text="Does this system inherit these features from another system")

    class Meta:
        unique_together = ('version','feature')

    def __str__(self):
        return f'{self.version} > {self.feature.label}'

    def values_str(self):
        return ', '.join([str(l) for l in self.options.all()])

    def get_my_or_parent_options(self) -> list:
        """Return the resolved FeatureOption list for this SystemFeature.

        If this instance has its own options, return them.
        If it delegates to a parent system, recurse into that system's
        corresponding SystemFeature.
        Otherwise return an empty list.
        """
        own = list(self.options.all())
        if own:
            return own
        if self.system is not None:
            try:
                parent_sf = SystemFeature.objects.get(
                    version=self.system.current(),
                    feature=self.feature,
                )
                return parent_sf.get_my_or_parent_options()
            except SystemFeature.DoesNotExist:
                pass
        return []

    def clean(self):
        super().clean()
        # Make sure the derived system feature is *not* the same as this system
        if self.system is not None:
            if self.version.system == self.system:
                raise ValidationError(f"Cannot set feature's derived system ({self.system} as the same system {self.version.system}")

    def save(self, *args, **kwargs):
        self.full_clean()  # runs `clean()`, field validation, unique checks
        super().save(*args, **kwargs)

    pass

# ==============================================
# SystemRedirect
# ==============================================
class SystemRedirect(models.Model):

    system = models.ForeignKey('System', models.CASCADE, related_name='redirects')

    slug = models.SlugField(unique=True)

    def __str__(self):
        return f"{self.slug}→{self.system.slug}"

    pass

# ==============================================
# SystemVisit
# ==============================================
class SystemVisit(models.Model):
    system = models.ForeignKey('System', models.CASCADE, related_name='visits')
    ip_address = models.GenericIPAddressField(null=False)
    user_agent = models.CharField(max_length=128, blank=True, null=False)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "(%s, %s, %s)" % (self.system.name, self.ip_address, str(self.created))

    class Meta:
        verbose_name = "Visit"

    pass

# ==============================================
# SystemRecommendation
# ==============================================
class SystemRecommendation(models.Model):
    system = models.ForeignKey('System', models.CASCADE, related_name='recommendation_to')
    recommendation = models.ForeignKey('System', models.CASCADE, related_name='recommendation_from')
    score = models.FloatField(blank=True, null=True)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "(%s, %s)" % (self.system.name, self.recommendation.name)

    class Meta:
        verbose_name = "Recommendation"
        unique_together = ('system', 'recommendation')

    pass

# ==============================================
# SystemSearchText
# ==============================================
class SystemSearchText(models.Model):
    system = models.OneToOneField(System, on_delete=models.CASCADE, primary_key=True)
    name = models.CharField(max_length=64, blank=False, null=False)
    search_text = models.TextField(default=None, null=True,
                                   help_text="Synthesized text for searching")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "System Search Text"
        indexes = [
            GinIndex(SearchVector("search_text", config="simple"), name="core_system_search__cf51c1_gin", fastupdate=False)
        ]

    pass

# ==============================================
# SystemVersion
# ==============================================
class SystemVersion(LogoMixin, models.Model):

    # Internal Version Meta-data
    system = models.ForeignKey('System', models.CASCADE, related_name='versions')
    creator = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    ver = models.PositiveIntegerField('Version No.', default=1)
    is_current = models.BooleanField(default=True)
    approved = models.BooleanField(default=False)
    comment = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)

    # Fields with citations
    description = models.TextField(
        blank=True,
        help_text="This field support Markdown Syntax")
    description_citations = models.ManyToManyField(
        'CitationUrl', blank=True,
        related_name='version_descriptions')

    start_year = models.PositiveIntegerField(
        blank=True, null=True)
    start_year_citations = models.ManyToManyField(
        'CitationUrl', blank=True,
        related_name='version_start_years')

    end_year = models.PositiveIntegerField(
        blank=True, null=True)
    end_year_citations = models.ManyToManyField(
        'CitationUrl', blank=True,
        related_name='version_end_years')

    history = models.TextField(
        blank=True,
        help_text="This field support Markdown Syntax")
    history_citations = models.ManyToManyField(
        'CitationUrl', blank=True,
        related_name='version_histories')

    # General Information Fields
    developer_orgs = models.ManyToManyField(
        'Organization', blank=True,
        related_name='developed_systems',
        verbose_name='Developer Organizations',
        help_text="Organizations that developed this DBMS (structured alternative to the developer text field)")

    countries = CountryField(
        blank=True, multiple=True,
        verbose_name="Countries of Origin",
        help_text="Country of where the DBMS company or project started")

    former_names = ArrayField(
        models.CharField(max_length=200),
        default=list, blank=True,
        help_text="Previous names of the system")

    system_url = models.ForeignKey(
        'CitationUrl', blank=True, null=True,
        on_delete=models.SET_NULL,
        related_name='version_system_urls',
        verbose_name="Website URL")

    docs_url = models.ForeignKey(
        'CitationUrl', blank=True, null=True,
        on_delete=models.SET_NULL,
        related_name='version_docs_urls',
        verbose_name="Tech Docs URL")

    blog_url = models.ForeignKey(
        'CitationUrl', blank=True, null=True,
        on_delete=models.SET_NULL,
        related_name='version_blog_urls',
        verbose_name="Engineering Blog URL")

    sourcerepo_url = models.ForeignKey(
        'CitationUrl', blank=True, null=True,
        on_delete=models.SET_NULL,
        related_name='version_sourcerepo_urls',
        verbose_name="Source Code URL")

    wikipedia_url = models.ForeignKey(
        'CitationUrl', blank=True, null=True,
        on_delete=models.SET_NULL,
        related_name='version_wikipedia_urls',
        verbose_name="Wikipedia URL")

    twitter_url = models.ForeignKey(
        'CitationUrl', blank=True, null=True,
        on_delete=models.SET_NULL,
        related_name='version_twitter_urls',
        verbose_name="Twitter/X URL")

    derived_from = models.ManyToManyField(
        'System', blank=True,
        related_name='derived_from_systems',
        verbose_name='Systems Derived From',
        help_text="Systems that this system's source code is based on")

    embedded = models.ManyToManyField(
        'System', blank=True,
        related_name='embedded_systems',
        verbose_name='Systems Embedded',
        help_text="Systems that this system uses on the inside (e.g., storage manager)")

    inspired_by = models.ManyToManyField(
        'System', blank=True,
        related_name='inspired_by_systems',
        verbose_name='Systems Inspired By',
        help_text="Systems used for inspiration in its design but did not rely on source code")

    compatible_with = models.ManyToManyField(
        'System', blank=True,
        related_name='compatible_with_systems',
        verbose_name='Systems Compatible With',
        help_text="Other systems that this system is compatible with (e.g., wire protocol, file formats).")

    hosted_services = models.ManyToManyField(
        'System', blank=True,
        related_name='hosted_by_systems',
        verbose_name='Hosted DBaaS Services',
        help_text="Other DBMS systems that this system offers as a managed hosted DBaaS service (e.g., Amazon RDS hosting PostgreSQL). Do not include this system itself.")

    governance = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'governance'},
        related_name='system_governance',
        verbose_name='Governance')

    tags = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'tag'},
        related_name='system_tags',
        verbose_name='Tags')

    project_types = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'project-type'},
        related_name='system_project_types',
        verbose_name='Project Types')

    licenses = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'license'},
        related_name='system_licenses',
        verbose_name='Licenses')

    oses = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'os'},
        related_name='system_oses',
        verbose_name='Operating Systems')

    supported_languages = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'programming-language'},
        related_name='system_supported_languages',
        verbose_name='Supported Languages')

    written_in = models.ManyToManyField(
        'AttributeOption', blank=True,
        limit_choices_to={'attribute__slug': 'programming-language'},
        related_name='system_written_in',
        verbose_name='Written In')

    coding_agents = models.ManyToManyField(
        'AttributeOption', blank=True,
        through='SystemVersionCodingAgent',
        limit_choices_to={'attribute__slug': 'agent'},
        related_name='+',
        verbose_name='Coding Agents')

    class Meta:
        ordering = ('-ver',)
        unique_together = ('system', 'ver')
        constraints = [
            models.UniqueConstraint(
                fields=['system'],
                condition=models.Q(approved=False),
                name='unique_pending_version_per_system',
            ),
        ]

    def __hash__(self):
        return hash((
            self.created,
            self.id,
            self.system,
            self.ver,
        ))

    def __str__(self):
        return f'{self.system.name} - Ver#{self.ver}'

    def get_absolute_url(self):
        return reverse('system_version', args=[self.system.slug, self.ver])

    def get_diff_url(self):
        return reverse('system_diff', args=[self.system.slug, self.system.current().ver, self.ver])

    def description_mobile_intro(self):
        return self.description.split("\n")[0]

    def description_mobile_remainder(self):
        return "\n".join(self.description.split("\n")[1:])

    @property
    def twitter_handle(self):
        if not self.twitter_url_id:
            return None
        m = re.search(r'(?:twitter|x)\.com/@?(\w+)', self.twitter_url.url)
        if not m:
            return None
        return f'@{m.group(1)}'

    def card_url(self):
        return settings.OG_CARD_URL + self.get_card_image()

    def get_card_image(self):
        return f"db/{self.system.slug}.png"

    def get_card_name(self):
        return self.system.name

    def all_data_models(self, _visited_system_ids=None):
        if _visited_system_ids is None:
            _visited_system_ids = set()
        if self.system_id in _visited_system_ids:
            return set()
        _visited_system_ids.add(self.system_id)

        options = set()
        try:
            sf = self.features.get(feature__slug='data-model')
            options.update(sf.get_my_or_parent_options())
        except SystemFeature.DoesNotExist:
            pass

        if not options:
            for hosted_system in self.hosted_services.all():
                try:
                    options.update(hosted_system.current().all_data_models(_visited_system_ids))
                except SystemVersion.DoesNotExist:
                    pass

        return options

    pass


class SystemVersionCodingAgent(models.Model):
    system_version = models.ForeignKey(
        'SystemVersion', on_delete=models.CASCADE,
        related_name='coding_agent_entries')
    agent = models.ForeignKey(
        'AttributeOption', on_delete=models.CASCADE,
        limit_choices_to={'attribute__slug': 'agent'},
        related_name='system_coding_agents')
    citation = models.ForeignKey(
        'CitationUrl', null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='coding_agent_entries')

    class Meta:
        unique_together = ('system_version', 'agent')
        ordering = ('agent__name',)


# ==============================================
# SavedSearch
# ==============================================
class SavedSearch(models.Model):
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=500, blank=True)
    icon = models.CharField(max_length=100, blank=True, help_text="FontAwesome class, e.g. 'fas fa-database'")
    search_params = models.CharField(max_length=1000, help_text="Query string for the browse URL, e.g. 'data-model=relational'")
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Saved Search'
        verbose_name_plural = 'Saved Searches'

    def __str__(self):
        return self.name


# ==============================================
# FlatPageMeta
# ==============================================
class FlatPageMeta(models.Model):
    """Extends django.contrib.flatpages.FlatPage with site-specific metadata."""
    page = models.OneToOneField(
        'flatpages.FlatPage',
        on_delete=models.CASCADE,
        related_name='meta',
    )
    show_in_navbar = models.BooleanField(
        default=False,
        help_text="Show this page as a link in the top navigation bar.",
    )
    nav_order = models.PositiveSmallIntegerField(
        default=0,
        help_text="Order in which this page appears in the navbar (lower = first).",
    )
    kicker = models.CharField(
        max_length=100,
        blank=True,
        help_text="Short label shown above the page title (e.g. 'About', 'Resources').",
    )
    subtitle = models.CharField(
        max_length=255,
        blank=True,
        help_text="Italic subheading shown below the page title.",
    )
    modified = models.DateTimeField(
        auto_now=True,
        help_text="Automatically updated whenever this record is saved.",
    )

    class Meta:
        ordering = ['nav_order', 'page__title']

    def __str__(self):
        return f"Meta for {self.page}"


# ==============================================
# RepositoryInfo
# ==============================================
class RepositoryInfo(models.Model):
    class ActivityLevel(models.IntegerChoices):
        # Ordered so that sorting by value sorts by how active a repo is.
        INACTIVE = 0, "Inactive"
        LOW      = 1, "Low"
        MEDIUM   = 2, "Medium"
        HIGH     = 3, "High"

    class SourceKind(models.TextChoices):
        # How the source code is retrieved when the repository URL is a project
        # page rather than a git URL (SourceForge); see repositories/sourceforge.py
        GIT   = 'git',   "Git"
        SVN   = 'svn',   "Subversion (converted with git-svn)"
        CVS   = 'cvs',   "CVS archive (converted with cvs-fast-export)"
        FILES = 'files', "File releases only (no source repository)"

    sourcerepo_url = models.OneToOneField(
        'CitationUrl', models.CASCADE,
        related_name='repository_info',
        verbose_name="Source Repository URL")
    current = models.ForeignKey(
        'RepositorySnapshot', models.SET_NULL,
        blank=True, null=True,
        related_name='+',
        verbose_name="Current Snapshot")
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    last_snapshot = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the last time this repository was scanned")
    enabled = models.BooleanField(
        default=True,
        help_text="Whether this repository should be scanned for new snapshots")
    source_kind = models.CharField(
        max_length=8, choices=SourceKind.choices, blank=True,
        help_text="SourceForge only: where the source code comes from. Blank = discover it on the next scan")
    source_url = models.URLField(
        max_length=500, blank=True,
        help_text="SourceForge only: the git/SVN URL, CVS archive zip, or file release feed for Source kind")

    # Git activity (collect_repo_info --activity); see dbdb/core/utils/repositories/activity.py
    activity_updated = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the last time weekly git activity was collected")
    activity_branch = models.CharField(
        max_length=255, blank=True,
        help_text="Branch the weekly git activity was collected from")
    activity_rules_hash = models.CharField(
        max_length=40, blank=True,
        help_text="Fingerprint of the enabled CommitRules the activity was classified with; "
                  "a change rebuilds the stored weeks")
    commits_last_90d = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Commits on the default branch in the last 90 days (bots excluded)")
    commits_last_year = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Commits on the default branch in the last 365 days (bots excluded)")
    agent_commits_last_year = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Commits attributed to a coding agent in the last 365 days (part of commits_last_year)")
    authors_last_year = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Distinct commit author emails in the last 365 days (bots excluded)")
    activity_score = models.FloatField(
        blank=True, null=True,
        help_text="Recency-weighted commits scaled by authors; ranks repos against each other")
    activity_percentile = models.PositiveSmallIntegerField(
        blank=True, null=True,
        help_text="Percentile (0-100) of activity_score among all classified repositories")
    activity_level = models.PositiveSmallIntegerField(
        choices=ActivityLevel.choices,
        blank=True, null=True,
        help_text="Activity classification derived from the percentile (None when unclassified)")

    class Meta:
        verbose_name = "Repository Info"
        verbose_name_plural = "Repository Infos"

    def __str__(self):
        return f"RepositoryInfo({self.sourcerepo_url.url})"

    def clean(self):
        super().clean()
        if bool(self.source_kind) != bool(self.source_url):
            raise ValidationError("Set both Source kind and Source URL, or neither (to discover them)")
        if self.source_kind:
            from dbdb.core.utils.repositories.sourceforge import SourceForgeCollector, check_source_url
            match = SourceForgeCollector.URL_PATTERN.search(self.sourcerepo_url.url)
            if not match:
                raise ValidationError({'source_kind': "Only SourceForge repositories use a source kind"})
            try:
                check_source_url(match.group(1).lower(), self.source_kind, self.source_url)
            except ValueError as exc:
                raise ValidationError({'source_url': str(exc)})

    @property
    def activity_level_slug(self) -> str:
        """'high', 'medium', 'low', 'inactive', or '' when unclassified."""
        if self.activity_level is None:
            return ''
        return self.ActivityLevel(self.activity_level).name.lower()


# ==============================================
# RepositoryActivity
# ==============================================
class RepositoryActivity(models.Model):
    """Commits and distinct authors on a repo's default branch for one week.

    Weeks start on Sunday (UTC); *week* is that Sunday's date. Weeks without
    commits are not stored. *commits* is every commit; the CommitRules split
    it into agent_commits, bot_commits and the rest ("Other").
    """
    repo = models.ForeignKey(
        'RepositoryInfo', models.CASCADE,
        related_name='activity')
    week = models.DateField(help_text="The Sunday (UTC) that starts the week")
    commits = models.PositiveIntegerField(default=0, help_text="All commits, including agents and bots")
    agent_commits = models.PositiveIntegerField(
        default=0, help_text="Commits matched by a Coding Agent CommitRule")
    bot_commits = models.PositiveIntegerField(
        default=0, help_text="Commits matched by a Bot CommitRule (and no Coding Agent rule)")
    authors = models.PositiveIntegerField(
        default=0,
        help_text="Distinct commit author emails in this week (bots excluded)")
    # Recent weeks are deleted and re-inserted on every run, so this is when the row was last written
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Repository Activity"
        verbose_name_plural = "Repository Activity"
        ordering = ('repo', 'week')
        constraints = [
            models.UniqueConstraint(fields=['repo', 'week'], name='unique_repository_activity_week'),
        ]

    def __str__(self):
        return f"RepositoryActivity({self.repo_id}, {self.week}: {self.commits})"

    @property
    def other_commits(self) -> int:
        """Commits with no bot or coding-agent attribution."""
        return self.commits - self.agent_commits - self.bot_commits


# ==============================================
# CommitRule
# ==============================================

class CommitRule(models.Model):
    """One rule for spotting bot or coding-agent commits, managed in the admin.

    Read by dbdb/core/utils/repositories/rules.py for the weekly activity split
    (Other / Coding Agent / Bot) and for the coding-agent scanners. Patterns are
    Python regexes, matched case-insensitively with re.search; a trailer rule's
    key must match the whole trailer key (e.g. "Co-authored-by").
    A commit is a Coding Agent commit if any agent rule matches, else a Bot
    commit if any bot rule matches, else Other.

    A host rule belongs to an editor that runs other agents' models (Cursor):
    when a rule of another agent matches the same trailer, as in
    "Generated-by: Cursor Grok 4.6", only that agent is credited.
    """
    class Kind(models.TextChoices):
        AGENT = 'agent', 'Coding Agent'
        BOT = 'bot', 'Bot'

    class Target(models.TextChoices):
        AUTHOR_NAME = 'author_name', 'Author Name'
        AUTHOR_EMAIL = 'author_email', 'Author Email'
        TRAILER = 'trailer', 'Trailer'

    kind = models.CharField(max_length=8, choices=Kind.choices)
    agent = models.ForeignKey(
        'AttributeOption', models.CASCADE,
        blank=True, null=True,
        limit_choices_to={'attribute__slug': 'agent'},
        related_name='commit_rules',
        help_text="The coding agent a match is credited to (Coding Agent rules only)")
    target = models.CharField(max_length=16, choices=Target.choices)
    trailer_key = models.CharField(
        max_length=255, blank=True,
        help_text="Regex for the trailer key, matched against the whole key, "
                  "e.g. co-authored?-by|made-with (Trailer rules only)")
    pattern = models.CharField(
        max_length=500,
        help_text="Regex searched in the author name, author email or trailer value (case-insensitive)")
    enabled = models.BooleanField(default=True)
    host = models.BooleanField(
        default=False, verbose_name="Host editor",
        help_text="The agent is an editor that runs other agents' models (e.g. Cursor): when another "
                  "agent's rule matches the same trailer, credit only that agent "
                  "(Coding Agent trailer rules only)")
    notes = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Commit Rule"
        verbose_name_plural = "Commit Rules"
        ordering = ('kind', 'agent__name', 'id')

    def __str__(self):
        who = self.agent.name if self.agent_id else self.get_kind_display()
        return f"CommitRule #{self.pk} ({who}: {self.get_target_display()} ~ {self.pattern})"

    def clean(self):
        errors = {}
        for name in ('pattern', 'trailer_key'):
            value = getattr(self, name)
            if value:
                try:
                    re.compile(value)
                except re.error as exc:
                    errors[name] = f"Invalid regular expression: {exc}"
        if self.target == self.Target.TRAILER and not self.trailer_key:
            errors.setdefault('trailer_key', "Trailer rules need a trailer key")
        if self.target != self.Target.TRAILER and self.trailer_key:
            errors.setdefault('trailer_key', "Only Trailer rules use a trailer key")
        if self.kind == self.Kind.AGENT and not self.agent_id:
            errors['agent'] = "Coding Agent rules need an agent"
        if self.kind == self.Kind.BOT and self.agent_id:
            errors['agent'] = "Bot rules can't have an agent"
        if self.host and (self.kind != self.Kind.AGENT or self.target != self.Target.TRAILER):
            errors['host'] = "Only Coding Agent trailer rules can be host rules"
        if errors:
            raise ValidationError(errors)


# ==============================================
# RepositorySnapshot
# ==============================================
class RepositorySnapshot(models.Model):
    class Status(models.IntegerChoices):
        UNKNOWN = 0, "Unknown"
        VALID   = 1, "Valid"
        ERROR   = 2, "Error"
        FAILED  = 3, "Failed"

    repo = models.ForeignKey(
        'RepositoryInfo', models.CASCADE,
        related_name='snapshots')
    created = models.DateTimeField(auto_now_add=True)
    status = models.IntegerField(
        choices=Status,
        blank=False, null=False,
        default=Status.UNKNOWN,
        help_text="Outcome of the snapshot retrieval attempt")

    # Commit statistics
    commit_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Total number of commits on the default branch")
    last_commit_timestamp = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the most recent commit")
    last_commit_hash = models.CharField(
        max_length=64, blank=True,
        help_text="SHA hash of the most recent commit")

    # Pull request statistics
    open_pr_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Number of currently open pull requests / merge requests")
    merged_pr_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Total number of merged pull requests / merge requests")
    last_pr_submitted_at = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the most recently submitted (opened) pull request")
    last_pr_closed_at = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the most recently closed or merged pull request")

    # Issue statistics
    open_issue_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Number of currently open issues")
    closed_issue_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Total number of closed issues")
    last_issue_submitted_at = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the most recently submitted (opened) issue")
    last_issue_closed_at = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp of the most recently closed issue")

    # Branch statistics
    branch_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Total number of branches in the repository")
    branch_default_name = models.CharField(
        max_length=255, blank=True,
        help_text="Name of the repository's default branch")
    branch_names = ArrayField(
        models.CharField(max_length=255),
        default=list, blank=True,
        help_text="Names of up to 100 branches (most recent / alphabetical order)")

    # Popularity statistics
    fork_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Number of repository forks")
    star_count = models.PositiveIntegerField(
        blank=True, null=True,
        help_text="Number of repository stars / watchers")

    # Archival status
    archival_timestamp = models.DateTimeField(
        blank=True, null=True,
        help_text="Timestamp when the repository was archived, if applicable (GitHub only)")

    # Contributor lists
    commit_authors = ArrayField(
        models.CharField(max_length=254),
        default=list, blank=True,
        help_text="Unique contributor login names or display names (from commit history)")
    pr_authors = ArrayField(
        models.CharField(max_length=255),
        default=list, blank=True,
        help_text="Unique authors who have submitted pull requests or merge requests")
    issue_authors = ArrayField(
        models.CharField(max_length=255),
        default=list, blank=True,
        help_text="Unique authors who have submitted issues")

    class Meta:
        verbose_name = "Repository Snapshot"
        ordering = ('-created',)

    def __str__(self):
        return f"RepositorySnapshot({self.repo_id}, {self.created})"


__all__ = (
    'Attribute',
    'AttributeOption',
    'CitationUrl',
    'CitationUrlContent',
    'CommitRule',
    'DocPage',
    'Feature',
    'FeatureOption',
    'FlatPageMeta',
    'Logo',
    'Organization',
    'RepositoryActivity',
    'RepositoryInfo',
    'RepositorySnapshot',
    'SavedSearch',
    'SystemSuggestion',
    'System',
    'SystemFeature',
    'SystemVersion',
    'SystemVersionCodingAgent',
    'SystemACL',
    'SystemRecommendation',
    'SystemRedirect',
    'SystemSearchText',
    'SystemVisit',
    'user_can_edit_system',
)

def user_can_edit_system(user, system):
    """Return True if the user is allowed to edit the given System."""
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    return SystemACL.objects.filter(system=system, user=user).exists()


# signal handlers
@receiver(pre_save, sender=SystemVersion)
def systemversion_pre_save(sender, **kwargs):
    instance = kwargs['instance']
    update_fields = kwargs['update_fields']

    created = instance.id is None

    if created:
        if instance.approved:
            if SystemVersion.objects.filter(system=instance.system, approved=False).exists():
                raise ValueError(
                    f"Cannot create an approved SystemVersion for '{instance.system}': "
                    f"a pending version already exists. Approve or discard it first."
                )

        aggregates = SystemVersion.objects.filter(system=instance.system).aggregate(max_ver=Max('ver'))
        max_ver = aggregates['max_ver']

        if max_ver is None:
            instance.ver = 1
            instance.is_current = True
            instance.approved = True
        else:
            instance.ver = max_ver + 1
            if instance.approved:
                # Approved: make this the live version.
                SystemVersion.objects.filter(system=instance.system).update(is_current=False)
                instance.is_current = True
            else:
                # Pending: do NOT flip existing versions; stay invisible.
                instance.is_current = False

        if instance.approved:
            instance.system.ver = instance.ver
            instance.system.save()

    return


@receiver(pre_delete, sender=System)
def system_pre_delete(sender, instance, **kwargs):
    """Remember the system's Logos before its versions are cascade-deleted.

    Runs in pre_delete so the SystemVersion rows are still queryable.
    """
    instance._logo_ids = set(
        instance.versions.filter(logo__isnull=False).values_list('logo_id', flat=True)
    )


@receiver(post_delete, sender=System)
def system_post_delete(sender, instance, **kwargs):
    """Delete the system's Logos (and files) that no other version or organization uses."""
    logo_ids = getattr(instance, '_logo_ids', None)
    if logo_ids:
        delete_orphaned_logos(logo_ids)
