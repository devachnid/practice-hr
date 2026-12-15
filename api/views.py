"""The read-only JSON API the rota and AMG Shift Central poll. Every endpoint is a GET, needs
`Authorization: Bearer <token>` with the token in HR_API_TOKENS (api/auth.py),
and answers 401 `{"error": "unauthorised"}` (with `WWW-Authenticate: Bearer`)
otherwise, and 400 `{"error": "<what is wrong>"}` for a bad query string.
Dates are ISO (YYYY-MM-DD). Nothing here is written to.

GET /api/v1/people
    {"people": [{
        "id": 12,                      # the Employee's id, what the other endpoints use
        "first_name": "Sam", "last_name": "Patel", "name": "Sam Patel",
        "email": "sam@practice.example",           # the work address
        "contract_type": "Reception" | null,       # the first contract as of the date below; null if none
        "unit": "hours" | "sessions" | ... | null, # that contract type's unit
        "employment": {"start": "2026-04-01", "end": null,
                       "continuous_service": "2024-09-02"},    # service counts from here: sick pay steps
        "positions": [{"title": "Receptionist", "team": "Reception"}],  # as of the date below
        "contracts": [{                # every contract of that employment, oldest first
            "id": 41, "contract_type": "Reception", "unit": "hours",
            "from": "2025-06-01", "to": null,
            "weekly_amount": "22.50", "full_time_weekly": "37.50",
            "leave": {"base": "22.00",             # null when allowances are not worked out
                      "steps": [{"after_years": 1, "total": "23.00"}]},
            "sick_pay": [{"after_years": 0, "full_months": "1.00", "half_months": "1.00"},   # [] when none is entered
                         {"after_years": 5, "full_months": "6.00", "half_months": "6.00"}]
        }],
        "patterns": [...]              # the person's working patterns, as /patterns sends them
    }]}
    Everyone with an employment, past leavers included: today's employment
    if there is one, otherwise the latest. The contract and positions are
    read as of today, or the start date for someone who has not started, so
    a starter entered ahead of their first day already carries the team and
    unit that hold from that day (a consumer sets starters up before they
    start).

    `leave` is the annual leave terms in force for the contract (its own,
    or its type's usual terms): `base` and each `total` are days a year
    for an hours contract and weeks a year for a sessions one, and a step
    applies after that many complete years. AMG Shift Central works the
    allowances out from them; nothing here does. It costs a day of leave
    from `patterns`, which is why they travel with the person.

GET /api/v1/patterns?employee=<id>
    {"patterns": [{                    # oldest first; each holds from its date
        "effective_from": "2026-04-01",
        "days": [{"weekday": 0, "am": "3.75", "pm": "3.75"}]   # Monday is 0;
    }]}                                # units in the contract's unit, as strings
    Patterns of every employment the person has had, so a rehire's earlier
    spell's patterns are included.

GET /api/v1/absences?from=YYYY-MM-DD&to=YYYY-MM-DD
    {"absences": [{
        "id": 7, "employee": 12,       # the Employee's id
        "type": "AL", "label": "Leave" | "Sick" | ...,
        "status": "approved" | "requested",
        "start": "2026-05-25", "end": "2026-06-12",
        "start_half": "" | "PM", "end_half": "" | "AM",
        "partial": null | {"start_time": "09:00", "end_time": "11:00", "hours": "2.00"}
    }]}
    Every approved or requested absence that overlaps the window (from and to
    inclusive), including one that starts before `from` or ends after `to`.
    Not returned: declined and cancelled absences, and the automatic
    bank-holiday rows (the rota has its own bank-holiday calendar). `label`
    is the type's calendar_label, except that a health-sensitive type is
    always "Sick". No field carries the illness category. With
    SHIFT_CENTRAL_URL set it answers an empty list (absence/elsewhere.py).
"""

from datetime import date

from django.http import JsonResponse
from django.utils import timezone

from absence import elsewhere
from absence.models import Absence
from api.auth import token_required
from people.models import Employee, WorkingPattern
from people.services import contracts, employments, leave_terms, positions, sick_pay


def _iso(d):
    return d.isoformat() if d else None


def _bad_request(message):
    return JsonResponse({"error": message}, status=400)


def _contract(c):
    terms = leave_terms.resolved(c)
    return {
        "id": c.pk, "contract_type": c.contract_type.name, "unit": c.contract_type.unit,
        "from": _iso(c.from_date), "to": _iso(c.to_date),
        "weekly_amount": str(c.weekly_amount), "full_time_weekly": str(c.contract_type.full_time_weekly),
        "leave": None if terms is None else {
            "base": str(terms["base"]),
            "steps": [{"after_years": years, "total": str(total)} for years, total in terms["steps"]]},
        "sick_pay": [{"after_years": years, "full_months": str(full), "half_months": str(half)}
                     for years, full, half in sick_pay.steps(c)],
    }


def _patterns(employee):
    """Every version of the employee's working week, oldest first, an
    earlier spell's included."""
    versions = (WorkingPattern.objects.filter(employment__employee=employee)
                .order_by("effective_from", "pk").prefetch_related("days"))
    return [{"effective_from": _iso(v.effective_from),
             "days": [{"weekday": d.weekday, "am": str(d.am_units), "pm": str(d.pm_units)} for d in v.days.all()]}
            for v in versions]


@token_required
def people(request):
    today = timezone.localdate()
    out = []
    for e in Employee.objects.all():
        emp = employments.current(e, today) or e.employments.order_by("-start_date").first()
        if emp is None:
            continue
        on = max(today, emp.start_date)   # a starter: as of their first day
        c = contracts.active_on(emp, on).first()
        out.append({
            "id": e.pk, "first_name": e.first_name, "last_name": e.last_name, "name": e.name,
            "email": e.work_email,
            "contract_type": c.contract_type.name if c else None, "unit": c.contract_type.unit if c else None,
            "employment": {"start": _iso(emp.start_date), "end": _iso(emp.end_date),
                           "continuous_service": _iso(emp.continuous_service_date)},
            "positions": [{"title": p.title.name, "team": p.team.name} for p in positions.on(emp, on)],
            "contracts": [_contract(c) for c in emp.contracts.select_related("contract_type")
                          .prefetch_related("leave_steps", "contract_type__leave_steps", "sick_pay_steps")],
            "patterns": _patterns(e),
        })
    return JsonResponse({"people": out})


@token_required
def patterns(request):
    try:
        employee = Employee.objects.get(pk=int(request.GET.get("employee", "")))
    except (ValueError, Employee.DoesNotExist):
        return _bad_request("employee=<id> required")
    return JsonResponse({"patterns": _patterns(employee)})


@token_required
def absences(request):
    try:
        start = date.fromisoformat(request.GET["from"])
        end = date.fromisoformat(request.GET["to"])
    except (KeyError, ValueError):
        return _bad_request("from and to (YYYY-MM-DD) required")
    if end < start:
        return _bad_request("to is before from")
    if elsewhere.url():
        # Leave is held in Shift Central: what is stored here is not the record.
        return JsonResponse({"absences": []})
    qs = (Absence.objects
          .filter(status__in=(Absence.Status.APPROVED, Absence.Status.REQUESTED),
                  auto_bank_holiday=False, start_date__lte=end, end_date__gte=start)
          .select_related("employment", "absence_type")
          .order_by("start_date", "pk"))
    out = [{
        "id": a.pk, "employee": a.employment.employee_id, "type": a.absence_type.code,
        "label": "Sick" if a.absence_type.health_sensitive else a.absence_type.calendar_label,
        "status": a.status,
        "start": _iso(a.start_date), "end": _iso(a.end_date),
        "start_half": a.start_half, "end_half": a.end_half,
        "partial": ({"start_time": a.start_time.strftime("%H:%M"), "end_time": a.end_time.strftime("%H:%M"),
                     "hours": str(a.hours)} if a.is_partial else None),
    } for a in qs]
    return JsonResponse({"absences": out})
