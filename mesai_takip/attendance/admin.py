from django.contrib import admin
from .models import AttendanceLog, Shift, WeeklyShiftPlan, WorkplaceSetting

admin.site.register(WorkplaceSetting)
admin.site.register(Shift)
admin.site.register(WeeklyShiftPlan)
admin.site.register(AttendanceLog)