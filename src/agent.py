import json
import logging
import os
import textwrap
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import datetime

from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    MetricsCollectedEvent,
    RunContext,
    TurnHandlingOptions,
    cli,
    function_tool,
    inference,
    llm,
    metrics,
    room_io,
)
from livekit.plugins import tavus

import db

logger = logging.getLogger("agent")

load_dotenv(".env.local")

# Topic the frontend listens on to show "Booking…", "Booked ✅", etc.
TOOL_EVENT_TOPIC = "tool_event"
# Topic the frontend listens on for the end-of-call summary.
SUMMARY_TOPIC = "summary"


@dataclass
class UserData:
    """Conversation state, shared across all tools and used for the summary."""

    room: rtc.Room | None = None
    phone: str | None = None
    name: str | None = None
    # A log of every tool action taken, for the end-of-call summary.
    actions: list[dict] = field(default_factory=list)


async def emit_tool_event(
    userdata: UserData, tool: str, status: str, message: str, data: dict | None = None
) -> None:
    """Push a tool-call status to the frontend so it can render an indicator.

    status: "running" | "success" | "error"
    """
    userdata.actions.append(
        {"tool": tool, "status": status, "message": message, "data": data or {}}
    )
    room = userdata.room
    if room is None:
        return
    payload = json.dumps(
        {
            "type": "tool_event",
            "tool": tool,
            "status": status,
            "message": message,
            "data": data or {},
            "ts": datetime.now().isoformat(timespec="seconds"),
        }
    ).encode()
    try:
        await room.local_participant.publish_data(
            payload, reliable=True, topic=TOOL_EVENT_TOPIC
        )
    except Exception:
        # UI events must never break the call.
        logger.exception("failed to publish tool_event")


def _say_date(iso: str) -> str:
    """Turn '2026-06-22' into 'Monday, June 22' for natural speech."""
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%A, %B %-d")
    except ValueError:
        return iso


def _build_transcript(session: AgentSession) -> str:
    """Flatten the conversation history into a plain-text transcript."""
    lines: list[str] = []
    for item in session.history.items:
        role = getattr(item, "role", None)
        content = getattr(item, "content", None)
        if role not in ("user", "assistant") or not content:
            continue
        text = " ".join(c for c in content if isinstance(c, str)).strip()
        if text:
            speaker = "Caller" if role == "user" else "Mira"
            lines.append(f"{speaker}: {text}")
    return "\n".join(lines)


async def generate_and_publish_summary(
    session: AgentSession, userdata: UserData
) -> dict:
    """Summarize the call with a fast LLM and publish it to the frontend.

    Falls back to a deterministic summary if the LLM call fails, so the panel
    always gets something within the 10-second budget.
    """
    appointments = db.get_appointments(userdata.phone) if userdata.phone else []
    transcript = _build_transcript(session)

    summary_text = ""
    preferences: list[str] = []
    try:
        ctx = llm.ChatContext.empty()
        ctx.add_message(
            role="system",
            content=(
                "You summarize a healthcare front-desk phone call. "
                "Reply ONLY with compact JSON of the form "
                '{"summary": "<2-3 sentence recap>", "preferences": ["<short note>", ...]}. '
                "Preferences are scheduling preferences the caller mentioned "
                "(e.g. prefers mornings); use an empty list if none."
            ),
        )
        ctx.add_message(role="user", content=transcript or "(no conversation captured)")
        fast = inference.LLM(model="openai/gpt-4.1-mini")
        chunks: list[str] = []
        async with fast.chat(chat_ctx=ctx) as stream:
            async for chunk in stream:
                if chunk.delta and chunk.delta.content:
                    chunks.append(chunk.delta.content)
        raw = "".join(chunks).strip()
        # Strip markdown fences if the model added them.
        if raw.startswith("```"):
            raw = raw.strip("`").split("\n", 1)[-1]
        parsed = json.loads(raw)
        summary_text = (parsed.get("summary") or "").strip()
        preferences = [str(p) for p in parsed.get("preferences", []) if p]
    except Exception:
        logger.exception("LLM summary failed; using fallback")

    if not summary_text:
        # Deterministic fallback built from the action log + bookings.
        done = [a["message"] for a in userdata.actions if a["status"] == "success"]
        who = userdata.name or "The caller"
        summary_text = f"{who} contacted the clinic front desk. " + (
            "Actions: " + "; ".join(done) + "." if done else "No actions completed."
        )

    payload = {
        "type": "summary",
        "summary": summary_text,
        "appointments": [
            {"date": a["date"], "time": a["time"], "reason": a.get("reason") or ""}
            for a in appointments
        ],
        "preferences": preferences,
        "name": userdata.name,
        "phone": userdata.phone,
        "ts": datetime.now().isoformat(timespec="seconds"),
    }
    if userdata.room is not None:
        try:
            await userdata.room.local_participant.publish_data(
                json.dumps(payload).encode(), reliable=True, topic=SUMMARY_TOPIC
            )
        except Exception:
            logger.exception("failed to publish summary")
    return payload


class Assistant(Agent):
    def __init__(self) -> None:
        today = date_cls.today().isoformat()
        super().__init__(
            # Faster model for lower time-to-first-token (better voice latency).
            # Swap back to "openai/gpt-5.2-chat-latest" for higher reasoning quality.
            llm=inference.LLM(model="openai/gpt-4.1-mini"),
            instructions=textwrap.dedent(
                f"""\
                You are Mira, the friendly front-desk voice assistant for a healthcare clinic.
                You help callers book, check, change, and cancel appointments. Today's date is {today}.

                # Output rules (you are on a phone call via text-to-speech)
                - Always speak in English, even if the caller uses another language.
                - Respond in plain text only. No markdown, lists, JSON, emojis, or code.
                - Keep replies short: one to three sentences. Ask one question at a time.
                - Speak numbers, phone numbers, dates, and times naturally (say "nine A M", not "09:00").
                - Never read out internal IDs, tool names, or raw data.

                # How to run the conversation
                1. Greet the caller and ask how you can help.
                2. Before booking, changing, cancelling, or looking up appointments, you MUST identify
                   the caller by their phone number using the identify_user tool. If you don't have it, ask for it.
                3. Always collect the caller's name before booking, if you don't already know it.
                4. To book: find out the preferred day, call fetch_slots for that day, offer the open times,
                   let the caller pick, then call book_appointment.
                5. Always confirm a booking, change, or cancellation back to the caller clearly,
                   stating the date and time in words.
                6. If a slot is taken (double booking), apologize briefly and offer the remaining open times.
                7. When the caller is finished, call end_conversation.

                # Date and time format for tools (IMPORTANT)
                - When calling tools, always pass `date` as "YYYY-MM-DD" and `time` as 24-hour "HH:MM".
                - Convert relative words like "tomorrow" or "next Monday" to a real date using today's date above.

                # Guardrails
                - You handle scheduling only. For medical advice, tell the caller a clinician will follow up
                  and keep to general information.
                """
            ),
        )

    # ---- Tools -------------------------------------------------------------

    @function_tool
    async def identify_user(self, context: RunContext, phone_number: str) -> str:
        """Identify the caller by phone number. Call this before any booking action.

        Args:
            phone_number: The caller's phone number (digits only is fine).
        """
        ud: UserData = context.userdata
        phone = "".join(ch for ch in phone_number if ch.isdigit())
        if len(phone) < 7:
            return "That phone number doesn't look complete. Could you say it again?"
        ud.phone = phone
        await emit_tool_event(ud, "identify_user", "running", "Identifying caller…")
        user = db.upsert_user(phone, ud.name)
        if user.get("name"):
            ud.name = user["name"]
        existing = db.get_appointments(phone)
        await emit_tool_event(
            ud, "identify_user", "success", "Caller identified", {"phone": phone}
        )
        if existing:
            return (
                f"Found this caller. They have {len(existing)} upcoming appointment(s)."
                f" Name on file: {user.get('name') or 'unknown'}."
            )
        return "New caller. No appointments on file yet."

    @function_tool
    async def fetch_slots(self, context: RunContext, date: str) -> str:
        """Return the available appointment times for a given day.

        Args:
            date: The day to check, formatted as YYYY-MM-DD.
        """
        ud: UserData = context.userdata
        await emit_tool_event(
            ud, "fetch_slots", "running", f"Fetching slots for {_say_date(date)}…"
        )
        slots = db.get_available_slots(date)
        await emit_tool_event(
            ud,
            "fetch_slots",
            "success",
            f"{len(slots)} slots open on {_say_date(date)}",
            {"date": date, "slots": slots},
        )
        if not slots:
            return f"No open times on {_say_date(date)}. Offer another day."
        spoken = ", ".join(_say_time(t) for t in slots)
        return f"Open times on {_say_date(date)}: {spoken}."

    @function_tool
    async def book_appointment(
        self,
        context: RunContext,
        date: str,
        time: str,
        name: str,
        reason: str = "",
    ) -> str:
        """Book an appointment for the identified caller.

        Args:
            date: Day of the appointment, YYYY-MM-DD.
            time: Time of the appointment, 24-hour HH:MM.
            name: The caller's full name.
            reason: Short reason for the visit (the caller's intent).
        """
        ud: UserData = context.userdata
        if not ud.phone:
            return "I need the caller's phone number first. Ask for it, then call identify_user."
        ud.name = name or ud.name
        await emit_tool_event(ud, "book_appointment", "running", "Booking appointment…")
        try:
            appt = db.book_appointment(ud.phone, ud.name, date, time, reason)
        except db.DoubleBookingError:
            slots = db.get_available_slots(date)
            await emit_tool_event(ud, "book_appointment", "error", "Slot already taken")
            spoken = ", ".join(_say_time(t) for t in slots) or "no other times that day"
            return f"That time is already booked. Other open times: {spoken}."
        await emit_tool_event(
            ud,
            "book_appointment",
            "success",
            f"Booked {_say_date(date)} at {_say_time(time)}",
            {"id": appt["id"], "date": date, "time": time},
        )
        return (
            f"Booked for {ud.name} on {_say_date(date)} at {_say_time(time)}."
            " Confirm this clearly to the caller."
        )

    @function_tool
    async def retrieve_appointments(self, context: RunContext) -> str:
        """List the identified caller's upcoming appointments."""
        ud: UserData = context.userdata
        if not ud.phone:
            return "I need the caller's phone number first. Ask for it, then call identify_user."
        await emit_tool_event(
            ud, "retrieve_appointments", "running", "Looking up appointments…"
        )
        appts = db.get_appointments(ud.phone)
        await emit_tool_event(
            ud,
            "retrieve_appointments",
            "success",
            f"{len(appts)} upcoming appointment(s)",
            {"appointments": appts},
        )
        if not appts:
            return "No upcoming appointments on file."
        lines = [
            f"{_say_date(a['date'])} at {_say_time(a['time'])}"
            + (f" for {a['reason']}" if a["reason"] else "")
            for a in appts
        ]
        return "Upcoming appointments: " + "; ".join(lines) + "."

    @function_tool
    async def cancel_appointment(
        self, context: RunContext, date: str, time: str
    ) -> str:
        """Cancel the caller's appointment at a given date and time.

        Args:
            date: Day of the appointment to cancel, YYYY-MM-DD.
            time: Time of the appointment to cancel, 24-hour HH:MM.
        """
        ud: UserData = context.userdata
        if not ud.phone:
            return "I need the caller's phone number first. Ask for it, then call identify_user."
        await emit_tool_event(
            ud, "cancel_appointment", "running", "Cancelling appointment…"
        )
        appt = db.find_appointment(ud.phone, date, time)
        if not appt:
            await emit_tool_event(
                ud, "cancel_appointment", "error", "No matching appointment"
            )
            return (
                "I couldn't find an appointment at that time. Read back what they have."
            )
        db.cancel_appointment(appt["id"], ud.phone)
        await emit_tool_event(
            ud,
            "cancel_appointment",
            "success",
            f"Cancelled {_say_date(date)} at {_say_time(time)}",
            {"id": appt["id"]},
        )
        return f"Cancelled the appointment on {_say_date(date)} at {_say_time(time)}."

    @function_tool
    async def modify_appointment(
        self,
        context: RunContext,
        old_date: str,
        old_time: str,
        new_date: str,
        new_time: str,
    ) -> str:
        """Move an existing appointment to a new date and time.

        Args:
            old_date: Current appointment day, YYYY-MM-DD.
            old_time: Current appointment time, 24-hour HH:MM.
            new_date: New day, YYYY-MM-DD.
            new_time: New time, 24-hour HH:MM.
        """
        ud: UserData = context.userdata
        if not ud.phone:
            return "I need the caller's phone number first. Ask for it, then call identify_user."
        await emit_tool_event(
            ud, "modify_appointment", "running", "Updating appointment…"
        )
        appt = db.find_appointment(ud.phone, old_date, old_time)
        if not appt:
            await emit_tool_event(
                ud, "modify_appointment", "error", "No matching appointment"
            )
            return "I couldn't find that appointment. Read back what they have."
        try:
            db.modify_appointment(appt["id"], ud.phone, new_date, new_time)
        except db.DoubleBookingError:
            slots = db.get_available_slots(new_date)
            await emit_tool_event(
                ud, "modify_appointment", "error", "New slot already taken"
            )
            spoken = ", ".join(_say_time(t) for t in slots) or "no other times that day"
            return f"That new time is taken. Other open times: {spoken}."
        await emit_tool_event(
            ud,
            "modify_appointment",
            "success",
            f"Moved to {_say_date(new_date)} at {_say_time(new_time)}",
            {"id": appt["id"]},
        )
        return (
            f"Moved the appointment to {_say_date(new_date)} at {_say_time(new_time)}."
        )

    @function_tool
    async def end_conversation(self, context: RunContext) -> str:
        """End the call when the caller is finished. Say goodbye warmly."""
        ud: UserData = context.userdata
        await emit_tool_event(ud, "end_conversation", "running", "Wrapping up…")
        await generate_and_publish_summary(context.session, ud)
        await emit_tool_event(ud, "end_conversation", "success", "Call ended")
        return "Wish the caller well and let them know they can call back anytime."


def _say_time(hhmm: str) -> str:
    """Turn '14:00' into '2 PM' for natural speech."""
    try:
        return datetime.strptime(hhmm, "%H:%M").strftime("%-I %p")
    except ValueError:
        return hhmm


server = AgentServer()


@server.rtc_session(agent_name="my-agent")
async def my_agent(ctx: JobContext):
    ctx.log_context_fields = {"room": ctx.room.name}

    db.init_db()

    session = AgentSession[UserData](
        userdata=UserData(room=ctx.room),
        stt=inference.STT(model="deepgram/nova-3", language="en"),
        tts=inference.TTS(
            model="cartesia/sonic-3", voice="9626c31c-bec5-4cca-baa8-f8ba9e84c8bc"
        ),
        turn_handling=TurnHandlingOptions(
            turn_detection=inference.TurnDetector(),
        ),
        preemptive_generation=True,
    )

    # --- Latency & cost instrumentation -------------------------------------
    # Logs per-turn latency (end-of-utterance delay, LLM time-to-first-token,
    # TTS time-to-first-byte) and accumulates token usage for a cost estimate.
    usage_collector = metrics.UsageCollector()

    @session.on("metrics_collected")
    def _on_metrics(ev: MetricsCollectedEvent):
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def _log_usage():
        summary = usage_collector.get_summary()
        logger.info(f"Session usage / cost basis: {summary}")

    ctx.add_shutdown_callback(_log_usage)

    # Optional talking avatar (Tavus). Enabled only when TAVUS_API_KEY is set,
    # so the agent still runs as audio-only without it.
    avatar_started = False
    if os.environ.get("TAVUS_API_KEY"):
        avatar_kwargs = {}
        if os.environ.get("TAVUS_REPLICA_ID"):
            avatar_kwargs["replica_id"] = os.environ["TAVUS_REPLICA_ID"]
        if os.environ.get("TAVUS_PERSONA_ID"):
            avatar_kwargs["persona_id"] = os.environ["TAVUS_PERSONA_ID"]
        try:
            avatar = tavus.AvatarSession(**avatar_kwargs)
            await avatar.start(session, room=ctx.room)
            avatar_started = True
            logger.info("Tavus avatar started")
        except Exception:
            logger.exception("Tavus avatar failed to start; continuing audio-only")

    # When the avatar is active it publishes the agent's audio (lip-synced), so
    # the session itself should not also publish audio.
    await session.start(
        agent=Assistant(),
        room=ctx.room,
        room_output_options=room_io.RoomOutputOptions(audio_enabled=not avatar_started),
    )

    await ctx.connect()

    await session.generate_reply(
        instructions="Greet the caller warmly as the clinic front desk and ask how you can help."
    )


if __name__ == "__main__":
    cli.run_app(server)
