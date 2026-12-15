import logging
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from absence.models import Absence, AbsenceType
from absence.services import bookings
from hr.checks import api_tokens
from people.services import positions
from tests.factories import (absence_type, hours_employee, make_contract, make_contract_type,
                             make_employment, make_position, make_team)


@pytest.fixture(autouse=True)
def _fresh_rate_counts(monkeypatch):
    """Empty counts, and the clock held thirty seconds into a minute so a test
    never straddles the end of a rate-limit window."""
    cache.clear()
    monkeypatch.setattr("api.auth.time", SimpleNamespace(time=lambda: 1_800_000_030.0))
    yield
    cache.clear()


@pytest.fixture
def api(client, settings):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    return lambda url: client.get(url, HTTP_AUTHORIZATION="Bearer t0k")


def test_token_required(client, settings):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    assert client.get("/api/v1/people").status_code == 401
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer wrong").status_code == 401


@pytest.mark.parametrize("url", ["/api/v1/people", "/api/v1/patterns?employee=1",
                                 "/api/v1/absences?from=2026-06-01&to=2026-06-30"])
def test_every_endpoint_is_behind_the_token(client, settings, url):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    r = client.get(url)
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert r.json() == {"error": "unauthorised"}
    assert "no-store" in r.headers["Cache-Control"]


@pytest.mark.parametrize("header", ["Bearer ", "Bearer", "Basic t0k", "t0k", "Bearer t0k "])
def test_malformed_headers_are_refused(client, settings, header):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION=header).status_code == 401


def test_no_tokens_configured_refuses_everything(client, settings):
    """An unset HR_API_TOKENS is not "any token" and not "no token needed"."""
    settings.HR_API_TOKENS = frozenset()
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer anything").status_code == 401
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer ").status_code == 401
    assert client.get("/api/v1/people").status_code == 401


def test_a_non_ascii_token_is_refused_not_an_error(client, settings):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    r = client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer tök")
    assert r.status_code == 401


def test_a_session_is_not_a_token(admin_client, settings):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    assert admin_client.get("/api/v1/people").status_code == 401


def test_any_configured_token_works(client, settings, db):
    settings.HR_API_TOKENS = frozenset({"one", "two"})
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer two").status_code == 200


def test_responses_are_not_stored(api, db):
    emp = hours_employee()
    for url in ("/api/v1/people", f"/api/v1/patterns?employee={emp.employee.pk}",
                "/api/v1/absences?from=2026-06-01&to=2026-06-30",
                "/api/v1/patterns", "/api/v1/absences"):
        assert "no-store" in api(url).headers["Cache-Control"], url


def test_only_get(client, settings):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    for method in ("POST", "PUT", "DELETE"):
        r = client.generic(method, "/api/v1/people", HTTP_AUTHORIZATION="Bearer t0k")
        assert r.status_code == 405 and r.headers["Allow"] == "GET", method
        assert r.headers["Cache-Control"] == "no-store"
    assert client.post("/api/v1/people").status_code == 401     # the token comes first


def test_the_token_is_never_logged(api, db, caplog):
    with caplog.at_level(logging.DEBUG):
        api("/api/v1/people")
    assert "t0k" not in caplog.text


def test_a_request_line_is_logged_without_the_token(client, settings, caplog):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    with caplog.at_level(logging.INFO, logger="hr"):
        client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer wr0ng")
    assert "/api/v1/people" in caplog.text and "401" in caplog.text
    assert "wr0ng" not in caplog.text and "t0k" not in caplog.text


def test_people(api, db):
    emp = hours_employee()
    positions.add(None, emp, "Receptionist", make_team(), None, emp.start_date)
    data = api("/api/v1/people").json()
    row = data["people"][0]
    assert row["id"] == emp.employee.pk and row["email"] == emp.employee.work_email
    assert row["unit"] == "hours" and row["contract_type"] == "Reception"
    assert row["employment"] == {"start": "2026-04-01", "end": None, "continuous_service": "2026-04-01"}
    assert row["positions"] == [{"title": "Receptionist", "team": "Reception"}]


def test_a_future_starter_is_read_as_of_their_start_date(api, db):
    """A starter entered before their first day already has the team and the
    contract that hold from that day; the feed shows them (the rota's
    consumers set a starter up before they start), while someone already
    started is still read as of today."""
    today = timezone.localdate()
    current = hours_employee(start=today - timedelta(days=400))
    make_position(current, title="Receptionist", team=make_team("Reception"))
    starter = make_employment(start=today + timedelta(days=40))
    make_contract(starter, make_contract_type("GP", unit="sessions"))
    make_position(starter, title="Salaried GP", team=make_team("Doctors"))
    rows = {r["id"]: r for r in api("/api/v1/people").json()["people"]}
    gp = rows[starter.employee.pk]
    assert gp["employment"] == {"start": starter.start_date.isoformat(), "end": None, "continuous_service": starter.start_date.isoformat()}
    assert gp["contract_type"] == "GP" and gp["unit"] == "sessions"
    assert gp["positions"] == [{"title": "Salaried GP", "team": "Doctors"}]
    receptionist = rows[current.employee.pk]
    assert receptionist["contract_type"] == "Reception" and receptionist["unit"] == "hours"
    assert receptionist["positions"] == [{"title": "Receptionist", "team": "Reception"}]


def test_patterns(api, db):
    emp = hours_employee()
    data = api(f"/api/v1/patterns?employee={emp.employee.pk}").json()
    v = data["patterns"][0]
    assert v["effective_from"] == "2026-04-01" and len(v["days"]) == 7
    assert v["days"][0] == {"weekday": 0, "am": "3.75", "pm": "3.75"}


@pytest.mark.parametrize("query", ["", "?employee=", "?employee=abc", "?employee=99999"])
def test_patterns_need_a_real_employee(api, db, query):
    assert api(f"/api/v1/patterns{query}").status_code == 400


@pytest.mark.parametrize("query", ["", "?from=2026-06-01", "?to=2026-06-30", "?from=x&to=y",
                                   "?from=2026-06-30&to=2026-06-01"])
def test_absences_need_an_ordered_window(api, db, query):
    assert api(f"/api/v1/absences{query}").status_code == 400


def test_absences_overlap_window_and_hide_category(api, db, hr_admin):
    emp = hours_employee()
    long = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 5, 25), date(2026, 6, 12))
    bookings.approve(hr_admin, long)
    spanning = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 6, 24), date(2026, 7, 8))
    bookings.approve(hr_admin, spanning)
    outside = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 8, 3))
    bookings.approve(hr_admin, outside)
    bookings.request(hr_admin, emp, absence_type("SICK"), date(2026, 6, 15), category="mental")
    pending = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 6, 20))
    data = api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json()["absences"]
    by_start = {a["start"]: a for a in data}
    assert "2026-05-25" in by_start                              # starts before the window
    assert "2026-06-24" in by_start                              # ends after the window
    assert "2026-08-03" not in by_start                          # wholly outside
    assert by_start["2026-06-15"]["label"] == "Sick" and "mental" not in str(data)
    assert by_start["2026-06-20"]["status"] == "requested" and pending.pk == by_start["2026-06-20"]["id"]
    assert by_start["2026-05-25"] == {"id": long.pk, "employee": emp.employee.pk, "type": "AL", "label": "Leave",
                                      "status": "approved", "start": "2026-05-25", "end": "2026-06-12",
                                      "start_half": "", "end_half": "", "partial": None}


def test_one_absence_spanning_both_edges_is_returned(api, db, hr_admin):
    emp = hours_employee()
    a = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 5, 20), date(2026, 7, 10))
    bookings.approve(hr_admin, a)
    data = api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json()["absences"]
    assert [row["id"] for row in data] == [a.pk]


def test_the_window_edges_are_inclusive(api, db, hr_admin):
    emp = hours_employee()
    first = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 5, 29), date(2026, 6, 1))
    last = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 6, 30), date(2026, 7, 2))
    data = api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json()["absences"]
    assert {row["id"] for row in data} == {first.pk, last.pk}


def test_automatic_bank_holidays_are_not_returned(api, db, hr_admin):
    emp = hours_employee()
    bh = absence_type("AL")
    Absence.objects.create(employment=emp, absence_type=bh, status=Absence.Status.APPROVED,
                           start_date=date(2026, 6, 8), end_date=date(2026, 6, 8), auto_bank_holiday=True)
    real = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 6, 9))
    data = api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json()["absences"]
    assert [row["id"] for row in data] == [real.pk]


def test_declined_and_cancelled_are_not_returned(api, db, hr_admin):
    emp = hours_employee()
    for status in (Absence.Status.DECLINED, Absence.Status.CANCELLED):
        Absence.objects.create(employment=emp, absence_type=absence_type("AL"), status=status,
                               start_date=date(2026, 6, 9), end_date=date(2026, 6, 9))
    assert api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json() == {"absences": []}


def test_a_health_sensitive_type_is_always_sick_whatever_its_label(api, db, hr_admin):
    """calendar_label is editable in the admin; a sickness label edited to
    something more revealing (or a health type given another label) must
    not reach the rota."""
    sick = absence_type("SICK")
    assert sick.health_sensitive
    AbsenceType.objects.filter(pk=sick.pk).update(calendar_label="Mental health")
    emp = hours_employee()
    bookings.request(hr_admin, emp, absence_type("SICK"), date(2026, 6, 15), category="mental")
    (row,) = api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json()["absences"]
    assert row["label"] == "Sick"
    assert "Mental" not in str(row) and "mental" not in str(row)


def test_a_partial_absence_carries_its_times(api, db, hr_admin):
    from datetime import time
    emp = hours_employee()
    a = bookings.request(hr_admin, emp, absence_type("AL"), date(2026, 6, 9),
                         start_time=time(9, 0), end_time=time(11, 0), hours="2")
    (row,) = api("/api/v1/absences?from=2026-06-01&to=2026-06-30").json()["absences"]
    assert row["id"] == a.pk
    assert row["partial"] == {"start_time": "09:00", "end_time": "11:00", "hours": "2.00"}


# --- the system check ---------------------------------------------------------------------

def test_check_warns_when_no_tokens_outside_debug(settings):
    settings.DEBUG = False
    settings.HR_API_TOKENS = frozenset()
    (warning,) = api_tokens(None)
    assert warning.id == "hr.W001" and warning.level == 30


def test_check_quiet_with_a_token(settings):
    settings.DEBUG = False
    settings.HR_API_TOKENS = frozenset({"t0k"})
    assert api_tokens(None) == []


def test_check_quiet_in_debug(settings):
    settings.DEBUG = True
    settings.HR_API_TOKENS = frozenset()
    assert api_tokens(None) == []


def test_csrf_enforcement_does_not_get_in_the_way(settings):
    """The test client skips CSRF checks; production does not. Without the
    exemption a POST got Django's HTML 403 before the token was looked at."""
    settings.HR_API_TOKENS = frozenset({"t0k"})
    c = Client(enforce_csrf_checks=True)
    r = c.post("/api/v1/people")
    assert r.status_code == 401 and r.json() == {"error": "unauthorised"}
    assert r.headers["Cache-Control"] == "no-store"
    r = c.post("/api/v1/people", HTTP_AUTHORIZATION="Bearer t0k")
    assert r.status_code == 405 and r.json() == {"error": "method not allowed"}
    assert r.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_the_scheme_is_case_insensitive(client, settings, db, scheme):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION=f"{scheme} t0k").status_code == 200
    assert client.get("/api/v1/people", HTTP_AUTHORIZATION=f"{scheme} wrong").status_code == 401


def test_patterns_of_an_earlier_spell_are_included_oldest_first(api, db):
    from datetime import date

    from tests.factories import make_employment, make_pattern
    first = hours_employee()
    employee = first.employee
    first.end_date = date(2026, 6, 30)
    first.save()
    second = make_employment(employee=employee, start=date(2026, 9, 1))
    make_pattern(second)
    data = api(f"/api/v1/patterns?employee={employee.pk}").json()["patterns"]
    assert [v["effective_from"] for v in data] == ["2026-04-01", "2026-09-01"]


def _hit(client, token="t0k", addr="10.0.0.1"):
    return client.get("/api/v1/people", HTTP_AUTHORIZATION=f"Bearer {token}", REMOTE_ADDR=addr)


def test_over_the_limit_is_a_429_with_retry_after(client, settings, db):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    settings.API_RATE_LIMIT_PER_MINUTE = 3
    assert [_hit(client).status_code for _ in range(3)] == [200, 200, 200]
    r = _hit(client)
    assert r.status_code == 429
    assert r.json() == {"error": "too many requests"}
    assert r.headers["Retry-After"] == "30"
    assert "no-store" in r.headers["Cache-Control"]


def test_the_count_includes_unauthorised_requests(client, settings, db):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    settings.API_RATE_LIMIT_PER_MINUTE = 3
    assert [_hit(client, "guess").status_code for _ in range(3)] == [401, 401, 401]
    assert _hit(client, "guess").status_code == 429
    assert _hit(client).status_code == 429                      # the right token is throttled too


def test_another_address_is_counted_separately(client, settings, db):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    settings.API_RATE_LIMIT_PER_MINUTE = 3
    for _ in range(4):
        _hit(client)
    assert _hit(client).status_code == 429
    assert _hit(client, addr="10.0.0.2").status_code == 200


def test_the_forwarded_address_is_the_one_counted(client, settings, db):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    settings.API_RATE_LIMIT_PER_MINUTE = 3
    for _ in range(4):
        client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer t0k", REMOTE_ADDR="127.0.0.1",
                   HTTP_CF_CONNECTING_IP="203.0.113.7")
    r = client.get("/api/v1/people", HTTP_AUTHORIZATION="Bearer t0k", REMOTE_ADDR="127.0.0.1",
                   HTTP_CF_CONNECTING_IP="203.0.113.8")
    assert r.status_code == 200


def test_zero_disables_the_limit(client, settings, db):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    settings.API_RATE_LIMIT_PER_MINUTE = 0
    assert {_hit(client).status_code for _ in range(10)} == {200}


def test_the_warning_is_logged_once_per_window(client, settings, db, caplog):
    settings.HR_API_TOKENS = frozenset({"t0k"})
    settings.API_RATE_LIMIT_PER_MINUTE = 2
    with caplog.at_level(logging.WARNING, logger="hr.api"):
        for _ in range(6):
            _hit(client)
    limited = [r for r in caplog.records if "rate limit" in r.getMessage()]
    assert len(limited) == 1 and "10.0.0.1" in limited[0].getMessage()


# --- contracts and leave terms in /people (Shift Central's allowance spec, 4.4) ------------------

import json  # noqa: E402
from decimal import Decimal as D  # noqa: E402
from pathlib import Path  # noqa: E402

from people.models import Contract  # noqa: E402
from people.services import leave_terms, sick_pay  # noqa: E402
from tests.factories import make_employee, make_pattern  # noqa: E402

SAMPLE = Path(__file__).parent / "data" / "people_feed.json"


def _sample_world():
    """The people in tests/data/people_feed.json. Every date is in the past,
    so the feed for them is the same whatever today is."""
    reception, management = make_contract_type("Reception"), make_contract_type("Management")
    partner = make_contract_type("Partner", "sessions", D("8"))
    trainee = make_contract_type("GP trainee", "sessions", D("8"))
    leave_terms.set_type_terms(None, reception, D("22"), [(1, D("23")), (5, D("25"))])
    leave_terms.set_type_terms(None, partner, D("8"))
    gps = make_team("GPs")

    sam = make_employment(make_employee("Sam", "Patel", "sam@practice.example", pk=101), start=date(2025, 6, 1))
    make_position(sam, title="Receptionist", team=make_team("Reception"))
    make_contract(sam, reception, D("22.5"), pk=41, to_date=date(2026, 8, 31))
    make_contract(sam, reception, D("30"), start=date(2026, 9, 1), pk=42)

    alex = make_employment(make_employee("Alex", "Morgan", "alex@practice.example", pk=102), start=date(2019, 4, 1))
    make_position(alex, title="GP Partner", team=gps)
    make_contract(alex, partner, D("6"), pk=43)
    make_pattern(alex, {wd: (D("1"), D("1")) for wd in (1, 2, 3)})      # Tuesday to Thursday, two sessions a day

    jo = make_employment(make_employee("Jo", "Okafor", "jo@practice.example", pk=103), start=date(2015, 1, 5),
                         continuous_service_date=date(2012, 9, 3))     # earlier NHS service counts
    make_position(jo, title="Practice Manager", team=make_team("Management"))
    leave_terms.set_contract_terms(None, make_contract(jo, management, D("37.5"), pk=44), "own", D("27"), [(10, D("30"))])
    sick_pay.set_steps(None, Contract.objects.get(pk=44), [(0, D("1"), D("1")), (5, D("6"), D("6"))])

    riley = make_employment(make_employee("Riley", "Chen", "riley@practice.example", pk=104), start=date(2026, 8, 5))
    make_position(riley, title="GP Trainee", team=gps)
    make_contract(riley, trainee, D("8"), pk=45)

    make_employment(make_employee("Casey", "Lee", "casey@practice.example", pk=105), start=date(2026, 10, 1))


def test_the_feed_is_the_sample_both_apps_test_against(api, db):
    _sample_world()
    got = sorted(api("/api/v1/people").json()["people"], key=lambda r: r["id"])
    assert got == json.loads(SAMPLE.read_text())["people"]


def test_a_change_to_the_usual_terms_reaches_every_contract_on_them(api, db):
    _sample_world()
    leave_terms.set_type_terms(None, make_contract_type("Reception"), D("24"))
    rows = {r["id"]: r for r in api("/api/v1/people").json()["people"]}
    assert [c["leave"] for c in rows[101]["contracts"]] == [{"base": "24.00", "steps": []}] * 2
    assert rows[103]["contracts"][0]["leave"]["base"] == "27.00"          # own terms are untouched


def test_a_leavers_contracts_are_those_of_their_last_employment(api, db):
    emp = hours_employee(start=date(2024, 1, 1), end_date=date(2024, 12, 31))
    row = api("/api/v1/people").json()["people"][0]
    assert row["employment"]["end"] == "2024-12-31"
    assert [c["id"] for c in row["contracts"]] == [emp.contracts.get().pk]


def test_contracts_come_oldest_first_by_date_not_by_id(api, db):
    emp = hours_employee(start=date(2024, 1, 1))
    later = emp.contracts.get()
    earlier = make_contract(emp, start=date(2024, 1, 1), amount=D("10"))
    later.from_date = date(2024, 6, 1)
    later.save()
    assert earlier.pk > later.pk
    row = api("/api/v1/people").json()["people"][0]
    assert [c["id"] for c in row["contracts"]] == [earlier.pk, later.pk]


def test_people_carry_their_working_patterns(api, db):
    """AMG Shift Central costs leave from the pattern, and reads it with the
    person rather than by a request each."""
    from datetime import date

    from tests.factories import make_employment, make_pattern
    first = hours_employee()
    first.end_date = date(2026, 6, 30)
    first.save()
    make_pattern(make_employment(employee=first.employee, start=date(2026, 9, 1)))
    none = make_employment()
    rows = {r["id"]: r for r in api("/api/v1/people").json()["people"]}
    sent = rows[first.employee.pk]["patterns"]
    assert [v["effective_from"] for v in sent] == ["2026-04-01", "2026-09-01"]        # an earlier spell's too, oldest first
    assert sent[0]["days"][0] == {"weekday": 0, "am": "3.75", "pm": "3.75"}
    assert sent == api(f"/api/v1/patterns?employee={first.employee.pk}").json()["patterns"]
    assert rows[none.employee.pk]["patterns"] == []
