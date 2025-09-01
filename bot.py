import logging
import asyncio

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

async def main() -> None:
    if not Config.BOT_TOKEN or not Config.DATABASE_URL:
        logging.critical("Token or DB missing")
        return

    await DB.init()
    app = Application.builder().token(Config.BOT_TOKEN).build()

    async def echo(update: Update, _):
        uid = update.effective_user.id
        logging.info("ECHO %s: %s", uid, update.message.text)
        await update.message.reply_text("👋 echo: " + update.message.text)

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, echo))
    app.add_handler(CommandHandler("start", echo))

    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    logging.info("🚀 Simple echo bot polling…")
    await app.updater.idle()

if __name__ == "__main__":
    asyncio.run(main())
