from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from dbdb.core.models import SystemSuggestion


class SystemSuggestionAdminCompletedFilterTestCase(TestCase):
    """The suggestion listing hides completed entries by default."""

    fixtures = ['adminuser.json']

    def setUp(self):
        self.client.force_login(User.objects.get(username='admin'))
        self.url = reverse('admin:core_systemsuggestion_changelist')
        SystemSuggestion.objects.create(name='RZA DB', system_url='https://rza.example.com')
        SystemSuggestion.objects.create(name='GZA DB', system_url='https://gza.example.com', completed=True)

    def _listing(self, **params):
        """The names listed, and the selected choice of the filter."""
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        cl = response.context['cl']
        spec = next(s for s in cl.filter_specs if s.title == 'completed')
        choices = list(spec.choices(cl))
        self.assertEqual([c['display'] for c in choices], ['No', 'Yes', 'All'])
        return {s.name for s in cl.result_list}, [c['display'] for c in choices if c['selected']]

    def test_uncompleted_by_default(self):
        self.assertEqual(self._listing(), ({'RZA DB'}, ['No']))

    def test_other_choices(self):
        self.assertEqual(self._listing(completed='no'), ({'RZA DB'}, ['No']))
        self.assertEqual(self._listing(completed='yes'), ({'GZA DB'}, ['Yes']))
        self.assertEqual(self._listing(completed='all'), ({'RZA DB', 'GZA DB'}, ['All']))

    def test_mark_completed_action(self):
        other = SystemSuggestion.objects.create(name='Method Man DB', system_url='https://methodman.example.com')
        rza = SystemSuggestion.objects.get(name='RZA DB')
        response = self.client.post(self.url, {'action': 'mark_completed', '_selected_action': [rza.pk]}, follow=True)
        self.assertContains(response, 'Marked 1 suggestion(s) as completed.')
        rza.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(rza.completed)
        self.assertFalse(other.completed)
        self.assertEqual(self._listing(), ({'Method Man DB'}, ['No']))
