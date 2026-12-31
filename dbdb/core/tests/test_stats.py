from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from dbdb.core.models import AttributeOption, Logo, System, SystemVersion
from dbdb.core.utils.logos import MASCOT_ATTRIBUTE_SLUG


def _option(attr_slug, slug):
    return AttributeOption.objects.get(attribute__slug=attr_slug, slug=slug)


# ==============================================
# StatsAttributeLeaderboardsTestCase
# ==============================================
class StatsAttributeLeaderboardsTestCase(TestCase):
    """Leaderboards for Tags, Governance, and Logo Mascot category."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        admin = get_user_model().objects.get(username='admin')
        self.tags = list(AttributeOption.objects.filter(attribute__slug='tag').order_by('slug')[:2])
        self.governance = AttributeOption.objects.filter(attribute__slug='governance').order_by('slug').first()
        self.bird = _option(MASCOT_ATTRIBUTE_SLUG, 'bird')
        self.letter = _option(MASCOT_ATTRIBUTE_SLUG, 'letter')
        for i, (name, tags, mascot) in enumerate((('RZA DB', self.tags, self.bird),
                                                  ('GZA DB', self.tags[:1], self.bird),
                                                  ('Method Man DB', [], self.letter))):
            logo = Logo.objects.create(hash=f'{i:064x}', mascot_category=mascot)
            system = System.objects.create(name=name, slug=name.lower().replace(' ', '-'))
            # A non-current version must not count
            SystemVersion.objects.create(system=system, logo=logo, is_current=False, approved=True, creator=admin)
            sv = SystemVersion.objects.create(system=system, logo=logo, is_current=True, approved=True, creator=admin)
            sv.tags.set(tags)
            if tags:
                sv.governance.set([self.governance])

    def _stat(self, response, label):
        return next(s for s in response.context['stats'] if s.label == label)

    def test_overview_lists_new_leaderboards(self):
        response = self.client.get(reverse('stats'))
        self.assertEqual(response.status_code, 200)

        tags = self._stat(response, 'Tags')
        counts = {i.slug: i.value for i in tags.items}
        self.assertEqual(counts[self.tags[0].slug], 2)
        self.assertEqual(counts[self.tags[1].slug], 1)
        self.assertEqual(tags.search_field, 'tag')

        governance = self._stat(response, 'Governance')
        self.assertEqual({i.slug: i.value for i in governance.items}[self.governance.slug], 2)
        self.assertEqual(governance.search_field, 'governance')

        mascot = self._stat(response, 'Logo Mascot')
        self.assertEqual([(i.slug, i.value) for i in mascot.items][:2], [('bird', 2), ('letter', 1)])
        self.assertEqual(mascot.search_field, 'mascot')

        self.assertContains(response, 'href="/browse?mascot=bird"')
        self.assertContains(response, f'href="/browse?tag={self.tags[0].slug}"')
        if self.bird.icon:
            self.assertContains(response, f'<i class="{self.bird.icon}"></i>')

    def test_detailed_pages(self):
        for stats_type, label in (('tag', 'Tags'), ('governance', 'Governance'), ('mascot', 'Logo Mascot')):
            response = self.client.get(reverse('stats_detailed', args=[stats_type]))
            self.assertEqual(response.status_code, 200)
            stats = response.context['stats']
            self.assertEqual([s.label for s in stats], [label])
            # The full listing keeps every entry (none dropped by the slice)
            self.assertEqual(len(stats[0].items), stats[0].count)


# ==============================================
# StatsDetailedUrlTestCase
# ==============================================
class StatsDetailedUrlTestCase(TestCase):
    """Detailed leaderboard URLs accept hyphenated stats types."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def test_hyphenated_types(self):
        for stats_type, label in (('data-model', 'Data Model'),
                                  ('query-interface', 'Query Interface'),
                                  ('acquired-by', 'Acquisitions')):
            url = reverse('stats_detailed', args=[stats_type])
            self.assertEqual(url, f'/stats/{stats_type}')
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([s.label for s in response.context['stats']], [label])
