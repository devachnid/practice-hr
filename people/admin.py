"""Unfold admin over the people models. Every save posts through a
service so the audit log and the rules hold whether a change comes from
here or from a page."""

from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.forms.models import BaseInlineFormSet
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.widgets import UnfoldAdminTextInputWidget

from accounts.admin_messages import report_send
from accounts.mail import send_password_link
from accounts.services import logins
from people import admin_forms
from people.models.pattern import WEEKDAYS
from people.models import (AuditEntry, Contract, ContractLeaveStep, ContractSickPayStep, ContractType, ContractTypeLeaveStep,
                           EmergencyContact, Employee, Employment, PatternDay, PayRecord, Position,
                           PositionTitle, Team, WorkingPattern)
from people.services import access, audit, contracts, employees, employments, leave_terms, pay, positions, sick_pay
from registers.models import Registration


class EmergencyContactInline(TabularInline):
    model = EmergencyContact
    extra = 0


class EmploymentInline(TabularInline):
    model = Employment
    formset = admin_forms.EmploymentInlineFormSet
    extra = 0
    fields = ("start_date", "end_date", "leaving_reason", "continuous_service_date")
    show_change_link = True
    can_delete = False


BANK_FIELDS = ("bank_account_name", "bank_sort_code", "bank_account_number")


class ComplianceFilter(admin.SimpleListFilter):
    """The people behind each number on the dashboard's Compliance card."""
    title = "Compliance"
    parameter_name = "compliance"

    def lookups(self, request, model_admin):
        from absence.admin_dashboard import COMPLIANCE
        return COMPLIANCE

    def queryset(self, request, queryset):
        from absence.admin_dashboard import compliance_people
        if self.value() is None:
            return queryset
        pks = compliance_people(timezone.localdate()).get(self.value(), [])
        return queryset.filter(pk__in=set(pks))


def _table(head, rows, empty):
    if not rows:
        return format_html('<p class="mb-4">{}</p>', empty)
    return format_html(
        '<table class="mb-4 w-full text-left"><thead><tr>{}</tr></thead><tbody>{}</tbody></table>',
        format_html_join("", '<th class="pr-4 font-semibold">{}</th>', ((h,) for h in head)),
        format_html_join("", "<tr>{}</tr>", ((format_html_join("", '<td class="pr-4">{}</td>',
                                                              ((c,) for c in r)),) for r in rows)))


def _link(url, text):
    return format_html('<a class="underline" href="{}">{}</a>', url, text)


def _day(d):
    return date_format(d, "j M Y") if d else ""


def _as_of(employee, today):
    """(current employment, upcoming employment, the day the Compliance tab
    shows). Someone not started yet is shown as they will stand on their
    first day: what their title will need, and whether it will be current."""
    employed = employments.current(employee, today)
    upcoming = None if employed else employee.employments.filter(start_date__gt=today).order_by("start_date").first()
    return employed, upcoming, (upcoming.start_date if upcoming else today)


@admin.register(Employee)
class EmployeeAdmin(ModelAdmin):
    form = admin_forms.EmployeeForm
    list_display = ("name", "work_email", "current_position")
    list_filter = (ComplianceFilter,)
    search_fields = ("first_name", "last_name", "preferred_name", "work_email")
    inlines = [EmergencyContactInline, EmploymentInline]

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        if not access.can_view_restricted(request.user):
            for restricted in ("ni_number", *BANK_FIELDS):
                fields.remove(restricted)
        if obj is not None and access.can_view_restricted(request.user):
            from registers.services import registrations
            names = [n for n, _, _ in registrations.number_fields(obj, timezone.localdate())]
            fields = [f for f in fields if f not in names]
            at = fields.index("ni_number") + 1 if "ni_number" in fields else len(fields)
            fields[at:at] = names
        login = [f for f in admin_forms.EmployeeForm.LOGIN_FIELDS if f in fields]
        fields = [f for f in fields if f not in login]
        if obj is None and login:
            # The add page only, right after the two emails they act on: an
            # existing person gets a login through Access › Login accounts.
            at = fields.index("personal_email") + 1
            fields[at:at] = login
        return fields

    def get_form(self, request, obj=None, **kwargs):
        # Built before super() and passed as form=, so the per-person number
        # fields are declared fields on base_fields for get_fields, the
        # fieldsets and the POST alike. The change page drops the declared
        # login fields (a declared field set to None is removed, as Django's
        # own readonly handling does) and, for HR, declares one number field
        # per body the person's title needs.
        attrs = {"actor": request.user}
        if obj is not None:
            attrs.update(dict.fromkeys(admin_forms.EmployeeForm.LOGIN_FIELDS))
            if access.can_view_restricted(request.user):
                from registers.services import registrations
                held = {r.body_id: r.number for r in obj.registrations.all()}
                fields = registrations.number_fields(obj, timezone.localdate())
                for name, body, label in fields:
                    attrs[name] = forms.CharField(
                        label=label, required=False, max_length=20, widget=UnfoldAdminTextInputWidget,
                        initial=held.get(body.pk, ""),
                        help_text=f"{body.name}; checked on the register tonight and every few days after.")
                attrs["registration_fields"] = tuple(fields)
        kwargs["form"] = type(admin_forms.EmployeeForm.__name__, (admin_forms.EmployeeForm,), attrs)
        return super().get_form(request, obj, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        return ("compliance_summary",) if obj is not None else ()

    def get_fieldsets(self, request, obj=None):
        # An existing person's page has two tabs: their details, and the
        # read-only Compliance summary.
        fields = [f for f in self.get_fields(request, obj) if f != "compliance_summary"]
        if obj is None:
            return [(None, {"fields": fields})]
        return [("Details", {"classes": ["tab"], "fields": fields}),
                ("Compliance", {"classes": ["tab"], "fields": ["compliance_summary"]})]

    @admin.display(description="Compliance")
    def compliance_summary(self, obj):
        """Their checks (checks.state), their policies (policies.state) and
        the open items of their checklists, each with a link to act on it.
        Reads only; change_view audits the view of the checks."""
        from checks.services import checks
        from documents.services import policies
        from onboarding.models import ChecklistItem

        today = timezone.localdate()
        employed, upcoming, as_of = _as_of(obj, today)
        check_rows = []
        for r in checks.state(obj, as_of):
            if r.latest is not None and not r.latest.awaiting:
                link = _link(reverse("admin:checks_check_change", args=[r.latest.pk]), "Open")
            elif r.asked is not None:
                link = _link(reverse("admin:checks_check_change", args=[r.asked.pk]), "Open the request")
            else:
                link = _link(f"{reverse('admin:checks_check_add')}?employee={obj.pk}&check_type={r.check_type.pk}",
                             "Record")
            check_rows.append((r.check_type, r.label, _day(r.expires_on), link))
        from registers import adapters, numbers
        from registers.services import registrations
        reg_rows = []
        rows = registrations.rows(obj, today)
        held = {r.body.code: r.registration for r in rows if r.registration is not None}
        details = reverse("admin:people_employee_change", args=[obj.pk])
        for row in rows:
            reg, body = row.registration, row.body
            note = "" if row.needed else " (their title no longer needs it)"
            shares = numbers.SHARES_NUMBER_WITH.get(body.code)
            if reg is None and shares in held:
                # The number it uses is held (their title came to need this
                # body today): the nightly makes the row and looks it up.
                reg_rows.append((body.name, held[shares].number,
                                 f"Not checked yet: it uses the {numbers.label(body.code)} number, from tonight",
                                 "", "", "", ""))
                continue
            if reg is None and shares:
                label = numbers.label(body.code)          # the Welsh list has no number of its own
                reg_rows.append((body.name, f"No {label} number recorded", "", "", "", "",
                                 _link(details, f"Add the {label} number under Details")))
                continue
            if reg is None:
                reg_rows.append((body.name, "No number recorded", "", "", "", "",
                                 _link(details, "Add it under Details")))
                continue
            state = ("paused" if body.paused else "") or ("not verified" if not body.verified else "")
            outcome = (f"{reg.last_status_text}" if reg.last_outcome in ("clear", "problem")
                       else reg.get_last_outcome_display() if reg.last_outcome else "Not checked yet")
            if reg.last_unreadable_at is not None:      # the latest attempt failed; the last result stands
                failed = f"Could not be read on {_day(timezone.localtime(reg.last_unreadable_at).date())}"
                outcome = f"{failed}; last result: {outcome}" if reg.last_outcome else failed
            if state:
                outcome = f"{outcome} ({state})"
            links = format_html('{} {}', _link(reverse("registers:check_now", args=[reg.pk]), "Check now"),
                                _link(adapters.url(body.code, reg.number), "On the register"))
            reg_rows.append((body.name + note, reg.number, outcome, reg.last_name_on_register,
                             _day(timezone.localtime(reg.last_checked_at).date()) if reg.last_checked_at else "",
                             _day(reg.next_check_on), links))
        from training.services import training as training_svc
        train_rows = []
        for r in training_svc.state(obj, as_of):
            if r.pending is not None:
                link = _link(reverse("admin:training_trainingrecord_change", args=[r.pending.pk]), "Verify or reject")
            elif r.latest is not None:
                link = _link(reverse("admin:training_trainingrecord_change", args=[r.latest.pk]), "Open")
            else:
                link = _link(f"{reverse('admin:training_trainingrecord_add')}?employee={obj.pk}&course={r.course.pk}",
                             "Record")
            train_rows.append((r.course, r.label, _day(r.expires_on), link))
        policy_rows = []
        for r in policies.state(obj, today):
            if r["signature"] is not None:
                status = f"Signed on {_day(timezone.localtime(r['signature'].signed_at).date())}"
                link = _link(reverse("admin:documents_signature_change", args=[r["signature"].pk]), "Open")
            else:
                status = r["label"]
                link = _link(reverse("admin:documents_policy_change", args=[r["policy"].pk]), "Open the policy")
            policy_rows.append((r["policy"], r["version"].label, status, _day(r["due_on"]), link))
        items = (ChecklistItem.objects.filter(checklist__employment__employee=obj, state=ChecklistItem.State.OPEN)
                 .select_related("checklist").order_by("due_on", "order", "pk"))
        item_rows = [(i.title, i.checklist.get_kind_display(), i.get_owner_display(),
                      _day(i.due_on) + (" (overdue)" if i.due_on < today else ""),
                      _link(reverse("onboarding:hr_detail", args=[i.checklist_id]), "Open the checklist"))
                     for i in items]
        starts = (format_html('<p class="mb-2">They start on {}: their checks are shown as they will stand '
                              'that day.</p>', _day(as_of)) if upcoming else "")
        return format_html(
            '<h3 class="font-semibold mb-2">Registrations</h3>{}'
            '<h3 class="font-semibold mb-2">Training</h3>{}'
            '<h3 class="font-semibold mb-2">Checks</h3>{}{}'
            '<h3 class="font-semibold mb-2">Policies</h3>{}'
            '<h3 class="font-semibold mb-2">Open checklist items</h3>{}',
            _table(("Body", "Number", "Last result", "Name shown", "Checked", "Next check", ""), reg_rows,
                   "Their position needs no professional registration."),
            _table(("Course", "Status", "Expires", ""), train_rows,
                   "Their position needs no training, and none is recorded."),
            starts,
            _table(("Check", "Status", "Expires", ""), check_rows,
                   "Their position needs no checks, and none are recorded." if employed or upcoming
                   else "None recorded, and none are needed of someone not employed."),
            _table(("Policy", "Version", "Status", "Sign by", ""), policy_rows, "No policies apply to them."),
            _table(("Item", "Checklist", "Owner", "Due", ""), item_rows, "No open checklist items."))

    @admin.display(description="Position")
    def current_position(self, obj):
        today = timezone.localdate()
        emp = employments.current(obj, today)
        pos = positions.primary_on(emp, today) if emp else None
        return f"{pos.title}, {pos.team}" if pos else ""

    def has_delete_permission(self, request, obj=None):
        return False

    def change_view(self, request, object_id, form_url="", extra_context=None):
        # An NI number or bank details shown are viewed: audited like pay.
        # Only for someone the fields are shown to (get_fields), and only
        # when there is something to see.
        if access.can_view_restricted(request.user) and request.method == "GET":
            obj = self.get_object(request, object_id)
            if obj is not None and self.has_view_permission(request, obj):
                if obj.ni_number:
                    audit.viewed(request.user, obj, "ni_number")
                if obj.bank_account_number or obj.bank_sort_code:
                    audit.viewed(request.user, obj, "bank")
        # The Compliance tab shows their checks: a view of them, audited as
        # opening a check is (CheckAdmin), when there is any row to see.
        if request.method == "GET":
            obj = self.get_object(request, object_id)
            if obj is not None and self.has_view_permission(request, obj):
                from checks.services import checks
                if checks.state(obj, _as_of(obj, timezone.localdate())[2]):
                    audit.viewed(request.user, obj, "checks")
        return super().change_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if change:
            data = {k: form.cleaned_data[k] for k in form.changed_data if k in employees.EDITABLE}
            fresh = Employee.objects.get(pk=obj.pk)
            employees.update(request.user, fresh, **data)
            obj.refresh_from_db()
            from registers.services import registrations
            for name, body, _ in form.registration_fields:
                if name not in form.changed_data:
                    continue
                value = form.cleaned_data.get(name) or ""
                if not value:
                    registrations.clear_number(request.user, fresh, body)
                    continue
                registrations.set_number(request.user, fresh, body, value)
                others = (Registration.objects.filter(body=body, number=value).exclude(employee=fresh)
                          .select_related("employee"))
                for other in others:
                    messages.warning(request, f"The {body.name} number {value} is also recorded for "
                                              f"{other.employee.name}. The register's name check will "
                                              "tell them apart; check the numbers if that is not intended.")
            # a row that uses a number already held (the Welsh list, the GMC number) is made on any save
            registrations.fill_shared(request.user, fresh, timezone.localdate())
        else:
            data = {k: v for k, v in form.cleaned_data.items() if k in employees.EDITABLE}
            new = employees.create(request.user, **data)
            obj.pk = new.pk
            if form.cleaned_data.get("create_login"):
                # The form checked the email is free; the service checks again
                # as it writes, inside the add's own transaction. The
                # invitation goes once the add has committed: the relay is
                # slow and must not hold the write lock, and a rolled-back
                # add must not have invited anyone.
                where = form.cleaned_data.get("invite_to") or logins.WORK
                user, invite = logins.create_for_employee(request.user, new, where)
                obj.user = user
                if invite:
                    to = new.personal_email if where == logins.PERSONAL else None
                    transaction.on_commit(lambda user=user, to=to: report_send(
                        request, user, send_password_link(request, user, invite=True, to=to), invite=True, to=to))
                else:
                    messages.info(request, f"Linked to their existing login {user.email}; no invitation needed.")
        chosen = form.cleaned_data.get("user")
        if chosen is not None and chosen.email.casefold() != form.cleaned_data["work_email"].casefold():
            # Not an error — a login may use another address — but sign-in
            # sends the login's email to the rota, not this one, so say so.
            messages.warning(request, f"The linked login account's email ({chosen.email}) is not "
                                      f"the work email ({form.cleaned_data['work_email']}). The "
                                      "rota receives the login account's email when they sign in.")

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        changed_by_pk = {obj.pk: changed for obj, changed in formset.changed_objects}
        for inst in instances:
            if isinstance(inst, Employment):
                if inst.pk is None:
                    # Checked already by EmploymentInlineFormSet.clean(); the
                    # service checks again as it writes.
                    try:
                        employments.start(request.user, form.instance, inst.start_date,
                                          inst.continuous_service_date, inst.end_date,
                                          inst.leaving_reason)
                    except ValidationError as e:
                        messages.error(request, "; ".join(e.messages))
                    continue
                changed = changed_by_pk.get(inst.pk, [])
                fresh = Employment.objects.get(pk=inst.pk)
                try:
                    if "end_date" in changed or "leaving_reason" in changed:
                        employments.end(request.user, fresh, inst.end_date, inst.leaving_reason)
                    if "start_date" in changed or "continuous_service_date" in changed:
                        employments.amend(request.user, fresh, inst.start_date,
                                          inst.continuous_service_date)
                except ValidationError as e:
                    messages.error(request, "; ".join(e.messages))
            else:
                is_new = inst.pk is None
                if is_new:
                    inst.save()
                    audit.record(request.user, form.instance,
                                {"emergency_contact": ("", str(inst))})
                else:
                    fresh = EmergencyContact.objects.get(pk=inst.pk)
                    changes = {f"emergency_contact.{f}": (getattr(fresh, f), getattr(inst, f))
                              for f in ("name", "relationship", "phone", "priority")}
                    inst.save()
                    audit.record(request.user, form.instance, changes)
        for inst in formset.deleted_objects:
            if isinstance(inst, EmergencyContact):
                audit.record(request.user, form.instance, {"emergency_contact": (str(inst), "")})
                inst.delete()


def _said(value):
    """A corrected value as the message after a correction reads it."""
    if value is None:
        return "nobody"              # only a line manager can be nobody
    if value == "":
        return "blank"
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    return dict(Contract.Basis.choices).get(value, str(value))


def _correct_link(url_name, obj):
    """The Correct a mistake link of a saved position or contract row."""
    if obj is None or obj.pk is None:
        return "Save the row first."
    return format_html('<a href="{}">Correct a mistake</a>', reverse(url_name, args=[obj.pk]))


class PositionInline(TabularInline):
    model = Position
    form = admin_forms.PositionForm
    formset = admin_forms.PositionInlineFormSet
    extra = 0
    can_delete = False
    readonly_fields = ("entered_wrongly",)

    @admin.display(description="Entered wrongly?")
    def entered_wrongly(self, obj):
        return _correct_link("admin:people_position_correct", obj)


class ContractInline(TabularInline):
    model = Contract
    form = admin_forms.ContractForm
    formset = admin_forms.ContractInlineFormSet
    extra = 0
    can_delete = False
    readonly_fields = ("leave_terms_in_force", "sick_pay_in_force", "entered_wrongly")

    @admin.display(description="Entered wrongly?")
    def entered_wrongly(self, obj):
        return _correct_link("admin:people_contract_correct", obj)

    @admin.display(description="Leave terms")
    def leave_terms_in_force(self, obj):
        if obj is None or obj.pk is None:
            return "Usual for the contract type. Save, then use Change leave terms to give this contract its own."
        return format_html('{}<br><a href="{}">Change leave terms</a>', leave_terms.describe(obj),
                           reverse("admin:people_contract_change", args=[obj.pk]))

    @admin.display(description="Sick pay")
    def sick_pay_in_force(self, obj):
        if obj is None or obj.pk is None:
            return "Save, then use Change sick pay to enter this contract's scheme."
        return format_html('{}<br><a href="{}">Change sick pay</a>', sick_pay.describe(obj),
                           reverse("admin:people_contract_change", args=[obj.pk]))


class PatternDayFormSet(BaseInlineFormSet):
    """A new pattern opens with the week laid out, Monday to Sunday, so
    only the amounts need typing. A row left at 0 and 0 is a day off."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk is None:
            self.initial_extra = [{"weekday": day} for day, _ in WEEKDAYS]


class PatternDayInline(TabularInline):
    model = PatternDay
    formset = PatternDayFormSet
    extra = 0
    fields = ("weekday", "am_units", "pm_units")
    verbose_name = "Day"
    verbose_name_plural = "Days of the week"
    show_title = False  # the row is its weekday; "PatternDay object (8)" says nothing
    template_before = "people/admin/pattern_days_help.html"

    def get_extra(self, request, obj=None, **kwargs):
        return 0 if obj else len(WEEKDAYS)


class WorkingPatternInline(StackedInline):
    """Read-only here: a pattern needs its days, which only the
    WorkingPattern page's PatternDayInline can set. Add and edit there;
    this inline is for seeing what exists and following the links: each
    version's own, and Add a working pattern (template_before), which
    opens that page's form with this employment chosen."""
    model = WorkingPattern
    extra = 0
    fields = ("effective_from",)
    readonly_fields = ("effective_from",)
    show_change_link = True
    can_delete = False
    verbose_name_plural = "Working patterns"
    template_before = "people/admin/add_pattern.html"

    def has_add_permission(self, request, obj):
        return False


class PayRecordInline(TabularInline):
    model = PayRecord
    extra = 0
    can_delete = False


@admin.register(Employment)
class EmploymentAdmin(ModelAdmin):
    form = admin_forms.EmploymentForm
    list_display = ("employee", "start_date", "end_date", "leaving_reason")
    list_select_related = ("employee",)
    search_fields = ("employee__first_name", "employee__last_name")

    def get_inlines(self, request, obj):
        inlines = [PositionInline, ContractInline, WorkingPatternInline]
        if access.can_view_restricted(request.user):
            inlines.append(PayRecordInline)
        return inlines

    def get_readonly_fields(self, request, obj=None):
        # The employee a spell belongs to is fixed at start(); a change
        # here would silently move history to a different person.
        return ["employee"] if obj else []

    def has_delete_permission(self, request, obj=None):
        return False

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if access.can_view_restricted(request.user) and request.method == "GET":
            obj = self.get_object(request, object_id)
            if obj is not None and self.has_view_permission(request, obj) and obj.pay_records.exists():
                audit.viewed(request.user, obj, "pay")
        return super().change_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if change:
            # obj already carries the form's new values (ModelForm._post_
            # clean copied them on); a fresh row from the database is what
            # end()/amend() need to compute a correct before/after diff.
            obj_fresh = Employment.objects.get(pk=obj.pk)
            try:
                if "end_date" in form.changed_data or "leaving_reason" in form.changed_data:
                    employments.end(request.user, obj_fresh, form.cleaned_data["end_date"],
                                    form.cleaned_data["leaving_reason"])
                if "start_date" in form.changed_data or "continuous_service_date" in form.changed_data:
                    employments.amend(request.user, obj_fresh, form.cleaned_data.get("start_date"),
                                      form.cleaned_data.get("continuous_service_date"))
            except ValidationError as e:
                messages.error(request, "; ".join(e.messages))
            obj.refresh_from_db()
        else:
            # EmploymentForm.clean() has run employments.check_start() over
            # these dates, so a refusal re-rendered the form instead.
            new = employments.start(request.user, obj.employee, obj.start_date,
                                    obj.continuous_service_date, obj.end_date,
                                    obj.leaving_reason)
            obj.pk = new.pk

    def get_urls(self):
        # Before the model's own URLs, whose <path:object_id> would take these.
        view = self.admin_site.admin_view
        return [path("position/<int:pk>/correct/", view(self.correct_position), name="people_position_correct"),
                path("contract/<int:pk>/correct/", view(self.correct_contract), name="people_contract_correct"),
                *super().get_urls()]

    def correct_position(self, request, pk):
        """Correct a mistake in a saved position: its title, team or line
        manager, through positions.correct. Reached from its row here."""
        pos = get_object_or_404(Position.objects.select_related("employment__employee", "title", "team",
                                                                "line_manager"), pk=pk)
        was = {"title": pos.title, "team": pos.team, "line_manager": pos.line_manager}
        form = admin_forms.PositionCorrectionForm(request.POST or None, initial=was)

        def save(data):
            positions.correct(request.user, pos, data["title"], data["team"], data["line_manager"])
            # the title may have changed: a register that uses a number already held gets its row
            from registers.services import registrations
            registrations.fill_shared(request.user, pos.employment.employee, timezone.localdate())

        return self._correct(request, pos, form, was, save, f"{pos.title}, {pos.team}",
                             {"title": "Job title", "team": "Team", "line_manager": "Line manager"})

    def correct_contract(self, request, pk):
        """Correct a mistake in a saved contract: its type, weekly amount,
        basis or notes, through contracts.correct. Its leave terms have
        their own page (ContractAdmin)."""
        c = get_object_or_404(Contract.objects.select_related("employment__employee", "contract_type"), pk=pk)
        was = {name: getattr(c, name) for name in contracts.FIELDS}
        form = admin_forms.ContractCorrectionForm(request.POST or None, initial=was)

        def save(data):
            contracts.correct(request.user, c, *(data[name] for name in contracts.FIELDS))

        return self._correct(request, c, form, was, save, f"{c.contract_type}, {c}",
                             {"contract_type": "Contract type", "weekly_amount": "Weekly amount",
                              "basis": "Basis", "notes": "Notes"})

    def _correct(self, request, row, form, was, save, summary, labels):
        if not self.has_change_permission(request):
            raise PermissionDenied
        back = reverse("admin:people_employment_change", args=[row.employment_id])
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            changed = [name for name in labels if data[name] != was[name]]
            try:
                with transaction.atomic():
                    save(data)
            except ValidationError as e:
                form.refuse(e)
            else:
                if changed:
                    said = "; ".join(f"{labels[n]} corrected from {_said(was[n])} to {_said(data[n])}"
                                     for n in changed)
                    messages.success(request, f"{row.employment.employee.name}: {said}.")
                else:
                    messages.info(request, "Nothing was changed.")
                return HttpResponseRedirect(back)
        kind = row._meta.verbose_name
        return render(request, "people/admin/correct.html", {
            **self.admin_site.each_context(request), "title": f"Correct a mistake: {row.employment.employee.name}",
            "opts": self.model._meta, "row": row, "kind": kind, "summary": summary, "form": form, "back": back})

    def save_related(self, request, form, formsets, change):
        # A position added or ended here can change the title, and with it
        # the registers needed: one that uses a number already held (the
        # Welsh list, the GMC number) gets its row now, not at the next
        # save of the number.
        super().save_related(request, form, formsets, change)
        from registers.services import registrations
        registrations.fill_shared(request.user, form.instance.employee, timezone.localdate())

    def save_formset(self, request, form, formset, change):
        # PositionInlineFormSet and ContractInlineFormSet have run these
        # rules in clean(), so a refused row re-rendered the page. The
        # messages below are a backstop for a clash that arrived between
        # the check and the write.
        instances = formset.save(commit=False)
        changed_by_pk = {obj.pk: changed for obj, changed in formset.changed_objects}
        for inst in instances:
            try:
                if isinstance(inst, Position):
                    if inst.pk is None:
                        positions.add(request.user, form.instance, inst.title, inst.team,
                                      inst.line_manager, inst.from_date, inst.primary, inst.to_date)
                    elif set(changed_by_pk.get(inst.pk, [])) - {"to_date"}:
                        messages.error(request, admin_forms.ONLY_END)
                    else:
                        fresh = Position.objects.get(pk=inst.pk)
                        positions.end(request.user, fresh, inst.to_date)
                elif isinstance(inst, Contract):
                    if inst.pk is None:
                        contracts.add(request.user, form.instance, inst.contract_type,
                                      inst.weekly_amount, inst.from_date, inst.basis,
                                      inst.to_date, inst.notes)
                    elif set(changed_by_pk.get(inst.pk, [])) - {"to_date"}:
                        messages.error(request, admin_forms.ONLY_END)
                    else:
                        fresh = Contract.objects.get(pk=inst.pk)
                        contracts.end(request.user, fresh, inst.to_date)
                elif isinstance(inst, PayRecord):
                    if inst.pk is None:
                        pay.add(request.user, form.instance, inst.from_date, inst.basis,
                                inst.amount, inst.to_date, inst.reason)
                    else:
                        pay.amend(request.user, inst, **{f: getattr(inst, f) for f in pay.FIELDS})
            except ValidationError as e:
                messages.error(request, "; ".join(e.messages))


@admin.register(WorkingPattern)
class WorkingPatternAdmin(ModelAdmin):
    list_display = ("employment", "effective_from")
    inlines = [PatternDayInline]

    def has_delete_permission(self, request, obj=None):
        return False

    def response_add(self, request, obj, post_url_continue=None):
        """Added from an employment's page (its Add a working pattern link
        carries ?employment=), Save goes back there, where the versions are
        listed together. The other two save buttons keep their meaning."""
        response = super().response_add(request, obj, post_url_continue)
        if ("_continue" in request.POST or "_addanother" in request.POST
                or request.GET.get("employment") != str(obj.employment_id)):
            return response
        return HttpResponseRedirect(reverse("admin:people_employment_change", args=[obj.employment_id]))

    def save_formset(self, request, form, formset, change):
        from decimal import Decimal
        from people.services import patterns
        formset.save(commit=False)
        days = {}
        for f in formset.forms:
            if f.cleaned_data and not f.cleaned_data.get("DELETE"):
                d = f.cleaned_data
                days[d["weekday"]] = (d.get("am_units") or Decimal("0"), d.get("pm_units") or Decimal("0"))
        _, warning = patterns.set_pattern(request.user, form.instance.employment,
                                          form.instance.effective_from, days)
        if warning:
            messages.warning(request, warning)


@admin.register(Team)
class TeamAdmin(ModelAdmin):
    list_display = ("name", "display_order", "min_present")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PositionTitle)
class PositionTitleAdmin(ModelAdmin):
    list_display = ("name", "display_order")
    search_fields = ("name",)

    def has_delete_permission(self, request, obj=None):
        return False


STEPS_TITLE = "Service steps: after this many complete years, the total becomes"


class ContractTypeLeaveStepInline(TabularInline):
    model = ContractTypeLeaveStep
    formset = admin_forms.LeaveStepFormSet
    extra = 0
    verbose_name = "step"
    verbose_name_plural = STEPS_TITLE


@admin.register(ContractType)
class ContractTypeAdmin(ModelAdmin):
    form = admin_forms.ContractTypeForm
    list_display = ("name", "unit", "full_time_weekly", "leave_base", "display_order")
    inlines = [ContractTypeLeaveStepInline]

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is not None:         # the unit is chosen once the type is saved
            kwargs["labels"] = {"leave_base": f"Usual annual leave a year ({leave_terms.unit_word(obj.unit)})"}
        return super().get_form(request, obj, change=change, **kwargs)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # The usual leave terms are written by the service in save_formset,
        # with the steps, so one audit entry covers both. Here the type is
        # saved with the figure it already had.
        request._leave_base = form.cleaned_data.get("leave_base")
        obj.leave_base = ContractType.objects.get(pk=obj.pk).leave_base if change else None
        super().save_model(request, obj, form, change)

    def save_formset(self, request, form, formset, change):
        if formset.model is not ContractTypeLeaveStep:
            return super().save_formset(request, form, formset, change)
        formset.save(commit=False)      # sets what the admin's change message reads; writes nothing
        try:
            leave_terms.set_type_terms(request.user, form.instance, request._leave_base, admin_forms.steps_of(formset))
        except ValidationError as e:    # LeaveStepFormSet has run the same check: a backstop
            messages.error(request, "; ".join(e.messages))


class ContractLeaveStepInline(TabularInline):
    model = ContractLeaveStep
    formset = admin_forms.LeaveStepFormSet
    extra = 0
    verbose_name = "step"
    verbose_name_plural = STEPS_TITLE + " (Own terms only)"


class ContractSickPayStepInline(TabularInline):
    model = ContractSickPayStep
    formset = admin_forms.SickPayStepFormSet
    extra = 0
    verbose_name = "step"
    verbose_name_plural = "Sick pay: months on full pay, then on half pay, by length of service"
    template_before = "people/admin/sick_pay_help.html"


@admin.register(Contract)
class ContractAdmin(ModelAdmin):
    """A contract's own page, reached from the Contracts table on its
    employment. Only the leave terms and the sick pay scheme change here:
    contracts are added and ended on the employment page, and nothing else
    about one is edited."""
    form = admin_forms.ContractTermsForm
    CONTRACT = ("employment", "contract_type", "basis", "from_date", "to_date", "weekly_amount", "notes")
    fields = (*CONTRACT, "leave_terms_in_force", "leave_terms", "leave_base")
    readonly_fields = (*CONTRACT, "leave_terms_in_force")
    inlines = [ContractLeaveStepInline, ContractSickPayStepInline]
    list_display = ("employment", "contract_type", "from_date", "to_date", "weekly_amount", "leave_terms")
    list_select_related = ("employment__employee", "contract_type")

    @admin.display(description="Leave terms in force")
    def leave_terms_in_force(self, obj):
        return leave_terms.describe(obj)

    def has_module_permission(self, request):
        return False                    # not on the index or the menu: it is reached from an employment

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        request._leave_terms = (form.cleaned_data["leave_terms"], form.cleaned_data.get("leave_base"))

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is not None:
            kwargs["labels"] = {"leave_base": f"Annual leave a year ({leave_terms.unit_word(obj.contract_type.unit)})"}
        return super().get_form(request, obj, change=change, **kwargs)

    def save_formset(self, request, form, formset, change):
        if formset.model is ContractSickPayStep:
            formset.save(commit=False)
            try:
                sick_pay.set_steps(request.user, Contract.objects.get(pk=form.instance.pk), admin_forms.sick_pay_steps_of(formset))
            except ValidationError as e:    # SickPayStepFormSet has run the same check: a backstop
                messages.error(request, "; ".join(e.messages))
            return
        if formset.model is not ContractLeaveStep:
            return super().save_formset(request, form, formset, change)
        formset.save(commit=False)
        mode, base = request._leave_terms
        try:
            leave_terms.set_contract_terms(request.user, Contract.objects.get(pk=form.instance.pk), mode, base,
                                           admin_forms.steps_of(formset))
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))

    def response_post_save_change(self, request, obj):
        return HttpResponseRedirect(reverse("admin:people_employment_change", args=[obj.employment_id]))


@admin.register(AuditEntry)
class AuditEntryAdmin(ModelAdmin):
    list_display = ("at", "actor_email", "kind", "model", "object_id", "field", "before", "after")
    list_filter = ("kind", "model")
    search_fields = ("actor_email", "field", "before", "after", "note")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
