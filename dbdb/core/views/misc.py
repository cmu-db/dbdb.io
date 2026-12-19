import datetime

from django.conf import settings
from django.db.models import OuterRef, Q, Subquery
from django.http import HttpResponse
from django.http.response import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import cache_control

from lxml import etree

from django.contrib.flatpages.models import FlatPage

from dbdb.core.models import Attribute, Feature, FlatPageMeta, Organization, System, SystemVersion

SITEMAP_NAMESPACE = 'https://www.sitemaps.org/schemas/sitemap/0.9'
SITEMAP_PREFIX = '{%s}' % SITEMAP_NAMESPACE
SITEMAP_NSMAP = {None: SITEMAP_NAMESPACE}


# ==============================================
# EmptyFieldsView
# ==============================================

# Reverse-FK accessors on SystemVersion that are worth exposing as searchable
# fields even though _meta.get_fields() returns them as ManyToOneRel objects.
_REVERSE_FK_FIELDS = frozenset({
    'acquisitions',
})

@method_decorator(cache_control(private=True), name='dispatch')
class EmptyFieldsView(View):

    template_name = 'core/empty_fields.html'

    def build_search_fields(include_citations=False):
        import django.db.models.fields

        IGNORE_TYPES = [
            django.db.models.fields.AutoField,
            django.db.models.fields.related.ForeignKey,
            django.db.models.fields.related.ManyToOneRel,
            django.db.models.fields.related.OneToOneRel,
            #django.db.models.fields.related.ManyToManyField,
        ]
        IGNORE_NAMES = [
            "ver",
            "comment",
            "features",
            "created",
            "is_current",
            "systemversion",
        ]

        version_fields = []
        for f in SystemVersion._meta.get_fields():
            if f.name.endswith("_citations") and not include_citations:
                continue

            # The logo is a ForeignKey to Logo, but it is still searchable
            if f.name == "logo":
                version_fields.extend(["logo", "logo__SVG"])
                continue

            if type(f) not in IGNORE_TYPES and \
               f.name not in IGNORE_NAMES:
                version_fields.append(f.name)


        version_fields.extend(_REVERSE_FK_FIELDS)
        return version_fields

    @method_decorator(login_required)
    def get(self, request):
        import django.db.models.fields

        if not request.user.is_authenticated:
            return redirect( settings.LOGIN_URL + '?next=' + reverse('fields') )
        elif not request.user.is_superuser and not request.user.is_staff:
            raise Http404()

        version_fields = EmptyFieldsView.build_search_fields()
        versions = SystemVersion.objects.filter(is_current=True)

        search_field = request.GET.get('field')
        search_reverse = request.GET.get('reverse', False)
        if search_field:
            query = None
            field = None
            field_name = None
            field_type = None

            if search_field in version_fields:
                if search_field in _REVERSE_FK_FIELDS:
                    # Reverse FK: find versions with no related objects
                    query = Q(**{search_field + '__isnull': True})
                elif search_field.endswith("__SVG"):
                    field = SystemVersion._meta.get_field(search_field[:-5])
                    field_name = field.name
                    field_type = type(field)
                    query = Q(logo__image__endswith=".svg")
                elif search_field == "logo":
                    field = SystemVersion._meta.get_field("logo")
                    field_name = field.name
                    field_type = type(field)
                    query = Q(logo__isnull=True)
                else:
                    field = SystemVersion._meta.get_field(search_field)
                    field_name = field.name
                    field_type = type(field)

                    if field_type == django.db.models.fields.PositiveIntegerField:
                        query = Q(**{field_name: None})
                    elif field_type == django.db.models.fields.related.ManyToManyField:
                        query = Q(**{field_name + '__isnull': True})
                    else:
                        query = Q(**{field_name: ''})
            else:
                raise Exception("Invalid field '%s'" % search_field)

            if search_reverse:
                versions = versions.filter(~query)
            else:
                versions = versions.filter(query)

            # distinct() prevents duplicate rows from the outer-join used by isnull
            versions = list(versions.distinct().order_by('system__name'))
            for version in versions:
                version.href = request.build_absolute_uri(version.system.get_absolute_url())
                if search_field in _REVERSE_FK_FIELDS:
                    version.value = ', '.join(
                        str(o) for o in getattr(version, search_field).all()
                    )
                elif field_type == django.db.models.fields.related.ManyToManyField:
                    version.value = ', '.join(
                        str(o) for o in getattr(version, field_name).all()
                    )
                else:
                    version.value = getattr(version, field_name, None)
        ## IF

        num_systems = System.objects.all().count()
        fields = sorted(version_fields)

        return render(request, self.template_name, {
            'activate': 'empty', # NAV-LINKS
            'versions': versions,
            'field': search_field,
            'reverse': search_reverse,
            'fields': fields,
            'match_percent': "%.1f" % (100 * (len(versions) / num_systems)),
            'num_systems': num_systems,
        })

    pass


# ==============================================
# SitemapView
# ==============================================
@method_decorator(cache_control(public=True, max_age=14400), name='dispatch')
class SitemapView(View):

    def get(self, request):
        response = HttpResponse(content_type='text/xml; charset=utf-8')

        root = etree.Element(SITEMAP_PREFIX+'urlset', nsmap=SITEMAP_NSMAP)
        tree = etree.ElementTree(root)

        # Stats Page
        url = etree.SubElement(root, 'url')
        loc = etree.SubElement(url, 'loc')
        loc.text = request.build_absolute_uri( reverse('stats') )
        lastmod = etree.SubElement(url, 'lastmod')
        lastmod.text = datetime.date.today().isoformat()
        changefreq = etree.SubElement(url, 'changefreq')
        changefreq.text = 'weekly'

        # Suggest System page
        url = etree.SubElement(root, 'url')
        loc = etree.SubElement(url, 'loc')
        loc.text = request.build_absolute_uri(reverse('system_suggestion'))
        changefreq = etree.SubElement(url, 'changefreq')
        changefreq.text = 'monthly'

        # Systems — lastmod from the current approved SystemVersion's created date
        sv_created_sq = Subquery(
            SystemVersion.objects.filter(
                system=OuterRef('pk'),
                is_current=True,
            ).values('created')[:1]
        )
        systems_qs = System.objects.annotate(sv_created=sv_created_sq).order_by('name')
        for system in systems_qs.iterator():
            url = etree.SubElement(root, 'url')
            loc = etree.SubElement(url, 'loc')
            loc.text = request.build_absolute_uri( reverse('system', args=[system.slug]) )
            lastmod = etree.SubElement(url, 'lastmod')
            lastmod.text = (system.sv_created or system.modified).date().isoformat()
            changefreq = etree.SubElement(url, 'changefreq')
            changefreq.text = 'weekly'

        # Organizations
        for org in Organization.objects.order_by('name').iterator():
            url = etree.SubElement(root, 'url')
            loc = etree.SubElement(url, 'loc')
            loc.text = request.build_absolute_uri( reverse('organization', args=[org.slug]) )
            lastmod = etree.SubElement(url, 'lastmod')
            lastmod.text = org.modified.date().isoformat()
            changefreq = etree.SubElement(url, 'changefreq')
            changefreq.text = 'monthly'

        # # Docs overview
        # for doc_url_name, doc_args in [('docs', []), ('docs-sys-attrs', [])]:
        #     url = etree.SubElement(root, 'url')
        #     loc = etree.SubElement(url, 'loc')
        #     loc.text = request.build_absolute_uri(reverse(doc_url_name))
        #     changefreq = etree.SubElement(url, 'changefreq')
        #     changefreq.text = 'monthly'
        #
        # # Docs feature pages
        # for feature in Feature.objects.order_by('category', 'label').iterator():
        #     url = etree.SubElement(root, 'url')
        #     loc = etree.SubElement(url, 'loc')
        #     loc.text = request.build_absolute_uri(reverse('docs-feature', args=[feature.slug]))
        #     lastmod = etree.SubElement(url, 'lastmod')
        #     lastmod.text = feature.modified.date().isoformat()
        #     changefreq = etree.SubElement(url, 'changefreq')
        #     changefreq.text = 'monthly'
        #
        # # Docs attribute pages
        # for attribute in Attribute.objects.order_by('name').iterator():
        #     url = etree.SubElement(root, 'url')
        #     loc = etree.SubElement(url, 'loc')
        #     loc.text = request.build_absolute_uri(reverse('docs-attribute', args=[attribute.slug]))
        #     lastmod = etree.SubElement(url, 'lastmod')
        #     lastmod.text = attribute.modified.date().isoformat()
        #     changefreq = etree.SubElement(url, 'changefreq')
        #     changefreq.text = 'monthly'

        # Flatpages
        meta_by_page_id = {
            m.page_id: m for m in FlatPageMeta.objects.all()
        }
        for page in FlatPage.objects.order_by('url').iterator():
            url = etree.SubElement(root, 'url')
            loc = etree.SubElement(url, 'loc')
            loc.text = request.build_absolute_uri(page.url)
            meta = meta_by_page_id.get(page.pk)
            if meta:
                lastmod = etree.SubElement(url, 'lastmod')
                lastmod.text = meta.modified.date().isoformat()
            changefreq = etree.SubElement(url, 'changefreq')
            changefreq.text = 'monthly'

        tree.write(response, encoding='UTF-8', pretty_print=True, xml_declaration=True)

        return response

    pass
