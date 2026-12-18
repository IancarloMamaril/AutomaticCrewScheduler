
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone


class Department(models.Model):
    department_name = models.CharField(max_length=100)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.department_name


class Station(models.Model):
    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE
    )
    station_name = models.CharField(max_length=100)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.station_name


class CrewMember(models.Model):
    STATUS_CHOICES = [
        ('Available', 'Available'),
        ('Assigned', 'Assigned'),
        ('On Leave', 'On Leave'),
        ('Inactive', 'Inactive'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True
    )

    employee_id = models.CharField(
        max_length=20,
        unique=True,
        null=True,
        blank=True
    )

    full_name = models.CharField(max_length=150)
    contact_number = models.CharField(max_length=20, blank=True, default='')
    position = models.CharField(max_length=100, blank=True, default='')

    department = models.ForeignKey(
        Department,
        on_delete=models.PROTECT,
        null=True,
        blank=True
    )

    stations = models.ManyToManyField(
        Station,
        blank=True,
        related_name='crew_members'
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='Available'
    )

    def save(self, *args, **kwargs):
        if not self.employee_id:
            super().save(*args, **kwargs)
            self.employee_id = f"ACS-{self.pk:03d}"
            super().save(update_fields=['employee_id'])
            return

        super().save(*args, **kwargs)

    def __str__(self):
        return self.full_name


class Shift(models.Model):
    SHIFT_CHOICES = [
        ('Opening Shift', 'Opening Shift'),
        ('Mid Shift', 'Mid Shift'),
        ('Closing Shift', 'Closing Shift'),
        ('Overnight / Graveyard Shift', 'Overnight / Graveyard Shift'),
    ]

    shift_name = models.CharField(max_length=50, choices=SHIFT_CHOICES)
    start_time = models.TimeField()
    end_time = models.TimeField()

    def __str__(self):
        return self.shift_name


class Availability(models.Model):
    DAYS = [
        ('Monday', 'Monday'),
        ('Tuesday', 'Tuesday'),
        ('Wednesday', 'Wednesday'),
        ('Thursday', 'Thursday'),
        ('Friday', 'Friday'),
        ('Saturday', 'Saturday'),
        ('Sunday', 'Sunday'),
    ]

    crew_member = models.ForeignKey(
        CrewMember,
        on_delete=models.CASCADE
    )

    day = models.CharField(max_length=15, choices=DAYS)

    preferred_shifts = models.ManyToManyField(
        Shift,
        blank=True,
        related_name='weekly_availabilities'
    )

    def __str__(self):
        return f"{self.crew_member} - {self.day}"


class SpecificAvailability(models.Model):
    crew_member = models.ForeignKey(
        CrewMember,
        on_delete=models.CASCADE
    )

    availability_date = models.DateField()

    preferred_shifts = models.ManyToManyField(
        Shift,
        blank=True,
        related_name='specific_availabilities'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.crew_member} - {self.availability_date}"


class Schedule(models.Model):
    STATUS_CHOICES = [
        ('Draft', 'Draft'),
        ('Generated', 'Generated'),
        ('Published', 'Published'),
    ]

    schedule_date = models.DateField()

    start_date = models.DateField(
        null=True,
        blank=True
    )

    end_date = models.DateField(
        null=True,
        blank=True
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='Draft'
    )

    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_schedules'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        if self.start_date and self.end_date:
            return f"{self.start_date} to {self.end_date}"

        return str(self.schedule_date)


class Assignment(models.Model):
    schedule = models.ForeignKey(
        Schedule,
        on_delete=models.CASCADE
    )

    crew_member = models.ForeignKey(
        CrewMember,
        on_delete=models.PROTECT
    )

    station = models.ForeignKey(
        Station,
        on_delete=models.PROTECT
    )

    shift = models.ForeignKey(
        Shift,
        on_delete=models.PROTECT
    )

    # Exact date of this crew member's assignment.
    # Nullable to preserve existing assignment records.
    assignment_date = models.DateField(
        null=True,
        blank=True
    )

    time_in = models.TimeField()
    time_out = models.TimeField()

    total_hours = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0
    )

    is_locked = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.crew_member} - {self.schedule}"


class CoverageRequirement(models.Model):
    station = models.ForeignKey(
        Station,
        on_delete=models.CASCADE,
        related_name='coverage_requirements'
    )

    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        related_name='coverage_requirements'
    )

    required_headcount = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['station', 'shift'],
                name='unique_station_shift_coverage'
            )
        ]

    def __str__(self):
        return (
            f"{self.station.station_name} - "
            f"{self.shift.shift_name}: "
            f"{self.required_headcount} crew"
        )


class ScheduleAuditLog(models.Model):
    EVENT_CHOICES = [
        ('Created', 'Schedule Created'),
        ('Generated', 'Schedule Generated'),
        ('Regenerated', 'Schedule Regenerated'),
        ('Assignment Added', 'Assignment Added'),
        ('Assignment Updated', 'Assignment Updated'),
        ('Assignment Removed', 'Assignment Removed'),
        ('Published', 'Schedule Published'),
    ]

    schedule = models.ForeignKey(
        Schedule,
        on_delete=models.CASCADE,
        related_name='audit_logs'
    )

    event_type = models.CharField(max_length=30, choices=EVENT_CHOICES)
    details = models.TextField(blank=True)

    changed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_audit_logs'
    )

    changed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.event_type} - {self.schedule}"


class ScheduleOverrideLog(models.Model):
    RULE_CHOICES = [
        ('Maximum Consecutive Days', 'Maximum Consecutive Days'),
        ('Other Scheduling Rule', 'Other Scheduling Rule'),
    ]

    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='override_logs'
    )

    rule_type = models.CharField(max_length=50, choices=RULE_CHOICES)
    reason = models.TextField()

    changed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_override_logs'
    )

    changed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.rule_type} - {self.assignment}"


class ShiftSwapLog(models.Model):
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='swap_history'
    )

    previous_crew_member = models.ForeignKey(
        CrewMember,
        on_delete=models.PROTECT,
        related_name='previous_shift_swaps'
    )

    new_crew_member = models.ForeignKey(
        CrewMember,
        on_delete=models.PROTECT,
        related_name='new_shift_swaps'
    )

    previous_station = models.ForeignKey(
        Station,
        on_delete=models.PROTECT,
        related_name='previous_station_swaps'
    )

    new_station = models.ForeignKey(
        Station,
        on_delete=models.PROTECT,
        related_name='new_station_swaps'
    )

    previous_shift = models.ForeignKey(
        Shift,
        on_delete=models.PROTECT,
        related_name='previous_shift_swaps'
    )

    new_shift = models.ForeignKey(
        Shift,
        on_delete=models.PROTECT,
        related_name='new_shift_swaps'
    )

    reason = models.TextField()

    changed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    changed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Shift change - {self.assignment}"


class Break(models.Model):
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE
    )

    break_start = models.TimeField()
    break_end = models.TimeField()

    def __str__(self):
        return f"Break - {self.assignment}"


class LeaveRequest(models.Model):
    LEAVE_TYPE_CHOICES = [
        ('Vacation', 'Vacation'),
        ('Sick', 'Sick'),
        ('Personal', 'Personal'),
        ('Emergency', 'Emergency'),
        ('Other', 'Other'),
    ]

    STATUS_CHOICES = [
        ('Pending', 'Pending'),
        ('Approved', 'Approved'),
        ('Rejected', 'Rejected'),
        ('Cancelled', 'Cancelled'),
        ('Revoked', 'Revoked'),
    ]

    crew_member = models.ForeignKey(
        CrewMember,
        on_delete=models.CASCADE,
        related_name='leave_requests'
    )

    start_date = models.DateField()
    end_date = models.DateField()

    leave_type = models.CharField(
        max_length=20,
        choices=LEAVE_TYPE_CHOICES,
        default='Other'
    )

    reason = models.CharField(max_length=300)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Pending')
    submitted_at = models.DateTimeField(default=timezone.now)
    manager_comment = models.TextField(blank=True)

    decided_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leave_decisions'
    )

    decided_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.crew_member} - {self.status}"


class LeaveRequestHistory(models.Model):
    leave_request = models.ForeignKey(
        LeaveRequest,
        on_delete=models.CASCADE,
        related_name='history'
    )

    previous_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20)
    comment = models.TextField(blank=True)

    changed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leave_request_history'
    )

    changed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.leave_request} - {self.new_status}"


class MCSGuide(models.Model):
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE
    )

    task_name = models.CharField(max_length=150)
    instructions = models.TextField(blank=True)

    def __str__(self):
        return self.task_name


class Attendance(models.Model):
    STATUS_CHOICES = [
        ('Present', 'Present'),
        ('Late', 'Late'),
        ('Absent', 'Absent'),
    ]

    assignment = models.OneToOneField(
        Assignment,
        on_delete=models.CASCADE
    )

    actual_time_in = models.TimeField(null=True, blank=True)
    actual_time_out = models.TimeField(null=True, blank=True)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='Present'
    )

    def __str__(self):
        return f"{self.assignment} - {self.status}"


class UserProfile(models.Model):
    ROLE_CHOICES = [
        ('Manager', 'Manager'),
        ('Crew', 'Crew Member'),
    ]

    APPROVAL_CHOICES = [
        ('Pending', 'Pending'),
        ('Approved', 'Approved'),
        ('Rejected', 'Rejected'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE
    )

    role = models.CharField(max_length=20, choices=ROLE_CHOICES)

    approval_status = models.CharField(
        max_length=20,
        choices=APPROVAL_CHOICES,
        default='Approved'
    )

    def __str__(self):
        return self.user.username + " - " + self.role
