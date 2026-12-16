import os
import base64
import hashlib
import json
import uuid
import hmac
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Max, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.contrib import messages
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from cryptography.fernet import Fernet
import pyotp

from django.conf import settings
from .models import (
    Patient, Department, Doctor, DoctorAvailability, Appointment, QueueEntry, Consultation, Prescription,
    Bill, Payment, Notification, AuditLog, LoginAttempt, PatientConsent,
    PrescriptionSafetyRule, PrescriptionSafetyCheck, WhatsAppMessage, Medicine,
    StockLot, LabTest, LabOrder, InsuranceProvider, InsurancePolicy, InsuranceClaim, AIInsight, Bed, Admission,
    SurgerySchedule, RadiologyOrder, NursingNote, NurseShift, PlatformAlert, PerformanceRun, UserSecurity, LoginEvent,
    WhatsAppConversation,
)
from .whatsapp import (
    normalize_phone, queue_appointment_confirmation,
    queue_appointment_reminders, queue_feedback_request, queue_followup_reminder, queue_whatsapp_text,
)
from .whatsapp_booking import process_whatsapp_inbound
from .scheduling import is_available_slot


def _fernet():
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(key)


def _next_code(prefix):
    return f'{prefix}-{timezone.localdate():%Y%m%d}-{uuid.uuid4().hex[:6].upper()}'


def _local_datetime(value):
    parsed = datetime.fromisoformat(value)
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def home(request):
    departments = Department.objects.all()
    doctors = Doctor.objects.filter(is_active=True).select_related('department', 'user')
    return render(request, 'core/home.html', {'departments': departments, 'doctors': doctors})


def doctors(request):
    specialization = request.GET.get('specialization', '').strip()
    queryset = Doctor.objects.filter(is_active=True).select_related('department', 'user')
    if specialization:
        queryset = queryset.filter(Q(specialization__icontains=specialization) | Q(department__name__icontains=specialization))
    template = 'core/doctor_directory.html' if request.user.is_authenticated else 'core/doctors.html'
    return render(request, template, {'doctors': queryset, 'specialization': specialization})


def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        ip_address = request.META.get('REMOTE_ADDR')
        attempt, _ = LoginAttempt.objects.get_or_create(email=username, ip_address=ip_address)
        if attempt.locked_until and attempt.locked_until > timezone.now():
            return render(request, 'core/login.html', {'error': 'Account temporarily locked. Try again later.'})
        user = authenticate(request, username=username, password=request.POST.get('password'))
        if user:
            security = UserSecurity.objects.filter(user=user, mfa_enabled=True).first()
            if security:
                token = request.POST.get('mfa_code', '').strip()
                try:
                    secret = _fernet().decrypt(security.encrypted_totp_secret.encode()).decode()
                except Exception:
                    LoginEvent.objects.create(user=user, username=username, success=False, ip_address=ip_address)
                    return render(request, 'core/login.html', {'error': 'MFA setup is invalid. Contact an administrator.'})
                if not pyotp.TOTP(secret).verify(token, valid_window=1):
                    LoginEvent.objects.create(user=user, username=username, success=False, ip_address=ip_address)
                    return render(request, 'core/login.html', {'error': 'Enter a valid authenticator code.', 'require_mfa': True})
            LoginEvent.objects.create(user=user, username=username, success=True, ip_address=ip_address)
            attempt.failed_count = 0
            attempt.locked_until = None
            attempt.save(update_fields=['failed_count', 'locked_until'])
            LoginEvent.objects.create(username=username, success=False, ip_address=ip_address)
            login(request, user)
            request.session['ip_address'] = ip_address
            return redirect('dashboard')
        attempt.failed_count += 1
        if attempt.failed_count >= settings.LOGIN_FAILURE_LIMIT:
            attempt.locked_until = timezone.now() + timedelta(minutes=settings.LOGIN_LOCK_MINUTES)
        attempt.save(update_fields=['failed_count', 'locked_until'])
        return render(request, 'core/login.html', {'error': 'Invalid email or password.'})
    return render(request, 'core/login.html')


@login_required
def logout_view(request):
    logout(request)
    return redirect('home')


@login_required
def dashboard(request):
    today = timezone.localdate()
    waiting = QueueEntry.objects.filter(status='Waiting', appointment__scheduled_at__date=today)
    now_called = QueueEntry.objects.filter(status='Called').order_by('-called_at').first()
    recent = Appointment.objects.select_related('patient').order_by('-created_at')[:5]
    context = {
        'patient_count': Patient.objects.count(),
        'doctor_count': Doctor.objects.filter(is_active=True).count(),
        'today_appointments': Appointment.objects.filter(scheduled_at__date=today).count(),
        'waiting': waiting.count(),
        'waiting_entries': waiting.select_related('appointment', 'appointment__patient')[:8],
        'now_called': now_called,
        'recent_appointments': recent,
        'today_appointments_list': Appointment.objects.filter(
            scheduled_at__date=today,
        ).select_related('patient', 'doctor__user', 'doctor__department').order_by('scheduled_at')[:12],
        'upcoming_followups': Consultation.objects.filter(
            completed=True, follow_up_date__gte=today - timedelta(days=30),
            follow_up_date__lte=today + timedelta(days=7),
        ).select_related('appointment__patient', 'appointment__doctor__user').order_by('follow_up_date')[:8],
        'open_whatsapp_enquiries': WhatsAppConversation.objects.filter(status='open').count(),
        'revenue': Payment.objects.aggregate(total=Sum('amount'))['total'] or 0,
        'today_label': timezone.localdate().strftime('%d %b %Y'),
    }
    return render(request, 'core/dashboard.html', context)


@login_required
def patient_list(request):
    query = request.GET.get('q', '').strip()
    patients = Patient.objects.all()
    if query:
        patients = patients.filter(Q(full_name__icontains=query) | Q(patient_code__icontains=query) | Q(phone__icontains=query))
    return render(request, 'core/patient_list.html', {'patients': patients, 'query': query})


@login_required
@transaction.atomic
def patient_new(request):
    if request.method == 'POST':
        code = f"PT-{Patient.objects.count() + 1:05d}"
        patient = Patient.objects.create(
            patient_code=code,
            full_name=request.POST['full_name'],
            date_of_birth=request.POST['date_of_birth'],
            gender=request.POST['gender'],
            phone=request.POST['phone'],
            email=request.POST.get('email', ''),
            address=request.POST.get('address', ''),
        )
        return redirect('patient_detail', pk=patient.pk)
    return render(request, 'core/patient_form.html')


@login_required
def patient_detail(request, pk):
    patient = get_object_or_404(Patient, pk=pk)
    return render(request, 'core/patient_detail.html', {
        'patient': patient,
        'appointments': patient.appointment_set.select_related('doctor', 'doctor__user').order_by('-scheduled_at'),
        'bills': patient.bill_set.order_by('-created_at'),
    })


@login_required
def appointment_list(request):
    date_value = request.GET.get('date', timezone.localdate().strftime('%Y-%m-%d'))
    selected_date = timezone.datetime.strptime(date_value, '%Y-%m-%d').date()
    return render(request, 'core/appointment_list.html', {
        'appointments': Appointment.objects.filter(scheduled_at__date=selected_date).select_related('patient', 'doctor', 'doctor__user').order_by('scheduled_at'),
        'selected_date': selected_date,
        'date_input': selected_date.strftime('%Y-%m-%d'),
    })


@login_required
@transaction.atomic
def appointment_book(request):
    if request.method == 'POST':
        patient = get_object_or_404(Patient, pk=request.POST['patient'])
        doctor = get_object_or_404(
            Doctor.objects.select_related('department', 'user'), pk=request.POST['doctor'], is_active=True,
        )
        scheduled_at = timezone.make_aware(timezone.datetime.strptime(
            request.POST['scheduled_at'], '%Y-%m-%dT%H:%M'
        ))
        if scheduled_at <= timezone.now():
            return render(request, 'core/appointment_form.html', {
                'patients': Patient.objects.all(), 'doctors': Doctor.objects.filter(is_active=True),
                'error': 'Choose a future appointment time.',
            })
        if not is_available_slot(doctor, scheduled_at):
            return render(request, 'core/appointment_form.html', {
                'patients': Patient.objects.all(), 'doctors': Doctor.objects.filter(is_active=True),
                'error': 'That time is outside the doctor schedule or is no longer available.',
            })
        exists = Appointment.objects.filter(
            doctor=doctor, scheduled_at=scheduled_at,
            status__in=['Booked', 'Checked-In', 'In Consultation']
        ).exists()
        if exists:
            return render(request, 'core/appointment_form.html', {
                'patients': Patient.objects.all(), 'doctors': Doctor.objects.filter(is_active=True),
                'error': 'This slot is already booked.'
            })
        token = Appointment.objects.filter(scheduled_at__date=scheduled_at.date(), doctor=doctor).count() + 1
        appointment = Appointment.objects.create(
            patient=patient, doctor=doctor, scheduled_at=scheduled_at,
            token_number=token, reason=request.POST.get('reason', '')
        )
        QueueEntry.objects.create(appointment=appointment)
        Bill.objects.create(patient=patient, appointment=appointment, amount=doctor.consultation_fee)
        Notification.objects.create(event='appointment_booked', channel='email',
                                    recipient=patient.email or 'reception@careflowhospital.com')
        if patient.phone:
            queue_appointment_confirmation(appointment)
            if request.POST.get('whatsapp_opt_in') == 'on':
                PatientConsent.objects.create(
                    patient=patient, consent_type='whatsapp_notifications', granted=True,
                    details='Patient consented to appointment reminders during reception booking.',
                )
                queue_appointment_reminders(appointment)
        AuditLog.objects.create(actor=request.user, action='create', entity='appointment', entity_id=str(appointment.pk))
        return redirect('appointment_detail', pk=appointment.pk)
    return render(request, 'core/appointment_form.html', {
        'patients': Patient.objects.all(),
        'doctors': Doctor.objects.filter(is_active=True).select_related('department', 'user'),
    })


@login_required
def doctor_schedules(request):
    if request.method == 'POST':
        if request.POST.get('action') == 'delete':
            schedule = get_object_or_404(DoctorAvailability, pk=request.POST.get('schedule'))
            schedule.delete()
            messages.success(request, 'Doctor availability removed.')
            return redirect('doctor_schedules')
        try:
            doctor = get_object_or_404(Doctor, pk=request.POST.get('doctor'), is_active=True)
            weekday = int(request.POST.get('weekday', ''))
            starts_at = datetime.strptime(request.POST.get('starts_at', ''), '%H:%M').time()
            ends_at = datetime.strptime(request.POST.get('ends_at', ''), '%H:%M').time()
            slot_minutes = int(request.POST.get('slot_minutes', '30'))
        except (ValueError, TypeError):
            messages.error(request, 'Enter a valid doctor, weekday, opening time, closing time, and slot length.')
            return redirect('doctor_schedules')
        schedule = DoctorAvailability(
            doctor=doctor, weekday=weekday, starts_at=starts_at,
            ends_at=ends_at, slot_minutes=slot_minutes,
        )
        try:
            schedule.full_clean()
            with transaction.atomic():
                schedule.save()
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        except IntegrityError:
            messages.error(request, 'Availability already exists for that doctor, day, and opening time.')
        else:
            messages.success(request, 'Doctor availability saved.')
        return redirect('doctor_schedules')
    return render(request, 'core/doctor_schedules.html', {
        'doctors': Doctor.objects.filter(is_active=True).select_related('user', 'department'),
        'schedules': DoctorAvailability.objects.select_related('doctor__user', 'doctor__department'),
        'weekdays': DoctorAvailability.WEEKDAYS,
    })


@login_required
def appointment_detail(request, pk):
    appointment = get_object_or_404(Appointment.objects.select_related('patient', 'doctor', 'doctor__user'), pk=pk)
    return render(request, 'core/appointment_detail.html', {'appointment': appointment})


@login_required
@require_POST
def appointment_action(request, pk, action):
    appointment = get_object_or_404(Appointment, pk=pk)
    allowed = {
        'cancel': ('Cancelled', 'Cancelled'),
        'checkin': ('Checked-In', 'Waiting'),
        'complete': ('Completed', 'Completed'),
        'noshow': ('No Show', 'No Show'),
    }
    if action not in allowed:
        return redirect('appointment_detail', pk=pk)
    appointment.status, queue_status = allowed[action]
    appointment.save(update_fields=['status'])
    queue = getattr(appointment, 'queueentry', None)
    if queue:
        queue.status = queue_status
        queue.save(update_fields=['status'])
    if action == 'cancel':
        appointment.whatsapp_messages.filter(status='pending').filter(
            Q(dedupe_key__contains=':reminder-') | Q(dedupe_key__endswith=':feedback'),
        ).update(status='cancelled')
    elif action == 'complete':
        queue_feedback_request(appointment, timezone.now() + timedelta(hours=2))
    return redirect('appointment_detail', pk=pk)


@login_required
def queue(request):
    entries = QueueEntry.objects.select_related('appointment', 'appointment__patient', 'appointment__doctor', 'appointment__doctor__user').exclude(status='Completed').order_by('appointment__scheduled_at')
    return render(request, 'core/queue.html', {'entries': entries})


@login_required
@require_POST
def queue_action(request, pk, action):
    entry = get_object_or_404(QueueEntry, pk=pk)
    if action == 'call':
        entry.status = 'Called'
        entry.called_at = timezone.now()
    elif action == 'consult':
        entry.status = 'In Consultation'
        entry.appointment.status = 'In Consultation'
        entry.appointment.save(update_fields=['status'])
    elif action == 'waiting':
        entry.status = 'Waiting'
    elif action == 'complete':
        entry.status = 'Completed'
        entry.appointment.status = 'Completed'
        entry.appointment.save(update_fields=['status'])
        queue_feedback_request(entry.appointment, timezone.now() + timedelta(hours=2))
    entry.save()
    return redirect('queue')


@login_required
@transaction.atomic
def consultation(request, pk):
    appointment = get_object_or_404(Appointment.objects.select_related('patient', 'doctor'), pk=pk)
    existing = Consultation.objects.filter(appointment=appointment).first()
    if request.method == 'POST':
        follow_up_value = request.POST.get('follow_up_date', '').strip()
        try:
            follow_up_date = datetime.strptime(follow_up_value, '%Y-%m-%d').date() if follow_up_value else None
        except ValueError:
            messages.error(request, 'Enter the follow-up date in YYYY-MM-DD format.')
            return render(request, 'core/consultation.html', {
                'appointment': appointment, 'consultation': existing,
            })
        previous_follow_up = existing.follow_up_date if existing else None
        if existing:
            consultation_record = existing
            for field in ('symptoms', 'vitals', 'diagnosis', 'examination', 'treatment_plan'):
                setattr(consultation_record, field, request.POST.get(field, ''))
            consultation_record.completed = request.POST.get('completed') == 'on'
        else:
            consultation_record = Consultation.objects.create(
                appointment=appointment,
                symptoms=request.POST.get('symptoms', ''),
                vitals=request.POST.get('vitals', ''),
                diagnosis=request.POST.get('diagnosis', ''),
                examination=request.POST.get('examination', ''),
                treatment_plan=request.POST.get('treatment_plan', ''),
                completed=request.POST.get('completed') == 'on',
            )
        consultation_record.follow_up_date = follow_up_date
        consultation_record.save()
        if previous_follow_up != consultation_record.follow_up_date:
            WhatsAppMessage.objects.filter(
                dedupe_key__startswith=f'consultation:{consultation_record.pk}:followup:',
                status='pending',
            ).update(status='cancelled')
        if consultation_record.completed:
            appointment.status = 'Completed'
            appointment.save(update_fields=['status'])
            QueueEntry.objects.filter(appointment=appointment).update(status='Completed')
            queue_feedback_request(appointment, timezone.now() + timedelta(hours=2))
            queue_followup_reminder(consultation_record)
        return redirect('consultation', pk=pk)
    return render(request, 'core/consultation.html', {'appointment': appointment, 'consultation': existing})


@login_required
@require_POST
@transaction.atomic
def add_prescription(request, pk):
    consultation_record = get_object_or_404(Consultation, pk=pk)
    medicine_name = request.POST['medicine_name'].strip()
    duplicate = consultation_record.prescription_set.filter(medicine_name__iexact=medicine_name).exists()
    if duplicate and request.POST.get('safety_acknowledgement', '').strip() == '':
        return redirect('consultation', pk=consultation_record.appointment_id)
    for rule in PrescriptionSafetyRule.objects.filter(active=True, medicine_name__iexact=medicine_name):
        if rule.rule_type == 'allergy':
            return redirect('consultation', pk=consultation_record.appointment_id)
    Prescription.objects.create(
        consultation=consultation_record,
        medicine_name=request.POST['medicine_name'],
        strength=request.POST.get('strength', ''),
        dose=request.POST['dose'],
        frequency=request.POST['frequency'],
        duration=request.POST['duration'],
        instructions=request.POST.get('instructions', ''),
    )
    return redirect('consultation', pk=consultation_record.appointment_id)


@login_required
def billing(request):
    bills = Bill.objects.select_related('patient', 'appointment').order_by('-created_at')
    return render(request, 'core/billing.html', {'bills': bills})


@login_required
@require_POST
@transaction.atomic
def record_payment(request, pk):
    bill = get_object_or_404(Bill, pk=pk)
    amount = Decimal(request.POST['amount'])
    if amount <= 0 or amount > bill.balance:
        return redirect('billing')
    Payment.objects.create(bill=bill, amount=amount, method=request.POST.get('method', 'Cash'), reference=request.POST.get('reference', ''))
    bill.paid_amount += amount
    bill.status = 'Paid' if bill.paid_amount >= bill.amount else 'Partial'
    bill.save(update_fields=['paid_amount', 'status'])
    return redirect('billing')


@login_required
def prescription_pdf(request, pk):
    prescription = get_object_or_404(Prescription, pk=pk)
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="prescription-{prescription.pk}.pdf"'
    pdf = canvas.Canvas(response, pagesize=A4)
    pdf.setTitle('CareFlow Prescription')
    pdf.drawString(72, 800, 'CareFlow Hospital - Prescription')
    pdf.drawString(72, 770, f"Patient: {prescription.consultation.appointment.patient.full_name}")
    pdf.drawString(72, 740, f"Medicine: {prescription.medicine_name} {prescription.strength}")
    pdf.drawString(72, 710, f"Dose: {prescription.dose}")
    pdf.drawString(72, 680, f"Frequency: {prescription.frequency}")
    pdf.drawString(72, 650, f"Duration: {prescription.duration}")
    pdf.drawString(72, 620, f"Instructions: {prescription.instructions}")
    pdf.save()
    return response


@login_required
def notifications(request):
    deliveries = Notification.objects.order_by('-scheduled_at')[:50]
    whatsapp_deliveries = WhatsAppMessage.objects.filter(
        direction='outbound',
    ).order_by('-created_at')[:50]
    return render(request, 'core/notifications.html', {
        'deliveries': deliveries, 'whatsapp_deliveries': whatsapp_deliveries,
    })


@login_required
def whatsapp_inbox(request):
    if request.method == 'POST':
        conversation = get_object_or_404(WhatsAppConversation, pk=request.POST.get('conversation'))
        action = request.POST.get('action')
        if action == 'reply':
            body = request.POST.get('body', '').strip()
            if not body:
                messages.error(request, 'Enter a message before sending.')
            else:
                queue_whatsapp_text(conversation.phone, body, conversation=conversation)
                conversation.status = 'open'
                conversation.save()
                AuditLog.objects.create(
                    actor=request.user, action='whatsapp_reply', entity='whatsapp_conversation',
                    entity_id=str(conversation.pk),
                )
                messages.success(request, 'Reply queued for WhatsApp delivery.')
        elif action == 'resolve':
            conversation.status = 'resolved'
            conversation.save()
            messages.success(request, 'Conversation marked resolved.')
        else:
            return HttpResponse('Unknown conversation action.', status=404)
        return redirect(f"{reverse('whatsapp_inbox')}?conversation={conversation.pk}")

    conversations = WhatsAppConversation.objects.select_related('patient').annotate(
        last_message_at=Max('messages__created_at'),
    ).order_by('-last_message_at', '-last_activity')
    conversation_id = request.GET.get('conversation')
    selected = None
    if conversation_id:
        selected = get_object_or_404(WhatsAppConversation.objects.select_related('patient'), pk=conversation_id)
    elif conversations.exists():
        selected = conversations.first()
    return render(request, 'core/whatsapp_inbox.html', {
        'conversations': conversations,
        'selected': selected,
        'thread': selected.messages.order_by('created_at') if selected else [],
    })


@login_required
def pharmacy(request):
    medicines = Medicine.objects.filter(is_active=True).order_by('name')
    if request.method == 'POST':
        medicine, _ = Medicine.objects.get_or_create(name=request.POST['name'], defaults={'category': request.POST.get('category', '')})
        lot = request.POST.get('lot_number')
        if lot:
            StockLot.objects.create(medicine=medicine, lot_number=lot,
                                    quantity=int(request.POST.get('quantity', 0)),
                                    expiry_date=request.POST['expiry_date'],
                                    unit_cost=Decimal(request.POST.get('unit_cost', '0')))
        return redirect('pharmacy')
    return render(request, 'core/pharmacy.html', {'medicines': medicines})


@login_required
@transaction.atomic
def dispense(request, pk):
    lot = get_object_or_404(StockLot, pk=pk)
    quantity = int(request.POST.get('quantity', 1))
    if quantity < 1 or quantity > lot.quantity:
        return redirect('pharmacy')
    lot.quantity -= quantity
    lot.save(update_fields=['quantity'])
    AuditLog.objects.create(actor=request.user, action='dispense', entity='medicine', entity_id=str(lot.pk),
                            details=f'{quantity} units of {lot.medicine.name}')
    return redirect('pharmacy')


@login_required
def laboratory(request):
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'add_test':
            LabTest.objects.create(name=request.POST['name'].strip(), code=request.POST['code'].strip(),
                                   price=Decimal(request.POST.get('price', '0')))
        else:
            patient = get_object_or_404(Patient, pk=request.POST['patient'])
            test = get_object_or_404(LabTest, pk=request.POST['test'])
            LabOrder.objects.create(patient=patient, test=test, accession_number=_next_code('LAB'))
        return redirect(f"{reverse('laboratory')}?tab={request.POST.get('tab', 'orders')}")
    return render(request, 'core/laboratory.html', {
        'patients': Patient.objects.all().order_by('full_name'),
        'tests': LabTest.objects.all().order_by('name'),
        'orders': LabOrder.objects.select_related('patient', 'test').order_by('-created_at'),
        'ordered_count': LabOrder.objects.filter(status='Ordered').count(),
        'collected_count': LabOrder.objects.filter(status='Sample Collected').count(),
        'ready_count': LabOrder.objects.filter(status='Report Ready').count(),
        'reviewed_count': LabOrder.objects.filter(status='Reviewed').count(),
        'tab': request.GET.get('tab', 'orders'),
    })


@login_required
@require_POST
def lab_order_action(request, pk, action):
    order = get_object_or_404(LabOrder, pk=pk)
    if action == 'collect' and order.status == 'Ordered':
        order.status = 'Sample Collected'
        order.sample_collected_at = timezone.now()
    elif action == 'result' and order.status in ('Sample Collected', 'Report Ready'):
        result = request.POST.get('result', '').strip()
        if not result:
            messages.error(request, 'Enter a result before saving.')
            return redirect('laboratory')
        order.result = result
        order.status = 'Report Ready'
    elif action == 'review' and order.status == 'Report Ready' and order.result:
        order.status = 'Reviewed'
        order.reviewed = True
        order.reviewed_by = request.user
    else:
        messages.error(request, 'That laboratory action is not valid for the current status.')
        return redirect('laboratory')
    order.save()
    messages.success(request, 'Laboratory order updated.')
    return redirect('laboratory')


@login_required
def lab_report_pdf(request, pk):
    order = get_object_or_404(LabOrder.objects.select_related('patient', 'test'), pk=pk)
    if order.status != 'Reviewed':
        return HttpResponse('The report must be reviewed before download.', status=403)
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{order.accession_number}.pdf"'
    pdf = canvas.Canvas(response, pagesize=A4)
    pdf.setTitle('Laboratory report')
    pdf.drawString(72, 800, settings.HOSPITAL_NAME)
    pdf.drawString(72, 770, f'Accession: {order.accession_number}')
    pdf.drawString(72, 740, f'Patient: {order.patient.full_name}')
    pdf.drawString(72, 710, f'Test: {order.test.name} ({order.test.code})')
    pdf.drawString(72, 680, f'Result: {order.result[:100]}')
    pdf.drawString(72, 650, f'Reviewed by: {order.reviewed_by or "Staff"}')
    pdf.save()
    return response


@login_required
def insurance(request):
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'provider':
            InsuranceProvider.objects.create(
                name=request.POST['name'].strip(),
                payer_code=request.POST.get('payer_code', '').strip(),
                contact_phone=request.POST.get('contact_phone', '').strip(),
                contact_email=request.POST.get('contact_email', '').strip(),
            )
        elif action == 'policy':
            patient = get_object_or_404(Patient, pk=request.POST['patient'])
            provider = get_object_or_404(InsuranceProvider, pk=request.POST['provider'])
            InsurancePolicy.objects.create(
                patient=patient, provider=provider, policy_number=request.POST['policy_number'].strip(),
                member_id=request.POST.get('member_id', '').strip(),
                plan_name=request.POST.get('plan_name', '').strip(),
                coverage_limit=Decimal(request.POST.get('coverage_limit', '0')),
                valid_from=request.POST.get('valid_from') or None,
                valid_until=request.POST.get('valid_until') or None,
            )
        elif action == 'claim':
            bill = get_object_or_404(Bill, pk=request.POST['bill'])
            policy = get_object_or_404(InsurancePolicy, pk=request.POST['policy'], active=True)
            if policy.patient_id != bill.patient_id:
                messages.error(request, 'The selected insurance policy does not belong to this patient.')
                return redirect('insurance')
            amount = Decimal(request.POST.get('amount') or bill.balance)
            if amount <= 0 or amount > bill.balance or amount > policy.coverage_limit:
                messages.error(request, 'Claim amount must be positive and within the bill balance and policy coverage.')
                return redirect('insurance')
            claim = InsuranceClaim.objects.create(
                bill=bill, policy=policy, claim_number=_next_code('CLM'),
                amount=amount,
                status='Draft',
            )
            AuditLog.objects.create(actor=request.user, action='create', entity='insurance_claim',
                                    entity_id=str(claim.pk), ip_address=request.META.get('REMOTE_ADDR'))
        return redirect('insurance')
    return render(request, 'core/insurance.html', {
        'policies': InsurancePolicy.objects.select_related('patient', 'provider').order_by('-id'),
        'patients': Patient.objects.all().order_by('full_name'),
        'providers': InsuranceProvider.objects.all().order_by('name'),
        'claims': InsuranceClaim.objects.select_related('bill__patient', 'policy__provider').order_by('-created_at'),
        'bills': Bill.objects.filter(status__in=['Unpaid', 'Partial']).select_related('patient'),
        'claim_stats': [{'label': label, 'count': InsuranceClaim.objects.filter(status=status).count()}
                        for status, label in InsuranceClaim.STATUS_CHOICES],
    })


@login_required
@require_POST
def insurance_claim_action(request, pk, action):
    claim = get_object_or_404(InsuranceClaim, pk=pk)
    if action == 'submit' and claim.status == 'Draft':
        claim.status = 'Submitted'
    elif action == 'approve' and claim.status == 'Submitted':
        claim.status = 'Approved'
        claim.approved_amount = Decimal(request.POST.get('approved_amount') or claim.amount)
    elif action == 'partial' and claim.status == 'Submitted':
        approved = Decimal(request.POST.get('approved_amount', '0'))
        if approved <= 0 or approved >= claim.amount:
            messages.error(request, 'A partial approval must be greater than zero and less than the claim amount.')
            return redirect('insurance')
        claim.status = 'Partially Approved'
        claim.approved_amount = approved
    elif action == 'reject' and claim.status == 'Submitted':
        claim.status = 'Rejected'
        claim.notes = request.POST.get('notes', '')
    elif action == 'settle' and claim.status in ('Approved', 'Partially Approved'):
        claim.status = 'Settled'
    else:
        messages.error(request, 'That claim action is not valid for its current status.')
        return redirect('insurance')
    claim.save()
    messages.success(request, f'Claim {claim.claim_number} updated to {claim.status}.')
    return redirect('insurance')


@login_required
def ai_platform(request):
    appointments = Appointment.objects.select_related('patient', 'doctor__user').order_by('-scheduled_at')[:100]
    consultations = Consultation.objects.filter(completed=True).select_related('appointment__patient').order_by('-created_at')[:100]
    insights = AIInsight.objects.select_related('patient', 'reviewed_by').order_by('-created_at')
    context = {
        'insights': insights,
        'appointments': appointments,
        'consultations': consultations,
        'pending_count': insights.filter(status='Pending Review').count(),
        'accepted_count': insights.filter(status='Accepted').count(),
        'dismissed_count': insights.filter(status='Dismissed').count(),
    }
    return render(request, 'core/ai.html', context)


@login_required
@require_POST
def generate_insight(request, kind):
    if kind == 'appointment':
        appointment = get_object_or_404(Appointment.objects.select_related('patient', 'doctor__user'), pk=request.POST['appointment'])
        title = 'AI appointment assistant'
        description = (f'{appointment.patient.full_name} is booked with {appointment.doctor} on '
                       f'{timezone.localtime(appointment.scheduled_at):%Y-%m-%d at %H:%M}, token '
                       f'{appointment.token_number}. Confirm attendance and review the existing booking.')
        patient = appointment.patient
        confidence = Decimal('0.90')
    elif kind == 'wait_time':
        appointment = get_object_or_404(Appointment, pk=request.POST['appointment'])
        ahead = QueueEntry.objects.filter(appointment__doctor=appointment.doctor,
                                          appointment__scheduled_at__date=appointment.scheduled_at.date(),
                                          status='Waiting',
                                          appointment__scheduled_at__lt=appointment.scheduled_at).count()
        title = 'Wait-time prediction'
        description = f'Approximately {ahead * 15} minutes based on {ahead} waiting tokens at 15 minutes each. Staff should confirm.'
        patient = appointment.patient
        confidence = Decimal('0.72')
    elif kind == 'noshow':
        appointment = get_object_or_404(Appointment, pk=request.POST['appointment'])
        title = 'No-show risk'
        description = 'Review the appointment and confirm attendance with the patient; this rule-based flag is not a diagnosis.'
        patient = appointment.patient
        confidence = Decimal('0.65')
    elif kind == 'consultation':
        consultation_record = get_object_or_404(Consultation.objects.select_related('appointment__patient'), pk=request.POST['consultation'])
        title = 'Follow-up recommendation'
        description = (f'Follow-up date recorded: {consultation_record.follow_up_date or "not set"}. '
                       'Review the treatment plan and decide if a follow-up appointment is appropriate.')
        patient = consultation_record.appointment.patient
        confidence = Decimal('0.76')
    elif kind == 'revenue':
        month_start = timezone.localdate().replace(day=1)
        collected = Payment.objects.filter(created_at__date__gte=month_start).aggregate(total=Sum('amount'))['total'] or Decimal('0')
        outstanding = Bill.objects.exclude(status='Paid').aggregate(total=Sum('amount') - Sum('paid_amount'))['total'] or Decimal('0')
        title = 'AI revenue analytics'
        description = f'Month-to-date collected revenue is INR {collected}; outstanding bill amount is INR {outstanding}. Review before collection decisions.'
        patient = None
        confidence = Decimal('0.95')
    else:
        return HttpResponse('Unknown insight type.', status=404)
    insight = AIInsight.objects.create(insight_type=kind, patient=patient, title=title,
                                       description=description, confidence=confidence)
    AuditLog.objects.create(actor=request.user, action='generate', entity='ai_insight', entity_id=str(insight.pk))
    messages.success(request, f'{title} generated. Human review is required before it is used.')
    return redirect('ai_platform')


@login_required
@require_POST
def review_insight(request, pk, action):
    insight = get_object_or_404(AIInsight, pk=pk, status='Pending Review')
    if action not in ('accept', 'dismiss'):
        return HttpResponse('Unknown review action.', status=404)
    insight.status = 'Accepted' if action == 'accept' else 'Dismissed'
    insight.reviewed_by = request.user
    insight.reviewed_at = timezone.now()
    insight.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
    AuditLog.objects.create(actor=request.user, action=action, entity='ai_insight', entity_id=str(insight.pk))
    messages.success(request, f'Insight {insight.status.lower()}.')
    return redirect('ai_platform')


@login_required
@transaction.atomic
def ipd(request):
    if request.method == 'POST':
        action = request.POST.get('action', 'admit')
        if action == 'bed':
            Bed.objects.create(ward=request.POST['ward'].strip(), bed_number=request.POST['bed_number'].strip())
        elif action == 'admit':
            patient = get_object_or_404(Patient, pk=request.POST['patient'])
            bed = get_object_or_404(Bed.objects.select_for_update(), pk=request.POST['bed'], occupied=False)
            doctor_id = request.POST.get('doctor')
            admission = Admission.objects.create(
                patient=patient, bed=bed,
                doctor=Doctor.objects.filter(pk=doctor_id).first() if doctor_id else None,
                admission_number=_next_code('ADM'),
                admission_type=request.POST.get('admission_type', 'PLANNED'),
                expected_discharge=request.POST.get('expected_discharge') or None,
                reason=request.POST.get('reason', ''),
                diagnosis=request.POST.get('diagnosis', ''),
                approval_required=request.POST.get('approval_required') == 'on',
                approval_status='Pending' if request.POST.get('approval_required') == 'on' else 'Not Required',
                status='Pending Approval' if request.POST.get('approval_required') == 'on' else 'Admitted',
            )
            if not admission.approval_required:
                bed.occupied = True
                bed.save(update_fields=['occupied'])
            AuditLog.objects.create(actor=request.user, action='admit', entity='admission',
                                    entity_id=str(admission.pk))
        elif action == 'surgery':
            admission = get_object_or_404(Admission, pk=request.POST['admission'])
            SurgerySchedule.objects.create(
                admission=admission, title=request.POST['title'],
                surgeon=Doctor.objects.filter(pk=request.POST.get('surgeon')).first() if request.POST.get('surgeon') else None,
                scheduled_at=_local_datetime(request.POST['scheduled_at']), operating_room=request.POST.get('operating_room', ''),
            )
        elif action == 'radiology':
            patient = get_object_or_404(Patient, pk=request.POST['patient'])
            RadiologyOrder.objects.create(patient=patient, admission=Admission.objects.filter(pk=request.POST.get('admission')).first() if request.POST.get('admission') else None,
                                          modality=request.POST['modality'], body_site=request.POST['body_site'])
        elif action == 'nurse_shift':
            starts_at = _local_datetime(request.POST['starts_at'])
            ends_at = _local_datetime(request.POST['ends_at'])
            if ends_at <= starts_at:
                messages.error(request, 'Shift end must be after its start.')
                return redirect(f"{reverse('ipd')}?tab=nursing")
            NurseShift.objects.create(
                nurse=User.objects.filter(pk=request.POST.get('nurse')).first() if request.POST.get('nurse') else None,
                ward=request.POST['ward'].strip(),
                starts_at=starts_at,
                ends_at=ends_at,
            )
        return redirect('ipd')
    active_admissions = Admission.objects.filter(status='Admitted')
    beds = Bed.objects.all()
    return render(request, 'core/ipd.html', {
        'beds': beds.order_by('ward', 'bed_number'),
        'available_beds': beds.filter(occupied=False).count(),
        'bed_count': beds.count(),
        'occupied_beds': beds.filter(occupied=True).count(),
        'occupancy': round(beds.filter(occupied=True).count() * 100 / beds.count(), 1) if beds.exists() else 0,
        'active_count': active_admissions.count(),
        'pending_approvals': Admission.objects.filter(approval_status='Pending').count(),
        'due_discharge': active_admissions.filter(expected_discharge__lte=timezone.localdate()).count(),
        'scheduled_surgery_count': SurgerySchedule.objects.filter(status='Scheduled').count(),
        'active_surgery_count': SurgerySchedule.objects.filter(status='In Progress').count(),
        'open_nurse_shifts': NurseShift.objects.filter(is_open=True).count(),
        'admissions': Admission.objects.select_related('patient', 'bed', 'doctor__user').order_by('-admitted_at'),
        'doctors': Doctor.objects.filter(is_active=True).select_related('user'),
        'patients': Patient.objects.all().order_by('full_name'),
        'wards': beds.values_list('ward', flat=True).distinct(),
        'surgeries': SurgerySchedule.objects.select_related('admission__patient', 'surgeon__user').order_by('scheduled_at'),
        'radiology_orders': RadiologyOrder.objects.select_related('patient', 'admission').order_by('-created_at'),
        'nurse_shifts': NurseShift.objects.select_related('nurse').order_by('-starts_at'),
        'staff_users': User.objects.filter(is_staff=True).order_by('username'),
        'tab': request.GET.get('tab', 'admissions'),
    })


@login_required
@require_POST
@transaction.atomic
def admission_action(request, pk, action):
    admission = get_object_or_404(Admission.objects.select_related('bed'), pk=pk)
    if action == 'approve' and admission.approval_status == 'Pending':
        if admission.bed.occupied:
            messages.error(request, 'The assigned bed is no longer available. Update the bed assignment before approval.')
            return redirect('ipd')
        admission.approval_status = 'Approved'
        admission.status = 'Admitted'
        admission.bed.occupied = True
        admission.bed.save(update_fields=['occupied'])
    elif action == 'reject' and admission.approval_status == 'Pending':
        admission.approval_status = 'Rejected'
        admission.status = 'Rejected'
    elif action == 'discharge' and admission.status == 'Admitted':
        admission.status = 'Discharged'
        admission.discharged_at = timezone.now()
        admission.bed.occupied = False
        admission.bed.save(update_fields=['occupied'])
    else:
        messages.error(request, 'This admission cannot perform that action in its current state.')
        return redirect('ipd')
    admission.save()
    return redirect('ipd')


@login_required
@require_POST
def surgery_action(request, pk, action):
    surgery = get_object_or_404(SurgerySchedule, pk=pk)
    transitions = {'start': ('Scheduled', 'In Progress'), 'complete': ('In Progress', 'Completed'),
                   'cancel': ('Scheduled', 'Cancelled')}
    if action not in transitions or surgery.status != transitions[action][0]:
        messages.error(request, 'This surgery cannot perform that action in its current state.')
    else:
        surgery.status = transitions[action][1]
        surgery.save(update_fields=['status'])
        messages.success(request, f'Surgery marked {surgery.status.lower()}.')
    return redirect(f"{reverse('ipd')}?tab=surgery")


@login_required
@require_POST
def radiology_action(request, pk, action):
    order = get_object_or_404(RadiologyOrder, pk=pk)
    if action == 'start' and order.status == 'Ordered':
        order.status = 'In Progress'
    elif action == 'report' and order.status in ('Ordered', 'In Progress'):
        report = request.POST.get('report', '').strip()
        if not report:
            messages.error(request, 'Enter the radiology report before saving.')
            return redirect(f"{reverse('ipd')}?tab=radiology")
        order.report = report
        order.status = 'Report Ready'
    elif action == 'review' and order.status == 'Report Ready':
        order.status = 'Reviewed'
    else:
        messages.error(request, 'This radiology order cannot perform that action in its current state.')
        return redirect(f"{reverse('ipd')}?tab=radiology")
    order.save()
    return redirect(f"{reverse('ipd')}?tab=radiology")


@login_required
@require_POST
def nurse_shift_action(request, pk, action):
    shift = get_object_or_404(NurseShift, pk=pk)
    if action != 'close' or not shift.is_open:
        messages.error(request, 'This nurse shift is already closed or the action is invalid.')
    else:
        shift.is_open = False
        shift.save(update_fields=['is_open'])
        messages.success(request, 'Nurse shift closed.')
    return redirect(f"{reverse('ipd')}?tab=nursing")


@login_required
@require_POST
def admission_note(request, pk):
    admission = get_object_or_404(Admission, pk=pk, status='Admitted')
    note = request.POST.get('note', '').strip()
    if note:
        NursingNote.objects.create(admission=admission, author=request.user, note=note)
    return redirect('admission_detail', pk=pk)


@login_required
def admission_detail(request, pk):
    admission = get_object_or_404(Admission.objects.select_related('patient', 'bed', 'doctor__user'), pk=pk)
    return render(request, 'core/admission_detail.html', {'admission': admission})


@login_required
def operations(request):
    status_filter = request.GET.get('status', 'all')
    alerts = PlatformAlert.objects.order_by('-created_at')
    if status_filter in ('Open', 'Resolved'):
        alerts = alerts.filter(status=status_filter)
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()
    context = {
        'debug': settings.DEBUG,
        'public_url': os.getenv('CAREFLOW_PUBLIC_BASE_URL', ''),
        'database_healthy': True,
        'queue_count': QueueEntry.objects.filter(status__in=['Waiting', 'Called', 'In Consultation']).count(),
        'failed_notifications': (
            Notification.objects.filter(status='failed').count()
            + WhatsAppMessage.objects.filter(direction='outbound', status='failed').count()
        ),
        'pending_notifications': (
            Notification.objects.filter(status='pending').count()
            + WhatsAppMessage.objects.filter(direction='outbound', status='pending').count()
        ),
        'alerts': alerts[:100],
        'audit_logs': AuditLog.objects.select_related('actor').order_by('-created_at')[:50],
        'status_filter': status_filter,
    }
    return render(request, 'core/operations.html', context)


@login_required
@require_POST
def resolve_alert(request, pk):
    alert = get_object_or_404(PlatformAlert, pk=pk, status='Open')
    alert.status = 'Resolved'
    alert.resolved_at = timezone.now()
    alert.resolved_by = request.user
    alert.save(update_fields=['status', 'resolved_at', 'resolved_by'])
    return redirect('operations')


@login_required
def performance(request):
    runs = PerformanceRun.objects.order_by('-created_at')[:50]
    return render(request, 'core/performance.html', {'runs': runs})


@login_required
@require_POST
def run_performance(request):
    import statistics
    import time

    iterations = min(max(int(request.POST.get('requests', '100')), 1), 1000)
    samples = []
    failures = 0
    start = time.perf_counter()
    for _ in range(iterations):
        query_start = time.perf_counter()
        try:
            Patient.objects.count()
        except Exception:
            failures += 1
        samples.append((time.perf_counter() - query_start) * 1000)
    elapsed = time.perf_counter() - start
    sorted_samples = sorted(samples)
    p95_index = max(0, min(len(sorted_samples) - 1, int(len(sorted_samples) * .95) - 1))
    median_ms = statistics.median(samples) if samples else 0
    p95_ms = sorted_samples[p95_index] if sorted_samples else 0
    recommendation = 'Review query plans and database sizing.' if p95_ms > 100 else 'No elevated database query latency observed.'
    PerformanceRun.objects.create(
        scenario=f'Patient count query × {iterations}', patients=Patient.objects.count(),
        users=1, requests=iterations, failures=failures,
        requests_per_second=Decimal(iterations / elapsed).quantize(Decimal('0.01')) if elapsed else 0,
        median_ms=Decimal(str(median_ms)).quantize(Decimal('0.01')),
        p95_ms=Decimal(str(p95_ms)).quantize(Decimal('0.01')),
        recommendation=recommendation,
    )
    return redirect('performance')


@login_required
def security_centre(request):
    security, _ = UserSecurity.objects.get_or_create(user=request.user)
    secret = _fernet().decrypt(security.encrypted_totp_secret.encode()).decode() if security.encrypted_totp_secret else ''
    provisioning_uri = pyotp.TOTP(secret).provisioning_uri(
        name=request.user.email or request.user.username, issuer_name=settings.HOSPITAL_NAME
    ) if secret else ''
    active_sessions = []
    for session in Session.objects.filter(expire_date__gt=timezone.now()):
        data = session.get_decoded()
        if str(data.get('_auth_user_id')) == str(request.user.pk):
            active_sessions.append({
                'key': session.session_key,
                'expiry': session.expire_date,
                'current': session.session_key == request.session.session_key,
                'ip': data.get('ip_address', ''),
            })
    context = {
        'security': security,
        'provisioning_uri': provisioning_uri,
        'active_sessions': active_sessions,
        'consents': PatientConsent.objects.select_related('patient').order_by('-created_at')[:50],
        'patients': Patient.objects.order_by('full_name'),
        'active_count': len(active_sessions),
        'login_events': LoginEvent.objects.filter(Q(user=request.user) | Q(username=request.user.username)).order_by('-created_at')[:30],
    }
    return render(request, 'core/security.html', context)


@login_required
@require_POST
def mfa_action(request, action):
    security, _ = UserSecurity.objects.get_or_create(user=request.user)
    if action == 'start':
        secret = pyotp.random_base32()
        security.encrypted_totp_secret = _fernet().encrypt(secret.encode()).decode()
        security.mfa_enabled = False
        security.save(update_fields=['encrypted_totp_secret', 'mfa_enabled'])
        messages.success(request, 'Authenticator setup created. Confirm the current code to enable MFA.')
    elif action == 'confirm':
        if not security.encrypted_totp_secret:
            messages.error(request, 'Start MFA setup first.')
        else:
            secret = _fernet().decrypt(security.encrypted_totp_secret.encode()).decode()
            if pyotp.TOTP(secret).verify(request.POST.get('code', ''), valid_window=1):
                security.mfa_enabled = True
                security.save(update_fields=['mfa_enabled'])
                messages.success(request, 'Multi-factor authentication enabled.')
            else:
                messages.error(request, 'Authenticator code was not valid.')
    elif action == 'disable':
        security.mfa_enabled = False
        security.encrypted_totp_secret = ''
        security.save(update_fields=['mfa_enabled', 'encrypted_totp_secret'])
        messages.success(request, 'Multi-factor authentication disabled.')
    else:
        return HttpResponse('Unknown MFA action.', status=404)
    return redirect('security_centre')


@login_required
@require_POST
def record_consent(request):
    patient = get_object_or_404(Patient, pk=request.POST['patient'])
    PatientConsent.objects.create(
        patient=patient, consent_type=request.POST['consent_type'].strip(),
        granted=request.POST.get('granted') == 'on',
        details=request.POST.get('purpose', '').strip(),
    )
    AuditLog.objects.create(actor=request.user, action='record_consent', entity='patient',
                            entity_id=str(patient.pk), ip_address=request.META.get('REMOTE_ADDR'))
    messages.success(request, 'Patient consent recorded.')
    return redirect('security_centre')


@login_required
@require_POST
def revoke_session(request, key):
    session = get_object_or_404(Session, session_key=key)
    data = session.get_decoded()
    if str(data.get('_auth_user_id')) != str(request.user.pk):
        return HttpResponse('Forbidden', status=403)
    session.delete()
    return redirect('security_centre')


@login_required
@require_POST
def revoke_other_sessions(request):
    for session in Session.objects.filter(expire_date__gt=timezone.now()):
        data = session.get_decoded()
        if str(data.get('_auth_user_id')) == str(request.user.pk) and session.session_key != request.session.session_key:
            session.delete()
    return redirect('security_centre')


@login_required
@require_POST
def revoke_all_sessions(request):
    current_key = request.session.session_key
    for session in Session.objects.filter(expire_date__gt=timezone.now()):
        data = session.get_decoded()
        if str(data.get('_auth_user_id')) == str(request.user.pk):
            session.delete()
    logout(request)
    return redirect('login')


@login_required
@require_POST
def export_patient(request):
    patient = get_object_or_404(Patient, pk=request.POST['patient'])
    purpose = request.POST.get('purpose', '').strip()
    consent = PatientConsent.objects.filter(patient=patient, consent_type='data_export', granted=True).order_by('-created_at').first()
    if not consent:
        messages.error(request, 'An active data_export consent is required before exporting this patient record.')
        return redirect('security_centre')
    if not purpose:
        messages.error(request, 'Enter the export purpose.')
        return redirect('security_centre')
    data = {
        'patient': {'code': patient.patient_code, 'name': patient.full_name, 'date_of_birth': patient.date_of_birth.isoformat(),
                    'gender': patient.gender, 'phone': patient.phone, 'email': patient.email},
        'appointments': list(patient.appointment_set.values('scheduled_at', 'status', 'reason', 'token_number')),
        'consultations': list(Consultation.objects.filter(appointment__patient=patient).values(
            'symptoms', 'vitals', 'diagnosis', 'examination', 'treatment_plan', 'follow_up_date')),
    }
    AuditLog.objects.create(actor=request.user, action='export', entity='patient', entity_id=str(patient.pk),
                            details=purpose, ip_address=request.META.get('REMOTE_ADDR'))
    response = HttpResponse(json.dumps(data, default=str, indent=2), content_type='application/json')
    response['Content-Disposition'] = f'attachment; filename="{patient.patient_code}-export.json"'
    return response


@login_required
def profile(request):
    if request.method == 'POST':
        request.user.first_name = request.POST.get('first_name', '').strip()
        request.user.last_name = request.POST.get('last_name', '').strip()
        request.user.email = request.POST.get('email', '').strip()
        request.user.save(update_fields=['first_name', 'last_name', 'email'])
        messages.success(request, 'Profile updated.')
        return redirect('profile')
    return render(request, 'core/profile.html', {
        'sessions': _sessions_for_user(request.user),
        'login_events': LoginEvent.objects.filter(Q(user=request.user) | Q(username=request.user.username)).order_by('-created_at')[:30],
    })


def _sessions_for_user(user):
    found = []
    for session in Session.objects.filter(expire_date__gt=timezone.now()):
        data = session.get_decoded()
        if str(data.get('_auth_user_id')) == str(user.pk):
            found.append(session)
    return found


@login_required
def revenue(request):
    today = timezone.localdate()
    payments = Payment.objects.select_related('bill__patient').order_by('-created_at')
    return render(request, 'core/revenue.html', {
        'payments': payments[:100],
        'today_revenue': Payment.objects.filter(created_at__date=today).aggregate(total=Sum('amount'))['total'] or 0,
        'month_revenue': Payment.objects.filter(created_at__date__gte=today.replace(day=1)).aggregate(total=Sum('amount'))['total'] or 0,
        'outstanding': Bill.objects.exclude(status='Paid').aggregate(total=Sum('amount') - Sum('paid_amount'))['total'] or 0,
    })


@login_required
def payments(request):
    return render(request, 'core/payments.html', {
        'payments': Payment.objects.select_related('bill__patient').order_by('-created_at')[:100],
    })


@csrf_exempt
def whatsapp_webhook(request):
    verify_token = os.getenv('WHATSAPP_VERIFY_TOKEN', '')
    if request.method == 'GET':
        if not verify_token:
            return HttpResponse('Webhook verification is not configured.', status=503)
        if (request.GET.get('hub.mode') == 'subscribe'
                and hmac.compare_digest(request.GET.get('hub.verify_token', ''), verify_token)):
            return HttpResponse(request.GET.get('hub.challenge', ''))
        return HttpResponse('Forbidden', status=403)
    if request.method != 'POST':
        return HttpResponse(status=405)
    app_secret = os.getenv('WHATSAPP_APP_SECRET', '')
    if not app_secret:
        return HttpResponse('Webhook signature validation is not configured.', status=503)
    signature = request.headers.get('X-Hub-Signature-256', '')
    expected = 'sha256=' + hmac.new(app_secret.encode(), request.body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return HttpResponse('Invalid signature', status=403)
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponse('Invalid JSON payload.', status=400)
    if not isinstance(payload, dict):
        return HttpResponse('Invalid JSON payload.', status=400)

    entries = payload.get('entry', [])
    if not isinstance(entries, list):
        return HttpResponse('Invalid webhook structure.', status=400)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get('changes', [])
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get('value', {})
            if not isinstance(value, dict):
                continue
            statuses = value.get('statuses', [])
            if not isinstance(statuses, list):
                statuses = []
            for status in statuses:
                if not isinstance(status, dict):
                    continue
                message = WhatsAppMessage.objects.filter(
                    message_id=status.get('id'), direction='outbound',
                ).first()
                if message and status.get('status') in ('delivered', 'read', 'failed'):
                    message.status = status['status']
                    if status['status'] == 'failed':
                        message.last_error = json.dumps(status.get('errors', []))
                    message.save(update_fields=['status', 'last_error'])
            inbound_messages = value.get('messages', [])
            if not isinstance(inbound_messages, list):
                inbound_messages = []
            for inbound in inbound_messages:
                if not isinstance(inbound, dict):
                    continue
                sender = normalize_phone(inbound.get('from', ''))
                message_id = inbound.get('id')
                if not sender or not message_id:
                    continue
                text_payload = inbound.get('text', {})
                message = text_payload.get('body', '') if isinstance(text_payload, dict) else ''
                if not message:
                    interactive = inbound.get('interactive', {})
                    if not isinstance(interactive, dict):
                        interactive = {}
                    button = inbound.get('button', {})
                    if not isinstance(button, dict):
                        button = {}
                    button_reply = interactive.get('button_reply', {})
                    list_reply = interactive.get('list_reply', {})
                    if not isinstance(button_reply, dict):
                        button_reply = {}
                    if not isinstance(list_reply, dict):
                        list_reply = {}
                    message = (
                        button_reply.get('title')
                        or list_reply.get('title')
                        or button.get('text', '')
                    )
                with transaction.atomic():
                    conversation, _ = WhatsAppConversation.objects.select_for_update().get_or_create(
                        phone=sender,
                    )
                    conversation.status = 'open'
                    inbound_message, created = WhatsAppMessage.objects.get_or_create(
                        message_id=message_id,
                        defaults={
                            'recipient': sender,
                            'template_name': '',
                            'body': message,
                            'direction': 'inbound',
                            'status': 'received',
                            'conversation': conversation,
                        },
                    )
                    if created and inbound_message.direction == 'inbound':
                        process_whatsapp_inbound(conversation, message)
    return JsonResponse({'status': 'received'})
