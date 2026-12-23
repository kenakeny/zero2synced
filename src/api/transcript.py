# How a chat looks to the user. The live stream and /history both go through this,
# so a reloaded chat matches what was streamed.
import re

NEW_CHAT = "New chat"  # must match the app_sessions.title default
TITLE_MAX = 48  # same cut as the frontend's optimistic title
REPLY_GAP = "\n\n"  # between pieces of one reply, e.g. either side of a tool call
UPLOAD_NOTE = "[SYSTEM NOTE] The user just uploaded a file: "
_UPLOAD = re.compile(re.escape(UPLOAD_NOTE) + r"(.+?) \(\d+ rows; columns: ", re.S)


def display_text(text: str) -> str:
    """The upload note is written for the agent; the user only saw 'Uploaded <file>'."""
    note = _UPLOAD.match(text)
    return f"Uploaded {note[1]}" if note else text


def event_text(event) -> str:
    parts = (event.content and event.content.parts) or []
    return "".join(p.text for p in parts if getattr(p, "text", None))


def history_messages(events) -> list[dict]:
    """One message per user turn and one per agent reply, as the live view shows."""
    messages: list[dict] = []
    for event in events:
        text = event_text(event)
        if not text:
            continue  # pure tool-call/result events
        role = "user" if event.content.role == "user" else "agent"
        if role == "user":
            text = display_text(text)
        elif messages and messages[-1]["role"] == "agent":
            messages[-1]["text"] += REPLY_GAP + text
            continue
        messages.append({"role": role, "text": text, "timestamp": event.timestamp})
    return messages


def chat_title(events, message: str) -> str:
    """Named after the first thing the user said, which is `message` in a new chat."""
    first = next(
        (m["text"] for m in history_messages(events) if m["role"] == "user"),
        display_text(message),
    )
    return " ".join(first.split())[:TITLE_MAX] or NEW_CHAT
