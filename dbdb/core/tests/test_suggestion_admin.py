import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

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
        self.assertIsNotNone(rza.approved_at)
        self.assertFalse(other.completed)
        self.assertIsNone(other.approved_at)
        self.assertEqual(self._listing(), ({'Method Man DB'}, ['No']))

    def test_mark_completed_action_keeps_approved_at(self):
        approved_at = timezone.now() - datetime.timedelta(days=36)
        rza = SystemSuggestion.objects.get(name='RZA DB')
        SystemSuggestion.objects.filter(pk=rza.pk).update(approved_at=approved_at)
        self.client.post(self.url, {'action': 'mark_completed', '_selected_action': [rza.pk]})
        rza.refresh_from_db()
        self.assertTrue(rza.completed)
        self.assertEqual(rza.approved_at, approved_at)


class SystemSuggestionApprovedAtTestCase(TestCase):
    """Saving a completed suggestion sets approved_at once."""

    def test_set_when_completed(self):
        suggestion = SystemSuggestion.objects.create(name='Raekwon DB', system_url='https://raekwon.example.com')
        self.assertIsNone(suggestion.approved_at)
        suggestion.completed = True
        suggestion.save(update_fields=['completed'])
        suggestion.refresh_from_db()
        approved_at = suggestion.approved_at
        self.assertIsNotNone(approved_at)
        # Saving again, or reopening the suggestion, keeps the timestamp
        suggestion.save()
        suggestion.completed = False
        suggestion.save()
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.approved_at, approved_at)
