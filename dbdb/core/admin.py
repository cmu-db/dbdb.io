# stdlib imports
import os

# django imports
from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.contrib.admin.widgets import AutocompleteSelect
from django.contrib.flatpages.admin import FlatPageAdmin
from django.contrib.flatpages.models import FlatPage
from django.contrib.postgres.forms import SimpleArrayField
from django.db.models import Count
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

# local imports
from .models import *
from .models import Acquisition, AttributeOption, Logo, OrgType
from .utils import logos as logo_utils

# ==============================================
# MIXINS
# ==============================================

class IconDisplayMixin:
    """Adds icon_display() and the FontAwesome + custom icon CSS Media to any ModelAdmin."""

    class Media:
        css = {'all': (settings.FONTAWESOME_CSS_URL, 'core/css/icons.css')}

    @admin.display(description='icon')
    def icon_display(self, obj):
        if not obj.icon:
            return ''
        return format_html('<i class="{}"></i> <tt>{}</tt>', obj.icon, obj.icon)

class CitationUrlAutocompleteMixin:
    """Replaces the default select widget with an incremental-search autocomplete
    for every ForeignKey field that points to CitationUrl.

    Requires CitationUrlAdmin to be registered with search_fields set (it is).
    Mix in before ModelAdmin in the MRO:  class MyAdmin(CitationUrlAutocompleteMixin, admin.ModelAdmin).
    """

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.related_model is CitationUrl:
            kwargs['widget'] = AutocompleteSelect(
                db_field,
                self.admin_site,
                using=kwargs.get('using'),
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

# ==============================================
# FLAT PAGES
# ==============================================

class FlatPageMetaInline(admin.StackedInline):
    model = FlatPageMeta
    can_delete = False
    verbose_name_plural = 'Display settings'

class FlatPageAdminWithMeta(FlatPageAdmin):
    inlines = [FlatPageMetaInline]

admin.site.unregister(FlatPage)
admin.site.register(FlatPage, FlatPageAdminWithMeta)

# ==============================================
# USER
# ==============================================

class SystemACLInlines(admin.StackedInline):
    model = SystemACL
    extra = 0
    exclude=('created', 'modified')

class CustomUserAdmin(UserAdmin):
    list_display = ('username', 'email', 'is_staff', 'date_joined', 'last_login')
    readonly_fields=('date_joined', 'last_login')
    inlines = [SystemACLInlines]

admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)

# ==============================================
# FEATURES
# ==============================================

class FeatureOptionsInlines(admin.StackedInline):
    model = FeatureOption
    extra = 0
    fields = ('value', 'slug', 'description')

@admin.register(Feature)
class FeatureAdmin(admin.ModelAdmin):
    list_display = ('label', 'slug', 'category', 'option_count', 'modified')
    search_fields = ('label', 'slug')
    prepopulated_fields = {'slug': ('label',)}
    readonly_fields = ('created', 'modified')
    fields = ('label', 'slug', 'category', 'multivalued', 'description', 'citations', 'created', 'modified')
    filter_horizontal = ('citations',)
    inlines = [FeatureOptionsInlines]

    @admin.display(description='options')
    def option_count(self, obj):
        return obj.options.count()

@admin.register(FeatureOption)
class FeatureOptionAdmin(admin.ModelAdmin):
    list_filter = ['feature']
    list_display = ('value', 'feature')
    search_fields = ('value', )
    fields = ('feature', 'value', 'slug', 'description', 'citations')
    filter_horizontal = ('citations',)

# ==============================================
# ATTRIBUTES
# ==============================================

class AttributeOptionInline(admin.TabularInline):
    model = AttributeOption
    extra = 0
    fields = ('name', 'slug', 'url', 'icon', 'description')
    prepopulated_fields = {'slug': ('name',)}

@admin.register(Attribute)
class AttributeAdmin(IconDisplayMixin, admin.ModelAdmin):
    list_display = ('name', 'slug', 'icon_display', 'option_count', 'modified')
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('created', 'modified')
    filter_horizontal = ('citations',)
    inlines = [AttributeOptionInline]

    @admin.display(description='options')
    def option_count(self, obj):
        return obj.options.count()


@admin.register(AttributeOption)
class AttributeOptionAdmin(IconDisplayMixin, admin.ModelAdmin):
    list_display = ('name', 'slug', 'attribute', 'icon_display', 'url', 'modified')
    list_filter = ('attribute',)
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('created', 'modified')
    ordering = ('attribute__name', 'name')
    filter_horizontal = ('citations',)

# ==============================================
# DOC PAGES
# ==============================================

class DocPageChildInline(admin.StackedInline):
    model = DocPage
    fk_name = 'parent'
    extra = 0
    fields = ('title', 'slug', 'sort_order', 'description', 'citations')
    prepopulated_fields = {'slug': ('title',)}
    filter_horizontal = ('citations',)

@admin.register(DocPage)
class DocPageAdmin(admin.ModelAdmin):
    list_display = ('title', 'slug', 'parent', 'sort_order', 'modified')
    list_filter = ('parent',)
    search_fields = ('title', 'slug')
    prepopulated_fields = {'slug': ('title',)}
    readonly_fields = ('created', 'modified')
    fields = ('title', 'slug', 'parent', 'sort_order', 'description', 'citations', 'created', 'modified')
    filter_horizontal = ('citations',)
    inlines = [DocPageChildInline]

# ==============================================
# MISC
# ==============================================

class CitationUrlContentInline(admin.StackedInline):
    model = CitationUrlContent
    fields = ('raw_display', 'text_display', 'created')
    readonly_fields = ('raw_display', 'text_display', 'created')
    can_delete = True
    max_num = 0
    verbose_name = "Crawled Content"
    verbose_name_plural = "Crawled Content"

    class Media:
        css = {'all': ('core/css/admin.css',)}

    @admin.display(description='Raw content')
    def raw_display(self, obj):
        size = f'{len(obj.raw.encode("utf-8")):,}' if obj.raw else '0'
        return format_html(
            '<span class="content-size">{} bytes</span>'
            '<textarea class="content-preview" readonly>{}</textarea>',
            size, obj.raw or '',
        )

    @admin.display(description='Text content')
    def text_display(self, obj):
        size = f'{len(obj.text.encode("utf-8")):,}' if obj.text else '0'
        return format_html(
            '<span class="content-size">{} bytes</span>'
            '<textarea class="content-preview" readonly>{}</textarea>',
            size, obj.text or '',
        )

class CitationUrlHasContentFilter(admin.SimpleListFilter):
    title = 'has crawled content'
    parameter_name = 'has_content'

    def lookups(self, request, model_admin):
        return [('yes', 'Yes'), ('no', 'No')]

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(content__isnull=False)
        if self.value() == 'no':
            return queryset.filter(content__isnull=True)


def _make_set_citation_status_action(member: CitationUrl.Status):
    def _action(modeladmin, request, queryset):
        updated = queryset.update(status=member)
        modeladmin.message_user(request, f"Set status '{member.label}' on {updated} citation URL(s).")
    _action.__name__ = f'set_status_{member.name.lower()}'
    _action.short_description = f'Set status → {member.label}'
    return _action


@admin.register(CitationUrl)
class CitationUrlAdmin(admin.ModelAdmin):
    empty_value_display = 'unknown'
    list_display = ('id', 'url', 'status', 'has_content', 'last_title', 'last_statuscode', 'last_modified', 'last_checked')
    search_fields = ('id', 'url', 'last_title')
    list_filter = ['status', CitationUrlHasContentFilter, 'created', 'last_checked', 'last_modified', 'last_statuscode']
    readonly_fields = ['created']
    inlines = [CitationUrlContentInline]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('content')

    @admin.display(description='url')
    def url_display(self, obj):
        return format_html('{} <a href="{}" target="_blank">🔗</a>', obj.url, obj.url)

    @admin.display(description='content', boolean=True)
    def has_content(self, obj):
        return hasattr(obj, 'content')

    @admin.action(description='Clear Title')
    def clear_title(self, request, queryset):
        updated = queryset.update(last_title=None)
        self.message_user(request, f"Cleared title on {updated} citation URL(s).")

    actions = ['clear_title'] + [f'set_status_{m.name.lower()}' for m in CitationUrl.Status]


for _m in CitationUrl.Status:
    setattr(CitationUrlAdmin, f'set_status_{_m.name.lower()}', _make_set_citation_status_action(_m))


class OrgDevelopedSystemsFilter(admin.SimpleListFilter):
    title = 'developed systems'
    parameter_name = 'developed_systems'

    def lookups(self, request, model_admin):
        return [('any', 'Has developed systems'), ('none', 'No developed systems')]

    def queryset(self, request, queryset):
        if self.value() == 'any':
            return queryset.filter(developed_systems__isnull=False).distinct()
        if self.value() == 'none':
            return queryset.filter(developed_systems__isnull=True)


class OrgAcquisitionsFilter(admin.SimpleListFilter):
    title = 'acquisitions'
    parameter_name = 'acquisitions'

    def lookups(self, request, model_admin):
        return [('any', 'Has acquisitions'), ('none', 'No acquisitions')]

    def queryset(self, request, queryset):
        if self.value() == 'any':
            return queryset.filter(acquisitions__isnull=False).distinct()
        if self.value() == 'none':
            return queryset.filter(acquisitions__isnull=True)


class OrgDeveloperOrgsInline(admin.TabularInline):
    """Read-only panel: SystemVersions that list this org as a developer."""
    model = SystemVersion.developer_orgs.through
    extra = 0
    max_num = 0
    can_delete = False
    verbose_name = "Developed System"
    verbose_name_plural = "Developed Systems"
    fields = ('system_link', 'version_label')
    readonly_fields = ('system_link', 'version_label')

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related('systemversion__system')
            .order_by('systemversion__system__name', '-systemversion__ver')
        )

    @admin.display(description='System')
    def system_link(self, obj):
        sv = obj.systemversion
        url = reverse('admin:core_system_change', args=[sv.system_id])
        return format_html('<a href="{}">{}</a>', url, sv.system.name)

    @admin.display(description='Version')
    def version_label(self, obj):
        sv = obj.systemversion
        label = f"v{sv.ver}"
        return label + " (current)" if sv.is_current else label


class OrgAcquisitionInline(admin.TabularInline):
    """Read-only panel: Acquisitions where this org is the acquirer."""
    model = Acquisition
    extra = 0
    max_num = 0
    can_delete = False
    fields = ('system_link', 'year', 'citation')
    readonly_fields = ('system_link', 'year', 'citation')

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related('version__system', 'citation')
            .order_by('version__system__name', 'year')
        )

    @admin.display(description='System')
    def system_link(self, obj):
        sv = obj.version
        url = reverse('admin:core_system_change', args=[sv.system_id])
        return format_html('<a href="{}">{}</a>', url, sv.system.name)


# ==============================================
# LOGOS
# ==============================================

class LogoUploadFormMixin(forms.Form):
    """Adds a file upload that is turned into a deduplicated Logo on save (see LogoUploadAdminMixin)."""
    logo_upload = forms.FileField(
        required=False, label='Upload logo',
        help_text='Upload a new logo file. If an identical file already exists, that Logo is reused '
                  'and the "Logo" selection is replaced.',
    )


class LogoUploadAdminMixin:
    """Admin mixin: point obj.logo at the Logo for an uploaded file (deduplicated by hash)."""
    autocomplete_fields = ('logo',)

    def save_model(self, request, obj, form, change):
        upload = form.cleaned_data.get('logo_upload')
        if upload:
            obj.logo, created = Logo.objects.get_or_create_from_file(upload)
            if not created:
                self.message_user(request, f"Reused existing logo '{obj.logo}' with identical contents.")
        super().save_model(request, obj, form, change)


class LogoAdminForm(forms.ModelForm):
    """Rejects an image whose contents are identical to another Logo's (hashes are unique)."""

    class Meta:
        model = Logo
        fields = '__all__'

    def clean_image(self):
        image = self.cleaned_data.get('image')
        if image and 'image' in self.changed_data:
            duplicate = Logo.objects.filter(hash=logo_utils.file_hash(image)).exclude(pk=self.instance.pk).first()
            if duplicate is not None:
                url = reverse('admin:core_logo_change', args=[duplicate.pk])
                raise forms.ValidationError(format_html(
                    'An identical logo already exists: <a href="{}">{}</a>', url, duplicate))
        return image


@admin.register(Logo)
class LogoAdmin(admin.ModelAdmin):
    form = LogoAdminForm

    class Media:
        css = {'all': ('core/css/admin.css',)}

    list_display = ('id', 'preview', 'image', 'short_hash', 'filesize', 'width', 'height',
                    'color1', 'color2', 'color3', 'mascot', 'mascot_category', 'num_versions', 'num_orgs',
                    'modified')
    list_filter = ('mascot_category', 'created', 'modified')
    list_select_related = ('mascot_category',)
    search_fields = ('image', 'hash', 'description', 'mascot')
    readonly_fields = ('preview', 'hash', 'filesize', 'width', 'height', 'created', 'modified')
    fields = ('preview', 'image', 'hash', 'filesize', 'width', 'height',
              'color1', 'color2', 'color3', 'mascot', 'mascot_category', 'description', 'created', 'modified')

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _num_versions=Count('systemversion_set', distinct=True),
            _num_orgs=Count('organization_set', distinct=True),
        )

    def save_model(self, request, obj, form, change):
        # Keep hash/size/dimensions/colors in sync when the image file is added or replaced.
        # The upload is only written to storage when the model is saved, so store it first
        # for refresh_metadata() to read it.
        if 'image' in form.changed_data:
            upload = form.cleaned_data['image']
            obj.image.save(os.path.basename(upload.name), upload, save=False)
            obj.refresh_metadata(save=False)
        super().save_model(request, obj, form, change)

    @admin.display(description='Logo')
    def preview(self, obj):
        if not obj.image:
            return '-'
        return format_html('<img src="{}" alt="" class="admin-logo-preview">', obj.image.url)

    @admin.display(description='Hash', ordering='hash')
    def short_hash(self, obj):
        return obj.hash[:12]

    @admin.display(description='Versions', ordering='_num_versions')
    def num_versions(self, obj):
        return obj._num_versions

    @admin.display(description='Orgs', ordering='_num_orgs')
    def num_orgs(self, obj):
        return obj._num_orgs

    @admin.action(description='Clear Logo Category')
    def clear_mascot_category(self, request, queryset):
        updated = queryset.update(mascot_category=None)
        self.message_user(request, f"Cleared logo category on {updated} logo(s).")

    actions = ['clear_mascot_category']

    def get_actions(self, request):
        # Logo categories are configurable AttributeOptions, so build one
        # "Set category" action per option at request time
        actions = super().get_actions(request)
        options = AttributeOption.objects.filter(
            attribute__slug=logo_utils.MASCOT_ATTRIBUTE_SLUG).order_by('name')
        for option in options:
            name = f'set_mascot_category_{option.slug}'
            actions[name] = (_make_set_mascot_category_action(option), name,
                             f'Set Logo Category → {option.name}')
        return actions


def _make_set_mascot_category_action(option):
    def _action(modeladmin, request, queryset):
        updated = queryset.update(mascot_category=option)
        modeladmin.message_user(request, f"Set logo category '{option.name}' on {updated} logo(s).")
    _action.__name__ = f'set_mascot_category_{option.slug}'
    return _action


class OrganizationAdminForm(LogoUploadFormMixin, forms.ModelForm):
    former_names = SimpleArrayField(
        forms.CharField(),
        delimiter='\n',
        required=False,
        widget=forms.Textarea(attrs={'rows': 4}),
        help_text='Enter one name per line.',
    )

    class Meta:
        model = Organization
        fields = '__all__'


class OrgHasLogoFilter(admin.SimpleListFilter):
    title = 'has logo'
    parameter_name = 'has_logo'

    def lookups(self, request, model_admin):
        return [('yes', 'Yes'), ('no', 'No')]

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(logo__isnull=False)
        if self.value() == 'no':
            return queryset.filter(logo__isnull=True)


def _make_set_org_type_action(member: OrgType):
    def _action(modeladmin, request, queryset):
        updated = queryset.update(org_type=member)
        modeladmin.message_user(request, f"Set org type '{member.label}' on {updated} organization(s).")
    _action.__name__ = f'set_org_type_{member.name.lower()}'
    _action.short_description = f'Set type → {member.label}'
    return _action


@admin.register(Organization)
class OrganizationAdmin(LogoUploadAdminMixin, CitationUrlAutocompleteMixin, admin.ModelAdmin):
    form = OrganizationAdminForm
    list_display = ('id', 'name', 'slug', 'org_type', 'description', 'stock_symbol', 'countries', 'created', 'modified')
    list_filter = ['org_type', 'stock_exchange', 'stock_delisted', 'created', 'modified', OrgHasLogoFilter, OrgDevelopedSystemsFilter, OrgAcquisitionsFilter]
    search_fields = ('name', 'slug', 'stock_symbol')
    readonly_fields = ('created', 'modified')
    prepopulated_fields = {'slug': ('name',)}
    ordering = ('name',)
    inlines = [OrgDeveloperOrgsInline, OrgAcquisitionInline]
    actions = ['clear_description', 'set_stock_delisted_true', 'set_stock_delisted_false'] + [f'set_org_type_{m.name.lower()}' for m in OrgType]

    @admin.action(description='Clear Description')
    def clear_description(self, request, queryset):
        updated = queryset.update(description='')
        self.message_user(request, f"Cleared description on {updated} organization(s).")

    @admin.action(description='Set Stock Delisted → True')
    def set_stock_delisted_true(self, request, queryset):
        updated = queryset.update(stock_delisted=True)
        self.message_user(request, f"Marked {updated} organization(s) as stock delisted.")

    @admin.action(description='Set Stock Delisted → False')
    def set_stock_delisted_false(self, request, queryset):
        updated = queryset.update(stock_delisted=False)
        self.message_user(request, f"Marked {updated} organization(s) as stock not delisted.")


for _m in OrgType:
    setattr(OrganizationAdmin, f'set_org_type_{_m.name.lower()}', _make_set_org_type_action(_m))

# ==============================================
# SYSTEMS
# ==============================================

@admin.register(System)
class SystemAdmin(admin.ModelAdmin):
    empty_value_display = 'unknown'
    list_display = ('name', 'created', 'modified', 'ver', 'view_count', 'spotlight_enabled', 'spotlight_eligible')
    list_filter = ['created', 'modified', 'spotlight_enabled', 'spotlight_eligible']
    search_fields = ('name', )
    readonly_fields=('view_count', 'created', 'modified' )

class SystemVersionAdminForm(LogoUploadFormMixin, forms.ModelForm):
    former_names = SimpleArrayField(
        forms.CharField(),
        delimiter='\n',
        required=False,
        widget=forms.Textarea(attrs={'rows': 4}),
        help_text='Enter one name per line.',
    )

    class Meta:
        model = SystemVersion
        fields = '__all__'


class SystemVersionCodingAgentInline(admin.TabularInline):
    model = SystemVersionCodingAgent
    extra = 1
    raw_id_fields = ('citation',)
    autocomplete_fields = ('agent',)


@admin.register(SystemVersion)
class SystemVersionAdmin(LogoUploadAdminMixin, CitationUrlAutocompleteMixin, admin.ModelAdmin):
    form = SystemVersionAdminForm
    inlines = [SystemVersionCodingAgentInline]
    empty_value_display = 'unknown'
    raw_id_fields = ('description_citations', 'start_year_citations', 'end_year_citations', 'history_citations')
    list_display = ('system', 'ver', 'creator', 'approved', 'is_current', 'created')
    list_filter = ['created', 'approved', 'is_current']
    readonly_fields=('ver', 'system')
    search_fields = ('system__name', 'system__slug', 'id')
    ordering = ('-created',)
    exclude = ('system', )

@admin.register(SystemFeature)
class SystemFeatureAdmin(admin.ModelAdmin):
    search_fields = ('id',)

@admin.register(SystemACL)
class SystemACLAdmin(admin.ModelAdmin):
    list_display = ('system', 'user', 'created', 'modified')
    list_filter = ['created']
    readonly_fields=('created', 'modified')

class SuggestionCompletedFilter(admin.SimpleListFilter):
    """Shows only uncompleted suggestions unless another choice is selected."""
    title = 'completed'
    parameter_name = 'completed'

    def lookups(self, request, model_admin):
        return [('no', 'No'), ('yes', 'Yes'), ('all', 'All')]

    def value(self):
        return super().value() or 'no'

    def choices(self, changelist):
        # Skip Django's own "All", which clears the parameter and so means "No" here
        choices = super().choices(changelist)
        next(choices)
        yield from choices

    def queryset(self, request, queryset):
        if self.value() == 'all':
            return queryset
        return queryset.filter(completed=self.value() == 'yes')


@admin.register(SystemSuggestion)
class SystemSuggestionAdmin(admin.ModelAdmin):
    list_display = ('name', 'system_url', 'email', 'is_my_system', 'created', 'approved_at', 'system', 'completed', 'create_entry_button')
    list_filter = [SuggestionCompletedFilter, 'is_my_system', 'created', 'approved_at']
    search_fields = ('name', 'email', 'system_url')
    readonly_fields = ('created', 'modified')
    ordering = ('-created',)
    actions = ['mark_completed']

    @admin.action(description='Mark as completed', permissions=['change'])
    def mark_completed(self, request, queryset):
        # update() bypasses SystemSuggestion.save(), which sets approved_at
        updated = queryset.update(completed=True, approved_at=Coalesce('approved_at', timezone.now()))
        self.message_user(request, f"Marked {updated} suggestion(s) as completed.")

    @admin.display(description='Action')
    def create_entry_button(self, obj):
        url = reverse('create_system') + f'?suggestion_id={obj.id}'
        return format_html('<a href="{}" class="button">Create Entry</a>', url)

@admin.register(SystemRecommendation)
class SystemRecommendationAdmin(admin.ModelAdmin):
    list_display = ('system', 'recommendation', 'score', 'created')
    list_filter = ['created', 'system']
    readonly_fields=('created', )
    ordering = ('-created',)

@admin.register(SystemSearchText)
class SystemSearchTextAdmin(admin.ModelAdmin):
    list_display = ('system', 'search_text', 'created')
    readonly_fields = ('created',)
    ordering = ('-created',)
    search_fields = ('system__name',)

@admin.register(SystemVisit)
class SystemVisitAdmin(admin.ModelAdmin):
    list_display = ('system', 'ip_address', 'created')
    list_filter = ['created', 'system']
    search_fields = ('ip_address', 'system__name')
    readonly_fields=('created',)
    ordering = ('-created',)

@admin.register(SystemRedirect)
class SystemRedirectAdmin(admin.ModelAdmin):
    list_display = ('id', 'slug', 'system')
    search_fields = ('slug', 'system__name', 'syste__slug')
    autocomplete_fields = ('system',)
    ordering = ('slug',)

@admin.register(SavedSearch)
class SavedSearchAdmin(IconDisplayMixin, admin.ModelAdmin):
    list_display = ('name', 'description', 'icon_display', 'search_params_link', 'created', 'modified')
    list_filter = ['created', 'modified']
    search_fields = ('name', 'description')
    readonly_fields = ('created', 'modified')

    @admin.display(description='search params')
    def search_params_link(self, obj):
        url = reverse('browse') + '?' + obj.search_params
        return format_html('<a href="{}" target="{}">{}🔗</a>', url, f"_search{obj.id}", obj.search_params)

# ==============================================
# URL MANAGEMENT
# ==============================================

class RepositorySnapshotInline(admin.TabularInline):
    model = RepositorySnapshot
    extra = 0
    max_num = 0       # no adding snapshots via inline
    can_delete = False
    show_change_link = True
    fields = (
        'created',
        'commit_count', 'last_commit_timestamp', 'archival_timestamp',
        'open_pr_count', 'merged_pr_count',
        'open_issue_count', 'closed_issue_count',
        'star_count', 'fork_count',
    )
    readonly_fields = fields

    def get_queryset(self, request):
        return super().get_queryset(request).order_by('-created')


@admin.register(RepositoryInfo)
class RepositoryInfoAdmin(CitationUrlAutocompleteMixin, admin.ModelAdmin):
    list_display = ('sourcerepo_url', 'enabled', 'sourcerepo_url__url', 'last_snapshot', 'snapshot_count',
                    'current__last_commit_timestamp', 'activity_level', 'activity_percentile',
                    'commits_last_90d', 'agent_commits_last_year', 'modified')
    list_filter = ('enabled', 'activity_level', 'source_kind', 'last_snapshot', 'modified')
    readonly_fields = ('created', 'modified', 'last_snapshot', 'current',
                       'activity_updated', 'activity_branch', 'activity_rules_hash', 'commits_last_90d',
                       'commits_last_year', 'agent_commits_last_year', 'authors_last_year',
                       'activity_score', 'activity_percentile', 'activity_level', 'recent_activity')
    search_fields = ('sourcerepo_url__url',)
    inlines = [RepositorySnapshotInline]

    # Weeks of git activity shown on the change page
    RECENT_ACTIVITY_WEEKS = 12

    @admin.display(description='snapshots')
    def snapshot_count(self, obj):
        return obj.snapshots.count()

    @admin.display(description='Recent activity')
    def recent_activity(self, obj):
        """The most recent weeks of git activity (weeks without commits are not stored)."""
        rows = list(obj.activity.order_by('-week')[:self.RECENT_ACTIVITY_WEEKS])
        if not rows:
            return '—'
        return format_html(
            '<table><thead><tr><th>Week of</th><th>Commits</th><th>Coding Agent</th><th>Bot</th>'
            '<th>Authors</th></tr></thead><tbody>{}</tbody></table>',
            format_html_join('', '<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>',
                             ((r.week, r.commits, r.agent_commits, r.bot_commits, r.authors) for r in rows)),
        )

    @admin.action(description='Disable Repository')
    def disable_repository(self, request, queryset):
        updated = queryset.update(enabled=False)
        self.message_user(request, f"Disabled {updated} repository info(s).")

    actions = ['disable_repository']


@admin.register(RepositoryActivity)
class RepositoryActivityAdmin(admin.ModelAdmin):
    """Weekly git activity rows. Written by `collect_repo_info --activity`, so read-only here;
    deleting rows is allowed (the next run rewrites recent weeks, a branch change rewrites all)."""
    list_display = ('repo_url', 'week', 'commits', 'agent_commits', 'bot_commits', 'authors', 'created')
    list_select_related = ('repo__sourcerepo_url',)
    list_filter = ('repo__activity_level', 'week')
    search_fields = ('repo__sourcerepo_url__url',)
    date_hierarchy = 'week'
    ordering = ('-week', 'repo')
    readonly_fields = ('repo', 'week', 'commits', 'agent_commits', 'bot_commits', 'authors', 'created')

    @admin.display(description='Repository', ordering='repo__sourcerepo_url__url')
    def repo_url(self, obj):
        return obj.repo.sourcerepo_url.url

    def has_add_permission(self, request):
        return False


@admin.register(CommitRule)
class CommitRuleAdmin(admin.ModelAdmin):
    """Rules that split commits into Coding Agent / Bot / Other (dbdb/core/utils/repositories/rules.py).

    Changing the enabled rules makes the next `collect_repo_info --activity` run
    rebuild every repo's stored weeks. Try a change on one repo first with
    `manage.py check_commit_rules <system-slug>`, which prints hits per rule id.
    """
    list_display = ('id', 'kind', 'agent', 'target', 'trailer_key', 'pattern', 'enabled', 'host', 'updated')
    list_display_links = ('id', 'pattern')
    list_editable = ('enabled',)
    list_filter = ('kind', 'agent', 'target', 'enabled', 'host')
    list_select_related = ('agent',)
    search_fields = ('pattern', 'trailer_key', 'notes', 'agent__name')
    ordering = ('kind', 'agent__name', 'id')
    readonly_fields = ('created', 'updated')
    fields = ('kind', 'agent', 'target', 'trailer_key', 'pattern', 'enabled', 'host', 'notes', 'created', 'updated')


@admin.register(RepositorySnapshot)
class RepositorySnapshotAdmin(admin.ModelAdmin):
    list_display = (
        'repo', 'status',
        'last_commit_timestamp', 'commit_count',
        'open_pr_count', 'merged_pr_count',
        'open_issue_count', 'closed_issue_count',
        'star_count', 'fork_count',
        'branch_default_name', 'branch_count',
        'archival_timestamp',
        'created',
    )
    list_filter = ('status', 'last_commit_timestamp', 'archival_timestamp', 'created',)
    readonly_fields = (
        'repo', 'created',
        'commit_count', 'last_commit_timestamp', 'last_commit_hash',
        'open_pr_count', 'merged_pr_count', 'last_pr_submitted_at', 'last_pr_closed_at',
        'open_issue_count', 'closed_issue_count', 'last_issue_submitted_at', 'last_issue_closed_at',
        'fork_count', 'star_count',
        'branch_count', 'branch_default_name', 'branch_names',
        'commit_authors', 'pr_authors', 'issue_authors',
        'archival_timestamp',
    )
    ordering = ('-created',)
    search_fields = ('repo__sourcerepo_url__url',)


# ── Custom section ────────────────────────────────────────────────────────────
# Django admin groups by app_label, so "URL Management" models would normally
# appear under "Core".  We swap admin.site's class for a subclass that extracts
# the models in _URL_MGMT_MODELS and re-injects them as a separate virtual section on the
# index page.  Existing registrations are untouched because we change the class
# on the live instance rather than creating a fresh AdminSite.

_URL_MGMT_MODELS = frozenset({'CitationUrl', 'CommitRule', 'RepositoryActivity', 'RepositoryInfo', 'RepositorySnapshot'})


class _DBDBAdminSite(admin.AdminSite):
    def get_app_list(self, request, app_label=None):
        app_list = super().get_app_list(request, app_label)

        # Only reorganise on the top-level index (no app_label filter).
        if app_label is not None:
            return app_list

        url_models: list = []
        for app in app_list:
            if app['app_label'] == 'core':
                kept, moved = [], []
                for m in app['models']:
                    (moved if m['object_name'] in _URL_MGMT_MODELS else kept).append(m)
                app['models'] = kept
                url_models = moved
                break

        if url_models:
            app_list.append({
                'name': 'URL Management',
                'app_label': 'url_management',
                'app_url': '#',
                'has_module_perms': True,
                'models': url_models,
            })

        return app_list


admin.site.__class__ = _DBDBAdminSite
