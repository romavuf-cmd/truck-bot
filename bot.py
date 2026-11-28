import os
import asyncio
from decimal import Decimal
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, InlineKeyboardMarkup,
    InlineKeyboardButton, BufferedInputFile, KeyboardButton,
)
from io import BytesIO

TOKEN = os.environ.get("BOT_TOKEN")


def calc(km, rate, tolls):
    fuel = km * Decimal("33") / 100 * Decimal("72")
    platon = km * Decimal("3.5")
    amort = km * Decimal("8")
    maint = km * Decimal("4")
    tires = km * Decimal("1.5")
    ins = km * Decimal("2")
    salary = km * Decimal("5")
    extra = Decimal("5500")
    tax = rate * Decimal("0.06")
    comm = rate * Decimal("0.03")
    total = fuel + platon + tolls + amort + maint + tires + ins + salary + extra + tax + comm
    profit = rate - total
    margin = (profit / rate * 100) if rate else Decimal("0")
    return dict(fuel=fuel, platon=platon, tolls=tolls, amort=amort, maint=maint,
                tires=tires, ins=ins, salary=salary, extra=extra, tax=tax, comm=comm,
                total=total, profit=profit, margin=margin, km=km, rate=rate)


def make_excel(d, route):
    import openpyxl
    from openpyxl.chart import BarChart, Reference
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Отчёт"
    ws["A1"] = f"Маршрут: {route}"
    rows = [("Пробег, км", float(d["km"])), ("Доход, ₽", float(d["rate"])),
            ("Расходы, ₽", float(d["total"])), ("Прибыль, ₽", float(d["profit"])),
            ("Маржа, %", float(d["margin"]))]
    for i, (k, v) in enumerate(rows, start=3):
        ws[f"A{i}"] = k
        ws[f"B{i}"] = v
    ws["A10"] = "Доход"
    ws["B10"] = float(d["rate"])
    ws["A11"] = "Расходы"
    ws["B11"] = float(d["total"])
    ws["A12"] = "Прибыль"
    ws["B12"] = float(d["profit"])
    chart = BarChart()
    chart.title = "Доход / Расход / Прибыль"
    chart.add_data(Reference(ws, min_col=2, min_row=10, max_row=12), titles_from_data=False)
    chart.set_categories(Reference(ws, min_col=1, min_row=10, max_row=12))
    ws.add_chart(chart, "D3")
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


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
    data = [["Показатель", "Значение"],
            ["Пробег, км", f"{d['km']:.0f}"],
            ["Доход, ₽", f"{d['rate']:.0f}"],
            ["Расходы, ₽", f"{d['total']:.0f}"],
            ["Прибыль, ₽", f"{d['profit']:.0f}"],
            ["Маржа, %", f"{d['margin']:.1f}"]]
    t = Table(data, colWidths=[200, 200])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.grey),
                           ("FONTNAME", (0, 0), (-1, -1), font)]))
    story.append(t)
    doc.build(story)
    buf.seek(0)
    return buf


class W(StatesGroup):
    f = State()
    t = State()
    km = State()
    rate = State()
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
    await state.set_state(W.f)
    await m.answer("Откуда едем?")


@dp.message(W.f)
async def f(m: Message, state: FSMContext):
    await state.update_data(f=m.text)
    await state.set_state(W.t)
    await m.answer("Куда едем?")


@dp.message(W.t)
async def t(m: Message, state: FSMContext):
    await state.update_data(t=m.text)
    await state.set_state(W.km)
    await m.answer("Сколько км?")


@dp.message(W.km)
async def km(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", "."))
    except Exception:
        return await m.answer("Число, например 950")
    await state.update_data(km=v)
    await state.set_state(W.rate)
    await m.answer("Ставка, ₽?")


@dp.message(W.rate)
async def rate(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", "."))
    except Exception:
        return await m.answer("Число, например 85000")
    await state.update_data(rate=v)
    await state.set_state(W.tolls)
    await m.answer("Платные дороги, ₽? (0 если нет)")


@dp.message(W.tolls)
async def tolls(m: Message, state: FSMContext):
    try:
        v = Decimal(m.text.replace(",", "."))
    except Exception:
        return await m.answer("Число, например 2500")
    d = await state.get_data()
    r = calc(d["km"], d["rate"], v)
    route = f"{d['f']}-{d['t']}"
    await state.update_data(res=r, route=route)
    await state.set_state(None)
    await m.answer(
        f"📊 Расчёт:\nПробег: {r['km']:.0f} км\nДоход: {r['rate']:.0f} ₽\n"
        f"Расходы: {r['total']:.0f} ₽\nПрибыль: {r['profit']:.0f} ₽\n"
        f"Маржа: {r['margin']:.1f}%\n\nСформировать отчёт?",
        reply_markup=KB,
    )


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

if __name__ == "__main__":
    asyncio.run(main())
