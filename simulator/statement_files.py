"""Two presentations of one statement, generated in memory without customer files."""

import csv
from hashlib import sha256
from io import BytesIO, StringIO

from django.http import HttpResponse

from .crm_views import csv_cell

COLUMNS = ("Fecha UTC", "Concepto", "ID", "Detalle", "Importe", "Saldo")


def money(value):
    return "" if value is None else format(value, ".2f")


def data_rows(report):
    for stamp, kind, ref, text, amount, balance in report.rows:
        yield (stamp.strftime("%Y-%m-%d %H:%M:%S"), kind, str(ref), text, money(amount), money(balance))


def spreadsheet(report):
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(("Extracto", "Titular", "Período UTC", "Moneda", *COLUMNS))
    prefix = [csv_cell(v) for v in (report.title, report.identity, report.span.label, report.currency)]
    for key, value in report.totals.items():
        writer.writerow(prefix + ["", "Resumen", "", key, money(value), ""])
    for row in data_rows(report):
        writer.writerow(prefix + [csv_cell(v) for v in row[:4]] + list(row[4:]))
    for note in report.notes:
        writer.writerow(prefix + ["", "Nota", "", csv_cell(note), "", ""])
    return buf.getvalue().encode("utf-8-sig")


def pdf(report, revision):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen.canvas import Canvas

    buf = BytesIO()
    w, h = landscape(A4)
    c = Canvas(buf, pagesize=(w, h), invariant=1, pageCompression=1)
    c.setTitle("Money Broker | " + report.title)
    c.setAuthor("Money Broker")
    ink, muted, gold, soft = "#11253A", "#435B72", "#FFCE1A", "#F0F4F8"
    regular, bold = "Helvetica", "Helvetica-Bold"
    x = [42, 150, 223, 307, w - 144, w - 41]

    def box(left, top, width, height, color):
        c.setFillColor(HexColor(color))
        c.rect(left, h - top - height, width, height, fill=1, stroke=0)

    def text(left, top, s, size=9, font=regular, color=ink, right=False):
        c.setFont(font, size)
        c.setFillColor(HexColor(color))
        (c.drawRightString if right else c.drawString)(left, h - top, str(s))

    def page(first):
        box(0, 0, w, 75, ink)
        box(0, 75, w, 3, gold)
        box(34, 20, 36, 36, gold)
        text(39, 43, "MB", 16, bold)
        text(84, 29, "MONEY BROKER    /    EXTRACTO", 9, bold, gold)
        text(83, 54, report.title, 20, bold, "#FFFFFF")
        text(w - 34, 33, report.identity, 12, bold, "#FFFFFF", True)
        text(w - 34, 51, report.span.label + "   UTC   /   " + report.currency, 10, regular, "#DCE6EF", True)
        text(34, h - 21, "Documento privado    /    Versión " + revision, 8, regular, muted)
        text(w - 34, h - 21, f"Money Broker    /    {c.getPageNumber()}", 8, bold, muted, True)
        y = 95
        if first:
            width = (w - 60) / len(report.totals)
            for i, (label, value) in enumerate(report.totals.items()):
                left = 34 + width * i
                box(left, y, width - 8, 51, soft)
                text(left + 10, y + 18, label.upper(), 8, bold, muted)
                text(left + 10, y + 38, money(value), 12, bold)
            y += 66
        box(34, y, w - 68, 23, ink)
        for i, title in enumerate(COLUMNS):
            text(x[i], y + 15, title, 8, bold, "#FFFFFF", i >= 4)
        return y + 24

    def lines(s, width):
        # Bound long unbroken tokens as well as normal prose.
        parts = []
        for token in s.split():
            while c.stringWidth(token, regular, 8.5) > width:
                n = min(len(token), int(width / 8.5))
                parts.append(token[:n])
                token = token[n:]
            parts.append(token)
        return simpleSplit(" ".join(parts), regular, 8.5, width) or [""]

    y = page(True)
    for i, row in enumerate(data_rows(report)):
        detail = lines(row[3], x[4] - x[3] - 105)
        height = 12 + len(detail) * 11
        if y + height > h - 43:
            c.showPage()
            y = page(False)
        if not i % 2:
            box(34, y, w - 68, height, soft)
        for j, val in enumerate(row):
            if j == 3:
                for k, part in enumerate(detail):
                    text(x[3], y + 15 + k * 11, part, 8.5)
            else:
                text(
                    x[j],
                    y + 15,
                    val,
                    8 if j in (0, 2, 4, 5) else 8.5,
                    bold if j == 1 else regular,
                    ink,
                    j >= 4,
                )
        y += height
    if not report.rows:
        text(42, y + 20, "Sin movimientos en el período seleccionado.", 10)
        y += 30
    y += 14
    for note in report.notes:
        for line in lines(note, w - 90):
            if y + 15 > h - 40:
                c.showPage()
                y = page(False) + 8
            text(42, y + 10, line, 8.5, regular, muted)
            y += 14
    c.save()
    return buf.getvalue()


def response(report, fmt):
    table = spreadsheet(report)
    revision = sha256(table).hexdigest()[:12]
    body = pdf(report, revision) if fmt == "pdf" else table
    result = HttpResponse(body, content_type="application/pdf" if fmt == "pdf" else "text/csv; charset=utf-8")
    result["Content-Disposition"] = f'attachment; filename="Money-extracto-{revision}.{fmt}"'
    result["X-Content-Type-Options"] = "nosniff"
    result["Cache-Control"] = "private, no-store, max-age=0"
    return result
