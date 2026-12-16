from datetime import datetime, timedelta

from django.utils import timezone

from .models import Appointment, DoctorAvailability


def available_slots(doctor, day):
    schedules = list(DoctorAvailability.objects.filter(doctor=doctor, active=True, weekday=day.weekday()))
    if not schedules:
        if DoctorAvailability.objects.filter(doctor=doctor).exists():
            return []
        return None

    busy_times = set(Appointment.objects.filter(
        doctor=doctor,
        scheduled_at__date=day,
        status__in=('Booked', 'Checked-In', 'In Consultation'),
    ).values_list('scheduled_at', flat=True))
    busy_times = {timezone.localtime(value).time().replace(second=0, microsecond=0) for value in busy_times}
    now = timezone.localtime()
    slots = []
    for schedule in schedules:
        step = timedelta(minutes=schedule.slot_minutes)
        current = datetime.combine(day, schedule.starts_at)
        closing = datetime.combine(day, schedule.ends_at)
        while current + step <= closing:
            local_time = current.time()
            candidate = timezone.make_aware(current, timezone.get_current_timezone())
            if candidate > now and local_time not in busy_times:
                slots.append(local_time)
            current += step
    return slots


def is_available_slot(doctor, scheduled_at):
    slots = available_slots(doctor, timezone.localtime(scheduled_at).date())
    return slots is None or timezone.localtime(scheduled_at).time().replace(second=0, microsecond=0) in slots
