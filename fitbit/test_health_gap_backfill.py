from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, SimpleTestCase

from fitbit.models import FitbitAccount, FitbitMinuteMetric
from fitbit.management.commands import backfill_health_gap as gap


class HealthGapStorageTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 11, 20, tzinfo=gap.KST)
        self.end = self.start + timedelta(days=2)
        self.source = FitbitAccount.objects.create(
            user=get_user_model().objects.create_user('old'), fitbit_user_id='shared',
            access_token='fake', refresh_token='fake', expires_at=self.end,
        )
        self.profiles = [self.source]

    def test_preview_preserves_existing_values_and_apply_is_idempotent(self):
        old = FitbitMinuteMetric._base_manager.create(account=self.source, timestamp=self.start, heart_rate=77, step_count=9)
        values = {self.start: 99, self.start + timedelta(minutes=1): 80}
        self.assertEqual(gap.fill(self.source, self.profiles, 'heart_rate', values, self.start, self.end, True)['missing'], 1)
        self.assertEqual(FitbitMinuteMetric.objects.count(), 1)
        result = gap.fill(self.source, self.profiles, 'heart_rate', values, self.start, self.end, False)
        self.assertEqual(result['created'], 1)
        self.assertEqual(gap.fill(self.source, self.profiles, 'heart_rate', values, self.start, self.end, False)['missing'], 0)
        old.refresh_from_db()
        self.assertEqual((old.heart_rate, old.step_count), (77, 9))
        gap.fill(self.source, self.profiles, 'spo2', {self.start: 97}, self.start, self.end, False)
        old.refresh_from_db()
        self.assertEqual((old.heart_rate, old.step_count, old.spo2), (77, 9, 97))

    def test_routes_replacement_and_respects_enrollment_and_global_bounds(self):
        boundary = self.start + timedelta(days=1)
        self.source.participant_ended_at = boundary
        self.source.join_date = self.start + timedelta(minutes=1)
        self.source.save()
        new = FitbitAccount.objects.create(user=get_user_model().objects.create_user('new'), fitbit_user_id='shared', source_account=self.source, participant_started_at=boundary, join_date=boundary, expires_at=self.end)
        values = {self.start: 70, self.start + timedelta(minutes=1): 80, boundary: 90, self.end: 100}
        gap.fill(self.source, [self.source, new], 'heart_rate', values, self.start, self.end, False)
        self.assertEqual(list(FitbitMinuteMetric._base_manager.order_by('timestamp').values_list('account_id', 'heart_rate')), [(self.source.pk, 80), (new.pk, 90)])

    def test_overlap_rolls_back_entire_metric_day(self):
        new = FitbitAccount.objects.create(user=get_user_model().objects.create_user('new'), fitbit_user_id='shared', source_account=self.source, participant_started_at=self.start + timedelta(days=1), expires_at=self.end)
        with self.assertRaises(CommandError):
            gap.fill(self.source, [self.source, new], 'spo2', {self.start: 97, self.start + timedelta(days=1): 98}, self.start, self.end, False)
        self.assertFalse(FitbitMinuteMetric._base_manager.exists())

    def test_unclassified_asleep_fits_schema_and_fills_null_without_changing_detail(self):
        # SQLite does not enforce VARCHAR length, so also run field validation.
        field = FitbitMinuteMetric._meta.get_field('sleep_stage')
        self.assertEqual(field.clean('asleep', None), 'asleep')
        detailed = FitbitMinuteMetric._base_manager.create(account=self.source, timestamp=self.start, sleep_stage='deep')
        empty = FitbitMinuteMetric._base_manager.create(account=self.source, timestamp=self.start + timedelta(minutes=1), heart_rate=77)
        points = [{'sleep': {'stages': [{'type': 'ASLEEP', 'startTime': self.start.isoformat(), 'endTime': (self.start + timedelta(minutes=2)).isoformat()}]}}]
        values = gap.parse_values(points, 'sleep', self.start.date(), self.profiles)
        result = gap.fill(self.source, self.profiles, 'sleep_stage', values, self.start, self.end, False)
        self.assertEqual(result['filled'], 1)
        detailed.refresh_from_db(); empty.refresh_from_db()
        self.assertEqual((detailed.sleep_stage, empty.sleep_stage, empty.heart_rate), ('deep', 'asleep', 77))
        self.assertEqual(gap.fill(self.source, self.profiles, 'sleep_stage', values, self.start, self.end, False)['missing'], 0)

    @patch.object(gap.time, 'sleep')
    @patch.object(gap, 'fetch', side_effect=CommandError('API HTTP 403'))
    @patch.object(gap.timezone, 'now')
    def test_controlled_failure_reason_is_logged_without_response_body(self, now, fetch, wait):
        now.return_value = self.start + timedelta(hours=1)
        output = StringIO()
        errors = StringIO()
        with self.assertRaises(CommandError):
            call_command('backfill_health_gap', start_date='2026-11-20', stdout=output, stderr=errors)
        self.assertIn('FAILED: API HTTP 403', errors.getvalue())
        self.assertIn('failed metric-days=6', output.getvalue())

    def test_respiration_only_fills_sleep_rows(self):
        sleeping = FitbitMinuteMetric._base_manager.create(account=self.source, timestamp=self.start, sleep_stage='light')
        awake = FitbitMinuteMetric._base_manager.create(account=self.source, timestamp=self.start + timedelta(minutes=1), heart_rate=80)
        gap.fill(self.source, self.profiles, 'respiratory_rate', {self.start: 15, self.start + timedelta(minutes=1): 15}, self.start, self.end, False)
        sleeping.refresh_from_db(); awake.refresh_from_db()
        self.assertEqual(sleeping.respiratory_rate, 15)
        self.assertIsNone(awake.respiratory_rate)

    @patch.object(gap.time, 'sleep')
    @patch.object(gap, 'fetch')
    @patch.object(gap.timezone, 'now')
    def test_command_applies_sleep_then_respiration_and_updates_actual_sync_time(self, now, fetch, wait):
        now.return_value = self.start + timedelta(hours=2)
        def points(source, datatype, expr):
            return {
                'heart-rate': [{'heartRate': {'sampleTime': {'physicalTime': self.start.isoformat()}, 'beatsPerMinute': 80}}],
                'sleep': [{'sleep': {'stages': [{'type': 'LIGHT', 'startTime': self.start.isoformat(), 'endTime': (self.start + timedelta(minutes=1)).isoformat()}]}}],
                'daily-respiratory-rate': [{'dailyRespiratoryRate': {'date': {'year': 2026, 'month': 11, 'day': 20}, 'breathsPerMinute': 15}}],
            }.get(datatype, [])
        fetch.side_effect = points
        for dry_run in (True, False):
            output = StringIO()
            call_command('backfill_health_gap', start_date='2026-11-20', dry_run=dry_run, stdout=output)
            self.assertIn('failed metric-days=0', output.getvalue())
            if dry_run:
                self.assertFalse(FitbitMinuteMetric._base_manager.exists())
        row = FitbitMinuteMetric._base_manager.get()
        self.assertEqual((row.heart_rate, row.sleep_stage, row.respiratory_rate), (80, 'light', 15))
        self.source.refresh_from_db()
        self.assertEqual(self.source.last_synced, self.start)


class HealthGapFetchTests(SimpleTestCase):
    @patch.object(gap.requests, 'get')
    def test_empty_page_with_token_is_followed(self, get):
        first = Mock(status_code=200); first.json.return_value = {'nextPageToken': 'next'}
        last = Mock(status_code=200); last.json.return_value = {'dataPoints': [{'x': 1}]}
        get.side_effect = [first, last]
        with patch.object(gap.time, 'sleep'):
            self.assertEqual(gap.fetch(Mock(access_token='fake'), 'heart-rate', 'filter'), [{'x': 1}])
        self.assertEqual(get.call_args.kwargs['params']['pageToken'], 'next')

    @patch.object(gap.time, 'sleep')
    @patch.object(gap.requests, 'get')
    def test_rate_limit_wait_and_long_delay_stops(self, get, wait):
        limited = Mock(status_code=429, headers={'Retry-After': '3'})
        ok = Mock(status_code=200); ok.json.return_value = {}
        get.side_effect = [limited, ok]
        self.assertEqual(gap.fetch(Mock(access_token='fake'), 'steps', 'filter'), [])
        wait.assert_called_once_with(3)
        get.side_effect = None; get.return_value = Mock(status_code=429, headers={'Retry-After': '120'})
        with self.assertRaises(gap.RateLimited):
            gap.fetch(Mock(access_token='fake'), 'steps', 'filter')
