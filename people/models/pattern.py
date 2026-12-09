from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from .employment import Employment


class WorkingPattern(models.Model):
    """A dated version of the whole working week, in the employment's unit.
    The master; the rota reads it. cycle_weeks is always 1 in this release."""
    employment = models.ForeignKey(Employment, on_delete=models.PROTECT, related_name="patterns")
    effective_from = models.DateField()
    cycle_weeks = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["-effective_from"]
        constraints = [models.UniqueConstraint(
            fields=["employment", "effective_from"], name="one_pattern_per_employment_per_date")]

    def __str__(self):
        return f"Pattern from {self.effective_from:%d %b %Y}"


WEEKDAYS = [(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"),
            (4, "Friday"), (5, "Saturday"), (6, "Sunday")]


class PatternDay(models.Model):
    pattern = models.ForeignKey(WorkingPattern, on_delete=models.CASCADE, related_name="days")
    weekday = models.PositiveSmallIntegerField(
        choices=WEEKDAYS, validators=[MinValueValidator(0), MaxValueValidator(6)])
    week_in_cycle = models.PositiveSmallIntegerField(default=0)
    am_units = models.DecimalField(
        "Morning", max_digits=5, decimal_places=2, default=0,
        help_text="What they work before lunch, in the contract's unit: hours (3.75), "
                  "or sessions for a GP (1 for a morning session). 0 if they are not in.")
    pm_units = models.DecimalField(
        "Afternoon", max_digits=5, decimal_places=2, default=0,
        help_text="What they work after lunch, in the same unit. A half day of leave "
                  "costs the half taken, so split the day as it is really worked.")

    class Meta:
        ordering = ["week_in_cycle", "weekday"]
        constraints = [models.UniqueConstraint(
            fields=["pattern", "weekday", "week_in_cycle"], name="one_day_per_pattern")]

    def units(self, half):
        return self.am_units if half == "AM" else self.pm_units
