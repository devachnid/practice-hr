"""Occupational sick pay, held on a contract as its own wording has it:
so many months on full pay, then so many on half pay, rising with service.
The scheme differs from person to person, so there is no usual scheme on a
contract type. AMG Shift Central reads the steps through the feed, turns
the months into working time on the person's working week and counts
sickness against them; nothing here does that arithmetic, and nothing here
works out an amount of pay."""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from people.models import ContractSickPayStep
from people.services import audit

MOST = Decimal("24")
CENT = Decimal("0.01")


def _plain(number):
    return f"{Decimal(number).normalize():f}"


def _months(number):
    return f"{_plain(number)} month" if number == 1 else f"{_plain(number)} months"


def steps(contract):
    """[(after_years, full_months, half_months)], the earliest step first."""
    return [(s.after_years, s.full_months, s.half_months) for s in contract.sick_pay_steps.all()]


def check(rows):
    """The steps sorted by years, or ValidationError."""
    rows = sorted(rows)
    if len({years for years, _, _ in rows}) != len(rows):
        raise ValidationError("Two sick pay steps start from the same number of years.")
    for years, full, half in rows:
        if years < 0:
            raise ValidationError("Years of service cannot be less than 0.")
        for months in (full, half):
            if not Decimal("0") <= months <= MOST:
                raise ValidationError("Months on full or half pay are from 0 to 24.")
            if months != months.quantize(CENT):
                raise ValidationError("At most 2 decimal places.")
    return rows


def text(rows):
    return "; ".join(f"from {years} year{'' if years == 1 else 's'}: {_months(full)} full pay, {_months(half)} half pay"
                     for years, full, half in rows)


def describe(contract):
    """One line for the admin."""
    rows = steps(contract)
    return text(rows).capitalize() if rows else "None entered, so not tracked"


@transaction.atomic
def set_steps(actor, contract, rows):
    """Replace the contract's sick pay steps. AMG Shift Central follows
    them from its next read of the feed."""
    rows = check(rows)
    before = steps(contract)
    if before == rows:
        return contract
    contract.sick_pay_steps.all().delete()
    ContractSickPayStep.objects.bulk_create([ContractSickPayStep(contract=contract, after_years=years, full_months=full, half_months=half)
                                             for years, full, half in rows])
    audit.record(actor, contract, {"sick_pay": (text(before), text(rows))})
    return contract
