export const API_BASE_URL =
  import.meta.env.VITE_API_URL || "http://localhost:8000";
const TOKEN_KEY = "doctorly_access_token";

export type UserRole = "patient" | "staff";
export type AppointmentStatus =
  | "pending_approval"
  | "confirmed"
  | "cancelled"
  | "completed";

export interface User {
  id: string;
  email: string;
  role: UserRole;
  is_active: boolean;
  created_at: string;
}

export interface AuthToken {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface Doctor {
  id: string;
  display_name: string;
  specialty: string;
  is_active: boolean;
}

export interface AvailabilitySlot {
  id: string;
  doctor_id: string;
  starts_at: string;
  ends_at: string;
  doctor?: Doctor;
}

export interface Appointment {
  id: string;
  patient_id: string;
  availability_slot_id: string;
  status: AppointmentStatus;
  is_flagged: boolean;
  flag_reason: string | null;
  created_at: string;
  updated_at: string;
  availability_slot: AvailabilitySlot;
  patient_profile?: {
    user_id: string;
    full_name: string;
    date_of_birth: string | null;
    phone_number: string | null;
  };
}

export type PendingAction = "book" | "cancel" | "reschedule";
export type AppointmentAction = "booked" | "cancelled" | "rescheduled";

export interface ChatResult {
  intent: "faq" | "booking" | "emergency" | "clarifying";
  response: string;
  retrieved_context: Array<{ title: string; content: string; source: string }>;
  available_slots: Array<Record<string, string>>;
  appointment_id?: string;
  awaiting_confirmation?: boolean;
  pending_slot_id?: string;
  pending_action?: PendingAction;
  appointment_action?: AppointmentAction;
  status?: string;
}

export interface Conversation {
  id: string;
  title: string | null;
  review_status: "active" | "pending_review";
  created_at: string;
  updated_at: string;
}

export interface ConversationMessage {
  id: string;
  role: "user" | "assistant" | "staff";
  content: string;
  metadata_json: Record<string, unknown>;
  created_at: string;
}

export interface ConversationDetail {
  conversation: Conversation;
  messages: ConversationMessage[];
}

export interface ChatStreamResult {
  conversation_id: string;
  message: ConversationMessage;
  result: ChatResult;
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export const tokenStorage = {
  get: () => localStorage.getItem(TOKEN_KEY),
  set: (token: string) => localStorage.setItem(TOKEN_KEY, token),
  clear: () => localStorage.removeItem(TOKEN_KEY),
};

async function errorMessage(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail)) {
      return body.detail
        .map((item) =>
          typeof item === "object" && item !== null && "msg" in item
            ? String(item.msg)
            : String(item),
        )
        .join(", ");
    }
    return `Request failed (${response.status})`;
  } catch {
    return `Request failed (${response.status})`;
  }
}

export async function apiRequest<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const headers = new Headers(options.headers);
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const token = tokenStorage.get();
  if (token) headers.set("Authorization", `Bearer ${token}`);

  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...options,
    headers,
  });
  if (!response.ok) {
    throw new ApiError(await errorMessage(response), response.status);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export const api = {
  login: (email: string, password: string) =>
    apiRequest<AuthToken>("/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),
  register: (input: {
    email: string;
    password: string;
    full_name: string;
    phone_number?: string;
  }) =>
    apiRequest<User>("/register", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  me: () => apiRequest<User>("/me"),
  doctors: () => apiRequest<Doctor[]>("/doctors"),
  slots: () => apiRequest<AvailabilitySlot[]>("/slots"),
  appointments: (
    filters: { status?: AppointmentStatus; when?: "all" | "upcoming" | "past" } = {},
  ) => {
    const params = new URLSearchParams();
    if (filters.status) params.set("status", filters.status);
    if (filters.when) params.set("when", filters.when);
    const query = params.toString();
    return apiRequest<Appointment[]>(`/appointments${query ? `?${query}` : ""}`);
  },
  book: (availabilitySlotId: string) =>
    apiRequest<Appointment>("/appointments", {
      method: "POST",
      body: JSON.stringify({ availability_slot_id: availabilitySlotId }),
    }),
  staffAppointments: (flaggedOnly = false) =>
    apiRequest<Appointment[]>(
      `/staff/appointments${flaggedOnly ? "?flagged_only=true" : ""}`,
    ),
  conversations: () => apiRequest<Conversation[]>("/conversations"),
  createConversation: () =>
    apiRequest<Conversation>("/conversations", {
      method: "POST",
      body: JSON.stringify({}),
    }),
  conversation: (id: string) =>
    apiRequest<ConversationDetail>(`/conversations/${id}`),
  deleteConversation: (id: string) =>
    apiRequest<void>(`/conversations/${id}`, { method: "DELETE" }),
  confirmBooking: (conversationId: string, pendingSlotId: string) =>
    streamBookingConfirmation(conversationId, generateClientMessageId(), pendingSlotId),
  updateStaffAppointment: (
    id: string,
    changes: { status?: AppointmentStatus; is_flagged?: boolean },
  ) =>
    apiRequest<Appointment>(`/staff/appointments/${id}`, {
      method: "PATCH",
      body: JSON.stringify(changes),
    }),
};

function generateClientMessageId(): string {
  return crypto.randomUUID();
}

function decodeSseFrame(
  frame: string,
): { event: string; data: string } | undefined {
  const lines = frame.split(/\r?\n/);
  let event = "message";
  const data: string[] = [];
  for (const line of lines) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
  }
  if (data.length === 0) return undefined;
  let value = data.join("\n");

  // Some SSE implementations encode an event frame inside the data field.
  if (value.startsWith("event:")) {
    const embedded = decodeSseFrame(value);
    if (embedded) return embedded;
  }
  if (value.startsWith("{")) {
    try {
      const payload = JSON.parse(value) as { event?: unknown; data?: unknown };
      if (typeof payload.event === "string" && "data" in payload) {
        event = payload.event;
        value =
          typeof payload.data === "string"
            ? payload.data
            : JSON.stringify(payload.data);
      }
    } catch {
      // The event payload may be plain text rather than JSON.
    }
  }
  return { event, data: value };
}

export async function streamConversationMessage(
  conversationId: string,
  clientMessageId: string,
  message: string,
  onText: (text: string) => void,
  signal?: AbortSignal,
): Promise<ChatStreamResult> {
  const token = tokenStorage.get();
  const response = await fetch(
    `${API_BASE_URL}/conversations/${conversationId}/messages`,
    {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify({
      client_message_id: clientMessageId,
      message,
    }),
    signal,
    },
  );
  if (!response.ok) {
    throw new ApiError(await errorMessage(response), response.status);
  }
  if (!response.body) throw new Error("Chat stream response has no body");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let streamed: ChatStreamResult | undefined;
  let streamedConversationId = conversationId;
  let complete = false;

  const processFrame = (frame: string) => {
    const parsed = decodeSseFrame(frame);
    if (!parsed) return;
    if (parsed.event === "error") {
      let detail = "The assistant could not complete this request.";
      try {
        const value = JSON.parse(parsed.data) as { detail?: string };
        if (typeof value.detail === "string") detail = value.detail;
      } catch {
        detail = parsed.data || detail;
      }
      throw new Error(detail);
    }
    if (parsed.event === "conversation") {
      const payload = JSON.parse(parsed.data) as {
        conversation_id?: unknown;
      };
      if (typeof payload.conversation_id === "string") {
        streamedConversationId = payload.conversation_id;
      }
      return;
    }
    if (parsed.event === "token") {
      let tokenText = parsed.data;
      try {
        const value = JSON.parse(parsed.data) as
          | string
          | { token?: string; data?: string };
        tokenText =
          typeof value === "string"
            ? value
            : (value.token ?? value.data ?? tokenText);
      } catch {
        // Token events are commonly plain text.
      }
      onText(tokenText);
      return;
    }
    if (parsed.event === "message") {
      const payload = JSON.parse(parsed.data) as {
        conversation_id?: string;
        message?: ConversationMessage;
        result?: Partial<ChatResult>;
      };
      if (!payload.message || typeof payload.message.content !== "string") {
        throw new Error("The assistant returned an invalid message");
      }
      streamedConversationId = payload.conversation_id ?? streamedConversationId;
      const result: ChatResult = {
        intent: payload.result?.intent ?? "clarifying",
        response: payload.message.content,
        retrieved_context: payload.result?.retrieved_context ?? [],
        available_slots: payload.result?.available_slots ?? [],
        appointment_id: payload.result?.appointment_id,
        awaiting_confirmation: payload.result?.awaiting_confirmation,
        pending_slot_id: payload.result?.pending_slot_id,
        pending_action: payload.result?.pending_action,
        appointment_action: payload.result?.appointment_action,
        status: payload.result?.status,
      };
      streamed = {
        conversation_id: streamedConversationId,
        message: payload.message,
        result,
      };
      onText(result.response);
      return;
    }
    if (parsed.event === "done") {
      complete = true;
    }
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let boundary = buffer.search(/\r?\n\r?\n/);
      while (boundary !== -1) {
        const separator =
          buffer.slice(boundary).match(/^\r?\n\r?\n/)?.[0] ?? "\n\n";
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + separator.length);
        processFrame(frame);
        boundary = buffer.search(/\r?\n\r?\n/);
      }
      if (done) break;
    }
    if (buffer.trim()) processFrame(buffer);
  } finally {
    reader.releaseLock();
  }

  if (!complete || !streamed) {
    throw new Error("The assistant stream ended before it completed");
  }
  return streamed;
}

export async function streamBookingConfirmation(
  conversationId: string,
  clientMessageId: string,
  pendingSlotId: string,
): Promise<ChatStreamResult> {
  const token = tokenStorage.get();
  const response = await fetch(
    `${API_BASE_URL}/conversations/${conversationId}/booking-confirmation`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({
        client_message_id: clientMessageId,
        pending_slot_id: pendingSlotId,
      }),
    },
  );
  if (!response.ok) throw new ApiError(await errorMessage(response), response.status);
  if (!response.body) throw new Error("Chat stream response has no body");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result: ChatStreamResult | undefined;
  for (;;) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value, { stream: !done });
    let boundary = buffer.search(/\r?\n\r?\n/);
    while (boundary !== -1) {
      const separator = buffer.slice(boundary).match(/^\r?\n\r?\n/)?.[0] ?? "\n\n";
      const frame = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + separator.length);
      const parsed = decodeSseFrame(frame);
      if (parsed?.event === "error") {
        const payload = JSON.parse(parsed.data) as { detail?: string };
        throw new Error(payload.detail ?? "The booking confirmation failed");
      }
      if (parsed?.event === "message") {
        const payload = JSON.parse(parsed.data) as {
          conversation_id: string;
          message: ConversationMessage;
          result: Partial<ChatResult>;
        };
        result = {
          conversation_id: payload.conversation_id,
          message: payload.message,
          result: {
            intent: payload.result.intent ?? "booking",
            response: payload.message.content,
            retrieved_context: payload.result.retrieved_context ?? [],
            available_slots: payload.result.available_slots ?? [],
            appointment_id: payload.result.appointment_id,
            awaiting_confirmation: payload.result.awaiting_confirmation,
            pending_slot_id: payload.result.pending_slot_id,
            pending_action: payload.result.pending_action,
            appointment_action: payload.result.appointment_action,
            status: payload.result.status,
          },
        };
      }
      boundary = buffer.search(/\r?\n\r?\n/);
    }
    if (done) break;
  }
  reader.releaseLock();
  if (!result) throw new Error("The booking confirmation ended before completion");
  return result;
}
