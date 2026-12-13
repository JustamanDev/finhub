"""Read-only API ассистента: доступ, изоляция владельца, честные балансы."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token

from assistant import readmodel
from assistant.models import AssistantKey
from budgets.models import Budget
from categories.models import Category
from debts.models import Debt, DebtPayment
from goals.models import Goal, GoalLedgerEntry
from recurring.models import RecurringTemplate
from transactions.models import ExchangeRate, Transaction

TODAY = date(2026, 11, 15)
BASE = '/api/v1/assistant/'


def _no_network(*args, **kwargs):
    raise AssertionError('Ассистент не должен ходить в ЦБ')


@override_settings(ASSISTANT_API_ENABLED=True, ASSISTANT_API_REQUIRE_HTTPS=True)
class AssistantApiTestBase(TestCase):
    def setUp(self):
        for target, kwargs in (
            ('assistant.readmodel.today_local', {'return_value': TODAY}),
            ('transactions.exchange.fetch_cbr_quotes', {'side_effect': _no_network}),
            ('transactions.exchange.fetch_cbr_vnd_quote', {'side_effect': _no_network}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.owner = User.objects.create_user(username='owner', password='x')
        self.key_row, self.key = AssistantKey.issue(self.owner, 'ownerme-mcp', 90)
        self.food = Category.objects.create(user=self.owner, name='Еда', type=Category.EXPENSE)
        self.rent = Category.objects.create(user=self.owner, name='Жильё', type=Category.EXPENSE)
        self.salary = Category.objects.create(user=self.owner, name='Зарплата', type=Category.INCOME)

        self.stranger = User.objects.create_user(username='stranger', password='x')
        other_food = Category.objects.create(
            user=self.stranger, name='Еда', type=Category.EXPENSE,
        )
        Transaction.objects.create(
            user=self.stranger, category=other_food, amount=Decimal('-99999'), date=TODAY,
        )
        Debt.objects.create(
            user=self.stranger, counterparty='Чужой', direction=Debt.OWE,
            principal=Decimal('777'),
        )

    def get(self, path, key=None, **extra):
        headers = {'HTTP_AUTHORIZATION': f'Bearer {key or self.key}'}
        headers.update(extra)
        return self.client.get(BASE + path, secure=True, **headers)

    def tx(self, category, amount, day=TODAY, **kwargs):
        return Transaction.objects.create(
            user=self.owner, category=category, amount=Decimal(amount), date=day, **kwargs,
        )


class AccessTests(AssistantApiTestBase):
    def test_disabled_api_looks_absent_even_with_a_key(self):
        with override_settings(ASSISTANT_API_ENABLED=False):
            response = self.get('overview/')
        self.assertEqual(response.status_code, 404)

    def test_plain_http_is_refused(self):
        response = self.client.get(
            BASE + 'overview/', HTTP_AUTHORIZATION=f'Bearer {self.key}',
        )
        self.assertEqual(response.status_code, 403)

    def test_plain_http_allowed_only_when_explicitly_switched_off(self):
        with override_settings(ASSISTANT_API_REQUIRE_HTTPS=False):
            response = self.client.get(
                BASE + 'overview/', HTTP_AUTHORIZATION=f'Bearer {self.key}',
            )
        self.assertEqual(response.status_code, 200)

    def test_missing_and_wrong_keys_are_401(self):
        self.assertEqual(self.client.get(BASE + 'overview/', secure=True).status_code, 401)
        wrong = f'fhk_{self.key_row.prefix}_not-the-secret'
        with self.assertLogs('assistant', 'WARNING') as logs:
            self.assertEqual(self.get('overview/', key=wrong).status_code, 401)
        self.assertNotIn('not-the-secret', '\n'.join(logs.output))
        self.assertEqual(self.get('overview/', key='garbage').status_code, 401)

    def test_regular_drf_token_does_not_open_assistant(self):
        token = Token.objects.create(user=self.owner)
        response = self.client.get(
            BASE + 'overview/', secure=True, HTTP_AUTHORIZATION=f'Token {token.key}',
        )
        self.assertEqual(response.status_code, 401)

    def test_assistant_key_does_not_open_the_regular_api(self):
        response = self.client.get(
            '/api/v1/transactions/', secure=True, HTTP_AUTHORIZATION=f'Bearer {self.key}',
        )
        self.assertEqual(response.status_code, 401)

    def test_revoked_and_expired_keys_stop_working(self):
        self.assertEqual(self.get('overview/').status_code, 200)
        self.key_row.revoke()
        self.assertEqual(self.get('overview/').status_code, 401)

        row, key = AssistantKey.issue(self.owner, 'short', 1)
        AssistantKey.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(self.get('overview/', key=key).status_code, 401)

    def test_inactive_owner_is_refused(self):
        self.owner.is_active = False
        self.owner.save()
        self.assertEqual(self.get('overview/').status_code, 401)

    def test_writes_are_not_allowed(self):
        for method in ('post', 'put', 'patch', 'delete'):
            response = getattr(self.client, method)(
                BASE + 'balances/', secure=True, HTTP_AUTHORIZATION=f'Bearer {self.key}',
            )
            # Право «только чтение» срабатывает раньше, чем поиск метода.
            self.assertEqual(response.status_code, 403, method)
        self.assertEqual(Transaction.objects.filter(user=self.owner).count(), 0)

    def test_key_is_stored_only_as_hash_and_responses_are_not_cached(self):
        row = AssistantKey.objects.get(pk=self.key_row.pk)
        self.assertNotIn(self.key.split('_', 2)[2], row.key_hash)
        self.assertEqual(len(row.key_hash), 64)
        response = self.get('overview/')
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = response.json()
        self.assertEqual(body['access']['scope'], 'read_only')
        self.assertEqual(body['coverage']['account_balances']['status'], 'not_tracked')
        self.assertNotIn(self.key, response.content.decode())


class BalancesTests(AssistantApiTestBase):
    def test_no_account_balance_is_invented_from_turnover(self):
        self.tx(self.salary, '100000')
        self.tx(self.food, '-30000')
        body = self.get('balances/').json()
        self.assertEqual(body['account_balances']['status'], 'not_tracked')
        self.assertIsNone(body['account_balances']['by_currency'])
        self.assertNotIn('70000.00', str(body))

    def test_reserves_and_debts_by_currency_with_stored_rate_only(self):
        ExchangeRate.objects.create(
            rate_date=TODAY, base_currency='USD', nominal=1,
            value=Decimal('90'), rate=Decimal('90'), fetched_on=TODAY,
        )
        envelope = Goal.objects.create(
            user=self.owner, title='Отпуск', kind=Goal.ENVELOPE, currency='USD',
        )
        GoalLedgerEntry.objects.create(
            goal=envelope, amount=Decimal('200'), report_amount=Decimal('18000'),
            entry_type=GoalLedgerEntry.DEPOSIT,
        )
        GoalLedgerEntry.objects.create(
            goal=envelope, amount=Decimal('-50'), report_amount=Decimal('-4500'),
            entry_type=GoalLedgerEntry.SPEND,
        )
        dong = Goal.objects.create(
            user=self.owner, title='Донги', kind=Goal.ENVELOPE, currency='VND',
        )
        GoalLedgerEntry.objects.create(
            goal=dong, amount=Decimal('500000'), report_amount=Decimal('1800'),
            entry_type=GoalLedgerEntry.DEPOSIT,
        )
        debt = Debt.objects.create(
            user=self.owner, counterparty='Иван', direction=Debt.OWE,
            principal=Decimal('5000'),
        )
        DebtPayment.objects.create(debt=debt, amount=Decimal('2000'), paid_on=TODAY)

        body = self.get('balances/').json()
        reserves = {row['currency']: row for row in body['reserves']['by_currency']}
        self.assertEqual(reserves['USD']['amount'], '150.00')
        self.assertEqual(reserves['USD']['base_equivalent'], '13500.00')
        self.assertEqual(reserves['VND']['amount'], '500000.00')
        self.assertIsNone(reserves['VND']['base_equivalent'])
        self.assertIsNone(body['reserves']['total_base_equivalent'])

        owe = body['debts']['i_owe_by_currency']
        self.assertEqual(owe, [{'currency': 'RUB', 'amount': '3000.00', 'base_equivalent': '3000.00'}])
        self.assertNotIn('Чужой', str(body))
        self.assertNotIn('777', str(body))


class SummaryTests(AssistantApiTestBase):
    def test_period_totals_categories_and_input_currencies(self):
        self.tx(self.salary, '100000', day=date(2026, 11, 1))
        self.tx(self.food, '-1500', day=date(2026, 11, 3))
        self.tx(
            self.food, '-100', day=date(2026, 11, 4),
            currency='VND', original_amount=Decimal('-30000'),
        )
        self.tx(self.rent, '-40000', day=date(2026, 11, 5))
        self.tx(self.food, '-999', day=date(2026, 10, 31))
        goal = Goal.objects.create(user=self.owner, title='Подушка', target_amount=Decimal('1'))
        GoalLedgerEntry.objects.create(
            goal=goal, amount=Decimal('10000'), report_amount=Decimal('10000'),
            entry_type=GoalLedgerEntry.DEPOSIT,
            occurred_at=timezone.make_aware(datetime(2026, 11, 2, 12)),
        )

        body = self.get('summary/').json()
        self.assertEqual(body['period'], {'from': '2026-11-01', 'to': '2026-11-15'})
        totals = body['totals']
        self.assertEqual(totals['income'], '100000.00')
        self.assertEqual(totals['expenses'], '41600.00')
        self.assertEqual(totals['net_flow'], '58400.00')
        self.assertEqual(totals['reserved_net'], '10000.00')
        self.assertEqual(totals['free_after_reserves'], '48400.00')
        self.assertEqual(
            [row['name'] for row in body['expenses_by_category']], ['Жильё', 'Еда'],
        )
        self.assertEqual(body['expenses_by_category'][1]['amount'], '1600.00')
        currencies = {row['currency']: row for row in body['by_input_currency']}
        self.assertEqual(currencies['VND']['expenses'], '30000.00')
        self.assertEqual(currencies['VND']['expenses_in_base'], '100.00')
        self.assertNotIn('99999', str(body))

    def test_month_param_and_bad_ranges(self):
        self.tx(self.food, '-999', day=date(2026, 10, 31))
        body = self.get('summary/?month=2026-10').json()
        self.assertEqual(body['totals']['expenses'], '999.00')

        for query in (
            'from=2026-11-10&to=2026-11-01',
            'from=2025-01-01&to=2026-11-01',
            'from=nope',
            'month=2026-13',
            'month=2026-10&from=2026-10-01',
        ):
            response = self.get(f'summary/?{query}')
            self.assertEqual(response.status_code, 400, query)
            self.assertIn('code', response.json()['error'])


class CategoriesTests(AssistantApiTestBase):
    def test_lists_own_active_categories_with_current_limit(self):
        Category.objects.create(
            user=self.owner, name='Старое', type=Category.EXPENSE, is_active=False,
        )
        Budget.objects.create(
            user=self.owner, category=self.food, amount=Decimal('10000'),
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 30),
        )
        self.tx(self.food, '-2500')
        body = self.get('categories/').json()
        names = [row['name'] for row in body['items']]
        self.assertEqual(sorted(names), ['Еда', 'Жильё', 'Зарплата'])
        food = next(row for row in body['items'] if row['name'] == 'Еда')
        self.assertEqual(food['current_limit']['remaining'], '7500.00')

        archived = self.get('categories/?include_archived=true').json()
        self.assertIn('Старое', [row['name'] for row in archived['items']])


class RecurringTests(AssistantApiTestBase):
    def test_occurrences_overdue_and_open_amounts(self):
        RecurringTemplate.objects.create(
            user=self.owner, name='Аренда', category=self.rent,
            periodicity=RecurringTemplate.MONTHLY, amount_kind=RecurringTemplate.EXACT,
            amount=Decimal('40000'), next_due=date(2026, 11, 10),
        )
        RecurringTemplate.objects.create(
            user=self.owner, name='Связь', category=self.food,
            periodicity=RecurringTemplate.WEEKLY, amount_kind=RecurringTemplate.OPEN,
            next_due=date(2026, 11, 20),
        )
        RecurringTemplate.objects.create(
            user=self.owner, name='Зарплата', category=self.salary,
            periodicity=RecurringTemplate.MONTHLY, amount_kind=RecurringTemplate.RANGE,
            amount_min=Decimal('90000'), amount_max=Decimal('110000'),
            next_due=date(2026, 11, 25),
        )
        body = self.get('recurring/?days=31').json()
        self.assertEqual(body['window'], {'from': '2026-11-15', 'to': '2026-12-15'})
        rent = [row for row in body['items'] if row['name'] == 'Аренда']
        self.assertEqual(
            [(row['due_on'], row['overdue_unconfirmed']) for row in rent],
            [('2026-11-10', True), ('2026-12-10', False)],
        )
        self.assertEqual(body['expenses']['known_min'], '80000.00')
        self.assertEqual(body['expenses']['open_amount_count'], 4)
        self.assertEqual(body['expenses']['overdue_count'], 1)
        self.assertEqual(body['income']['known_min'], '90000.00')
        self.assertEqual(body['income']['known_max'], '110000.00')

        self.assertEqual(self.get('recurring/?days=0').status_code, 400)
        self.assertEqual(self.get('recurring/?days=x').status_code, 400)


class MonthPlanTests(AssistantApiTestBase):
    def test_fact_limits_and_projection(self):
        self.tx(self.salary, '100000', day=date(2026, 11, 1))
        self.tx(self.food, '-6000', day=date(2026, 11, 3))
        self.tx(self.rent, '-40000', day=date(2026, 11, 5))
        Budget.objects.create(
            user=self.owner, category=self.food, amount=Decimal('10000'),
            start_date=date(2026, 11, 1), end_date=date(2026, 11, 30),
        )
        RecurringTemplate.objects.create(
            user=self.owner, name='Интернет', category=self.rent,
            periodicity=RecurringTemplate.MONTHLY, amount_kind=RecurringTemplate.RANGE,
            amount_min=Decimal('500'), amount_max=Decimal('700'),
            next_due=date(2026, 11, 20),
        )
        body = self.get('month-plan/').json()
        self.assertEqual(body['state'], 'current')
        self.assertEqual(body['days_left_including_today'], 16)
        self.assertEqual(body['fact']['free_after_reserves'], '54000.00')
        self.assertEqual(body['limits']['items'][0]['remaining'], '4000.00')
        self.assertEqual(body['limits']['spent_outside_limits'], '40000.00')
        self.assertEqual(body['projection']['low'], '53300.00')
        self.assertEqual(body['projection']['high'], '53500.00')
        self.assertEqual(body['account_balances']['status'], 'not_tracked')

        past = self.get('month-plan/?month=2026-10').json()
        self.assertEqual(past['state'], 'past')
        self.assertIsNone(past['projection'])

        future = self.get('month-plan/?month=2026-12').json()
        self.assertEqual(future['state'], 'future')
        self.assertEqual(future['fact']['income'], '0.00')
        self.assertEqual(future['upcoming_recurring']['expenses']['count'], 1)


class DebtsTests(AssistantApiTestBase):
    def test_open_debts_only_own(self):
        debt = Debt.objects.create(
            user=self.owner, counterparty='Маша', direction=Debt.OWED,
            principal=Decimal('800'),
        )
        DebtPayment.objects.create(debt=debt, amount=Decimal('300'), paid_on=date(2026, 11, 2))
        Debt.objects.create(
            user=self.owner, counterparty='Закрыт', direction=Debt.OWE,
            principal=Decimal('100'), is_open=False,
        )
        body = self.get('debts/').json()
        self.assertEqual(len(body['items']), 1)
        item = body['items'][0]
        self.assertEqual(item['remaining'], '500.00')
        self.assertEqual(item['last_payment_on'], '2026-11-02')
        self.assertEqual(body['due_dates_and_interest']['status'], 'not_tracked')


class OccurrenceUnitTests(TestCase):
    def test_overdue_outside_window_is_not_listed(self):
        user = User.objects.create_user(username='u', password='x')
        category = Category.objects.create(user=user, name='Ж', type=Category.EXPENSE)
        template = RecurringTemplate(
            user=user, name='Аренда', category=category,
            periodicity=RecurringTemplate.MONTHLY, amount_kind=RecurringTemplate.OPEN,
            next_due=date(2026, 11, 10),
        )
        got = readmodel.occurrences(template, date(2026, 12, 1), date(2026, 12, 31), TODAY)
        self.assertEqual(got, [(date(2026, 12, 10), False)])


class KeyCommandTests(TestCase):
    def test_issue_prints_key_once_and_revoke_disables_it(self):
        User.objects.create_user(username='tg_1', password='x')
        out, err = StringIO(), StringIO()
        call_command('assistant_key', 'issue', '--username', 'tg_1', '--name', 'mcp', stdout=out, stderr=err)
        raw = out.getvalue().strip()
        self.assertTrue(raw.startswith('fhk_'))
        self.assertNotIn(raw, err.getvalue())
        key = AssistantKey.find(raw)
        self.assertIsNotNone(key)

        listing = StringIO()
        call_command('assistant_key', 'list', stdout=listing)
        self.assertNotIn(raw.split('_', 2)[2], listing.getvalue())

        call_command('assistant_key', 'revoke', '--prefix', key.prefix, stdout=StringIO())
        self.assertIsNone(AssistantKey.find(raw))
