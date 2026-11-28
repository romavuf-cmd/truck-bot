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

TOKEN = os.environ.get("BOT_TOKEN")


# --- ГЕОКОДИРОВАНИЕ И РАССТОЯНИЕ ---

async def get_coords(city: str):
    url = "https://nominatim.openstreetmap.org/search"
    params = {"q": city, "format": "json", "limit": 1}
    headers = {"User-Agent": "TruckBot/1.0"}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params, headers=headers) as resp:
            if resp.status == 200:
                data = await resp.json()
                if data:
                    return float(data[0]["lat"]), float(data[0]["lon"])
    return None


async def get_distance(from_city: str, to_city: str):
    a = await get_coords(from_city)
    b = await get_coords(to_city)
    if not a or not b:
        return None
    url = f"http://router.project-osrm.org/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}"
    params = {"overview": "false"}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params) as resp:
            if resp.status == 200:
                data = await resp.json()
                if data.get("routes"):
                    return Decimal(str(round(data["routes"][0]["distance"] / 1000, 2)))
    return None


# --- РАСЧЁТ ЭКОНОМИКИ ---
# rate_per_km — ставка за 1 км, ₽
# km — расстояние, км
# rate_total — общий доход = rate_per_km * km

def calc(km: Decimal, rate_per_km: Decimal, tolls: Decimal) -> dict:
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


# --- EXCEL ---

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
    ws["A13"] = "Доход"
    ws["B13"] = float(d["rate_total"])
    ws["A14"] = "Расходы"
    ws["B14"] = float(d["total"])
    ws["A15"] = "Прибыль"
    ws["B15"] = float(d["profit"])
    chart = BarChart()
    chart.title = "Доход / Расход / Прибыль"
    chart.add_data(Reference(ws, min_col=2, min_row=13, max_row=15), titles_from_data=False)
    chart.set_categories(Reference(ws, min_col=1, min_row=13, max_row=15))
    ws.add_chart(chart, "D3")
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


# --- PDF ---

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
    doc.build(story)
    buf.seek(0)
    return buf


# --- СОСТОЯНИЯ И БОТ ---

class W(StatesGroup):
    f = State()
    t = State()
    rate_per_km = State()
    tolls = State()


bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())
MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🚚 Новый рейс")]],
    resize_keyboard=True,
)
KB = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="📄 PDF", callback_data="pdf"),
    InlineKeyboardButton(text="📊 Excel", callback_data="excel"),
]])


@dp.message(Command("start"))
async def s(m: Message):
    await m.answer("Привет! Нажми кнопку ниже.", reply_markup=MENU)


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
    await m.answer("Считаю расстояние по дорогам, подожди…")
    km = await get_distance(d["f"], d["t"])
    if km is None:
        await state.set_state(None)
        return await m.answer(
            "Не смог найти один из городов. Проверь название и попробуй снова: "
            "нажми «🚚 Новый рейс»."
        )
    await state.update_data(km=km)
    await state.set_state(W.rate_per_km)
    await m.answer(
        f"Расстояние {d['f']} → {d['t']}: <b>{km:.0f} км</b>\n\n"
        f"Введи <b>ставку за 1 км</b>, ₽ (например 90):",
        parse_mode="HTML",
    )


@dp.message(W.rate_per_km)
async def set_rate_per_km(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", ".").strip())
    except Exception:
        return await m.answer("Введи число, например 90")
    if v <= 0:
        return await m.answer("Ставка должна быть больше нуля")
    await state.update_data(rate_per_km=v)
    await state.set_state(W.tolls)
    await m.answer("Платные дороги за весь рейс, ₽? (0 если нет)")


@dp.message(W.tolls)
async def tolls(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", ".").strip())
    except Exception:
        return await m.answer("Введи число, например 2500")
    d = await state.get_data()
    r = calc(d["km"], d["rate_per_km"], v)
    route = f"{d['f']}-{d['t']}"
    await state.update_data(res=r, route=route)
    await state.set_state(None)

    text = (
        f"📊 <b>Расчёт</b>\n"
        f"Маршрут: {d['f']} → {d['t']}\n"
        f"Пробег: {r['km']:.0f} км\n"
        f"Ставка: {r['rate_per_km']:.2f} ₽/км\n"
        f"Доход: {r['rate_total']:.0f} ₽\n"
        f"Расходы: {r['total']:.0f} ₽\n"
        f"<b>Прибыль: {r['profit']:.0f} ₽</b>\n"
        f"Маржа: {r['margin']:.1f}%\n"
        f"Прибыль/км: {r['profit_per_km']:.2f} ₽\n\n"
        f"Сформировать отчёт?"
    )
    await m.answer(text, parse_mode="HTML", reply_markup=KB)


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


async def main():
    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
