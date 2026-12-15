"""Tests for the citation_link / citation_factbox_link template tags and the factbox DEAD/SPAM boxes."""
import re

from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse

from dbdb.core.models import CitationUrl, Organization, SystemVersion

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
        self.assertIn('<i class="fa-brands fa-twitter"></i>ODB', html)
        # No whitespace after the label inside the box
        self.assertRegex(html, r'<span class="cite-meta ms-1 px-1"[^>]*><i class="fa-solid fa-skull-crossbones"></i>Dead</span>')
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
