"""Чтение финансов для внешнего ассистента. Ничего не пишет и не ходит в сеть.

Правила ответа:
- Деньги — строки с двумя знаками («1234.50»), чтобы не терять копейки.
- Счета и кошельки FinHub не ведёт. Остаток на счёте отдаётся как
  `not_tracked`, и оборот месяца им не подменяется.
- Пересчёт в базовую валюту — только по уже сохранённому курсу ЦБ.
  Нет курса — эквивалент `null`, а не запрос в ЦБ.
- Каждая выборка фильтруется по владельцу ключа.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from django.contrib.auth.models import User
from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from budgets.models import Budget
from categories.models import Category
from debts.models import Debt
from goals.ledger import ledger_totals
from goals.models import Goal, GoalLedgerEntry
from recurring.models import RecurringTemplate
from recurring.rhythm import advance, roll_forward
from telegram_bot.services.weekly_digest import VIETNAM, vietnam_today
from transactions.currencies import RUB, base_for_user, input_codes_of, is_known
from transactions.models import ExchangeRate, Transaction

ZERO = Decimal('0')
CENT = Decimal('0.01')
MAX_RANGE_DAYS = 366
MAX_RECURRING_DAYS = 366
MAX_OCCURRENCES = 400

NOT_TRACKED = 'not_tracked'

COVERAGE: dict[str, dict[str, str]] = {
    'account_balances': {
        'status': NOT_TRACKED,
        'note': (
            'FinHub не ведёт счета, карты и наличные. Остатка на счёте нет. '
            'Доход минус расход за период — это оборот, не остаток.'
        ),
    },
    'reserves': {
        'status': 'tracked',
        'note': 'Цели и конверты: сколько отложено, в валюте каждой записи.',
    },
    'transactions': {
        'status': 'tracked',
        'note': 'Доходы и расходы по категориям. Итог в базовой валюте, исходная сумма в валюте ввода.',
    },
    'budgets': {
        'status': 'tracked',
        'note': 'Лимиты расходов по категориям, в базовой валюте.',
    },
    'recurring': {
        'status': 'tracked',
        'note': (
            'Повторяющиеся доходы и расходы: дата следующего раза и ожидаемая сумма. '
            'Сумма в базовой валюте и может быть не задана.'
        ),
    },
    'debts': {
        'status': 'tracked',
        'note': 'Кому и сколько осталось, в валюте долга.',
    },
    'debt_due_dates_and_interest': {
        'status': NOT_TRACKED,
        'note': 'У долга нет срока, графика и ставки.',
    },
    'one_off_expected_income': {
        'status': NOT_TRACKED,
        'note': 'Разовые будущие поступления не записываются. Будущее — только повторы.',
    },
    'transfers_between_accounts': {
        'status': NOT_TRACKED,
        'note': 'Переводов и обмена валют между своими счетами нет.',
    },
}


class InvalidQuery(ValueError):
    """Параметр запроса не подходит. Текст можно показать клиенту."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def money(value: Decimal | int | None) -> str | None:
    if value is None:
        return None
    return str(Decimal(value).quantize(CENT))


def today_local() -> date:
    """День так же, как у бота: по Вьетнаму."""
    return vietnam_today()


# --- Курс ---------------------------------------------------------------


@dataclass
class RateBook:
    """Сохранённые курсы к рублю. Один запрос на валюту за ответ, без ЦБ."""

    _cache: dict[str, tuple[Decimal, date | None] | None] = field(default_factory=dict)

    def rub_per_unit(self, code: str) -> tuple[Decimal, date | None] | None:
        if code == RUB:
            return Decimal('1'), None
        if code not in self._cache:
            row = (
                ExchangeRate.objects.filter(base_currency=code, quote_currency=RUB)
                .order_by('-rate_date', '-fetched_on')
                .first()
            )
            self._cache[code] = (Decimal(row.rate), row.rate_date) if row else None
        return self._cache[code]

    def convert(self, amount: Decimal, source: str, target: str) -> Decimal | None:
        source = source if is_known(source) else RUB
        target = target if is_known(target) else RUB
        if source == target:
            return Decimal(amount).quantize(CENT)
        src = self.rub_per_unit(source)
        dst = self.rub_per_unit(target)
        if src is None or dst is None or dst[0] == 0:
            return None
        return (Decimal(amount) * src[0] / dst[0]).quantize(CENT)

    def used(self) -> list[dict[str, Any]]:
        rows = []
        for code, value in sorted(self._cache.items()):
            if value is None:
                rows.append({'currency': code, 'rub_per_unit': None, 'rate_date': None})
            else:
                rows.append({
                    'currency': code,
                    'rub_per_unit': str(value[0]),
                    'rate_date': value[1].isoformat() if value[1] else None,
                })
        return rows


# --- Период -------------------------------------------------------------


def parse_day(raw: str | None, name: str) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise InvalidQuery('bad_date', f'{name}: нужна дата ГГГГ-ММ-ДД.') from None


def parse_month(raw: str | None, today: date) -> tuple[int, int]:
    if not raw:
        return today.year, today.month
    try:
        year_text, month_text = raw.split('-')
        year, month = int(year_text), int(month_text)
        date(year, month, 1)
    except ValueError:
        raise InvalidQuery('bad_month', 'month: нужен месяц ГГГГ-ММ.') from None
    return year, month


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def resolve_range(params, today: date) -> tuple[date, date]:
    """`month=ГГГГ-ММ` или `from`/`to`. По умолчанию — с 1-го числа по сегодня."""
    month = params.get('month')
    start = parse_day(params.get('from'), 'from')
    end = parse_day(params.get('to'), 'to')
    if month and (start or end):
        raise InvalidQuery('bad_range', 'Укажите либо month, либо from/to.')
    if month:
        return month_bounds(*parse_month(month, today))
    start = start or today.replace(day=1)
    end = end or today
    if end < start:
        raise InvalidQuery('bad_range', 'to раньше from.')
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise InvalidQuery('range_too_long', f'Не больше {MAX_RANGE_DAYS} дней за раз.')
    return start, end


def _aware_midnight(day: date) -> datetime:
    # Так же, как GoalService.get_free_funds_for_month: полночь в TIME_ZONE проекта.
    return timezone.make_aware(datetime(day.year, day.month, day.day))


# --- Профиль ------------------------------------------------------------


def profile(user: User) -> dict[str, Any]:
    # Без профиля Django бросает RelatedObjectDoesNotExist — это AttributeError.
    telegram_user = getattr(user, 'telegramuser', None)
    return {
        'base_currency': base_for_user(user),
        'input_currencies': input_codes_of(telegram_user) if telegram_user else [RUB],
        'timezone': str(VIETNAM),
        'has_telegram_profile': telegram_user is not None,
    }


def overview(user: User, key) -> dict[str, Any]:
    return {
        'as_of': today_local().isoformat(),
        **profile(user),
        'access': {
            'scope': 'read_only',
            'key_name': key.name,
            'key_expires_at': key.expires_at.isoformat() if key.expires_at else None,
        },
        'coverage': COVERAGE,
    }


# --- Резервы и долги ----------------------------------------------------


def _reserve_rows(user: User) -> list[dict[str, Any]]:
    rows = []
    goals = Goal.objects.filter(user=user).exclude(
        status__in=[Goal.CANCELLED],
    ).order_by('kind', 'title')
    for goal in goals:
        totals = ledger_totals(goal.id)
        balance = max(totals.balance, ZERO)
        if balance <= 0:
            continue
        rows.append({
            'title': goal.title,
            'kind': goal.kind,
            'status': goal.status,
            'currency': goal.currency if is_known(goal.currency) else RUB,
            'amount': balance,
        })
    return rows


def _debt_rows(user: User) -> list[dict[str, Any]]:
    rows = []
    debts = Debt.objects.filter(user=user, is_open=True).annotate(
        paid_total=Coalesce(Sum('payments__amount'), ZERO),
        last_paid=Max('payments__paid_on'),
    ).order_by('counterparty', 'id')
    for debt in debts:
        remaining = Decimal(debt.principal) - Decimal(debt.paid_total)
        if remaining <= 0:
            continue
        rows.append({
            'id': debt.id,
            'counterparty': debt.counterparty,
            'direction': debt.direction,
            'currency': debt.currency if is_known(debt.currency) else RUB,
            'principal': Decimal(debt.principal),
            'paid': Decimal(debt.paid_total),
            'remaining': remaining,
            'last_payment_on': debt.last_paid.isoformat() if debt.last_paid else None,
            'opened_on': timezone.localdate(debt.created_at).isoformat(),
        })
    return rows


def _group_by_currency(
    rows: list[dict[str, Any]],
    amount_key: str,
    base: str,
    rates: RateBook,
) -> tuple[list[dict[str, Any]], Decimal | None]:
    sums: dict[str, Decimal] = {}
    for row in rows:
        sums[row['currency']] = sums.get(row['currency'], ZERO) + row[amount_key]
    groups = []
    total: Decimal | None = ZERO
    for code in sorted(sums):
        equivalent = rates.convert(sums[code], code, base)
        groups.append({
            'currency': code,
            'amount': money(sums[code]),
            'base_equivalent': money(equivalent),
        })
        total = None if equivalent is None or total is None else total + equivalent
    return groups, total


def balances(user: User) -> dict[str, Any]:
    base = base_for_user(user)
    rates = RateBook()
    reserves = _reserve_rows(user)
    reserve_groups, reserve_total = _group_by_currency(reserves, 'amount', base, rates)

    debts = _debt_rows(user)
    owe = [row for row in debts if row['direction'] == Debt.OWE]
    owed = [row for row in debts if row['direction'] == Debt.OWED]
    owe_groups, owe_total = _group_by_currency(owe, 'remaining', base, rates)
    owed_groups, owed_total = _group_by_currency(owed, 'remaining', base, rates)

    return {
        'as_of': today_local().isoformat(),
        'base_currency': base,
        'account_balances': {
            **COVERAGE['account_balances'],
            'by_currency': None,
        },
        'reserves': {
            'note': 'Отложено в цели и конверты. Это часть денег, а не весь остаток.',
            'by_currency': reserve_groups,
            'total_base_equivalent': money(reserve_total),
            'items': [
                {**row, 'amount': money(row['amount'])} for row in reserves
            ],
        },
        'debts': {
            'i_owe_by_currency': owe_groups,
            'i_owe_total_base_equivalent': money(owe_total),
            'owed_to_me_by_currency': owed_groups,
            'owed_to_me_total_base_equivalent': money(owed_total),
        },
        'rates': rates.used(),
        'rates_note': 'Последний сохранённый курс ЦБ. Эквивалент null — курса в базе нет.',
    }


def debts(user: User) -> dict[str, Any]:
    base = base_for_user(user)
    rates = RateBook()
    items = []
    for row in _debt_rows(user):
        items.append({
            **row,
            'principal': money(row['principal']),
            'paid': money(row['paid']),
            'remaining': money(row['remaining']),
            'remaining_base_equivalent': money(
                rates.convert(row['remaining'], row['currency'], base),
            ),
        })
    return {
        'as_of': today_local().isoformat(),
        'base_currency': base,
        'items': items,
        'due_dates_and_interest': COVERAGE['debt_due_dates_and_interest'],
        'rates': rates.used(),
    }


# --- Категории ----------------------------------------------------------


def categories(user: User, *, include_archived: bool) -> dict[str, Any]:
    today = today_local()
    qs = Category.objects.filter(user=user)
    if not include_archived:
        qs = qs.filter(is_active=True)
    limits = {
        budget.category_id: budget
        for budget in Budget.objects.filter(
            user=user,
            is_active=True,
            start_date__lte=today,
            end_date__gte=today,
        ).order_by('-start_date')
    }
    items = []
    for category in qs.order_by('type', 'name'):
        budget = limits.get(category.id)
        limit = None
        if budget is not None and category.type == Category.EXPENSE:
            spent = budget.spent_amount
            limit = {
                'period_start': budget.start_date.isoformat(),
                'period_end': budget.end_date.isoformat(),
                'limit': money(budget.amount),
                'spent': money(spent),
                'remaining': money(Decimal(budget.amount) - spent),
            }
        items.append({
            'id': category.id,
            'name': category.name,
            'type': category.type,
            'is_archived': not category.is_active,
            'current_limit': limit,
        })
    return {
        'as_of': today.isoformat(),
        'base_currency': base_for_user(user),
        'items': items,
    }


# --- Доходы и расходы за период -----------------------------------------


def _flow(user: User, start: date, end: date) -> dict[str, Decimal]:
    qs = Transaction.objects.filter(user=user, date__gte=start, date__lte=end)
    totals = qs.aggregate(
        income=Coalesce(Sum('amount', filter=Q(amount__gt=0)), ZERO),
        expense=Coalesce(Sum('amount', filter=Q(amount__lt=0)), ZERO),
        count=Count('id'),
    )
    allocations = GoalLedgerEntry.objects.filter(
        goal__user=user,
        occurred_at__gte=_aware_midnight(start),
        occurred_at__lt=_aware_midnight(end + timedelta(days=1)),
    ).aggregate(total=Coalesce(Sum('report_amount'), ZERO))['total']
    income = Decimal(totals['income'])
    expenses = abs(Decimal(totals['expense']))
    return {
        'income': income,
        'expenses': expenses,
        'net': income - expenses,
        'reserved_net': Decimal(allocations),
        'free': income - expenses - Decimal(allocations),
        'count': totals['count'],
    }


def summary(user: User, start: date, end: date) -> dict[str, Any]:
    base = base_for_user(user)
    qs = Transaction.objects.filter(user=user, date__gte=start, date__lte=end)
    flow = _flow(user, start, end)

    by_category = (
        qs.values('category_id', 'category__name', 'category__type', 'category__is_active')
        .annotate(
            income=Coalesce(Sum('amount', filter=Q(amount__gt=0)), ZERO),
            expense=Coalesce(Sum('amount', filter=Q(amount__lt=0)), ZERO),
            count=Count('id'),
        )
    )
    expense_rows, income_rows = [], []
    for row in by_category:
        expense = abs(Decimal(row['expense']))
        income = Decimal(row['income'])
        base_row = {
            'category_id': row['category_id'],
            'name': row['category__name'],
            'is_archived': not row['category__is_active'],
            'transactions': row['count'],
        }
        if expense > 0:
            share = (expense / flow['expenses'] * 100) if flow['expenses'] else ZERO
            expense_rows.append({
                **base_row,
                'amount': expense,
                'share_percent': float(share.quantize(Decimal('0.1'))),
            })
        if income > 0:
            share = (income / flow['income'] * 100) if flow['income'] else ZERO
            income_rows.append({
                **base_row,
                'amount': income,
                'share_percent': float(share.quantize(Decimal('0.1'))),
            })
    expense_rows.sort(key=lambda r: r['amount'], reverse=True)
    income_rows.sort(key=lambda r: r['amount'], reverse=True)

    by_currency = []
    for row in qs.values('currency').annotate(
        income_original=Coalesce(Sum('original_amount', filter=Q(amount__gt=0)), ZERO),
        expense_original=Coalesce(Sum('original_amount', filter=Q(amount__lt=0)), ZERO),
        income_base=Coalesce(Sum('amount', filter=Q(amount__gt=0)), ZERO),
        expense_base=Coalesce(Sum('amount', filter=Q(amount__lt=0)), ZERO),
        count=Count('id'),
    ).order_by('currency'):
        by_currency.append({
            'currency': row['currency'],
            'income': money(row['income_original']),
            'expenses': money(abs(Decimal(row['expense_original']))),
            'income_in_base': money(row['income_base']),
            'expenses_in_base': money(abs(Decimal(row['expense_base']))),
            'transactions': row['count'],
        })

    warnings = []
    if qs.exclude(report_currency=base).exists():
        warnings.append(
            'Часть операций записана в другой базовой валюте. Итог может быть неточным.',
        )

    return {
        'period': {'from': start.isoformat(), 'to': end.isoformat()},
        'base_currency': base,
        'totals': {
            'income': money(flow['income']),
            'expenses': money(flow['expenses']),
            'net_flow': money(flow['net']),
            'reserved_net': money(flow['reserved_net']),
            'free_after_reserves': money(flow['free']),
            'transactions': flow['count'],
        },
        'totals_note': (
            'net_flow — доход минус расход за период, это оборот, не остаток на счёте. '
            'free_after_reserves — то же минус отложенное в цели, как «свободно» в боте.'
        ),
        'expenses_by_category': [
            {**row, 'amount': money(row['amount'])} for row in expense_rows
        ],
        'income_by_category': [
            {**row, 'amount': money(row['amount'])} for row in income_rows
        ],
        'by_input_currency': by_currency,
        'by_input_currency_note': (
            'Сколько ввели в каждой валюте. Это движение денег, не остаток в этой валюте.'
        ),
        'warnings': warnings,
    }


# --- Повторы ------------------------------------------------------------


def _expected(template: RecurringTemplate) -> dict[str, str | None]:
    if template.amount_kind == RecurringTemplate.EXACT:
        return {'kind': 'exact', 'amount': money(template.amount), 'min': None, 'max': None}
    if template.amount_kind == RecurringTemplate.RANGE:
        return {
            'kind': 'range',
            'amount': None,
            'min': money(template.amount_min),
            'max': money(template.amount_max),
        }
    return {'kind': 'open', 'amount': None, 'min': None, 'max': None}


def _bounds(template: RecurringTemplate) -> tuple[Decimal, Decimal] | None:
    if template.amount_kind == RecurringTemplate.EXACT and template.amount is not None:
        return Decimal(template.amount), Decimal(template.amount)
    if (
        template.amount_kind == RecurringTemplate.RANGE
        and template.amount_min is not None
        and template.amount_max is not None
    ):
        return Decimal(template.amount_min), Decimal(template.amount_max)
    return None


def occurrences(
    template: RecurringTemplate,
    start: date,
    end: date,
    today: date,
) -> list[tuple[date, bool]]:
    """Даты платежа в окне. (дата, просрочен ли).

    Просроченный раз — тот, о котором бот напомнил, а ответа ещё нет.
    Он попадает в окно, если окно захватывает сегодня. Дальше ритм идёт так же,
    как после ответа: от якоря на шаг вперёд, мимо прошедших дат.
    """
    out: list[tuple[date, bool]] = []
    day = template.next_due
    if day < today:
        if start <= today <= end:
            out.append((day, True))
        day = roll_forward(day, template.periodicity, today)
    while day <= end and len(out) < MAX_OCCURRENCES:
        if day >= start:
            out.append((day, False))
        day = advance(day, template.periodicity)
    return out


def _empty_bucket() -> dict[str, Any]:
    return {'count': 0, 'min': ZERO, 'max': ZERO, 'open_amount_count': 0, 'overdue_count': 0}


def _render_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    return {
        'count': bucket['count'],
        'known_min': money(bucket['min']),
        'known_max': money(bucket['max']),
        'open_amount_count': bucket['open_amount_count'],
        'overdue_count': bucket['overdue_count'],
    }


def upcoming(user: User, start: date, end: date, today: date) -> dict[str, Any]:
    templates = (
        RecurringTemplate.objects.filter(user=user, is_active=True, category__is_active=True)
        .select_related('category')
        .order_by('next_due', 'name')
    )
    items = []
    buckets = {Category.EXPENSE: _empty_bucket(), Category.INCOME: _empty_bucket()}
    for template in templates:
        kind = template.category.type
        bounds = _bounds(template)
        for day, overdue in occurrences(template, start, end, today):
            bucket = buckets[kind]
            bucket['count'] += 1
            bucket['overdue_count'] += int(overdue)
            if bounds is None:
                bucket['open_amount_count'] += 1
            else:
                bucket['min'] += bounds[0]
                bucket['max'] += bounds[1]
            items.append({
                'name': template.name,
                'type': kind,
                'category': template.category.name,
                'due_on': day.isoformat(),
                'overdue_unconfirmed': overdue,
                'periodicity': template.periodicity,
                'expected': _expected(template),
            })
    items.sort(key=lambda row: (row['due_on'], row['name']))
    return {
        'window': {'from': start.isoformat(), 'to': end.isoformat()},
        'items': items,
        'expenses': _render_bucket(buckets[Category.EXPENSE]),
        'income': _render_bucket(buckets[Category.INCOME]),
        '_raw': buckets,
    }


def recurring(user: User, days: int) -> dict[str, Any]:
    if days < 1 or days > MAX_RECURRING_DAYS:
        raise InvalidQuery('bad_days', f'days: от 1 до {MAX_RECURRING_DAYS}.')
    today = today_local()
    data = upcoming(user, today, today + timedelta(days=days - 1), today)
    data.pop('_raw')
    return {
        'as_of': today.isoformat(),
        'base_currency': base_for_user(user),
        **data,
        'note': (
            'overdue_unconfirmed — бот напомнил, ответа ещё нет: платёж мог пройти без записи. '
            'open_amount_count — сумма не задана, в known_min/known_max не входит. '
            'Суммы повторов в базовой валюте на момент ввода и при смене базовой не пересчитываются.'
        ),
    }


# --- План месяца --------------------------------------------------------


def month_plan(user: User, year: int, month: int) -> dict[str, Any]:
    """Всё для разговора о бюджете месяца: факт, лимиты, что ещё впереди."""
    today = today_local()
    base = base_for_user(user)
    start, end = month_bounds(year, month)
    is_past = end < today
    is_future = start > today
    fact_end = min(end, today)

    if is_future:
        flow = {k: ZERO for k in ('income', 'expenses', 'net', 'reserved_net', 'free')}
        flow['count'] = 0
    else:
        flow = _flow(user, start, fact_end)

    limits = []
    total_limit = total_spent = ZERO
    budgeted_ids = set()
    budgets = Budget.objects.filter(
        user=user,
        is_active=True,
        category__is_active=True,
        start_date=start,
    ).select_related('category').order_by('category__name')
    for budget in budgets:
        spent = budget.spent_amount
        remaining = Decimal(budget.amount) - spent
        total_limit += Decimal(budget.amount)
        total_spent += spent
        budgeted_ids.add(budget.category_id)
        limits.append({
            'category_id': budget.category_id,
            'category': budget.category.name,
            'limit': money(budget.amount),
            'spent': money(spent),
            'remaining': money(remaining),
            'overspent': spent > Decimal(budget.amount),
        })
    unbudgeted = abs(Decimal(
        Transaction.objects.filter(
            user=user,
            date__gte=start,
            date__lte=end,
            amount__lt=0,
        ).exclude(category_id__in=budgeted_ids).aggregate(
            total=Coalesce(Sum('amount'), ZERO),
        )['total'],
    ))

    if is_past:
        ahead = None
        projection = None
    else:
        window_start = max(start, today)
        ahead = upcoming(user, window_start, end, today)
        raw = ahead.pop('_raw')
        exp, inc = raw[Category.EXPENSE], raw[Category.INCOME]
        projection = {
            'low': money(flow['free'] + inc['min'] - exp['max']),
            'high': money(flow['free'] + inc['max'] - exp['min']),
            'excludes_open_amounts': exp['open_amount_count'] + inc['open_amount_count'],
            'note': (
                'Оценка «свободно» на конец месяца: факт плюс ожидаемые повторы. '
                'Разовые траты и поступления, лимиты и суммы без ожидания сюда не входят.'
            ),
        }

    days_total = calendar.monthrange(year, month)[1]
    if is_past:
        days_left = 0
    elif is_future:
        days_left = days_total
    else:
        days_left = (end - today).days + 1

    return {
        'as_of': today.isoformat(),
        'base_currency': base,
        'month': f'{year:04d}-{month:02d}',
        'state': 'past' if is_past else 'future' if is_future else 'current',
        'days_in_month': days_total,
        'days_left_including_today': days_left,
        'fact': {
            'through': None if is_future else fact_end.isoformat(),
            'income': money(flow['income']),
            'expenses': money(flow['expenses']),
            'net_flow': money(flow['net']),
            'reserved_net': money(flow['reserved_net']),
            'free_after_reserves': money(flow['free']),
        },
        'limits': {
            'items': limits,
            'total_limit': money(total_limit),
            'total_spent': money(total_spent),
            'total_remaining': money(total_limit - total_spent),
            'spent_outside_limits': money(unbudgeted),
        },
        'upcoming_recurring': ahead,
        'projection': projection,
        'account_balances': COVERAGE['account_balances'],
    }
