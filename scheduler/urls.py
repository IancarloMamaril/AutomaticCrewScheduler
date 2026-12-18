
from django.urls import path
from . import views

app_name = 'scheduler'

urlpatterns = [

    # HOME
    path('', views.home, name='home'),

    # AUTHENTICATION
    path('login/', views.user_login, name='user_login'),
    path('register/', views.user_register, name='user_register'),
    path('logout/', views.user_logout, name='user_logout'),

    # MANAGER DASHBOARD
    path(
        'manager/dashboard/',
        views.manager_dashboard,
        name='manager_dashboard'
    ),

    # MANAGER SHIFT MANAGEMENT
    path(
        'manager/shifts/',
        views.manager_shifts,
        name='manager_shifts'
    ),

    # CREW DASHBOARD
    path(
        'crew/dashboard/',
        views.crew_dashboard,
        name='crew_dashboard'
    ),

    # CREW AVAILABILITY
    path(
        'crew/availability/',
        views.my_availability,
        name='my_availability'
    ),

    # CREW SEPARATE PAGES
    path(
        'crew/schedule/',
        views.crew_section,
        {'section': 'schedule'},
        name='crew_schedule'
    ),

    path(
        'crew/department/',
        views.crew_section,
        {'section': 'department'},
        name='crew_department'
    ),

    path(
        'crew/station/',
        views.crew_section,
        {'section': 'station'},
        name='crew_station'
    ),

    path(
        'crew/leave-requests/',
        views.crew_section,
        {'section': 'leave'},
        name='crew_leave'
    ),

    path(
        'crew/attendance/',
        views.crew_section,
        {'section': 'attendance'},
        name='crew_attendance'
    ),

    # MANAGER SEPARATE PAGES
    path(
        'manager/<str:section>/',
        views.manager_section,
        name='manager_section'
    ),

]
