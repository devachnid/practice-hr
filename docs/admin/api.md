# The read API

Three read-only JSON endpoints under `/api/v1/` that the rota and AMG Shift
Central poll for people, working patterns and absences. Besides names and
when people are away, the people feed carries each person's continuous service date and contracts
(dates, weekly amount, the leave terms in force and the sick pay scheme), for
leavers too, and every
token in `HR_API_TOKENS` can read all of it. Nothing here is written to, and
nothing is pushed: the clients ask. Sign-in for the rota's users is separate
(the [OpenID Connect provider](sign-in.md#the-openid-connect-provider)).

## The token

Every request needs `Authorization: Bearer <token>` (the word `Bearer` in
any case), where the token is one of **`HR_API_TOKENS`**: a comma-separated
list in `/etc/practice-hr.env`. Give each client its own so one can be
retired alone. Generate a token with

    openssl rand -hex 32

then

    HR_API_TOKENS=<token for the rota>,<token for Shift Central>

(`<first>,<second>` for more than one), and restart the service. Tokens are
compared in constant time and never logged. With none set, **every request
is refused with 401**, and `check --deploy` warns (`hr.W001`). To rotate,
add the new token beside the old, change that client, then remove the old one.

A missing or wrong token is `401 {"error": "unauthorised"}` with
`WWW-Authenticate: Bearer`; with a valid token, anything but GET is `405`; a bad query string is
`400 {"error": "<what is wrong>"}`. Every response is
`Cache-Control: no-store` (it is people's names, contracts and when they are away).
Dates are ISO (`YYYY-MM-DD`).

## The rate limit

Each client address may make **`API_RATE_LIMIT_PER_MINUTE`** requests in a
minute (default **600**; **`0`** turns the limit off), set in
`/etc/practice-hr.env` like the tokens. Every request counts, including one
with a missing or wrong token, and it is counted before the token is checked,
so a client guessing tokens is slowed as much as any other. The address is the
client's own, as seen through the Cloudflare tunnel. Over the limit, the
response is `429 {"error": "too many requests"}` with `Retry-After: <seconds>`
(the time left in that minute) and `Cache-Control: no-store`, and the service
logs one warning for that address per minute. The count is kept in each
gunicorn worker's memory, so the effective limit is the setting times the
number of workers; it exists to slow a guessing client, not to meter a good one.

The rota's full poll of the API costs **2 + the number of people in `/people`** requests: one to
`/people`, one to `/patterns` for each person listed (leavers included), and one to
`/absences`. The rota does this every 15 minutes, so keep the limit above that number.
Shift Central reads `/people` alone.
A client should honour `Retry-After` on a 429 and wait that long before trying again.

## Matching people: `id`, not `email`

The rota should match people by the **`id`** field, which is the employee
record's id. It is the same value the sign-in provider sends as the
`employee_id` claim, and the `employee` field of `/absences` refers to it.
The **`email`** in `/people` is the employee record's **work email**
(*People › Employees › Work email*), which is unique across employees whatever its
case. It is **not** the sign-in account's email, which is what the rota
receives when someone signs in; the two can differ, so do not join on email.
See [Work email](people.md#work-email).

## `GET /api/v1/people`

Everyone with an employment, past leavers included: today's employment if
there is one, otherwise the latest.

    {"people": [{
        "id": 12,
        "first_name": "Sam", "last_name": "Patel", "name": "Sam Patel",
        "email": "sam@practice.example",
        "contract_type": "Reception" | null,
        "unit": "hours" | "sessions" | null,
        "employment": {"start": "2026-04-01", "end": null,
                       "continuous_service": "2024-09-02"},
        "positions": [{"title": "Receptionist", "team": "Reception"}],
        "contracts": [{
            "id": 41, "contract_type": "Reception", "unit": "hours",
            "from": "2025-06-01", "to": null,
            "weekly_amount": "22.50", "full_time_weekly": "37.50",
            "leave": {"base": "22.00",
                      "steps": [{"after_years": 1, "total": "23.00"}]} | null,
            "sick_pay": [{"after_years": 0, "full_months": "1.00", "half_months": "1.00"},
                         {"after_years": 5, "full_months": "6.00", "half_months": "6.00"}]
        }],
        "patterns": [{
            "effective_from": "2026-04-01",
            "days": [{"weekday": 0, "am": "3.75", "pm": "3.75"}]
        }]
    }]}

`contract_type` and `unit` are those of today's first contract (null if
none); `positions` are today's.

`contracts` is every contract of that employment, oldest first, with the
[leave terms](people.md#leave-terms) in force for each. `leave` is `null`
when the contract's allowances are not worked out. `base` and each `total`
are days a year for an hours contract and weeks a year for a sessions one;
amounts are strings with two decimal places. AMG Shift Central works leave
allowances out from this field.

`sick_pay` is the contract's [sick pay scheme](people.md#sick-pay), one entry
for each length of service, lowest first: the complete years of service it
applies from, then the months on full pay and the months on half pay, as
strings with two decimal places. It is an empty list when no scheme is
entered, and sick pay is then not tracked for that contract.
`employment.continuous_service` is the employment's
[Continuous service date](people.md#continuous-service-date), which is the
date those years are counted from. AMG Shift Central tracks full and half
pay from the two; no amount of pay is in the feed.

`patterns` is the person's [working patterns](people.md#working-pattern),
exactly as [`/patterns`](#get-apiv1patternsemployeeid) sends them for that
person, and an empty list when they have none. AMG Shift Central costs a day
of leave from this field, so it needs no `/patterns` request.

## `GET /api/v1/patterns?employee=<id>`

    {"patterns": [{
        "effective_from": "2026-04-01",
        "days": [{"weekday": 0, "am": "3.75", "pm": "3.75"}]
    }]}

Oldest first; each holds from its date. Weekday 0 is Monday. `am` and `pm`
are units in the contract's unit, as strings. Patterns of every employment
the person has had are included, so a rehire's earlier spell is there too.
A missing or unknown `employee` is a 400. A full poll makes one `/patterns` request per
person in `/people`; see [the rate limit](#the-rate-limit).

## `GET /api/v1/absences?from=YYYY-MM-DD&to=YYYY-MM-DD`

With leave held in AMG Shift Central (`SHIFT_CENTRAL_URL` set; see
[Absence](absence.md#leave-held-in-amg-shift-central)) this answers
`{"absences": []}` for any valid window: what is stored here is not the
record. Read leave from Shift Central's own feed.

    {"absences": [{
        "id": 7, "employee": 12,
        "type": "AL", "label": "Leave",
        "status": "approved" | "requested",
        "start": "2026-05-25", "end": "2026-06-12",
        "start_half": "" | "PM", "end_half": "" | "AM",
        "partial": null | {"start_time": "09:00", "end_time": "11:00", "hours": "2.00"}
    }]}

Every **approved or requested** absence that overlaps the window (`from` and
`to` inclusive), including one that starts before `from` or ends after
`to`. Not returned: declined and cancelled absences, and the automatic
bank-holiday rows (the rota has its own bank-holiday calendar). `label` is
the type's [calendar label](absence.md#calendar-label), except that a
[health-sensitive](absence.md#health-sensitive) type is always `"Sick"`.
**No field carries the illness category**, and the type's name is never
sent. `employee` is the `id` from `/people`.
