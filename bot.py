import logging
import os

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from billing import InvoiceLineItem, PurchaseLineItem, ZohoBooksProvider
from extraction import extract_label, extract_purchase_bill

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

CONFIRM, EDIT, QUANTITY, CART = range(4)
AWAITING_PURCHASE_PHOTO, PURCHASE_REVIEW = range(2)
billing_provider = ZohoBooksProvider()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Send a photo of the product label to start a sale.")


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    photo_file = await update.message.photo[-1].get_file()
    image_bytes = bytes(await photo_file.download_as_bytearray())

    await update.message.reply_text("Reading label...")
    try:
        data = extract_label(image_bytes)
    except Exception:
        logger.exception("label extraction failed")
        await update.message.reply_text("Couldn't read that label. Try another photo.")
        return ConversationHandler.END

    context.user_data["extracted"] = data
    text = (
        f"I read:\n"
        f"Product: {data['product_name']}\n"
        f"Manufacturer: {data.get('manufacturer') or '-'}\n"
        f"Batch: {data.get('batch_number') or '-'}\n"
        f"Expiry: {data.get('expiry_date') or '-'}\n"
        f"MRP: ₹{data['mrp']} (incl. GST)\n"
        f"GST rate: {data['gst_rate']}%\n"
        f"Unit: {data['unit']}\n"
        f"(confidence: {data['confidence']})\n\n"
        f"Is this correct?"
    )
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Confirm", callback_data="confirm"), InlineKeyboardButton("Edit", callback_data="edit")]]
    )
    await update.message.reply_text(text, reply_markup=keyboard)
    return CONFIRM


async def on_confirm_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data == "confirm":
        await query.edit_message_text("Confirmed. How many units are you selling?")
        return QUANTITY
    await query.edit_message_text(
        "Send corrected details as: name, mrp, gst_rate\n"
        "Example: Crocin 500mg, 35, 12"
    )
    return EDIT


async def on_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    parts = [p.strip() for p in update.message.text.split(",")]
    if len(parts) != 3:
        await update.message.reply_text("Format: name, mrp, gst_rate. Try again.")
        return EDIT

    name, mrp, gst_rate = parts
    try:
        data = context.user_data["extracted"]
        data["product_name"] = name
        data["mrp"] = float(mrp)
        data["gst_rate"] = float(gst_rate)
    except ValueError:
        await update.message.reply_text("MRP and GST rate must be numbers. Try again.")
        return EDIT

    await update.message.reply_text("Updated. How many units are you selling?")
    return QUANTITY


async def on_quantity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        quantity = float(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("Please send a number for quantity.")
        return QUANTITY

    data = context.user_data["extracted"]
    item = InvoiceLineItem(
        product_name=data["product_name"],
        mrp=data["mrp"],
        quantity=quantity,
        gst_rate=data["gst_rate"],
    )
    context.user_data.setdefault("cart", []).append(item)

    await update.message.reply_text(
        f"Added {item.product_name} x{item.quantity} to the bill.\n"
        f"Send another product photo, or type /done to generate the invoice."
    )
    return CART


async def on_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cart = context.user_data.get("cart") or []
    if not cart:
        await update.message.reply_text("No items added yet. Send a product photo first.")
        return CART

    result = billing_provider.create_invoice(cart)

    await update.message.reply_text(
        f"Invoice {result.invoice_number} created ({len(cart)} item(s)).\n"
        f"GST: ₹{result.gst_amount}\n"
        f"Total: ₹{result.total_amount}"
    )

    try:
        pdf_bytes = billing_provider.get_invoice_pdf(result.invoice_id)
    except Exception:
        logger.exception("invoice pdf fetch failed")
        pdf_bytes = None
    if pdf_bytes:
        await update.message.reply_document(
            document=pdf_bytes, filename=f"{result.invoice_number}.pdf"
        )

    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


async def start_purchase(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Send a photo of the purchase bill from your supplier.")
    return AWAITING_PURCHASE_PHOTO


async def on_purchase_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    photo_file = await update.message.photo[-1].get_file()
    image_bytes = bytes(await photo_file.download_as_bytearray())

    await update.message.reply_text("Reading bill...")
    try:
        data = extract_purchase_bill(image_bytes)
    except Exception:
        logger.exception("purchase bill extraction failed")
        await update.message.reply_text("Couldn't read that bill. Try another photo.")
        return ConversationHandler.END

    if not data.get("line_items"):
        await update.message.reply_text("Couldn't find any product rows on that bill. Try another photo.")
        return ConversationHandler.END

    context.user_data["purchase"] = data
    lines = [
        f"- {li['product_name']} x{li['quantity']} @ ₹{li['purchase_rate']} (GST {li['gst_rate']}%)"
        for li in data["line_items"]
    ]
    text = (
        f"Vendor: {data['vendor_name']}\n"
        f"Items ({len(data['line_items'])}):\n" + "\n".join(lines) + "\n\n"
        f"(confidence: {data['confidence']})\n\n"
        f"Add these to stock?"
    )
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Confirm", callback_data="confirm"), InlineKeyboardButton("Cancel", callback_data="cancel")]]
    )
    await update.message.reply_text(text, reply_markup=keyboard)
    return PURCHASE_REVIEW


async def on_purchase_review_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data != "confirm":
        context.user_data.clear()
        await query.edit_message_text("Cancelled.")
        return ConversationHandler.END

    data = context.user_data["purchase"]
    items = [
        PurchaseLineItem(
            product_name=li["product_name"],
            quantity=li["quantity"],
            purchase_rate=li["purchase_rate"],
            mrp=li.get("mrp") or 0.0,
            batch_number=li.get("batch_number") or "",
            expiry_date=li.get("expiry_date") or "",
        )
        for li in data["line_items"]
    ]
    results = billing_provider.record_purchase(data["vendor_name"], items)

    lines = [
        f"- {r.product_name}: {'created' if r.is_new_item else 'restocked'} "
        f"+{r.added_quantity} → stock {r.stock_on_hand}"
        for r in results
    ]
    await query.edit_message_text("Stock updated:\n" + "\n".join(lines))
    context.user_data.clear()
    return ConversationHandler.END


def main() -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    app = Application.builder().token(token).build()

    conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.PHOTO, on_photo)],
        states={
            CONFIRM: [CallbackQueryHandler(on_confirm_choice)],
            EDIT: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_edit)],
            QUANTITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_quantity)],
            CART: [MessageHandler(filters.PHOTO, on_photo), CommandHandler("done", on_done)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    purchase_handler = ConversationHandler(
        entry_points=[CommandHandler("purchase", start_purchase)],
        states={
            AWAITING_PURCHASE_PHOTO: [MessageHandler(filters.PHOTO, on_purchase_photo)],
            PURCHASE_REVIEW: [CallbackQueryHandler(on_purchase_review_choice)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(purchase_handler)
    app.add_handler(conv_handler)

    # Render (and similar PaaS) sets an external URL env var; when present, serve
    # via webhook instead of polling. Locally these vars are unset, so this file
    # still falls back to polling if you run it directly on your machine.
    webhook_base = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if webhook_base:
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.environ.get("PORT", "10000")),
            url_path=token,
            webhook_url=f"{webhook_base.rstrip('/')}/{token}",
        )
    else:
        app.run_polling()


if __name__ == "__main__":
    main()
