import requests
from django.utils import timezone

from .models import Appointment, Consultation, WhatsAppMessage
from .whatsapp import queue_appointment_reminders, queue_followup_reminder, send_whatsapp_message


def process_whatsapp_automation(now=None):
    now = now or timezone.now()
    queued = 0
    appointments = Appointment.objects.filter(
        status__in=('Booked', 'Checked-In'),
        scheduled_at__gt=now,
        patient__phone__gt='',
    ).select_related('patient', 'doctor__user', 'doctor__department')
    for appointment in appointments.iterator():
        queued += queue_appointment_reminders(appointment, now=now)

    consultations = Consultation.objects.filter(
        completed=True,
        follow_up_date__isnull=False,
        appointment__patient__phone__gt='',
    ).select_related('appointment__patient', 'appointment__doctor__user')
    for consultation in consultations.iterator():
        result = queue_followup_reminder(consultation, now=now)
        if result:
            queued += result[1]

    sent = 0
    failed = 0
    pending = WhatsAppMessage.objects.filter(
        direction='outbound', status='pending', scheduled_at__lte=now, attempts__lt=5,
    ).order_by('scheduled_at', 'created_at')
    for message in pending.iterator():
        message.attempts += 1
        message.save(update_fields=['attempts'])
        try:
            send_whatsapp_message(message)
            sent += 1
        except (requests.RequestException, RuntimeError) as exc:
            if message.attempts >= 5:
                message.status = 'failed'
            message.last_error = str(exc)
            message.save(update_fields=['status', 'last_error'])
            failed += 1
    return {'queued': queued, 'sent': sent, 'failed': failed}
