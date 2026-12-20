# build: v7 fail-closed webhook signatures
"""
TAHAWY STORE - WhatsApp bot (Meta WhatsApp Cloud API).

One file, no database. State is in memory per customer, which is fine for a
single small instance: a restart loses conversations in progress, nothing else.

Env vars (all config, no secrets in the file):
  WHATSAPP_TOKEN      Meta access token (required)
  PHONE_NUMBER_ID     WhatsApp business phone number id (required)
  VERIFY_TOKEN        webhook verify token, any string you choose (default below)
  APP_SECRET          Meta app secret, used to verify X-Hub-Signature-256
  TELEGRAM_BOT_TOKEN  Telegram bot that notifies the admin (optional)
  TELEGRAM_ADMIN_ID   Telegram chat id of the admin (optional)
  WALLET_NUMBER       Vodafone Cash wallet (default 01210111960)
"""

import hashlib
import hmac
import json
import os
import threading
import time
import traceback
import uuid

import requests
from flask import Flask, request

TOKEN = os.environ.get("WHATSAPP_TOKEN", "").strip()
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "").strip()
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "tahawy-verify-2026").strip()
APP_SECRET = os.environ.get("APP_SECRET", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_ADMIN = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
WALLET = os.environ.get("WALLET_NUMBER", "01210111960").strip()
TG_HOOK_KEY = os.environ.get("TELEGRAM_HOOK_KEY", "tahawy-tg-2026").strip()
TG_SET_WEBHOOK = os.environ.get("TELEGRAM_SET_WEBHOOK", "").strip().lower() in ("1", "true", "yes")
PUBLIC_URL = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL") or "").rstrip("/")

GRAPH = "https://graph.facebook.com/v21.0"
STORE = "TAHAWY STORE"

CASH = [
    ("30UC", 40),
    ("60UC", 55),
    ("325UC", 280),
    ("660UC", 570),
    ("1800UC", 1425),
]
PRICE = dict(CASH)

app = Flask(__name__)

state = {}
state_lock = threading.Lock()
seen = []
seen_lock = threading.Lock()
orders = {}
orders_lock = threading.Lock()
counter = {"n": 0}
counter_lock = threading.Lock()

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


# ---------------------------------------------------------------- helpers

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def digits(text):
    return (text or "").translate(ARABIC_DIGITS)


def graph_post(payload):
    r = requests.post(
        f"{GRAPH}/{PHONE_NUMBER_ID}/messages",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    if r.status_code >= 300:
        log("send failed", r.status_code, r.text[:400])
    return r


def send_text(wa_id, body):
    graph_post(
        {
            "messaging_product": "whatsapp",
            "to": wa_id,
            "type": "text",
            "text": {"body": body[:4096], "preview_url": False},
        }
    )


SUPPORT_LINK = "https://wa.me/201210111960"


def send_buttons(wa_id, body, buttons=None):
    """Message with quick-reply buttons (max 3). Falls back to plain text."""
    if not buttons:
        buttons = [("cmd:menu", "🏠 القائمة الرئيسية"), ("cmd:support", "🛟 للشكوى والدعم")]
    r = graph_post(
        {
            "messaging_product": "whatsapp",
            "to": wa_id,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body[:1024]},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": i, "title": t[:20]}}
                        for i, t in buttons[:3]
                    ]
                },
            },
        }
    )
    if getattr(r, "status_code", 200) >= 300:
        send_text(wa_id, body + "\n\nاكتب: قائمة")


def support_intro(wa_id, name=""):
    s = get_session(wa_id, name)
    s["step"] = "support"
    send_text(
        wa_id,
        "🛟 للشكوى والدعم\n\n"
        "اكتب شكوتك هنا وهنراجعها في أسرع وقت 🙏\n\n"
        "أو كلّمنا مباشرة على واتساب:\n" + SUPPORT_LINK,
    )


def send_packages(wa_id):
    """Interactive list: one row per package, so the customer taps instead of typing."""
    rows = [
        {
            "id": f"pkg:{pkg}",
            "title": f"{pkg} — {price} جنيه",
            "description": f"شحن {pkg.replace('UC', '')} شدة ببجي",
        }
        for pkg, price in CASH
    ]
    graph_post(
        {
            "messaging_product": "whatsapp",
            "to": wa_id,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "header": {"type": "text", "text": STORE},
                "body": {
                    "text": (
                        "مرحبًا بك في " + STORE + "\n"
                        "شحن سريع وآمن وبسعر مناسب لك\n\n"
                        "اختر الباقة من القائمة 👇\n"
                        "(أو اكتب رقمها أو حجمها: 1 أو 60UC)"
                    )
                },
                "footer": {"text": "مواعيد العمل من 9 صباحًا حتى 11 مساءً"},
                "action": {
                    "button": "اعرض الباقات",
                    "sections": [{"title": "الباقات المتاحة", "rows": rows}],
                },
            },
        }
    )


def get_media(media_id):
    """Return (bytes, content_type) for an inbound media id, or (None, None)."""
    try:
        r = requests.get(
            f"{GRAPH}/{media_id}",
            headers={"Authorization": f"Bearer {TOKEN}"},
            timeout=20,
        )
        if r.status_code >= 300:
            log("media lookup failed", r.status_code, r.text[:300])
            return None, None
        url = r.json().get("url")
        if not url:
            return None, None
        r2 = requests.get(url, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=60)
        if r2.status_code >= 300:
            log("media download failed", r2.status_code)
            return None, None
        return r2.content, r2.headers.get("Content-Type", "image/jpeg")
    except Exception as e:
        log("media error", e)
        return None, None


def order_buttons(order_id, wa_id):
    """Inline keyboard the admin taps to confirm or reject an order."""
    if not (order_id and wa_id):
        return None
    return json.dumps(
        {
            "inline_keyboard": [
                [
                    {"text": "✅ نعم تم الشحن", "callback_data": f"wa:ok:{order_id}:{wa_id}"},
                    {"text": "❌ رفض", "callback_data": f"wa:no:{order_id}:{wa_id}"},
                ]
            ]
        }
    )


def notify_admin(text, photo=None, photo_type="image/jpeg", order_id=None, wa_id=None):
    """Send the order to the admin's Telegram chat. Silent no-op if unconfigured."""
    if not (TG_TOKEN and TG_ADMIN):
        log("telegram not configured; order text:", text.replace("\n", " | "))
        return
    markup = order_buttons(order_id, wa_id)
    try:
        if photo:
            ext = "png" if "png" in (photo_type or "") else "jpg"
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                data={"chat_id": TG_ADMIN, "caption": text[:1024], **({"reply_markup": markup} if markup else {})},
                files={"photo": (f"proof.{ext}", photo, photo_type or "image/jpeg")},
                timeout=60,
            )
            if r.status_code < 300:
                if len(text) > 1024:
                    requests.post(
                        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                        data={"chat_id": TG_ADMIN, "text": text},
                        timeout=20,
                    )
                return
            log("telegram photo failed", r.status_code, r.text[:300])
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data={"chat_id": TG_ADMIN, "text": text, **({"reply_markup": markup} if markup else {})},
            timeout=20,
        )
    except Exception as e:
        log("telegram error", e)


def next_order_id():
    with counter_lock:
        counter["n"] += 1
        return f"WA-{counter['n']:04d}"


# ---------------------------------------------------------------- conversation

def menu_text():
    lines = [
        f"مرحبًا بك في {STORE}",
        "",
        "مواعيد العمل الرسمية من 9 صباحًا حتى 11 مساءً",
        "شحن سريع وآمن وبسعر مناسب لك",
        "",
        "اختر الباقة بكتابة رقمها أو حجمها (مثال: 2 أو 60UC):",
    ]
    for i, (pkg, price) in enumerate(CASH, 1):
        lines.append(f"{i}) {pkg} — {price} جنيه")
    return "\n".join(lines)


SIZE_TO_PKG = {pkg.replace("UC", ""): pkg for pkg, _ in CASH}


def parse_package(text):
    """Accept the menu number (1-5), the size alone (30, 60, 325, 660, 1800),
    or the label in any case and spacing (30UC, 60uc, "325 UC")."""
    t = digits(text).strip().upper().replace(" ", "")
    if not t:
        return None
    if t.isdigit() and 1 <= int(t) <= len(CASH):
        return CASH[int(t) - 1][0]
    if t in SIZE_TO_PKG:
        return SIZE_TO_PKG[t]
    if t.endswith("UC") and t[:-2] in SIZE_TO_PKG:
        return SIZE_TO_PKG[t[:-2]]
    return None


def choose_package(wa_id, pkg, name=""):
    s = get_session(wa_id, name)
    s["pkg"] = pkg
    s["step"] = "player_id"
    send_text(
        wa_id,
        f"✅ اخترت {pkg} — {PRICE[pkg]} جنيه\n\n"
        "اكتب ID اللاعب في ببجي.\n"
        "هتلاقيه في اللعبة: البروفايل ← ID",
    )


def new_session(wa_id, name=""):
    with state_lock:
        state[wa_id] = {"step": "menu", "name": name}
        return state[wa_id]


def get_session(wa_id, name=""):
    with state_lock:
        s = state.get(wa_id)
        if s is None:
            s = {"step": "menu", "name": name}
            state[wa_id] = s
        return s


def handle_text(wa_id, text, name=""):
    t = digits(text or "").strip()
    low = t.lower()
    s = get_session(wa_id, name)

    if low in ("قائمة", "القائمة", "منيو", "menu", "start", "ابدأ", "ابدا", "/start", "0",
               "hi", "hello", "hey", "السلام عليكم", "مرحبا", "مرحباً", "هاي",
               "صباح الخير", "مساء الخير", "ازيك", "إزيك"):
        new_session(wa_id, name)
        send_packages(wa_id)
        return

    if s["step"] == "menu":
        pkg = parse_package(t)
        if not pkg:
            send_text(wa_id, "مش فاهم اختيارك 🙏 اختار من القائمة:")
            send_packages(wa_id)
            return
        choose_package(wa_id, pkg, name)
        return

    if s["step"] == "player_id":
        pid = t.replace(" ", "")
        if not pid.isdigit() or not (6 <= len(pid) <= 15):
            send_text(wa_id, "الـ ID لازم يكون أرقام بس (من 6 لـ 15 رقم).\nاكتبه تاني 👇")
            return
        s["pubg"] = pid
        s["step"] = "proof"
        send_text(
            wa_id,
            f"💸 حوّل {PRICE[s['pkg']]} جنيه على محفظة فودافون كاش:\n{WALLET}\n\n"
            "ابعت اسكرين التحويل هنا 👇",
        )
        return

    if s["step"] == "proof":
        send_text(wa_id, "مستني اسكرين التحويل 📸\nابعت صورة التحويل هنا 👇")
        return

    if s["step"] == "sender":
        sender = t.replace(" ", "")
        if not sender.isdigit() or not (9 <= len(sender) <= 15):
            send_text(wa_id, "اكتب رقم الموبايل اللي حوّلت منه (أرقام بس) 📱")
            return
        s["sender"] = sender
        s["step"] = "done"
        order_id = next_order_id()
        s["order_id"] = order_id
        send_buttons(
            wa_id,
            "⏳ تم استلام طلبك وجاري مراجعة البيانات 🔍\n"
            "⏱️ الوقت المقدر من 1 إلى 10 دقائق كحد أقصى",
        )
        summary = (
            "🆕 طلب جديد (واتساب)\n"
            f"🆔 رقم الطلب: {order_id}\n"
            f"🎮 الباقة: {s['pkg']}\n"
            f"💰 السعر: {PRICE[s['pkg']]} جنيه\n"
            f"🔢 ID اللاعب: {s['pubg']}\n"
            f"📱 الرقم اللي حوّل منه: {sender}\n"
            f"💬 رقم الواتساب: {wa_id}\n"
            f"👤 الاسم: {s.get('name') or '-'}"
        )
        with orders_lock:
            orders[order_id] = {"wa_id": wa_id, "pkg": s["pkg"], "pubg": s["pubg"]}
        notify_admin(summary, s.get("proof"), s.get("proof_type", "image/jpeg"),
                     order_id=order_id, wa_id=wa_id)
        return

    if s["step"] == "support":
        s["step"] = "done"
        send_buttons(wa_id, "✅ وصلتنا شكوتك وهنراجعها ونرد عليك في أسرع وقت 🙏")
        notify_admin(
            "🛟 شكوى جديدة (واتساب)\n"
            f"💬 رقم الواتساب: {wa_id}\n"
            f"👤 الاسم: {s.get('name') or '-'}\n\n"
            f"{t[:900]}"
        )
        return

    if s["step"] == "done":
        send_buttons(wa_id, "طلبك تحت المراجعة ✅")
        return

    new_session(wa_id, name)
    send_text(wa_id, menu_text())


def handle_image(wa_id, media_id, mime, name=""):
    s = get_session(wa_id, name)
    if s["step"] not in ("proof", "menu"):
        send_text(wa_id, "وصلت الصورة ✅ بس محتاجين تكمل الطلب الأول.\nاكتب: قائمة")
        return
    if s["step"] == "menu":
        send_text(wa_id, "وصلت الصورة ✅ اختار الباقة من القائمة:")
        send_packages(wa_id)
        return
    body, ctype = get_media(media_id)
    if body is None:
        send_text(wa_id, "مقدرتش أستلم الصورة 😕\nابعت اسكرين التحويل تاني 👇")
        return
    s["proof"] = body
    s["proof_type"] = ctype or mime or "image/jpeg"
    s["step"] = "sender"
    send_text(wa_id, "تمام ✅ وصل الاسكرين\nدلوقتي اكتب الرقم اللي حوّلت منو 📱")


def handle_message(msg):
    wa_id = (msg.get("from") or "").strip()
    if not wa_id:
        return
    name = ((msg.get("profile") or {}).get("name") or "").strip()
    mtype = msg.get("type")

    if mtype == "text":
        handle_text(wa_id, (msg.get("text") or {}).get("body", ""), name)
    elif mtype == "image":
        img = msg.get("image") or {}
        handle_image(wa_id, img.get("id"), img.get("mime_type"), name)
    elif mtype == "interactive":
        inter = msg.get("interactive") or {}
        lr = inter.get("list_reply") or {}
        br = inter.get("button_reply") or {}
        rid = (lr.get("id") or br.get("id") or "").strip()
        title = (lr.get("title") or br.get("title") or "").strip()
        log("interactive reply", rid or title)
        if rid.startswith("pkg:"):
            pkg = rid[4:]
            if pkg in PRICE:
                choose_package(wa_id, pkg, name)
                return
        if rid == "cmd:menu":
            new_session(wa_id, name)
            send_packages(wa_id)
            return
        if rid == "cmd:support":
            support_intro(wa_id, name)
            return
        if rid.startswith("pay:"):
            handle_text(wa_id, "تم التحويل", name)
            return
        handle_text(wa_id, title or rid, name)
    elif mtype == "button":
        reply = (msg.get("button") or {}).get("text", "")
        handle_text(wa_id, reply, name)
    else:
        send_text(wa_id, "محتاج رد بالكتابة أو صورة التحويل 📸\nاكتب: قائمة")


def process(payload):
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for msg in value.get("messages") or []:
                mid = msg.get("id")
                with seen_lock:
                    if mid and mid in seen:
                        continue
                    if mid:
                        seen.append(mid)
                        if len(seen) > 500:
                            del seen[:250]
                try:
                    handle_message(msg)
                except Exception:
                    log("handler error")
                    traceback.print_exc()


# ---------------------------------------------------------------- telegram

CONFIRM_TEXT = (
    "🎉🎊 مبروووك تم الشحن 🎉🎊\n"
    "🎮 نتمنى لك وقت ممتع في اللعبة\n"
    "شكرا لانتظارك 🙏❤️ نتمنا تزورنا تاني 🥰\n\n"
    "للدعم المباشر: " + SUPPORT_LINK
)
REJECT_TEXT = (
    "❌ للأسف مقدرناش نأكد تحويلك.\n\n"
    "راجع بيانات التحويل وابعتلنا تاني، أو كلّمنا على الدعم وهنساعدك 🙏\n\n"
    "للدعم المباشر: " + SUPPORT_LINK
)


def tg_answer(cb_id, text=""):
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/answerCallbackQuery",
            data={"callback_query_id": cb_id, "text": text[:200]},
            timeout=15,
        )
    except Exception as e:
        log("tg answer error", e)


def tg_clear_buttons(msg, note):
    """Replace the inline keyboard with a one-line status so a second tap is impossible."""
    try:
        chat_id = ((msg.get("chat") or {}).get("id"))
        mid = msg.get("message_id")
        if not (chat_id and mid):
            return
        old = msg.get("caption") or msg.get("text") or ""
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/editMessageReplyMarkup",
            data={"chat_id": chat_id, "message_id": mid, "reply_markup": json.dumps({"inline_keyboard": []})},
            timeout=15,
        )
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data={"chat_id": chat_id, "text": note},
            timeout=15,
        )
        if old:
            pass
    except Exception as e:
        log("tg edit error", e)


def handle_tg_update(upd):
    cq = upd.get("callback_query") or {}
    data = (cq.get("data") or "").strip()
    if not data:
        return
    parts = data.split(":")
    if len(parts) < 4 or parts[0] != "wa":
        return
    action, order_id, wa_id = parts[1], parts[2], parts[3]
    log("tg callback", action, order_id, wa_id)
    if action == "ok":
        send_buttons(wa_id, CONFIRM_TEXT)
        tg_answer(cq.get("id"), "تم إرسال رسالة التأكيد للعميل")
        tg_clear_buttons(cq.get("message") or {}, f"✅ تم الشحن — {order_id}")
    elif action == "no":
        send_buttons(wa_id, REJECT_TEXT)
        tg_answer(cq.get("id"), "تم إرسال رسالة الرفض للعميل")
        tg_clear_buttons(cq.get("message") or {}, f"❌ تم الرفض — {order_id}")


# ---------------------------------------------------------------- web

@app.get("/")
def home():
    return "Bot is running!"


@app.get("/health")
def health():
    return {"ok": True, "configured": bool(TOKEN and PHONE_NUMBER_ID),
            "signature_enforced": bool(APP_SECRET)}


@app.get("/webhook")
def verify():
    args = request.args
    if args.get("hub.mode") == "subscribe" and args.get("hub.verify_token") == VERIFY_TOKEN:
        return args.get("hub.challenge", ""), 200
    return "forbidden", 403


@app.post("/tg/<key>")
def tg_hook(key):
    if key != TG_HOOK_KEY:
        return "forbidden", 403
    upd = request.get_json(force=True, silent=True) or {}
    threading.Thread(target=handle_tg_update, args=(upd,), daemon=True).start()
    return "ok", 200


@app.post("/webhook")
def webhook():
    raw = request.get_data()
    if not APP_SECRET:
        # Fail closed: without the app secret there is no way to tell Meta from
        # anyone else, so nothing is accepted.
        log("REJECTED webhook: APP_SECRET is not set, refusing every event")
        return "app secret not configured", 403
    header = request.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not header or not hmac.compare_digest(expected, header):
        log("REJECTED webhook: bad or missing signature")
        return "forbidden", 403
    try:
        payload = request.get_json(force=True, silent=True) or {}
    except Exception:
        payload = {}
    threading.Thread(target=process, args=(payload,), daemon=True).start()
    return "ok", 200


if __name__ == "__main__":
    log("starting", "configured=" + str(bool(TOKEN and PHONE_NUMBER_ID)), "telegram=" + str(bool(TG_TOKEN and TG_ADMIN)))
    log("webhook signatures:", "ENFORCED" if APP_SECRET else "APP_SECRET MISSING - every POST will be refused")
    if TG_TOKEN and TG_SET_WEBHOOK and PUBLIC_URL:
        try:
            hook = f"{PUBLIC_URL}/tg/{TG_HOOK_KEY}"
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/setWebhook",
                data={"url": hook, "allowed_updates": json.dumps(["callback_query"])},
                timeout=20,
            )
            log("telegram setWebhook", hook, "->", r.status_code, (r.text or "")[:200])
        except Exception as e:
            log("telegram setWebhook error", e)
    if TG_TOKEN:
        try:
            r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getWebhookInfo", timeout=15)
            info = (r.json() or {}).get("result") or {}
            log("telegram webhook url:", (info.get("url") or "(none - polling)"),
                "pending:", info.get("pending_update_count"))
        except Exception as e:
            log("telegram webhook info error", e)
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
