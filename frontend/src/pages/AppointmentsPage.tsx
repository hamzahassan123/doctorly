import { useQuery } from "@tanstack/react-query";
import { CalendarDays, Clock3, MessageCircle, Stethoscope } from "lucide-react";
import { Link } from "react-router-dom";
import { api, type Appointment } from "../lib/api";

function formatDate(value: string) {
  return new Intl.DateTimeFormat(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  }).format(new Date(value));
}

function formatTime(value: string) {
  return new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(
    new Date(value),
  );
}

function AppointmentCard({ appointment }: { appointment: Appointment }) {
  const slot = appointment.availability_slot;
  const startsAt = new Date(slot.starts_at);
  return (
    <article className="appointment-card">
      <div className="appointment-date">
        <span>{new Intl.DateTimeFormat(undefined, { month: "short" }).format(startsAt)}</span>
        <strong>{new Intl.DateTimeFormat(undefined, { day: "2-digit" }).format(startsAt)}</strong>
      </div>
      <div className="appointment-details">
        <strong>{slot.doctor?.display_name ?? "Doctor appointment"}</strong>
        <span>
          <Stethoscope size={12} /> {slot.doctor?.specialty ?? "Outpatient visit"}
        </span>
        <span>
          <Clock3 size={12} /> {formatDate(slot.starts_at)} – {formatTime(slot.ends_at)}
        </span>
      </div>
      <span className="status-pill status-confirmed">Confirmed</span>
    </article>
  );
}

export default function AppointmentsPage() {
  // Only booked (confirmed) visits that are still ahead. Cancelled and
  // rescheduled-away appointments stay in the history but are not shown here.
  const appointments = useQuery({
    queryKey: ["appointments", { status: "confirmed", when: "upcoming" }],
    queryFn: () => api.appointments({ status: "confirmed", when: "upcoming" }),
  });

  return (
    <section className="content-page">
      <header className="page-heading">
        <div>
          <p className="eyebrow">YOUR CARE</p>
          <h1>Appointments</h1>
          <p className="page-description">
            Your confirmed upcoming visits. To book, reschedule or cancel, ask the assistant.
          </p>
        </div>
        <div className="heading-icon"><CalendarDays size={22} /></div>
      </header>

      <section className="section-block">
        <div className="section-title">
          <div>
            <p className="eyebrow">UPCOMING</p>
            <h2>Confirmed appointments</h2>
          </div>
          <span className="count-pill">{appointments.data?.length ?? 0} booked</span>
        </div>
        {appointments.isPending ? (
          <div className="loading-card">Loading your appointments…</div>
        ) : appointments.isError ? (
          <div className="alert alert-error">{appointments.error.message}</div>
        ) : appointments.data.length === 0 ? (
          <div className="empty-card">
            <Clock3 size={24} />
            <strong>No upcoming appointments</strong>
            <span>Ask the assistant to find a time, for example "book a cardiologist next week".</span>
            <Link className="button button-primary" to="/chat">
              <MessageCircle size={15} /> Book with the assistant
            </Link>
          </div>
        ) : (
          <div className="appointment-list">
            {appointments.data.map((appointment) => (
              <AppointmentCard appointment={appointment} key={appointment.id} />
            ))}
          </div>
        )}
      </section>

      <section className="section-block">
        <div className="empty-card">
          <MessageCircle size={22} />
          <strong>Need to change a visit?</strong>
          <span>
            Try "reschedule my appointment with Dr. Khan to Friday afternoon" or "cancel my
            next appointment". Changes only happen after you press Confirm.
          </span>
          <Link className="button button-outline" to="/chat">
            Open the assistant
          </Link>
        </div>
      </section>
    </section>
  );
}
