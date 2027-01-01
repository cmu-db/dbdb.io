from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from dbdb.core.models import Attribute, AttributeOption, Logo, System, SystemVersion, SystemVersionCodingAgent
from dbdb.core.utils.logos import MASCOT_ATTRIBUTE_SLUG


def _option(attr_slug, slug):
    return AttributeOption.objects.get(attribute__slug=attr_slug, slug=slug)


# ==============================================
# StatsAttributeLeaderboardsTestCase
# ==============================================
class StatsAttributeLeaderboardsTestCase(TestCase):
    """Leaderboards for Tags, Coding Agent, and Logo Mascot category."""

    fixtures = ['adminuser.json', 'core_features.json', 'core_attributes.json', 'core_system.json']

    def setUp(self):
        admin = get_user_model().objects.get(username='admin')
        self.tags = list(AttributeOption.objects.filter(attribute__slug='tag').order_by('slug')[:2])
        attribute, _ = Attribute.objects.get_or_create(slug='agent', defaults={'name': 'Coding Agent', 'sv_field': 'coding_agents'})
        self.agent, _ = AttributeOption.objects.get_or_create(attribute=attribute, slug='claude', defaults={'name': 'Claude'})
        self.bird = _option(MASCOT_ATTRIBUTE_SLUG, 'bird')
        self.letter = _option(MASCOT_ATTRIBUTE_SLUG, 'letter')
        for i, (name, tags, mascot) in enumerate((('RZA DB', self.tags, self.bird),
                                                  ('GZA DB', self.tags[:1], self.bird),
                                                  ('Method Man DB', [], self.letter))):
            logo = Logo.objects.create(hash=f'{i:064x}', mascot_category=mascot)
            system = System.objects.create(name=name, slug=name.lower().replace(' ', '-'))
            # A non-current version must not count
            old = SystemVersion.objects.create(system=system, logo=logo, is_current=False, approved=True, creator=admin)
            SystemVersionCodingAgent.objects.create(system_version=old, agent=self.agent)
            sv = SystemVersion.objects.create(system=system, logo=logo, is_current=True, approved=True, creator=admin)
            sv.tags.set(tags)
            if tags:
                SystemVersionCodingAgent.objects.create(system_version=sv, agent=self.agent)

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

        agents = self._stat(response, 'Coding Agent')
        self.assertEqual({i.slug: i.value for i in agents.items}, {'claude': 2})
        self.assertContains(response, 'href="/browse?agent=claude"')
        self.assertNotIn('Governance', [s.label for s in response.context['stats']])

        mascot = self._stat(response, 'Logo Mascot')
        self.assertEqual([(i.slug, i.value) for i in mascot.items][:2], [('bird', 2), ('letter', 1)])
        self.assertEqual(mascot.search_field, 'mascot')

        self.assertContains(response, 'href="/browse?mascot=bird"')
        self.assertContains(response, f'href="/browse?tag={self.tags[0].slug}"')
        if self.bird.icon:
            self.assertContains(response, f'<i class="{self.bird.icon}"></i>')

    def test_detailed_pages(self):
        for stats_type, label in (('tag', 'Tags'), ('agent', 'Coding Agent'), ('mascot', 'Logo Mascot')):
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
