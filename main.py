import os
import re
import uuid
import httpx
import json
import logging
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import PlainTextResponse
from supabase import create_client, Client

app = FastAPI()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("whatsapp_webhook")

# Environment Variables (Set these in Railway -> Variables)
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
WHATSAPP_TOKEN = os.environ["WHATSAPP_TOKEN"]
PHONE_NUMBER_ID = os.environ["PHONE_NUMBER_ID"]
VERIFY_TOKEN = os.environ["VERIFY_TOKEN"]

sb: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
PKT = ZoneInfo("Asia/Karachi")
UTC = ZoneInfo("UTC")


# =========================================================
# WHATSAPP CLOUD API HELPERS
# =========================================================
async def send_wa(payload: dict):
    url = f"https://graph.facebook.com/v22.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(url, headers=headers, json=payload)
        res.raise_for_status()


async def send_text(to: str, body: str):
    await send_wa({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": body},
    })


async def send_buttons(to: str, body: str, buttons: list[tuple[str, str]]):
    # Max 3 buttons, title <= 20 chars
    await send_wa({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": bid, "title": title[:20]}}
                    for bid, title in buttons[:3]
                ]
            },
        },
    })


async def send_list(to: str, body: str, button_label: str, section_title: str, rows: list[dict]):
    # Max 10 rows, title <= 24 chars, description <= 72 chars
    formatted_rows = []
    for r in rows[:10]:
        item = {"id": r["id"], "title": r["title"][:24]}
        if r.get("description"):
            item["description"] = r["description"][:72]
        formatted_rows.append(item)

    await send_wa({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body},
            "action": {
                "button": button_label[:20],
                "sections": [{"title": section_title[:24], "rows": formatted_rows}],
            },
        },
    })


# =========================================================
# AVAILABILITY & SLOT GENERATION (ASIA/KARACHI)
# =========================================================
def get_open_slots_for_date(doctor_id: str, target_date: date) -> list[datetime]:
    dow = (target_date.weekday() + 1) % 7  # Convert Mon=0..Sun=6 to Sun=0..Sat=6
    sched_res = (
        sb.table("doctor_schedules")
        .select("*")
        .eq("doctor_id", doctor_id)
        .eq("day_of_week", dow)
        .eq("is_active", True)
        .execute()
    )
    if not sched_res.data:
        return []

    day_start_utc = datetime.combine(target_date, time.min, tzinfo=PKT).astimezone(UTC)
    day_end_utc = datetime.combine(target_date, time.max, tzinfo=PKT).astimezone(UTC)

    blocks = (
        sb.table("doctor_blocks")
        .select("starts_at, ends_at")
        .eq("doctor_id", doctor_id)
        .lt("starts_at", day_end_utc.isoformat())
        .gt("ends_at", day_start_utc.isoformat())
        .execute()
        .data
    )
    appts = (
        sb.table("appointments")
        .select("starts_at, ends_at")
        .eq("doctor_id", doctor_id)
        .neq("status", "cancelled")
        .lt("starts_at", day_end_utc.isoformat())
        .gt("ends_at", day_start_utc.isoformat())
        .execute()
        .data
    )
    now_utc = datetime.now(UTC)
    holds = (
        sb.table("slot_holds")
        .select("starts_at, ends_at")
        .eq("doctor_id", doctor_id)
        .gt("expires_at", now_utc.isoformat())
        .lt("starts_at", day_end_utc.isoformat())
        .gt("ends_at", day_start_utc.isoformat())
        .execute()
        .data
    )

    busy_ranges = []
    for row in blocks + appts + holds:
        busy_ranges.append((
            datetime.fromisoformat(row["starts_at"]),
            datetime.fromisoformat(row["ends_at"]),
        ))

    open_slots = []
    now_pkt = datetime.now(PKT)

    for s in sched_res.data:
        st = time.fromisoformat(s["start_time"])
        et = time.fromisoformat(s["end_time"])
        step = int(s["slot_minutes"])
        cursor = datetime.combine(target_date, st, tzinfo=PKT)
        end_dt = datetime.combine(target_date, et, tzinfo=PKT)

        while cursor + timedelta(minutes=step) <= end_dt:
            slot_end = cursor + timedelta(minutes=step)
            if cursor > now_pkt + timedelta(minutes=15):
                c_utc = cursor.astimezone(UTC)
                e_utc = slot_end.astimezone(UTC)
                overlaps = any(c_utc < b_end and e_utc > b_start for b_start, b_end in busy_ranges)
                if not overlaps:
                    open_slots.append(cursor)
            cursor = slot_end

    return sorted(open_slots)


def get_available_dates(doctor_id: str, days_ahead: int = 14) -> list[date]:
    today = datetime.now(PKT).date()
    dates = []
    for i in range(days_ahead):
        d = today + timedelta(days=i)
        if get_open_slots_for_date(doctor_id, d):
            dates.append(d)
        if len(dates) >= 10:
            break
    return dates


# =========================================================
# UI PROMPT HELPERS
# =========================================================
def t(lang: str, en: str, ur: str) -> str:
    return ur if lang == "ur" else en


async def show_main_menu(to: str, lang: str):
    await send_list(
        to,
        t(lang, "How can we help you today?", "ہم آج آپ کی کیا مدد کر سکتے ہیں؟"),
        t(lang, "View List", "فہرست دیکھیں"),
        t(lang, "Main Menu", "مین مینو"),
        [
            {"id": "menu_book", "title": t(lang, "Book Appointment", "اپائنٹمنٹ بک کریں")},
            {"id": "menu_manage", "title": t(lang, "Manage Appointment", "اپائنٹمنٹ تبدیل/منسوخ")},
            {"id": "menu_info", "title": t(lang, "Clinic Information", "کلینک کی معلومات")},
            {"id": "menu_staff", "title": t(lang, "Speak to Receptionist", "ریسپشنسٹ سے بات کریں")},
        ],
    )


async def show_doctors(to: str, lang: str):
    docs = sb.table("doctors").select("*").eq("is_active", True).execute().data
    if not docs:
        await send_text(to, t(lang, "No doctors are currently available.", "فی الحال کوئی ڈاکٹر دستیاب نہیں۔"))
        return
    rows = [
        {"id": f"doc_{d['id']}", "title": d["full_name"], "description": d["specialty"]}
        for d in docs
    ]
    await send_list(
        to,
        t(lang, "Please select a doctor:", "براہ کرم ڈاکٹر منتخب کریں:"),
        t(lang, "View List", "فہرست دیکھیں"),
        t(lang, "Doctors", "ڈاکٹرز"),
        rows,
    )


async def show_dates(to: str, lang: str, doctor_id: str):
    dates = get_available_dates(doctor_id)
    if not dates:
        await send_text(to, t(lang, "No dates available in the next 14 days.", "اگلے 14 دنوں میں کوئی تاریخ دستیاب نہیں۔"))
        return
    rows = [
        {"id": f"date_{d.isoformat()}", "title": d.strftime("%a %d-%b-%Y")}
        for d in dates
    ]
    await send_list(
        to,
        t(lang, "Select an available date:", "دستیاب تاریخ منتخب کریں:"),
        t(lang, "View List", "فہرست دیکھیں"),
        t(lang, "Available Dates", "دستیاب تاریخیں"),
        rows,
    )


async def show_time_windows_or_slots(to: str, lang: str, doctor_id: str, d_str: str):
    slots = get_open_slots_for_date(doctor_id, date.fromisoformat(d_str))
    if not slots:
        await send_text(to, t(lang, "No slots left on that date. Please pick another date.", "اس تاریخ پر کوئی وقت باقی نہیں۔ دوسری تاریخ منتخب کریں۔"))
        await show_dates(to, lang, doctor_id)
        return "SELECT_DATE"

    if len(slots) <= 10:
        rows = [
            {"id": f"slot_{s.astimezone(UTC).isoformat()}", "title": s.strftime("%I:%M %p")}
            for s in slots
        ]
        await send_list(
            to,
            t(lang, f"Available times for {d_str}:", f"{d_str} کے دستیاب اوقات:"),
            t(lang, "View List", "فہرست دیکھیں"),
            t(lang, "Time Slots", "اوقات"),
            rows,
        )
        return "SELECT_TIME"

    # Group into Morning (<12), Afternoon (12-17), Evening (>=17)
    btns = []
    if any(s.hour < 12 for s in slots):
        btns.append(("win_morning", t(lang, "Morning", "صبح")))
    if any(12 <= s.hour < 17 for s in slots):
        btns.append(("win_afternoon", t(lang, "Afternoon", "دوپہر")))
    if any(s.hour >= 17 for s in slots):
        btns.append(("win_evening", t(lang, "Evening", "شام")))

    await send_buttons(
        to,
        t(lang, "Select preferred time of day:", "دن کا مناسب وقت منتخب کریں:"),
        btns,
    )
    return "SELECT_WINDOW"


# =========================================================
# STATE MACHINE
# =========================================================
async def process_message(wa_user: str, sender_phone: str, input_type: str, val: str):
    sess_res = sb.table("sessions").select("*").eq("wa_user_id", wa_user).execute()
    if sess_res.data:
        sess = sess_res.data[0]
    else:
        sess = {"wa_user_id": wa_user, "language": "en", "state": "START", "draft_json": {}}
        sb.table("sessions").insert(sess).execute()

    lang = sess["language"]
    state = sess["state"]
    draft = sess["draft_json"] or {}
    lower_val = val.lower().strip()

    # Global reset or language switches
    if lower_val in {"hi", "hello", "salam", "assalam", "start", "menu", "0"}:
        state = "SELECT_LANG"
        draft = {}
        await send_buttons(
            wa_user,
            "Assalam-o-Alaikum! Welcome to our clinic.\nPlease select your preferred language / زبان منتخب کریں:",
            [("lang_en", "English"), ("lang_ur", "اردو")],
        )
        sb.table("sessions").update({"state": state, "draft_json": draft}).eq("wa_user_id", wa_user).execute()
        return

    if val == "lang_en" or lower_val == "english":
        lang = "en"
        state = "MAIN_MENU"
        sb.table("sessions").update({"language": lang, "state": state}).eq("wa_user_id", wa_user).execute()
        await show_main_menu(wa_user, lang)
        return

    if val == "lang_ur" or lower_val in {"urdu", "اردو"}:
        lang = "ur"
        state = "MAIN_MENU"
        sb.table("sessions").update({"language": lang, "state": state}).eq("wa_user_id", wa_user).execute()
        await show_main_menu(wa_user, lang)
        return

    # MAIN MENU
    if state == "MAIN_MENU":
        if val == "menu_book":
            state = "SELECT_DOCTOR"
            await show_doctors(wa_user, lang)
        elif val == "menu_manage":
            state = "MANAGE_ASK_NUM"
            await send_text(wa_user, t(lang, "Please enter your 6-digit appointment number (e.g., 100001):", "براہ کرم اپنا 6 ہندسوں کا اپائنٹمنٹ نمبر درج کریں (مثلاً 100001):"))
        elif val == "menu_info":
            await send_text(wa_user, t(lang, "Main Clinic\nTimings: Mon–Sat, 9:00 AM – 8:00 PM.", "مین کلینک\nاوقات: پیر تا ہفتہ، صبح 9 تا رات 8 بجے۔"))
            await show_main_menu(wa_user, lang)
        elif val == "menu_staff":
            await send_text(wa_user, t(lang, "Our receptionist has been notified and will message you shortly.", "ہمارے ریسپشنسٹ کو مطلع کر دیا گیا ہے، جلد رابطہ کیا جائے گا۔"))
            state = "START"
        else:
            await show_main_menu(wa_user, lang)

    # SELECT DOCTOR
    elif state == "SELECT_DOCTOR" and val.startswith("doc_"):
        doc_id = val.replace("doc_", "")
        doc = sb.table("doctors").select("*").eq("id", doc_id).single().execute().data
        draft["doctor_id"] = doc_id
        draft["doctor_name"] = doc["full_name"]
        if doc["supports_online"]:
            state = "SELECT_MODE"
            await send_buttons(
                wa_user,
                t(lang, "Select consultation type:", "مشورے کی قسم منتخب کریں:"),
                [("mode_in_person", t(lang, "In-Person", "کلینک میں")), ("mode_online", t(lang, "Online", "آن لائن"))],
            )
        else:
            draft["mode"] = "in_person"
            state = "SELECT_DATE"
            await show_dates(wa_user, lang, doc_id)

    # SELECT MODE
    elif state == "SELECT_MODE" and val in {"mode_in_person", "mode_online"}:
        draft["mode"] = "online" if val == "mode_online" else "in_person"
        state = "SELECT_DATE"
        await show_dates(wa_user, lang, draft["doctor_id"])

    # SELECT DATE
    elif state == "SELECT_DATE" and val.startswith("date_"):
        d_str = val.replace("date_", "")
        draft["date"] = d_str
        state = await show_time_windows_or_slots(wa_user, lang, draft["doctor_id"], d_str)

    # SELECT TIME WINDOW
    elif state == "SELECT_WINDOW" and val.startswith("win_"):
        slots = get_open_slots_for_date(draft["doctor_id"], date.fromisoformat(draft["date"]))
        if val == "win_morning":
            filtered = [s for s in slots if s.hour < 12]
        elif val == "win_afternoon":
            filtered = [s for s in slots if 12 <= s.hour < 17]
        else:
            filtered = [s for s in slots if s.hour >= 17]

        rows = [
            {"id": f"slot_{s.astimezone(UTC).isoformat()}", "title": s.strftime("%I:%M %p")}
            for s in filtered[:10]
        ]
        state = "SELECT_TIME"
        await send_list(
            wa_user,
            t(lang, "Select your preferred 10-minute slot:", "اپنا 10 منٹ کا وقت منتخب کریں:"),
            t(lang, "View List", "فہرست دیکھیں"),
            t(lang, "Time Slots", "اوقات"),
            rows,
        )

    # SELECT SLOT -> ATOMIC 5-MIN LOCK
    elif state == "SELECT_TIME" and val.startswith("slot_"):
        slot_iso = val.replace("slot_", "")
        hold_res = sb.rpc("hold_slot", {
            "p_doctor_id": draft["doctor_id"],
            "p_starts_at": slot_iso,
            "p_slot_minutes": 10,
            "p_wa_user_id": wa_user,
        }).execute().data

        if not hold_res.get("ok"):
            await send_text(wa_user, t(lang, "Sorry, that slot was just taken. Please pick another time:", "معذرت، یہ وقت ابھی بک ہو گیا ہے۔ دوسرا وقت منتخب کریں:"))
            state = await show_time_windows_or_slots(wa_user, lang, draft["doctor_id"], draft["date"])
        else:
            draft["slot_iso"] = slot_iso
            # Check if family/existing patients already exist on this WhatsApp number
            existing = sb.table("patients").select("*").eq("primary_phone", sender_phone).execute().data
            if existing:
                state = "SELECT_PATIENT_PROFILE"
                rows = [
                    {"id": f"pat_{p['id']}", "title": p["full_name"], "description": f"MR: {p['mr_number']} | {p['age']}y {p['gender']}"}
                    for p in existing[:9]
                ]
                rows.append({"id": "pat_new", "title": t(lang, "+ New Patient", "+ نیا مریض")})
                await send_list(
                    wa_user,
                    t(lang, "Select patient or add a new family member:", "مریض منتخب کریں یا نیا نام شامل کریں:"),
                    t(lang, "View List", "فہرست دیکھیں"),
                    t(lang, "Patients", "مریض"),
                    rows,
                )
            else:
                state = "ASK_PATIENT_TYPE"
                await send_buttons(
                    wa_user,
                    t(lang, "Are you an existing patient or a new patient?", "کیا آپ پرانے مریض ہیں یا نئے؟"),
                    [("pat_existing", t(lang, "Existing Patient", "پرانا مریض")), ("pat_new", t(lang, "New Patient", "نیا مریض"))],
                )

    # PATIENT IDENTIFICATION
    elif state in {"SELECT_PATIENT_PROFILE", "ASK_PATIENT_TYPE"}:
        if val.startswith("pat_") and val not in {"pat_new", "pat_existing"}:
            pid = val.replace("pat_", "")
            pat = sb.table("patients").select("*").eq("id", pid).single().execute().data
            draft["patient"] = pat
            state = "CHECK_PHONE"
        elif val == "pat_existing":
            state = "ASK_MR_OR_PHONE"
            await send_text(wa_user, t(lang, "Please enter your MR Number or registered 03xxxxxxxxx phone number:", "براہ کرم اپنا ایم آر نمبر یا رجسٹرڈ 03xxxxxxxxx نمبر درج کریں:"))
        elif val == "pat_new":
            state = "ASK_NEW_DETAILS"
            await send_text(wa_user, t(lang, "Please enter patient's Full Name, Age, and Gender (e.g., Neelofar Idrees, 54, Female):", "مریض کا پورا نام، عمر اور جنس درج کریں (مثلاً: نیلوفر ادریس، 54، خاتون):"))

    elif state == "ASK_MR_OR_PHONE":
        q = val.strip()
        found = sb.table("patients").select("*").or_(f"mr_number.eq.{q},primary_phone.eq.{q}").execute().data
        if not found:
            await send_text(wa_user, t(lang, "Record not found. Please enter Full Name, Age, and Gender to register as new:", "ریکارڈ نہیں ملا۔ نئے اندراج کے لیے پورا نام، عمر اور جنس لکھیں:"))
            state = "ASK_NEW_DETAILS"
        else:
            draft["patient"] = found[0]
            state = "CHECK_PHONE"

    elif state == "ASK_NEW_DETAILS":
        # Parse "Name, Age, Gender"
        age_match = re.search(r"\b(\d{1,3})\b", val)
        gender = "Female" if re.search(r"\b(female|f|woman|girl|خاتون|عورت)\b", lower_val) else (
            "Male" if re.search(r"\b(male|m|man|boy|مرد)\b", lower_val) else None
        )
        name_clean = re.sub(r"[\d,]+|\b(years?|yrs?|male|female|m|f|خاتون|مرد)\b", "", val, flags=re.I).strip()

        if not age_match or not gender or len(name_clean) < 2:
            await send_text(wa_user, t(lang, "Please include Name, Age, and Gender clearly (e.g., Ali Khan, 32, Male):", "براہ کرم نام، عمر اور جنس واضح لکھیں (مثلاً: علی خان، 32، مرد):"))
        else:
            mr = f"MR-{uuid.uuid4().hex[:6].upper()}"
            new_pat = sb.table("patients").insert({
                "mr_number": mr,
                "full_name": name_clean.title(),
                "age": int(age_match.group(1)),
                "gender": gender,
                "primary_phone": sender_phone,
            }).execute().data[0]
            draft["patient"] = new_pat
            state = "CHECK_PHONE"

    # PHONE VALIDATION (FOREIGN VS 03XXXXXXXXX)
    if state == "CHECK_PHONE":
        if sender_phone.startswith("92"):
            draft["contact_phone"] = "0" + sender_phone[2:]
            state = "CONFIRM_SUMMARY"
        else:
            state = "ASK_PK_PHONE_CHOICE"
            await send_buttons(
                wa_user,
                t(lang, f"Your WhatsApp number ({sender_phone}) is outside Pakistan. Use this number or enter a Pakistani 03#?", "آپ کا واٹس ایپ نمبر پاکستان سے باہر کا ہے۔ یہی نمبر استعمال کریں یا پاکستانی 03 نمبر دیں؟"),
                [("phone_use_wa", t(lang, "Use This Number", "یہی نمبر رکھیں")), ("phone_enter_pk", t(lang, "Give 03 Number", "پاکستانی نمبر دیں"))],
            )
            sb.table("sessions").update({"state": state, "draft_json": draft}).eq("wa_user_id", wa_user).execute()
            return

    elif state == "ASK_PK_PHONE_CHOICE":
        if val == "phone_use_wa":
            draft["contact_phone"] = sender_phone
            state = "CONFIRM_SUMMARY"
        elif val == "phone_enter_pk":
            state = "ENTER_PK_PHONE"
            await send_text(wa_user, t(lang, "Please enter Pakistani mobile number starting with 03 (11 digits):", "براہ کرم 03 سے شروع ہونے والا 11 ہندسوں کا نمبر درج کریں:"))

    elif state == "ENTER_PK_PHONE":
        digits = re.sub(r"\D", "", val)
        if re.match(r"^03\d{9}$", digits):
            draft["contact_phone"] = digits
            state = "CONFIRM_SUMMARY"
        else:
            await send_text(wa_user, t(lang, "Invalid number. Must start with 03 and be 11 digits (e.g., 03339095214):", "غلط نمبر۔ 03 سے شروع ہونے والا 11 ہندسوں کا نمبر لکھیں:"))

    # FINAL SUMMARY SCREEN
    if state == "CONFIRM_SUMMARY":
        dt_pkt = datetime.fromisoformat(draft["slot_iso"]).astimezone(PKT)
        pat = draft["patient"]
        summary = (
            f"*APPOINTMENT SUMMARY*\n"
            f"Doctor: {draft['doctor_name']}\n"
            f"Patient: {pat['full_name']} ({pat['age']}y, {pat['gender']})\n"
            f"Consultation: {'Online' if draft['mode'] == 'online' else 'In-Person'}\n"
            f"Date: {dt_pkt.strftime('%A, %d %b %Y')}\n"
            f"Time: {dt_pkt.strftime('%I:%M %p')}\n"
            f"Contact: {draft['contact_phone']}"
        )
        state = "AWAIT_CONFIRM"
        await send_buttons(
            wa_user,
            summary,
            [
                ("btn_confirm", t(lang, "Confirm", "تصدیق کریں")),
                ("btn_change", t(lang, "Change", "تبدیل کریں")),
                ("btn_cancel", t(lang, "Cancel", "منسوخ کریں")),
            ],
        )

    # CONFIRM / CHANGE / CANCEL
    elif state == "AWAIT_CONFIRM":
        if val == "btn_confirm":
            conf = sb.rpc("confirm_appointment", {
                "p_doctor_id": draft["doctor_id"],
                "p_patient_id": draft["patient"]["id"],
                "p_starts_at": draft["slot_iso"],
                "p_slot_minutes": 10,
                "p_consultation_type": draft["mode"],
                "p_booking_source": "whatsapp",
                "p_contact_phone": draft["contact_phone"],
                "p_wa_user_id": wa_user,
            }).execute().data

            if not conf.get("ok"):
                await send_text(wa_user, t(lang, "Your 5-minute hold expired or the slot was taken. Please pick a new time.", "آپ کا 5 منٹ کا وقت ختم ہو گیا ہے۔ براہ کرم نیا وقت منتخب کریں۔"))
                state = await show_time_windows_or_slots(wa_user, lang, draft["doctor_id"], draft["date"])
            else:
                dt_pkt = datetime.fromisoformat(draft["slot_iso"]).astimezone(PKT)
                receipt = (
                    f"✅ *Appointment Confirmed*\n\n"
                    f"Appointment Number: *{conf['appt_number']}*\n"
                    f"Doctor: {draft['doctor_name']}\n"
                    f"Patient: {draft['patient']['full_name']}\n"
                    f"Date: {dt_pkt.strftime('%d %b %Y')}\n"
                    f"Time: {dt_pkt.strftime('%I:%M %p')}\n"
                    f"Location: Main Clinic\n\n"
                    f"Please arrive 10 minutes before your appointment."
                )
                await send_text(wa_user, receipt)
                state = "START"
                draft = {}

        elif val == "btn_change":
            sb.table("slot_holds").delete().eq("wa_user_id", wa_user).execute()
            state = "SELECT_DATE"
            await show_dates(wa_user, lang, draft["doctor_id"])

        elif val == "btn_cancel":
            sb.table("slot_holds").delete().eq("wa_user_id", wa_user).execute()
            await send_text(wa_user, t(lang, "Booking cancelled. Send 'Hi' anytime to start again.", "بکنگ منسوخ کر دی گئی ہے۔ دوبارہ شروع کرنے کے لیے 'Hi' بھیجیں۔"))
            state = "START"
            draft = {}

    # MANAGE EXISTING APPOINTMENT (VIEW / CANCEL)
    elif state == "MANAGE_ASK_NUM":
        digits = re.sub(r"\D", "", val)
        appt_res = sb.table("appointments").select("*, doctors(full_name), patients(full_name, primary_phone)").eq("appt_number", int(digits or 0)).execute().data
        if not appt_res or appt_res[0]["status"] == "cancelled":
            await send_text(wa_user, t(lang, "Active appointment not found. Check the 6-digit number and try again:", "فعال اپائنٹمنٹ نہیں ملی۔ 6 ہندسوں کا نمبر چیک کر کے دوبارہ لکھیں:"))
        else:
            appt = appt_res[0]
            draft["manage_appt_id"] = appt["id"]
            draft["manage_appt_num"] = appt["appt_number"]
            dt_pkt = datetime.fromisoformat(appt["starts_at"]).astimezone(PKT)
            info = (
                f"Appointment *#{appt['appt_number']}*\n"
                f"Doctor: {appt['doctors']['full_name']}\n"
                f"Patient: {appt['patients']['full_name']}\n"
                f"Date/Time: {dt_pkt.strftime('%d %b %Y at %I:%M %p')}"
            )
            state = "MANAGE_ACTION"
            await send_buttons(
                wa_user,
                info,
                [
                    ("mng_cancel", t(lang, "Cancel Appt", "منسوخ کریں")),
                    ("mng_menu", t(lang, "Main Menu", "مین مینو")),
                ],
            )

    elif state == "MANAGE_ACTION":
        if val == "mng_cancel":
            sb.table("appointments").update({"status": "cancelled"}).eq("id", draft["manage_appt_id"]).execute()
            await send_text(wa_user, t(lang, f"Appointment #{draft['manage_appt_num']} has been cancelled.", f"اپائنٹمنٹ #{draft['manage_appt_num']} منسوخ کر دی گئی ہے۔"))
            state = "START"
            draft = {}
        else:
            state = "MAIN_MENU"
            await show_main_menu(wa_user, lang)

    sb.table("sessions").update({
        "language": lang,
        "state": state,
        "draft_json": draft,
        "updated_at": datetime.now(UTC).isoformat(),
    }).eq("wa_user_id", wa_user).execute()


# =========================================================
# FASTAPI ENDPOINTS
# =========================================================
@app.get("/")
async def health():
    return {"status": "running"}


@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """Meta webhook verification endpoint."""
    if hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        logger.info("META WEBHOOK VERIFICATION SUCCESSFUL")
        # Meta expects the challenge as plain text, not a JSON number.
        return PlainTextResponse(content=hub_challenge or "", status_code=200)

    logger.warning("META WEBHOOK VERIFICATION FAILED")
    raise HTTPException(status_code=403, detail="Invalid verify token")


@app.post("/webhook")
async def receive_webhook(request: Request):
    """Receive WhatsApp messages and status notifications from Meta."""
    try:
        raw_body = await request.body()
        logger.info("INCOMING META WEBHOOK POST RECEIVED (%s bytes)", len(raw_body))

        try:
            body = json.loads(raw_body)
        except json.JSONDecodeError:
            logger.exception("Webhook body was not valid JSON")
            raise HTTPException(status_code=400, detail="Invalid JSON")

        if body.get("object") != "whatsapp_business_account":
            logger.warning("Ignoring unexpected webhook object: %s", body.get("object"))
            return {"status": "ignored"}

        for entry in body.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})

                # Meta also sends delivery/read/failure status events. They are not messages.
                for status in value.get("statuses", []):
                    logger.info(
                        "WHATSAPP STATUS EVENT: id=%s status=%s",
                        status.get("id"), status.get("status")
                    )

                for msg in value.get("messages", []):
                    msg_id = msg.get("id")
                    wa_user = msg.get("from")
                    sender_phone = msg.get("from", "")
                    message_type = msg.get("type")

                    logger.info(
                        "WHATSAPP MESSAGE RECEIVED: id=%s sender=%s type=%s",
                        msg_id, wa_user, message_type
                    )

                    if not wa_user:
                        logger.warning("Skipping message without sender number: %s", msg_id)
                        continue

                    # Deduplicate if the processed_webhooks table is configured.
                    # A duplicate event is skipped; other DB errors are logged but
                    # do not silently discard the incoming WhatsApp message.
                    if msg_id:
                        try:
                            sb.table("processed_webhooks").insert(
                                {"wa_message_id": msg_id}
                            ).execute()
                        except Exception as dedupe_error:
                            error_text = str(dedupe_error).lower()
                            is_duplicate = (
                                "23505" in error_text
                                or "duplicate key" in error_text
                                or "unique constraint" in error_text
                            )
                            if is_duplicate:
                                logger.info("Duplicate webhook ignored: %s", msg_id)
                                continue
                            logger.exception(
                                "Deduplication insert failed for %s; processing message anyway. "
                                "Check that processed_webhooks exists and has a unique constraint.",
                                msg_id
                            )

                    try:
                        if message_type == "text":
                            message_text = msg.get("text", {}).get("body", "")
                            if not message_text:
                                logger.warning("Empty text message: %s", msg_id)
                                continue
                            await process_message(
                                wa_user, sender_phone, "text", message_text
                            )

                        elif message_type == "interactive":
                            interactive = msg.get("interactive", {})
                            interactive_type = interactive.get("type")
                            selected_value = None

                            if interactive_type == "list_reply":
                                selected_value = interactive.get("list_reply", {}).get("id")
                            elif interactive_type == "button_reply":
                                selected_value = interactive.get("button_reply", {}).get("id")

                            if selected_value:
                                await process_message(
                                    wa_user, sender_phone, "choice", selected_value
                                )
                            else:
                                logger.warning(
                                    "Unsupported or incomplete interactive message: %s",
                                    msg_id
                                )

                        else:
                            logger.info(
                                "Unsupported WhatsApp message type: %s (id=%s)",
                                message_type, msg_id
                            )

                    except Exception:
                        logger.exception("MESSAGE PROCESSING FAILED: %s", msg_id)
                        # Return 500 so Meta can retry transient processing failures.
                        raise

        return {"status": "ok"}

    except HTTPException:
        raise
    except Exception:
        logger.exception("UNHANDLED WHATSAPP WEBHOOK ERROR")
        raise HTTPException(status_code=500, detail="Webhook processing failed")
