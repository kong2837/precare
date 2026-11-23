"""Recover Google Health measurement gaps without replacing existing values."""
from collections import Counter
from datetime import datetime, timedelta, timezone as dt_timezone
from email.utils import parsedate_to_datetime
import math
import time

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from fitbit.models import FitbitAccount, FitbitMinuteMetric
from fitbit.management.commands.backfill_spo2 import as_kst
from fitbit.google_health.daily_data.spo2 import spo2_minutes_for_date

KST = dt_timezone(timedelta(hours=9))
KINDS = (
    ('heart-rate', 'heart_rate', 'heart_rate.sample_time.physical_time'),
    ('steps', 'step_count', 'steps.interval.start_time'),
    ('sleep', 'sleep_stage', 'sleep.interval.end_time'),
    ('oxygen-saturation', 'spo2', 'oxygen_saturation.sample_time.physical_time'),
    ('daily-respiratory-rate', 'respiratory_rate', 'daily_respiratory_rate.date'),
    ('daily-sleep-temperature-derivations', 'skin_temperature', 'daily_sleep_temperature_derivations.date'),
)


class RateLimited(CommandError):
    pass


def minute(ts):
    return as_kst(ts).replace(second=0, microsecond=0)


def dbtime(ts):
    return ts if settings.USE_TZ else ts.replace(tzinfo=None)


def timestamp(raw):
    ts = parse_datetime(raw) if isinstance(raw, str) else None
    if ts is None:
        raise ValueError('invalid timestamp')
    return as_kst(ts)


def number(raw, low=None, high=None, integer=False):
    if isinstance(raw, bool):
        raise ValueError('invalid numeric value')
    value = float(raw)
    if not math.isfinite(value) or (low is not None and value < low) or (high is not None and value > high):
        raise ValueError('invalid numeric range')
    return int(value) if integer else value


def fetch(source, datatype, expr):
    size = 25 if datatype == 'sleep' else (10000 if datatype in ('heart-rate', 'steps') else 1000)
    params = {'pageSize': size, 'filter': expr}
    result, seen, refreshed, retries = [], set(), False, 0
    while True:
        try:
            response = requests.get(
                f'https://health.googleapis.com/v4/users/me/dataTypes/{datatype}/dataPoints',
                headers={'Authorization': f'Bearer {source.access_token}'}, params=params.copy(), timeout=30,
            )
        except requests.RequestException:
            raise CommandError('API network failure') from None
        if response.status_code == 401 and not refreshed:
            refreshed = True
            try:
                auth = requests.post('https://oauth2.googleapis.com/token', data={
                    'client_id': settings.GOOGLE_HEALTH_CLIENT_ID,
                    'client_secret': settings.GOOGLE_HEALTH_CLIENT_SECRET,
                    'refresh_token': source.refresh_token, 'grant_type': 'refresh_token',
                }, timeout=30)
                if auth.status_code != 200:
                    raise CommandError(f'token refresh HTTP {auth.status_code}')
                body = auth.json()
                source.access_token = body['access_token']
                source.expires_at = timezone.now() + timedelta(seconds=int(body['expires_in']))
                source.token_type = body.get('token_type', 'Bearer')
                source.save(update_fields=['access_token', 'expires_at', 'token_type'])
            except (requests.RequestException, KeyError, ValueError, TypeError):
                raise CommandError('token refresh failed') from None
            continue
        if response.status_code == 429:
            delay = 2 ** (retries + 1)
            header = response.headers.get('Retry-After')
            if header:
                try:
                    delay = max(delay, float(header))
                except ValueError:
                    try:
                        delay = max(delay, (parsedate_to_datetime(header) - datetime.now(dt_timezone.utc)).total_seconds())
                    except (ValueError, TypeError, OverflowError):
                        pass
            if retries >= 3 or not math.isfinite(delay) or delay > 60:
                raise RateLimited('HTTP 429: recovery stopped; rerun later. Completed fills are retained.')
            retries += 1
            time.sleep(delay)
            continue
        if response.status_code != 200:
            raise CommandError(f'API HTTP {response.status_code}')
        try:
            body = response.json()
            if not isinstance(body, dict) or not isinstance(body.get('dataPoints', []), list):
                raise ValueError()
        except ValueError:
            raise CommandError('invalid response JSON') from None
        result.extend(body.get('dataPoints', []))
        token = body.get('nextPageToken')
        if not token:
            return result
        if not isinstance(token, str) or token in seen:
            raise CommandError('repeated or invalid page token')
        seen.add(token)
        params['pageToken'] = token
        retries = 0
        time.sleep(0.25)


def profile_for(profiles, observed):
    candidates = [p for p in profiles if
                  (p.participant_started_at is None or as_kst(p.participant_started_at) <= observed) and
                  (p.participant_ended_at is None or observed < as_kst(p.participant_ended_at))]
    if len(candidates) != 1:
        raise CommandError('Participant periods overlap or contain a gap; no arbitrary routing.')
    p = candidates[0]
    if any(v is not None and minute(observed) < as_kst(v) for v in (p.join_date, p.participant_started_at)):
        return None
    if p.end_date is not None and observed >= as_kst(p.end_date):
        return None
    return p


def fill(source, profiles, field, values, start, end, dry_run):
    stats = Counter()
    with transaction.atomic():
        FitbitAccount.objects.select_for_update().get(pk=source.pk)
        current = list(FitbitAccount.objects.filter(Q(pk=source.pk) | Q(source_account_id=source.pk)).order_by('pk'))
        keys = ('source_account_id', 'join_date', 'end_date', 'participant_started_at', 'participant_ended_at')
        if len(current) != len(profiles) or any(a.pk != b.pk or any(getattr(a, k) != getattr(b, k) for k in keys) for a, b in zip(current, profiles)):
            raise CommandError('Participant metadata changed; rerun recovery.')
        manager = FitbitMinuteMetric._base_manager
        for observed, value in sorted(values.items()):
            ts = minute(observed)
            if not (start <= ts < end and start <= observed < end):
                continue
            p = profile_for(profiles, observed)
            if p is None:
                continue
            query = manager.filter(account_id=p.pk, timestamp=dbtime(ts))
            obj = query.first()
            if obj is not None and getattr(obj, field) is not None:
                stats['existing'] += 1
                continue
            if field == 'respiratory_rate' and (obj is None or obj.sleep_stage is None):
                continue
            stats['missing'] += 1
            if dry_run:
                continue
            _, created = manager.get_or_create(account_id=p.pk, timestamp=dbtime(ts), defaults={field: value})
            if created:
                stats['created'] += 1
            else:
                stats['filled'] += query.filter(**{field + '__isnull': True}).update(**{field: value})
            if not query.filter(**{field + '__isnull': False}).exists():
                raise CommandError('Storage verification failed; rolled back this metric/day.')
    return stats


def parse_values(points, datatype, day, profiles):
    lo = datetime.combine(day, datetime.min.time(), tzinfo=KST)
    if datatype == 'oxygen-saturation':
        minutes, _, invalid = spo2_minutes_for_date(points, day.isoformat())
        if invalid:
            raise ValueError('invalid SpO2 samples')
        return {as_kst(observed): value for observed, value in minutes.values()}
    if datatype in ('heart-rate', 'steps'):
        latest = {}
        for point in points:
            data = point.get('heartRate' if datatype == 'heart-rate' else 'steps', {})
            raw = data.get('sampleTime', {}).get('physicalTime') if datatype == 'heart-rate' else data.get('interval', {}).get('startTime')
            observed = timestamp(raw)
            value = number(data.get('beatsPerMinute' if datatype == 'heart-rate' else 'count'), low=0, integer=True)
            if observed.date() == day and (datatype != 'steps' or value != 0):
                ts = minute(observed)
                if ts not in latest or latest[ts][0] < observed:
                    latest[ts] = observed, value
        return {observed: value for observed, value in latest.values()}
    if datatype == 'sleep':
        values = {}
        stages = {'AWAKE': 'wake', 'LIGHT': 'light', 'DEEP': 'deep', 'REM': 'rem', 'ASLEEP': 'asleep'}
        for point in points:
            for item in point.get('sleep', {}).get('stages', []):
                if item.get('type') not in stages:
                    continue
                begin, end = timestamp(item.get('startTime')), timestamp(item.get('endTime'))
                if end <= begin or end - begin > timedelta(days=2):
                    raise ValueError('invalid sleep interval')
                for i in range(int((end - begin).total_seconds() // 60)):
                    observed = begin + timedelta(minutes=i)
                    if observed.date() == day:
                        values[observed] = stages[item['type']]
        return values
    is_temp = datatype == 'daily-sleep-temperature-derivations'
    key, value_key = ('dailySleepTemperatureDerivations', 'nightlyTemperatureCelsius') if is_temp else ('dailyRespiratoryRate', 'breathsPerMinute')
    matches = []
    for point in points:
        data = point.get(key, {})
        d = data.get('date', {})
        if (d.get('year'), d.get('month'), d.get('day')) == (day.year, day.month, day.day):
            matches.append(number(data.get(value_key)))
    if len(matches) > 1:
        raise ValueError('multiple daily summaries')
    if not matches:
        return {}
    if is_temp:
        return {lo: matches[0]}
    rows = FitbitMinuteMetric._base_manager.filter(account_id__in=[p.pk for p in profiles], timestamp__gte=dbtime(lo), timestamp__lt=dbtime(lo + timedelta(days=1)), sleep_stage__isnull=False)
    return {as_kst(row.timestamp): matches[0] for row in rows}


class Command(BaseCommand):
    help = 'Recover all Fitbit users: fill NULL measurements only. Dry-run may refresh OAuth tokens.'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--start-date', required=True, help='YYYY-MM-DD; KST midnight inclusive')
        parser.add_argument('--end-date', help='YYYY-MM-DD inclusive; default today, capped at execution time')
        parser.add_argument('--dry-run', action='store_true', help='Preview only; no measurement writes')

    def handle(self, *args, **options):
        now = as_kst(timezone.now())
        try:
            start = datetime.strptime(options['start_date'], '%Y-%m-%d').replace(tzinfo=KST)
            end = min(now, datetime.strptime(options['end_date'], '%Y-%m-%d').replace(tzinfo=KST) + timedelta(days=1)) if options['end_date'] else now
        except ValueError:
            raise CommandError('Dates must be YYYY-MM-DD.') from None
        if start >= end:
            raise CommandError('Requested time range is empty.')
        with connection.cursor() as cursor:
            cols = {c.name for c in connection.introspection.get_table_description(cursor, FitbitAccount._meta.db_table)}
        if not {'source_account_id', 'participant_started_at', 'participant_ended_at'} <= cols:
            raise CommandError('Apply fitbit migration 0005 first.')
        self.stdout.write(f"{'PREVIEW' if options['dry_run'] else 'APPLY'} | KST {start.isoformat()} <= time < {end.isoformat()}")
        failures, totals = 0, Counter()
        for source in FitbitAccount.objects.filter(source_account__isnull=True).order_by('pk').iterator():
            profiles = list(FitbitAccount.objects.filter(Q(pk=source.pk) | Q(source_account_id=source.pk)).order_by('pk'))
            day = start.date()
            while day <= end.date():
                lo = datetime.combine(day, datetime.min.time(), tzinfo=KST)
                hi = lo + timedelta(days=1)
                if lo >= end:
                    break
                if not any(max([start, lo] + [as_kst(v) for v in (p.join_date, p.participant_started_at) if v is not None]) < min([end, hi] + [as_kst(v) for v in (p.end_date, p.participant_ended_at) if v is not None]) for p in profiles):
                    day += timedelta(days=1)
                    continue
                for datatype, field, filter_key in KINDS:
                    try:
                        upper = hi + timedelta(days=1) if datatype == 'sleep' else hi
                        a, b = (day.isoformat(), hi.date().isoformat()) if filter_key.endswith('.date') else (lo.isoformat(), upper.isoformat())
                        points = fetch(source, datatype, f'{filter_key} >= "{a}" AND {filter_key} < "{b}"')
                        values = parse_values(points, datatype, day, profiles)
                        stats = fill(source, profiles, field, values, start, end, options['dry_run'])
                        totals.update(stats)
                        self.stdout.write(f'user_id={source.user_id} | {day} | {field} | API={len(points)} | {dict(stats)}')
                        self.stdout.flush()
                        time.sleep(0.25)
                    except RateLimited:
                        raise
                    except (CommandError, ValueError, TypeError, KeyError, AttributeError) as exc:
                        failures += 1
                        reason = str(exc) if isinstance(exc, CommandError) else type(exc).__name__
                        self.stderr.write(f'user_id={source.user_id} | {day} | {field} | FAILED: {reason}')
                day += timedelta(days=1)
        if not options['dry_run']:
            for p in FitbitAccount.objects.all().iterator():
                latest = FitbitMinuteMetric._base_manager.filter(account_id=p.pk, heart_rate__isnull=False).aggregate(t=Max('timestamp'))['t']
                if latest is not None:
                    FitbitAccount.objects.filter(pk=p.pk).filter(Q(last_synced__isnull=True) | Q(last_synced__lt=latest)).update(last_synced=latest)
        self.stdout.write(f'TOTAL {dict(totals)} | failed metric-days={failures}')
        if options['dry_run']:
            self.stdout.write('Preview respiratory-rate counts exclude sleep rows that APPLY would create.')
        if failures:
            raise CommandError('Some metric-days failed. Completed fills are retained; rerunning is safe.')
