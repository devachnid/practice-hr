"""Correcting a mistake in a saved position or contract: the one way an
existing row changes other than by ending. The row keeps its dates; the
audit log keeps the old and new values, marked as a correction."""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from people.admin_forms import ONLY_END
from people.models import AuditEntry, Contract
from people.services import contracts, leave_terms, positions, titles
from registers.models import RegisterBody, Registration
from tests.factories import (make_contract, make_contract_type, make_employee, make_employment, make_position,
                             make_team)

pytestmark = pytest.mark.django_db
NOTE = "Correction of a mistake"


def _position(**kw):
    emp = make_employment(employee=make_employee(first="Priya"))
    return make_position(emp, title="Receptionist", team=make_team("Reception"), **kw)


# ---- the services ---------------------------------------------------------------------------

def test_a_position_is_corrected_in_place_and_audited_as_a_correction(hr_admin):
    pos = _position()
    nursing, boss = make_team("Nursing"), make_employee(first="Mo")
    nurse = titles.get_or_create("Practice nurse")
    got = positions.correct(hr_admin, pos, nurse, nursing, boss)
    pos.refresh_from_db()
    assert got == pos and (pos.title, pos.team, pos.line_manager) == (nurse, nursing, boss)
    assert (pos.from_date, pos.to_date, pos.primary) == (pos.employment.start_date, None, True)
    entries = {a.field: a for a in AuditEntry.objects.filter(model="people.position", object_id=pos.pk)}
    assert set(entries) == {"title", "team", "line_manager"}
    assert (entries["team"].before, entries["team"].after) == ("Reception", "Nursing")
    assert (entries["title"].before, entries["title"].after) == ("Receptionist", "Practice nurse")
    assert (entries["line_manager"].before, entries["line_manager"].after) == ("", boss.name)
    assert {a.note for a in entries.values()} == {NOTE} and {a.actor for a in entries.values()} == {hr_admin}


def test_correcting_a_position_to_what_it_already_says_writes_nothing(hr_admin):
    pos = _position()
    positions.correct(hr_admin, pos, pos.title, pos.team, None)
    assert not AuditEntry.objects.exists()


def test_a_corrected_position_keeps_the_reporting_line_rules(hr_admin):
    pos = _position()
    with pytest.raises(ValidationError) as exc:
        positions.correct(hr_admin, pos, pos.title, pos.team, pos.employment.employee)
    assert "their own manager" in str(exc.value)
    report = make_employment(employee=make_employee(first="Ben"))
    make_position(report, manager=pos.employment.employee)
    with pytest.raises(ValidationError) as exc:
        positions.correct(hr_admin, pos, pos.title, pos.team, report.employee)
    assert "a loop" in str(exc.value)
    pos.refresh_from_db()
    assert pos.line_manager is None and not AuditEntry.objects.exists()


def test_a_contract_is_corrected_in_place_and_audited_as_a_correction(hr_admin):
    emp = make_employment()
    c = make_contract(emp, make_contract_type("Reception"), amount=D("37.5"))
    admin = make_contract_type("Administration")
    got = contracts.correct(hr_admin, c, admin, D("30"), "permanent", "typed against the wrong person")
    c.refresh_from_db()
    assert got == c and (c.contract_type, c.weekly_amount, c.notes) == (admin, D("30"), "typed against the wrong person")
    assert (c.from_date, c.to_date) == (emp.start_date, None)
    entries = {a.field: a for a in AuditEntry.objects.filter(model="people.contract", object_id=c.pk)}
    assert set(entries) == {"contract_type", "weekly_amount", "notes"}
    assert (entries["contract_type"].before, entries["contract_type"].after) == ("Reception", "Administration")
    assert (entries["weekly_amount"].before, entries["weekly_amount"].after) == ("37.50", "30.00")
    assert {a.note for a in entries.values()} == {NOTE}
    contracts.correct(hr_admin, c, admin, D("30.00"), "permanent", "typed against the wrong person")
    assert AuditEntry.objects.count() == 3                       # nothing differs: nothing written


def test_a_corrected_contract_keeps_the_contract_rules(hr_admin):
    emp = make_employment(start=date(2026, 4, 1))
    hours, sessions = make_contract_type("Reception"), make_contract_type("Salaried GP", unit="sessions", full_time=D("8"))
    c = make_contract(emp, hours)
    make_contract(emp, hours, amount=D("5"))
    with pytest.raises(ValidationError) as exc:              # the other contract is in hours
        contracts.correct(hr_admin, c, sessions, D("6"), "permanent", "")
    assert contracts.UNIT_CLASH in str(exc.value)
    with pytest.raises(ValidationError) as exc:              # it has no end date
        contracts.correct(hr_admin, c, hours, D("37.5"), "fixed_term", "")
    assert "needs an end date" in str(exc.value)
    with pytest.raises(ValidationError) as exc:
        contracts.correct(hr_admin, c, hours, D("1234.5"), "permanent", "")
    assert "digits" in str(exc.value)
    c.refresh_from_db()
    assert (c.contract_type, c.weekly_amount, c.basis) == (hours, D("37.5"), "permanent")
    assert not AuditEntry.objects.exists()


def test_a_contract_on_its_own_leave_terms_cannot_be_corrected_into_the_other_unit(hr_admin):
    emp = make_employment()
    hours, sessions = make_contract_type("Reception"), make_contract_type("Salaried GP", unit="sessions", full_time=D("8"))
    c = make_contract(emp, hours)
    leave_terms.set_contract_terms(hr_admin, c, "own", D("27"), [])
    with pytest.raises(ValidationError) as exc:
        contracts.correct(hr_admin, c, sessions, D("6"), "permanent", "")
    assert "own leave terms" in str(exc.value) and "days" in str(exc.value)
    leave_terms.set_contract_terms(hr_admin, Contract.objects.get(pk=c.pk), "usual", None, [])
    contracts.correct(hr_admin, Contract.objects.get(pk=c.pk), sessions, D("6"), "permanent", "")
    c.refresh_from_db()
    assert c.contract_type == sessions and c.weekly_amount == D("6")


# ---- the pages ------------------------------------------------------------------------------

def _pos_url(pos):
    return f"/admin/people/employment/position/{pos.pk}/correct/"


def _con_url(c):
    return f"/admin/people/employment/contract/{c.pk}/correct/"


def _pos_post(pos, **over):
    data = {"title": pos.title_id, "team": pos.team_id, "line_manager": pos.line_manager_id or "", "confirm": "on"}
    data.update(over)
    return data


def _con_post(c, **over):
    data = {"contract_type": c.contract_type_id, "weekly_amount": str(c.weekly_amount), "basis": c.basis,
            "notes": c.notes, "confirm": "on"}
    data.update(over)
    return data


def test_the_employment_page_links_each_saved_row_to_its_correction(admin_client):
    pos = _position()
    c = make_contract(pos.employment)
    body = admin_client.get(f"/admin/people/employment/{pos.employment_id}/change/").content.decode()
    assert f'href="{_pos_url(pos)}"' in body and f'href="{_con_url(c)}"' in body
    assert body.count(">Correct a mistake</a>") == 2


def test_the_refusal_to_edit_a_row_names_the_way_to_correct_one(admin_client):
    assert "Correct a mistake" in ONLY_END and "only end" in ONLY_END


def test_the_position_page_corrects_the_team_and_returns_to_the_employment(admin_client, hr_admin):
    pos = _position()
    nursing = make_team("Nursing")
    body = admin_client.get(_pos_url(pos)).content.decode()
    assert "Correct a mistake" in body and "Priya" in body and 'name="confirm"' in body
    assert 'name="from_date"' not in body and 'name="to_date"' not in body
    r = admin_client.post(_pos_url(pos), _pos_post(pos, team=nursing.pk), follow=True)
    assert r.redirect_chain[-1][0] == f"/admin/people/employment/{pos.employment_id}/change/"
    assert "Team corrected from Reception to Nursing" in r.content.decode()
    pos.refresh_from_db()
    assert pos.team == nursing and pos.from_date == pos.employment.start_date
    entry = AuditEntry.objects.get(model="people.position", object_id=pos.pk)
    assert (entry.field, entry.before, entry.after, entry.note, entry.actor) == (
        "team", "Reception", "Nursing", NOTE, hr_admin)


def test_a_correction_needs_the_tick_that_says_it_is_one(admin_client):
    pos = _position()
    nursing = make_team("Nursing")
    data = _pos_post(pos, team=nursing.pk)
    del data["confirm"]
    r = admin_client.post(_pos_url(pos), data)
    assert r.status_code == 200 and "Tick this to confirm" in r.content.decode()
    pos.refresh_from_db()
    assert pos.team.name == "Reception" and not AuditEntry.objects.exists()


def test_a_position_page_saved_unchanged_says_so(admin_client):
    pos = _position()
    r = admin_client.post(_pos_url(pos), _pos_post(pos), follow=True)
    assert "Nothing was changed" in r.content.decode() and not AuditEntry.objects.exists()


def test_a_reporting_line_refusal_shows_on_the_position_page(admin_client):
    pos = _position()
    r = admin_client.post(_pos_url(pos), _pos_post(pos, line_manager=pos.employment.employee_id))
    assert r.status_code == 200 and "A person cannot be their own manager." in r.content.decode()


def test_correcting_a_title_gives_the_welsh_list_the_gmc_number_already_held(admin_client, hr_admin):
    gmc, mpl = RegisterBody.objects.get(code="gmc"), RegisterBody.objects.get(code="mpl_wales")
    gp = titles.get_or_create("Salaried GP")
    gmc.positions.add(gp)
    mpl.positions.add(gp)
    emp = make_employment(employee=make_employee(first="Priya"), start=timezone.localdate() - timedelta(days=30))
    pos = make_position(emp, title="Receptionist", team=make_team("Doctors"))
    Registration.objects.create(employee=emp.employee, body=gmc, number="1234567", next_check_on=timezone.localdate())
    r = admin_client.post(_pos_url(pos), _pos_post(pos, title=gp.pk))
    assert r.status_code == 302
    assert Registration.objects.get(employee=emp.employee, body=mpl).number == "1234567"


def test_the_contract_page_corrects_the_hours_and_returns_to_the_employment(admin_client, hr_admin):
    c = make_contract(make_employment(), amount=D("37.5"))
    body = admin_client.get(_con_url(c)).content.decode()
    assert "Correct a mistake" in body and 'name="weekly_amount"' in body and 'name="from_date"' not in body
    r = admin_client.post(_con_url(c), _con_post(c, weekly_amount="30"), follow=True)
    assert r.redirect_chain[-1][0] == f"/admin/people/employment/{c.employment_id}/change/"
    assert "Weekly amount corrected from 37.50 to 30.00" in r.content.decode()
    c.refresh_from_db()
    assert c.weekly_amount == D("30")
    entry = AuditEntry.objects.get(model="people.contract", object_id=c.pk)
    assert (entry.field, entry.note, entry.actor) == ("weekly_amount", NOTE, hr_admin)


def test_a_contract_rule_refusal_shows_on_the_contract_page_and_saves_nothing(admin_client):
    emp = make_employment()
    hours, sessions = make_contract_type("Reception"), make_contract_type("Salaried GP", unit="sessions", full_time=D("8"))
    c = make_contract(emp, hours)
    make_contract(emp, hours, amount=D("5"))
    r = admin_client.post(_con_url(c), _con_post(c, contract_type=sessions.pk))
    assert r.status_code == 200 and contracts.UNIT_CLASH in r.content.decode()
    data = _con_post(c, weekly_amount="30")
    del data["confirm"]
    r = admin_client.post(_con_url(c), data)
    assert r.status_code == 200 and "Tick this to confirm" in r.content.decode()
    c.refresh_from_db()
    assert c.contract_type == hours and c.weekly_amount == D("37.5") and not AuditEntry.objects.exists()


def test_the_correction_pages_are_for_hr_admins_and_real_rows(admin_client, employee_client):
    pos = _position()
    c = make_contract(pos.employment)
    for url in (_pos_url(pos), _con_url(c)):
        assert employee_client.get(url).status_code in (302, 403)
        assert employee_client.post(url, {}).status_code in (302, 403)
    assert admin_client.get("/admin/people/employment/position/99999/correct/").status_code == 404
    assert admin_client.get("/admin/people/employment/contract/99999/correct/").status_code == 404
