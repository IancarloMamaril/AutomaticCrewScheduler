
from django.contrib import admin
from .models import (
    UserProfile,
    Department,
    Station,
    CrewMember,
    Availability,
    Shift,
    Schedule,
    Assignment,
    Break,
    LeaveRequest,
    MCSGuide,
    Attendance
)


# USER PROFILE ADMIN
@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):

    list_display = (
        'user',
        'role',
        'approval_status',
    )

    list_filter = (
        'role',
        'approval_status',
    )

    search_fields = (
        'user__username',
        'user__email',
    )

    list_editable = (
        'approval_status',
    )


# OTHER MODEL REGISTRATIONS
admin.site.register(Department)
admin.site.register(Station)
admin.site.register(CrewMember)
admin.site.register(Availability)
admin.site.register(Shift)
admin.site.register(Schedule)
admin.site.register(Assignment)
admin.site.register(Break)
admin.site.register(LeaveRequest)
admin.site.register(MCSGuide)
admin.site.register(Attendance)
