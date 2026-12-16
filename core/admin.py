from django.contrib import admin
from .models import (
    Patient, Department, Doctor, DoctorAvailability, Appointment, QueueEntry, Consultation, Prescription,
    Bill, Payment, Notification, AuditLog, PatientConsent, Medicine, StockLot,
    LabTest, LabOrder, InsuranceProvider, InsurancePolicy, InsuranceClaim, AIInsight,
    Bed, Admission, SurgerySchedule, RadiologyOrder, NursingNote, NurseShift, PlatformAlert,
    PerformanceRun, UserSecurity, LoginEvent, WhatsAppMessage, WhatsAppConversation,
)

admin.site.register([
    Patient, Department, Doctor, DoctorAvailability, Appointment, QueueEntry, Consultation, Prescription,
    Bill, Payment, Notification, AuditLog, PatientConsent, Medicine, StockLot,
    LabTest, LabOrder, InsuranceProvider, InsurancePolicy, InsuranceClaim, AIInsight,
    Bed, Admission, SurgerySchedule, RadiologyOrder, NursingNote, NurseShift, PlatformAlert,
    PerformanceRun, UserSecurity, LoginEvent, WhatsAppMessage, WhatsAppConversation,
])
