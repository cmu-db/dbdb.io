"""Tests for the citation_link / citation_factbox_link template tags and the factbox DEAD/SPAM boxes."""
import re

from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse

from dbdb.core.models import CitationUrl, Organization, SystemVersion
from dbdb.core.utils.urls import factbox_url

Status = CitationUrl.Status
ARCHIVE = 'web.archive.org'


def _render(source, **context):
    return Template('{% load citations %}' + source).render(Context(context))


def _fact(html, label):
    """The <dd> of the first factbox fact titled `label`."""
    match = re.search(rf'<dt>{label}</dt>\s*<dd>(.*?)</dd>', html, re.S)
    assert match, f'no {label} fact'
    return match.group(1)


class CitationLinkTagTestCase(TestCase):

    def test_dead_links_to_archive_by_default(self):
        c = CitationUrl.objects.create(url='https://rza.example.com/', status=Status.DEAD)
        html = _render('{% citation_link c %}', c=c)
        self.assertIn('Dead', html)
        self.assertIn(ARCHIVE, html)
        self.assertIn('Check Archive', html)

    def test_archive_false_hides_archive_link(self):
        c = CitationUrl.objects.create(url='https://gza.example.com/', status=Status.SPAM)
        html = _render('{% citation_link c archive=False %}', c=c)
        self.assertIn('Spam', html)
        self.assertNotIn(ARCHIVE, html)
        self.assertNotIn('Check Archive', html)


class CitationFactboxLinkTagTestCase(TestCase):

    def test_ok_url_is_a_plain_link(self):
        c = CitationUrl.objects.create(url='https://method.example.com/', status=Status.VALID)
        html = _render('{% citation_factbox_link c %}', c=c)
        self.assertIn('href="https://method.example.com/"', html)
        self.assertNotIn('cite-meta', html)

    def test_dead_url_is_linked_with_dead_box(self):
        c = CitationUrl.objects.create(url='https://odb.example.com/', status=Status.DEAD)
        html = _render('{% citation_factbox_link c label="ODB" icon="fa-brands fa-twitter" %}', c=c)
        self.assertIn('href="https://odb.example.com/"', html)
        # The icon is kept on the same line as its label
        self.assertIn('<a class="text-nowrap" href="https://odb.example.com/"', html)
        self.assertIn('<i class="fa-brands fa-twitter"></i><span class="text-wrap">ODB</span>', html)
        # No whitespace after the label inside the box
        self.assertRegex(html, r'<span class="cite-meta ms-1 px-1 text-nowrap"[^>]*><i class="fa-solid fa-skull-crossbones"></i>Dead</span>')
        self.assertNotIn(ARCHIVE, html)
        self.assertNotIn('line-through', html)

    def test_spam_url_is_crossed_out_not_linked(self):
        c = CitationUrl.objects.create(url='https://raekwon.example.com/', status=Status.SPAM)
        html = _render('{% citation_factbox_link c %}', c=c)
        self.assertNotIn('href=', html)
        self.assertIn('text-decoration-line-through', html)
        self.assertIn('Spam', html)
        self.assertNotIn(ARCHIVE, html)


class FactboxCitationStatusTestCase(TestCase):

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def test_system_factbox(self):
        dead = CitationUrl.objects.create(url='https://docs.wutang.example.com/', status=Status.DEAD)
        spam = CitationUrl.objects.create(url='https://en.wikipedia.org/wiki/Wu-Tang', status=Status.SPAM)
        sv = SystemVersion.objects.get(system__slug='sqlite', is_current=True)
        SystemVersion.objects.filter(pk=sv.pk).update(docs_url=dead, wikipedia_url=spam)
        html = self.client.get(reverse('system', args=['sqlite'])).content.decode()

        docs = _fact(html, 'Tech Docs')
        self.assertIn('href="https://docs.wutang.example.com/"', docs)
        self.assertIn('Dead', docs)
        self.assertNotIn(ARCHIVE, docs)

        wiki = _fact(html, 'Wikipedia')
        self.assertIn('text-decoration-line-through', wiki)
        self.assertNotIn('href="https://en.wikipedia.org', wiki)
        self.assertIn('Spam', wiki)
        self.assertNotIn(ARCHIVE, wiki)

    def test_status_box_comes_before_footnote(self):
        dead = CitationUrl.objects.create(url='https://blog.wutang.example.com/', status=Status.DEAD)
        sv = SystemVersion.objects.get(system__slug='sqlite', is_current=True)
        SystemVersion.objects.filter(pk=sv.pk).update(blog_url=dead)
        html = self.client.get(reverse('system', args=['sqlite'])).content.decode()
        blog = _fact(html, 'Blog')
        self.assertIn('class="cites"', blog)
        self.assertLess(blog.index('Dead'), blog.index('class="cites"'))

    def test_organization_factbox(self):
        spam = CitationUrl.objects.create(url='https://shaolin.example.com/', status=Status.SPAM)
        dead = CitationUrl.objects.create(url='https://www.linkedin.com/company/shaolin', status=Status.DEAD)
        Organization.objects.create(name='Shaolin', slug='shaolin', url=spam, linkedin_url=dead)
        html = self.client.get(reverse('organization', args=['shaolin'])).content.decode()

        website = _fact(html, 'Website')
        self.assertIn('text-decoration-line-through', website)
        self.assertIn('Spam', website)
        self.assertNotIn(ARCHIVE, website)

        linkedin = _fact(html, 'LinkedIn')
        self.assertIn('href="https://www.linkedin.com/company/shaolin"', linkedin)
        self.assertIn('fa-brands fa-linkedin', linkedin)
        self.assertIn('Dead', linkedin)
        self.assertNotIn(ARCHIVE, linkedin)


class FactboxUrlTestCase(TestCase):
    """dbdb.core.utils.urls.factbox_url: shortened labels and icons per URL kind."""

    def test_website_strips_scheme_and_trailing_slash(self):
        self.assertEqual(factbox_url('https://www.wutang.example.com/', 'website'),
                         ('www.wutang.example.com', 'fa-solid fa-globe'))
        self.assertEqual(factbox_url('http://wutang.example.com/36/chambers/', 'website')[0],
                         'wutang.example.com/36/chambers')

    def test_source_brand_hosts(self):
        self.assertEqual(factbox_url('https://github.com/wu-tang/clan', 'source'),
                         ('/wu-tang/clan', 'fa-brands fa-github'))
        self.assertEqual(factbox_url('https://gitlab.com/rza/chambers/', 'source'),
                         ('/rza/chambers', 'fa-brands fa-gitlab'))
        self.assertEqual(factbox_url('https://bitbucket.org/gza/liquid-swords', 'source'),
                         ('/gza/liquid-swords', 'fa-brands fa-bitbucket'))

    def test_source_other_host(self):
        self.assertEqual(factbox_url('https://sourceforge.net/projects/method/', 'source'),
                         ('sourceforge.net/projects/method', 'fa-solid fa-code'))

    def test_docs_and_blog_icons(self):
        self.assertEqual(factbox_url('https://docs.wutang.example.com/', 'docs'),
                         ('docs.wutang.example.com', 'fa-solid fa-book'))
        self.assertEqual(factbox_url('https://blog.wutang.example.com/', 'blog'),
                         ('blog.wutang.example.com', 'fa-solid fa-blog'))

    def test_crunchbase(self):
        self.assertEqual(factbox_url('https://www.crunchbase.com/organization/wu-tang-financial', 'crunchbase'),
                         ('/organization/wu-tang-financial', 'fa-solid fa-sack-dollar'))

    def test_linkedin_and_twitter(self):
        self.assertEqual(factbox_url('https://www.linkedin.com/company/shaolin/', 'linkedin'),
                         ('/company/shaolin', 'fa-brands fa-linkedin'))
        self.assertEqual(factbox_url('https://x.com/@raekwon', 'twitter'),
                         ('@raekwon', 'fa-brands fa-twitter'))

    def test_wikipedia_english_title(self):
        self.assertEqual(factbox_url('https://en.wikipedia.org/wiki/Wu-Tang_Clan', 'wikipedia'),
                         ('Wu-Tang Clan', 'fa-brands fa-wikipedia-w'))
        self.assertEqual(factbox_url('https://en.wikipedia.org/wiki/Method_Man_%28rapper%29', 'wikipedia')[0],
                         'Method Man (rapper)')
        self.assertEqual(factbox_url('https://en.m.wikipedia.org/wiki/Wu-Tang_Clan#Solo_careers', 'wikipedia')[0],
                         'Wu-Tang Clan § Solo careers')

    def test_wikipedia_other_language(self):
        self.assertEqual(factbox_url('https://fr.wikipedia.org/wiki/Base_de_donn%C3%A9es', 'wikipedia')[0],
                         'fr:Base de données')

    def test_wikipedia_non_wikipedia_url_falls_back(self):
        self.assertEqual(factbox_url('https://www.wutang.example.com/history', 'wikipedia'),
                         ('www.wutang.example.com/history', 'fa-brands fa-wikipedia-w'))

    def test_brand_shortcuts_need_matching_host(self):
        # A non-Crunchbase URL in the crunchbase field keeps its host
        self.assertEqual(factbox_url('https://wutang.example.com/organization/x', 'crunchbase')[0],
                         'wutang.example.com/organization/x')


class FactboxShortUrlPageTestCase(TestCase):

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def test_system_factbox_short_urls(self):
        src = CitationUrl.objects.create(url='https://github.com/wu-tang/clan', status=Status.VALID)
        wiki = CitationUrl.objects.create(url='https://en.wikipedia.org/wiki/Wu-Tang_Clan', status=Status.VALID)
        sv = SystemVersion.objects.get(system__slug='sqlite', is_current=True)
        SystemVersion.objects.filter(pk=sv.pk).update(sourcerepo_url=src, wikipedia_url=wiki)
        html = self.client.get(reverse('system', args=['sqlite'])).content.decode()

        source = _fact(html, 'Source Code')
        self.assertIn('<i class="fa-brands fa-github"></i><span class="text-wrap">/wu-tang/clan</span></a>', source)
        self.assertIn('title="https://github.com/wu-tang/clan"', source)
        self.assertIn('<i class="fa-brands fa-wikipedia-w"></i><span class="text-wrap">Wu-Tang Clan</span></a>', _fact(html, 'Wikipedia'))

    def test_organization_factbox_short_urls(self):
        cb = CitationUrl.objects.create(url='https://www.crunchbase.com/organization/shaolin', status=Status.VALID)
        site = CitationUrl.objects.create(url='https://shaolin.example.com/', status=Status.VALID)
        Organization.objects.create(name='Shaolin', slug='shaolin', url=site, crunchbase_url=cb)
        html = self.client.get(reverse('organization', args=['shaolin'])).content.decode()
        self.assertIn('<i class="fa-solid fa-sack-dollar"></i><span class="text-wrap">/organization/shaolin</span></a>', _fact(html, 'Crunchbase'))
        self.assertIn('<i class="fa-solid fa-globe"></i><span class="text-wrap">shaolin.example.com</span></a>', _fact(html, 'Website'))
