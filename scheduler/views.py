from django.db import models, transaction
from django.db.models import Q
from datetime import timedelta, datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import HttpResponseForbidden, Http404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time

from .forms import RegisterForm

from .models import (
    UserProfile,
    CrewMember,
    Department,
    Availability,
    SpecificAvailability,
    LeaveRequest,
    LeaveRequestHistory,
    Assignment,
    Attendance,
    Shift,
    Station,
    Schedule,
    ShiftSwapLog,
    CoverageRequirement,
    ScheduleAuditLog,
    ScheduleOverrideLog,
)


# ============================================================
# ROLE CHECKING
# ============================================================

def get_user_profile(user):
    try:
        return user.userprofile
    except UserProfile.DoesNotExist:
        return None


def is_approved_manager(user):
    if user.is_superuser:
        return False

    profile = get_user_profile(user)

    return (
        profile is not None
        and profile.role == 'Manager'
        and profile.approval_status == 'Approved'
    )


def is_crew_member(user):
    if user.is_superuser:
        return False

    profile = get_user_profile(user)

    return (
        profile is not None
        and profile.role == 'Crew'
        and CrewMember.objects.filter(user=user).exists()
    )


def redirect_user_by_role(user):
    if user.is_superuser:
        return redirect('/admin/')

    profile = get_user_profile(user)

    if profile is None:
        return redirect('scheduler:user_login')

    if profile.role == 'Manager':
        if profile.approval_status == 'Approved':
            return redirect('scheduler:manager_dashboard')

        return redirect('scheduler:user_login')

    if profile.role == 'Crew':
        return redirect('scheduler:crew_dashboard')

    return redirect('scheduler:user_login')


# ============================================================
# GENERAL SCHEDULE HELPERS
# ============================================================

def get_assignment_date(assignment):
    return assignment.assignment_date or assignment.schedule.schedule_date


def get_shift_datetime_range(selected_date, shift):
    start_datetime = datetime.combine(
        selected_date,
        shift.start_time
    )

    end_datetime = datetime.combine(
        selected_date,
        shift.end_time
    )

    if end_datetime <= start_datetime:
        end_datetime += timedelta(days=1)

    return start_datetime, end_datetime


def get_assignment_datetime_range(assignment):
    selected_date = get_assignment_date(assignment)

    start_datetime = datetime.combine(
        selected_date,
        assignment.time_in
    )

    end_datetime = datetime.combine(
        selected_date,
        assignment.time_out
    )

    if end_datetime <= start_datetime:
        end_datetime += timedelta(days=1)

    return start_datetime, end_datetime


def calculate_total_hours(start_datetime, end_datetime):
    duration = end_datetime - start_datetime

    return Decimal(
        str(duration.total_seconds() / 3600)
    ).quantize(
        Decimal('0.01')
    )


def get_available_shift_ids(crew_member, selected_date):
    """
    Availability is a soft preference.

    No availability record means all shifts are acceptable.
    A specific-date record takes priority over weekly availability.
    """

    specific_records = SpecificAvailability.objects.filter(
        crew_member=crew_member,
        availability_date=selected_date
    )

    if specific_records.exists():
        return set(
            Shift.objects.filter(
                specific_availabilities__in=specific_records
            ).values_list(
                'id',
                flat=True
            ).distinct()
        )

    day_name = selected_date.strftime('%A')

    weekly_records = Availability.objects.filter(
        crew_member=crew_member,
        day=day_name
    )

    if not weekly_records.exists():
        return set(
            Shift.objects.values_list(
                'id',
                flat=True
            )
        )

    return set(
        Shift.objects.filter(
            weekly_availabilities__in=weekly_records
        ).values_list(
            'id',
            flat=True
        ).distinct()
    )


def crew_has_approved_leave(crew_member, selected_date):
    return LeaveRequest.objects.filter(
        crew_member=crew_member,
        status='Approved',
        start_date__lte=selected_date,
        end_date__gte=selected_date
    ).exists()


def has_assignment_conflict(
    crew_member,
    selected_date,
    selected_shift,
    current_assignment=None
):
    new_start, new_end = get_shift_datetime_range(
        selected_date,
        selected_shift
    )

    existing_assignments = Assignment.objects.filter(
        crew_member=crew_member
    ).select_related(
        'schedule',
        'shift'
    )

    if current_assignment:
        existing_assignments = existing_assignments.exclude(
            id=current_assignment.id
        )

    for existing in existing_assignments:
        old_start, old_end = get_assignment_datetime_range(existing)

        if new_start < old_end and new_end > old_start:
            return True

    return False


def get_crew_duty_dates(crew_member, before_date=None):
    """
    Return unique dates on which the crew member has assignments.
    Includes existing schedules and assignments generated earlier
    in the current generation process.
    """

    assignments = Assignment.objects.filter(
        crew_member=crew_member
    ).select_related(
        'schedule'
    )

    duty_dates = set()

    for assignment in assignments:
        assignment_date = get_assignment_date(assignment)

        if before_date and assignment_date >= before_date:
            continue

        duty_dates.add(assignment_date)

    return duty_dates


def get_consecutive_duty_days(crew_member, selected_date):
    duty_dates = get_crew_duty_dates(
        crew_member,
        before_date=selected_date
    )

    streak = 0
    check_date = selected_date - timedelta(days=1)

    while check_date in duty_dates:
        streak += 1
        check_date -= timedelta(days=1)

    return streak


def would_exceed_six_consecutive_days(crew_member, selected_date):
    previous_streak = get_consecutive_duty_days(
        crew_member,
        selected_date
    )

    return previous_streak >= 6


def get_leave_type_choices():
    return LeaveRequest._meta.get_field(
        'leave_type'
    ).choices


def get_leave_status_choices():
    return LeaveRequest._meta.get_field(
        'status'
    ).choices


def leave_status_exists(status):
    return status in [
        value for value, label in get_leave_status_choices()
    ]


def create_leave_history(
    leave_request,
    previous_status,
    new_status,
    changed_by=None,
    comment=''
):
    LeaveRequestHistory.objects.create(
        leave_request=leave_request,
        previous_status=previous_status or '',
        new_status=new_status,
        comment=comment or '',
        changed_by=changed_by
    )


def create_schedule_audit(
    schedule,
    event_type,
    details,
    changed_by=None
):
    ScheduleAuditLog.objects.create(
        schedule=schedule,
        event_type=event_type,
        details=details,
        changed_by=changed_by
    )


def get_leave_assignment_conflicts(leave_request):
    assignments = Assignment.objects.filter(
        crew_member=leave_request.crew_member
    ).select_related(
        'schedule',
        'station',
        'shift'
    )

    matching_assignments = []

    for assignment in assignments:
        assignment_date = get_assignment_date(assignment)

        if (
            leave_request.start_date
            <= assignment_date
            <= leave_request.end_date
        ):
            matching_assignments.append(assignment)

    return matching_assignments


def leave_request_redirect(request):
    return redirect(
        f'{request.path}?status={request.POST.get("status_filter", "All")}'
    )


# ============================================================
# SCHEDULE VALIDATION AND COVERAGE
# ============================================================

def get_schedule_coverage_warnings(schedule):
    warnings = []

    requirements = CoverageRequirement.objects.filter(
        is_active=True
    ).select_related(
        'station',
        'shift'
    )

    schedule_start = schedule.start_date or schedule.schedule_date
    schedule_end = schedule.end_date or schedule.schedule_date

    for selected_date in date_range(schedule_start, schedule_end):

        for requirement in requirements:

            assigned_count = Assignment.objects.filter(
                schedule=schedule,
                station=requirement.station,
                shift=requirement.shift,
                assignment_date=selected_date
            ).count()

            if assigned_count < requirement.required_headcount:
                missing = requirement.required_headcount - assigned_count

                warnings.append(
                    f'{selected_date}: '
                    f'{requirement.station.station_name} - '
                    f'{requirement.shift.shift_name} is short by '
                    f'{missing} crew member(s).'
                )

    return warnings


def date_range(start_date, end_date):
    current_date = start_date

    while current_date <= end_date:
        yield current_date
        current_date += timedelta(days=1)


def get_schedule_rule_warnings(schedule):
    warnings = []

    assignments = Assignment.objects.filter(
        schedule=schedule
    ).select_related(
        'crew_member',
        'shift',
        'schedule'
    ).order_by(
        'assignment_date',
        'time_in'
    )

    crew_members = {
        assignment.crew_member_id: assignment.crew_member
        for assignment in assignments
    }

    for crew_member in crew_members.values():

        duty_dates = get_crew_duty_dates(crew_member)

        streak = 0
        previous_date = None

        for selected_date in sorted(duty_dates):

            if previous_date is None:
                streak = 1

            elif selected_date == previous_date + timedelta(days=1):
                streak += 1

            else:
                streak = 1

            if streak > 6:
                if (
                    schedule.start_date
                    and schedule.end_date
                    and schedule.start_date <= selected_date <= schedule.end_date
                ):
                    warnings.append(
                        f'{crew_member.full_name} has more than '
                        f'6 consecutive duty days ending on {selected_date}.'
                    )

            previous_date = selected_date

    for assignment in assignments:

        selected_date = get_assignment_date(assignment)

        if crew_has_approved_leave(
            assignment.crew_member,
            selected_date
        ):
            warnings.append(
                f'{assignment.crew_member.full_name} has an assignment '
                f'during approved leave on {selected_date}.'
            )

    return warnings


def get_schedule_warnings(schedule):
    return (
        get_schedule_coverage_warnings(schedule)
        + get_schedule_rule_warnings(schedule)
    )


# ============================================================
# AUTOMATIC SCHEDULE GENERATION
# ============================================================

def generate_automatic_schedule(
    start_date,
    end_date=None,
    created_by=None,
    selected_crew_ids=None
):
    """
    Generate a schedule for a selected date range.

    selected_crew_ids:
        IDs selected by the Manager.
        If None, all Available crew members are included.

    Rules:
    - Only selected Available crew members are considered.
    - Every selected crew member should receive at least one
      assignment during the selected range when possible.
    - Additional assignments may exceed minimum coverage.
    - Approved leave blocks assignments.
    - Overlapping shifts are blocked.
    - A seventh consecutive duty day is blocked.
    - Crew must be assigned to an eligible station.
    - Availability is a soft preference.
    - The schedule remains Generated, not Published.
    """

    if end_date is None:
        end_date = start_date

    if end_date < start_date:
        raise ValueError(
            'End date cannot be earlier than start date.'
        )

    available_crew = CrewMember.objects.filter(
        status='Available'
    )

    if selected_crew_ids is not None:
        available_crew = available_crew.filter(
            id__in=selected_crew_ids
        )

    crew_members = list(
        available_crew.prefetch_related(
            'stations',
            'stations__department'
        ).order_by(
            'full_name'
        )
    )

    shifts = list(
        Shift.objects.all().order_by(
            'start_time',
            'id'
        )
    )

    requirements = list(
        CoverageRequirement.objects.filter(
            is_active=True
        ).select_related(
            'station',
            'shift'
        ).order_by(
            'station__station_name',
            'shift__start_time'
        )
    )

    schedule = Schedule.objects.create(
        schedule_date=start_date,
        start_date=start_date,
        end_date=end_date,
        status='Generated',
        created_by=created_by
    )

    generated_count = 0
    warnings = []

    crew_loads = {
        crew.id: 0
        for crew in crew_members
    }

    # Keep track of who received at least one assignment.
    assigned_during_range = set()

    # --------------------------------------------------------
    # FIRST PASS: NORMAL COVERAGE GENERATION
    # --------------------------------------------------------

    for selected_date in date_range(start_date, end_date):

        assigned_today = set()

        if requirements:

            # ------------------------------------------------
            # MODE 1: COVERAGE REQUIREMENTS
            # ------------------------------------------------

            for requirement in requirements:

                for _ in range(requirement.required_headcount):

                    eligible_crew = []

                    for crew_member in crew_members:

                        if crew_member.id in assigned_today:
                            continue

                        if not crew_member.stations.filter(
                            id=requirement.station_id
                        ).exists():
                            continue

                        if crew_has_approved_leave(
                            crew_member,
                            selected_date
                        ):
                            continue

                        if would_exceed_six_consecutive_days(
                            crew_member,
                            selected_date
                        ):
                            continue

                        if has_assignment_conflict(
                            crew_member,
                            selected_date,
                            requirement.shift
                        ):
                            continue

                        eligible_crew.append(crew_member)

                    if not eligible_crew:

                        warnings.append(
                            f'{selected_date}: Could not fill '
                            f'{requirement.station.station_name} - '
                            f'{requirement.shift.shift_name}.'
                        )

                        continue

                    preferred_crew = [
                        crew for crew in eligible_crew
                        if requirement.shift.id in get_available_shift_ids(
                            crew,
                            selected_date
                        )
                    ]

                    if preferred_crew:
                        eligible_crew = preferred_crew

                    selected_crew = min(
                        eligible_crew,
                        key=lambda crew: (
                            crew_loads[crew.id],
                            crew.full_name
                        )
                    )

                    start_datetime, end_datetime = get_shift_datetime_range(
                        selected_date,
                        requirement.shift
                    )

                    Assignment.objects.create(
                        schedule=schedule,
                        crew_member=selected_crew,
                        station=requirement.station,
                        shift=requirement.shift,
                        assignment_date=selected_date,
                        time_in=requirement.shift.start_time,
                        time_out=requirement.shift.end_time,
                        total_hours=calculate_total_hours(
                            start_datetime,
                            end_datetime
                        )
                    )

                    assigned_today.add(selected_crew.id)
                    assigned_during_range.add(selected_crew.id)
                    crew_loads[selected_crew.id] += 1
                    generated_count += 1

        else:

            # ------------------------------------------------
            # MODE 2: NO COVERAGE REQUIREMENTS
            # ------------------------------------------------

            for crew_member in crew_members:

                if crew_member.id in assigned_today:
                    continue

                if crew_has_approved_leave(
                    crew_member,
                    selected_date
                ):
                    continue

                if would_exceed_six_consecutive_days(
                    crew_member,
                    selected_date
                ):
                    continue

                stations = list(
                    crew_member.stations.select_related(
                        'department'
                    ).order_by(
                        'station_name'
                    )
                )

                if not stations or not shifts:
                    continue

                eligible_shifts = [
                    shift for shift in shifts
                    if not has_assignment_conflict(
                        crew_member,
                        selected_date,
                        shift
                    )
                ]

                if not eligible_shifts:
                    continue

                preferred_shift_ids = get_available_shift_ids(
                    crew_member,
                    selected_date
                )

                preferred_shifts = [
                    shift for shift in eligible_shifts
                    if shift.id in preferred_shift_ids
                ]

                if preferred_shifts:
                    eligible_shifts = preferred_shifts

                selected_shift = min(
                    eligible_shifts,
                    key=lambda shift: (
                        crew_loads[crew_member.id],
                        shift.start_time,
                        shift.id
                    )
                )

                selected_station = stations[0]

                start_datetime, end_datetime = get_shift_datetime_range(
                    selected_date,
                    selected_shift
                )

                Assignment.objects.create(
                    schedule=schedule,
                    crew_member=crew_member,
                    station=selected_station,
                    shift=selected_shift,
                    assignment_date=selected_date,
                    time_in=selected_shift.start_time,
                    time_out=selected_shift.end_time,
                    total_hours=calculate_total_hours(
                        start_datetime,
                        end_datetime
                    )
                )

                assigned_today.add(crew_member.id)
                assigned_during_range.add(crew_member.id)
                crew_loads[crew_member.id] += 1
                generated_count += 1

    # --------------------------------------------------------
    # SECOND PASS: GIVE EVERY SELECTED CREW AT LEAST ONE SHIFT
    # --------------------------------------------------------

    for crew_member in crew_members:

        if crew_member.id in assigned_during_range:
            continue

        failure_reasons = set()

        stations = list(
            crew_member.stations.select_related(
                'department'
            ).order_by(
                'station_name'
            )
        )

        if not stations:
            warnings.append(
                f'{crew_member.full_name}: Could not assign this crew '
                f'member because they are not assigned to any station.'
            )
            continue

        if not shifts:
            warnings.append(
                f'{crew_member.full_name}: Could not assign this crew '
                f'member because no shifts are configured.'
            )
            continue

        assigned_successfully = False

        for selected_date in date_range(start_date, end_date):

            if crew_has_approved_leave(
                crew_member,
                selected_date
            ):
                failure_reasons.add('approved leave')
                continue

            if would_exceed_six_consecutive_days(
                crew_member,
                selected_date
            ):
                failure_reasons.add('six consecutive duty days')
                continue

            # Do not give this crew member a second assignment
            # on a date when this generated schedule already
            # assigned them.
            already_assigned_today = Assignment.objects.filter(
                schedule=schedule,
                crew_member=crew_member,
                assignment_date=selected_date
            ).exists()

            if already_assigned_today:
                continue

            valid_pairs = []

            for station in stations:

                for shift in shifts:

                    if has_assignment_conflict(
                        crew_member,
                        selected_date,
                        shift
                    ):
                        failure_reasons.add('overlapping assignment')
                        continue

                    valid_pairs.append((station, shift))

            if not valid_pairs:
                continue

            preferred_shift_ids = get_available_shift_ids(
                crew_member,
                selected_date
            )

            preferred_pairs = [
                pair for pair in valid_pairs
                if pair[1].id in preferred_shift_ids
            ]

            # Preferences are soft. Use another valid shift
            # when no preferred shift is available.
            if preferred_pairs:
                valid_pairs = preferred_pairs

            selected_station, selected_shift = min(
                valid_pairs,
                key=lambda pair: (
                    crew_loads[crew_member.id],
                    pair[1].start_time,
                    pair[0].station_name
                )
            )

            start_datetime, end_datetime = get_shift_datetime_range(
                selected_date,
                selected_shift
            )

            Assignment.objects.create(
                schedule=schedule,
                crew_member=crew_member,
                station=selected_station,
                shift=selected_shift,
                assignment_date=selected_date,
                time_in=selected_shift.start_time,
                time_out=selected_shift.end_time,
                total_hours=calculate_total_hours(
                    start_datetime,
                    end_datetime
                )
            )

            crew_loads[crew_member.id] += 1
            generated_count += 1
            assigned_during_range.add(crew_member.id)
            assigned_successfully = True

            break

        if not assigned_successfully:

            if not failure_reasons:
                reason = (
                    'no valid date, station, or shift combination '
                    'was available in the selected range'
                )

            else:
                reason = ', '.join(sorted(failure_reasons))

            warnings.append(
                f'{crew_member.full_name}: Could not receive an '
                f'assignment because of {reason}.'
            )

    # --------------------------------------------------------
    # SAVE GENERATION AUDIT
    # --------------------------------------------------------

    create_schedule_audit(
        schedule,
        'Generated',
        (
            f'Generated schedule from {start_date} to {end_date}. '
            f'{generated_count} assignment(s) created for '
            f'{len(assigned_during_range)} of '
            f'{len(crew_members)} selected crew member(s).'
        ),
        created_by
    )

    return schedule, generated_count, warnings


# ============================================================
# HOME PAGE
# ============================================================

def home(request):
    return render(request, 'scheduler/home.html')


# ============================================================
# REGISTRATION
# ============================================================

def user_register(request):

    if request.user.is_authenticated:
        return redirect_user_by_role(request.user)

    account_type = 'Staff'

    if request.method == 'POST':

        form = RegisterForm(request.POST)

        account_type = request.POST.get(
            'registration_type',
            'Staff'
        )

        if account_type not in ['Manager', 'Staff']:
            account_type = 'Staff'

        if form.is_valid():

            user = form.save()

            if account_type == 'Manager':

                UserProfile.objects.create(
                    user=user,
                    role='Manager',
                    approval_status='Pending'
                )

                messages.success(
                    request,
                    'Manager registration submitted! '
                    'Please wait for Admin approval.'
                )

            else:

                UserProfile.objects.create(
                    user=user,
                    role='Crew',
                    approval_status='Approved'
                )

                crew_member = CrewMember.objects.create(
                    user=user,
                    full_name=form.cleaned_data['full_name'],
                    contact_number='',
                    position='',
                    department=None
                )

                messages.success(
                    request,
                    f'Registration successful! '
                    f'Your Employee ID is {crew_member.employee_id}. '
                    f'Your username is {user.username}.'
                )

            return redirect('scheduler:user_login')

    else:
        form = RegisterForm()

    return render(
        request,
        'scheduler/login.html',
        {
            'form': form,
            'active_tab': 'register',
            'selected_role': account_type,
        }
    )


# ============================================================
# LOGIN
# ============================================================

def user_login(request):

    if request.user.is_authenticated:
        return redirect_user_by_role(request.user)

    if request.method == 'POST':

        username_or_email = request.POST.get(
            'username',
            ''
        ).strip()

        password = request.POST.get('password', '')

        account_type = request.POST.get(
            'account_type',
            'Staff'
        )

        error = None

        if account_type not in ['Manager', 'Staff']:

            error = 'Invalid account type.'

        else:

            if '@' in username_or_email:

                account = User.objects.filter(
                    email__iexact=username_or_email
                ).first()

                username = (
                    account.username
                    if account else username_or_email
                )

            else:
                username = username_or_email

            user = authenticate(
                request,
                username=username,
                password=password
            )

            if user is None:

                error = 'Invalid username/email or password.'

            elif not user.is_active:

                error = 'This account is inactive.'

            elif user.is_superuser:

                login(request, user)
                return redirect('/admin/')

            else:

                profile = get_user_profile(user)

                if profile is None:
                    error = 'This account has no assigned role.'

                elif (
                    account_type == 'Manager'
                    and profile.role != 'Manager'
                ):
                    error = 'This account is not registered as a Manager.'

                elif (
                    account_type == 'Staff'
                    and profile.role != 'Crew'
                ):
                    error = 'This account is not registered as Staff.'

                elif (
                    profile.role == 'Manager'
                    and profile.approval_status == 'Pending'
                ):
                    error = (
                        'Your Manager account is waiting '
                        'for Admin approval.'
                    )

                elif (
                    profile.role == 'Manager'
                    and profile.approval_status == 'Rejected'
                ):
                    error = (
                        'Your Manager registration was rejected. '
                        'Please contact the Admin.'
                    )

                elif (
                    profile.role == 'Manager'
                    and profile.approval_status != 'Approved'
                ):
                    error = 'Your Manager account is not approved.'

                elif (
                    profile.role == 'Crew'
                    and not CrewMember.objects.filter(user=user).exists()
                ):
                    error = 'Your Crew account has no crew record.'

                else:

                    login(request, user)
                    return redirect_user_by_role(user)

        return render(
            request,
            'scheduler/login.html',
            {
                'error': error,
                'form': RegisterForm(),
                'selected_role': account_type,
            }
        )

    return render(
        request,
        'scheduler/login.html',
        {
            'form': RegisterForm(),
        }
    )


# ============================================================
# LOGOUT
# ============================================================

@login_required
def user_logout(request):

    if request.method != 'POST':
        return HttpResponseForbidden('Logout must use POST.')

    logout(request)

    return redirect('scheduler:user_login')


# ============================================================
# ADMIN
# ============================================================

@login_required
def admin_dashboard(request):

    if not request.user.is_superuser:
        return HttpResponseForbidden(
            'Only the Administrator can access this page.'
        )

    return redirect('/admin/')


# ============================================================
# MANAGER DASHBOARD
# ============================================================

@login_required
def manager_dashboard(request):

    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access the Manager Dashboard.'
        )

    today = timezone.localdate()
    today_name = today.strftime('%A')

    total_staff = CrewMember.objects.count()

    available_today = CrewMember.objects.filter(
        status='Available'
    ).count()

    today_availability = Availability.objects.filter(
        day=today_name,
        crew_member__status='Available'
    ).select_related(
        'crew_member',
        'crew_member__department'
    ).prefetch_related(
        'preferred_shifts'
    ).order_by(
        'crew_member__full_name'
    )

    pending_requests = LeaveRequest.objects.filter(
        status='Pending'
    ).count()

    leave_requests = LeaveRequest.objects.filter(
        status='Pending'
    ).select_related(
        'crew_member'
    ).order_by(
        'start_date'
    )

    context = {
        'total_staff': total_staff,
        'available_today': available_today,
        'pending_requests': pending_requests,
        'today_availability': today_availability,
        'leave_requests': leave_requests,
    }

    return render(
        request,
        'scheduler/manager_dashboard.html',
        context
    )


# ============================================================
# MANAGER LEAVE REQUESTS
# ============================================================

@login_required
def manager_leave_requests(request):

    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'Only approved Managers can manage leave requests.'
        )

    if request.method == 'POST':

        action = request.POST.get('action', '')

        leave_request = get_object_or_404(
            LeaveRequest.objects.select_related('crew_member'),
            id=request.POST.get('leave_request_id')
        )

        manager_comment = request.POST.get(
            'manager_comment',
            ''
        ).strip()

        if action == 'approve_leave':

            if leave_request.status != 'Pending':

                messages.error(
                    request,
                    'Only pending leave requests can be approved.'
                )

                return redirect(request.path)

            conflicts = get_leave_assignment_conflicts(
                leave_request
            )

            confirm_conflicts = (
                request.POST.get('confirm_conflicts') == 'yes'
            )

            if conflicts and not confirm_conflicts:

                messages.warning(
                    request,
                    'This crew member already has assignments '
                    'during the requested leave period. Review the '
                    'conflicts before confirming approval.'
                )

                return redirect(
                    f'{request.path}?confirm_leave={leave_request.id}'
                )

            with transaction.atomic():

                locked_request = LeaveRequest.objects.select_for_update().get(
                    id=leave_request.id
                )

                if locked_request.status != 'Pending':

                    messages.error(
                        request,
                        'This request has already been processed.'
                    )

                    return redirect(request.path)

                previous_status = locked_request.status

                locked_request.status = 'Approved'
                locked_request.manager_comment = manager_comment
                locked_request.decided_by = request.user
                locked_request.decided_at = timezone.now()

                locked_request.save(
                    update_fields=[
                        'status',
                        'manager_comment',
                        'decided_by',
                        'decided_at'
                    ]
                )

                create_leave_history(
                    locked_request,
                    previous_status,
                    'Approved',
                    request.user,
                    manager_comment
                )

            messages.success(
                request,
                'Leave request approved successfully.'
            )

            return redirect(request.path)

        elif action == 'reject_leave':

            if leave_request.status != 'Pending':

                messages.error(
                    request,
                    'Only pending leave requests can be rejected.'
                )

                return redirect(request.path)

            if not manager_comment:

                messages.error(
                    request,
                    'Please provide a reason for rejecting this request.'
                )

                return redirect(request.path)

            with transaction.atomic():

                locked_request = LeaveRequest.objects.select_for_update().get(
                    id=leave_request.id
                )

                if locked_request.status != 'Pending':

                    messages.error(
                        request,
                        'This request has already been processed.'
                    )

                    return redirect(request.path)

                previous_status = locked_request.status

                locked_request.status = 'Rejected'
                locked_request.manager_comment = manager_comment
                locked_request.decided_by = request.user
                locked_request.decided_at = timezone.now()

                locked_request.save(
                    update_fields=[
                        'status',
                        'manager_comment',
                        'decided_by',
                        'decided_at'
                    ]
                )

                create_leave_history(
                    locked_request,
                    previous_status,
                    'Rejected',
                    request.user,
                    manager_comment
                )

            messages.success(
                request,
                'Leave request rejected.'
            )

            return redirect(request.path)

        elif action == 'revoke_leave':

            if leave_request.status != 'Approved':

                messages.error(
                    request,
                    'Only approved leave requests can be revoked.'
                )

                return redirect(request.path)

            if not leave_status_exists('Revoked'):

                messages.error(
                    request,
                    'Revocation is not available yet.'
                )

                return redirect(request.path)

            if not manager_comment:

                messages.error(
                    request,
                    'Please provide a reason for revoking this leave.'
                )

                return redirect(request.path)

            with transaction.atomic():

                locked_request = LeaveRequest.objects.select_for_update().get(
                    id=leave_request.id
                )

                if locked_request.status != 'Approved':

                    messages.error(
                        request,
                        'This request is no longer approved.'
                    )

                    return redirect(request.path)

                previous_status = locked_request.status

                locked_request.status = 'Revoked'
                locked_request.manager_comment = manager_comment
                locked_request.decided_by = request.user
                locked_request.decided_at = timezone.now()

                locked_request.save(
                    update_fields=[
                        'status',
                        'manager_comment',
                        'decided_by',
                        'decided_at'
                    ]
                )

                create_leave_history(
                    locked_request,
                    previous_status,
                    'Revoked',
                    request.user,
                    manager_comment
                )

            messages.success(
                request,
                'Approved leave was revoked successfully.'
            )

            return redirect(request.path)

        messages.error(request, 'Invalid leave request action.')

        return redirect(request.path)

    leave_requests = LeaveRequest.objects.select_related(
        'crew_member',
        'crew_member__department',
        'decided_by'
    ).prefetch_related(
        'history',
        'history__changed_by'
    )

    selected_status = request.GET.get('status', 'All')
    selected_crew = request.GET.get('crew', '')

    start_filter = parse_date(
        request.GET.get('start_date', '')
    )

    end_filter = parse_date(
        request.GET.get('end_date', '')
    )

    if selected_status != 'All':
        leave_requests = leave_requests.filter(
            status=selected_status
        )

    if selected_crew:
        leave_requests = leave_requests.filter(
            crew_member_id=selected_crew
        )

    if start_filter:
        leave_requests = leave_requests.filter(
            end_date__gte=start_filter
        )

    if end_filter:
        leave_requests = leave_requests.filter(
            start_date__lte=end_filter
        )

    leave_requests = leave_requests.order_by(
        models.Case(
            models.When(status='Pending', then=0),
            default=1,
            output_field=models.IntegerField()
        ),
        'start_date',
        '-submitted_at'
    )

    pending_count = LeaveRequest.objects.filter(
        status='Pending'
    ).count()

    approved_count = LeaveRequest.objects.filter(
        status='Approved'
    ).count()

    rejected_count = LeaveRequest.objects.filter(
        status='Rejected'
    ).count()

    cancelled_count = LeaveRequest.objects.filter(
        status='Cancelled'
    ).count()

    revoked_count = 0

    if leave_status_exists('Revoked'):
        revoked_count = LeaveRequest.objects.filter(
            status='Revoked'
        ).count()

    leave_conflict_request = None
    conflict_assignments = []

    confirm_leave_id = request.GET.get('confirm_leave')

    if confirm_leave_id:

        leave_conflict_request = get_object_or_404(
            LeaveRequest.objects.select_related(
                'crew_member',
                'crew_member__department'
            ),
            id=confirm_leave_id
        )

        conflict_assignments = get_leave_assignment_conflicts(
            leave_conflict_request
        )

    context = {
        'title': 'Crew Leave Requests',
        'description': (
            'Review and manage leave requests submitted by all Crew Members.'
        ),
        'leave_requests': leave_requests,
        'crew_members': CrewMember.objects.all().order_by('full_name'),
        'leave_status_choices': get_leave_status_choices(),
        'selected_status': selected_status,
        'selected_crew': selected_crew,
        'start_filter': start_filter,
        'end_filter': end_filter,
        'pending_count': pending_count,
        'approved_count': approved_count,
        'rejected_count': rejected_count,
        'cancelled_count': cancelled_count,
        'revoked_count': revoked_count,
        'leave_conflict_request': leave_conflict_request,
        'conflict_assignments': conflict_assignments,
    }

    return render(
        request,
        'scheduler/manager_section.html',
        context
    )

def validate_manual_assignments(rows, schedule):
    """
    Validate every manual assignment before saving any of them.
    All assignments must pass validation.
    """

    errors = []
    proposed_ranges = {}
    proposed_dates = {}

    schedule_start = schedule.start_date or schedule.schedule_date
    schedule_end = schedule.end_date or schedule.schedule_date

    for row_number, row in enumerate(rows, start=1):

        crew = row['crew']
        selected_date = row['date']
        station = row['station']
        shift = row['shift']

        prefix = f'Assignment row {row_number}: '

        if crew.status != 'Available':
            errors.append(
                prefix + f'{crew.full_name} is not Available.'
            )
            continue

        if not crew.stations.filter(id=station.id).exists():
            errors.append(
                prefix + f'{crew.full_name} is not assigned to '
                f'{station.station_name}.'
            )

        if not schedule_start <= selected_date <= schedule_end:
            errors.append(
                prefix + 'The assignment date is outside the schedule range.'
            )

        if crew_has_approved_leave(crew, selected_date):
            errors.append(
                prefix + f'{crew.full_name} has approved leave on '
                f'{selected_date}.'
            )

        if has_assignment_conflict(
            crew,
            selected_date,
            shift
        ):
            errors.append(
                prefix + f'{crew.full_name} already has an overlapping shift.'
            )

        start_datetime, end_datetime = get_shift_datetime_range(
            selected_date,
            shift
        )

        # Check for overlapping rows in this same submission.
        existing_ranges = proposed_ranges.setdefault(crew.id, [])

        for old_start, old_end in existing_ranges:
            if start_datetime < old_end and end_datetime > old_start:
                errors.append(
                    prefix + f'{crew.full_name} has another overlapping '
                    f'assignment in this submission.'
                )
                break

        existing_ranges.append((start_datetime, end_datetime))

        proposed_dates.setdefault(crew.id, set()).add(selected_date)

    # Check the six-consecutive-day rule using both existing
    # assignments and all proposed assignments.
    for crew_id, dates in proposed_dates.items():

        crew = next(
            row['crew']
            for row in rows
            if row['crew'].id == crew_id
        )

        all_duty_dates = get_crew_duty_dates(crew)
        all_duty_dates.update(dates)

        streak = 0
        previous_date = None

        for selected_date in sorted(all_duty_dates):

            if (
                previous_date is not None
                and selected_date == previous_date + timedelta(days=1)
            ):
                streak += 1
            else:
                streak = 1

            if streak > 6 and selected_date in dates:
                errors.append(
                    f'{crew.full_name} would exceed six consecutive '
                    f'duty days ending on {selected_date}.'
                )

            previous_date = selected_date

    return errors

# ============================================================
# MANAGER SECTIONS
# ============================================================

@login_required
def manager_section(request, section):

    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access this Manager section.'
        )

    if section == 'crew-leave-requests':
        return manager_leave_requests(request)

    pages = {
        'staff': {
            'title': 'Crew Management',
            'description': 'Manage your registered crew members.'
        },
        'availability': {
            'title': 'Staff Availability',
            'description': 'View crew availability.'
        },
        'time-off': {
            'title': 'Time Off Requests',
            'description': 'Manage crew leave requests.'
        },
        'shift-swaps': {
            'title': 'Shift Swaps',
            'description': 'Manage shift exchange requests.'
        },
        'schedule': {
            'title': 'Staff Schedule',
            'description': 'Generate and review crew schedules.'
        },
        'rules': {
            'title': 'Scheduling Rules',
            'description': 'Manage scheduling rules.'
        },
        'reports': {
            'title': 'Manpower Reports',
            'description': 'View manpower reports.'
        },
        'settings': {
            'title': 'Settings',
            'description': 'Manage your scheduler settings.'
        },
    }

    if section not in pages:
        raise Http404('Page not found.')

    # --------------------------------------------------------
    # STAFF MANAGEMENT
    # --------------------------------------------------------

    if section == 'staff':

        selected_crew_member = None
        edit_mode = request.GET.get('edit') == '1'
        crew_member_id = request.GET.get('crew_id')

        if crew_member_id:
            selected_crew_member = get_object_or_404(
                CrewMember.objects.select_related(
                    'department'
                ).prefetch_related(
                    'stations',
                    'stations__department'
                ),
                id=crew_member_id
            )

        if request.method == 'POST':

            action = request.POST.get('action', '')

            if action == 'edit_crew':

                crew_member = get_object_or_404(
                    CrewMember,
                    id=request.POST.get('crew_member_id')
                )

                full_name = request.POST.get(
                    'full_name',
                    ''
                ).strip()

                contact_number = request.POST.get(
                    'contact_number',
                    ''
                ).strip()

                position = request.POST.get(
                    'position',
                    ''
                ).strip()

                department_id = request.POST.get(
                    'department',
                    ''
                )

                status = request.POST.get(
                    'status',
                    ''
                )

                selected_station_ids = request.POST.getlist(
                    'stations'
                )

                valid_statuses = [
                    value for value, label in CrewMember.STATUS_CHOICES
                ]

                selected_stations = Station.objects.filter(
                    id__in=selected_station_ids
                )

                department = None

                if department_id:
                    department = Department.objects.filter(
                        id=department_id
                    ).first()

                if not full_name:

                    messages.error(
                        request,
                        'Please enter the Crew Member name.'
                    )

                elif status not in valid_statuses:

                    messages.error(
                        request,
                        'Please select a valid Crew Member status.'
                    )

                elif department_id and department is None:

                    messages.error(
                        request,
                        'The selected department is invalid.'
                    )

                elif len(selected_station_ids) != selected_stations.count():

                    messages.error(
                        request,
                        'One or more selected stations are invalid.'
                    )

                else:

                    crew_member.full_name = full_name
                    crew_member.contact_number = contact_number
                    crew_member.position = position
                    crew_member.department = department
                    crew_member.status = status

                    crew_member.save()
                    crew_member.stations.set(selected_stations)

                    messages.success(
                        request,
                        f'{crew_member.full_name} information was updated successfully.'
                    )

                    return redirect(
                        f'{request.path}?crew_id={crew_member.id}'
                    )

                return redirect(
                    f'{request.path}?crew_id={crew_member.id}&edit=1'
                )

            messages.error(
                request,
                'Invalid staff update request.'
            )

            return redirect(request.path)

        pages['staff']['crew_members'] = (
            CrewMember.objects.select_related(
                'department'
            ).prefetch_related(
                'stations',
                'stations__department'
            ).order_by('full_name')
        )

        pages['staff']['stations'] = Station.objects.select_related(
            'department'
        ).order_by(
            'department__department_name',
            'station_name'
        )

        pages['staff']['departments'] = Department.objects.all().order_by(
            'department_name'
        )

        pages['staff']['status_choices'] = CrewMember.STATUS_CHOICES
        pages['staff']['selected_crew_member'] = selected_crew_member
        pages['staff']['edit_mode'] = edit_mode

        if selected_crew_member:

            pages['staff']['crew_availabilities'] = (
                Availability.objects.filter(
                    crew_member=selected_crew_member
                ).prefetch_related(
                    'preferred_shifts'
                ).order_by('day')
            )

            pages['staff']['specific_availabilities'] = (
                SpecificAvailability.objects.filter(
                    crew_member=selected_crew_member
                ).prefetch_related(
                    'preferred_shifts'
                ).order_by('availability_date')
            )

            pages['staff']['crew_assignments'] = (
                Assignment.objects.filter(
                    crew_member=selected_crew_member,
                    schedule__status='Published'
                ).select_related(
                    'schedule',
                    'station',
                    'shift'
                ).order_by(
                    '-assignment_date',
                    'time_in'
                )
            )

    # --------------------------------------------------------
    # SCHEDULE MANAGEMENT
    # --------------------------------------------------------

    if section == 'schedule':

        today = timezone.localdate()

        selected_date = parse_date(
            request.GET.get('schedule_date', '')
        ) or today

        selected_start_date = parse_date(
            request.GET.get('start_date', '')
        ) or selected_date

        selected_end_date = parse_date(
            request.GET.get('end_date', '')
        ) or selected_start_date

        if request.method == 'POST':

            action = request.POST.get('action', '')

            # GENERATE SCHEDULE

            if action == 'generate_schedule':

                start_date = parse_date(
                    request.POST.get('start_date', '')
                )

                end_date = parse_date(
                    request.POST.get('end_date', '')
                )

                if start_date is None:
                    start_date = parse_date(
                        request.POST.get('schedule_date', '')
                    )

                if end_date is None:
                    end_date = start_date

                selected_crew_ids = request.POST.getlist(
                    'crew_members'
                )

                if start_date is None or end_date is None:

                    messages.error(
                        request,
                        'Please select valid schedule dates.'
                    )

                    return redirect(request.path)

                if end_date < start_date:

                    messages.error(
                        request,
                        'The end date cannot be earlier than the start date.'
                    )

                    return redirect(request.path)

                if not selected_crew_ids:

                    messages.error(
                        request,
                        'Please select at least one crew member.'
                    )

                    return redirect(request.path)

                # Make sure every submitted ID belongs to an
                # Available crew member.
                selected_crew_count = CrewMember.objects.filter(
                    id__in=selected_crew_ids,
                    status='Available'
                ).count()

                if selected_crew_count != len(set(selected_crew_ids)):

                    messages.error(
                        request,
                        'One or more selected crew members are invalid '
                        'or are no longer Available. Please refresh the page.'
                    )

                    return redirect(request.path)

                existing_schedule = Schedule.objects.filter(
                    schedule_date=start_date
                ).first()

                if existing_schedule:

                    messages.error(
                        request,
                        'A schedule already exists with this starting date. '
                        'Please select another starting date.'
                    )

                    return redirect(
                        f'{request.path}?schedule_date={start_date}'
                    )

                try:

                    with transaction.atomic():

                        schedule, generated_count, generation_warnings = (
                            generate_automatic_schedule(
                                start_date=start_date,
                                end_date=end_date,
                                created_by=request.user,
                                selected_crew_ids=selected_crew_ids
                            )
                        )

                    if generated_count:

                        messages.success(
                            request,
                            f'Schedule generated successfully with '
                            f'{generated_count} assignment(s). '
                            f'It is not published yet.'
                        )

                    else:

                        messages.warning(
                            request,
                            'The schedule was created, but no assignments '
                            'could be generated.'
                        )

                    if generation_warnings:

                        messages.warning(
                            request,
                            f'{len(generation_warnings)} scheduling or '
                            f'coverage warning(s) were found. '
                            f'Review the schedule before publishing.'
                        )

                        # Show each warning individually so the
                        # Manager can identify the affected crew.
                        for warning in generation_warnings:
                            messages.warning(request, warning)

                except Exception as error:

                    messages.error(
                        request,
                        f'Schedule generation failed: {error}'
                    )

                    return redirect(request.path)

                return redirect(
                    f'{request.path}?schedule_date={start_date}'
                )

            # ADD MULTIPLE MANUAL ASSIGNMENTS

            elif action == 'add_manual_assignments':

                schedule = get_object_or_404(
                    Schedule,
                    id=request.POST.get('schedule_id')
                )

                return_url = (
                    f'{request.path}?schedule_date={schedule.schedule_date}'
                )

                if schedule.status not in ['Generated', 'Draft']:

                    messages.error(
                        request,
                        'Only unpublished schedules can receive assignments.'
                    )

                    return redirect(return_url)

                crew_ids = request.POST.getlist('manual_crew_member')
                date_values = request.POST.getlist('manual_assignment_date')
                station_ids = request.POST.getlist('manual_station')
                shift_ids = request.POST.getlist('manual_shift')

                reason = request.POST.get(
                    'manual_reason',
                    ''
                ).strip()

                row_count = len(crew_ids)

                if row_count == 0:

                    messages.error(
                        request,
                        'Please add at least one assignment.'
                    )

                    return redirect(return_url)

                if not (
                    len(date_values) == row_count
                    and len(station_ids) == row_count
                    and len(shift_ids) == row_count
                ):

                    messages.error(
                        request,
                        'Some assignment rows are incomplete. '
                        'Please review the form.'
                    )

                    return redirect(return_url)

                if not reason:

                    messages.error(
                        request,
                        'Please provide a reason for adding these assignments.'
                    )

                    return redirect(return_url)

                rows = []
                row_errors = []

                for index in range(row_count):

                    crew = CrewMember.objects.filter(
                        id=crew_ids[index]
                    ).first()

                    selected_date = parse_date(date_values[index])

                    station = Station.objects.filter(
                        id=station_ids[index]
                    ).first()

                    shift = Shift.objects.filter(
                        id=shift_ids[index]
                    ).first()

                    if crew is None:
                        row_errors.append(
                            f'Row {index + 1}: Invalid crew member.'
                        )
                        continue

                    if selected_date is None:
                        row_errors.append(
                            f'Row {index + 1}: Invalid assignment date.'
                        )
                        continue

                    if station is None:
                        row_errors.append(
                            f'Row {index + 1}: Invalid station.'
                        )
                        continue

                    if shift is None:
                        row_errors.append(
                            f'Row {index + 1}: Invalid shift.'
                        )
                        continue

                    rows.append({
                        'crew': crew,
                        'date': selected_date,
                        'station': station,
                        'shift': shift,
                    })

                if row_errors:

                    for error in row_errors:
                        messages.error(request, error)

                    return redirect(return_url)

                validation_errors = validate_manual_assignments(
                    rows,
                    schedule
                )

                if validation_errors:

                    for error in validation_errors:
                        messages.error(request, error)

                    return redirect(return_url)

                try:

                    with transaction.atomic():

                        locked_schedule = Schedule.objects.select_for_update().get(
                            id=schedule.id
                        )

                        if locked_schedule.status not in ['Generated', 'Draft']:
                            raise ValueError(
                                'This schedule is no longer editable.'
                            )

                        created_assignments = []

                        for row in rows:

                            start_datetime, end_datetime = (
                                get_shift_datetime_range(
                                    row['date'],
                                    row['shift']
                                )
                            )

                            assignment = Assignment.objects.create(
                                schedule=locked_schedule,
                                crew_member=row['crew'],
                                station=row['station'],
                                shift=row['shift'],
                                assignment_date=row['date'],
                                time_in=row['shift'].start_time,
                                time_out=row['shift'].end_time,
                                total_hours=calculate_total_hours(
                                    start_datetime,
                                    end_datetime
                                ),
                                is_locked=False
                            )

                            created_assignments.append(assignment)

                        create_schedule_audit(
                            locked_schedule,
                            'Assignment Added',
                            (
                                f'Manager manually added '
                                f'{len(created_assignments)} assignment(s). '
                                f'Reason: {reason}'
                            ),
                            request.user
                        )

                    messages.success(
                        request,
                        f'{len(created_assignments)} manual assignment(s) '
                        f'were added successfully.'
                    )

                except Exception as error:

                    messages.error(
                        request,
                        f'Assignments could not be saved: {error}'
                    )

                return redirect(return_url)

            # EDIT GENERATED ASSIGNMENT

            elif action == 'edit_assignment':

                assignment = get_object_or_404(
                    Assignment.objects.select_related(
                        'schedule',
                        'crew_member',
                        'station',
                        'shift'
                    ),
                    id=request.POST.get('assignment_id')
                )

                schedule = assignment.schedule
                assignment_date = get_assignment_date(assignment)

                return_url = (
                    f'{request.path}?schedule_date={schedule.schedule_date}'
                    f'&edit_assignment={assignment.id}'
                )

                if schedule.status not in ['Generated', 'Draft']:

                    messages.error(
                        request,
                        'Only unpublished schedules can be edited.'
                    )

                    return redirect(return_url)

                if assignment.is_locked:

                    messages.error(
                        request,
                        'This assignment is locked and cannot be edited.'
                    )

                    return redirect(return_url)

                replacement_crew_member = get_object_or_404(
                    CrewMember,
                    id=request.POST.get('crew_member')
                )

                replacement_station = get_object_or_404(
                    Station,
                    id=request.POST.get('station')
                )

                replacement_shift = get_object_or_404(
                    Shift,
                    id=request.POST.get('shift')
                )

                reason = request.POST.get(
                    'reason',
                    ''
                ).strip()

                if not reason:

                    messages.error(
                        request,
                        'Please provide a reason for the shift change.'
                    )

                    return redirect(return_url)

                if replacement_crew_member.status != 'Available':

                    messages.error(
                        request,
                        'The selected crew member is not available.'
                    )

                    return redirect(return_url)

                if not replacement_crew_member.stations.filter(
                    id=replacement_station.id
                ).exists():

                    messages.error(
                        request,
                        'The selected crew member is not assigned to that station.'
                    )

                    return redirect(return_url)

                if crew_has_approved_leave(
                    replacement_crew_member,
                    assignment_date
                ):

                    messages.error(
                        request,
                        'The selected crew member has approved leave on this date.'
                    )

                    return redirect(return_url)

                if would_exceed_six_consecutive_days(
                    replacement_crew_member,
                    assignment_date
                ) and replacement_crew_member.id != assignment.crew_member_id:

                    messages.error(
                        request,
                        'This assignment would exceed the six-consecutive-day limit.'
                    )

                    return redirect(return_url)

                if has_assignment_conflict(
                    replacement_crew_member,
                    assignment_date,
                    replacement_shift,
                    assignment
                ):

                    messages.error(
                        request,
                        'The selected crew member already has an overlapping assignment.'
                    )

                    return redirect(return_url)

                try:

                    with transaction.atomic():

                        assignment = Assignment.objects.select_for_update().get(
                            id=assignment.id
                        )

                        if assignment.schedule.status not in ['Generated', 'Draft']:

                            messages.error(
                                request,
                                'This schedule is no longer editable.'
                            )

                            return redirect(return_url)

                        old_crew_member = assignment.crew_member
                        old_station = assignment.station
                        old_shift = assignment.shift

                        start_datetime, end_datetime = get_shift_datetime_range(
                            assignment_date,
                            replacement_shift
                        )

                        assignment.crew_member = replacement_crew_member
                        assignment.station = replacement_station
                        assignment.shift = replacement_shift
                        assignment.time_in = replacement_shift.start_time
                        assignment.time_out = replacement_shift.end_time
                        assignment.total_hours = calculate_total_hours(
                            start_datetime,
                            end_datetime
                        )

                        assignment.save()

                        ShiftSwapLog.objects.create(
                            assignment=assignment,
                            previous_crew_member=old_crew_member,
                            new_crew_member=replacement_crew_member,
                            previous_station=old_station,
                            new_station=replacement_station,
                            previous_shift=old_shift,
                            new_shift=replacement_shift,
                            reason=reason,
                            changed_by=request.user
                        )

                        create_schedule_audit(
                            schedule,
                            'Assignment Updated',
                            (
                                f'Assignment updated for {assignment_date}. '
                                f'Reason: {reason}'
                            ),
                            request.user
                        )

                    messages.success(
                        request,
                        'The assignment was updated successfully.'
                    )

                except Exception as error:

                    messages.error(
                        request,
                        f'The assignment could not be updated: {error}'
                    )

                return redirect(
                    f'{request.path}?schedule_date={schedule.schedule_date}'
                )

            # LOCK OR UNLOCK ASSIGNMENT

            elif action == 'toggle_assignment_lock':

                assignment = get_object_or_404(
                    Assignment.objects.select_related('schedule'),
                    id=request.POST.get('assignment_id')
                )

                if assignment.schedule.status not in ['Generated', 'Draft']:

                    messages.error(
                        request,
                        'Only unpublished assignments can be locked or unlocked.'
                    )

                else:

                    assignment.is_locked = not assignment.is_locked
                    assignment.save(update_fields=['is_locked'])

                    create_schedule_audit(
                        assignment.schedule,
                        'Assignment Updated',
                        (
                            f'Assignment {assignment.id} '
                            f'{"locked" if assignment.is_locked else "unlocked"}.'
                        ),
                        request.user
                    )

                    messages.success(
                        request,
                        'Assignment lock status updated.'
                    )

                return redirect(
                    f'{request.path}?schedule_date={assignment.schedule.schedule_date}'
                )

            # PUBLISH SCHEDULE

            elif action == 'publish_schedule':

                schedule = get_object_or_404(
                    Schedule,
                    id=request.POST.get('schedule_id')
                )

                if schedule.status not in ['Generated', 'Draft']:

                    messages.error(
                        request,
                        'This schedule cannot be published.'
                    )

                elif not Assignment.objects.filter(
                    schedule=schedule
                ).exists():

                    messages.error(
                        request,
                        'You cannot publish an empty schedule.'
                    )

                else:

                    warnings = get_schedule_warnings(schedule)

                    if warnings:

                        messages.error(
                            request,
                            (
                                f'This schedule has {len(warnings)} '
                                f'scheduling or coverage warning(s). '
                                f'Please correct them before publishing.'
                            )
                        )

                    else:

                        schedule.status = 'Published'
                        schedule.save(update_fields=['status'])

                        create_schedule_audit(
                            schedule,
                            'Published',
                            'Schedule published by Manager.',
                            request.user
                        )

                        messages.success(
                            request,
                            'Schedule published successfully. '
                            'Crew Members can now view their assignments.'
                        )

                return redirect(
                    f'{request.path}?schedule_date={schedule.schedule_date}'
                )

            else:

                messages.error(
                    request,
                    'Invalid schedule action.'
                )

                return redirect(request.path)

        # ----------------------------------------------------
        # SCHEDULE PAGE DATA
        # ----------------------------------------------------

        selected_day = selected_date.strftime('%A')

        weekly_availability_records = (
            Availability.objects.filter(
                day=selected_day
            ).select_related(
                'crew_member',
                'crew_member__department'
            ).prefetch_related(
                'preferred_shifts'
            ).order_by(
                'crew_member__full_name'
            )
        )

        specific_availability_records = (
            SpecificAvailability.objects.filter(
                availability_date=selected_date
            ).select_related(
                'crew_member',
                'crew_member__department'
            ).prefetch_related(
                'preferred_shifts'
            ).order_by(
                'crew_member__full_name'
            )
        )

        selected_schedule = Schedule.objects.filter(
            schedule_date=selected_date
        ).first()

        if selected_schedule is None:

            selected_schedule = Schedule.objects.filter(
                start_date__lte=selected_date,
                end_date__gte=selected_date
            ).first()

        generated_assignments = Assignment.objects.none()
        selected_assignment = None
        schedule_warnings = []

        if selected_schedule:

            generated_assignments = (
                Assignment.objects.filter(
                    schedule=selected_schedule
                ).select_related(
                    'crew_member',
                    'station',
                    'station__department',
                    'shift'
                ).order_by(
                    'assignment_date',
                    'shift__start_time',
                    'station__station_name',
                    'crew_member__full_name'
                )
            )

            schedule_warnings = get_schedule_warnings(
                selected_schedule
            )

            edit_assignment_id = request.GET.get(
                'edit_assignment'
            )

            if (
                edit_assignment_id
                and selected_schedule.status in ['Generated', 'Draft']
            ):

                selected_assignment = get_object_or_404(
                    Assignment.objects.select_related(
                        'schedule',
                        'crew_member',
                        'station',
                        'shift'
                    ),
                    id=edit_assignment_id,
                    schedule=selected_schedule
                )

        swap_crew_members = CrewMember.objects.filter(
            status='Available'
        ).order_by('full_name')

        if selected_assignment:

            swap_crew_members = CrewMember.objects.filter(
                Q(status='Available')
                | Q(id=selected_assignment.crew_member_id)
            ).order_by('full_name')

        swap_stations = Station.objects.select_related(
            'department'
        ).order_by(
            'department__department_name',
            'station_name'
        )

        swap_shifts = Shift.objects.all().order_by(
            'start_time',
            'id'
        )

        swap_history = ShiftSwapLog.objects.none()

        if selected_schedule:

            swap_history = ShiftSwapLog.objects.filter(
                assignment__schedule=selected_schedule
            ).select_related(
                'assignment',
                'previous_crew_member',
                'new_crew_member',
                'previous_station',
                'new_station',
                'previous_shift',
                'new_shift',
                'changed_by'
            ).order_by('-changed_at')

        # Crew choices displayed in the generator form.
        available_crew_members = CrewMember.objects.filter(
            status='Available'
        ).prefetch_related(
            'stations'
        ).order_by(
            'full_name'
        )

        pages['schedule'].update({
            'today': today,
            'selected_date': selected_date,
            'selected_day': selected_day,
            'selected_start_date': selected_start_date,
            'selected_end_date': selected_end_date,
            'weekly_availability_records': weekly_availability_records,
            'specific_availability_records': specific_availability_records,
            'selected_schedule': selected_schedule,
            'generated_assignments': generated_assignments,
            'selected_assignment': selected_assignment,
            'swap_crew_members': swap_crew_members,
            'swap_stations': swap_stations,
            'swap_shifts': swap_shifts,
            'swap_history': swap_history,
            'schedule_warnings': schedule_warnings,
            'available_crew_members': available_crew_members,
            'coverage_requirements': CoverageRequirement.objects.filter(
                is_active=True
            ).select_related('station', 'shift'),
        })

    return render(
        request,
        'scheduler/manager_section.html',
        pages[section]
    )


# ============================================================
# CREW DASHBOARD
# ============================================================

@login_required
def crew_dashboard(request):

    if not is_crew_member(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access the Crew Dashboard.'
        )

    try:

        crew_member = CrewMember.objects.select_related(
            'department'
        ).get(user=request.user)

    except CrewMember.DoesNotExist:

        return HttpResponseForbidden(
            'Your account is not connected to a crew member record.'
        )

    today = timezone.localdate()

    assignments = Assignment.objects.filter(
        crew_member=crew_member,
        schedule__status='Published',
        assignment_date__gte=today
    ).select_related(
        'schedule',
        'station',
        'station__department',
        'shift'
    ).order_by(
        'assignment_date',
        'time_in'
    )

    upcoming_shifts = assignments.count()

    leave_requests = LeaveRequest.objects.filter(
        crew_member=crew_member
    ).order_by('-start_date')

    pending_leave_requests = leave_requests.filter(
        status='Pending'
    ).count()

    attendance_records = Attendance.objects.filter(
        assignment__crew_member=crew_member
    ).select_related(
        'assignment',
        'assignment__schedule',
        'assignment__shift',
        'assignment__station'
    ).order_by('-assignment__assignment_date')[:5]

    context = {
        'crew_member': crew_member,
        'assignments': assignments,
        'upcoming_shifts': upcoming_shifts,
        'leave_requests': leave_requests[:5],
        'pending_leave_requests': pending_leave_requests,
        'attendance_records': attendance_records,
        'today': today,
    }

    return render(
        request,
        'scheduler/crew_dashboard.html',
        context
    )


# ============================================================
# CREW AVAILABILITY
# ============================================================

@login_required
def my_availability(request):

    if not is_crew_member(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access this page.'
        )

    try:

        crew_member = CrewMember.objects.select_related(
            'department'
        ).get(user=request.user)

    except CrewMember.DoesNotExist:

        return HttpResponseForbidden(
            'Crew member record not found.'
        )

    if request.method == 'POST':

        action = request.POST.get('action', '')

        selected_shift_ids = request.POST.getlist(
            'preferred_shifts'
        )

        valid_shifts = Shift.objects.filter(
            id__in=selected_shift_ids
        )

        if action == 'add_specific':

            availability_date = parse_date(
                request.POST.get('availability_date', '')
            )

            if availability_date is None:

                messages.error(
                    request,
                    'Please select a valid date.'
                )

            elif not valid_shifts.exists():

                messages.error(
                    request,
                    'Please select at least one preferred shift.'
                )

            else:

                availability = SpecificAvailability.objects.create(
                    crew_member=crew_member,
                    availability_date=availability_date
                )

                availability.preferred_shifts.set(valid_shifts)

                messages.success(
                    request,
                    'Your date availability was submitted successfully.'
                )

            return redirect('scheduler:my_availability')

        elif action == 'edit_specific':

            availability = get_object_or_404(
                SpecificAvailability,
                id=request.POST.get('availability_id'),
                crew_member=crew_member
            )

            availability_date = parse_date(
                request.POST.get('availability_date', '')
            )

            if availability_date is None:

                messages.error(
                    request,
                    'Please select a valid date.'
                )

            elif not valid_shifts.exists():

                messages.error(
                    request,
                    'Please select at least one preferred shift.'
                )

            else:

                availability.availability_date = availability_date
                availability.save()
                availability.preferred_shifts.set(valid_shifts)

                messages.success(
                    request,
                    'Your date availability was updated successfully.'
                )

            return redirect('scheduler:my_availability')

        elif action == 'delete_specific':

            availability = get_object_or_404(
                SpecificAvailability,
                id=request.POST.get('availability_id'),
                crew_member=crew_member
            )

            availability.delete()

            messages.success(
                request,
                'Your date availability was deleted successfully.'
            )

            return redirect('scheduler:my_availability')

        messages.error(
            request,
            'Invalid availability action.'
        )

        return redirect('scheduler:my_availability')

    specific_availability = SpecificAvailability.objects.filter(
        crew_member=crew_member
    ).prefetch_related(
        'preferred_shifts'
    ).order_by('availability_date')

    shift_options = Shift.objects.all().order_by(
        'start_time',
        'id'
    )

    edit_specific_id = request.GET.get('edit_specific')
    edit_specific = None

    if edit_specific_id:

        edit_specific = get_object_or_404(
            SpecificAvailability.objects.prefetch_related(
                'preferred_shifts'
            ),
            id=edit_specific_id,
            crew_member=crew_member
        )

    context = {
        'crew_member': crew_member,
        'title': 'My Availability',
        'description': (
            'Select the dates and shifts when you prefer to work.'
        ),
        'section': 'availability',
        'specific_availability': specific_availability,
        'edit_specific': edit_specific,
        'shift_options': shift_options,
    }

    return render(
        request,
        'scheduler/crew_section.html',
        context
    )


# ============================================================
# CREW SECTIONS
# ============================================================

@login_required
def crew_section(request, section):

    if not is_crew_member(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access this Crew section.'
        )

    try:

        crew_member = CrewMember.objects.select_related(
            'department'
        ).get(user=request.user)

    except CrewMember.DoesNotExist:

        return HttpResponseForbidden(
            'Crew member record not found.'
        )

    today = timezone.localdate()

    assignments = Assignment.objects.filter(
        crew_member=crew_member,
        schedule__status='Published'
    ).select_related(
        'schedule',
        'station',
        'station__department',
        'shift'
    )

    schedule_history = request.GET.get('history') == '1'

    if section == 'schedule':

        if schedule_history:

            assignments = assignments.filter(
                assignment_date__lt=today
            ).order_by(
                '-assignment_date',
                'time_in'
            )

        else:

            assignments = assignments.filter(
                assignment_date__gte=today
            ).order_by(
                'assignment_date',
                'time_in'
            )

    else:

        assignments = assignments.order_by(
            '-assignment_date',
            'time_in'
        )

    pages = {
        'schedule': {
            'title': (
                'Schedule History'
                if schedule_history
                else 'My Schedule'
            ),
            'description': (
                'View your past published work assignments.'
                if schedule_history
                else 'View your schedules for today and upcoming days.'
            ),
            'assignments': assignments,
            'schedule_history': schedule_history,
            'today': today,
        },

        'department': {
            'title': 'My Department',
            'description': 'View your assigned department.',
        },

        'station': {
            'title': 'My Station',
            'description': 'View your assigned stations.',
            'stations': crew_member.stations.select_related(
                'department'
            ).order_by(
                'department__department_name',
                'station_name'
            ),
        },

        'leave': {
            'title': 'Leave Requests',
            'description': 'View and manage your leave requests.',
            'leave_requests': LeaveRequest.objects.filter(
                crew_member=crew_member
            ).prefetch_related(
                'history',
                'history__changed_by'
            ).order_by('-start_date'),
        },

        'attendance': {
            'title': 'My Attendance',
            'description': 'View your attendance records.',
            'attendance_records': Attendance.objects.filter(
                assignment__crew_member=crew_member
            ).select_related(
                'assignment',
                'assignment__schedule',
                'assignment__shift'
            ).order_by(
                '-assignment__assignment_date'
            ),
        },
    }

    if section not in pages:
        raise Http404('Page not found.')

    # CREW LEAVE REQUEST ACTIONS

    if section == 'leave' and request.method == 'POST':

        action = request.POST.get('action', '')

        if action == 'submit_leave_request':

            start_date = parse_date(
                request.POST.get('start_date', '')
            )

            end_date = parse_date(
                request.POST.get('end_date', '')
            )

            leave_type = request.POST.get(
                'leave_type',
                ''
            ).strip()

            reason = request.POST.get(
                'reason',
                ''
            ).strip()

            valid_leave_types = [
                value for value, label in get_leave_type_choices()
            ]

            if start_date is None or end_date is None:

                messages.error(
                    request,
                    'Please select valid start and end dates.'
                )

            elif start_date < today:

                messages.error(
                    request,
                    'You cannot submit a leave request for a past date.'
                )

            elif end_date < start_date:

                messages.error(
                    request,
                    'The end date cannot be earlier than the start date.'
                )

            elif leave_type not in valid_leave_types:

                messages.error(
                    request,
                    'Please select a valid leave type.'
                )

            elif not reason:

                messages.error(
                    request,
                    'Please enter the reason for your leave request.'
                )

            elif len(reason) > 300:

                messages.error(
                    request,
                    'The reason cannot exceed 300 characters.'
                )

            else:

                overlapping_request = LeaveRequest.objects.filter(
                    crew_member=crew_member,
                    status__in=['Pending', 'Approved'],
                    start_date__lte=end_date,
                    end_date__gte=start_date
                ).exists()

                if overlapping_request:

                    messages.error(
                        request,
                        'You already have a pending or approved leave '
                        'request that overlaps these dates.'
                    )

                else:

                    with transaction.atomic():

                        leave_request = LeaveRequest.objects.create(
                            crew_member=crew_member,
                            leave_type=leave_type,
                            start_date=start_date,
                            end_date=end_date,
                            reason=reason,
                            status='Pending'
                        )

                        create_leave_history(
                            leave_request,
                            '',
                            'Pending',
                            request.user,
                            'Leave request submitted.'
                        )

                    messages.success(
                        request,
                        'Your leave request has been submitted to the Manager.'
                    )

        elif action == 'cancel_leave_request':

            leave_request = get_object_or_404(
                LeaveRequest,
                id=request.POST.get('leave_request_id'),
                crew_member=crew_member
            )

            with transaction.atomic():

                leave_request = LeaveRequest.objects.select_for_update().get(
                    id=leave_request.id,
                    crew_member=crew_member
                )

                if leave_request.status != 'Pending':

                    messages.error(
                        request,
                        'Only pending leave requests can be cancelled.'
                    )

                else:

                    previous_status = leave_request.status
                    leave_request.status = 'Cancelled'

                    leave_request.save(
                        update_fields=['status']
                    )

                    create_leave_history(
                        leave_request,
                        previous_status,
                        'Cancelled',
                        request.user,
                        'Cancelled by the Crew Member.'
                    )

                    messages.success(
                        request,
                        'Your leave request has been cancelled.'
                    )

        else:

            messages.error(
                request,
                'Invalid leave request action.'
            )

        return redirect(request.path)

    if section == 'leave':

        pages['leave']['leave_requests'] = (
            LeaveRequest.objects.filter(
                crew_member=crew_member
            ).prefetch_related(
                'history',
                'history__changed_by'
            ).order_by('-submitted_at')
        )

        pages['leave']['leave_type_choices'] = get_leave_type_choices()
        pages['leave']['today'] = today

    context = {
        'crew_member': crew_member,
    }

    context.update(pages[section])

    return render(
        request,
        'scheduler/crew_section.html',
        context
    )


# ============================================================
# MANAGER SHIFT MANAGEMENT
# ============================================================

@login_required
def manager_shifts(request):

    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'Only approved Managers can manage shifts.'
        )

    if request.method == 'POST':

        shift = get_object_or_404(
            Shift,
            id=request.POST.get('shift_id')
        )

        shift_name = request.POST.get(
            'shift_name',
            ''
        ).strip()

        start_time = parse_time(
            request.POST.get('start_time', '')
        )

        end_time = parse_time(
            request.POST.get('end_time', '')
        )

        valid_shift_names = [
            value for value, label in Shift.SHIFT_CHOICES
        ]

        if shift_name not in valid_shift_names:

            messages.error(
                request,
                'Please select a valid shift name.'
            )

        elif start_time is None or end_time is None:

            messages.error(
                request,
                'Please enter valid start and end times.'
            )

        elif start_time == end_time:

            messages.error(
                request,
                'Start time and end time cannot be the same.'
            )

        else:

            shift.shift_name = shift_name
            shift.start_time = start_time
            shift.end_time = end_time
            shift.save()

            messages.success(
                request,
                f'{shift_name} updated successfully.'
            )

        return redirect('scheduler:manager_shifts')

    shifts = Shift.objects.all().order_by(
        'start_time',
        'id'
    )

    context = {
        'title': 'Shift Management',
        'description': 'View and edit crew shift schedules.',
        'shifts': shifts,
        'shift_choices': Shift.SHIFT_CHOICES,
    }

    return render(
        request,
        'scheduler/manager_shifts.html',
        context
    )