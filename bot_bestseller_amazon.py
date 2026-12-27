"""Bot Telegram: link dei bestseller di Amazon.de

Installazione:  pip install "python-telegram-bot[job-queue]" curl_cffi beautifulsoup4 tzdata
Avvio:          imposta TELEGRAM_TOKEN (e, se vuoi, CHAT_ID) e lancia lo script.
"""
import asyncio
import io
import json
import os
import random
import re
import time
from datetime import time as orario
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

BASE = "https://www.amazon.de"
TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")  # se impostato, il bot risponde solo a te

session = requests.Session(impersonate="chrome")
lock = asyncio.Lock()  # una sola raccolta alla volta
STATO = Path(__file__).with_name("stato_bestseller.json")
ORA = orario(8, 0, tzinfo=ZoneInfo("Europe/Rome"))  # orario dell'invio


def leggi_stato():
    try:
        return json.loads(STATO.read_text())
    except FileNotFoundError:
        return {"chat": None, "visti": {}}


def salva_stato(stato):
    STATO.write_text(json.dumps(stato))


def confronta(visti, slug, link):
    """Ritorna i link non presenti l'ultima volta e aggiorna l'elenco."""
    prima = visti.get(slug)
    visti[slug] = link
    if prima is None:  # primo giro: serve solo come riferimento
        return []
    return [x for x in link if x not in set(prima)]


def scarica(url):
    time.sleep(random.uniform(3, 7))  # pause per non farsi bloccare
    r = session.get(url, headers={"Accept-Language": "de-DE,de;q=0.9"}, timeout=30)
    if r.status_code != 200 or "validateCaptcha" in r.text:
        raise RuntimeError("Amazon ha bloccato la richiesta (captcha/errore). Riprova più tardi.")
    return BeautifulSoup(r.text, "html.parser")


def categorie():
    trovate = {}
    for a in scarica(f"{BASE}/gp/bestsellers/").select('a[href*="/gp/bestsellers/"]'):
        m = re.search(r"/gp/bestsellers/([\w-]+)(?=/|\?|$)", a["href"])
        nome = a.get_text(strip=True)
        if m and nome and "anzeigen" not in nome.lower():
            trovate.setdefault(m.group(1), nome)
    if not trovate:
        raise RuntimeError("Nessuna categoria trovata: Amazon potrebbe aver cambiato la pagina.")
    return trovate


def estrai_asin(soup):
    # l'elenco completo (50 per pagina) sta in un attributo JSON
    blocco = soup.select_one("[data-client-recs-list]")
    if blocco:
        return [x["id"] for x in json.loads(blocco["data-client-recs-list"])]
    # piano B: solo i prodotti già presenti nell'HTML
    asin = []
    for a in soup.select('#gridItemRoot a[href*="/dp/"]'):
        m = re.search(r"/dp/([A-Z0-9]{10})", a["href"])
        if m and m.group(1) not in asin:
            asin.append(m.group(1))
    return asin


def bestseller(slug):
    asin = []
    for pagina in (1, 2):
        asin += estrai_asin(scarica(f"{BASE}/gp/bestsellers/{slug}/?pg={pagina}"))
    if not asin:
        raise RuntimeError("Nessun prodotto trovato in questa categoria.")
    return [f"{BASE}/dp/{a}" for a in dict.fromkeys(asin)]


def autorizzato(update):
    return not CHAT_ID or str(update.effective_chat.id) == CHAT_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if autorizzato(update):
        await update.message.reply_text(
            "/categorie - scegli una categoria\n/tutti - file con tutti i bestseller\n"
            "/giornaliero - novità ogni mattina\n/stop - disattiva"
        )
    else:
        await update.message.reply_text(f"Non autorizzato. Il tuo chat ID: {update.effective_chat.id}")


async def cmd_categorie(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizzato(update):
        return
    try:
        async with lock:
            cat = await asyncio.to_thread(categorie)
    except Exception as e:
        await update.message.reply_text(str(e))
        return
    bottoni = [InlineKeyboardButton(n, callback_data=s[:64]) for s, n in cat.items()]
    righe = [bottoni[i:i + 2] for i in range(0, len(bottoni), 2)]
    await update.message.reply_text("Scegli:", reply_markup=InlineKeyboardMarkup(righe))


async def scelta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not autorizzato(update):
        return
    await q.message.reply_text("Raccolgo i link...")
    try:
        async with lock:
            link = await asyncio.to_thread(bestseller, q.data)
    except Exception as e:
        await q.message.reply_text(str(e))
        return
    righe = [f"{i}. {url}" for i, url in enumerate(link, 1)]
    for i in range(0, len(righe), 50):
        await q.message.reply_text("\n".join(righe[i:i + 50]), disable_web_page_preview=True)
        await asyncio.sleep(1)


async def tutti(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizzato(update):
        return
    await update.message.reply_text("Raccolgo tutto, ci vorranno diversi minuti...")
    testo, errori = [], 0
    try:
        async with lock:
            cat = await asyncio.to_thread(categorie)
            for slug, nome in cat.items():
                try:
                    link = await asyncio.to_thread(bestseller, slug)
                    testo += [f"\n=== {nome} ==="] + link
                    errori = 0
                except Exception as e:
                    testo.append(f"\n=== {nome}: {e} ===")
                    errori += 1
                    if errori == 3:  # ci stanno bloccando, inutile insistere
                        break
    except Exception as e:
        await update.message.reply_text(str(e))
        return
    file = io.BytesIO("\n".join(testo).encode())
    await update.message.reply_document(file, filename="bestseller_amazon_de.txt")


async def controlla_novita(context: ContextTypes.DEFAULT_TYPE):
    chat = leggi_stato()["chat"]
    if not chat:
        return
    testo, nuovi, falliti = [], 0, []
    try:
        async with lock:
            visti = leggi_stato()["visti"]
            cat = await asyncio.to_thread(categorie)
            errori = 0
            for slug, nome in cat.items():
                try:
                    link = await asyncio.to_thread(bestseller, slug)
                    errori = 0
                except Exception:
                    falliti.append(nome)  # tengo l'elenco vecchio
                    errori += 1
                    if errori == 3:
                        break
                    continue
                novita = confronta(visti, slug, link)
                if novita:
                    testo += [f"\n=== {nome} ==="] + novita
                    nuovi += len(novita)
            stato = leggi_stato()  # potrebbe essere arrivato /stop
            stato["visti"] = visti
            salva_stato(stato)
    except Exception as e:
        await context.bot.send_message(chat, f"Controllo non riuscito: {e}")
        return
    riepilogo = f"Prodotti nuovi in classifica: {nuovi}"
    if falliti:
        riepilogo += f"\nControllo incompleto, errore su: {', '.join(falliti)}"
    await context.bot.send_message(chat, riepilogo[:4000])
    if testo:
        file = io.BytesIO("\n".join(testo).encode())
        await context.bot.send_document(chat, file, filename="nuovi_bestseller.txt")


async def giornaliero(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizzato(update):
        return
    stato = leggi_stato()
    stato["chat"] = update.effective_chat.id
    salva_stato(stato)
    await update.message.reply_text(
        "Attivato: ogni mattina alle 8 ricevi i nuovi. Ora salvo la classifica di partenza."
    )
    if not stato["visti"]:
        context.job_queue.run_once(controlla_novita, 1)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizzato(update):
        return
    stato = leggi_stato()
    stato["chat"] = None
    salva_stato(stato)
    await update.message.reply_text("Invio giornaliero disattivato.")


def main():
    if not TOKEN:
        raise SystemExit("Manca la variabile TELEGRAM_TOKEN")
    app = Application.builder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("categorie", cmd_categorie))
    app.add_handler(CommandHandler("tutti", tutti))
    app.add_handler(CallbackQueryHandler(scelta))
    app.add_handler(CommandHandler("giornaliero", giornaliero))
    app.add_handler(CommandHandler("stop", stop))
    app.job_queue.run_daily(controlla_novita, ORA)
    app.run_polling()


if __name__ == "__main__":
    main()
