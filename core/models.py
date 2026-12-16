from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Patient(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    patient_code = models.CharField(max_length=20, unique=True)
    full_name = models.CharField(max_length=150)
    date_of_birth = models.DateField()
    gender = models.CharField(max_length=20)
    phone = models.CharField(max_length=20)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.patient_code} - {self.full_name}"


class Department(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name


class Doctor(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    department = models.ForeignKey(Department, on_delete=models.PROTECT)
    specialization = models.CharField(max_length=120)
    qualification = models.CharField(max_length=120, blank=True)
    consultation_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"Dr. {self.user.get_full_name() or self.user.username}"


class DoctorAvailability(models.Model):
    WEEKDAYS = [
        (0, 'Monday'), (1, 'Tuesday'), (2, 'Wednesday'), (3, 'Thursday'),
        (4, 'Friday'), (5, 'Saturday'), (6, 'Sunday'),
    ]
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name='availability')
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAYS)
    starts_at = models.TimeField()
    ends_at = models.TimeField()
    slot_minutes = models.PositiveSmallIntegerField(default=30)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ('weekday', 'starts_at')
        constraints = [
            models.UniqueConstraint(fields=('doctor', 'weekday', 'starts_at'), name='unique_doctor_availability_start'),
        ]

    def clean(self):
        if self.ends_at <= self.starts_at:
            raise ValidationError({'ends_at': 'The closing time must be after the opening time.'})
        if self.slot_minutes < 5:
            raise ValidationError({'slot_minutes': 'Appointment slots must be at least five minutes long.'})
        if self.active and DoctorAvailability.objects.filter(
            doctor=self.doctor, weekday=self.weekday, active=True,
            starts_at__lt=self.ends_at, ends_at__gt=self.starts_at,
        ).exclude(pk=self.pk).exists():
            raise ValidationError('This availability overlaps another schedule for the doctor.')


class Appointment(models.Model):
    STATUS_CHOICES = [
        ('Booked', 'Booked'), ('Checked-In', 'Checked-In'), ('In Consultation', 'In Consultation'),
        ('Completed', 'Completed'), ('Cancelled', 'Cancelled'), ('No Show', 'No Show'),
    ]
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT)
    scheduled_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Booked')
    token_number = models.PositiveIntegerField()
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['doctor', 'scheduled_at'], condition=models.Q(status__in=['Booked', 'Checked-In', 'In Consultation']), name='unique_active_doctor_slot')
        ]

    def __str__(self):
        return f"{self.token_number} - {self.patient.full_name}"


class QueueEntry(models.Model):
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE)
    status = models.CharField(max_length=20, default='Waiting')
    called_at = models.DateTimeField(null=True, blank=True)


class Consultation(models.Model):
    appointment = models.OneToOneField(Appointment, on_delete=models.PROTECT)
    symptoms = models.TextField(blank=True)
    vitals = models.TextField(blank=True)
    diagnosis = models.TextField()
    examination = models.TextField(blank=True)
    treatment_plan = models.TextField(blank=True)
    follow_up_date = models.DateField(null=True, blank=True)
    completed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class Prescription(models.Model):
    consultation = models.ForeignKey(Consultation, on_delete=models.CASCADE)
    medicine_name = models.CharField(max_length=150)
    strength = models.CharField(max_length=50, blank=True)
    dose = models.CharField(max_length=100)
    frequency = models.CharField(max_length=100)
    duration = models.CharField(max_length=100)
    instructions = models.TextField(blank=True)
    approved = models.BooleanField(default=True)


class Bill(models.Model):
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    appointment = models.ForeignKey(Appointment, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    status = models.CharField(max_length=20, default='Unpaid')
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def balance(self):
        return self.amount - self.paid_amount


class Payment(models.Model):
    bill = models.ForeignKey(Bill, on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    method = models.CharField(max_length=30, default='Cash')
    reference = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Notification(models.Model):
    CHANNEL_CHOICES = [('email', 'Email'), ('sms', 'SMS'), ('whatsapp', 'WhatsApp')]
    STATUS_CHOICES = [('pending', 'Pending'), ('sent', 'Sent'), ('failed', 'Failed')]
    event = models.CharField(max_length=100)
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    recipient = models.CharField(max_length=150)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    scheduled_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)


class AuditLog(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=100)
    entity = models.CharField(max_length=100)
    entity_id = models.CharField(max_length=100, blank=True)
    details = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class LoginAttempt(models.Model):
    email = models.CharField(max_length=150)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    failed_count = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class PatientConsent(models.Model):
    patient = models.ForeignKey(Patient, on_delete=models.CASCADE)
    consent_type = models.CharField(max_length=100)
    granted = models.BooleanField(default=False)
    details = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PrescriptionSafetyRule(models.Model):
    RULE_TYPES = [('allergy', 'Allergy'), ('interaction', 'Interaction'), ('duplicate', 'Duplicate'), ('dose', 'Dose')]
    rule_type = models.CharField(max_length=20, choices=RULE_TYPES)
    medicine_name = models.CharField(max_length=150)
    related_medicine = models.CharField(max_length=150, blank=True)
    dose_limit = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    severity = models.CharField(max_length=20, default='warning')
    active = models.BooleanField(default=True)


class PrescriptionSafetyCheck(models.Model):
    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE)
    rule = models.ForeignKey(PrescriptionSafetyRule, on_delete=models.PROTECT)
    blocked = models.BooleanField(default=False)
    acknowledgement = models.TextField(blank=True)
    acknowledged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class WhatsAppMessage(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'), ('sent', 'Sent'), ('failed', 'Failed'),
        ('received', 'Received'), ('delivered', 'Delivered'), ('read', 'Read'),
        ('cancelled', 'Cancelled'),
    ]
    DIRECTION_CHOICES = [('inbound', 'Inbound'), ('outbound', 'Outbound')]
    recipient = models.CharField(max_length=30)
    template_name = models.CharField(max_length=100)
    payload = models.JSONField(default=dict)
    body = models.TextField(blank=True)
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES, default='outbound')
    message_id = models.CharField(max_length=150, unique=True, null=True, blank=True)
    appointment = models.ForeignKey(
        'Appointment', on_delete=models.SET_NULL, null=True, blank=True, related_name='whatsapp_messages',
    )
    conversation = models.ForeignKey(
        'WhatsAppConversation', on_delete=models.SET_NULL, null=True, blank=True, related_name='messages',
    )
    scheduled_at = models.DateTimeField(default=timezone.now)
    dedupe_key = models.CharField(max_length=150, unique=True, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)


class WhatsAppConversation(models.Model):
    STATUS_CHOICES = [('open', 'Open'), ('resolved', 'Resolved')]
    phone = models.CharField(max_length=30, unique=True)
    patient = models.ForeignKey(
        'Patient', on_delete=models.SET_NULL, null=True, blank=True, related_name='whatsapp_conversations',
    )
    state = models.CharField(max_length=40, default='department')
    data = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='open')
    last_activity = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Medicine(models.Model):
    name = models.CharField(max_length=150)
    category = models.CharField(max_length=100, blank=True)
    unit = models.CharField(max_length=30, default='tablets')
    reorder_level = models.PositiveIntegerField(default=10)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class StockLot(models.Model):
    medicine = models.ForeignKey(Medicine, on_delete=models.PROTECT)
    lot_number = models.CharField(max_length=100)
    quantity = models.PositiveIntegerField(default=0)
    expiry_date = models.DateField()
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)


class LabTest(models.Model):
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30, unique=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0)


class LabOrder(models.Model):
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    test = models.ForeignKey(LabTest, on_delete=models.PROTECT)
    accession_number = models.CharField(max_length=50, unique=True)
    status = models.CharField(max_length=30, default='Ordered')
    result = models.TextField(blank=True)
    reviewed = models.BooleanField(default=False)
    sample_collected_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class InsuranceProvider(models.Model):
    name = models.CharField(max_length=150, unique=True)
    payer_code = models.CharField(max_length=50, blank=True)
    contact_phone = models.CharField(max_length=30, blank=True)
    contact_email = models.EmailField(blank=True)


class InsurancePolicy(models.Model):
    patient = models.ForeignKey(Patient, on_delete=models.CASCADE)
    provider = models.ForeignKey(InsuranceProvider, on_delete=models.PROTECT)
    policy_number = models.CharField(max_length=100)
    member_id = models.CharField(max_length=100, blank=True)
    plan_name = models.CharField(max_length=120, blank=True)
    coverage_limit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    valid_from = models.DateField(null=True, blank=True)
    valid_until = models.DateField(null=True, blank=True)
    active = models.BooleanField(default=True)


class InsuranceClaim(models.Model):
    STATUS_CHOICES = [('Draft', 'Draft'), ('Submitted', 'Submitted'), ('Approved', 'Approved'),
                      ('Partially Approved', 'Partially Approved'), ('Rejected', 'Rejected'), ('Settled', 'Settled')]
    bill = models.ForeignKey(Bill, on_delete=models.PROTECT)
    policy = models.ForeignKey(InsurancePolicy, on_delete=models.PROTECT)
    claim_number = models.CharField(max_length=40, unique=True, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='Draft')
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    approved_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class AIInsight(models.Model):
    STATUS_CHOICES = [('Pending Review', 'Pending Review'), ('Accepted', 'Accepted'), ('Dismissed', 'Dismissed')]
    insight_type = models.CharField(max_length=60, default='operations')
    patient = models.ForeignKey(Patient, on_delete=models.SET_NULL, null=True, blank=True)
    title = models.CharField(max_length=150)
    description = models.TextField()
    confidence = models.DecimalField(max_digits=5, decimal_places=2)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='Pending Review')
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Bed(models.Model):
    ward = models.CharField(max_length=100)
    bed_number = models.CharField(max_length=30, unique=True)
    occupied = models.BooleanField(default=False)


class Admission(models.Model):
    TYPE_CHOICES = [('PLANNED', 'PLANNED'), ('EMERGENCY', 'EMERGENCY')]
    APPROVAL_CHOICES = [('Pending', 'Pending'), ('Approved', 'Approved'), ('Rejected', 'Rejected'), ('Not Required', 'Not Required')]
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    bed = models.ForeignKey(Bed, on_delete=models.PROTECT)
    doctor = models.ForeignKey(Doctor, on_delete=models.SET_NULL, null=True, blank=True)
    admission_number = models.CharField(max_length=40, unique=True, blank=True)
    admission_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='PLANNED')
    expected_discharge = models.DateField(null=True, blank=True)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=30, default='Admitted')
    approval_required = models.BooleanField(default=False)
    approval_status = models.CharField(max_length=20, choices=APPROVAL_CHOICES, default='Not Required')
    diagnosis = models.TextField(blank=True)
    admitted_at = models.DateTimeField(auto_now_add=True)
    discharged_at = models.DateTimeField(null=True, blank=True)


class SurgerySchedule(models.Model):
    STATUS_CHOICES = [('Scheduled', 'Scheduled'), ('In Progress', 'In Progress'), ('Completed', 'Completed'), ('Cancelled', 'Cancelled')]
    admission = models.ForeignKey(Admission, on_delete=models.CASCADE, related_name='surgeries')
    title = models.CharField(max_length=150)
    surgeon = models.ForeignKey(Doctor, on_delete=models.SET_NULL, null=True, blank=True)
    scheduled_at = models.DateTimeField()
    operating_room = models.CharField(max_length=60, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Scheduled')


class RadiologyOrder(models.Model):
    STATUS_CHOICES = [('Ordered', 'Ordered'), ('In Progress', 'In Progress'), ('Report Ready', 'Report Ready'), ('Reviewed', 'Reviewed')]
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    admission = models.ForeignKey(Admission, on_delete=models.SET_NULL, null=True, blank=True)
    modality = models.CharField(max_length=80)
    body_site = models.CharField(max_length=120)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Ordered')
    report = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class NursingNote(models.Model):
    admission = models.ForeignKey(Admission, on_delete=models.CASCADE, related_name='nursing_notes')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    note = models.TextField()
    recorded_at = models.DateTimeField(auto_now_add=True)


class NurseShift(models.Model):
    nurse = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    ward = models.CharField(max_length=100)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    is_open = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PlatformAlert(models.Model):
    SEVERITIES = [('Info', 'Info'), ('Warning', 'Warning'), ('Critical', 'Critical')]
    severity = models.CharField(max_length=20, choices=SEVERITIES, default='Info')
    title = models.CharField(max_length=150)
    category = models.CharField(max_length=60, default='platform')
    status = models.CharField(max_length=20, default='Open')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)


class PerformanceRun(models.Model):
    scenario = models.CharField(max_length=150)
    patients = models.PositiveIntegerField(default=0)
    users = models.PositiveIntegerField(default=0)
    requests = models.PositiveIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    requests_per_second = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    median_ms = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    p95_ms = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    recommendation = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class UserSecurity(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    encrypted_totp_secret = models.TextField(blank=True)
    mfa_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class LoginEvent(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    username = models.CharField(max_length=150)
    success = models.BooleanField(default=False)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
