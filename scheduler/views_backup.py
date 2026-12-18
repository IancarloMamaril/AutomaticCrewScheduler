
from django.db import models, transaction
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
    ShiftSwapLog
)


# ==========================================
# ROLE CHECKING FUNCTIONS
# ==========================================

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


# ==========================================
# REDIRECT USER TO CORRECT DASHBOARD
# ==========================================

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


# ==========================================
# SCHEDULE VALIDATION HELPERS
# ==========================================

def get_available_shift_ids(crew_member, selected_date):
    """
    Specific date availability overrides weekly availability.
    """

    specific_records = SpecificAvailability.objects.filter(
        crew_member=crew_member,
        availability_date=selected_date
    )

    if specific_records.exists():
        return set(
            Shift.objects.filter(
                specific_availabilities__in=specific_records
            ).values_list('id', flat=True).distinct()
        )

    day_name = selected_date.strftime('%A')

    weekly_records = Availability.objects.filter(
        crew_member=crew_member,
        day=day_name
    )

    return set(
        Shift.objects.filter(
            weekly_availabilities__in=weekly_records
        ).values_list('id', flat=True).distinct()
    )


def assignment_datetime_range(assignment):
    """
    Convert an assignment into a start and end datetime.
    Supports overnight assignments.
    """

    assignment_date = assignment.schedule.schedule_date

    start_datetime = datetime.combine(
        assignment_date,
        assignment.time_in
    )

    end_datetime = datetime.combine(
        assignment_date,
        assignment.time_out
    )

    if end_datetime <= start_datetime:
        end_datetime += timedelta(days=1)

    return start_datetime, end_datetime


def has_assignment_conflict(
    crew_member,
    selected_date,
    selected_shift,
    current_assignment
):
    """
    Check whether a crew member already has an overlapping assignment.
    """

    new_start = datetime.combine(
        selected_date,
        selected_shift.start_time
    )

    new_end = datetime.combine(
        selected_date,
        selected_shift.end_time
    )

    if new_end <= new_start:
        new_end += timedelta(days=1)

    existing_assignments = Assignment.objects.filter(
        crew_member=crew_member
    ).exclude(
        id=current_assignment.id
    ).select_related(
        'schedule'
    )

    for existing in existing_assignments:
        old_start, old_end = assignment_datetime_range(existing)

        if new_start < old_end and new_end > old_start:
            return True

    return False


# ==========================================
# LEAVE REQUEST HELPERS
# ==========================================

def get_leave_type_choices():
    """
    Read leave types directly from the LeaveRequest model.
    """

    field = LeaveRequest._meta.get_field('leave_type')

    return field.choices


def get_leave_status_choices():
    """
    Read available leave statuses from the model.
    """

    field = LeaveRequest._meta.get_field('status')

    return field.choices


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
    """
    Record every leave request status change.
    """

    LeaveRequestHistory.objects.create(
        leave_request=leave_request,
        previous_status=previous_status or '',
        new_status=new_status,
        comment=comment or '',
        changed_by=changed_by
    )


def get_leave_assignment_conflicts(leave_request):
    """
    Find existing assignments during the requested leave period.

    This checks existing assignments only. It does not assume
    a minimum staffing requirement.
    """

    return Assignment.objects.filter(
        crew_member=leave_request.crew_member,
        schedule__schedule_date__gte=leave_request.start_date,
        schedule__schedule_date__lte=leave_request.end_date
    ).select_related(
        'schedule',
        'station',
        'shift'
    ).order_by(
        'schedule__schedule_date',
        'time_in'
    )


def leave_request_redirect(request):
    return redirect(
        f'{request.path}?status={request.POST.get("status_filter", "All")}'
    )


# ==========================================
# HOME PAGE
# ==========================================

def home(request):
    return render(request, 'scheduler/home.html')


# ==========================================
# USER REGISTRATION
# ==========================================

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


# ==========================================
# USER LOGIN
# ==========================================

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


# ==========================================
# USER LOGOUT
# ==========================================

@login_required
def user_logout(request):
    if request.method != 'POST':
        return HttpResponseForbidden(
            'Logout must use POST.'
        )

    logout(request)

    return redirect('scheduler:user_login')


# ==========================================
# ADMIN ACCESS
# ==========================================

@login_required
def admin_dashboard(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden(
            'Only the Administrator can access this page.'
        )

    return redirect('/admin/')


# ==========================================
# AUTOMATIC SCHEDULE GENERATION
# ==========================================

def generate_automatic_schedule(selected_date):

    day_name = selected_date.strftime('%A')

    crew_members = CrewMember.objects.filter(
        status='Available'
    ).prefetch_related(
        'stations',
        'stations__department'
    ).order_by(
        'full_name'
    )

    approved_leave_ids = LeaveRequest.objects.filter(
        status='Approved',
        start_date__lte=selected_date,
        end_date__gte=selected_date
    ).values_list(
        'crew_member_id',
        flat=True
    )

    shifts = list(
        Shift.objects.all().order_by(
            'start_time',
            'id'
        )
    )

    schedule = Schedule.objects.create(
        schedule_date=selected_date,
        status='Generated'
    )

    shift_loads = {
        shift.id: 0
        for shift in shifts
    }

    station_loads = {}

    generated_count = 0

    for crew_member in crew_members:

        if crew_member.id in approved_leave_ids:
            continue

        assigned_stations = list(
            crew_member.stations.select_related(
                'department'
            ).order_by(
                'department__department_name',
                'station_name'
            )
        )

        if not assigned_stations:
            continue

        specific_records = list(
            SpecificAvailability.objects.filter(
                crew_member=crew_member,
                availability_date=selected_date
            ).prefetch_related(
                'preferred_shifts'
            )
        )

        preferred_shift_ids = set()

        if specific_records:
            for record in specific_records:
                preferred_shift_ids.update(
                    record.preferred_shifts.values_list(
                        'id',
                        flat=True
                    )
                )

        else:
            weekly_records = Availability.objects.filter(
                crew_member=crew_member,
                day=day_name
            ).prefetch_related(
                'preferred_shifts'
            )

            for record in weekly_records:
                preferred_shift_ids.update(
                    record.preferred_shifts.values_list(
                        'id',
                        flat=True
                    )
                )

        if not preferred_shift_ids:
            continue

        eligible_shifts = [
            shift for shift in shifts
            if shift.id in preferred_shift_ids
        ]

        if not eligible_shifts:
            continue

        selected_shift = min(
            eligible_shifts,
            key=lambda shift: (
                shift_loads[shift.id],
                shift.start_time,
                shift.id
            )
        )

        for station in assigned_stations:
            if station.id not in station_loads:
                station_loads[station.id] = 0

        selected_station = min(
            assigned_stations,
            key=lambda station: (
                station_loads[station.id],
                station.station_name
            )
        )

        start_datetime = datetime.combine(
            selected_date,
            selected_shift.start_time
        )

        end_datetime = datetime.combine(
            selected_date,
            selected_shift.end_time
        )

        if end_datetime <= start_datetime:
            end_datetime += timedelta(days=1)

        duration = end_datetime - start_datetime

        total_hours = Decimal(
            str(duration.total_seconds() / 3600)
        ).quantize(
            Decimal('0.01')
        )

        Assignment.objects.create(
            schedule=schedule,
            crew_member=crew_member,
            station=selected_station,
            shift=selected_shift,
            time_in=selected_shift.start_time,
            time_out=selected_shift.end_time,
            total_hours=total_hours
        )

        shift_loads[selected_shift.id] += 1
        station_loads[selected_station.id] += 1

        generated_count += 1

    return schedule, generated_count


# ==========================================
# MANAGER DASHBOARD
# ==========================================

@login_required
def manager_dashboard(request):
    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access the Manager Dashboard.'
        )

    today = timezone.localdate()
    today_name = today.strftime('%A')

    total_staff = CrewMember.objects.count()

    available_today = Availability.objects.filter(
        day=today_name,
        crew_member__status='Available'
    ).values(
        'crew_member_id'
    ).distinct().count()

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


# ==========================================
# MANAGER LEAVE REQUEST MANAGEMENT
# ==========================================

def manager_leave_requests(request):
    """
    Handle manager approval, rejection, and revocation.
    Any approved Manager can manage all crew leave requests.
    """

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

        # ==================================
        # APPROVE LEAVE REQUEST
        # ==================================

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

            if conflicts.exists() and not confirm_conflicts:
                messages.warning(
                    request,
                    'This crew member already has schedule assignments '
                    'during the requested leave period. Review the conflicts '
                    'before confirming approval.'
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
                    leave_request=locked_request,
                    previous_status=previous_status,
                    new_status='Approved',
                    changed_by=request.user,
                    comment=manager_comment
                )

            messages.success(
                request,
                'Leave request approved successfully.'
            )

            return redirect(request.path)

        # ==================================
        # REJECT LEAVE REQUEST
        # ==================================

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
                    leave_request=locked_request,
                    previous_status=previous_status,
                    new_status='Rejected',
                    changed_by=request.user,
                    comment=manager_comment
                )

            messages.success(
                request,
                'Leave request rejected.'
            )

            return redirect(request.path)

        # ==================================
        # REVOKE APPROVED LEAVE
        # ==================================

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
                    'Revocation is not available yet. '
                    'Please add Revoked to LeaveRequest status choices '
                    'and run the database migration.'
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
                    leave_request=locked_request,
                    previous_status=previous_status,
                    new_status='Revoked',
                    changed_by=request.user,
                    comment=manager_comment
                )

            messages.success(
                request,
                'Approved leave was revoked successfully.'
            )

            return redirect(request.path)

        else:
            messages.error(
                request,
                'Invalid leave request action.'
            )

            return redirect(request.path)

    # ======================================
    # MANAGER LEAVE REQUEST FILTERS
    # ======================================

    leave_requests = LeaveRequest.objects.select_related(
        'crew_member',
        'crew_member__department',
        'decided_by'
    ).prefetch_related(
        'history',
        'history__changed_by'
    )

    selected_status = request.GET.get(
        'status',
        'All'
    )

    selected_crew = request.GET.get(
        'crew',
        ''
    )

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

    # Pending requests appear first.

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

    # ======================================
    # CONFLICT WARNING INFORMATION
    # ======================================

    leave_conflict_request = None
    conflict_assignments = Assignment.objects.none()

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
        'description': 'Review and manage leave requests submitted by all Crew Members.',

        'leave_requests': leave_requests,

        'crew_members': CrewMember.objects.all().order_by(
            'full_name'
        ),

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


# ==========================================
# MANAGER SEPARATE PAGES
# ==========================================

@login_required
def manager_section(request, section):

    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'You are not allowed to access this Manager section.'
        )

    # Separate leave-request page.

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

    # ======================================
    # STAFF MANAGEMENT
    # ======================================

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

            else:
                messages.error(
                    request,
                    'Invalid staff update request.'
                )

                if request.POST.get('crew_member_id'):
                    return redirect(
                        f'{request.path}?crew_id={request.POST.get("crew_member_id")}'
                    )

                return redirect(request.path)

        pages['staff']['crew_members'] = (
            CrewMember.objects.select_related(
                'department'
            ).prefetch_related(
                'stations',
                'stations__department'
            ).order_by(
                'full_name'
            )
        )

        pages['staff']['stations'] = (
            Station.objects.select_related(
                'department'
            ).order_by(
                'department__department_name',
                'station_name'
            )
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
                ).order_by(
                    'day'
                )
            )

            pages['staff']['specific_availabilities'] = (
                SpecificAvailability.objects.filter(
                    crew_member=selected_crew_member
                ).prefetch_related(
                    'preferred_shifts'
                ).order_by(
                    'availability_date'
                )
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
                    '-schedule__schedule_date',
                    'time_in'
                )
            )

    # ======================================
    # MANAGER SCHEDULE
    # ======================================

    if section == 'schedule':

        today = timezone.localdate()

        selected_date = parse_date(
            request.GET.get('schedule_date', '')
        ) or today

        if request.method == 'POST':

            action = request.POST.get('action', '')

            # ==================================
            # GENERATE SCHEDULE
            # ==================================

            if action == 'generate_schedule':

                selected_date = parse_date(
                    request.POST.get('schedule_date', '')
                )

                if selected_date is None:

                    messages.error(
                        request,
                        'Please select a valid schedule date.'
                    )

                    return redirect(request.path)

                existing_schedule = Schedule.objects.filter(
                    schedule_date=selected_date
                ).first()

                if existing_schedule:

                    messages.error(
                        request,
                        'A schedule already exists for this date. '
                        'Please select another date.'
                    )

                    return redirect(
                        f'{request.path}?schedule_date={selected_date}'
                    )

                schedule, generated_count = generate_automatic_schedule(
                    selected_date
                )

                if generated_count > 0:

                    messages.success(
                        request,
                        f'Schedule successfully created with '
                        f'{generated_count} crew assignment(s).'
                    )

                else:

                    messages.warning(
                        request,
                        'The schedule was created, but no eligible '
                        'crew members were found for this date.'
                    )

                return redirect(
                    f'{request.path}?schedule_date={selected_date}'
                )

            # ==================================
            # EDIT GENERATED ASSIGNMENT
            # ==================================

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

                return_url = (
                    f'{request.path}?schedule_date={schedule.schedule_date}'
                    f'&edit_assignment={assignment.id}'
                )

                if schedule.status != 'Generated':

                    messages.error(
                        request,
                        'Only generated schedules can be edited.'
                    )

                    return redirect(
                        f'{request.path}?schedule_date={schedule.schedule_date}'
                    )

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
                        'Please provide a valid reason for the shift change.'
                    )

                    return redirect(return_url)

                if (
                    replacement_crew_member.status != 'Available'
                    and replacement_crew_member.id != assignment.crew_member_id
                ):

                    messages.error(
                        request,
                        'The selected replacement crew member is not available.'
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

                on_approved_leave = LeaveRequest.objects.filter(
                    crew_member=replacement_crew_member,
                    status='Approved',
                    start_date__lte=schedule.schedule_date,
                    end_date__gte=schedule.schedule_date
                ).exists()

                if on_approved_leave:

                    messages.error(
                        request,
                        'The selected crew member has approved leave on this date.'
                    )

                    return redirect(return_url)

                available_shift_ids = get_available_shift_ids(
                    replacement_crew_member,
                    schedule.schedule_date
                )

                if replacement_shift.id not in available_shift_ids:

                    messages.error(
                        request,
                        'The selected crew member is not available for that shift '
                        'on this date.'
                    )

                    return redirect(return_url)

                if has_assignment_conflict(
                    replacement_crew_member,
                    schedule.schedule_date,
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

                        if assignment.schedule.status != 'Generated':
                            messages.error(
                                request,
                                'This schedule is no longer editable.'
                            )

                            return redirect(
                                f'{request.path}?schedule_date={schedule.schedule_date}'
                            )

                        old_crew_member = assignment.crew_member
                        old_station = assignment.station
                        old_shift = assignment.shift

                        start_datetime = datetime.combine(
                            schedule.schedule_date,
                            replacement_shift.start_time
                        )

                        end_datetime = datetime.combine(
                            schedule.schedule_date,
                            replacement_shift.end_time
                        )

                        if end_datetime <= start_datetime:
                            end_datetime += timedelta(days=1)

                        duration = end_datetime - start_datetime

                        total_hours = Decimal(
                            str(duration.total_seconds() / 3600)
                        ).quantize(
                            Decimal('0.01')
                        )

                        assignment.crew_member = replacement_crew_member
                        assignment.station = replacement_station
                        assignment.shift = replacement_shift
                        assignment.time_in = replacement_shift.start_time
                        assignment.time_out = replacement_shift.end_time
                        assignment.total_hours = total_hours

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

                    messages.success(
                        request,
                        'The generated assignment was updated successfully. '
                        'The shift change was saved in the history.'
                    )

                    return redirect(
                        f'{request.path}?schedule_date={schedule.schedule_date}'
                    )

                except Exception:

                    messages.error(
                        request,
                        'The assignment could not be updated. '
                        'Please check the information and try again.'
                    )

                    return redirect(return_url)

            # ==================================
            # PUBLISH GENERATED SCHEDULE
            # ==================================

            elif action == 'publish_schedule':

                schedule = get_object_or_404(
                    Schedule,
                    id=request.POST.get('schedule_id')
                )

                if schedule.status != 'Generated':

                    messages.error(
                        request,
                        'Only generated schedules can be published.'
                    )

                elif not Assignment.objects.filter(
                    schedule=schedule
                ).exists():

                    messages.error(
                        request,
                        'You cannot publish an empty schedule.'
                    )

                else:

                    schedule.status = 'Published'
                    schedule.save(update_fields=['status'])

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

        generated_assignments = Assignment.objects.none()

        selected_assignment = None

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
                    'shift__start_time',
                    'station__station_name',
                    'crew_member__full_name'
                )
            )

            edit_assignment_id = request.GET.get('edit_assignment')

            if (
                edit_assignment_id
                and selected_schedule.status == 'Generated'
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
        ).order_by(
            'full_name'
        )

        if selected_assignment:

            swap_crew_members = (
                CrewMember.objects.filter(
                    models.Q(status='Available')
                    | models.Q(id=selected_assignment.crew_member_id)
                ).order_by(
                    'full_name'
                )
            )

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
            ).order_by(
                '-changed_at'
            )

        pages['schedule'].update({
            'today': today,
            'selected_date': selected_date,
            'selected_day': selected_day,
            'weekly_availability_records': weekly_availability_records,
            'specific_availability_records': specific_availability_records,
            'selected_schedule': selected_schedule,
            'generated_assignments': generated_assignments,
            'selected_assignment': selected_assignment,
            'swap_crew_members': swap_crew_members,
            'swap_stations': swap_stations,
            'swap_shifts': swap_shifts,
            'swap_history': swap_history,
        })

    return render(
        request,
        'scheduler/manager_section.html',
        pages[section]
    )


# ==========================================
# CREW DASHBOARD
# ==========================================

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
        schedule__schedule_date__gte=today
    ).select_related(
        'schedule',
        'station',
        'station__department',
        'shift'
    ).order_by(
        'schedule__schedule_date',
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
    ).order_by(
        '-assignment__schedule__schedule_date'
    )[:5]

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


# ==========================================
# CREW MEMBER DATE-BASED AVAILABILITY
# ==========================================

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

        else:
            messages.error(
                request,
                'Invalid availability action.'
            )

            return redirect('scheduler:my_availability')

    specific_availability = SpecificAvailability.objects.filter(
        crew_member=crew_member
    ).prefetch_related(
        'preferred_shifts'
    ).order_by(
        'availability_date'
    )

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
        'description': 'Select the dates and shifts when you are available to work.',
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


# ==========================================
# CREW MEMBER SEPARATE PAGES
# ==========================================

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

    schedule_history = (
        request.GET.get('history') == '1'
    )

    if section == 'schedule':

        if schedule_history:
            assignments = assignments.filter(
                schedule__schedule_date__lt=today
            ).order_by(
                '-schedule__schedule_date',
                'time_in'
            )

        else:
            assignments = assignments.filter(
                schedule__schedule_date__gte=today
            ).order_by(
                'schedule__schedule_date',
                'time_in'
            )

    else:
        assignments = assignments.order_by(
            '-schedule__schedule_date',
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
                '-assignment__schedule__schedule_date'
            ),
        },
    }

    if section not in pages:
        raise Http404('Page not found.')

    # ======================================
    # CREW LEAVE REQUEST ACTIONS
    # ======================================

    if section == 'leave' and request.method == 'POST':

        action = request.POST.get('action', '')

        # ==================================
        # SUBMIT LEAVE REQUEST
        # ==================================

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
                            leave_request=leave_request,
                            previous_status='',
                            new_status='Pending',
                            changed_by=request.user,
                            comment='Leave request submitted.'
                        )

                    messages.success(
                        request,
                        'Your leave request has been submitted to the Manager.'
                    )

        # ==================================
        # CANCEL PENDING LEAVE REQUEST
        # ==================================

        elif action == 'cancel_leave_request':

            leave_request = get_object_or_404(
                LeaveRequest.objects.select_for_update()
                if False else LeaveRequest,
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
                        leave_request=leave_request,
                        previous_status=previous_status,
                        new_status='Cancelled',
                        changed_by=request.user,
                        comment='Cancelled by the Crew Member.'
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

    # ======================================
    # CREW LEAVE PAGE DATA
    # ======================================

    if section == 'leave':

        pages['leave']['leave_requests'] = (
            LeaveRequest.objects.filter(
                crew_member=crew_member
            ).prefetch_related(
                'history',
                'history__changed_by'
            ).order_by(
                '-submitted_at'
            )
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


# ==========================================
# MANAGER SHIFT MANAGEMENT
# ==========================================

@login_required
def manager_shifts(request):

    if not is_approved_manager(request.user):
        return HttpResponseForbidden(
            'Only approved Managers can manage shifts.'
        )

    if request.method == 'POST':

        shift_id = request.POST.get('shift_id')

        shift = get_object_or_404(
            Shift,
            id=shift_id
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
