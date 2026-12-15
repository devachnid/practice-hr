from datetime import date
from decimal import Decimal as D

import pytest
from django.core.exceptions import ValidationError

from people.models import AuditEntry, ContractSickPayStep
from people.services import contracts, sick_pay
from tests.factories import make_contract, make_contract_type, make_employment

pytestmark = pytest.mark.django_db


def _contract():
    return make_contract(make_employment())


def test_steps_are_replaced_sorted_and_audited(hr_admin):
    c = _contract()
    sick_pay.set_steps(hr_admin, c, [(5, D("6"), D("6")), (0, D("1"), D("1"))])
    assert sick_pay.steps(c) == [(0, D("1.00"), D("1.00")), (5, D("6.00"), D("6.00"))]
    assert sick_pay.describe(c) == "From 0 years: 1 month full pay, 1 month half pay; from 5 years: 6 months full pay, 6 months half pay"
    entry = AuditEntry.objects.get(field="sick_pay")
    assert entry.before == "" and "from 5 years" in entry.after and entry.actor == hr_admin
    sick_pay.set_steps(hr_admin, c, [])
    assert sick_pay.steps(c) == [] and sick_pay.describe(c) == "None entered, so not tracked"


def test_saving_the_same_steps_writes_nothing(hr_admin):
    c = _contract()
    sick_pay.set_steps(hr_admin, c, [(0, D("2"), D("2"))])
    sick_pay.set_steps(hr_admin, c, [(0, D("2.00"), D("2.00"))])
    assert AuditEntry.objects.filter(field="sick_pay").count() == 1


@pytest.mark.parametrize("rows", [[(0, D("1"), D("1")), (0, D("2"), D("2"))], [(0, D("25"), D("1"))],
                                  [(0, D("1.005"), D("1"))], [(0, D("-1"), D("1"))]])
def test_steps_that_cannot_be_are_refused(hr_admin, rows):
    with pytest.raises(ValidationError):
        sick_pay.set_steps(hr_admin, _contract(), rows)
    assert not ContractSickPayStep.objects.exists()


def test_a_new_contract_starts_with_the_scheme_of_the_one_before(hr_admin):
    emp, ct = make_employment(start=date(2024, 1, 1)), make_contract_type()
    first = contracts.add(hr_admin, emp, ct, D("20"), date(2024, 1, 1))
    assert sick_pay.steps(first) == []
    sick_pay.set_steps(hr_admin, first, [(0, D("1"), D("1")), (2, D("3"), D("3"))])
    contracts.end(hr_admin, first, date(2025, 5, 31))
    second = contracts.add(hr_admin, emp, ct, D("30"), date(2025, 6, 1))
    assert sick_pay.steps(second) == sick_pay.steps(first)


def test_the_feed_carries_the_steps(client, settings, hr_admin):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    c = _contract()
    get = lambda: client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer t0k").json()["people"][0]["contracts"][0]["sick_pay"]  # noqa: E731
    assert get() == []
    sick_pay.set_steps(hr_admin, c, [(0, D("1"), D("1.5"))])
    assert get() == [{"after_years": 0, "full_months": "1.00", "half_months": "1.50"}]


def _post(*rows, initial=0):
    data = {"leave_terms": "usual", "leave_base": "", "_save": "Save", "leave_steps-TOTAL_FORMS": 0, "leave_steps-INITIAL_FORMS": 0,
            "sick_pay_steps-TOTAL_FORMS": len(rows), "sick_pay_steps-INITIAL_FORMS": initial}
    for i, (pk, years, full, half, delete) in enumerate(rows):
        data.update({f"sick_pay_steps-{i}-id": pk, f"sick_pay_steps-{i}-after_years": years,
                     f"sick_pay_steps-{i}-full_months": full, f"sick_pay_steps-{i}-half_months": half})
        if delete:
            data[f"sick_pay_steps-{i}-DELETE"] = "on"
    return data


def test_the_contract_page_saves_the_scheme_and_the_employment_page_shows_it(admin_client, hr_admin):
    c = _contract()
    url = f"/admin/people/contract/{c.pk}/change/"
    page = admin_client.get(url).content.decode()
    assert "Months on full pay" in page and "Leave the table empty" in page
    r = admin_client.post(url, _post(("", 0, "1", "1", False), ("", 5, "6", "6", False)))
    assert r.status_code == 302, r.content.decode()[:3000]
    assert sick_pay.steps(c) == [(0, D("1"), D("1")), (5, D("6"), D("6"))]
    assert AuditEntry.objects.filter(field="sick_pay", actor=hr_admin).count() == 1
    body = admin_client.get(f"/admin/people/employment/{c.employment_id}/change/").content.decode()
    assert "From 0 years: 1 month full pay" in body and "Change sick pay" in body
    step = c.sick_pay_steps.get(after_years=0)
    r = admin_client.post(url, _post((step.pk, 0, "1", "1", True), (c.sick_pay_steps.get(after_years=5).pk, 5, "6", "6", False), initial=2))
    assert r.status_code == 302 and sick_pay.steps(c) == [(5, D("6"), D("6"))]


def test_the_contract_page_refuses_two_steps_from_the_same_year(admin_client):
    c = _contract()
    r = admin_client.post(f"/admin/people/contract/{c.pk}/change/", _post(("", 0, "1", "1", False), ("", 0, "2", "2", False)))
    assert r.status_code == 200 and not ContractSickPayStep.objects.exists()
