import {
  ArrowUp,
  Bot,
  LoaderCircle,
  MessageCircle,
  Plus,
  ShieldCheck,
  Trash2,
  UserRound,
} from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useAuth } from "../context/AuthContext";
import {
  api,
  streamConversationMessage,
  type ChatResult,
  type Conversation,
  type ConversationMessage,
  type PendingAction,
} from "../lib/api";

// Button labels and the follow-up text for each kind of confirmation.
const CONFIRMATION_COPY: Record<
  PendingAction,
  { confirm: string; decline: string; declineMessage: string; confirmedMessage: string }
> = {
  book: {
    confirm: "Confirm booking",
    decline: "Cancel request",
    declineMessage: "cancel booking",
    confirmedMessage: "Confirmed appointment for the selected time.",
  },
  cancel: {
    confirm: "Confirm cancellation",
    decline: "Keep appointment",
    declineMessage: "never mind",
    confirmedMessage: "Confirmed cancelling the appointment.",
  },
  reschedule: {
    confirm: "Confirm new time",
    decline: "Keep current time",
    declineMessage: "never mind",
    confirmedMessage: "Confirmed moving the appointment to the new time.",
  },
};

function pendingAction(value: unknown): PendingAction | undefined {
  return value === "book" || value === "cancel" || value === "reschedule"
    ? value
    : undefined;
}

interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  result?: ChatResult;
}

interface FailedMessage {
  id: string;
  content: string;
}

function generateUUID(): string {
  return crypto.randomUUID();
}

function resultFromMetadata(
  message: ConversationMessage,
): ChatResult | undefined {
  const metadata = message.metadata_json;
  const intent = metadata.intent;
  if (
    intent !== "faq" &&
    intent !== "booking" &&
    intent !== "emergency" &&
    intent !== "clarifying"
  ) {
    return undefined;
  }
  const retrieved = metadata.retrieved_context;
  const slots = metadata.available_slots;
  return {
    intent,
    response: message.content,
    retrieved_context: Array.isArray(retrieved) ? retrieved : [],
    available_slots: Array.isArray(slots) ? slots : [],
    appointment_id:
      typeof metadata.appointment_id === "string"
        ? metadata.appointment_id
        : undefined,
    awaiting_confirmation: metadata.awaiting_confirmation === true,
    pending_slot_id:
      typeof metadata.pending_slot_id === "string"
        ? metadata.pending_slot_id
        : undefined,
    pending_action: pendingAction(metadata.pending_action),
    appointment_action:
      metadata.appointment_action === "booked" ||
      metadata.appointment_action === "cancelled" ||
      metadata.appointment_action === "rescheduled"
        ? metadata.appointment_action
        : undefined,
    status: typeof metadata.status === "string" ? metadata.status : undefined,
  };
}

function formatSlot(value: string) {
  return new Intl.DateTimeFormat(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZone: "Asia/Karachi",
  }).format(new Date(value));
}

function mapStoredMessage(message: ConversationMessage): ChatMessage {
  return {
    id: message.id,
    role: message.role === "user" ? "user" : "assistant",
    content: message.content,
    result: resultFromMetadata(message),
  };
}

export default function ChatPage() {
  const { user } = useAuth();
  const queryClient = useQueryClient();

  // Keep the Appointments tab in step after the agent books, cancels or
  // reschedules, so it never shows a stale list.
  function refreshAppointments(result: ChatResult) {
    if (!result.appointment_action) return;
    void queryClient.invalidateQueries({ queryKey: ["appointments"] });
    void queryClient.invalidateQueries({ queryKey: ["slots"] });
  }
  const storageKey = `doctorly_current_conversation_id:${user?.id ?? "unknown"}`;
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [conversationId, setConversationId] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const [error, setError] = useState("");
  const [failedMessage, setFailedMessage] = useState<FailedMessage | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    let active = true;
    async function loadHistory() {
      setLoadingHistory(true);
      setError("");
      try {
        const history = await api.conversations();
        if (!active) return;
        setConversations(history);
        const savedId = localStorage.getItem(storageKey);
        const selected =
          history.find((item) => item.id === savedId)?.id ??
          history[0]?.id ??
          "";
        if (!selected) {
          setConversationId("");
          setMessages([]);
          return;
        }
        const detail = await api.conversation(selected);
        if (!active) return;
        setConversationId(selected);
        setMessages(detail.messages.map(mapStoredMessage));
        localStorage.setItem(storageKey, selected);
      } catch (reason) {
        if (active) {
          setError(
            reason instanceof Error
              ? reason.message
              : "Unable to load conversation history",
          );
        }
      } finally {
        if (active) setLoadingHistory(false);
      }
    }
    void loadHistory();
    return () => {
      active = false;
      abortRef.current?.abort();
    };
  }, [storageKey]);

  // Show the latest exchange, not the first message: jump to the bottom once a
  // conversation has loaded (on refresh or when one is opened) and whenever a
  // message is added.
  useEffect(() => {
    if (loadingHistory) return;
    const transcript = scrollRef.current;
    if (!transcript) return;
    requestAnimationFrame(() =>
      transcript.scrollTo({ top: transcript.scrollHeight }),
    );
  }, [loadingHistory, conversationId, messages.length]);

  async function openConversation(id: string) {
    if (sending || loadingHistory) return;
    setError("");
    setLoadingHistory(true);
    try {
      const detail = await api.conversation(id);
      setConversationId(id);
      setMessages(detail.messages.map(mapStoredMessage));
      localStorage.setItem(storageKey, id);
    } catch (reason) {
      setError(
        reason instanceof Error ? reason.message : "Unable to open conversation",
      );
    } finally {
      setLoadingHistory(false);
    }
  }

  async function deleteConversation(conversation: Conversation) {
    if (sending || loadingHistory) return;
    const title = conversation.title || "New conversation";
    if (!window.confirm(`Delete "${title}"? This can't be undone.`)) return;
    setError("");
    try {
      await api.deleteConversation(conversation.id);
    } catch (reason) {
      setError(
        reason instanceof Error ? reason.message : "Unable to delete conversation",
      );
      return;
    }
    const remaining = conversations.filter((item) => item.id !== conversation.id);
    setConversations(remaining);
    if (conversation.id !== conversationId) return;
    // The open conversation was deleted: show the most recent one left, or an
    // empty chat if none remain.
    setFailedMessage(null);
    const next = remaining[0];
    if (next) {
      await openConversation(next.id);
    } else {
      setConversationId("");
      setMessages([]);
      localStorage.removeItem(storageKey);
    }
  }

  async function startConversation() {
    if (sending) return;
    setError("");
    setLoadingHistory(true);
    try {
      const conversation = await api.createConversation();
      setConversations((current) => [conversation, ...current]);
      setConversationId(conversation.id);
      setMessages([]);
      setFailedMessage(null);
      localStorage.setItem(storageKey, conversation.id);
    } catch (reason) {
      setError(
        reason instanceof Error
          ? reason.message
          : "Unable to start a conversation",
      );
    } finally {
      setLoadingHistory(false);
    }
  }

  async function sendMessage(
    text: string,
    clientMessageId = generateUUID(),
    retry = false,
  ) {
    if (!text.trim() || sending || user?.role !== "patient") return;
    let activeConversationId = conversationId;
    setError("");
    setFailedMessage(null);

    try {
      if (!activeConversationId) {
        const conversation = await api.createConversation();
        activeConversationId = conversation.id;
        setConversationId(conversation.id);
        setConversations((current) => [conversation, ...current]);
        localStorage.setItem(storageKey, conversation.id);
      }
    } catch (reason) {
      setError(
        reason instanceof Error
          ? reason.message
          : "Unable to start a conversation",
      );
      return;
    }

    const assistantId = `assistant-${clientMessageId}`;
    if (!retry) {
      setMessages((current) => [
        ...current,
        { id: clientMessageId, role: "user", content: text },
      ]);
    }
    setMessages((current) => [
      ...current,
      { id: assistantId, role: "assistant", content: "" },
    ]);
    setDraft("");
    setSending(true);
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const response = await streamConversationMessage(
        activeConversationId,
        clientMessageId,
        text,
        (content) => {
          setMessages((current) =>
            current.map((item) =>
              item.id === assistantId ? { ...item, content } : item,
            ),
          );
          requestAnimationFrame(() =>
            scrollRef.current?.scrollTo({
              top: scrollRef.current.scrollHeight,
              behavior: "smooth",
            }),
          );
        },
        controller.signal,
      );
      setMessages((current) =>
        current.map((item) =>
          item.id === assistantId
            ? {
                id: response.message.id,
                role: "assistant",
                content: response.message.content,
                result: response.result,
              }
            : item,
        ),
      );
      refreshAppointments(response.result);
      setConversations((current) => {
        const updated: Conversation = {
          id: response.conversation_id,
          title: current.find((item) => item.id === response.conversation_id)
            ?.title ?? text.slice(0, 160),
          review_status:
            response.result.status === "pending_review"
              ? "pending_review"
              : "active",
          created_at:
            current.find((item) => item.id === response.conversation_id)
              ?.created_at ?? new Date().toISOString(),
          updated_at: new Date().toISOString(),
        };
        return [
          updated,
          ...current.filter((item) => item.id !== updated.id),
        ];
      });
      setFailedMessage(null);
    } catch (reason) {
      setMessages((current) =>
        current.filter((item) => item.id !== assistantId),
      );
      setFailedMessage({ id: clientMessageId, content: text });
      setError(
        reason instanceof Error
          ? reason.message
          : "The chat request failed. You can retry it.",
      );
    } finally {
      abortRef.current = null;
      setSending(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const message = draft.trim();
    if (message) void sendMessage(message);
  }

  async function confirmBooking(pendingSlotId: string, action: PendingAction = "book") {
    if (sending || !conversationId) return;
    setError("");
    setSending(true);
    try {
      const response = await api.confirmBooking(conversationId, pendingSlotId);
      setMessages((current) => [
        ...current,
        {
          id: generateUUID(),
          role: "user",
          content: CONFIRMATION_COPY[action].confirmedMessage,
        },
        {
          id: response.message.id,
          role: "assistant",
          content: response.message.content,
          result: response.result,
        },
      ]);
      refreshAppointments(response.result);
    } catch (reason) {
      setError(
        reason instanceof Error ? reason.message : "Unable to confirm this request",
      );
    } finally {
      setSending(false);
    }
  }

  return (
    <section className="content-page chat-page">
      <header className="page-heading">
        <div>
          <p className="eyebrow">PATIENT SUPPORT</p>
          <h1>Care assistant</h1>
          <p className="page-description">
            Ask about hospital policies or find an appointment.
          </p>
        </div>
        <div className="secure-badge">
          <ShieldCheck size={16} /> Private conversation
        </div>
      </header>
      <section className="chat-layout">
        <aside className="conversation-sidebar" aria-label="Conversation history">
          <button
            className="new-conversation-button"
            type="button"
            onClick={() => void startConversation()}
            disabled={sending || loadingHistory}
          >
            <Plus size={16} /> New conversation
          </button>
          <p className="eyebrow">RECENT CONVERSATIONS</p>
          <div className="conversation-history">
            {loadingHistory ? (
              <span className="history-state">Loading history…</span>
            ) : conversations.length === 0 ? (
              <span className="history-state">Your conversations appear here.</span>
            ) : (
              conversations.map((conversation) => (
                <div
                  key={conversation.id}
                  className={`conversation-item ${conversation.id === conversationId ? "active" : ""}`}
                >
                  <button
                    type="button"
                    className={`conversation-link ${conversation.id === conversationId ? "active" : ""}`}
                    onClick={() => void openConversation(conversation.id)}
                    disabled={sending}
                  >
                    <MessageCircle size={15} />
                    <span>{conversation.title || "New conversation"}</span>
                    {conversation.review_status === "pending_review" && (
                      <small>Review</small>
                    )}
                  </button>
                  {conversation.review_status !== "pending_review" && (
                    <button
                      type="button"
                      className="conversation-delete"
                      onClick={() => void deleteConversation(conversation)}
                      disabled={sending || loadingHistory}
                      aria-label={`Delete conversation: ${conversation.title || "New conversation"}`}
                      title="Delete conversation"
                    >
                      <Trash2 size={14} />
                    </button>
                  )}
                </div>
              ))
            )}
          </div>
        </aside>
        <section className="chat-card">
          <div className="chat-card-heading">
            <div className="assistant-avatar">
              <Bot size={20} />
            </div>
            <div>
              <strong>Doctorly assistant</strong>
              <span>
                {conversations.find((item) => item.id === conversationId)
                  ?.review_status === "pending_review"
                  ? "Waiting for staff review"
                  : "Here to help you navigate your care"}
              </span>
            </div>
            <span className="status-dot" title="Available" />
          </div>
          <div className="chat-transcript" ref={scrollRef} aria-live="polite">
            {messages.length === 0 ? (
              <div className="chat-welcome">
                <div className="welcome-icon">
                  <MessageCircle size={25} />
                </div>
                <h2>How can we help?</h2>
                <p>
                  Ask a question about hospital information or explore available
                  appointments.
                </p>
                <div className="suggestion-row">
                  <button
                    type="button"
                    onClick={() => setDraft("What are the visiting hours?")}
                  >
                    What are the visiting hours?
                  </button>
                  <button
                    type="button"
                    onClick={() => setDraft("Help me find an appointment")}
                  >
                    Help me find an appointment
                  </button>
                </div>
              </div>
            ) : (
              messages.map((message, index) => (
                <div
                  className={`chat-message ${message.role}`}
                  key={message.id}
                >
                  <div
                    className={
                      message.role === "assistant"
                        ? "message-avatar bot"
                        : "message-avatar patient"
                    }
                  >
                    {message.role === "assistant" ? (
                      <Bot size={16} />
                    ) : (
                      <UserRound size={16} />
                    )}
                  </div>
                  <div className="message-content">
                    <span className="message-author">
                      {message.role === "assistant"
                        ? "Doctorly assistant"
                        : "You"}
                    </span>
                    <p>
                      {message.content ||
                        (sending && message.role === "assistant" ? (
                          <span className="typing">
                            <i />
                            <i />
                            <i />
                          </span>
                        ) : (
                          ""
                        ))}
                    </p>
                    {message.role === "assistant" &&
                      message.result?.available_slots.length ? (
                        <div className="chat-slot-options">
                          {message.result.available_slots.map((slot, slotIndex) => (
                            <button
                              className="chat-slot-option"
                              key={slot.id ?? `${message.id}-${slotIndex}`}
                              type="button"
                              disabled={sending}
                              onClick={() =>
                                void sendMessage(String(slotIndex + 1))
                              }
                            >
                              <strong>
                                {slotIndex + 1}. {slot.doctor_name}
                              </strong>
                              <span>
                                {slot.specialty} · {formatSlot(slot.starts_at)}
                              </span>
                              <small>Select this time</small>
                            </button>
                          ))}
                        </div>
                      ) : null}
                    {message.role === "assistant" &&
                      message.result?.awaiting_confirmation &&
                      index === messages.length - 1 && (
                        <div className="booking-confirm-actions">
                          <button
                            type="button"
                            className="button button-primary"
                            disabled={sending}
                            onClick={() =>
                              message.result?.pending_slot_id &&
                              void confirmBooking(
                                message.result.pending_slot_id,
                                message.result.pending_action ?? "book",
                              )
                            }
                          >
                            {CONFIRMATION_COPY[message.result.pending_action ?? "book"].confirm}
                          </button>
                          <button
                            type="button"
                            className="button button-outline"
                            disabled={sending}
                            onClick={() =>
                              void sendMessage(
                                CONFIRMATION_COPY[message.result?.pending_action ?? "book"]
                                  .declineMessage,
                              )
                            }
                          >
                            {CONFIRMATION_COPY[message.result.pending_action ?? "book"].decline}
                          </button>
                        </div>
                      )}
                  </div>
                </div>
              ))
            )}
            {sending && (
              <div className="streaming-label">
                <LoaderCircle className="spin" size={14} /> Assistant is
                responding…
              </div>
            )}
          </div>
          {error && (
            <div className="alert alert-error chat-error" role="alert">
              {error}
              {failedMessage && (
                <button
                  className="retry-message-button"
                  type="button"
                  onClick={() =>
                    void sendMessage(
                      failedMessage.content,
                      failedMessage.id,
                      true,
                    )
                  }
                  disabled={sending}
                >
                  Retry message
                </button>
              )}
            </div>
          )}
          <form className="chat-composer" onSubmit={submit}>
            <input
              aria-label="Message"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              placeholder="Write your message…"
              maxLength={4000}
              disabled={
                sending ||
                conversations.find((item) => item.id === conversationId)
                  ?.review_status === "pending_review"
              }
            />
            <span className="character-count">{draft.length}/4000</span>
            {sending ? (
              <button
                className="send-button"
                type="button"
                onClick={() => abortRef.current?.abort()}
                aria-label="Cancel response"
              >
                ×
              </button>
            ) : (
              <button
                className="send-button"
                type="submit"
                disabled={!draft.trim()}
                aria-label="Send message"
              >
                <ArrowUp size={19} />
              </button>
            )}
          </form>
          <p className="chat-disclaimer">
            For emergencies, contact emergency services immediately. This
            assistant does not provide medical advice.
          </p>
        </section>
      </section>
    </section>
  );
}
