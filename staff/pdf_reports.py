from io import BytesIO
import os
from xml.sax.saxutils import escape
from PIL import Image as PILImage
from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


HOTEL_DARK = colors.HexColor('#38352e')
HOTEL_GOLD = colors.HexColor('#c5a059')
HOTEL_PRIMARY = colors.HexColor('#8a7f6b')
HOTEL_CREAM = colors.HexColor('#faf8f2')
HOTEL_ROW_ALT = colors.HexColor('#f5f3ec')
HOTEL_BORDER = colors.HexColor('#dcd6c8')
HOTEL_TEXT = colors.HexColor('#2c2a25')
HOTEL_MUTED = colors.HexColor('#6c685f')

_CACHED_LOGO_BYTES = None
_CACHED_LOGO_RATIO = 2.8


def _get_processed_logo():
    """Carga, recorta márgenes transparentes y redimensiona el logo del hotel sobre fondo oscuro."""
    global _CACHED_LOGO_BYTES, _CACHED_LOGO_RATIO
    if _CACHED_LOGO_BYTES is not None:
        return BytesIO(_CACHED_LOGO_BYTES), _CACHED_LOGO_RATIO

    logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo', 'logo de empresa.PNG')
    if not os.path.exists(logo_path):
        return None, 1.0

    with PILImage.open(logo_path) as im:
        im = im.convert('RGBA')
        bbox = im.getbbox()
        if bbox:
            im = im.crop(bbox)
        w, h = im.size
        _CACHED_LOGO_RATIO = w / h if h else 1.0

        target_w = 420
        target_h = max(1, int(target_w / _CACHED_LOGO_RATIO))
        im_resized = im.resize((target_w, target_h), PILImage.Resampling.LANCZOS)

        bg = PILImage.new('RGB', (target_w, target_h), (56, 53, 46))
        bg.paste(im_resized, mask=im_resized.split()[3])

        buf = BytesIO()
        bg.save(buf, format='PNG', optimize=True)
        _CACHED_LOGO_BYTES = buf.getvalue()

    return BytesIO(_CACHED_LOGO_BYTES), _CACHED_LOGO_RATIO


def _safe_text(value):
    """Escapa caracteres XML y normaliza texto para fuentes estándar PDF."""
    text = str(value if value is not None else '—')
    # Asegurar compatibilidad con codificación WinAnsi de fuentes estándar
    text = text.encode('cp1252', errors='replace').decode('cp1252')
    return escape(text).replace('\n', '<br/>')


class _NumberedCanvas(canvas.Canvas):
    """Canvas personalizado que agrega pie de página con numeración 'Página X de Y'."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(total_pages)
            super().showPage()
        super().save()

    def _draw_footer(self, page_count):
        page_w, _ = self._pagesize
        self.saveState()
        self.setStrokeColor(HOTEL_BORDER)
        self.setLineWidth(0.6)
        self.line(0.5 * inch, 0.55 * inch, page_w - 0.5 * inch, 0.55 * inch)

        self.setFont('Helvetica', 8)
        self.setFillColor(HOTEL_MUTED)
        self.drawString(
            0.5 * inch,
            0.38 * inch,
            "D'Spa Hotel, C.A. — Av. Intercomunal, Lechería, Edo. Anzoátegui | Reporte Administrativo",
        )
        self.drawRightString(
            page_w - 0.5 * inch,
            0.38 * inch,
            f"Página {self._pageNumber} de {page_count}",
        )
        self.restoreState()


def build_pdf_report(
    filename,
    title,
    sections,
    generated_by='',
    subtitle='',
    landscape_mode=True,
):
    """Genera un HttpResponse con un reporte PDF profesional y el logo del hotel."""
    pagesize = landscape(letter) if landscape_mode else letter
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        topMargin=0.45 * inch,
        bottomMargin=0.72 * inch,
        title=title,
        author="D'Spa Hotel, C.A.",
    )

    styles = getSampleStyleSheet()
    style_title = ParagraphStyle(
        'HeaderTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=15,
        leading=18,
        textColor=colors.white,
    )
    style_hotel_sub = ParagraphStyle(
        'HeaderSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#e6dcc8'),
    )
    style_meta = ParagraphStyle(
        'HeaderMeta',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=12,
        alignment=TA_RIGHT,
        textColor=colors.HexColor('#f5f3e8'),
    )
    style_section_title = ParagraphStyle(
        'SectionTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=11,
        leading=14,
        textColor=HOTEL_DARK,
        spaceBefore=4,
        spaceAfter=6,
    )
    style_th = ParagraphStyle(
        'TableHeader',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8.2,
        leading=10,
        textColor=colors.white,
    )
    style_th_right = ParagraphStyle('TableHeaderRight', parent=style_th, alignment=TA_RIGHT)
    style_td = ParagraphStyle(
        'TableCell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        leading=10.5,
        textColor=HOTEL_TEXT,
        alignment=TA_LEFT,
    )
    style_td_right = ParagraphStyle('TableCellRight', parent=style_td, alignment=TA_RIGHT)
    style_kpi_label = ParagraphStyle(
        'KpiLabel',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=7.5,
        leading=9.5,
        alignment=TA_CENTER,
        textColor=HOTEL_MUTED,
    )
    style_kpi_val = ParagraphStyle(
        'KpiVal',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=11,
        leading=13,
        alignment=TA_CENTER,
        textColor=HOTEL_DARK,
    )

    elements = []
    avail_w = doc.width

    # --- Encabezado institucional con logo ---
    logo_stream, logo_ratio = _get_processed_logo()
    logo_cell = ''
    if logo_stream:
        logo_h = 0.52 * inch
        logo_w = min(1.65 * inch, logo_h * logo_ratio)
        logo_cell = Image(logo_stream, width=logo_w, height=logo_h)
    else:
        logo_cell = Paragraph("<b>D'SPA HOTEL</b>", style_title)

    now_local = timezone.localtime(timezone.now())
    meta_lines = [
        f"<b>Generado:</b> {now_local.strftime('%d/%m/%Y %H:%M')}",
    ]
    if generated_by:
        meta_lines.append(f"<b>Emitido por:</b> {_safe_text(generated_by)}")
    if subtitle:
        meta_lines.append(f"<b>Filtros:</b> {_safe_text(subtitle)}")

    center_block = [
        Paragraph(_safe_text(title), style_title),
        Paragraph("D'Spa Hotel, C.A. — Sistema Administrativo", style_hotel_sub),
    ]
    right_block = Paragraph('<br/>'.join(meta_lines), style_meta)

    header_w_logo = 1.85 * inch
    header_w_right = 2.85 * inch
    header_w_center = max(2.0 * inch, avail_w - header_w_logo - header_w_right)

    header_table = Table(
        [[logo_cell, center_block, right_block]],
        colWidths=[header_w_logo, header_w_center, header_w_right],
    )
    header_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), HOTEL_DARK),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (0, 0), 'LEFT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 12),
        ('RIGHTPADDING', (0, 0), (-1, -1), 12),
        ('TOPPADDING', (0, 0), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
        ('LINEBELOW', (0, 0), (-1, -1), 2.5, HOTEL_GOLD),
    ]))
    elements.append(header_table)
    elements.append(Spacer(1, 0.18 * inch))

    # --- Secciones ---
    for idx, sec in enumerate(sections):
        if idx > 0:
            elements.append(Spacer(1, 0.16 * inch))

        heading = sec.get('heading')
        if heading:
            elements.append(Paragraph(_safe_text(heading), style_section_title))

        kpis = sec.get('kpis') or []
        if kpis:
            kpi_cells = []
            for label, val in kpis:
                kpi_cells.append([
                    Paragraph(_safe_text(val), style_kpi_val),
                    Paragraph(_safe_text(label), style_kpi_label),
                ])
            kpi_table = Table([kpi_cells], colWidths=[avail_w / len(kpis)] * len(kpis))
            kpi_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), HOTEL_CREAM),
                ('BOX', (0, 0), (-1, -1), 0.7, HOTEL_BORDER),
                ('INNERGRID', (0, 0), (-1, -1), 0.5, HOTEL_BORDER),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(kpi_table)
            elements.append(Spacer(1, 0.1 * inch))

        headers = sec.get('headers', [])
        rows = sec.get('rows', [])
        align_right = set(sec.get('align_right_cols') or [])
        weights = sec.get('col_widths') or [1] * len(headers)
        total_weight = sum(weights) or 1
        col_widths = [avail_w * (w / total_weight) for w in weights]

        if not rows:
            empty_msg = sec.get('empty_message', 'No hay registros para mostrar con los criterios seleccionados.')
            empty_tbl = Table([[Paragraph(_safe_text(empty_msg), style_td)]], colWidths=[avail_w])
            empty_tbl.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), HOTEL_CREAM),
                ('BOX', (0, 0), (-1, -1), 0.6, HOTEL_BORDER),
                ('LEFTPADDING', (0, 0), (-1, -1), 10),
                ('TOPPADDING', (0, 0), (-1, -1), 10),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
            ]))
            elements.append(empty_tbl)
            continue

        table_data = [
            [
                Paragraph(_safe_text(h), style_th_right if i in align_right else style_th)
                for i, h in enumerate(headers)
            ]
        ]
        for row in rows:
            table_data.append([
                Paragraph(_safe_text(cell), style_td_right if i in align_right else style_td)
                for i, cell in enumerate(row)
            ])

        data_table = Table(table_data, colWidths=col_widths, repeatRows=1)
        data_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), HOTEL_PRIMARY),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, HOTEL_ROW_ALT]),
            ('BOX', (0, 0), (-1, -1), 0.7, HOTEL_BORDER),
            ('INNERGRID', (0, 0), (-1, -1), 0.4, HOTEL_BORDER),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, 0), 7),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 7),
        ]))
        elements.append(data_table)

    doc.build(elements, canvasmaker=_NumberedCanvas)
    pdf_bytes = buffer.getvalue()
    buffer.close()

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
