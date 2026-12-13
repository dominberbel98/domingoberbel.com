import React from "react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useLanguage, useT } from "../i18n";
import { getTelemetry, setTelemetry } from "../lib/telemetry";
import ProfileLinks from "./ProfileLinks";
import RichText from "./RichText";

// How close to the bottom, in px, still counts as "at the bottom": within this
// the history follows a streaming answer; further up, the reader is left alone.
const STICK_THRESHOLD = 48;

const API_URL =
  import.meta.env.VITE_API_URL ||
  `${window.location.protocol}//api.${window.location.hostname.replace(/^www\./, "")}`;
const TURNSTILE_SITE_KEY = import.meta.env.VITE_TURNSTILE_SITE_KEY || "";

/**
 * The opening message, with {assistant} and {owner} filled in and highlighted.
 *
 * The sentence lives in the dictionary as one string so a translation can put
 * the pieces wherever that language wants them; this only decides how the two
 * named parts are drawn.
 */
function renderGreeting(tr) {
  const values = {
    assistant: tr.chat.greetingAssistant,
    owner: tr.chat.greetingOwner,
  };
  return tr.chat.greeting.split(/(\{assistant\}|\{owner\})/).map((part, index) => {
    const key = part === "{assistant}" ? "assistant" : part === "{owner}" ? "owner" : null;
    return key ? (
      <span key={index} className="text-primary font-bold">{values[key]}</span>
    ) : (
      <React.Fragment key={index}>{part}</React.Fragment>
    );
  });
}

/** True on a phone-width viewport, and kept in step if it is resized. */
function useNarrowViewport() {
  const query = "(max-width: 639px)";
  const [narrow, setNarrow] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mql = window.matchMedia(query);
    const update = () => setNarrow(mql.matches);
    mql.addEventListener("change", update);
    return () => mql.removeEventListener("change", update);
  }, []);
  return narrow;
}

/**
 * The chat stays mounted for the whole visit and is only hidden while another
 * section is open (`active`). It used to unmount, which threw the
 * conversation away every time a visitor looked at another section.
 */
export default function Chat({ active = true }) {
  const tr = useT();
  // The full placeholder is 40 characters and was cut off mid-word on a phone.
  const narrow = useNarrowViewport();
  // The visitor already chose a language with the switch; send it instead of
  // making the backend infer it from the wording of each question.
  const { language } = useLanguage();
  const [question, setQuestion] = useState("");

  // Warm-up: ping backend on mount so cold-start resolves while user reads
  useEffect(() => {
    fetch(`${API_URL}/health`).catch(() => {});
  }, []);

  const [messages, setMessages] = useState([]);
  const [loading, setLoading] = useState(false);
  const [captchaToken, setCaptchaToken] = useState("");
  const [showContactForm, setShowContactForm] = useState(false);
  const [contactEmails, setContactEmails] = useState([]);
  const [contactLinkedin, setContactLinkedin] = useState("");
  const [contactData, setContactData] = useState({ name: "", email: "", message: "" });
  const turnstileRef = useRef(null);
  const messagesRef = useRef(null);
  const composerRef = useRef(null);
  // The request in flight, so the stop button can cancel it.
  const abortRef = useRef(null);
  // Whether the history should follow new text to the bottom.
  const stickRef = useRef(true);

  useEffect(() => () => abortRef.current?.abort(), []);

  useEffect(() => {
    if (!TURNSTILE_SITE_KEY || !turnstileRef.current) return;

    const renderTurnstile = () => {
      if (!window.turnstile || !turnstileRef.current) return;
      window.turnstile.render(turnstileRef.current, {
        sitekey: TURNSTILE_SITE_KEY,
        callback: (token) => setCaptchaToken(token),
      });
    };

    if (window.turnstile) {
      renderTurnstile();
      return;
    }

    const script = document.createElement("script");
    script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js";
    script.async = true;
    script.defer = true;
    script.onload = renderTurnstile;
    document.body.appendChild(script);

    return () => {
      script.onload = null;
    };
  }, []);

  // Follow the answer down only while the reader is at the bottom: scrolling
  // up to reread something used to be undone by the next streamed token.
  useEffect(() => {
    const el = messagesRef.current;
    if (!el || !stickRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [messages, loading]);

  // Hidden with display: none, the history loses its scroll position, so put
  // it back at the bottom when the chat is shown again.
  useLayoutEffect(() => {
    const el = messagesRef.current;
    if (active && el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [active]);

  const onHistoryScroll = () => {
    const el = messagesRef.current;
    if (!el || el.clientHeight === 0) return;
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < STICK_THRESHOLD;
  };

  const stop = () => abortRef.current?.abort();

  /**
   * Ask a question. `override` is a suggestion or a retry instead of the
   * composer's text; `retry` replaces the failed exchange at the end of the
   * history instead of adding a second copy of the question.
   */
  const send = async (event, override, { retry = false } = {}) => {
    event?.preventDefault();
    const raw = override ?? question;
    if (!raw.trim() || loading) return;

    const currentQuestion = raw.trim();
    // Only the composer's own text is consumed; a suggestion or a retry leaves
    // whatever the visitor had started typing.
    if (override == null) setQuestion("");
    setLoading(true);
    setShowContactForm(false);
    stickRef.current = true;

    const base = retry ? messages.slice(0, -2) : messages;
    // Failed and stopped exchanges are not part of the conversation the model
    // should continue from — neither the answer nor the question it was for,
    // or the model would see a question that was never answered.
    const recentHistory = base
      .filter((m, i) => !m.incomplete && !(m.role === "user" && base[i + 1]?.incomplete))
      .slice(-20)
      .map((m) => ({ role: m.role, content: m.text }));

    const assistantIdx = base.length + 1;
    setMessages([
      ...base,
      { role: "user", text: currentQuestion },
      { role: "assistant", text: "", meta: "" },
    ]);

    const controller = new AbortController();
    abortRef.current = controller;
    setTelemetry({ generating: true });

    // Measured client-side, so it is the latency the visitor actually felt —
    // retrieval, generation and network included.
    const startedAt = performance.now();
    let firstTokenAt = null;
    let outcome = "ok";
    // An answer only counts as complete when the server says it is done, said
    // it succeeded, and sent some text. A stream that just stops, or a `done`
    // after the backend's own apology, used to count as a good answer.
    let finished = false;
    let serverOk = true;
    let received = "";

    try {
      const response = await fetch(`${API_URL}/api/chat/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question: currentQuestion,
          top_k: 10,
          captcha_token: captchaToken || null,
          history: recentHistory,
          language,
        }),
        signal: controller.signal,
      });

      if (!response.ok) {
        throw new Error(`Error ${response.status}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop();

        for (const line of lines) {
          if (!line.startsWith("data: ")) continue;
          let payload;
          try {
            payload = JSON.parse(line.slice(6));
          } catch {
            // One malformed event is skipped; it used to throw away the
            // whole answer and show a connection error instead.
            continue;
          }

          if (payload.done) {
            finished = true;
            // Absent on a backend older than the `ok` field: treated as success,
            // which is what every `done` meant before it existed.
            serverOk = payload.ok !== false;
            setShowContactForm(Boolean(payload.needs_contact_form));
            setContactEmails(payload.contact_emails || []);
            setContactLinkedin(payload.contact_linkedin || "");
          } else if (payload.token !== undefined) {
            if (firstTokenAt === null) firstTokenAt = performance.now();
            received += payload.token;
            setMessages((prev) => {
              const updated = [...prev];
              updated[assistantIdx] = {
                ...updated[assistantIdx],
                text: updated[assistantIdx].text + payload.token,
              };
              return updated;
            });
          }
        }
      }

      if (!finished) throw new Error("the answer stopped before it finished");
      if (!received.trim()) throw new Error("empty answer");
      if (!serverOk) {
        // The backend could not answer and said so in the text it sent. That
        // text stays on screen, but it is offered for a retry and kept out of
        // the history, like any other failure.
        outcome = "error";
        setMessages((prev) => {
          const updated = [...prev];
          updated[assistantIdx] = { ...updated[assistantIdx], incomplete: true, retry: currentQuestion };
          return updated;
        });
      }
    } catch (error) {
      const stopped = controller.signal.aborted;
      outcome = stopped ? "stopped" : "error";
      setMessages((prev) => {
        const updated = [...prev];
        const partial = updated[assistantIdx]?.text || "";
        updated[assistantIdx] = stopped
          ? { role: "assistant", text: partial, meta: tr.chat.stopped, incomplete: true }
          : {
              role: "assistant",
              text: partial || tr.chat.connectionError,
              meta: String(error),
              incomplete: true,
              retry: currentQuestion,
            };
        return updated;
      });
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      setLoading(false);
      // Latency is only reported for an answer that completed: the time it
      // took to fail, or to be stopped, says nothing about the assistant.
      setTelemetry(
        outcome === "ok"
          ? {
              generating: false,
              lastLatencyMs: Math.round(performance.now() - startedAt),
              firstTokenMs: firstTokenAt === null ? null : Math.round(firstTokenAt - startedAt),
              answeredOk: getTelemetry().answeredOk + 1,
            }
          : { generating: false },
      );
    }
  };

  const sendContact = (event) => {
    event.preventDefault();
    const to = contactEmails.join(",");
    const subject = encodeURIComponent(tr.chat.contact.subject(contactData.name));
    const body = encodeURIComponent(
      tr.chat.contact.body(contactData.name, contactData.email, contactData.message)
    );
    window.location.href = `mailto:${to}?subject=${subject}&body=${body}`;
  };

  const handleComposerKeyDown = (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      composerRef.current?.requestSubmit();
    }
  };

  return (
    <div
      data-chat-window=""
      className={`w-full max-w-4xl h-full max-h-full md:max-h-[700px] flex-col bg-surface-container-low rounded-md md:rounded-lg shadow-[0_0_30px_rgba(0,255,65,0.1)] border border-[#00FF41]/10 relative overflow-hidden ${
        active ? "flex" : "hidden"
      }`}
    >

      {/* Window header — traffic lights */}
      <div className="h-9 sm:h-10 bg-surface-container-high border-b border-[#00FF41]/15 flex items-center justify-between px-3 sm:px-4 shrink-0">
        <div className="flex items-center gap-2">
          <div className="w-2.5 h-2.5 rounded-full bg-error-dim shadow-[0_0_5px_rgba(255,115,81,0.5)]" />
          <div className="w-2.5 h-2.5 rounded-full bg-secondary-dim shadow-[0_0_5px_rgba(252,175,0,0.5)]" />
          <div className="w-2.5 h-2.5 rounded-full bg-primary-dim shadow-[0_0_5px_rgba(0,252,64,0.5)]" />
          <span className="ml-2 sm:ml-4 font-headline text-[0.72rem] sm:text-[0.82rem] uppercase tracking-wider sm:tracking-widest text-on-surface-variant truncate max-w-[170px] sm:max-w-none">
            {tr.chat.windowTitle}
          </span>
        </div>
        <div className={`hidden sm:block text-primary-dim font-headline text-[0.82rem] tracking-tighter ${loading ? "flicker" : ""}`}>
          {loading ? tr.chat.kernelBusy : tr.chat.kernelIdle}
        </div>
      </div>

      {/* Chat history */}
      <div
        ref={messagesRef}
        onScroll={onHistoryScroll}
        className="flex-1 overflow-y-auto p-3 sm:p-6 md:p-8 space-y-4 sm:space-y-6 font-headline text-sm scrollbar-hide bg-surface-container-lowest/40"
      >
        {/* Boot log */}
        <div className="space-y-1 hidden sm:block">
          {tr.chat.boot.map((line) => (
            <div key={line} className="text-on-surface-variant opacity-80 text-[0.78rem] font-mono">{line}</div>
          ))}
        </div>

        {/* Initial greeting — visible when no messages yet */}
        {messages.length === 0 && (
          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2 text-tertiary">
              <span className="material-symbols-outlined text-sm">psychology</span>
              <span className="text-[0.78rem] font-bold tracking-widest">{tr.chat.assistant}</span>
            </div>
            <div className="bg-surface-container px-4 sm:px-5 py-3 sm:py-4 rounded-lg border-l-2 border-primary/30 max-w-[95%] sm:max-w-[90%]">
              <p className="text-on-surface leading-relaxed crt-glow">
                {renderGreeting(tr)}
              </p>
              {/* On a phone there is no sidebar, so the profiles go here, on
                  the first screen, instead of behind the menu. */}
              <ProfileLinks className="mt-3 md:hidden" />
            </div>

            {/* Suggested openers. A visitor arriving cold does not know what this
                thing can answer, and the logs show the same few questions asked
                over and over — so offer those. Styled as terminal commands to
                match the composer prompt below. */}
            <div className="mt-2 flex flex-col gap-1.5 max-w-[95%] sm:max-w-[90%]">
              <span className="text-[0.74rem] font-bold tracking-widest text-[#00FF41]/60">
                {tr.chat.suggestionsLabel}
              </span>
              <div className="flex flex-col gap-1.5">
                {tr.chat.suggestions.map((suggestion) => (
                  <button
                    key={suggestion}
                    type="button"
                    disabled={loading}
                    onClick={() => send(null, suggestion)}
                    className="group flex items-center min-h-[44px] gap-2 text-left px-3 py-2 border border-[#00FF41]/20 bg-[#00FF41]/[0.03] text-[0.82rem] font-headline text-[#00FF41]/75 hover:bg-[#00FF41]/10 hover:border-[#00FF41]/40 hover:text-[#00FF41] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#00FF41] disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                  >
                    <span className="text-[#00FF41]/60 group-hover:text-[#00FF41] shrink-0">&gt;</span>
                    <span>{suggestion}</span>
                  </button>
                ))}
              </div>
            </div>
          </div>
        )}

        {/* Conversation messages */}
        {messages.map((msg, idx) =>
          msg.role === "assistant" ? (
            <div key={idx} className="flex flex-col gap-2">
              <div className="flex items-center gap-2 text-tertiary">
                <span className="material-symbols-outlined text-sm">psychology</span>
                <span className="text-[0.78rem] font-bold tracking-widest">{tr.chat.assistant}</span>
              </div>
              <div className="bg-surface-container px-4 sm:px-5 py-3 sm:py-4 rounded-lg border-l-2 border-primary/30 max-w-[95%] sm:max-w-[90%]">
                <RichText
                  className="text-on-surface leading-relaxed crt-glow"
                  text={msg.text}
                  trailing={
                    loading && idx === messages.length - 1 ? (
                      <span className="inline-block w-2 h-4 bg-primary ml-1 cursor-blink align-middle" />
                    ) : null
                  }
                />
                {msg.meta && (
                  <small className={`block mt-2 text-[0.78rem] ${msg.retry ? "text-error" : "text-on-surface-variant"}`}>
                    {msg.meta}
                  </small>
                )}
                {/* Retry the question that failed. Only on the last exchange:
                    a retry replaces it, so it has to be the one at the end. */}
                {msg.retry && idx === messages.length - 1 && !loading && (
                  <button
                    type="button"
                    onClick={() => send(null, msg.retry, { retry: true })}
                    className="mt-3 min-h-[36px] px-3 inline-flex items-center gap-1.5 border border-[#00FF41]/35 bg-[#00FF41]/5 hover:bg-[#00FF41]/10 text-primary font-headline uppercase tracking-widest text-[0.74rem] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#00FF41]"
                  >
                    <span className="material-symbols-outlined text-[1rem]" aria-hidden="true">refresh</span>
                    {tr.chat.retry}
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div key={idx} className="flex flex-col gap-2 items-end">
              <div className="flex items-center gap-2 text-secondary">
                <span className="text-[0.78rem] font-bold tracking-widest">{tr.chat.userInput}</span>
                <span className="material-symbols-outlined text-sm">person</span>
              </div>
              <div className="bg-surface-container-high px-4 sm:px-5 py-3 sm:py-4 rounded-lg border-l-2 border-secondary/40 max-w-[95%] sm:max-w-[90%]">
                <p className="text-secondary leading-relaxed whitespace-pre-wrap">{msg.text}</p>
              </div>
            </div>
          )
        )}

        {/* Standalone loading indicator (before first token arrives) */}
        {loading && messages[messages.length - 1]?.role !== "assistant" && (
          <div className="flex items-center gap-2 text-primary/60">
            <span className="material-symbols-outlined text-sm flicker">pending</span>
            <span className="text-[0.78rem] font-bold tracking-widest flicker">{tr.chat.processing}</span>
          </div>
        )}
      </div>

      {/* Terminal input */}
      <form
        onSubmit={send}
        ref={composerRef}
        data-chat-composer=""
        className="p-3 sm:p-5 md:p-6 bg-surface-container-low border-t border-[#00FF41]/10 shrink-0"
      >
        <div className="flex items-center gap-2 sm:gap-3">
          <span className="text-primary font-bold text-base sm:text-lg flicker">&gt;</span>
          <input
            // Not on a phone: focusing on load opens the keyboard over the
            // greeting before the visitor has read it.
            autoFocus={!narrow}
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            onKeyDown={handleComposerKeyDown}
            disabled={loading}
            className="flex-1 min-w-0 min-h-[44px] bg-transparent border-none focus:ring-0 text-primary-dim font-headline text-base sm:text-lg placeholder:text-primary-dim/60 placeholder:normal-case sm:placeholder:uppercase outline-none disabled:opacity-50"
            placeholder={narrow ? tr.chat.placeholderShort : tr.chat.placeholder}
            aria-label={tr.chat.placeholderShort}
            type="text"
          />
          {/* While an answer streams, the same place stops it. */}
          {loading ? (
            <button
              type="button"
              onClick={stop}
              className="min-h-[44px] min-w-[64px] px-3 py-2 inline-flex items-center justify-center gap-1 text-[0.78rem] sm:text-xs font-headline uppercase tracking-widest border border-[#00FF41]/35 text-primary bg-[#00FF41]/10 hover:bg-[#00FF41]/20 focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#00FF41]"
            >
              <span className="material-symbols-outlined text-[1rem]" aria-hidden="true">stop</span>
              {tr.chat.stop}
            </button>
          ) : (
            <button
              type="submit"
              disabled={!question.trim()}
              className="min-h-[44px] min-w-[64px] px-3 py-2 text-[0.78rem] sm:text-xs font-headline uppercase tracking-widest border border-[#00FF41]/35 text-primary bg-[#00FF41]/5 hover:bg-[#00FF41]/10 disabled:opacity-40 disabled:cursor-not-allowed focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#00FF41]"
            >
              {tr.chat.send}
            </button>
          )}
        </div>
        {TURNSTILE_SITE_KEY ? <div ref={turnstileRef} className="captcha-slot mt-3" /> : null}
      </form>

      {/* Contact form — shown when backend signals needs_contact_form */}
      {showContactForm && (
        <form
          onSubmit={sendContact}
          className="p-3 sm:p-6 bg-surface-container border-t border-[#00FF41]/10 space-y-3 shrink-0"
        >
          <div className="flex items-center justify-between gap-2">
            <p className="text-[0.78rem] font-bold tracking-widest text-tertiary uppercase">
              {tr.chat.contact.heading}
            </p>
            <button
              type="button"
              onClick={() => setShowContactForm(false)}
              title={tr.chat.contact.dismiss}
              aria-label={tr.chat.contact.dismiss}
              className="shrink-0 w-8 h-8 flex items-center justify-center rounded text-[#00FF41]/70 hover:text-[#00FF41] hover:bg-[#00FF41]/10 focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#00FF41]"
            >
              <span className="material-symbols-outlined text-[1.1rem]">close</span>
            </button>
          </div>
          {contactLinkedin && (
            <a
              href={contactLinkedin}
              target="_blank"
              rel="noreferrer"
              className="block text-primary text-sm underline"
            >
              {tr.chat.contact.viewLinkedin}
            </a>
          )}
          <input
            value={contactData.name}
            onChange={(e) => setContactData((p) => ({ ...p, name: e.target.value }))}
            placeholder={tr.chat.contact.name}
            required
            className="w-full bg-surface-container-high border border-[#00FF41]/20 text-on-surface px-4 py-2 text-sm font-headline placeholder:text-on-surface-variant/40 outline-none focus:border-primary/50"
          />
          <input
            type="email"
            value={contactData.email}
            onChange={(e) => setContactData((p) => ({ ...p, email: e.target.value }))}
            placeholder={tr.chat.contact.email}
            required
            className="w-full bg-surface-container-high border border-[#00FF41]/20 text-on-surface px-4 py-2 text-sm font-headline placeholder:text-on-surface-variant/40 outline-none focus:border-primary/50"
          />
          <textarea
            value={contactData.message}
            onChange={(e) => setContactData((p) => ({ ...p, message: e.target.value }))}
            placeholder={tr.chat.contact.message}
            rows={3}
            required
            className="w-full bg-surface-container-high border border-[#00FF41]/20 text-on-surface px-4 py-2 text-sm font-headline placeholder:text-on-surface-variant/40 outline-none focus:border-primary/50 resize-none"
          />
          <button
            type="submit"
            className="w-full border border-[#00FF41]/40 bg-[#00FF41]/5 text-primary font-headline text-sm uppercase tracking-widest py-2 hover:bg-[#00FF41]/10 transition-colors"
          >
            {tr.chat.contact.submit}
          </button>
        </form>
      )}
    </div>
  );
}
