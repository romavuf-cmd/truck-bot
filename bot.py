import os
import asyncio
from decimal import Decimal
from io import BytesIO

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, InlineKeyboardMarkup,
    InlineKeyboardButton, BufferedInputFile, KeyboardButton,
)

# ---------- КОНФИГ ----------

TOKEN = os.environ.get("BOT_TOKEN")
ATI_TOKEN = os.environ.get("ATI_API_TOKEN")
ATI_BOARD_IDS_RAW = os.environ.get("ATI_BOARD_IDS", "")

MAX_WEIGHT_T = Decimal("23.5")
MAX_VOLUME_M3 = Decimal("90")


# ---------- ГЕО И РАССТОЯНИЕ ----------

async def get_coords(city: str):
    url = "https://nominatim.openstreetmap.org/search"
    params = {"q": city, "format": "json", "limit": 1}
    headers = {"User-Agent": "TruckBot/1.0"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, headers=headers, timeout=15) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data:
                        return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception:
        pass
    return None


async def get_distance(from_city: str, to_city: str):
    a = await get_coords(from_city)
    b = await get_coords(to_city)
    if not a or not b:
        return None
    url = f"http://router.project-osrm.org/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}"
    params = {"overview": "false"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=20) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("routes"):
                        return Decimal(str(round(data["routes"][0]["distance"] / 1000, 2)))
    except Exception:
        pass
    return None


# ---------- РАСЧЁТ ЭКОНОМИКИ ----------

def calc(km: Decimal, rate_per_km: Decimal, tolls: Decimal = Decimal("0")) -> dict:
    rate_total = rate_per_km * km
    fuel = km * Decimal("33") / 100 * Decimal("72")
    platon = km * Decimal("3.5")
    amort = km * Decimal("8")
    maint = km * Decimal("4")
    tires = km * Decimal("1.5")
    ins = km * Decimal("2")
    salary = km * Decimal("5")
    extra = Decimal("5500")
    tax = rate_total * Decimal("0.06")
    comm = rate_total * Decimal("0.03")
    total = fuel + platon + tolls + amort + maint + tires + ins + salary + extra + tax + comm
    profit = rate_total - total
    margin = (profit / rate_total * 100) if rate_total else Decimal("0")
    profit_per_km = (profit / km) if km else Decimal("0")
    return dict(
        km=km, rate_per_km=rate_per_km, rate_total=rate_total,
        fuel=fuel, platon=platon, tolls=tolls, amort=amort, maint=maint,
        tires=tires, ins=ins, salary=salary, extra=extra, tax=tax, comm=comm,
        total=total, profit=profit, margin=margin, profit_per_km=profit_per_km,
    )


# ---------- ATI.SU ----------

def ati_board_ids() -> list[str]:
    return [b.strip() for b in ATI_BOARD_IDS_RAW.split(",") if b.strip()]


async def search_ati_loads() -> list[dict] | None:
    """
    Ищет грузы на персональных площадках ATI.SU.
    Возвращает список cargos или None при ошибке.
    ВАЖНО: API ATI.SU ищет только на персональных площадках, не на всей бирже.
    """
    if not ATI_TOKEN:
        return None
    boards = ati_board_ids()
    if not boards:
        return []

    base = "https://api.ati.su/gw/search_loads/integration/v1/loads/search/by-boards"
    qs = "&".join(f"board_ids={b}" for b in boards) + "&take=200"
    url = f"{base}?{qs}"
    headers = {
        "Authorization": f"Bearer {ATI_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=30) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                return data.get("cargos") or []
    except Exception:
        return None


def _deep_get(d, *keys, default=None):
    cur = d
    for k in keys:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        elif isinstance(cur, list) and isinstance(k, int) and -len(cur) <= k < len(cur):
            cur = cur[k]
        else:
            return default
    return cur


def parse_ati_cargo(c: dict) -> dict | None:
    """
    Извлекает from/to/weight/volume/rate из cargo ATI.SU.
    Пытается угадать структуру по нескольким возможным путям.
    Возвращает dict или None, если критичных полей нет.
    """
    from_city = (
        _deep_get(c, "route", "loading", "city", "name")
        or _deep_get(c, "route", "loading", "city", "nameFull")
        or _deep_get(c, "loading", "city", "name")
        or _deep_get(c, "from", "city")
    )
    to_city = (
        _deep_get(c, "route", "unloading", "city", "name")
        or _deep_get(c, "route", "unloading", "city", "nameFull")
        or _deep_get(c, "unloading", "city", "name")
        or _deep_get(c, "to", "city")
    )

    weight = (
        _deep_get(c, "route", "loading", "cargos", 0, "weight", "quantity")
        or _deep_get(c, "cargo", "weight")
        or _deep_get(c, "weight")
    )
    volume = (
        _deep_get(c, "route", "loading", "cargos", 0, "volume", "quantity")
        or _deep_get(c, "cargo", "volume")
        or _deep_get(c, "volume")
    )

    # ставка может быть в разных местах
    rate_total = (
        _deep_get(c, "payment", "price")
        or _deep_get(c, "payment", "amount")
        or _deep_get(c, "rate")
        or _deep_get(c, "price")
    )

    if not from_city or not to_city:
        return None

    # отсекаем то, что не влезает в фуру
    try:
        if weight is not None and Decimal(str(weight)) > MAX_WEIGHT_T:
            return None
        if volume is not None and Decimal(str(volume)) > MAX_VOLUME_M3:
            return None
    except Exception:
        return None

    return {
        "from": from_city,
        "to": to_city,
        "weight_t": Decimal(str(weight)) if weight is not None else None,
        "volume_m3": Decimal(str(volume)) if volume is not None else None,
        "rate_total": Decimal(str(rate_total)) if rate_total is not None else None,
    }


async def get_ati_offers() -> tuple[list[dict], str]:
    """
    Возвращает (offers, status_message).
    offers — список с реальными полями from/to/rate/прибыль.
    status_message — текст для пользователя (что произошло).
    """
    if not ATI_TOKEN:
        return [], "⚠️ ATI_API_TOKEN не задан в Railway → Variables."

    boards = ati_board_ids()
    if not boards:
        return [], (
            "⚠️ API ATI.SU ищет <b>только на персональных площадках</b>, "
            "не на всей бирже.\n\n"
            "Переменная <code>ATI_BOARD_IDS</code> пустая. "
            "Попроси грузовладельцев добавить тебя на их площадки, "
            "затем добавь ID в Railway → Variables.\n\n"
            "Пока показываю демо-предложения."
        )

    cargos = await search_ati_loads()
    if cargos is None:
        return [], "❌ Не удалось получить данные от ATI.SU. Проверь токен и ID площадок."

    if not cargos:
        return [], (
            f"На твоих площадках сейчас нет грузов "
            f"(проверено {len(boards)} шт.). Показываю демо."
        )

    parsed = []
    for c in cargos:
        p = parse_ati_cargo(c)
        if not p:
            continue
        parsed.append(p)

    if not parsed:
        return [], (
            f"Получено {len(cargos)} грузов, но ни один не подошёл под фуру "
            f"23.5 т / 90 м³ или не удалось разобрать поля. Показываю демо."
        )

    return parsed, f"✅ Найдено {len(parsed)} реальных предложений на ATI.SU."


# ---------- ДЕМО-ПРЕДЛОЖЕНИЯ ----------

ROUTES_BY_DISTANCE = {
    500:   ("Москва", "Нижний Новгород"),
    1000:  ("Москва", "Ростов-на-Дону"),
    1500:  ("Москва", "Екатеринбург"),
    2000:  ("Москва", "Тюмень"),
    2500:  ("Москва", "Омск"),
    3000:  ("Москва", "Новосибирск"),
    3500:  ("Москва", "Кемерово"),
    4000:  ("Москва", "Красноярск"),
    4500:  ("Москва", "Братск"),
    5000:  ("Москва", "Иркутск"),
    5500:  ("Москва", "Улан-Удэ"),
    6000:  ("Москва", "Чита"),
    6500:  ("Москва", "Свободный"),
    7000:  ("Москва", "Белогорск"),
    7500:  ("Москва", "Хабаровск"),
    8000:  ("Москва", "Комсомольск-на-Амуре"),
    8500:  ("Москва", "Советская Гавань"),
    9000:  ("Москва", "Находка"),
    9500:  ("Москва", "Владивосток"),
    10000: ("Москва", "Владивосток"),
    10500: ("Москва", "Владивосток"),
    11000: ("Москва", "Владивосток"),
    11500: ("Москва", "Владивосток"),
    12000: ("Москва", "Владивосток"),
}

DEMO_RATES = [Decimal("70"), Decimal("85"), Decimal("100")]


def generate_demo_offers(distance_km: int) -> list[dict]:
    from_city, to_city = ROUTES_BY_DISTANCE.get(distance_km, ("Москва", "Город"))
    offers = []
    for rate in DEMO_RATES:
        r = calc(Decimal(str(distance_km)), rate)
        offers.append({
            "from": from_city,
            "to": to_city,
            "rate_per_km": rate,
            "km": Decimal(str(distance_km)),
            "profit": r["profit"],
            "margin": r["margin"],
            "profit_per_km": r["profit_per_km"],
            "calc_result": r,
            "is_demo": True,
        })
    offers.sort(key=lambda o: o["profit"], reverse=True)
    return offers


# ---------- КЛАВИАТУРЫ ----------

DISTANCES = [500, 1000, 1500, 2000, 2500, 3000, 3500, 4000,
             4500, 5000, 5500, 6000, 6500, 7000, 7500, 8000,
             8500, 9000, 9500, 10000, 10500, 11000, 11500, 12000]


def distance_kb() -> InlineKeyboardMarkup:
    rows, row = [], []
    for d in DISTANCES:
        row.append(InlineKeyboardButton(text=f"{d} км", callback_data=f"dist:{d}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def offers_kb(distance: int, offers: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    medals = ["🥇", "🥈", "🥉"]
    for i, o in enumerate(offers[:10]):
        m = medals[i] if i < 3 else f"{i + 1}."
        rows.append([InlineKeyboardButton(
            text=f"{m} {o['from'][:12]}→{o['to'][:12]} · {o['rate_per_km']:.0f} ₽/км",
            callback_data=f"pick:{distance}:{i}",
        )])
    rows.append([InlineKeyboardButton(text="↩️ Назад", callback_data="dist:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- EXCEL / PDF ----------

def make_excel(d, route):
    import openpyxl
    from openpyxl.chart import BarChart, Reference
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Отчёт"
    ws["A1"] = f"Маршрут: {route}"
    rows = [
        ("Пробег, км", float(d["km"])),
        ("Ставка за км, ₽", float(d["rate_per_km"])),
        ("Доход (ставка × км), ₽", float(d["rate_total"])),
        ("Расходы, ₽", float(d["total"])),
        ("Прибыль, ₽", float(d["profit"])),
        ("Маржа, %", float(d["margin"])),
        ("Прибыль на км, ₽", float(d["profit_per_km"])),
    ]
    for i, (k, v) in enumerate(rows, start=3):
        ws[f"A{i}"] = k
        ws[f"B{i}"] = v
    ws["A13"] = "Доход"; ws["B13"] = float(d["rate_total"])
    ws["A14"] = "Расходы"; ws["B14"] = float(d["total"])
    ws["A15"] = "Прибыль"; ws["B15"] = float(d["profit"])
    chart = BarChart(); chart.title = "Доход / Расход / Прибыль"
    chart.add_data(Reference(ws, min_col=2, min_row=13, max_row=15), titles_from_data=False)
    chart.set_categories(Reference(ws, min_col=1, min_row=13, max_row=15))
    ws.add_chart(chart, "D3")
    buf = BytesIO(); wb.save(buf); buf.seek(0); return buf


def make_pdf(d, route):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    buf = BytesIO()
    try:
        pdfmetrics.registerFont(TTFont("D", "C:/Windows/Fonts/DejaVuSans.ttf"))
        font = "D"
    except Exception:
        try:
            pdfmetrics.registerFont(TTFont("D", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
            font = "D"
        except Exception:
            font = "Helvetica"
    doc = SimpleDocTemplate(buf)
    story = [Paragraph(f"Отчёт: {route}", getSampleStyleSheet()["Title"]), Spacer(1, 12)]
    data = [
        ["Показатель", "Значение"],
        ["Пробег, км", f"{d['km']:.0f}"],
        ["Ставка за км, ₽", f"{d['rate_per_km']:.2f}"],
        ["Доход (ставка × км), ₽", f"{d['rate_total']:.0f}"],
        ["Расходы, ₽", f"{d['total']:.0f}"],
        ["Прибыль, ₽", f"{d['profit']:.0f}"],
        ["Маржа, %", f"{d['margin']:.1f}"],
        ["Прибыль на км, ₽", f"{d['profit_per_km']:.2f}"],
    ]
    t = Table(data, colWidths=[220, 180])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.grey),
                           ("FONTNAME", (0, 0), (-1, -1), font)]))
    story.append(t)
    doc.build(story); buf.seek(0); return buf


# ---------- СОСТОЯНИЯ И БОТ ----------

class W(StatesGroup):
    f = State()
    t = State()
    rate_per_km = State()
    tolls = State()


bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())
MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚚 Новый рейс")],
        [KeyboardButton(text="🎯 Выбор дальности")],
    ],
    resize_keyboard=True,
)
KB = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="📄 PDF", callback_data="pdf"),
    InlineKeyboardButton(text="📊 Excel", callback_data="excel"),
]])


@dp.message(Command("start"))
async def s(m: Message):
    await m.answer("Привет! Выбери действие.", reply_markup=MENU)


# ---------- СЦЕНАРИЙ 1: НОВЫЙ РЕЙС ----------

@dp.message(F.text == "🚚 Новый рейс")
async def n(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(W.f)
    await m.answer("Откуда едем?")


@dp.message(W.f)
async def f(m: Message, state: FSMContext):
    await state.update_data(f=m.text.strip())
    await state.set_state(W.t)
    await m.answer("Куда едем?")


@dp.message(W.t)
async def t(m: Message, state: FSMContext):
    await state.update_data(t=m.text.strip())
    d = await state.get_data()
    await m.answer("Считаю расстояние…")
    km = await get_distance(d["f"], d["t"])
    if km is None:
        await state.set_state(None)
        return await m.answer("Не смог найти один из городов. Попробуй снова: «🚚 Новый рейс».")
    await state.update_data(km=km)
    await state.set_state(W.rate_per_km)
    await m.answer(
        f"Расстояние {d['f']} → {d['t']}: <b>{km:.0f} км</b>\n\nВведи ставку за 1 км, ₽:",
        parse_mode="HTML",
    )


@dp.message(W.rate_per_km)
async def set_rate(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", ".").strip())
    except Exception:
        return await m.answer("Введи число, например 90")
    await state.update_data(rate_per_km=v)
    await state.set_state(W.tolls)
    await m.answer("Платные дороги за рейс, ₽? (0 если нет)")


@dp.message(W.tolls)
async def set_tolls(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", ".").strip())
    except Exception:
        return await m.answer("Введи число, например 2500")
    d = await state.get_data()
    r = calc(d["km"], d["rate_per_km"], v)
    route = f"{d['f']}-{d['t']}"
    await state.update_data(res=r, route=route)
    await state.set_state(None)
    await m.answer(
        f"📊 <b>Расчёт</b>\n{d['f']} → {d['t']}\n"
        f"Пробег: {r['km']:.0f} км\nСтавка: {r['rate_per_km']:.2f} ₽/км\n"
        f"Доход: {r['rate_total']:.0f} ₽\nРасходы: {r['total']:.0f} ₽\n"
        f"<b>Прибыль: {r['profit']:.0f} ₽</b>\nМаржа: {r['margin']:.1f}%\n"
        f"Прибыль/км: {r['profit_per_km']:.2f} ₽\n\nСформировать отчёт?",
        parse_mode="HTML", reply_markup=KB,
    )


# ---------- СЦЕНАРИЙ 2: ВЫБОР ДАЛЬНОСТИ ----------

@dp.message(F.text == "🎯 Выбор дальности")
async def choose_distance(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Выберите дальность поездки:", reply_markup=distance_kb())


@dp.callback_query(F.data == "dist:back")
async def dist_back(cb: CallbackQuery):
    await cb.message.edit_text("Выберите дальность поездки:", reply_markup=distance_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("dist:"))
async def on_distance(cb: CallbackQuery, state: FSMContext):
    try:
        distance = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        return await cb.answer("Ошибка", show_alert=True)

    await cb.message.edit_text(
        f"🔎 Анализирую рынок ATI.SU для дальности {distance} км…"
    )
    await cb.answer()

    # 1) пробуем реальные данные
    real_offers, status = await get_ati_offers()

    offers = []
    if real_offers:
        # реальные: считаем прибыль и фильтруем по дальности ±25%
        low = Decimal(str(distance)) * Decimal("0.75")
        high = Decimal(str(distance)) * Decimal("1.25")
        for p in real_offers:
            km = await get_distance(p["from"], p["to"])
            if km is None:
                continue
            if km < low or km > high:
                continue
            if p["rate_total"] is None:
                continue
            rate_per_km = p["rate_total"] / km
            r = calc(km, rate_per_km)
            offers.append({
                "from": p["from"],
                "to": p["to"],
                "rate_per_km": rate_per_km,
                "km": km,
                "profit": r["profit"],
                "margin": r["margin"],
                "profit_per_km": r["profit_per_km"],
                "calc_result": r,
                "is_demo": False,
            })

    # 2) если реальных нет — демо
    used_demo = False
    if not offers:
        offers = generate_demo_offers(distance)
        used_demo = True

    offers.sort(key=lambda o: o["profit"], reverse=True)
    await state.update_data(current_distance=distance, current_offers=offers)

    # 3) формируем сообщение
    header = f"🎯 <b>Дальность: {distance} км от Москвы</b>\n\n"
    header += f"{status}\n\n"

    medals = ["🥇", "🥈", "🥉"]
    body = ""
    for i, o in enumerate(offers[:10]):
        m = medals[i] if i < 3 else f"{i + 1}."
        tag = " <i>(демо)</i>" if o.get("is_demo") else ""
        body += (
            f"{m} <b>{o['from']} → {o['to']}</b>{tag}\n"
            f"   {o['km']:.0f} км · {o['rate_per_km']:.2f} ₽/км\n"
            f"   Доход: {o['calc_result']['rate_total']:.0f} ₽\n"
            f"   Прибыль: <b>{o['profit']:.0f} ₽</b> "
            f"(маржа {o['margin']:.1f}%, {o['profit_per_km']:.2f} ₽/км)\n\n"
        )

    full = header + body
    if used_demo:
        full += "⚠️ <i>Это демо. Реальные заявки появятся, когда API ATI.SU начнёт возвращать данные с твоих площадок.</i>"

    if len(full) > 4000:
        full = full[:3900] + "\n…"

    await cb.message.edit_text(
        full, parse_mode="HTML", reply_markup=offers_kb(distance, offers),
    )


@dp.callback_query(F.data.startswith("pick:"))
async def pick_offer(cb: CallbackQuery, state: FSMContext):
    try:
        _, distance_s, idx_s = cb.data.split(":")
        distance = int(distance_s)
        idx = int(idx_s)
    except (IndexError, ValueError):
        return await cb.answer("Ошибка", show_alert=True)

    data = await state.get_data()
    offers = data.get("current_offers")
    if not offers or data.get("current_distance") != distance or idx >= len(offers):
        return await cb.answer("Данные устарели, выбери дальность заново", show_alert=True)

    o = offers[idx]
    r = o["calc_result"]
    route = f"{o['from']}-{o['to']}"
    await state.update_data(res=r, route=route)

    tag = " (демо)" if o.get("is_demo") else ""
    await cb.message.answer(
        f"✅ <b>Выбрано предложение</b>{tag}\n"
        f"{o['from']} → {o['to']}, {o['km']:.0f} км\n"
        f"Ставка: {o['rate_per_km']:.2f} ₽/км\n"
        f"Доход: {r['rate_total']:.0f} ₽\n"
        f"Расходы: {r['total']:.0f} ₽\n"
        f"<b>Прибыль: {r['profit']:.0f} ₽</b>\n"
        f"Маржа: {r['margin']:.1f}%\n\n"
        f"Сформировать отчёт?",
        parse_mode="HTML", reply_markup=KB,
    )
    await cb.answer()


# ---------- ОТЧЁТЫ ----------

@dp.callback_query(F.data == "pdf")
async def p(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if "res" not in d:
        return await cb.answer("Сначала создай рейс", show_alert=True)
    await cb.message.answer_document(
        BufferedInputFile(make_pdf(d["res"], d["route"]).read(), filename="report.pdf")
    )
    await cb.answer()


@dp.callback_query(F.data == "excel")
async def e(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if "res" not in d:
        return await cb.answer("Сначала создай рейс", show_alert=True)
    await cb.message.answer_document(
        BufferedInputFile(make_excel(d["res"], d["route"]).read(), filename="report.xlsx")
    )
    await cb.answer()


# ---------- ЗАПУСК ----------

async def main():
    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
