#!/usr/bin/env python3
"""WhatsApp for the JAF Tracker, from your spare number (linked to this server) to your main number.

  jaf_whatsapp.py serve                 the always-on service (systemd: jaf-whatsapp.service):
                                          - sends what jaf_sync.py queues in ~/jaf-sync/wa-outbox, in order
                                          - answers commands texted from your main number (and nobody else):
                                            today · open · sync · hide <company> · unhide <company> · status · catchup
                                          - anything else, typed or as a voice note, is answered by Claude (jaf_ai.py)
                                            from the tracker's data; voice notes are transcribed here (jaf_transcribe.py)
  jaf_whatsapp.py pair <spare number>   links the spare number: prints a pairing code to type on the spare phone
                                        (stop the service first: systemctl --user stop jaf-whatsapp)
  jaf_whatsapp.py add-number            asks for one more number that gets every notification (it can't send
  jaf_whatsapp.py remove-number         commands or questions); remove-number takes one off again

Runs with ~/jaf-sync/wa-venv/bin/python (neonize, a Python wrapper of the whatsmeow library).
Incoming messages are never stored: a command is read, answered and forgotten.
"""
import json
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

logging.disable(logging.WARNING)  # neonize logs a lot

from neonize.client import NewClient  # noqa: E402
from neonize.events import ConnectedEv, DisconnectedEv, LoggedOutEv, MessageEv, PairStatusEv  # noqa: E402
from neonize.utils import build_jid  # noqa: E402
from neonize.utils.enum import ChatPresence, ChatPresenceMedia, ReceiptType  # noqa: E402

DIR = Path.home() / "jaf-sync"
sys.path.insert(0, str(DIR))
import jaf_sync as J  # noqa: E402  (shares the tracker's data and message builders)

DB = str(DIR / "whatsapp.db")
OUTBOX = DIR / "wa-outbox"
STATUS = DIR / "wa-status.json"
MAX_COMMAND_AGE = 600  # seconds; older commands (delivered after a restart) are ignored
MAX_VOICE_SECONDS = 120
MIN_SPEECH_SECONDS = 0.4  # less than this: no question in it, and the AI would invent one
VOICE_DIR = DIR / "voice"  # voice notes live here only while being transcribed
WA_PYTHON = DIR / "wa-venv" / "bin" / "python"
COMMANDS = {"today", "open", "sync", "hide", "unhide", "status", "catchup", "catch-up", "help"}
GAP_SECONDS = (2.0, 5.0)  # random pause between messages
TYPING_CHARS_PER_SECOND = 60  # how long "typing…" shows, from the message length…
TYPING_SECONDS = (1.5, 6.0)  # …kept within these bounds
QUICK_TYPING_SECONDS = (0.5, 2.5)  # replies to your messages: brief "typing…"
QUICK_GAP_SECONDS = (1.0, 2.0)
DISCONNECT_RESTART_SECONDS = 45  # restart process so systemd re-establishes clean websocket on disconnect

HELP = ("🤖 *JAF Tracker commands*\n"
        "• *today*: today's tests, PPTs and JAF deadlines\n"
        "• *open*: JAFs you can still sign\n"
        "• *sync*: check the portal and blog right now\n"
        "• *hide <company>* / *unhide <company>*: stop or restart updates for a company\n"
        "• *status*: is everything working?\n"
        "• *catchup*: what's coming up and the last day's updates\n"
        "Anything else (typed or a voice note) is a question for the AI, e.g. "
        "_which JAFs close today?_ or _what does Juspay's JD ask for?_")


def digits(number):
    return re.sub(r"\D", "", number or "")


def main_number():
    return digits((J.load(J.CONFIG, {}).get("whatsapp") or {}).get("to"))


def extra_numbers():
    """Other numbers that get every notification (config.json → whatsapp.also), never your main one."""
    main = main_number()
    return [d for d in map(digits, (J.load(J.CONFIG, {}).get("whatsapp") or {}).get("also") or []) if d and d != main]


def edit_numbers(add):
    """Typed in on the server, so the number never shows up in a terminal log or a chat."""
    number = digits(input(f"Number to {'add' if add else 'remove'} (e.g. +91 98765 43210): "))
    if len(number) == 10:  # no country code typed: an Indian mobile number
        number = "91" + number
    if not 10 <= len(number) <= 15:
        raise SystemExit("that doesn't look like a phone number with its country code")
    cfg = J.load(J.CONFIG, {})
    wa = cfg.setdefault("whatsapp", {})
    also = [d for d in map(digits, wa.get("also") or []) if d != number]
    wa["also"] = also + [number] if add else also
    J.save(J.CONFIG, cfg, private=True)
    print(f"{'Added' if add else 'Removed'}: …{number[-4:]}. Extra numbers now: {len(wa['also'])}. "
          "Restart to apply: systemctl --user restart jaf-whatsapp")


def write_status(connected, error=None):
    J.save(STATUS, {"at": time.time(), "connected": connected, "error": error}, private=True)


# ---------- commands ----------

def answer(text):
    """The reply (one or more messages) to a command; anything unrecognised gets the command list."""
    words = text.strip().split(None, 1)
    if not words:
        return None
    cmd, arg = words[0].lower().strip("/!.,"), (words[1] if len(words) > 1 else "")
    state = J.load(J.STATE, {})
    if cmd == "today":
        return [J.today_text(state)]
    if cmd == "open":
        return [J.open_text(state)]
    if cmd in ("hide", "unhide"):
        return [J.set_hidden(arg, cmd == "hide")]
    if cmd == "status":
        return [J.status_text(state) + "\n✅ WhatsApp service: connected"]
    if cmd in ("catchup", "catch-up"):
        _, items, _ = J.catchup_parts(state)
        return items
    return [HELP]


def ai_answer(question):
    """Claude's answer from the tracker's data, or a short explanation of why it can't answer."""
    try:
        import jaf_ai
    except ImportError:
        return "🤖 The AI isn't installed on the server. Try *help* for commands."
    if not jaf_ai.settings()["answers"]:
        return "🤖 AI answers are switched off. Try *help* for commands."
    try:
        return jaf_ai.answer(question, J.load(J.STATE, {}))
    except jaf_ai.BudgetExceeded as e:
        return f"🔒 {e}. It resets on the 1st; commands still work (*help*)."
    except jaf_ai.AIUnavailable as e:
        print(f"ai_answer: {e}", file=sys.stderr, flush=True)
        return f"🤖 The AI couldn't answer right now ({e}). Commands still work (*help*)."


def transcribe(client, ev):
    """The text of a voice note, transcribed on this server; the audio is deleted straight away."""
    audio = ev.Message.audioMessage
    if audio.seconds > MAX_VOICE_SECONDS:
        return None, f"🎙 Voice notes up to {MAX_VOICE_SECONDS // 60} minutes, please."
    VOICE_DIR.mkdir(mode=0o700, exist_ok=True)
    path = VOICE_DIR / f"{ev.Info.ID}.ogg"
    try:
        path.write_bytes(client.download_any(ev.Message))
        os.chmod(path, 0o600)
        state = J.load(J.STATE, {})
        companies = {J.short_name(j["company"]) for j in list((state.get("jobs") or {}).values()) + (state.get("openJobs") or [])}
        hints = "JAF, JAFs, PPT, CPI, CTC, shortlist, deadline, interview, signed, eligible. " + ", ".join(sorted(companies))
        started, text = time.time(), ""
        # An audio model on OpenRouter hears Indian English, Hinglish and company names far better than the small
        # Whisper model this server can run; Whisper is the fallback. Only the engine and timing are logged.
        try:
            import jaf_ai
            vad = subprocess.run([str(WA_PYTHON), "-I", str(DIR / "jaf_transcribe.py"), "--speech", str(path)],
                                 capture_output=True, text=True, timeout=60, check=True)
            if float(vad.stdout.strip() or 0) < MIN_SPEECH_SECONDS:
                print(f"voice: {audio.seconds}s note, no speech found", file=sys.stderr, flush=True)
                return None, "🎙 I couldn't hear any speech in that voice note. Could you try again, or type it?"
            mp3 = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", "16000",
                                  "-b:a", "32k", "-f", "mp3", "-"], capture_output=True, timeout=60, check=True).stdout
            text = jaf_ai.transcribe_audio(mp3, hints).strip()
            engine = "ai"
        except Exception as e:  # noqa: BLE001 - not set up, over budget or down: Whisper on this server
            print(f"voice: AI transcription unavailable ({type(e).__name__}: {str(e)[:100]}), using Whisper",
                  file=sys.stderr, flush=True)
            r = subprocess.run([str(WA_PYTHON), "-I", str(DIR / "jaf_transcribe.py"), str(path), hints],
                               capture_output=True, text=True, timeout=240)
            text = r.stdout.strip() if r.returncode == 0 else ""
            engine = "whisper" if r.returncode == 0 else f"whisper failed: {r.stderr.strip()[-200:]}"
        print(f"voice: {audio.seconds}s note, {engine}, {time.time() - started:.1f}s, {len(text)} chars",
              file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"voice: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr, flush=True)
        text = ""
    finally:
        path.unlink(missing_ok=True)
    if not text:
        return None, "🎙 I couldn't make out that voice note. Could you type it?"
    return text, None


def run_sync():
    """A full sync now (portal + blog), then a short report. New updates arrive as their own messages."""
    before = J.load(J.STATE, {})
    old_posts = {p["id"] for p in before.get("posts") or []}
    r = subprocess.run(["systemctl", "--user", "start", "jaf-sync.service"], capture_output=True, text=True, timeout=600)
    state = J.load(J.STATE, {})
    if r.returncode:
        return f"⚠️ Sync didn't run: {(r.stderr or r.stdout).strip()[-200:]}"
    auth = state.get("auth") or {}
    if not auth.get("ok"):
        return f"🔑 Sync stopped: {auth.get('msg', 'login needed')} Log in on your laptop."
    new = [p for p in J.relevant_posts(state.get("posts") or [], J.active_jobs(state.get("jobs") or {}))
           if p["id"] not in old_posts]
    lines = [f"✅ *Synced* {J.clock(state['lastSync'])}",
             f"New updates for your companies: {len(new)}" + (" (sent above)" if new else ""),
             f"Open JAFs you can sign: {len(J.signable(state))}",
             "Blog: " + ("OK" if not state.get("blogError") else state["blogError"])]
    if state.get("error"):
        lines.append(f"⚠️ {state['error']}")
    if new and J.in_quiet():
        lines.append("(It's quiet hours, so the new updates will arrive at 7 am.)")
    return "\n".join(lines)


def respond(send, typing, chat, text):
    """Works out the reply off WhatsApp's event thread (a sync or the AI takes a while) and sends it."""
    words = text.strip().split(None, 1)
    if not words:
        return
    cmd = words[0].lower().strip("/!.,?")
    if cmd == "sync":
        send(chat, ["🔄 Syncing with the placement portal and blog…"])
        send(chat, [run_sync()])
        return
    if cmd in COMMANDS:
        send(chat, answer(text))
        return
    question = words[1] if cmd == "ask" and len(words) > 1 else text
    typing(chat)  # "typing…" while Claude thinks
    send(chat, [ai_answer(question)])


def from_main(client, src, main):
    """True only for a private message from your main number."""
    if src.IsFromMe or src.IsGroup or not main:
        return False
    if main in (src.Sender.User, src.SenderAlt.User):
        return True
    try:  # WhatsApp may identify the sender by a privacy ID instead of the number
        pn = client.get_pn_from_lid(src.Sender)
        return bool(pn) and pn.User == main
    except Exception:  # noqa: BLE001
        return False


def message_text(msg):
    m = msg.Message
    return m.conversation or m.extendedTextMessage.text or ""


# ---------- the service ----------

def serve():
    main = main_number()
    client = NewClient(DB)
    connected = threading.Event()
    send_lock = threading.Lock()
    disconnected_at = time.time()

    def presence(jid, state):
        try:
            client.send_chat_presence(jid, state, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT)
        except Exception:  # noqa: BLE001 - cosmetic only, never block a message
            pass

    def send(jid, texts, quick=False, log=True):
        """One message at a time, in order, with "typing…" first. Batches (quick=False) pause a random 2–5 s
        between messages; replies to you (quick=True) only type briefly, so they arrive fast."""
        with send_lock:
            parts = [p for t in texts for p in J.chunks(t, J.WA_CHUNK)]
            for n, part in enumerate(parts):
                presence(jid, ChatPresence.CHAT_PRESENCE_COMPOSING)
                lo, hi = QUICK_TYPING_SECONDS if quick else TYPING_SECONDS
                time.sleep(min(hi, max(lo, len(part) / TYPING_CHARS_PER_SECOND)) + random.uniform(0, 0.5))
                client.send_message(jid, part)
                if log:  # sent.jsonl is what you got; an extra number's copy would read as a double send
                    J.log_sent("whatsapp", part)
                presence(jid, ChatPresence.CHAT_PRESENCE_PAUSED)
                if n < len(parts) - 1:
                    time.sleep(random.uniform(*(QUICK_GAP_SECONDS if quick else GAP_SECONDS)))

    def mark_read(ev):
        """Blue ticks on your command, a moment after it arrives."""
        time.sleep(random.uniform(0.3, 0.8))
        try:
            src = ev.Info.MessageSource
            client.mark_read(ev.Info.ID, chat=src.Chat, sender=src.Sender, receipt=ReceiptType.READ)
        except Exception:  # noqa: BLE001
            pass

    @client.event(ConnectedEv)
    def _connected(_c, _ev):
        nonlocal disconnected_at
        disconnected_at = None
        connected.set()
        write_status(True)

    @client.event(DisconnectedEv)
    def _disconnected(_c, _ev):
        nonlocal disconnected_at
        connected.clear()
        if disconnected_at is None:
            disconnected_at = time.time()

    @client.event(LoggedOutEv)
    def _logged_out(_c, _ev):
        write_status(False, "the spare WhatsApp number was logged out: link it again")
        os._exit(3)

    def _not_linked(_c, _data):
        write_status(False, "the spare WhatsApp number isn't linked: run 'jaf_whatsapp.py pair <number>'")
        os._exit(3)

    client.event.qr(_not_linked)

    @client.event(MessageEv)
    def _message(c, ev):
        src = ev.Info.MessageSource
        if not from_main(c, src, main):
            return  # not you: ignore, store nothing
        ts = ev.Info.Timestamp / 1000 if ev.Info.Timestamp > 1e12 else ev.Info.Timestamp
        if time.time() - ts > MAX_COMMAND_AGE:
            return
        text = message_text(ev)
        voice = ev.Message.HasField("audioMessage")
        if not text and not voice:
            return  # stickers, photos and the like

        def handle():
            mark_read(ev)
            question = text
            if voice:
                presence(src.Chat, ChatPresence.CHAT_PRESENCE_COMPOSING)
                question, problem = transcribe(c, ev)
                if problem:
                    send(src.Chat, [problem], quick=True)
                    return
                send(src.Chat, [f"🎙 You said: _{question}_"], quick=True)
            respond(lambda chat, texts: send(chat, texts, quick=True),
                    lambda chat: presence(chat, ChatPresence.CHAT_PRESENCE_COMPOSING), src.Chat, question)

        threading.Thread(target=handle, daemon=True).start()

    threading.Thread(target=client.connect, daemon=True).start()
    OUTBOX.mkdir(mode=0o700, exist_ok=True)
    last_beat = 0
    while True:
        time.sleep(2)
        if not connected.is_set():
            if disconnected_at and (time.time() - disconnected_at > DISCONNECT_RESTART_SECONDS):
                write_status(False, "disconnected: restarting service to reconnect")
                sys.stderr.write(f"WhatsApp disconnected for >{DISCONNECT_RESTART_SECONDS}s: restarting service\n")
                sys.stderr.flush()
                os._exit(1)
            continue
        if time.time() - last_beat > 60:
            write_status(True)
            last_beat = time.time()
        recipient = main_number()
        if not recipient:
            continue
        jid = build_jid(recipient)
        extras = [build_jid(d) for d in extra_numbers()]
        for f in sorted(OUTBOX.glob("*.json")):  # oldest first
            try:
                messages = json.loads(f.read_text()).get("messages", [])
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
                continue
            retries = 0
            while messages:  # drop each message once WhatsApp has accepted it, so nothing is sent twice
                try:
                    send(jid, [messages[0]])
                    for x in extras:  # shortcut: an extra number's failed message is skipped, not retried
                        try:
                            send(x, [messages[0]], quick=True, log=False)
                        except Exception as e:  # noqa: BLE001 - never hold up your own messages
                            sys.stderr.write(f"WhatsApp send error (extra number): {e}\n")
                    messages = messages[1:]
                    retries = 0
                    if messages:
                        J.save(f, {"messages": messages}, private=True)
                except Exception as e:
                    retries += 1
                    sys.stderr.write(f"WhatsApp send error ({f.name}, attempt {retries}): {e}\n")
                    sys.stderr.flush()
                    if retries >= 3:
                        sys.stderr.write(f"Dropping failing message from {f.name} after 3 attempts\n")
                        messages = messages[1:]
                        if messages:
                            J.save(f, {"messages": messages}, private=True)
                        retries = 0
                    time.sleep(3)
                    break
            if not messages:
                f.unlink(missing_ok=True)


# ---------- linking ----------

def pair(number):
    client = NewClient(DB)
    linked, needs_link = threading.Event(), threading.Event()
    client.event(PairStatusEv)(lambda _c, _ev: print("Linked. Finishing setup…", flush=True))
    client.event(ConnectedEv)(lambda _c, _ev: linked.set())
    client.event.qr(lambda _c, _data: needs_link.set())
    threading.Thread(target=client.connect, daemon=True).start()
    while not (linked.is_set() or needs_link.is_set()):
        time.sleep(0.5)
    if not linked.is_set():
        print(f"PAIRING CODE: {client.PairPhone(digits(number), True)}", flush=True)
        if not linked.wait(300):
            raise SystemExit("the code wasn't entered in time; run pair again")
    print("Done: the spare number is linked to this server.", flush=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        if args == ["serve"]:
            serve()
        elif len(args) == 2 and args[0] == "pair":
            pair(args[1])
        elif args in (["add-number"], ["remove-number"]):
            edit_numbers(args[0] == "add-number")
        else:
            raise SystemExit(__doc__)
    except SystemExit as e:
        if e.code not in (None, 0):
            print(e.code if isinstance(e.code, str) else "failed", file=sys.stderr, flush=True)
        os._exit(e.code if isinstance(e.code, int) else 1)
    os._exit(0)  # don't wait for WhatsApp's background threads to wind down
