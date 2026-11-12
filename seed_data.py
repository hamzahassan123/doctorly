from doctorly.db.session import SessionLocal
from doctorly.models.entities import Doctor, AvailabilitySlot
from datetime import datetime, timedelta, UTC

db = SessionLocal()

# Check karein ke doctor pehle se hai ya nahi
doctor = db.query(Doctor).filter_by(display_name="Dr. Ayesha Farooq").first()
if not doctor:
    doctor = Doctor(display_name="Dr. Ayesha Farooq", specialty="Cardiology")
    db.add(doctor)
    db.commit()
    db.refresh(doctor)

# Agar slots nahi hain toh banao
if not db.query(AvailabilitySlot).filter_by(doctor_id=doctor.id).first():
    now = datetime.now(UTC)
    for i in range(1, 7):
        start_time = now + timedelta(days=i, hours=10)
        end_time = start_time + timedelta(minutes=30)
        
        slot = AvailabilitySlot(
            doctor_id=doctor.id,
            starts_at=start_time,
            ends_at=end_time
        )
        db.add(slot)
    db.commit()
    print("Successfully added Doctor and Slots")
else:
    print("Slots already exist for this doctor")