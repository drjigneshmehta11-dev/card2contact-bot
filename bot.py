import os
import re
import io
import logging
import pytesseract
from PIL import Image, ImageEnhance, ImageFilter
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ── Store pending contacts per user so they can edit before saving ────────────
pending_contacts: dict[int, dict] = {}


# ── Image preprocessing for better OCR accuracy ───────────────────────────────
def preprocess_image(image: Image.Image) -> Image.Image:
    image = image.convert("L")                            # greyscale
    image = ImageEnhance.Contrast(image).enhance(2.0)     # boost contrast
    image = image.filter(ImageFilter.SHARPEN)             # sharpen
    return image


# ── OCR ────────────────────────────────────────────────────────────────────────
def run_ocr(image: Image.Image) -> str:
    processed = preprocess_image(image)
    config = "--oem 3 --psm 6"
    text = pytesseract.image_to_string(processed, lang="eng", config=config)
    return text.strip()


# ── Field extraction ───────────────────────────────────────────────────────────
def extract_fields(text: str) -> dict:
    lines = [l.strip() for l in text.split("\n") if len(l.strip()) > 1]

    # Email
    email_re = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
    email = ""
    for line in lines:
        m = email_re.search(line)
        if m:
            email = m.group(0)
            break

    # Phone  (handles +91, (xxx) xxx-xxxx, etc.)
    phone_re = re.compile(
        r"(?:\+?\d{1,3}[\s\-.]?)?\(?\d{2,5}\)?[\s\-.]?\d{3,5}[\s\-.]?\d{3,5}"
    )
    phone = ""
    for line in lines:
        if "@" in line or re.search(r"www\.|http", line, re.I):
            continue
        m = phone_re.search(line)
        if m and len(re.sub(r"\D", "", m.group(0))) >= 7:
            phone = m.group(0).strip()
            break

    # Filter noise lines
    def is_noise(line):
        if email and email in line:
            return True
        if phone and re.sub(r"\D", "", phone) in re.sub(r"\D", "", line) and len(re.sub(r"\D", "", line)) >= 7:
            return True
        if re.search(r"www\.|http|\.com|\.in|\.org|\.net", line, re.I):
            return True
        if re.search(r"^(fax|tel|ph|phone|mob|mobile|email|e-mail|web|address)\s*:", line, re.I):
            return True
        if len(re.sub(r"\D", "", line)) > len(line) * 0.5:
            return True
        return False

    info_lines = [l for l in lines if not is_noise(l)]

    # Company
    company_re = re.compile(
        r"\b(pvt|ltd|llc|llp|inc|corp|co\.|company|group|enterprises|solutions|"
        r"technologies|tech|consultants|consulting|associates|partners|industries|"
        r"services|global|international|infra|capital|ventures|labs|studio|media)\b",
        re.I,
    )
    company, company_idx = "", -1
    for i, line in enumerate(info_lines):
        if company_re.search(line):
            company = line
            company_idx = i
            break

    # Position / Title
    title_re = re.compile(
        r"\b(ceo|cto|cfo|coo|cmo|director|manager|founder|co-founder|president|"
        r"vp|vice\s*president|head|lead|chief|officer|analyst|engineer|developer|"
        r"designer|consultant|advisor|partner|associate|executive|specialist|"
        r"coordinator|administrator|supervisor|senior|junior|sr\.|jr\.)\b",
        re.I,
    )
    position, position_idx = "", -1
    for i, line in enumerate(info_lines):
        if i == company_idx:
            continue
        if title_re.search(line):
            position = line
            position_idx = i
            break

    # Name (first prominent short alphabetic line)
    first_name, last_name = "", ""
    for i, line in enumerate(info_lines):
        if i in (company_idx, position_idx):
            continue
        words = line.split()
        if 1 <= len(words) <= 4 and re.match(r"^[A-Za-z.\s\-']+$", line):
            first_name = words[0]
            last_name = " ".join(words[1:]) if len(words) > 1 else ""
            break

    # Fallback: if no company found by keyword, use next usable line
    if not company:
        full_name = f"{first_name} {last_name}".strip()
        for i, line in enumerate(info_lines):
            if line == full_name or i == position_idx:
                continue
            if re.search(r"[A-Za-z]", line) and len(line) > 2:
                company = line
                break

    return {
        "first_name": first_name,
        "last_name": last_name,
        "company": company,
        "position": position,
        "phone": phone,
        "email": email,
        "raw": text,
    }


# ── vCard generator ────────────────────────────────────────────────────────────
def generate_vcf(contact: dict) -> bytes:
    fn = contact.get("first_name", "")
    ln = contact.get("last_name", "")
    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"N:{ln};{fn};;;",
        f"FN:{fn}{' ' + ln if ln else ''}",
    ]
    if contact.get("company"):
        lines.append(f"ORG:{contact['company']}")
    if contact.get("position"):
        lines.append(f"TITLE:{contact['position']}")
    if contact.get("phone"):
        lines.append(f"TEL;TYPE=WORK,VOICE:{contact['phone']}")
    if contact.get("email"):
        lines.append(f"EMAIL;TYPE=WORK:{contact['email']}")
    lines.append("END:VCARD")
    return "\r\n".join(lines).encode("utf-8")


# ── Format a summary message ───────────────────────────────────────────────────
def format_summary(contact: dict) -> str:
    fn = contact.get("first_name", "")
    ln = contact.get("last_name", "")
    full_name = f"{fn} {ln}".strip() or "—"
    return (
        f"📇 *Extracted Contact*\n\n"
        f"👤 *Name:* {full_name}\n"
        f"🏢 *Company:* {contact.get('company') or '—'}\n"
        f"💼 *Position:* {contact.get('position') or '—'}\n"
        f"📞 *Phone:* {contact.get('phone') or '—'}\n"
        f"📧 *Email:* {contact.get('email') or '—'}\n\n"
        f"_Review the details above. If anything looks wrong, reply with a correction like:_\n"
        f"`name: John Smith`\n`phone: +91 98765 43210`\n`company: Acme Ltd`\n\n"
        f"When ready, tap *Save Contact* 👇"
    )


# ── Handlers ───────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 *Welcome to Card2Contact Bot!*\n\n"
        "📸 Just send me a *photo of any business card* and I'll extract the contact details and send you a *.vcf file* to save directly to your phone contacts.\n\n"
        "Give it a try — snap a card and send it here!",
        parse_mode="Markdown",
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    msg = await update.message.reply_text("🔍 Scanning card, please wait...")

    try:
        # Download the highest-res version of the photo
        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        file_bytes = await file.download_as_bytearray()
        image = Image.open(io.BytesIO(file_bytes))

        # Run OCR
        raw_text = run_ocr(image)
        if not raw_text:
            await msg.edit_text("❌ Couldn't read any text from the image. Try a clearer, well-lit photo.")
            return

        contact = extract_fields(raw_text)
        pending_contacts[user_id] = contact

        keyboard = [[InlineKeyboardButton("💾 Save Contact (.vcf)", callback_data="save_vcf")]]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await msg.edit_text(
            format_summary(contact),
            parse_mode="Markdown",
            reply_markup=reply_markup,
        )

    except Exception as e:
        logger.error(f"Error processing photo: {e}")
        await msg.edit_text("❌ Something went wrong. Please try again with a clearer photo.")


async def handle_correction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle plain text messages for correcting fields."""
    user_id = update.effective_user.id
    if user_id not in pending_contacts:
        await update.message.reply_text(
            "Send me a photo of a business card first! 📸"
        )
        return

    text = update.message.text.strip()
    contact = pending_contacts[user_id]

    # Parse corrections like "name: John Smith", "phone: +91 ..."
    field_map = {
        "name": None,
        "first name": "first_name",
        "last name": "last_name",
        "company": "company",
        "position": "position",
        "title": "position",
        "phone": "phone",
        "mobile": "phone",
        "email": "email",
    }

    updated = False
    for key, field in field_map.items():
        pattern = re.compile(rf"^{re.escape(key)}\s*:\s*(.+)$", re.I)
        m = pattern.match(text)
        if m:
            value = m.group(1).strip()
            if key == "name":
                parts = value.split(None, 1)
                contact["first_name"] = parts[0]
                contact["last_name"] = parts[1] if len(parts) > 1 else ""
            elif field:
                contact[field] = value
            pending_contacts[user_id] = contact
            updated = True
            break

    if updated:
        keyboard = [[InlineKeyboardButton("💾 Save Contact (.vcf)", callback_data="save_vcf")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await update.message.reply_text(
            f"✅ Updated!\n\n{format_summary(contact)}",
            parse_mode="Markdown",
            reply_markup=reply_markup,
        )
    else:
        await update.message.reply_text(
            "To correct a field, use the format:\n`field: value`\n\n"
            "Examples:\n`name: John Smith`\n`phone: +91 98765 43210`\n`company: Acme Pvt Ltd`\n`email: john@acme.com`",
            parse_mode="Markdown",
        )


async def save_vcf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if user_id not in pending_contacts:
        await query.edit_message_text("⚠️ No pending contact found. Please send a card photo again.")
        return

    contact = pending_contacts[user_id]
    vcf_data = generate_vcf(contact)

    fn = contact.get("first_name", "contact")
    ln = contact.get("last_name", "")
    filename = f"{fn}{'_' + ln if ln else ''}.vcf".replace(" ", "_")

    await context.bot.send_document(
        chat_id=query.message.chat_id,
        document=io.BytesIO(vcf_data),
        filename=filename,
        caption="✅ *Contact ready!* Tap the file to open it — your phone will ask to save it to contacts.",
        parse_mode="Markdown",
    )

    # Clean up
    del pending_contacts[user_id]


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle images sent as documents (uncompressed)."""
    doc = update.message.document
    if doc and doc.mime_type and doc.mime_type.startswith("image/"):
        # Treat it like a photo
        update.message.photo = [doc]

        user_id = update.effective_user.id
        msg = await update.message.reply_text("🔍 Scanning card, please wait...")
        try:
            file = await context.bot.get_file(doc.file_id)
            file_bytes = await file.download_as_bytearray()
            image = Image.open(io.BytesIO(file_bytes))
            raw_text = run_ocr(image)
            if not raw_text:
                await msg.edit_text("❌ Couldn't read text from image. Try a clearer photo.")
                return
            contact = extract_fields(raw_text)
            pending_contacts[user_id] = contact
            keyboard = [[InlineKeyboardButton("💾 Save Contact (.vcf)", callback_data="save_vcf")]]
            await msg.edit_text(
                format_summary(contact),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        except Exception as e:
            logger.error(e)
            await msg.edit_text("❌ Error processing image. Try again.")
    else:
        await update.message.reply_text("Please send a photo of a business card 📸")


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable not set!")

    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_correction))
    app.add_handler(CallbackQueryHandler(save_vcf, pattern="^save_vcf$"))

    logger.info("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
